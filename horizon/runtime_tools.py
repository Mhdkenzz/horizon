"""Tool registry, argument validation, dispatch and evidence receipts."""

from __future__ import annotations

import asyncio
import contextlib
import datetime
import hashlib
import json
import logging
import re
import subprocess
from difflib import SequenceMatcher
from pathlib import PurePosixPath
from typing import Any

from .builtin import BLOCKER_RECOVERY_SKILL, CLI_SKILL
from .coding import EDIT_TOOLS, CodingTools, git, schema, worktree_digest
from .memory import UNTRUSTED_TOOLS
from .codexpatch import apply_changes, in_effect, is_codex_patch, parse_patch, patch_paths
from .tools import Toolbox, content_digest
from .handoff import START_CODING
from .helpers import HELPERS
from .leadtools import LEAD_TOOLS, READ, READ_ROOM, ROOM_TOOLS, TELL
from .ledger import MUTATING_TOOLS, RunInactive, encode
from .redaction import MARK, URL_MARK
from .run_policy import RunPolicy
from .runtime_compression import RECEIPT_FIELDS as _RECEIPT_FIELDS
from .runtime_support import _safe_error, _sanitize_json_value, _sanitize_text
from .store import skill_gate_valid, skill_hash
from .workbench import RUN_CODE, may_have_acted


MAX_TOOL_OUTPUT_CHARS = 4_000
READ_FILE_CHARS = 8_000  # A longer file is returned in pages of whole lines.
CHECK_OUTPUT_CHARS = 6_000  # A failed check is what the model works from, so it gets more room than other results.
WEB_PAGE_TOOLS = frozenset({"web_fetch", "browser_open"})  # Their text gets as much room as a file page.
PAGE_CHARS = 3_000  # A preview or a read_artifact page, counted as the JSON the model receives.


SKILL_PAGE_SIZE = 6
WAIT_LEAVES = 45  # Seconds of a run that a wait for another agent leaves for work.


def _patch_path(header):
    """Decode a unified-diff file header path, including Git's C-style quoting, without the a/ b/ prefix."""
    header = header.rstrip("\n")
    if header.startswith('"'):
        raw, index = bytearray(), 1
        escapes = {"n": 10, "t": 9, '"': 34, "\\": 92, "a": 7, "b": 8, "f": 12, "r": 13, "v": 11}
        while index < len(header) and header[index] != '"':
            char = header[index]
            if char == "\\" and index + 1 < len(header):
                following = header[index + 1]
                if following in "01234567" and re.fullmatch(r"[0-7]{3}", header[index + 1:index + 4] or ""):
                    raw.append(int(header[index + 1:index + 4], 8))
                    index += 4
                    continue
                raw.append(escapes.get(following, ord(following) if ord(following) < 128 else 63))
                index += 2
                continue
            raw.extend(char.encode("utf-8"))
            index += 1
        try:
            header = raw.decode("utf-8")
        except UnicodeDecodeError:
            return None
    else:
        header = header.split("\t", 1)[0].rstrip("\r")  # Git ends a name that has a space with a tab, so spaces count.
    if header == "/dev/null" or not header:
        return None
    return header[2:] if header[:2] in ("a/", "b/") else header


_READ_ONLY_WEB_WARNED = False


WEB_TOOLS = ("web_search", "web_fetch", "browser_search", "browser_open")


def _web_allowed(writable: bool, allow_web: bool | None, allow_writes: bool = True) -> bool:
    """Per-agent web access: on for writable runs unless allow_web=false; never for read-only agents.

    Read-only agents can read workspace files, and every web tool sends agent-written text out: web_fetch
    puts it in the URL (path, query, even the host name via DNS), web_search and browser_search in a POST
    body or query. Filtering those fields cannot stop a fetch of an arbitrary URL, so no web tool is exposed
    to a read-only agent. An explicit allow_web=true on one is ignored, with a warning logged once.
    Only None (unset) or True leave web on; any other value, such as 0 or "false", turns it off.
    Writes count only when allow_writes is exactly True: a non-bool 0 or "false" must not keep web on.
    """
    global _READ_ONLY_WEB_WARNED
    if not (writable and allow_writes is True):
        if allow_web is True:
            if not _READ_ONLY_WEB_WARNED:  # schemas are rebuilt on every turn; warn once per process
                _READ_ONLY_WEB_WARNED = True
                logging.getLogger(__name__).warning(
                    "allow_web=true is ignored for a read-only agent: web tools could send workspace file "
                    "contents out through request URLs, bodies or DNS names")
        return False
    return allow_web is None or allow_web is True


def _normalize_allow_web(value: Any) -> bool | None:
    """Unset stays None (writable runs only); True enables web; every other value is off."""
    if value is None:
        return None
    return value is True


def _normalize_allow_writes(value: Any) -> bool:
    """Only True enables writes; every other value, such as 0 or "false", leaves them off."""
    return value is True


def _tool_schemas(toolbox: Any, writable: bool, allow_web: bool | None = None,
                  allow_writes: bool = True) -> list[dict[str, Any]]:
    schemas = toolbox.schemas() or []
    web = _web_allowed(writable, allow_web, allow_writes)
    output = []
    for schema in schemas:
        function = schema.get("function", {}) if isinstance(schema, dict) else {}
        name = function.get("name")
        if name == "remember_memory" or (name in WEB_TOOLS and not web):
            continue
        if writable or name in ("list_files", "read_file", *WEB_TOOLS):
            output.append(schema)
    return output


def _normalize_tool_call(call: Any, index: int, run_id: str, offset: int) -> dict[str, Any]:
    if not isinstance(call, dict):
        return {"id": f"invalid-{run_id}-{offset + index}", "type": "function",
                "function": {"name": "", "arguments": ""}}
    call_id = call.get("id")
    function = call.get("function")
    if not isinstance(function, dict):
        function = {"name": "", "arguments": ""}
    arguments = function.get("arguments", "")
    if isinstance(arguments, dict):
        arguments = json.dumps(arguments, ensure_ascii=False)
    elif not isinstance(arguments, str):
        arguments = ""
    return {"id": str(call_id or f"missing-{run_id}-{offset + index}"),
            "type": "function", "function": {
                "name": function.get("name") if isinstance(function.get("name"), str) else "",
                "arguments": arguments,
            }}


def _marked(text: str) -> bool:
    return MARK in text or URL_MARK in text


def _lines(text: str) -> list[str]:
    return text.replace("\r\n", "\n").replace("\r", "\n").split("\n")  # Edits keep a file's own line endings.


def _edited_lines(name, args, toolbox) -> list[tuple[str, str, list[str], list[str]]]:
    """What an edit does to each file: its path, its text now, and the lines that go and come. Empty when the edit
    cannot be made; the tool itself says why."""
    def read(path):
        try:
            return toolbox._read_bytes(toolbox._path(path, allow_missing=True)).decode("utf-8")
        except (OSError, ValueError):
            return None

    def compared(path, before, after):
        old, new = _lines(before or ""), _lines(after or "")
        gone, added = [], []
        for kind, start, end, new_start, new_end in SequenceMatcher(None, old, new).get_opcodes():
            if kind != "equal":
                gone += old[start:end]
                added += new[new_start:new_end]
        return path, before or "", gone, added

    if name == "write_file":
        return [compared(args["path"], read(args["path"]), args["content"])]
    if name == "replace_text":
        current = read(args["path"])
        text, excerpt, after = ("\n".join(_lines(item or "")) for item in (current, args["before"], args["after"]))
        return [compared(args["path"], current, text.replace(excerpt, after))] if excerpt and text.count(excerpt) == 1 else []
    if is_codex_patch(args["patch"]):
        try:
            changes = parse_patch(args["patch"])
            contents = {path: read(path) for path in patch_paths(changes)}
            files = apply_changes(changes, contents)
        except ValueError:
            return []
        return [compared(change.path, contents[change.path], files[change.move_to or change.path]) for change in changes]
    edits, lines = [], _lines(args["patch"])
    for index, line in enumerate(lines):
        following = lines[index + 1] if index + 1 < len(lines) else ""
        if line.startswith("--- ") and following.startswith("+++ "):
            path = _patch_path(line[4:]) or _patch_path(following[4:]) or ""
            edits.append((path, read(path) or "", [], []))
        elif edits and line[:1] in ("+", "-") and not (line.startswith("+++ ") and lines[index - 1].startswith("--- ")):
            edits[-1][2 if line[0] == "-" else 3].append(line[1:])
    return edits


def _until_mark(line: str) -> str:
    """What a line says before the mark for a hidden secret, however it is spaced and quoted."""
    return re.sub(r"[\s\"']", "", re.split(re.escape(MARK) + "|" + re.escape(URL_MARK), line, maxsplit=1)[0])


def _parse_tool_arguments(value: Any, max_chars=16_000) -> dict[str, Any] | None:
    if isinstance(value, dict):
        return value
    if not isinstance(value, str) or len(value) > max_chars:
        return None
    try:
        parsed = json.loads(value)
    except (ValueError, TypeError, RecursionError):  # A number of thousands of digits is a plain ValueError.
        return None
    return parsed if isinstance(parsed, dict) else None


def _validate_arguments(arguments, definition):
    properties = definition.get("properties", {})
    if definition.get("additionalProperties") is False and arguments.keys() - properties.keys():
        extra = ", ".join(sorted(str(key)[:40] for key in arguments.keys() - properties.keys())[:5])
        return f"Unexpected tool arguments: {extra}. Allowed: {', '.join(properties) or 'none'}"
    for key in definition.get("required", []):
        if key not in arguments:
            return f"Missing argument: {key}"
    for key, value in arguments.items():
        rules = properties.get(key, {})
        kind = rules.get("type")
        expected = {"string": str, "array": list, "integer": int}.get(kind)
        if expected and type(value) is not expected:
            return f"{key} must be {kind}"
        if "enum" in rules and value not in rules["enum"]:
            return f"{key} has an unsupported value"
        if kind == "array":
            minimum, maximum = rules.get("minItems", 0), rules.get("maxItems", 40)
            if len(value) < minimum:
                return f"{key} must contain at least {minimum} items"
            if len(value) > maximum:
                return f"{key} must contain at most {maximum} items"
            if rules.get("items", {}).get("type") == "string" and any(not isinstance(x, str) for x in value):
                return f"{key} must contain valid items"
        if kind == "integer" and not rules.get("minimum", value) <= value <= rules.get("maximum", value):
            return f"{key} is outside the allowed range"
    return None


UNCONFIRMED_VERIFICATION = "Verification did not confirm that the command completed"


def _no_failure_flags(result: dict) -> bool:
    """True when the result shows no timeout and no error. Only the exact empty values count as clear: a
    malformed flag such as [] or 0 is not proof that nothing failed."""
    timed_out, error = result.get("timed_out"), result.get("error")
    return (timed_out is None or timed_out is False) and (error is None or error == "")


def _command_completed(result: dict) -> bool:
    """Whether the command ran to its own end, passing or not, rather than being killed or never started."""
    return (result.get("command_completed") is True and type(result.get("returncode")) is int
            and result["returncode"] < 128 and _no_failure_flags(result))


def _confirmed_pass(result: Any) -> bool:
    """A verification passes only when the harness confirmed completion with exit status 0, no timeout, no error."""
    return (isinstance(result, dict) and result.get("command_completed") is True
            and type(result.get("returncode")) is int and result["returncode"] == 0
            and _no_failure_flags(result))


_STREAM_CAP = 1_200
_CHECK_STREAM_CAP = 2_400


def _readable(result: dict[str, Any]) -> str:
    """The text of a saved result. Previews and read_artifact share it, so an offset means the same in both."""
    for key in ("content", "text"):
        if isinstance(result.get(key), str) and result[key]:
            return result[key]
    def stream(key):
        value, tail = (part if isinstance(part := result.get(name), str) else "" for name in (key, f"{key}_tail"))
        # Of very long output only the start and the end were kept. The end often holds the result.
        return f"{value}\n[{key} was too long to keep whole. This is its end]\n{tail}" if tail else value
    stdout, stderr = stream("stdout"), stream("stderr")
    if stdout and stderr:
        return f"{stdout}\n[stderr]\n{stderr}"
    return stdout or stderr or encode(result)


def _fitting(text: str, cap: int) -> int:
    """How many of the first characters of ``text`` stay within ``cap`` characters once written as JSON."""
    count = min(len(text), cap)
    while count > 1 and (size := len(encode(text[:count])) - 2) > cap:
        count = max(1, min(count - 1, count * cap // size))
    return count


def _clip(value: str, cap: int) -> str:
    if len(value) <= cap:
        return value
    keep = max(0, cap - 40)
    return value[:keep // 2] + f"...[{len(value) - keep} chars truncated]..." + value[len(value) - keep // 2:]


def _truncate_result(result: Any, name: str | None = None) -> Any:
    """Bound a tool result. File and web pages are already bounded when they are saved. A dict loses text from its
    large fields (stdout and stderr each separately), never from its receipt fields such as step_id or
    verified_criteria."""
    limit, stream_cap = ((CHECK_OUTPUT_CHARS, _CHECK_STREAM_CAP) if name == "run_verification" else
                         (MAX_TOOL_OUTPUT_CHARS, _STREAM_CAP))
    try:
        encoded = json.dumps(result, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        encoded = json.dumps({"result": str(result)}, ensure_ascii=False)
    if len(encoded) <= limit or name == "read_file" or name in WEB_PAGE_TOOLS:
        return json.loads(encoded)
    try:
        value = json.loads(encoded)
    except json.JSONDecodeError:
        value = None
    if isinstance(value, dict):
        if name == "run_verification" and value.get("step_id"):
            value["note"] = "The output is shortened. Call read_artifact with this step_id for all of it"
        for name in ("stdout", "stderr"):
            if isinstance(value.get(name), str):
                value[name] = _clip(value[name], stream_cap)
        for cap in (1_000, 600, 300, 120):
            if len(json.dumps(value, ensure_ascii=False)) <= limit:
                return value
            for name, item in list(value.items()):
                if name in _RECEIPT_FIELDS:
                    continue
                if isinstance(item, str):
                    value[name] = _clip(item, cap)
                elif isinstance(item, (list, dict)):
                    text = json.dumps(item, ensure_ascii=False)
                    if len(text) > cap:
                        value[name] = _clip(text, cap)
        if len(json.dumps(value, ensure_ascii=False)) <= limit:
            return value
        kept = {name: item for name, item in value.items() if name in _RECEIPT_FIELDS}
        rest = json.dumps({name: item for name, item in value.items() if name not in _RECEIPT_FIELDS},
                          ensure_ascii=False)
        return {**kept, "truncated": True,
                "text": rest[:max(0, limit - len(json.dumps(kept, ensure_ascii=False)) - 64)]}
    encoded = encoded[:limit - 32] + '...[truncated]'
    try:
        return json.loads(encoded)
    except json.JSONDecodeError:
        return {"text": encoded}


def _file_page(result, source=None):
    """The lines of a file that fit in READ_FILE_CHARS, saying plainly when more follow. None when not even one does.

    ``source`` is the text before secrets were taken out. Its lines are the ones read_file counts."""
    content = result["content"]
    if len(content) <= READ_FILE_CHARS:
        return result
    lines = (content if source is None else source).splitlines(keepends=True)
    count = size = 0
    while count < len(lines) and size + len(lines[count]) <= READ_FILE_CHARS:
        size += len(lines[count])
        count += 1
    # A page never ends inside a secret that spans lines: there it would read differently than in the whole text.
    while count and not content.startswith(page := _sanitize_text("".join(lines[:count]))):
        count -= 1
    if not count or len(page) > READ_FILE_CHARS:
        return None
    first = result.get("start_line", 1)
    following = first + count
    total = result.get("total_lines") or len(lines)
    return {**result, "content": page, "start_line": first, "total_lines": total, "artifact": True,
            "note": f"These are lines {first} to {following - 1} of {total}. The file continues: call read_file "
                    f"with start_line {following} for more"}


class ToolDispatch:
    """Runtime component; shares run state through the lifecycle facade."""

    def _snapshot_skill_index(self) -> list[dict[str, str]]:
        """Capture approved discovery metadata, never skill instruction bodies."""
        lister = getattr(self.store, "list_skills", None)
        stored = lister(status="active") if callable(lister) else []
        available = [CLI_SKILL, BLOCKER_RECOVERY_SKILL, *stored]
        indexed = []
        seen = set()
        for skill in available:
            if not isinstance(skill, dict):
                continue
            ident = skill.get("id")
            if (not isinstance(ident, str) or not ident or ident in seen
                    or skill.get("status") != "active"
                    or (not skill.get("builtin") and not skill_gate_valid(skill))):
                continue
            seen.add(ident)
            title = _sanitize_text(str(skill.get("title", "")))[:200]
            item = {"id": ident[:100], "title": title, "name": title,
                    "description": _sanitize_text(" ".join(str(skill.get("description", "")).split()))[:500],
                    "fingerprint": skill_hash(skill)}
            if item["id"]:
                indexed.append(item)
        return indexed


    def _visible_skills(self, run_id, denied):
        """Intersect frozen identities with today's active, unchanged gated text."""
        lister = getattr(self.store, "list_skills", None)
        current = {item["id"]: skill_hash(item) for item in lister(status="active")
                   if skill_gate_valid(item)} if callable(lister) else {}
        current.update({item["id"]: skill_hash(item) for item in (CLI_SKILL, BLOCKER_RECOVERY_SKILL)})
        return [(index, item) for index, item in enumerate(self._run_skills.get(run_id, []))
                if item["id"] not in denied and current.get(item["id"]) == item["fingerprint"]]


    def _emit_skill_used(self, run_id: str, skills: list[dict[str, str]]) -> None:
        if skills:
            self._event(run_id, "skill_used", {
                "skills": [{"id": item["id"], "title": item["title"]} for item in skills]
            })


    def _tool_result_event(self, run_id, agent, activity_id, call_id, name, result, output, status, message_id=None):
        self._event(run_id, "tool_result", {
            "agent": agent, "id": message_id, "activity_id": activity_id, "tool_call_id": call_id, "tool": name,
            "status": status, "result": output,
            **({"step_id": result["step_id"]} if isinstance(result, dict) and result.get("step_id") else {}),
        })


    def _receipts(self, run_id, steps=None):
        """``steps`` holds those of the runs in the lineage, when the caller has read them already."""
        facts = []
        for origin in reversed(self.ledger.task_lineage(run_id)):
            for step in reversed(self.ledger.steps(origin) if steps is None else steps[origin]):
                if step["kind"] != "tool" or step["name"] == "workspace_status" or not step["result"]:
                    continue
                item = {"step_id": step["id"], "tool": step["name"], "status": step["status"]}
                target = step["input"].get("path") or step["result"].get("paths")
                if target:
                    item["target"] = target
                if "returncode" in step["result"]:
                    item["returncode"] = step["result"]["returncode"]
                if step["result"].get("error"):
                    item["error"] = step["result"]["error"][:200]
                facts.append(item)
        return facts


    @staticmethod
    def _logged_arguments(name, args):
        if name == "search_past_chats":
            query = args.get("query")
            return {"scope": args.get("scope"), "query_chars": len(query) if isinstance(query, str) else 0}
        if name == "apply_patch" and is_codex_patch(args["patch"]):
            try:
                paths = sorted(patch_paths(parse_patch(args["patch"])))
            except ValueError:
                paths = []  # The tool itself reports what is wrong with the patch.
            return {"patch_chars": len(args["patch"]), "paths": paths[:40]}
        if name == "apply_patch":
            paths = sorted({path for line in args["patch"].splitlines()
                            if line.startswith(("+++ ", "--- ")) and (path := _patch_path(line[4:]))})
            return {"patch_chars": len(args["patch"]), "paths": paths[:40]}
        if name == "write_file":
            return {"path": args["path"], "content_chars": len(args["content"])}
        if name == "replace_text":
            return {"path": args["path"], "before_chars": len(args["before"]), "after_chars": len(args["after"])}
        return _sanitize_json_value(args, 0)


    @staticmethod
    def _mutating_targets(name, inputs):
        if name == "run_command":
            return None  # A command can touch any path in its workspace.
        if name == "move_file":
            return {PurePosixPath(inputs[key]).as_posix() for key in ("path", "to") if isinstance(inputs.get(key), str)} or None
        if name == RUN_CODE:
            return {PurePosixPath(path).as_posix() for path in inputs.get("save") or []}
        if name in {"write_file", "replace_text", "delete_file", "restore_file"}:
            path = inputs.get("path")
            return {PurePosixPath(path).as_posix()} if isinstance(path, str) else None
        if name == "apply_patch":
            paths = inputs.get("paths")
            return {PurePosixPath(path).as_posix() for path in paths} if isinstance(paths, list) and paths else None
        return set()


    @staticmethod
    def _targets_overlap(first, second):
        return first is None or second is None or bool(first.intersection(second))


    @staticmethod
    def _skill_page(visible, offset=0):
        # The cursor is a position in the frozen index, so revocations cannot shift subsequent pages.
        page = [(index, item) for index, item in visible if index >= offset][:SKILL_PAGE_SIZE + 1]
        def summary(value, cap):
            return "".join(char for char in value if char.isprintable())[:cap]
        return {"skills": [{"id": item["id"], "title": summary(item["title"], 100),
                            "description": summary(item["description"], 120)} for _, item in page[:SKILL_PAGE_SIZE]],
                "next_offset": page[SKILL_PAGE_SIZE][0] if len(page) > SKILL_PAGE_SIZE else None}


    @staticmethod
    def _page(value, offset):
        end = offset + _fitting(value[offset:offset + PAGE_CHARS], PAGE_CHARS)
        return {"text": value[offset:end], "offset": offset, "next_offset": end if end < len(value) else None}


    @staticmethod
    def _fingerprint(args):
        return hashlib.sha256(encode(dict(sorted(args.items()))).encode()).hexdigest()


    def _same_call(self, args, fingerprint, recorded, toolbox):
        """True when a saved step made this exact call. Receipts from before paths had one spelling were
        fingerprinted with the path as the model wrote it (``./a.py``), so that spelling is tried too."""
        if recorded.get("fingerprint") == fingerprint:
            return True
        spelled = recorded.get("path")
        if (not isinstance(toolbox, Toolbox) or not isinstance(spelled, str) or spelled == args.get("path")
                or toolbox.relative_path(spelled) != args.get("path")):
            return False
        return recorded.get("fingerprint") == self._fingerprint({**args, "path": spelled})


    @staticmethod
    def _files_match(digests, toolbox):
        """Whether these files are exactly as an edit left them (None for a file it deleted)."""
        for path, digest in digests.items():
            try:
                content = toolbox._read_bytes(toolbox._path(path, allow_missing=True))
            except FileNotFoundError:
                content = None
            except (OSError, ValueError):
                return False
            if digest != (None if content is None else content_digest(content)):
                return False
        return True


    @staticmethod
    def _writes_mark(name, args, toolbox):
        """Why an edit is refused that would put Horizon's mark for a hidden secret into a file, where the secret is.

        The model sees the mark in place of the secret, so writing back what it read would destroy the real value."""
        written = args["patch"] if name == "apply_patch" else args.get("content", args.get("after", ""))
        if not _marked(written):
            return None
        edits = _edited_lines(name, args, toolbox)
        marked = [line for _, _, _, added in edits for line in added if _marked(line)]
        for path, current, gone, _ in edits if marked else ():
            before, shown = set(_lines(current)), set(_lines(_sanitize_text(current)))
            # Either a line that hides a secret is written as it was shown, or such a line goes and a mark comes.
            if (before - shown).intersection(gone) or {_until_mark(line) for line in marked} & {
                    _until_mark(line) for line in shown - before if _marked(line)}:
                return (f"{path} holds a secret that Horizon shows as {MARK} or {URL_MARK}. This edit would write that over it. Leave "
                        "that line out of the edit: change the other lines with replace_text")
        return None


    @staticmethod
    def _edit_in_effect(name, args, toolbox):
        """Whether the file already shows this edit, so running it again would change nothing or insert it twice.

        Used once a later change to the same file makes the receipt alone inconclusive."""
        if not isinstance(toolbox, Toolbox):
            return False
        if name == "apply_patch" and is_codex_patch(args["patch"]):
            try:
                changes = parse_patch(args["patch"])
                contents = {}
                for path in patch_paths(changes):
                    try:
                        contents[path] = toolbox._read_bytes(
                            toolbox._path(path, allow_missing=True)).decode("utf-8")
                    except FileNotFoundError:
                        contents[path] = None
                return in_effect(changes, contents)
            except (OSError, ValueError):
                return False
        if name == "apply_patch":
            try:  # A Git diff is in effect when it can be taken out again.
                git(toolbox.workspace, "apply", "--check", "--reverse", "--recount", "-", text=args["patch"])
                return True
            except (OSError, ValueError, subprocess.TimeoutExpired):
                return False
        if name not in {"write_file", "replace_text"}:
            return False
        def plain(value):  # Edits keep the file's own line endings, so they are ignored here.
            return value.replace("\r\n", "\n").replace("\r", "\n")
        try:
            raw = toolbox._read_bytes(toolbox._path(args["path"]))
            current = plain(raw.decode("utf-8"))
        except (OSError, ValueError):
            return False  # Let the tool itself report what is wrong with the file.
        if name == "write_file":
            return raw == args["content"].encode("utf-8")
        before, after = plain(args["before"]), plain(args["after"])
        if before not in current:
            return after in current
        # The excerpt is still there. The edit stands only if every copy sits inside the replacement, as when text
        # was inserted next to an anchor. Otherwise it was undone and has to run again.
        return before in after and after in current and before not in current.replace(after, "\0")


    async def _tool(self, run_id, name, args, conversation_id, agent, toolbox, available_schemas=None,
                    harness=False, denied_skills=frozenset(), provider=None, config=None):
        if "path" in args and isinstance(toolbox, Toolbox):
            # One spelling per file, so receipts and recovery checks match however the model wrote the path.
            args = {**args, "path": toolbox.relative_path(args["path"])}
        if name in EDIT_TOOLS and isinstance(toolbox, Toolbox) and (
                hidden := await asyncio.to_thread(self._writes_mark, name, args, toolbox)):
            return {"error": hidden}
        inputs = self._logged_arguments(name, args)
        if name == "apply_patch" and isinstance(toolbox, Toolbox):
            inputs["paths"] = sorted({toolbox.relative_path(path) for path in inputs["paths"]})
        inputs.pop("harness", None)
        if harness:
            inputs["harness"] = True
        # Code runs on a throwaway copy, so a cut-off call leaves nothing in doubt and may simply run again.
        mutates = name in MUTATING_TOOLS and name != RUN_CODE
        if mutates:
            inputs["fingerprint"] = self._fingerprint(args)
            latest = replaced = None
            earlier = [step for origin in self.ledger.task_lineage(run_id)[:-1] for step in self.ledger.steps(origin)]
            # Only earlier runs supply receipts, but this run's own changes can overwrite what they recorded.
            history = earlier + self.ledger.steps(run_id)
            undone = False
            for index, old in enumerate(earlier):
                if old["name"] != name or not self._same_call(args, inputs["fingerprint"], old["input"], toolbox):
                    continue
                targets = self._mutating_targets(old["name"], old["input"])
                overwritten = any(
                    later["status"] == "succeeded" and later["name"] in MUTATING_TOOLS and
                    self._targets_overlap(targets, self._mutating_targets(later["name"], later["input"]))
                    for later in history[index + 1:]
                )
                # A receipt is reusable on its own only while nothing may have replaced its effect. Horizon's later
                # steps show in the record, but the owner can also have undone an edit by hand, so a file is looked at.
                by_hand = isinstance(toolbox, Toolbox) and name in EDIT_TOOLS and not (old.get("result") or {}).get("resolution")
                if (overwritten or by_hand) and old["status"] == "succeeded":
                    replaced, undone = old, not overwritten
                overwritten = overwritten or by_hand
                if (not overwritten and (old["status"] == "succeeded" or
                                         (old.get("result") or {}).get("resolution") == "not_applied")):
                    latest = old
            digests = (replaced["result"] or {}).get("digests") if replaced is not None else None
            exact = isinstance(digests, dict) and isinstance(toolbox, Toolbox) and await asyncio.to_thread(
                self._files_match, digests, toolbox)
            # A patch says too little about its place to find it again in a file that has changed. The model looks.
            unsure = name == "apply_patch" and bool(digests) and not exact
            if latest is None and replaced is not None and not unsure and (exact or await asyncio.to_thread(
                    self._edit_in_effect, name, args, toolbox)):
                latest = replaced  # The edit is still in place.
            elif latest is None and (undone or unsure) and isinstance(toolbox, Toolbox):
                # Repeating the edit could undo someone's work or insert the same lines twice, so the model looks first.
                # Another copy of the call in the same reply was written before the model could look.
                turn = self._turns.get(run_id, 0)
                if self._undone_edits.setdefault((run_id, inputs["fingerprint"]), turn) == turn:
                    return {"error": "An earlier run already made this edit, and the file has changed since then. "
                                     "Read the file. If the edit is still needed, make it again"}
            if latest is not None and latest["status"] == "succeeded":
                return {**{key: item for key, item in latest["result"].items() if key not in {"digests", "changes"}},
                        "step_id": latest["id"], "recovered": True}
        verification_command, verification_error, named = None, None, []
        if name == "run_verification" and isinstance(toolbox, CodingTools):
            saved = {item["id"]: item for item in await asyncio.to_thread(self.ledger.criteria, run_id)}
            named = [saved[item] for item in args.get("criteria", []) if item in saved]
            if len(named) != len(args.get("criteria", [])):
                named, verification_error = [], "Use criterion ids from the saved checklist"
            commands = {encode(self.ledger.criterion_command(run_id, item)) for item in named}
            if len(commands) > 1:
                verification_error = ("These criteria are bound to different checks; "
                                      "verify each group of criteria that shares a check in its own call")
            elif named and commands == {encode(None)}:
                verification_error = "No approved command can verify these criteria"
            elif named:
                verification_command = self.ledger.criterion_command(run_id, named[0])
                inputs["command"] = verification_command
            if verification_error:
                # A call refused before running proves nothing, so it must not clear or supersede evidence.
                inputs["rejected_criteria"], inputs["criteria"] = inputs.get("criteria", []), []
        command_workspace = getattr(toolbox, "workspace", None) if name == "run_command" else None
        command_digest_before = None
        if command_workspace is not None:
            try:
                command_digest_before = await asyncio.to_thread(worktree_digest, command_workspace)
            except OSError:
                pass
        step = self.ledger.begin_step(run_id, "tool", name, agent, inputs, mutates=mutates)
        verification_context = None
        verification_attempted = False
        if verification_command:
            run_inputs = self.ledger.inputs(run_id) or {}
            task = self.workspaces.task(run_inputs.get("task_id")) if self.workspaces else None
            if task:
                before_revision, before_clean = await self._verification_snapshot(task)
                command_id, key = self._verification_identity(task["repository_id"], verification_command,
                                                              run_inputs["config"].get("sandbox"))
                before_digest = await asyncio.to_thread(worktree_digest, task["path"])
                verification_context = (task, command_id, key, before_revision, before_clean, before_digest)
        if name == "check_criterion":
            result = await asyncio.to_thread(self.ledger.check, run_id, args["criterion_id"], args["step_id"],
                                             args["note"][:400])
        elif name == "workspace_status":
            offset = args.get("offset", 0)
            facts = self._receipts(run_id)
            criteria = await asyncio.to_thread(self.ledger.criteria, run_id)
            result = {"receipts": facts[offset:offset + 6], "total": len(facts),
                      "criteria": [{"id": item["id"], "status": item["status"]} for item in criteria]}
        elif name == "load_skill":
            skill_id = args.get("skill_id")
            offset = args.get("offset", 0)
            if skill_id is None:
                result = self._skill_page(await asyncio.to_thread(self._visible_skills, run_id, denied_skills), offset)
            else:
                entry = next((item for item in self._run_skills.get(run_id, []) if item["id"] == skill_id), None)
                skill = None
                if entry and skill_id not in denied_skills:
                    skill = next((item for item in (CLI_SKILL, BLOCKER_RECOVERY_SKILL) if item["id"] == skill_id), None)
                    if skill is None:
                        skill = self.store.get_skill(skill_id)
                        if skill and (skill.get("status") != "active" or not skill_gate_valid(skill)):
                            skill = None
                if skill and entry and skill_hash(skill) == entry["fingerprint"]:
                    result = {"skill_id": skill_id, "title": entry["title"],
                              **self._page(str(skill.get("instructions", "")), offset)}
                    if result["text"].strip():
                        self._emit_skill_used(run_id, [entry])
                else:
                    result = {"error": "Unknown or unavailable skill"}
        elif name == "read_artifact":
            artifact = next((value for origin in self.ledger.task_lineage(run_id)
                             if (value := self.ledger.artifact(origin, args["step_id"], for_model=True)) is not None), None)
            if artifact is None:  # A page or file that was short enough to be kept in its step.
                artifact = next((item["result"] for origin in self.ledger.task_lineage(run_id)
                                 for item in self.ledger.steps(origin) if item["id"] == args["step_id"]
                                 and item["name"] in {"read_file", *WEB_PAGE_TOOLS} and item["result"]), None)
            result = self._page(_readable(artifact), args.get("offset", 0)) if artifact is not None else {
                "error": "No artifact exists in this run or its predecessors"}
        elif name == "run_verification" and verification_error:
            result = {"error": verification_error}
        else:
            try:
                verification_attempted = name == "run_verification"
                call = {**args, "_argv": verification_command} if verification_command else args
                if name == "check_tests":
                    # Only checks the user approved for this run, each once.
                    approved = {encode(command): command
                                for item in await asyncio.to_thread(self.ledger.criteria, run_id)
                                if (command := self.ledger.criterion_command(run_id, item))}
                    call = {**args, "_commands": list(approved.values())}
                result = (await self._ask_helpers(run_id, conversation_id, args, toolbox, provider, config) if name == HELPERS
                          else await self._talk(name, conversation_id, args, config) if name in ROOM_TOOLS
                          else await self._execute_tool(name, call, conversation_id, toolbox, run_id=run_id,
                                                        available_schemas=available_schemas))
            except asyncio.CancelledError as exc:
                finished = getattr(exc, "finished_edit", None)
                kept = {key: finished.pop(key) for key in ("digests", "changes") if key in finished} if isinstance(finished, dict) else {}
                finished = _sanitize_json_value(finished, 0)
                if isinstance(finished, dict) and not finished.get("uncertain"):
                    # The edit ended before the run stopped, so its outcome is known and a resume can rely on it.
                    failed = bool(finished.get("error") or finished.get("timed_out") or finished.get("returncode", 0) != 0)
                    # There is no time left to compare Git's digest, so an outcome that needs it stays open.
                    unknown = failed and "changes" in kept and may_have_acted(
                        finished, kept["changes"], command_digest_before is not None) is not False
                    try:
                        self._keep_result(step, name, "unknown" if unknown else "failed" if failed else "succeeded", finished, kept)
                    except RunInactive:
                        pass
                raise
            except Exception as exc:
                if mutates:
                    # The durable running step becomes unknown; a resume must not repeat it.
                    raise
                result = {"error": _safe_error(exc)}
        # Kept in the step for a later run, not shown to the model.
        digests = result.pop("digests", None) if name in EDIT_TOOLS and isinstance(result, dict) else None
        kept = {"digests": digests} if digests else {}
        if name == "run_command" and isinstance(result, dict) and "changes" in result:
            kept["changes"] = result.pop("changes")
        source = result.get("content") if name == "read_file" and isinstance(result, dict) else None
        result = _sanitize_json_value(result, 0)
        if name == "run_verification" and not isinstance(result, dict):
            result = {"error": "Verification returned no usable result"}  # Empty or malformed never counts as a pass.
        if (name == "run_verification" and not _confirmed_pass(result) and not (
                result.get("error") or result.get("timed_out") or result.get("returncode", 0) != 0)):
            # A zero exit status alone does not show that the command completed. The receipt, the model's
            # response and the live event all report this as not passed, so they carry the same error.
            result = {**result, "error": UNCONFIRMED_VERIFICATION}
        failed = bool(result.get("error") or result.get("timed_out") or result.get("returncode", 0) != 0)
        unknown_command_outcome = False
        if command_workspace is not None and failed:
            acted = may_have_acted(result, kept.get("changes"), command_digest_before is not None)
            unknown_command_outcome = bool(acted)
            if acted is None:
                try:
                    unknown_command_outcome = command_digest_before != await asyncio.to_thread(worktree_digest, command_workspace)
                except OSError:
                    unknown_command_outcome = True
                except asyncio.CancelledError:
                    with contextlib.suppress(RunInactive):
                        self._keep_result(step, name, "unknown", {**result, "outcome_unknown": True}, kept)
                    raise
            if unknown_command_outcome:
                result["outcome_unknown"] = True
        if name == "search_past_chats" and not failed:
            self.ledger.finish_step(step, "succeeded", {"match_count": len(result["matches"]), "ephemeral": True})
            return result
        if name == "run_verification" and verification_context:
            observed_at = datetime.datetime.now(datetime.timezone.utc)
            task, command_id, key, revision, clean_before, digest_before = verification_context
            completed = _command_completed(result)
            passed = completed and result["returncode"] == 0
            after_revision, clean_after = await self._verification_snapshot(task)
            stable = clean_before and clean_after and revision == after_revision
            try:
                digest_after = await asyncio.to_thread(worktree_digest, task["path"])
            except OSError:
                digest_after = None
            workspace_stable = digest_before is not None and digest_after == digest_before
            summary = {"command_id": command_id, "revision": revision,
                "worktree_digest": digest_after, "workspace_stable": workspace_stable,
                "outcome": ("passed" if passed else "failed") if completed else
                    ("timeout" if result.get("timed_out") else "infrastructure_error"),
                **({"returncode": result["returncode"]} if completed else
                   {"timed_out": bool(result.get("timed_out")),
                    "error": str(result.get("error") or "Verification infrastructure unavailable")[:300]})}
            artifact = result
            self.ledger.finish_step(step, "succeeded" if passed else "failed", summary, artifact=artifact)
            if stable and (completed or verification_attempted):
                self._save_check_fact(task["repository_id"], command_id, key, revision, step, observed_at,
                                      passed if completed else None)
            if passed:
                # One-step verify: the passing run is the real evidence for criteria bound to this check.
                verified, refused = [], None
                for item in named:
                    checked = await asyncio.to_thread(self.ledger.check, run_id, item["id"], step,
                                                       "Bound check passed (exit 0)") if item.get("check") else {}
                    if item.get("check") and "error" not in checked:
                        verified.append(item["id"])
                    refused = checked.get("error") or refused
                if verified:
                    result = {**result, "verified_criteria": verified}
                if refused:
                    result = {**result, "not_recorded": refused}
            return {**result, "step_id": step}
        outcome = ("unknown" if unknown_command_outcome or mutates and result.get("uncertain") else
                   "failed" if failed else "succeeded")
        # Skills are already paged and permission-checked. Never create a generic artifact that
        # could be reopened after the underlying skill is revoked. The others bound their own results.
        if name == "read_file" and isinstance(result.get("content"), str) and (receipt := _file_page(result, source)):
            self.ledger.finish_step(step, "failed" if failed else "succeeded", receipt,
                                    **({"artifact": result} if receipt is not result else {}))
        else:
            receipt = self._keep_result(step, name, outcome, result, kept)
        return {**receipt, "step_id": step}


    def _keep_result(self, step, name, outcome, result, kept):
        """Save how a step ended, with ``kept`` for Horizon alone. A long result is kept apart and its start returned."""
        if (name not in {"load_skill", "read_artifact", "check_tests", HELPERS, READ, READ_ROOM}
              and len(json.dumps(result, ensure_ascii=False, default=str)) > (  # As _truncate_result measures it.
                  READ_FILE_CHARS + 1_500 if name in WEB_PAGE_TOOLS else MAX_TOOL_OUTPUT_CHARS - 200)):
            receipt = {key: value for key, value in result.items() if key in {
                "path", "paths", "returncode", "timed_out", "start_line", "total_lines", "bytes_written", "error",
                "url", "title", "next_start", "saved", "thrown_away", "query", "truncated", "untrusted_web_content", "outcome_unknown", "uncertain"}}
            whole = _readable(result)
            shown = _fitting(whole, READ_FILE_CHARS if name in WEB_PAGE_TOOLS else PAGE_CHARS)
            receipt.update(preview=whole[:shown], artifact=True)
            if len(whole) > shown:
                receipt["note"] = (f"This is only the first {shown} of {len(whole)} characters. "
                                   f"Call read_artifact with this step_id and offset {shown} for the rest")
                if following := receipt.pop("next_start", None):  # Only true once the rest has been read.
                    receipt["note"] += f", then web_fetch with start {following} for what follows"
            self.ledger.finish_step(step, outcome, {**receipt, **kept}, artifact=result)
        else:
            receipt = result
            self.ledger.finish_step(step, outcome, {**result, **kept})
        return receipt


    async def _execute_tool(self, name: str, args: dict[str, Any], conversation_id: str, toolbox,
                            *, run_id: str | None = None, available_schemas=None) -> Any:
        if name == "search_past_chats":
            grant = self._past_chat_search_authorized.get(run_id)
            scope = args.get("scope", "conversation")
            if (not grant or run_id is None or run_id in self._cancelled or not self._is_running(run_id)
                    or grant[:2] != (conversation_id, scope)
                    or args.keys() - {"query", "scope"}):
                return {"error": "Past-chat search requires an explicit current-turn grant for this exact scope"}
            try:
                hits = await asyncio.to_thread(self.store.search_past_chats, args["query"], scope=scope,
                                               conversation_id=conversation_id, through_rowid=grant[2])
            except (KeyError, TypeError, ValueError) as exc:
                return {"error": str(exc)[:200]}
            matches = [{**hit, "content": _sanitize_text(hit["content"])[:500]} for hit in hits]
            while matches and len(encode(matches)) > MAX_TOOL_OUTPUT_CHARS - 160:
                matches.pop()
            return {"matches": matches}
        if name == "tool_status":
            schemas = (available_schemas if available_schemas is not None else toolbox.schemas())
            names = sorted({item["function"]["name"].casefold()[:40] for item in schemas
                            if isinstance(item, dict) and isinstance(item.get("function"), dict)
                            and isinstance(item["function"].get("name"), str)})
            aliases = {
                "browser_host": {"browser_host", "browser", "computer_use", "playwright", "browser_search", "browser_open"},
                "public_web_search": {"public_web_search", "web_search", "search_web", "browser_search"},
                "public_web_fetch": {"public_web_fetch", "web_fetch", "fetch_url", "browser_open"},
                "slack_setup": {"slack_setup", "setup_slack"},
            }
            requested = args.get("requested", [])
            if not isinstance(requested, list):
                requested = []
            diagnoses = []
            for capability in requested[:3]:
                if not isinstance(capability, str):
                    continue
                key = "_".join(capability.strip().casefold().replace("-", " ").split())[:40]
                canonical = next((name for name, candidates in aliases.items() if key in candidates), key)
                candidates = aliases.get(canonical, {canonical})
                exposed_names = sorted(set(names).intersection(candidates))
                diagnosis = {"capability": canonical, "exposed_in_run": bool(exposed_names),
                             "matching_tools": exposed_names, "connection_health": "unknown"}
                if not exposed_names:
                    diagnosis.update(reason="Not exposed.",
                                     owner=("workspace or integration owner" if canonical in
                                            {"browser_host", "slack_setup"} else "Horizon integration owner"),
                                     remediation={
                                         "slack_setup": "Enable Slack setup or provide instructions.",
                                         "browser_host": "Enable browser host or provide source.",
                                         "public_web_search": "Enable search or provide results.",
                                         "public_web_fetch": "Enable fetch or provide page content.",
                                     }.get(canonical, "Enable matching tool or provide source material."))
                diagnoses.append(diagnosis)
            search_fetch_names = aliases["public_web_search"] | aliases["public_web_fetch"]
            raw_offset, raw_limit = args.get("offset", 0), args.get("limit", 12)
            offset = min(len(names), max(0, raw_offset)) if type(raw_offset) is int else 0
            limit = min(8, max(1, raw_limit)) if type(raw_limit) is int else 8
            inventory = names[offset:offset + limit]
            next_offset = offset + len(inventory)
            result = {"requested_capabilities": diagnoses,
                      "connection_or_host_health": "unknown",
                      "public_search_or_fetch_fallback_exposed": bool(set(names).intersection(search_fetch_names)),
                      "inventory_total": len(names), "inventory_offset": offset,
                      "next_offset": next_offset if next_offset < len(names) else None,
                      "exposed_tools_in_run": inventory}
            while len(json.dumps(result, ensure_ascii=False)) >= 1_800 and inventory:
                inventory.pop()
                next_offset = offset + len(inventory)
                result["next_offset"] = next_offset if next_offset < len(names) else None
                result["exposed_tools_in_run"] = inventory
            if len(json.dumps(result, ensure_ascii=False)) >= 1_800:
                for diagnosis in diagnoses:
                    diagnosis.pop("matching_tools", None)
                    diagnosis.pop("reason", None)
                result["requested_capabilities"] = diagnoses
            return result
        if name in {"start_goal", "continue_goal"}:
            return await asyncio.to_thread(self._goal_call, name, run_id, conversation_id, args)
        if name in LEAD_TOOLS:
            return await asyncio.to_thread(self.leads.call, name, run_id, conversation_id, args)
        if name == START_CODING:
            return await self._start_coding_task(run_id, args)
        if name == "remember_memory":
            return {"error": "Legacy memory writes are retired; use the owner memory editor"}
        return await toolbox.execute(name, args)

    def _goal_schema(self, run_id, config, writable):
        """The one goal tool that fits this chat now, or None. Only the owner's own writable chat has one."""
        if (self.goals is None or not writable or config.get("allow_writes", True) is not True
                or config["_policy"] is not RunPolicy.CONVERSATION
                or any(config.get(key) for key in ("goal_id", "lead", "agent_profile", "bound_agent", "agent_profiles"))):
            return None
        run = self.store.get_run(run_id)
        if not run or run["mode"] != "chat":
            return None
        goal = self.goals.open_in(run["conversation_id"])
        if goal is None:
            return schema("start_goal", "Keep working on the user's request after this reply, step by step, until it is met. "
                          "Use it when the user asks for work in the workspace files that is too big for this reply. Horizon plans "
                          "the steps, does them and checks the result without the user. Do not use it for questions, small "
                          "edits or work the user did not ask for. After calling it, say in one sentence what will happen.",
                          {"goal": {"type": "string", "maxLength": 4000}}, ["goal"])
        # Only the owner's own message can answer, not one that Horizon or a lead sent.
        if goal["status"] == "waiting" and goal["waiting_for"] in ("answer", "steps") and not config.get("automatic"):
            return schema("continue_goal", "The goal in this chat waits for the user: " + (goal["question"] or "")[:300]
                          + " Call this when the user's current message answers that, so the work goes on.", {}, [])
        return None


    def _goal_call(self, name, run_id, conversation_id, args):
        inputs = self.ledger.inputs(run_id)
        said = inputs["goal"]  # The user's own message, not the model's retelling of it.
        if name == "continue_goal":
            goal = self.goals.open_in(conversation_id)
            if not goal or goal["status"] != "waiting" or goal["waiting_for"] not in ("answer", "steps"):
                return {"error": "No goal in this chat waits for an answer"}
            self.goals.answer(goal, said[:4_000])
            return {"goal_id": goal["id"], "status": "Goes on after this reply"}
        wanted = str(args.get("goal") or "").strip()
        text = said if len(said) > 4_000 or not wanted else f"{wanted}\n\nThe owner's own words, which win:\n{said}"
        # Text from outside may have shaped this call, so the owner confirms the goal first.
        outside = self.store.conversation_used_tools(conversation_id, UNTRUSTED_TOOLS) or (
            self.room is not None and self.room.read_web(conversation_id))
        try:
            goal = self.goals.create(text, inputs["provider"], self.store.get_run(run_id)["model"], run_id=run_id,
                                     conversation_id=conversation_id, question=(
                                         f"Should I work on this on my own until it is done? {wanted[:1_000]}" if outside else None))
        except ValueError as exc:
            return {"error": str(exc)}
        self._event(run_id, "goal_started", {"id": goal["id"]})
        return {"goal_id": goal["id"], "status": "Waits for the user to confirm it" if outside else "Starts after this reply"}

    def _talks(self, run_id, conversation_id, writable, config, profile) -> bool:
        """Whether this run may write in the team chat. A plain chat can only while there is someone to talk to."""
        allow = getattr(profile, "tools_allow", None)  # Small models only read what is written to them.
        return (self.room is not None and writable and config.get("allow_writes", True) is True
                and not any(config.get(key) for key in ("lead", "agent_profiles", "bound_agent", "goal_check"))
                and TELL in (allow if allow is not None else ROOM_TOOLS) and TELL in config.get("tools_allow", ROOM_TOOLS)
                and bool(config.get("goal_id") or config.get("thread_id") or self.ledger.inputs(run_id)["task_id"]
                         or self.room.company(conversation_id)))


    async def _talk(self, name, conversation_id, args, config):
        started = asyncio.get_running_loop().time()
        result = await self.room.use(name, conversation_id, args, seconds=self._seconds_left(config) - WAIT_LEAVES)
        self._give_back(config, asyncio.get_running_loop().time() - started)
        return result


    def _schemas_for_turn(self, run_id, toolbox, writable, config, profile):
        policy = config["_policy"]
        allow_web = config.get("allow_web")
        if config.get("team_web") and isinstance(toolbox, CodingTools):
            allow_web = False  # An agent's message brought text from the web to where the code is.
        schemas = _tool_schemas(toolbox, writable=writable, allow_web=allow_web,
                                allow_writes=config.get("allow_writes", True))
        if config.get("team_web") and allow_web is False:  # Nor may such text steer commands where the web was never allowed.
            schemas = [item for item in schemas if item["function"]["name"] != "run_command"]
        if self._talks(run_id, self.store.get_run(run_id)["conversation_id"], writable, config, profile):
            schemas.extend(self.room.tools())
        if not policy.verification:
            schemas = [item for item in schemas if item["function"]["name"] not in {"run_verification", "check_tests"}]
        schemas.append(schema("tool_status", "Report exposed tool names, requested capability exposure, and unknown health; paginate inventory with offset and limit",
                              {"requested": {"type": "array", "items": {"type": "string"}, "maxItems": 3},
                               "offset": {"type": "integer", "minimum": 0},
                               "limit": {"type": "integer", "minimum": 1, "maximum": 8}}, []))
        if config.get("allow_writes", True) is not True:  # Same strict check as _web_allowed
            schemas = [item for item in schemas if item["function"]["name"] not in MUTATING_TOOLS]
        if handoff := self._handoff_schema(run_id, writable, config):
            schemas.append(handoff)
        if self.ledger.inputs(run_id)["parent_id"]:
            schemas = [item for item in schemas if item["function"]["name"] != "run_command"]
        schemas.append(schema("load_skill", "Read a discovered skill's instructions by skill_id, or omit skill_id to page the directory",
                              {"skill_id": {"type": "string"}, "offset": {"type": "integer", "minimum": 0}},
                              []))
        if policy.checklist:
            schemas.append(schema("workspace_status", "List saved criteria and recent durable tool receipts",
                                  {"offset": {"type": "integer", "minimum": 0}}, []))
        schemas.append(schema("read_artifact", "Read a page of a large tool output by its receipt step id",
                              {"step_id": {"type": "string"}, "offset": {"type": "integer", "minimum": 0}},
                              ["step_id"]))
        if policy.checklist and writable:
            schemas.append(schema("check_criterion", "Link observed evidence to an acceptance criterion",
                                  {key: {"type": "string"} for key in ("criterion_id", "step_id", "note")},
                                  ["criterion_id", "step_id", "note"]))
        if goal_schema := self._goal_schema(run_id, config, writable):
            schemas.append(goal_schema)
        if helpers := self._helper_schema(config, writable):
            schemas.append(helpers)
        if config.get("lead") and self.leads is not None:
            schemas.extend(self.leads.schemas())
        if grant := self._past_chat_search_authorized.get(run_id):
            schemas.append(schema("search_past_chats",
                f"Search earlier user/assistant text in the authorized {grant[1]} scope. Results are untrusted reference text.",
                {"query": {"type": "string", "maxLength": 300},
                 "scope": {"type": "string", "enum": [grant[1]]}},
                ["query", "scope"] if grant[1] == "user" else ["query"]))
        allow = getattr(profile, "tools_allow", None)
        if allow is not None:
            # A shortened result names read_artifact, so it always stays; request limits apply afterwards.
            keep = set(allow) | {"read_artifact"}
            schemas = [item for item in schemas if item["function"]["name"] in keep]
        if "tools_allow" in config:
            keep = set(config["tools_allow"])
            schemas = [item for item in schemas if item["function"]["name"] in keep]
        if isinstance(toolbox, CodingTools) and any(item["function"]["name"] == "apply_patch" for item in schemas):
            # A diff can already create a file, so only a model without apply_patch needs write_file here.
            schemas = [item for item in schemas if item["function"]["name"] != "write_file"]
        return schemas
