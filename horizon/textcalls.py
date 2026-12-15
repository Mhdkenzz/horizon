"""Recover tool calls that a model wrote as text instead of using the structured tool-call interface.

Small local models often answer with the call itself: a <tool_call> block in the Hermes and Qwen
style, a reply that is only a fenced JSON block, or a bare JSON object such as {"name": "read_file", "arguments": {...}}.
Such a reply would otherwise end the run as if it were the final answer. A tagged call is always taken;
an untagged one only when it names a tool exposed to the run, so ordinary JSON in an answer is left alone.
"""
from __future__ import annotations

import json
import re
from typing import Any, Iterable

_TAGGED = re.compile(r"<tool_call>\s*(.*?)\s*(?:</tool_call>|$)", re.DOTALL | re.IGNORECASE)
# A reply that is nothing but one fenced block, optionally marked json. A fence inside prose is an example
# in an answer (a code sample, a suggested call), not a call, so it is left alone.
_FENCED = re.compile(r"\A\s*```(?:json)?[ \t]*\n(.*?)```\s*\Z", re.DOTALL | re.IGNORECASE)
# Quoted code: a fence (closed or running to the end) or an inline code span. A tag inside one is an example.
_QUOTED = re.compile(r"(```|~~~).*?(?:\1|\Z)|`[^`\n]+`", re.DOTALL)
# A line that introduces an example; a tag right after it is being shown, not made.
_LEAD_IN = re.compile(r"(?i)\b(for example|for instance|e\.g\.?|example|examples|such as|like this|looks like)\b[^\n]*:\s*$")
_DOUBLE_QUOTED = re.compile(r'"(?:\\.|[^"\\])*"', re.DOTALL)
MAX_TEXT_CALLS = 8
MAX_TEXT_CALL_INPUT = 100_000


def _container_end(text: str, start: int) -> tuple[int | None, list[int]]:
    """End of the balanced container at start (None if it never closes), and where its direct children open."""
    stack, children = [text[start]], []
    quoted = escaped = False
    for index in range(start + 1, len(text)):
        character = text[index]
        if quoted:
            if escaped:
                escaped = False
            elif character == "\\":
                escaped = True
            elif character == '"':
                quoted = False
        elif character == '"':
            quoted = True
        elif character in "[{":
            if len(stack) == 1:
                children.append(index)
            stack.append(character)
        elif character in "]}":
            if not stack or (stack[-1], character) not in (("[", "]"), ("{", "}")):
                return None, children
            stack.pop()
            if not stack:
                return index + 1, children
    return None, children


def _objects(text: str) -> list[Any]:
    """Every JSON value that starts at a top-level { or [ in text, in order."""
    decoder, found, index = json.JSONDecoder(), [], 0
    while index < len(text):
        start = min((position for position in (text.find("{", index), text.find("[", index)) if position >= 0),
                    default=-1)
        if start < 0:
            break
        try:
            value, end = decoder.raw_decode(text, start)
        except (ValueError, RecursionError) as exc:
            # One linear pass: skip the bad container, keeping any valid direct children
            # (e.g. a call inside a list with a trailing comma). Rescanning every inner
            # bracket is quadratic.
            end, children = _container_end(text, start)
            if not isinstance(exc, RecursionError):
                for child in children:
                    try:
                        value, _ = decoder.raw_decode(text, child)
                    except (ValueError, RecursionError):
                        continue
                    found.append(value)
            if end is None:
                break
            index = end
            continue
        found.append(value)
        index = end
    return found


def _call(value: Any) -> tuple[str, dict[str, Any]] | None:
    if not isinstance(value, dict):
        return None
    if isinstance(value.get("function"), dict):  # OpenAI's shape, copied into text.
        value = value["function"]
    name = value.get("name") or value.get("tool") or value.get("tool_name")
    arguments = next((value[key] for key in ("arguments", "parameters", "args", "input") if key in value), None)
    if isinstance(arguments, str):
        try:
            arguments = json.loads(arguments)
        except (ValueError, RecursionError):
            return None
    if arguments is None and set(value) <= {"name", "tool", "tool_name"}:
        arguments = {}
    if not isinstance(name, str) or not name.strip() or not isinstance(arguments, dict):
        return None
    return name.strip(), arguments


def _calls(values: Iterable[Any]) -> list[tuple[str, dict[str, Any]]]:
    calls = []
    for value in values:
        for item in value if isinstance(value, list) else [value]:
            call = _call(item)
            if call:
                calls.append(call)
    return calls


def _standalone(content: str, start: int) -> bool:
    """A tag counts only at the start of a line (so not mid-sentence or in a blockquote) and not right
    after a line that introduces an example."""
    before = content[:start]
    line_start = before.rfind("\n") + 1
    if before[line_start:].strip():
        return False
    lines = [line for line in before[:line_start].splitlines() if line.strip()]
    return not (lines and _LEAD_IN.search(lines[-1]))


def _envelope_calls(body: str) -> tuple[list[tuple[str, dict[str, Any]]], bool]:
    """Calls from a body that is only JSON, and whether it was one complete value.

    Several back-to-back values separated only by whitespace, commas or list brackets (a trailing
    comma, a truncated list) still count, but are not one complete envelope (so callers keep mutating tools out of them). Any other text yields nothing.
    """
    if body[:1] not in ("{", "[") or body[-1:] not in ("}", "]"):
        return [], False
    try:
        envelope = json.loads(body)
    except (ValueError, RecursionError):
        pass
    else:
        return _calls(envelope if isinstance(envelope, list) else [envelope]), True
    decoder, values, index = json.JSONDecoder(), [], 0
    while index < len(body):
        if body[index].isspace() or body[index] in "[],":  # tolerate a stray list wrapper or trailing comma
            index += 1
            continue
        try:
            value, index = decoder.raw_decode(body, index)
        except (ValueError, RecursionError):
            return [], False
        values.append(value)
        if len(values) > MAX_TEXT_CALLS:
            return [], False
    return _calls(values), False


def parse_text_tool_calls(content: str, tools: Iterable[str], *,
                          mutating_tools: Iterable[str] = ()) -> tuple[list[dict[str, Any]], str]:
    """Return (OpenAI-style tool calls, the remaining text). No calls means the content stands as written."""
    if not isinstance(content, str) or not content.strip():
        return [], content
    if len(content) > MAX_TEXT_CALL_INPUT:
        return [], content
    exposed = set(tools)
    mutating = set(mutating_tools)
    quoted = [match.span() for pattern in (_QUOTED, _DOUBLE_QUOTED) for match in pattern.finditer(content)]
    tagged = []
    for match in _TAGGED.finditer(content):
        if any(start <= match.start() < end for start, end in quoted):
            continue
        if not _standalone(content, match.start()):
            continue
        tagged.append(match)
    if tagged:
        calls, remaining, kept = [], [], 0
        for match in tagged:
            payload = match.group(1).strip()
            # A tag must contain exactly one JSON call envelope; embedded/example JSON stays inert.
            values = []
            if payload[:1] in "{[" and payload[-1:] in "}]":
                try:
                    envelope = json.loads(payload)
                    values = envelope if isinstance(envelope, list) else [envelope]
                except (ValueError, RecursionError):
                    pass
            found = _calls(values)[:MAX_TEXT_CALLS - len(calls)]
            found = [call for call in found if call[0] in exposed]
            if found:  # Remove only the blocks that became calls; anything else stays in the text.
                calls += found
                remaining.append(content[kept:match.start()])
                kept = match.end()
        remaining = "".join(remaining) + content[kept:]
        safe_mutation_envelope = len(tagged) == 1 and not remaining.strip()
    else:
        fenced = _FENCED.match(content)
        if fenced and "```" not in fenced.group(1):
            body = fenced.group(1).strip()
        else:
            body = content.strip()
        # Only a reply that is nothing but JSON is a call; JSON mixed with prose is an answer.
        calls, complete_envelope = _envelope_calls(body)
        remaining = ""
        safe_mutation_envelope = complete_envelope
        calls = [call for call in calls if call[0] in exposed]
    if not safe_mutation_envelope:
        calls = [call for call in calls if call[0] not in mutating]
    if not calls:
        return [], content
    return ([{"id": f"text-call-{index}", "type": "function",
              "function": {"name": name, "arguments": json.dumps(arguments, ensure_ascii=False)}}
             for index, (name, arguments) in enumerate(calls[:MAX_TEXT_CALLS])], remaining.strip())
