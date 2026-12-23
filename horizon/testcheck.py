"""Small deliberate faults in a Python file, to see whether its tests notice them (mutation testing).

A passing check says nothing about what the tests leave out. Each fault here is one change of the kind people make by
mistake. A fault that no test notices points at behaviour nobody tests, or at a change that makes no difference.
"""
from __future__ import annotations

import ast
import copy
from collections.abc import Iterator
from typing import NamedTuple

MAX_SHOWN = 110  # Characters of code shown on each side of a fault.

_COMPARE = {ast.Lt: ast.LtE, ast.LtE: ast.Lt, ast.Gt: ast.GtE, ast.GtE: ast.Gt, ast.Eq: ast.NotEq, ast.NotEq: ast.Eq,
            ast.In: ast.NotIn, ast.NotIn: ast.In, ast.Is: ast.IsNot, ast.IsNot: ast.Is}
_ARITHMETIC = {ast.Add: ast.Sub, ast.Sub: ast.Add, ast.Mult: ast.FloorDiv, ast.Div: ast.Mult, ast.FloorDiv: ast.Mult,
               ast.Mod: ast.FloorDiv}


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


def _shown(text: str) -> str:
    text = " ".join(text.split())
    return text if len(text) <= MAX_SHOWN else text[:MAX_SHOWN - 3] + "..."


def _candidates(tree: ast.Module) -> Iterator[tuple[ast.AST, str]]:
    """Every node to change and its replacement as source text."""
    pending: list[ast.AST] = [tree]
    while pending:
        node = pending.pop()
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
        pending.extend(children)
        for change in _changes(node):
            yield node, f"({ast.unparse(change)})"
        if isinstance(node, (ast.If, ast.While)) and not isinstance(node.test, ast.Constant):
            yield node.test, "(False)"  # The guarded case is never handled.
        elif isinstance(node, ast.comprehension):
            for test in node.ifs:
                yield test, "(True)"
        elif isinstance(node, (ast.Assign, ast.AugAssign, ast.Delete)) or (
                isinstance(node, ast.Expr) and not isinstance(node.value, (ast.Constant, ast.Yield, ast.YieldFrom))):
            yield node, "pass"  # The step is forgotten.


def faults(raw: bytes, start_line: int = 1) -> list[Fault]:
    """The faults to try in a UTF-8 Python file from ``start_line`` on, in line order. ValueError if not Python."""
    try:
        tree = ast.parse(raw)
        raw.decode("utf-8")
        candidates = list(_candidates(tree))
    except (SyntaxError, ValueError, RecursionError) as exc:
        raise ValueError(f"The file is not valid UTF-8 Python: {exc}") from None
    starts = [0]
    for line in raw.splitlines(keepends=True):
        starts.append(starts[-1] + len(line))
    if raw.startswith(b"\xef\xbb\xbf"):
        starts[0] = 3  # Python counts columns after a byte order mark.
    found = {}
    for node, replacement in candidates:
        line = node.lineno  # type: ignore[attr-defined]
        if line < start_line:
            continue
        begin = starts[line - 1] + node.col_offset  # type: ignore[attr-defined]
        end = starts[node.end_lineno - 1] + node.end_col_offset  # type: ignore[attr-defined]
        # The rest of the line is shown too: "0 becomes 1" alone does not say where.
        before, after = raw[starts[line - 1]:begin].decode("utf-8"), raw[end:].split(b"\n", 1)[0].decode("utf-8")
        now = replacement if replacement == "pass" else replacement[1:-1]
        fault = Fault(line, _shown(before + raw[begin:end].decode("utf-8") + after), _shown(before + now + after),
                      begin, end, replacement.encode("utf-8"))
        if fault.was != fault.now:
            found[begin, end, replacement] = fault
    return sorted(found.values())
