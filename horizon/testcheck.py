"""Small deliberate faults in a Python file, to see whether its tests notice them (mutation testing).

A passing check says nothing about what the tests leave out. Each fault here is one change of the kind people make by
mistake. A fault that no test notices points at behaviour nobody tests, or at a change that makes no difference.
"""
from __future__ import annotations

import ast
import codecs
import copy
import os
import tokenize
from collections.abc import Iterable, Iterator
from pathlib import Path, PurePosixPath
from typing import NamedTuple

MAX_SHOWN = 110  # Characters of code shown before and after a fault.
MAX_FOUND = 5_000  # One statement, such as a long table, can hold more faults than anyone would try.

_COMPARE = {ast.Lt: ast.LtE, ast.LtE: ast.Lt, ast.Gt: ast.GtE, ast.GtE: ast.Gt, ast.Eq: ast.NotEq, ast.NotEq: ast.Eq,
            ast.In: ast.NotIn, ast.NotIn: ast.In, ast.Is: ast.IsNot, ast.IsNot: ast.Is}
_ARITHMETIC = {ast.Add: ast.Sub, ast.Sub: ast.Add, ast.Mult: ast.FloorDiv, ast.Div: ast.Mult, ast.FloorDiv: ast.Mult,
               ast.Mod: ast.FloorDiv}


def is_test(path: str) -> bool:
    """Whether a workspace path is a test or a helper of tests, by the usual names."""
    name = PurePosixPath(path)
    return (name.name.startswith("test_") or name.stem.endswith("_test") or name.name == "conftest.py"
            or any(part in ("test", "tests") for part in name.parts[:-1]))


def tested_sources(root: Path, tests: Iterable[str]) -> list[str]:
    """The workspace's own Python files that these test files import, those named like a test first."""
    found: dict[str, bool] = {}
    for test in tests:
        for path, name, _ in _imported(root, test):
            for file in _defining(root, path, name, set()):
                if not is_test(file):
                    found[file] = found.get(file, False) or PurePosixPath(file).stem in PurePosixPath(test).stem
    # Those that only pass names on come last, because the caller looks at a few files only.
    return sorted(found, key=lambda path: (not found[path], PurePosixPath(path).name == "__init__.py"))


def _defining(root: Path, path: str, name: str | None, seen: set) -> Iterator[str]:
    """This file, and when it is a package that only passes the name on, the modules it comes from."""
    if (path, name) in seen:
        return
    seen.add((path, name))
    yield path
    if PurePosixPath(path).name != "__init__.py":
        return
    for inner, taken, passed in _imported(root, path):
        if name in (None, "*") or passed == name:
            yield from _defining(root, inner, taken, seen)
        elif passed == "*":
            yield from _defining(root, inner, name, seen)


def _imported(root: Path, file: str) -> Iterator[tuple[str, str | None, str | None]]:
    """The workspace files that this file imports, each with the name it takes from there and the name it gives that,
    or None for the whole module."""
    try:
        tree = ast.parse((root / file).read_bytes())
    except (OSError, SyntaxError, ValueError, RecursionError):
        return
    folder = PurePosixPath(file).parent
    bases = [PurePosixPath("."), PurePosixPath("src"), folder]
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules = [(bases, item.name, None, item.asname) for item in node.names]
        elif isinstance(node, ast.ImportFrom):
            # "from package import module" can name a file too.
            start = [folder.joinpath(*[".."] * (node.level - 1))] if node.level else bases
            own = [node.module] if node.module else []
            modules = [(start, ".".join([*own, item.name]), None, item.asname or item.name) for item in node.names]
            modules += [(start, name, item.name, item.asname or item.name) for name in own for item in node.names]
        else:
            continue
        for places, module, name, known_as in modules:
            for place in places:
                stem = place.joinpath(*module.split("."))
                options = [os.path.normpath(item) for item in (f"{stem}.py", stem / "__init__.py")]
                path = next((item for item in options if not item.startswith("..") and (root / item).is_file()), None)
                if path:
                    yield path, name, known_as
                    break


class Fault(NamedTuple):
    line: int
    was: str
    now: str
    begin: int  # The bytes of the file it replaces, and with what.
    end: int
    replacement: bytes

    def applied(self, raw: bytes) -> bytes | None:
        """The whole file with this one fault in it, or None when that is not valid Python."""
        changed = raw[:self.begin] + self.replacement + raw[self.end:]
        try:
            ast.parse(changed)
        except (SyntaxError, ValueError, RecursionError):
            return None
        return changed


def _changes(node: ast.AST) -> Iterator[ast.AST]:
    """Replacements for one node, each a single plausible mistake."""
    if isinstance(node, ast.Compare):
        for index, operator in enumerate(node.ops):
            changed = copy.deepcopy(node)
            changed.ops[index] = _COMPARE[type(operator)]()
            yield changed
    elif isinstance(node, ast.BoolOp):
        for index in range(len(node.values)):  # Forget one condition.
            rest = [value for position, value in enumerate(node.values) if position != index]
            yield rest[0] if len(rest) == 1 else ast.BoolOp(node.op, rest)
    elif isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
        yield node.operand
    elif isinstance(node, ast.BinOp) and type(node.op) in _ARITHMETIC:
        yield ast.BinOp(node.left, _ARITHMETIC[type(node.op)](), node.right)
    elif isinstance(node, ast.Constant) and isinstance(node.value, bool):
        yield ast.Constant(not node.value)
    elif isinstance(node, ast.Constant) and type(node.value) in (int, float):
        yield ast.Constant(node.value + 1)
    elif isinstance(node, ast.IfExp):
        yield node.body
        yield node.orelse
    elif isinstance(node, ast.Call):
        plain = [value for value in node.args if not isinstance(value, ast.Starred)]
        if len(plain) == len(node.args) and plain and isinstance(node.func, ast.Name) and node.func.id[:1].islower():
            if node.func.id == "sorted":  # As a list still, or any test would notice the type and not the order.
                yield ast.Call(ast.Name("list"), plain[:1], [])
            else:
                yield from plain  # int(x) becomes x; max(a, b) becomes a, and b.
        elif not node.args and not node.keywords and isinstance(node.func, ast.Attribute):
            yield node.func.value  # name.strip() becomes name.


def _shown(was: str, now: str) -> tuple[str, str]:
    """Both versions of a line, cut to the part around where they differ when it is long."""
    was, now = " ".join(was.split()), " ".join(now.split())
    if max(len(was), len(now)) <= MAX_SHOWN:
        return was, now
    same = len(os.path.commonprefix([was, now]))
    start = 0 if same < MAX_SHOWN // 2 else same - MAX_SHOWN // 3

    def cut(text: str) -> str:
        end = start + MAX_SHOWN
        return ("..." if start else "") + text[start:end] + ("..." if end < len(text) else "")

    return cut(was), cut(now)


def _candidates(tree: ast.Module, start_line: int, limit: int) -> Iterator[tuple[ast.AST, str]]:
    """Nodes to change and their replacements as source text, statement by statement from ``start_line`` on. Stops at
    the first statement with a fault after the one that brings them past ``limit``, so a caller knows where to go on."""
    pending: list[ast.AST] = [tree]
    given = 0
    enough = None
    while pending:
        node = pending.pop()
        if getattr(node, "end_lineno", start_line) < start_line:
            continue
        if given > MAX_FOUND or enough is not None and given > enough and isinstance(node, ast.stmt):
            return
        if given > limit and enough is None and isinstance(node, ast.stmt):
            enough = given
        if isinstance(node, (ast.JoinedStr, ast.Import, ast.ImportFrom, ast.Raise, ast.Assert)):
            continue  # Wording, imports and which message an error carries are rarely documented.
        if isinstance(node, ast.If) and ast.unparse(node.test).startswith("__name__ =="):
            continue
        children = list(ast.iter_child_nodes(node))
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            children = [node.args, *node.body]
        elif isinstance(node, ast.arg):
            children = []
        elif isinstance(node, ast.AnnAssign):
            children = [node.value] if node.value else []
        pending.extend(reversed(children))
        found = [(node, f"({ast.unparse(change)})") for change in _changes(node)]
        if isinstance(node, (ast.If, ast.While)) and not isinstance(node.test, ast.Constant):
            found.append((node.test, "(False)"))  # The guarded case is never handled.
        elif isinstance(node, ast.comprehension):
            found.extend((test, "(True)") for test in node.ifs)
        elif isinstance(node, (ast.Assign, ast.AugAssign, ast.Delete)) or (
                isinstance(node, ast.Expr) and not isinstance(node.value, (ast.Constant, ast.Yield, ast.YieldFrom))):
            found.append((node, "pass"))  # The step is forgotten.
        for target, replacement in found:
            if target.lineno >= start_line:  # type: ignore[attr-defined]
                given += 1
                yield target, replacement


def faults(raw: bytes, start_line: int = 1, limit: int = MAX_FOUND) -> list[Fault]:
    """The faults to try in a UTF-8 Python file from ``start_line`` on, in line order. ``limit`` stops the search soon
    after that many. ValueError if the file is not Python."""
    lines = raw.splitlines(keepends=True)
    try:
        raw.decode("utf-8")
        source_lines = iter(lines)
        encoding, _ = tokenize.detect_encoding(lambda: next(source_lines, b""))
        # Python counts columns in the decoded text, which only matches these bytes when they mean the same in both.
        if not raw.isascii() and codecs.lookup(encoding).name not in ("utf-8", "utf-8-sig"):
            raise ValueError(f"source declares non-UTF-8 encoding {encoding!r}")
        tree = ast.parse(raw)
        candidates = list(_candidates(tree, start_line, limit))
    except RecursionError:
        raise ValueError("The file has an expression too deeply nested to change") from None
    except (SyntaxError, ValueError) as exc:
        raise ValueError(f"The file is not valid UTF-8 Python: {exc}") from None
    starts = [0]
    for line in lines:
        starts.append(starts[-1] + len(line))
    if raw.startswith(b"\xef\xbb\xbf"):
        starts[0] = 3  # Python counts columns after a byte order mark.
    found = {}
    for node, replacement in candidates:
        first, last = node.lineno, node.end_lineno  # type: ignore[attr-defined]
        begin = starts[first - 1] + node.col_offset  # type: ignore[attr-defined]
        end = starts[last - 1] + node.end_col_offset  # type: ignore[attr-defined]
        # The rest of the line is shown too: "0 becomes 1" alone does not say where.
        before, after = raw[starts[first - 1]:begin].decode("utf-8"), raw[end:starts[last]].decode("utf-8")
        old, new = raw[begin:end].decode("utf-8"), replacement if replacement == "pass" else replacement[1:-1]
        if old != new:
            found[begin, end, replacement] = Fault(first, *_shown(before + old + after, before + new + after),
                                                   begin, end, replacement.encode("utf-8"))
    return sorted(found.values(), key=lambda fault: (fault.begin, fault.end, fault.replacement))
