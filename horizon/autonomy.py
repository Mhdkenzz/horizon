"""Decide instead of asking: spot a reply that only asks for a go-ahead, and pick a check nobody named."""

from __future__ import annotations

import json
import os
import re
from pathlib import Path

ASK_CHARS = 700  # Only the end of a reply is read: a question there is what the owner is left with.
QUESTION_CHARS = 1_000
MIN_NUDGE_SECONDS = 45  # With less than this left, the first reply stands.

_YOU_WANT = r"(?:you(?:'d|\s+would)?\s+(?:like|want|prefer|wish))"
_ASKS = re.compile("|".join((
    # Asking for a go-ahead.
    rf"\b(?:would|do)\s+{_YOU_WANT}\s+(?:me|us)\s+to\b",
    r"\bwant\s+me\s+to\b",
    r"\b(?:should|shall)\s+(?:I|we)\b[^?\n]*\?",
    r"\b(?:may|can|could)\s+I\s+(?:go\s+ahead|proceed|start|begin|continue|make|create|write|change|edit|update|apply)\b[^?\n]*\?",
    rf"\blet\s+me\s+know\s+(?:if|whether|when)\s+{_YOU_WANT}\s+(?:me|us)\s+to\b",
    rf"\bif\s+{_YOU_WANT}(?:\s+me\s+to)?,?\s+I(?:'ll|\s+will|\s+can|\s+could)\b",
    rf"\bI(?:'ll|\s+will|\s+can|\s+could)\b[^.?!\n]*\bif\s+{_YOU_WANT}\b",
    r"\b(?:before|once|after|until|when)\s+(?:I|you)\s+(?:proceed|start|begin|continue|confirm|approve|give\s+the\s+go-ahead)\b",
    r"\b(?:ready|okay|ok|happy)\s+(?:for\s+me\s+)?to\s+(?:proceed|start|begin|go\s+ahead|continue)\s*\?",
    r"\b(?:please\s+confirm|just\s+say\s+(?:the\s+word|yes|go)|say\s+the\s+word|give\s+me\s+the\s+go-ahead)\b",
    # Asking for a detail that may be findable or safe to assume.
    r"\b(?:which|what)\s+(?!would\b|do\b|should\b|can\b)[^?\n]{1,80}?\b(?:do\s+you\s+(?:mean|want|prefer)|would\s+you\s+(?:like|prefer)|"
    r"should\s+(?:I|we|it)|are\s+you\s+(?:referring|using))\b[^?\n]*\?",
    r"\b(?:can|could|would)\s+you\s+(?:please\s+)?(?:clarify|specify|confirm|provide|share|tell\s+me|point\s+me|paste)\b",
    r"\bplease\s+(?:clarify|specify|provide|share|paste|tell\s+me)\b",
)), re.IGNORECASE)
_CODE = re.compile(r"```.*?(?:```|\Z)|`[^`\n]*`", re.DOTALL)

DECIDE_NUDGE = (
    "Your last reply was not sent, because it asks the user instead of doing the work, and they may not be back for "
    "hours. If your tools can do what they asked, do it now. Look up a missing detail, or choose the most sensible "
    "option and say which one you chose. Keep a question only if the action cannot be undone, reaches outside the "
    "workspace, or needs something only the user knows that you cannot reasonably assume. If the user told you to wait, "
    "to ask first, or only wanted an answer or a plan, do not start work. An extra that they did not ask for is not "
    "yours to start either. Then write your complete final reply. The user has not seen the last one, so do not refer "
    "to it.")


def asking(reply: str) -> str | None:
    """The part of a reply that asks the owner for a go-ahead or a detail, or None when it asks nothing."""
    # Code blocks go. Inline names stay in the question, but nothing in them may count as asking, so the search
    # uses a copy with those blanked out at the same length.
    reply = _CODE.sub(lambda code: " " if code[0].startswith("```") else code[0], reply).strip()
    masked = _CODE.sub(lambda code: " " * len(code[0]), reply.replace("\u2019", "'"))
    closing = masked[-ASK_CHARS:]
    match = _ASKS.search(closing)
    if not match:
        return None
    start = max(closing.rfind(mark, 0, match.start()) for mark in ("\n", ". ", "! ", "? ")) + 1
    return reply[-ASK_CHARS:][start:].strip()[:QUESTION_CHARS]


def _has_python_tests(root: Path) -> bool:
    visited = 0
    for _, directories, files in os.walk(root):
        directories[:] = [name for name in directories
                          if not name.startswith(".") and name not in {"node_modules", "venv", "__pycache__"}]
        visited += len(files) + 1
        if any(name.endswith(".py") and (name.startswith("test") or name.endswith("_test.py")) for name in files):
            return True
        if visited > 20_000:
            return False
    return False


def candidate_checks(root: str | Path) -> list[list[str]]:
    """Standard test commands that fit the files in a repository, best first.

    The commands are fixed here. Nothing a repository says can add an argument to one; its own test scripts are
    only ever run inside the verification sandbox, as they are when the owner names the command."""
    root = Path(root)
    checks = []
    if _has_python_tests(root):
        checks += [["python3", "-m", "pytest", "-q"], ["python3", "-m", "unittest"]]
        if (root / "tests").is_dir():
            checks.append(["python3", "-m", "unittest", "discover", "-s", "tests", "-t", "."])
            checks.append(["python3", "-m", "unittest", "discover", "-s", "tests"])
    package = root / "package.json"
    if package.is_file() and not package.is_symlink():
        try:
            scripts = json.loads(package.read_text(encoding="utf-8")).get("scripts")
        except (OSError, ValueError, AttributeError):
            scripts = None
        if isinstance(scripts, dict) and isinstance(scripts.get("test"), str):
            checks.append(["npm", "test", "--silent"])
    if (root / "go.mod").is_file():
        checks.append(["go", "test", "./..."])
    makefile = root / "Makefile"
    if makefile.is_file() and not makefile.is_symlink():
        try:
            if re.search(r"^test\s*:(?!=)", makefile.read_text(encoding="utf-8"), re.MULTILINE):
                checks.append(["make", "test"])
        except (OSError, UnicodeError):
            pass
    return checks


_MISSING_MODULE = re.compile(r"No module named '?([A-Za-z_]\w*)")


def usable_check(command: list[str], result: dict, root: str | Path) -> bool:
    """Whether a trial run shows that this command really tests the repository here.

    A check that already fails is kept only for Python, whose exit status 1 means that tests ran and failed. The
    other commands report a missing tool or dependency the same way as a failing test."""
    if not isinstance(result, dict) or result.get("command_completed") is not True or result.get("timed_out"):
        return False
    code = result.get("returncode")
    if type(code) is not int:
        return False
    output = f"{result.get('stdout') or ''}\n{result.get('stderr') or ''}\n{result.get('stdout_tail') or ''}"
    if command[:3] == ["python3", "-m", "unittest"] and re.search(r"^Ran 0 tests", output, re.MULTILINE):
        return False
    if command[:2] == ["go", "test"] and not re.search(r"^ok\s(?!.*\[no tests to run\])", output, re.MULTILINE):
        return False  # Without any test it succeeds as well.
    if code == 0:
        return True
    if command[0] != "python3" or code != 1:
        return False
    # A package that is not installed in the sandbox can never be fixed by the run. One the repository should have can.
    return all((Path(root) / name).exists() or (Path(root) / f"{name}.py").exists()
               or (Path(root) / "src" / name).exists() for name in _MISSING_MODULE.findall(output))
