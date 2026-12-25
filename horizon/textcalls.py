"""Recover tool calls that a model wrote as text instead of using the structured tool-call interface.

Small local models often answer with the call itself: a <tool_call> block in the Hermes and Qwen
style, a reply that is only a fenced JSON block, or a bare JSON object such as {"name": "read_file", "arguments": {...}}.
Such a reply would otherwise end the run as if it were the final answer. A tagged call is always taken;
an untagged one only when it names a tool exposed to the run, so ordinary JSON in an answer is left alone.
A text-form call to a mutating tool runs only in a coding task, and only when it is the whole reply. Any
other mutating call is not run, and is returned to the caller so the model can be told.
"""
from __future__ import annotations

import json
import re
from typing import Any, Iterable

# A tag opens a block. Its JSON value is read before the closing tag is looked for, so a closing tag inside
# a JSON string does not end the block early.
_TAG_OPEN = re.compile(r"<tool_call>", re.IGNORECASE)
_TAG_CLOSE = re.compile(r"</tool_call>", re.IGNORECASE)
_TAG_CLOSE_AFTER = re.compile(r"\s*</tool_call>", re.IGNORECASE)
_SPACE = re.compile(r"\s*")
# A reply that is nothing but one fenced block, optionally marked json. A fence inside prose is an example
# in an answer (a code sample, a suggested call), not a call, so it is left alone.
_FENCED = re.compile(r"\A\s*```(?:json)?[ \t]*\n(.*?)```\s*\Z", re.DOTALL | re.IGNORECASE)
# Quoted code: a fence (closed or running to the end) or an inline code span. A tag inside one is an example.
_QUOTED = re.compile(r"(```|~~~).*?(?:\1|\Z)|`[^`\n]+`", re.DOTALL)
# A line that introduces an example; a tag right after it is being shown, not made.
_LEAD_IN = re.compile(r"(?i)\b(for example|for instance|e\.g\.?|example|examples|such as|like this|looks like)\b[^\n]*:\s*$")
_DOUBLE_QUOTED = re.compile(r'"(?:\\.|[^"\\])*"', re.DOTALL)
MAX_TEXT_CALLS = 8
UNREADABLE_CALL = "its JSON could not be read"
OVER_LIMIT = f"no more than {MAX_TEXT_CALLS} calls run from one reply"
_NAMED = re.compile(r'"(?:name|tool|tool_name)"\s*:\s*"([^"\\]{1,100})"')
_ARGUMENTS = re.compile(r'"(?:arguments|parameters|args|input)"\s*:')
MAX_TEXT_CALL_INPUT = 100_000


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


def _broken(text: str, known: set[str]) -> str | None:
    """The tool that JSON-like text asks for when that text is no usable call: broken itself, or with broken arguments."""
    named = _NAMED.search(text)
    return named[1] if named and named[1] in known and text[:1] in ("{", "[") and _ARGUMENTS.search(text) else None


def _items(values: Iterable[Any]) -> list[Any]:
    """The places where a call can stand: each value, or each item of a list."""
    return [item for value in values for item in (value if isinstance(value, list) else [value])]


def _broken_items(values: Iterable[Any], known: set[str]) -> list[str]:
    """The tools that readable JSON asks for with arguments nobody can read."""
    names = []
    for item in _items(values):
        call = item.get("function") if isinstance(item, dict) and isinstance(item.get("function"), dict) else item
        if isinstance(call, dict) and _call(item) is None and any(key in call for key in ("arguments", "parameters", "args", "input")):
            name = call.get("name") or call.get("tool") or call.get("tool_name")
            if isinstance(name, str) and name.strip() in known:
                names.append(name.strip())
    return names


def _calls(values: Iterable[Any]) -> list[tuple[str, dict[str, Any]]]:
    return [call for item in _items(values) if (call := _call(item))]


def _standalone(content: str, start: int) -> bool:
    """A tag counts only at the start of a line (so not mid-sentence or in a blockquote) and not right
    after a line that introduces an example."""
    before = content[:start]
    line_start = before.rfind("\n") + 1
    if before[line_start:].strip():
        return False
    lines = [line for line in before[:line_start].splitlines() if line.strip()]
    return not (lines and _LEAD_IN.search(lines[-1]))


def _envelope(body: str) -> tuple[list[Any], bool]:
    """The values of a body that is only JSON, and whether it was one complete value.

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
        return envelope if isinstance(envelope, list) else [envelope], True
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
    return values, False


def _json_envelope(payload: str) -> list[Any]:
    """The JSON values in a payload that is exactly one JSON value (a list holds its call objects)."""
    if payload[:1] not in ("{", "[") or payload[-1:] not in ("}", "]"):
        return []
    try:
        envelope = json.loads(payload)
    except (ValueError, RecursionError):
        return []
    return envelope if isinstance(envelope, list) else [envelope]


def _tagged_blocks(content: str) -> list[tuple[int, int, list[Any]]]:
    """Each standalone tag as (start, end, JSON values inside it), in order.

    A block whose JSON value is followed by its closing tag ends there, so a closing tag inside a JSON
    string is part of the value. Otherwise the block runs to the next closing tag, or to the end of the
    reply when the tag is never closed. Tags inside an earlier block are part of it.
    """
    quoted = [match.span() for pattern in (_QUOTED, _DOUBLE_QUOTED) for match in pattern.finditer(content)]
    decoder, blocks, position = json.JSONDecoder(), [], 0
    for match in _TAG_OPEN.finditer(content):
        if match.start() < position:
            continue
        quote = next(((start, end) for start, end in quoted if start <= match.start() < end), None)
        # A tag in quoted code, or one that does not stand alone, is an example: it is not a call, but its
        # block is still consumed, so a tag nested inside it is not read as a call either.
        example = quote is not None or not _standalone(content, match.start())
        begin = _SPACE.match(content, match.end()).end()
        end = None
        if content[begin:begin + 1] in ("{", "["):
            try:
                value, json_end = decoder.raw_decode(content, begin)
            except (ValueError, RecursionError):
                pass
            else:
                close = _TAG_CLOSE_AFTER.match(content, json_end)
                if close or not content[json_end:].strip():
                    end = close.end() if close else len(content)
                    if not example:
                        blocks.append((match.start(), end, [value]))
        if end is None:
            # Not one JSON value followed by its closing tag: the payload runs to the first closing tag.
            close = _TAG_CLOSE.search(content, match.end())
            payload_end = close.start() if close else len(content)
            end = close.end() if close else len(content)
            if not example:
                blocks.append((match.start(), end, _json_envelope(content[begin:payload_end].strip())))
        if quote is not None:
            end = min(end, quote[1])  # Quoted code ends where its quote ends, so later text is read again.
        position = end
    return blocks


def _accept(found: list[tuple[str, dict[str, Any]]], mutating: set[str], denied: set[str], sole: bool,
            coding_run: bool, rejected: list[tuple[str, str]] | None) -> list[tuple[str, dict[str, Any]]]:
    """The calls that may run. A mutating call runs only in a coding task, and only as the whole reply."""
    accepted = []
    for name, arguments in found:
        if name in denied:
            if rejected is not None:
                rejected.append((name, "this tool is not available in this run"))
            continue
        if name in mutating and not (coding_run and sole):
            if rejected is not None:
                rejected.append((name, "text-form changes run only in coding tasks" if not coding_run
                                 else "a text-form change must be the whole reply, sent alone"))
            continue
        accepted.append((name, arguments))
    return accepted


def parse_text_tool_calls(content: str, tools: Iterable[str], *, mutating_tools: Iterable[str] = (),
                          coding_run: bool = False, rejected: list[tuple[str, str]] | None = None,
                          denied: Iterable[str] = (), any_tagged: bool = False, strip_rejected: bool = False
                          ) -> tuple[list[dict[str, Any]], str]:
    """Return (OpenAI-style tool calls, the remaining text). No calls means the content stands as written.

    A call to one of mutating_tools runs only when coding_run is true and the reply is that call alone.
    Each call that is not run is appended to rejected as (name, reason), for the caller to report. That includes
    calls to denied: tools that exist but are not exposed here. Calls to any other unexposed name stay inert text.
    When every call was rejected the content is returned as written, or without those calls if strip_rejected.
    any_tagged also returns tagged calls to tools that are not exposed, so a reply that asks for one is seen.
    Those calls are for the caller to recognize only: a caller that has no tools to run must not dispatch them.
    """
    if not isinstance(content, str) or not content.strip():
        return [], content
    if len(content) > MAX_TEXT_CALL_INPUT:
        return [], content
    exposed = set(tools)
    mutating = set(mutating_tools)
    refused = set(denied) - exposed
    accepted: list[tuple[str, dict[str, Any]]] = []
    spans: list[tuple[int, int]] = []  # Blocks that held a call. Decided before any text is removed.
    blocks = _tagged_blocks(content)
    if blocks:
        # The reply is one tagged call only when nothing but whitespace surrounds the only tag, and that tag
        # holds exactly one call. A batch may not mutate, since its calls would run before the model sees a result.
        sole = (len(blocks) == 1 and len(_items(blocks[0][2])) == 1 and not content[:blocks[0][0]].strip()
                and not content[blocks[0][1]:].strip())
        for start, end, values in blocks:
            broken = _broken_items(values, exposed | refused) if values else [name] if (name := _broken(
                _TAG_OPEN.sub("", content[start:end], count=1).strip(), exposed | refused)) else []
            found = [call for call in _calls(values) if any_tagged or call[0] in exposed or call[0] in refused]
            if not found:  # Unexposed or unparsable tags stay in the text, inert.
                if (rejected is not None and not values and len(blocks) == 1 and not content[:start].strip()
                        and not content[end:].strip() and _TAG_OPEN.sub("", content, count=1).lstrip()[:1] in ("{", "[")):
                    # A reply that is only a broken call is no answer. Nothing of it runs, but the model is told.
                    rejected.append(("tool_call", UNREADABLE_CALL))
                    spans.append((start, end))
                elif rejected is not None and broken:
                    rejected += [(name, UNREADABLE_CALL) for name in broken]
                    spans.append((start, end))
                continue
            if rejected is not None:
                rejected += [(name, UNREADABLE_CALL) for name in broken]
            accepted += _accept(found, mutating, refused, sole, coding_run, rejected)
            spans.append((start, end))  # A block that held a call leaves the text, whether or not it ran.
    else:
        fenced = _FENCED.match(content)
        if fenced and "```" not in fenced.group(1):
            body = fenced.group(1).strip()
        else:
            body = content.strip()
        # Only a reply that is nothing but JSON is a call; JSON mixed with prose is an answer.
        values, complete = _envelope(body)
        found = [call for call in _calls(values) if call[0] in exposed or call[0] in refused]
        accepted = _accept(found, mutating, refused, complete and len(_items(values)) == 1, coding_run, rejected)
        broken = [] if rejected is None else _broken_items(values, exposed | refused) if values or complete else [
            name for name in [_broken(body, exposed | refused)] if name]
        if rejected is not None:
            rejected += [(name, UNREADABLE_CALL) for name in broken]
        spans = [(0, len(content))] if found or broken else []  # The whole reply was the call.
    calls = accepted[:MAX_TEXT_CALLS]
    if rejected is not None:
        rejected += [(name, OVER_LIMIT) for name, _ in accepted[MAX_TEXT_CALLS:]]
    if not calls and not (strip_rejected and spans):
        return [], content
    pieces, kept = [], 0
    for start, end in spans:
        pieces.append(content[kept:start])
        kept = end
    pieces.append(content[kept:])
    remaining = "".join(pieces)
    return ([{"id": f"text-call-{index}", "type": "function",
              "function": {"name": name, "arguments": json.dumps(arguments, ensure_ascii=False)}}
             for index, (name, arguments) in enumerate(calls)], remaining.strip())
