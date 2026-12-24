"""The patch format Codex models are trained to write ("*** Begin Patch"), as an alternative to a Git diff.

It has no line numbers: each change names its place by the lines around it, and optionally by an ``@@`` line that
says which class or function it is in. This module only reads patches and works out the new file contents.
``CodingTools`` decides which files may be touched and does the writing.
"""
import re
from dataclasses import dataclass, field
from pathlib import PurePosixPath

BEGIN, END = "*** Begin Patch", "*** End Patch"
HEADERS = {"*** Add File: ": "add", "*** Update File: ": "update", "*** Delete File: ": "delete"}
MOVE, END_OF_FILE = "*** Move to: ", "*** End of File"
LINE_NUMBERS = re.compile(r"-\d+(?:,\d+)? \+\d+(?:,\d+)? @@")


@dataclass
class Chunk:
    anchors: list[str] = field(default_factory=list)
    lines: list[tuple[str, str]] = field(default_factory=list)  # (" ", "-" or "+", text)
    at_end: bool = False

    def before(self):
        return [text for mark, text in self.lines if mark != "+"]

    def after(self):
        return [text for mark, text in self.lines if mark != "-"]


@dataclass
class FileChange:
    kind: str
    path: str
    move_to: str | None = None
    content: str = ""
    chunks: list[Chunk] = field(default_factory=list)


def is_codex_patch(patch):
    return patch.lstrip().startswith(BEGIN)


def _path(raw):
    raw = raw.strip()
    if not raw:
        raise ValueError("Patch has a file header without a path")
    return PurePosixPath(raw).as_posix()


def parse_patch(patch):
    lines = [line.removesuffix("\r") for line in patch.strip().split("\n")]
    if lines[0].rstrip() != BEGIN or len(lines) < 2 or lines[-1].rstrip() != END:
        raise ValueError(f"Patch must start with '{BEGIN}' and end with '{END}'")
    changes = []
    current = chunk = None
    for line in lines[1:-1]:
        header = next((item for item in HEADERS if line.startswith(item)), None)
        if header:
            current, chunk = FileChange(HEADERS[header], _path(line[len(header):])), None
            changes.append(current)
        elif current is None:
            if line.strip():
                raise ValueError("Patch must name a file first: '*** Add File: ', '*** Update File: ' or '*** Delete File: '")
        elif current.kind == "add":
            if not line.startswith("+"):
                raise ValueError(f"Every line of the new file {current.path} must start with '+'")
            current.content += line[1:] + "\n"
        elif current.kind == "delete":
            if line.strip():
                raise ValueError(f"Nothing may follow '*** Delete File: {current.path}'")
        elif line.startswith(MOVE) and not current.chunks and not current.move_to:
            current.move_to = _path(line[len(MOVE):])
        elif line.rstrip() == END_OF_FILE:
            if chunk is None:
                raise ValueError(f"'{END_OF_FILE}' must follow a change to {current.path}")
            chunk.at_end = True
        elif line.startswith("@@"):
            if chunk is None or chunk.lines:
                chunk = Chunk()
                current.chunks.append(chunk)
            anchor = line[2:].strip()
            if anchor and not LINE_NUMBERS.match(anchor):  # Line numbers borrowed from a Git diff say nothing here.
                chunk.anchors.append(anchor)
        elif not line or line[0] in " +-":
            if chunk is None or chunk.at_end:
                chunk = Chunk()
                current.chunks.append(chunk)
            chunk.lines.append((line[0], line[1:]) if line else (" ", ""))
        else:
            raise ValueError(f"Lines in the change to {current.path} must start with ' ', '+', '-' or '@@': {line[:80]!r}")
    if not changes:
        raise ValueError("No patch changes")
    for change in changes:
        # A chunk of unchanged lines is allowed: it has to match, and places the chunks after it.
        change.chunks = [chunk for chunk in change.chunks if any(mark != " " or text for mark, text in chunk.lines)]
        if change.kind == "update" and not change.chunks and not change.move_to:
            raise ValueError(f"The change to {change.path} is empty")
    return changes


def patch_paths(changes):
    """Every file the patch touches, once each. A move lists its new file first, so it is written before the old goes."""
    return list(dict.fromkeys(path for change in changes for path in (change.move_to, change.path) if path))


DECLARATION = re.compile(r"(?:(?:export|default|public|private|protected|static|async|pub)\s+)*"
                         r"(?:def|class|function|func|fn|interface|struct|enum|impl)\b")


def _scope_end(lines, start):
    """Where the class or function on this ``@@`` line ends: at the next one beside or above it."""
    def indent(line):
        return len(line) - len(line.lstrip())
    if not DECLARATION.match(lines[start].strip()):
        return len(lines)
    return next((index for index in range(start + 1, len(lines))
                 if indent(lines[index]) <= indent(lines[start]) and DECLARATION.match(lines[index].strip())), len(lines))


def _find(lines, edits, start, end, chunk, path):
    """Where the unchanged and removed lines of ``edits`` start, at or after ``start``. An exact match wins over one
    that ignores trailing spaces. Every changed line has to come before ``end``; the lines after them may go past it."""
    wanted = [text for mark, text in edits if mark != "+"]
    changed = max((index for index, (mark, _) in enumerate(edits) if mark != " "), default=0)
    reach = max(1, sum(mark != "+" for mark, _ in edits[:changed + 1]))
    last = min(len(lines) - len(wanted), end - reach)
    if chunk.at_end:
        last = len(lines) - len(wanted)
        if last > end - reach:
            return None
    for clean in (lambda text: text.removesuffix("\r"), str.rstrip):
        target = [clean(text) for text in wanted]
        found = [index for index in ([last] if chunk.at_end else range(start, last + 1))
                 if index >= start and [clean(text) for text in lines[index:index + len(wanted)]] == target]
        if len(found) > 1 and not chunk.anchors:
            raise ValueError(f"The lines to change in {path} occur {len(found)} times; add more surrounding lines, "
                             "or an '@@' line naming the class or function they are in")
        if found:
            return found[0]
    return None


def _update(content, change):
    final_newline = not content or content.endswith("\n")
    lines = content.removesuffix("\n").split("\n") if content else []
    ending = "\r" if lines and lines[0].endswith("\r") else ""
    if not final_newline:
        lines[-1] += ending  # So a line added after it still leaves it with the file's own line ending.
    cursor = 0
    for chunk in change.chunks:
        end = len(lines)
        for anchor in chunk.anchors:  # Each names something inside the one before it.
            cursor = next((index for index in range(cursor, end) if lines[index].strip() == anchor), None)
            if cursor is None:
                raise ValueError(f"The line '@@ {anchor[:120]}' was not found in {change.path}; read the file again")
            end = min(end, _scope_end(lines, cursor))
        edits, before = chunk.lines, chunk.before()
        if before:
            start = _find(lines, edits, cursor, end, chunk, change.path)
            if start is None and edits[-1] == (" ", ""):  # A blank line before the next header is not part of the file.
                edits, before = edits[:-1], before[:-1]
                start = _find(lines, edits, cursor, end, chunk, change.path) if before else None
            if start is None:
                raise ValueError(f"The lines to change were not found in {change.path}, or its changes are not in file "
                                 f"order; read the file again. First line: {next(filter(str.strip, before), '')[:120]!r}")
        elif chunk.at_end and end < len(lines):
            raise ValueError(f"The end of {change.path} is not inside '@@ {chunk.anchors[-1][:120]}'")
        else:
            start = cursor + 1 if chunk.anchors and not chunk.at_end else len(lines)
        position, replacement = start, []
        for mark, text in edits:
            if mark == "+":
                replacement.append(text + ending)
                continue
            if mark == " ":
                replacement.append(lines[position])  # Unchanged lines keep the file's own spacing.
            position += 1
        lines[start:position] = replacement
        cursor = start + len(replacement)
    if not lines:
        return ""
    text = "\n".join(lines)
    return text + "\n" if final_newline else text.removesuffix("\r")


def apply_changes(changes, contents):
    """New contents by path (None for a deleted file), given the current ones (None for a missing file)."""
    files = dict(contents)
    for change in changes:
        path, existing = change.path, files[change.path]
        if change.kind == "add":
            if existing is not None:
                raise ValueError(f"{path} already exists; change it with '*** Update File: '")
            files[path] = change.content
            continue
        if existing is None:
            raise ValueError(f"{path} does not exist")
        if change.kind == "delete":
            files[path] = None
            continue
        updated = _update(existing, change)
        if change.move_to and change.move_to != path:
            if files[change.move_to] is not None:
                raise ValueError(f"{change.move_to} already exists")
            files[path], files[change.move_to] = None, updated
        else:
            files[path] = updated
    if files == contents:
        raise ValueError("No patch changes")
    return files


def in_effect(changes, contents):
    """Whether the files already show this patch. Unlike a Git diff, a change that only adds lines still matches
    after it was applied, so running it again could add them twice."""
    final = {}
    for change in changes:
        moved = change.move_to and change.move_to != change.path
        if moved and contents[change.path] is not None:
            return False
        final.setdefault(change.move_to if moved else change.path, []).append(change)
    for path, steps in final.items():
        content = contents[path]
        if steps[-1].kind == "delete":
            if content is not None:
                return False
            continue
        if content is None:
            return False
        content = content.replace("\r\n", "\n")
        if steps[-1].kind == "add":
            if content != steps[-1].content:
                return False
            continue
        text = f"\n{content}\n"
        for chunk in (chunk for step in steps for chunk in step.chunks):
            before, after = ("".join(f"{line}\n" for line in part) for part in (chunk.before(), chunk.after()))
            before, after = before and "\n" + before, after and "\n" + after
            if not before or before not in text:
                if after not in text:
                    return False
            elif not (before in after and after in text and before not in text.replace(after, "\0")):
                return False
    return True
