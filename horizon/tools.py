"""Workspace scoped file tools and opt-in bounded command execution."""

from __future__ import annotations

import asyncio
import os
import signal
import tempfile
from pathlib import Path
from typing import Any


MAX_FILE_BYTES = 1_000_000
MAX_LIST_ENTRIES = 500
MAX_OUTPUT_BYTES = 20_000
MAX_COMMAND_SECONDS = 10


class Toolbox:
    def __init__(self, workspace: str | os.PathLike[str], allow_terminal: bool = False):
        self.workspace = Path(workspace).expanduser().resolve()
        self.allow_terminal = bool(allow_terminal)

    def schemas(self) -> list[dict[str, Any]]:
        tools = [
            ("list_files", "List entries in a workspace directory", {"path": {"type": "string", "default": "."}}, []),
            ("read_file", "Read a UTF-8 file or a line range", {"path": {"type": "string"}, "start_line": {"type": "integer", "minimum": 1}, "line_count": {"type": "integer", "minimum": 1, "maximum": 500}}, ["path"]),
            ("search_code", "Find literal text in workspace files", {"query": {"type": "string"}, "path": {"type": "string"}}, ["query"]),
            ("write_file", "Write UTF-8 text to a file in the workspace", {"path": {"type": "string"}, "content": {"type": "string"}}, ["path", "content"]),
        ]
        if self.allow_terminal:
            tools.append(("run_command", "Run an argv command in the workspace (trusted local opt-in)", {"argv": {"type": "array", "items": {"type": "string"}, "minItems": 1}}, ["argv"]))
        return [{"type": "function", "function": {"name": name, "description": description,
                 "parameters": {"type": "object", "properties": props, "required": required, "additionalProperties": False}}}
                for name, description, props, required in tools]

    def _path(self, raw: str, *, allow_missing: bool = False) -> Path:
        if not isinstance(raw, str) or not raw or "\x00" in raw:
            raise ValueError("path must be a non-empty string")
        candidate = Path(raw)
        if candidate.is_absolute() or ".." in candidate.parts:
            raise ValueError("path must stay within the workspace")
        if any(self._private_part(part) for part in candidate.parts if part not in ("", ".")):
            raise ValueError("access to private paths is not allowed")
        target = self.workspace.joinpath(candidate)
        # resolve(strict=False) follows existing symlinks, including a symlink
        # in a not-yet-created destination's parent chain.
        resolved = target.resolve(strict=not allow_missing)
        try:
            resolved.relative_to(self.workspace)
        except ValueError as exc:
            raise ValueError("path must stay within the workspace") from exc
        if any(self._private_part(part) for part in resolved.relative_to(self.workspace).parts):
            raise ValueError("access to private paths is not allowed")
        return resolved

    @staticmethod
    def _private_part(name: str) -> bool:
        lowered = name.casefold()
        return (lowered == ".git" or lowered == ".horizon" or lowered == ".env" or
                lowered.startswith(".env.") or lowered in {
                    "private", "secrets", ".ssh", ".aws", ".gnupg", ".azure",
                    ".kube", ".docker", ".config", ".netrc", ".npmrc",
                    ".pypirc", ".git-credentials", ".dockerconfigjson", "id_rsa",
                    "id_ed25519", "id_ecdsa", "id_dsa", "authorized_keys",
                    "credentials", "credentials.json", "token", "tokens.json",
                })

    async def execute(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(arguments, dict):
            return {"error": "arguments must be an object"}
        try:
            if name == "list_files":
                return await asyncio.to_thread(self._list_files, arguments.get("path", "."))
            if name == "read_file":
                return await asyncio.to_thread(self._read_file, arguments.get("path"),
                                               arguments.get("start_line"), arguments.get("line_count"))
            if name == "search_code":
                return self._search(arguments.get("query"), arguments.get("path", "."))
            if name == "write_file":
                return self._write_file(arguments.get("path"), arguments.get("content"))
            if name == "run_command" and self.allow_terminal:
                return await self._run_command(arguments.get("argv"))
            return {"error": f"unknown or disabled tool: {name}"}
        except (OSError, UnicodeError, ValueError, TypeError) as exc:
            return {"error": str(exc)}

    def _list_files(self, raw_path: str) -> dict[str, Any]:
        path = self._path(raw_path)
        if not path.is_dir():
            raise ValueError("path is not a directory")
        entries = []
        for child in sorted(path.iterdir(), key=lambda p: p.name.casefold()):
            if self._private_part(child.name):
                continue
            # Resolve every entry before exposing it; omit escaping symlinks.
            try:
                resolved_child = child.resolve()
                resolved_child.relative_to(self.workspace)
            except (ValueError, OSError):
                continue
            relative = child.relative_to(self.workspace).as_posix()
            if any(self._private_part(part) for part in Path(relative).parts) or any(
                self._private_part(part) for part in resolved_child.relative_to(self.workspace).parts
            ):
                continue
            entries.append({"name": child.name, "path": relative, "type": "directory" if child.is_dir() else "file"})
            if len(entries) >= MAX_LIST_ENTRIES:
                break
        return {"path": path.relative_to(self.workspace).as_posix() or ".", "entries": entries, "truncated": len(entries) >= MAX_LIST_ENTRIES}

    def _read_file(self, raw_path: str, start_line=None, line_count=None) -> dict[str, Any]:
        path = self._path(raw_path)
        if not path.is_file():
            raise ValueError("path is not a file")
        if path.stat().st_size > MAX_FILE_BYTES:
            raise ValueError(f"file exceeds {MAX_FILE_BYTES} byte limit")
        content = path.read_text(encoding="utf-8")
        if len(content.encode("utf-8")) > MAX_FILE_BYTES:
            raise ValueError(f"file exceeds {MAX_FILE_BYTES} byte limit")
        result = {"path": path.relative_to(self.workspace).as_posix(), "content": content}
        if start_line is not None or line_count is not None:
            first, count = start_line or 1, line_count or 100
            if type(first) is not int or type(count) is not int or first < 1 or not 1 <= count <= 500:
                raise ValueError("Invalid line range")
            lines = content.splitlines(keepends=True)
            result.update(content="".join(lines[first - 1:first - 1 + count]), start_line=first, total_lines=len(lines))
        return result

    def _search(self, query, raw_path):
        if not isinstance(query, str) or not 1 <= len(query) <= 256:
            raise ValueError("Search query must have 1 to 256 characters")
        root = self._path(raw_path)
        matches, scanned = [], 0
        for directory, dirs, files in os.walk(root if root.is_dir() else root.parent):
            here = Path(directory)
            dirs[:] = sorted(name for name in dirs if not self._private_part(name) and
                            name not in {".venv", "node_modules", "__pycache__"} and not (here / name).is_symlink())
            for name in sorted(files) if root.is_dir() else [root.name]:
                path = here / name
                if path.is_symlink() or self._private_part(name) or not path.is_file():
                    continue
                scanned += 1
                if scanned > 2000 or len(matches) >= 40:
                    return {"matches": matches[:40], "truncated": True}
                if path.stat().st_size > MAX_FILE_BYTES:
                    continue
                try:
                    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                        if query in line:
                            matches.append({"path": path.relative_to(self.workspace).as_posix(),
                                            "line": number, "text": line[:300]})
                            if len(matches) >= 40:
                                return {"matches": matches, "truncated": True}
                except (OSError, UnicodeError):
                    continue
            if not root.is_dir():
                break
        return {"matches": matches, "truncated": False}

    def _write_file(self, raw_path: str, content: str) -> dict[str, Any]:
        if not isinstance(content, str):
            raise ValueError("content must be a string")
        if len(content.encode("utf-8")) > MAX_FILE_BYTES:
            raise ValueError(f"content exceeds {MAX_FILE_BYTES} byte limit")
        path = self._path(raw_path, allow_missing=True)
        if path.exists() and not path.is_file():
            raise ValueError("path is not a file")
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as item:
            pending = Path(item.name)
        try:
            pending.write_text(content, encoding="utf-8")
            if path.exists():
                pending.chmod(path.stat().st_mode & 0o777)
            pending.replace(path)
        finally:
            pending.unlink(missing_ok=True)
        return {"path": path.relative_to(self.workspace).as_posix(), "bytes_written": len(content.encode("utf-8"))}

    async def _run_command(self, argv: Any, *, env=None, timeout=None, pass_fds=()) -> dict[str, Any]:
        if not isinstance(argv, list) or not argv or any(not isinstance(arg, str) for arg in argv):
            raise ValueError("argv must be a non-empty list of strings")
        if any("\x00" in arg for arg in argv):
            raise ValueError("argv contains a null byte")
        try:
            proc = await asyncio.create_subprocess_exec(*argv, cwd=self.workspace, start_new_session=True,
                env=env if env is not None else {"PATH": os.defpath, "LANG": "C.UTF-8"},
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, pass_fds=pass_fds)
        except (OSError, ValueError) as exc:
            raise ValueError(f"could not start command: {exc}") from exc
        async def drain(stream):
            captured = bytearray()
            total = 0
            while True:
                chunk = await stream.read(8192)
                if not chunk:
                    break
                total += len(chunk)
                if len(captured) < MAX_OUTPUT_BYTES:
                    captured.extend(chunk[:MAX_OUTPUT_BYTES - len(captured)])
            return bytes(captured), total

        out_task, err_task = asyncio.create_task(drain(proc.stdout)), asyncio.create_task(drain(proc.stderr))
        wait_task = asyncio.create_task(proc.wait())
        drains = asyncio.gather(out_task, err_task)
        completion = asyncio.gather(drains, wait_task)
        timed_out = False
        try:
            try:
                ((out, out_size), (err, err_size)), _ = await asyncio.wait_for(
                    asyncio.shield(completion), timeout=timeout if timeout is not None else MAX_COMMAND_SECONDS)
            except asyncio.TimeoutError:
                timed_out = True
                self._terminate_group(proc)
                ((out, out_size), (err, err_size)), _ = await completion
        except asyncio.CancelledError:
            self._terminate_group(proc)
            await asyncio.gather(completion, return_exceptions=True)
            raise
        return {"argv": argv, "returncode": proc.returncode, "stdout": out[:MAX_OUTPUT_BYTES].decode("utf-8", "replace"),
                "stderr": err[:MAX_OUTPUT_BYTES].decode("utf-8", "replace"), "truncated": out_size > MAX_OUTPUT_BYTES or err_size > MAX_OUTPUT_BYTES,
                "timed_out": timed_out}

    @staticmethod
    def _terminate_group(proc: asyncio.subprocess.Process) -> None:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
