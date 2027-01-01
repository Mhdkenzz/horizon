"""Fixed, bounded snapshots of editable workspace guidance files."""

from __future__ import annotations

import os
import stat
import tempfile
from pathlib import Path
from typing import Callable

DOCUMENT_LIMIT = 2_000
READ_LIMIT = 64_000
DOCUMENTS = ("MEMORY.md", "USER.md")


def past_chat_scope(request: object) -> str:
    """Parse a structured opt-in. User message text is never authorization."""
    if not isinstance(request, dict) or request.keys() - {"scope"}:
        raise ValueError("past_chat_search must be an object with an optional scope")
    scope = request.get("scope", "conversation")
    if scope not in ("conversation", "user"):
        raise ValueError("Past-chat search scope must be conversation or user")
    return scope


def _read_bounded(path: Path, limit: int) -> str | None:
    try:
        info = os.lstat(path)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > 64_000:
            return None
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except OSError:
        return None
    try:
        current = os.fstat(fd)
        if not stat.S_ISREG(current.st_mode) or current.st_nlink != 1:
            return None
        # A bounded read should not reject valid multibyte Markdown merely because
        # the byte limit falls in the middle of a character beyond the text cap.
        raw = os.read(fd, 64_001)
    except OSError:
        return None
    finally:
        os.close(fd)
    try:
        return raw.decode("utf-8")[:limit]
    except UnicodeError:
        return None


def read_session_documents(workspace: str | os.PathLike[str] | None,
                           project_path: str | os.PathLike[str] | None = None, *,
                           owner_root: str | os.PathLike[str] | None = None,
                           include_project: bool = True,
                           sanitize: Callable[[str], str] = lambda value: value,
                           limit: int = DOCUMENT_LIMIT) -> dict[str, str]:
    """Read bounded guidance files without following file links or modifying them.

    MEMORY.md, USER.md, and SOUL.md come only from owner state. AGENTS.md is read from
    the active project root when present, otherwise from the workspace root.
    """
    if type(limit) is not int or not 1 <= limit <= DOCUMENT_LIMIT:
        raise ValueError("limit must be from 1 to 2000 characters")
    roots = {}
    if owner_root is not None:
        roots.update({name: Path(owner_root).expanduser() / name for name in (*DOCUMENTS, "SOUL.md")})
    project = project_path if project_path is not None else workspace
    if include_project and project is not None:
        roots["AGENTS.md"] = Path(project).expanduser() / "AGENTS.md"
    return {name: text for name, path in roots.items()
            if (text := read_guidance_document(path, sanitize=sanitize, limit=limit))}


def read_guidance_document(path: Path, *, sanitize: Callable[[str], str], limit: int = DOCUMENT_LIMIT) -> str:
    text = _read_bounded(path, READ_LIMIT)  # Cleaned whole: a secret that the limit cuts in two is no longer recognized.
    return sanitize(text).strip()[:limit] if text and text.strip() else ""


def read_owner_document(root: Path, name: str) -> str:
    if name not in DOCUMENTS:
        raise ValueError("Unknown owner memory document")
    return _read_bounded(root / name, DOCUMENT_LIMIT) or ""


def read_owner_document_to_change(root: Path, name: str) -> str:
    """The whole document. Raises ValueError when it exists but was not read whole: writing would lose the rest."""
    text = read_owner_document(root, name)
    if os.path.lexists(root / name) and _read_bounded(root / name, 64_000) != text:
        raise ValueError(f"{name} could not be read whole")
    return text


def write_owner_document(root: Path, name: str, content: str) -> None:
    if name not in DOCUMENTS:
        raise ValueError("Unknown owner memory document")
    if not isinstance(content, str) or len(content) > DOCUMENT_LIMIT or "\x00" in content:
        raise ValueError(f"content must be Markdown text at most {DOCUMENT_LIMIT} characters")
    try:
        data = content.encode("utf-8")
    except UnicodeError:
        raise ValueError("content must be valid UTF-8 text") from None
    # Replace the directory entry, never follow links or truncate a concurrent reader's file.
    with tempfile.NamedTemporaryFile(dir=root, prefix=f".{name}.", delete=False) as pending:
        temp = Path(pending.name)
        try:
            pending.write(data)
            pending.flush()
            os.fsync(pending.fileno())
            os.replace(temp, root / name)
        finally:
            temp.unlink(missing_ok=True)
