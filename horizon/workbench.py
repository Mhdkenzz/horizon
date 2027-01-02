"""Tools with which a chat tries out its own work: run code in a sandbox, and open a web page it built.

Both work on the workspace's files without risk to them or to the rest of the computer. Code runs on a throwaway
copy with no network, and only files named in ``save`` come back. A page is shown offline, from workspace files only.
"""

from __future__ import annotations

import asyncio
import codecs
import contextlib
import mimetypes
import os
import shlex
import socket
import stat
import uuid
from itertools import islice
from pathlib import Path
from typing import Any
from urllib.parse import quote, unquote, urlsplit

from .coding import SCRATCH_MAX_BYTES, CodingTools, schema
from .runtime_support import _sanitize_text
from .tools import MAX_BROWSER_CLOSE_SECONDS, Toolbox, _run_edit, content_digest, trusted_executable

RUN_CODE = "run_code"
VIEW_PAGE = "view_page"
CODE_SECONDS = 60
MAX_CODE_CHARS = 12_000
MAX_SAVES = 10
MAX_SAVED_BYTES = 20_000_000
MAX_LISTED = 20
MAX_TRACKED = 100_000  # Files and folders. In a larger workspace nobody knows what a command changed.
MAX_CHANGED = 200
# Programs that have no way to write a file or to start another program. Shell commands that can set a variable, such as
# "printf -v" and "test -v", could change which program a name stands for.
READERS = {"basename", "cat", "cd", "cmp", "cut", "dirname", "du", "echo", "egrep", "false", "fgrep", "grep", "head", "jq", "ls",
           "md5sum", "pwd", "realpath", "sha256sum", "stat", "tail", "tr", "true", "wc"}
# Git, Horizon and other tools write here without being asked.
UNTRACKED = {".git", ".horizon", "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache"}
CODE_LIMITS = {"memory_mb": 4096, "cpu_seconds": 120, "file_mb": 100}
RUNNERS = {"python": ["python3", "-c"], "shell": ["bash", "-c"]}

PAGE_ORIGIN = "https://workspace.invalid"  # Never resolves; the route below answers for it.
PAGE_SECONDS = 30
MAX_ACTIONS = 10
MAX_PAGE_TEXT = 2_000
MAX_PROBLEMS = 10
WIDTHS = {"desktop": (1280, 800), "phone": (390, 844)}

RUN_CODE_SCHEMA = schema(
    RUN_CODE,
    "Run Python or shell code and get its output. Use it to calculate, to work through data files, and to try out a "
    "script you wrote before you call it done. It runs in a sandbox, so it needs no permission: it sees a copy of the "
    f"workspace as its current folder, has no internet, and stops after {CODE_SECONDS} seconds. Python has its standard "
    "library and what is installed for the whole system. Files that the code writes are thrown away, except those "
    "named in save, which go to the workspace when the code succeeds",
    {"language": {"type": "string", "enum": list(RUNNERS)}, "code": {"type": "string", "maxLength": MAX_CODE_CHARS},
     "save": {"type": "array", "items": {"type": "string"}, "maxItems": MAX_SAVES}}, ["language", "code"])
VIEW_PAGE_SCHEMA = schema(
    VIEW_PAGE,
    "Open an HTML file of the workspace in a browser and get its visible text, script errors, missing files and layout "
    "problems on a computer and a phone. Use it after you build or change a web page. actions are done in order before "
    "the text is read, each {\"click\": selector} or {\"fill\": selector, \"text\": value}, with CSS selectors or "
    "text=Label. The page has no internet",
    {"path": {"type": "string"}, "actions": {"type": "array", "items": {"type": "object"}, "maxItems": MAX_ACTIONS}}, ["path"])


def saved_files(step: dict[str, Any]) -> bool:
    """Whether a recorded step ran code that changed the workspace. Code that saves nothing only gives an answer.
    A step that failed can have saved some of its files."""
    return step["name"] == RUN_CODE and bool((step["result"] or {}).get("saved"))


def _only_reads(argv: Any) -> bool:
    """Whether a command is made of programs that cannot change anything, also as ``sh -c`` with pipes between them."""
    if not isinstance(argv, list) or not argv or not all(isinstance(item, str) for item in argv):
        return False
    if argv[0] not in ("sh", "bash") or len(argv) != 3 or argv[1] != "-c":
        return argv[0] in READERS
    if any(char in argv[2] for char in "$`\n\r"):
        return False
    words = shlex.shlex(argv[2], posix=True, punctuation_chars=True)
    words.whitespace_split, words.commenters = True, ""
    first = True
    try:
        for word in words:
            if word in ("|", "||", "&&", ";"):
                first = True
            elif first and word not in READERS or not word.strip("();<>|&") and word:
                return False
            else:
                first = False
    except ValueError:  # An open quote.
        return False
    return True


def _entries(box: Toolbox) -> dict[str, tuple[int, ...]] | None:
    """Everything in the workspace but caches and the like, with what changes when it is written. None if a part could
    not be looked at. A command can set a file's mtime back, but not its ctime."""
    found: dict[str, tuple[int, ...]] = {}
    pending, skipped = [""], set(map(str, box.protected))
    try:
        while pending:
            prefix = pending.pop()
            directory = box._walk_dir(Path(prefix).parts)  # Never through a link that took a folder's place.
            try:
                found.setdefault(".", (os.fstat(directory).st_mode,))
                with os.scandir(directory) as scanner:
                    for entry in scanner:
                        name = prefix + entry.name
                        if entry.name in UNTRACKED or f"{box.workspace}/{name}" in skipped:
                            continue
                        info = entry.stat(follow_symlinks=False)
                        if stat.S_ISDIR(info.st_mode):
                            pending.append(name + "/")
                            found[name] = (info.st_mode,)
                        else:
                            found[name] = (info.st_mode, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
                        if len(found) > MAX_TRACKED:
                            return None
            finally:
                os.close(directory)
    except OSError:
        return None
    return found


def _hidden(name: str) -> bool:
    """Whether no tool can open or list a file: it is private, or its name is not text."""
    try:
        name.encode()
    except UnicodeEncodeError:
        return True
    return any(map(Toolbox._private_part, name.split("/")))


def shows_no_secret(name: str) -> bool:
    """Whether a file name can be saved and shown. Read as plain text: as JSON, only its values would be looked at."""
    return _sanitize_text(f"- {name}") == f"- {name}"


def _readable(box: Toolbox, name: str) -> bool:
    """Whether read_file can open a file. Most that it cannot are known by their start."""
    try:
        *folders, last = name.split("/")
        directory = box._walk_dir(folders)
        try:
            fd = os.open(last, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=directory)
        finally:
            os.close(directory)
        with os.fdopen(fd, "rb") as handle:
            if not stat.S_ISREG(os.fstat(fd).st_mode):  # Reading from a pipe would take what is meant for someone else.
                return False
            codecs.getincrementaldecoder("utf-8")().decode(handle.read(4096))
        return bool(box._read_file(name))
    except (OSError, ValueError):
        return False


def _first(box: Toolbox, names: list[str]) -> list[str]:
    """As many names as are kept. Those that can be read come first, so that none is missing because of many others."""
    if len(names) <= MAX_CHANGED:
        return names
    readable = list(islice((name for name in names if shows_no_secret(name) and _readable(box, name)), MAX_CHANGED))
    return [*readable, *islice((name for name in names if name not in set(readable)), MAX_CHANGED - len(readable))]


def _changes(box: Toolbox, before: dict | None, after: dict | None) -> dict[str, Any] | None:
    """What a command changed. None when that is not known.

    ``files``: those it wrote. ``moved``: the new names of those it only moved. ``more``: there are others, and the one
    that changed first did so at ``since``. ``other``: it removed something, made a folder or link, or used a name that looks like a secret, which
    is never saved. ``hidden``: it changed what no tool can show."""
    if before is None or after is None:
        return None
    changed = [name for name in before.keys() | after.keys() if before.get(name) != after.get(name)]
    hidden = {name for name in changed if _hidden(name)}
    left = {before[name][:4] for name in changed if name not in after}
    written = sorted((name for name in changed if name in after and name not in hidden and stat.S_ISREG(after[name][0])),
                     key=lambda name: (name.count("/"), name))
    moved = [name for name in written if name not in before and after[name][:4] in left]
    files = [name for name in written if name not in set(moved)]
    shown = {"files": _first(box, files), "moved": _first(box, moved)}
    secret = [name for names in shown.values() for name in names if not shows_no_secret(name)]
    others = set(written) - {*shown["files"], *shown["moved"]}
    return {**{kind: [name for name in names if name not in secret] for kind, names in shown.items()},
            "more": bool(others), "hidden": bool(hidden), "other": len(changed) > len(files) + len(hidden) or bool(secret),
            **({"since": min(after[name][4] for name in others)} if others else {})}


def may_have_acted(result: dict[str, Any], changes: dict[str, Any] | None, in_git: bool) -> bool | None:
    """Whether a failed command may have done something, so that it must not simply run again. None: compare Git's digest.
    Outside the workspace nobody looks. In a Git folder an unchanged workspace has always been enough."""
    if changes and changes.get("safe"):
        return False
    return True if not in_git or result.get("timed_out") or changes and any(changes.values()) else None


def left_by_command(step: dict[str, Any]) -> dict[str, Any] | None:
    """What a recorded command may have left in the workspace for someone to look at. None when that is nothing."""
    result, done = step["result"] or {}, step["status"] == "succeeded"
    if step["name"] != "run_command" or result.get("resolution") == "not_applied":
        return None
    if "changes" not in result:  # From before this was recorded, or cut off.
        started = not str(result.get("error", "")).startswith("could not start command")
        return {"other": True} if done or step["status"] == "unknown" and started else None
    changes = result["changes"]
    if changes is None:
        return {"other": True}
    return changes if not changes.get("safe") and (done or any(
        changes.get(kind) for kind in ("files", "moved", "more", "other"))) else None


def _files(root: Path) -> dict[str, tuple[int, int, int]]:
    """Every regular file below ``root`` with what changes when it is written."""
    found = {}
    for directory, folders, names in os.walk(root, followlinks=False):
        folders[:] = [name for name in folders if name != "__pycache__" and not Toolbox._private_part(name)]
        for name in names:
            path = Path(directory) / name
            with contextlib.suppress(OSError):
                info = path.lstat()
                if path.is_file() and not path.is_symlink():
                    found[path.relative_to(root).as_posix()] = (info.st_ino, info.st_size, info.st_mtime_ns)
    return found


def _digest(box: Toolbox, name: str) -> str | None:
    with contextlib.suppress(FileNotFoundError):
        return content_digest(box._read_bytes(box.workspace / name, SCRATCH_MAX_BYTES))
    return None


def _digest_at(name: str, directory: int) -> str | None:
    """What a file holds, read through the open folder it is in, whatever has become of the folder's path."""
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=directory)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, "rb") as handle:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("it is not a regular file")
        return content_digest(handle.read(SCRATCH_MAX_BYTES + 1))


class Workbench(Toolbox):
    """The workspace tools of a chat, with a sandbox to run code in and a browser for its own pages."""

    def __init__(self, workspace, allow_terminal: bool = False, protected=(), *, allow_run_code: bool = False):
        super().__init__(workspace, allow_terminal=allow_terminal, protected=protected)
        self.allow_run_code = bool(allow_run_code)

    @property
    def run_code_available(self) -> bool:
        return self.allow_run_code and trusted_executable("bwrap") is not None

    def schemas(self) -> list[dict[str, Any]]:
        return [*super().schemas(), *([RUN_CODE_SCHEMA] if self.run_code_available else []),
                VIEW_PAGE_SCHEMA]

    async def execute(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        if name == RUN_CODE and not self.allow_run_code:
            return {"error": "Code execution is off on this server (HORIZON_ALLOW_RUN_CODE). Do the work with the other "
                             "tools, or say that the code was not run."}
        work = {RUN_CODE: self._run_code, VIEW_PAGE: self._view_page}.get(name)
        if work is None or not isinstance(arguments, dict):
            return await super().execute(name, arguments)
        try:
            return await work(**arguments)
        except TimeoutError:
            return {"error": f"The page was not ready within {PAGE_SECONDS} seconds. Look for a loop that never ends"}
        except ImportError:
            return {"error": "Local browser support is missing. Install the project dependencies and run "
                             "`python -m playwright install chromium`."}
        except Exception as exc:
            return {"error": (str(exc).strip() or type(exc).__name__)[:500]}

    async def _run_command(self, argv: Any, **options) -> dict[str, Any]:
        """Run a command and record what it changed. A stop waits for the record, so that the outcome is not lost."""
        safe = {**(_changes(self, {}, {}) or {}), "safe": True}  # It cannot have changed anything.
        reads = _only_reads(argv)
        try:
            before = None if reads else await asyncio.to_thread(_entries, self)
        except asyncio.CancelledError as stopped:
            stopped.finished_edit = {"error": "Stopped before the command started", "changes": safe}
            raise
        try:
            result = await super()._run_command(argv, **options)
        except ValueError as exc:  # It never started.
            return {"error": str(exc), "changes": safe}
        if reads:
            return {**result, "changes": safe}
        return await _run_edit(lambda: {**result, "changes": _changes(self, before, _entries(self))})

    async def _run_code(self, language: str, code: str, save: list[str] | None = None) -> dict[str, Any]:
        if language not in RUNNERS:
            raise ValueError("language must be python or shell")
        if not isinstance(code, str) or not code.strip() or "\0" in code or len(code) > MAX_CODE_CHARS:
            raise ValueError(f"code must be 1 to {MAX_CODE_CHARS} characters. Put a longer script in a file and run that")
        # A wrong name is refused before the code runs, not after its work is done.
        names = list(dict.fromkeys(self._path(name, allow_missing=True).relative_to(self.workspace).as_posix()
                                   for name in save or []))
        if len(names) > MAX_SAVES or "." in names:
            raise ValueError(f"save must name at most {MAX_SAVES} files")
        self.workspace.mkdir(parents=True, exist_ok=True)
        before: dict[str, tuple[int, int, int]] = {}
        started: dict[str, str] = {}  # What each named file held when it was copied.
        wrote: list[str] = []
        contents: dict[str, bytes] = {}
        problems: list[str] = []

        def look(scratch):
            before.update(_files(Path(scratch)))
            copy = Toolbox(scratch)
            started.update({name: _digest(copy, name) for name in names if name in before})

        def collect(scratch, result):
            if result["timed_out"]:
                return
            # The code may have left links there, so its files are read with the same care as the workspace's own.
            copy, after = Toolbox(scratch), _files(Path(scratch))
            wrote.extend(sorted(name for name, state in after.items() if before.get(name) != state))
            for name in names if not result["returncode"] else ():
                try:
                    content = copy._read_bytes(copy.workspace / name, MAX_SAVED_BYTES) if name in after else None
                except (OSError, ValueError) as exc:
                    problems.append(f"{name} was not saved: {exc}")
                    continue
                # A write can leave a file's size and time as they were, so what it holds decides.
                if content is None or name not in wrote and content_digest(content) == started.get(name):
                    problems.append(f"The code did not write {name}")
                else:
                    contents[name] = content

        sandbox = CodingTools(self.workspace, None, private_roots=self.protected,
                              sandbox={"workspace": "scratch", **CODE_LIMITS})
        result = await sandbox._sandboxed([*RUNNERS[language], code], CODE_SECONDS, prepared=look, finished=collect,
                                           scratch_refuse_aliased=True)
        for key in ("argv", "sandbox", "command_completed"):  # The model knows its own code.
            result.pop(key, None)
        if result.get("error"):
            return result
        if result["timed_out"]:
            result["error"] = f"Stopped after {CODE_SECONDS} seconds"
        elif result["returncode"]:
            if names:
                result["not_saved"] = "The code failed, so no file was saved"
        else:
            if contents:
                done = await _run_edit(self._save_all, contents, started)
                problems.extend(filter(None, [done.pop("error", None)]))
                result.update(done)
            if problems:
                result["error"] = ". ".join(problems)
        if thrown := [name for name in wrote if name not in result.get("saved", ())]:
            result["thrown_away"] = thrown[:MAX_LISTED]
        return result

    def _save_all(self, contents: dict[str, bytes], started: dict[str, str]) -> dict[str, Any]:
        """Save every file, or none if one was changed meanwhile. If one fails, the result still names those saved."""
        saved: list[str] = []
        name = ""
        try:
            for name in contents:
                if _digest(self, name) != started.get(name):
                    return {"error": f"{name} was changed while the code ran, so nothing was saved. Read it and run again"}
            for name, content in contents.items():
                if content_digest(content) != started.get(name):
                    self._save_bytes(name, content, started.get(name))
                elif _digest(self, name) != started.get(name):  # The code wrote what was there. It still has to be.
                    raise ValueError("it was changed meanwhile")
                saved.append(name)
        except (OSError, ValueError) as exc:
            return {**({"saved": saved} if saved else {}), "error": f"{name} was not saved: {exc}"}
        return {"saved": saved}

    def _save_bytes(self, name: str, content: bytes, expected: str | None) -> None:
        path = self._path(name, allow_missing=True)  # Again: the workspace may have changed while the code ran.
        if path != self.workspace / name or path.exists() and not path.is_file():
            raise ValueError(f"{name} is not a regular file in the workspace")
        if self.replaced is not None:
            self._keep_copy(path, content)
        *folders, last = path.relative_to(self.workspace).parts
        directory = self._walk_dir(folders, make_dirs=True)
        pending = f".{last[:64]}.{uuid.uuid4().hex}.tmp"
        try:
            mode = None
            with contextlib.suppress(FileNotFoundError):
                mode = os.stat(last, dir_fd=directory, follow_symlinks=False).st_mode & 0o777
            fd = os.open(pending, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                         0o666 if mode is None else 0o600, dir_fd=directory)
            with os.fdopen(fd, "wb") as handle:
                handle.write(content)
                if mode is not None:  # The umask takes bits away when a file is created.
                    os.fchmod(handle.fileno(), mode)
            if _digest_at(last, directory) != expected:  # Again: the files before it took time to save.
                raise ValueError("it was changed meanwhile")
            there = self._walk_dir(folders)
            try:
                if not os.path.samestat(os.fstat(there), os.fstat(directory)):
                    raise ValueError("its folder was moved meanwhile")
            finally:
                os.close(there)
            if expected is None:  # A link never replaces a file that came just now. A disk without links gets no new file.
                try:
                    os.link(pending, last, src_dir_fd=directory, dst_dir_fd=directory, follow_symlinks=False)
                except FileExistsError:
                    raise ValueError("it was changed meanwhile") from None
            else:
                os.rename(pending, last, src_dir_fd=directory, dst_dir_fd=directory)
        finally:
            with contextlib.suppress(OSError):
                os.unlink(pending, dir_fd=directory)
            os.close(directory)

    async def _view_page(self, path: str, actions: list[dict[str, str]] | None = None) -> dict[str, Any]:
        from playwright.async_api import async_playwright

        target = self._path(path)
        if target.suffix.casefold() not in {".html", ".htm"} or not target.is_file():
            raise ValueError("path must be an HTML file in the workspace")
        steps = [_action(item) for item in actions or []]
        name = target.relative_to(self.workspace).as_posix()
        url = f"{PAGE_ORIGIN}/{quote(name)}"
        with socket.socket() as nowhere:
            async with asyncio.timeout(PAGE_SECONDS), async_playwright() as playwright:
                # Requests are answered below. For what a route does not see, such as WebRTC, no way out is left: the
                # proxy is a port that is held here and never answers.
                nowhere.bind(("127.0.0.1", 0))
                browser = await playwright.chromium.launch(
                    headless=True, chromium_sandbox=True,
                    proxy={"server": f"http://127.0.0.1:{nowhere.getsockname()[1]}", "bypass": "<-loopback>"},
                    args=["--host-resolver-rules=MAP * ~NOTFOUND", "--force-webrtc-ip-handling-policy=disable_non_proxied_udp"])
                try:
                    seen = {device: await self._open_page(browser, url, size, steps) for device, size in WIDTHS.items()}
                finally:
                    with contextlib.suppress(Exception):
                        await asyncio.wait_for(browser.close(), MAX_BROWSER_CLOSE_SECONDS)
        desktop, phone = seen["desktop"], seen["phone"]
        result = {"path": name, "title": desktop["title"], "text": desktop["text"][:MAX_PAGE_TEXT]}
        if len(desktop["text"]) > MAX_PAGE_TEXT:
            result["note"] = f"This is the first {MAX_PAGE_TEXT} of {len(desktop['text'])} characters on the page"
        problems = list(dict.fromkeys([*desktop["problems"], *(f"On a phone: {item}" for item in phone["problems"]
                                                               if item not in desktop["problems"])]))
        result["problems"] = problems[:MAX_PROBLEMS] or "None found"
        if len(problems) > MAX_PROBLEMS:
            result["more_problems"] = len(problems) - MAX_PROBLEMS
        return result

    async def _open_page(self, browser, url, size, steps) -> dict[str, Any]:
        problems: list[str] = []

        async def answer(route):
            address = route.request.url
            if not address.startswith(PAGE_ORIGIN + "/"):
                problems.append(f"Not loaded, because the page has no internet here: {address[:200]}")
                return await route.abort("blockedbyclient")
            name = unquote(urlsplit(address).path).lstrip("/")
            try:
                body = await asyncio.to_thread(lambda: self._read_bytes(self._path(name), MAX_SAVED_BYTES))
            except (OSError, ValueError):
                if name != "favicon.ico":
                    problems.append(f"Missing file: {name[:200]}")
                return await route.fulfill(status=404, body="")
            await route.fulfill(status=200, body=body, content_type=mimetypes.guess_type(name)[0] or "application/octet-stream")

        context = await browser.new_context(viewport={"width": size[0], "height": size[1]}, accept_downloads=False,
                                            service_workers="block")
        try:
            await context.route("**/*", answer)
            page = await context.new_page()
            page.set_default_timeout(3_000)
            page.on("pageerror", lambda error: problems.append(f"Script error: {str(error)[:300]}"))
            # The browser logs each file it could not load, which is already listed above by name.
            page.on("console", lambda entry: problems.append(f"Console error: {entry.text[:300]}")
                    if entry.type == "error" and not entry.text.startswith("Failed to load resource") else None)
            await page.goto(url, wait_until="load", timeout=10_000)
            await page.wait_for_timeout(300)
            for kind, selector, text in steps:
                try:
                    await (page.click(selector) if kind == "click" else page.fill(selector, text))
                    await page.wait_for_timeout(200)
                except Exception as exc:
                    problems.append(f"Could not {kind} {selector[:100]}: {str(exc).splitlines()[0][:200]}")
                    break
            problems.extend(await page.evaluate(_LAYOUT))
            return {"title": (await page.title())[:300], "problems": problems,
                    "text": (await page.locator("body").inner_text()).strip()}
        finally:
            with contextlib.suppress(Exception):
                await context.close()


# What a person would see at once and a text reading would not.
_LAYOUT = """() => {
  const found = [], wide = document.documentElement.clientWidth;
  if (document.documentElement.scrollWidth > wide + 1) {
    const outside = [...document.body.querySelectorAll('*')].filter(item => item.getBoundingClientRect().right > wide + 1);
    const name = item => item.tagName.toLowerCase() + (item.id ? '#' + item.id : '')
      + (typeof item.className === 'string' && item.className.trim() ? '.' + item.className.trim().split(/\\s+/)[0] : '');
    found.push(`Wider than the screen (${document.documentElement.scrollWidth} of ${wide} pixels): `
      + [...new Set(outside.map(name))].slice(0, 4).join(', '));
  }
  if (wide < 600 && !document.querySelector('meta[name=viewport]'))
    found.push('No viewport meta tag, so a real phone shows the page shrunk');
  for (const image of [...document.images].filter(item => item.complete && !item.naturalWidth).slice(0, 5))
    found.push(`Image not shown: ${(image.getAttribute('src') || '').slice(0, 200)}`);
  if (!document.body.innerText.trim() && !document.querySelector('canvas, svg, img, video')) found.push('The page is empty');
  return found;
}"""


def _action(item: Any) -> tuple[str, str, str]:
    if isinstance(item, dict) and all(isinstance(value, str) for value in item.values()):
        if item.keys() == {"click"}:
            return "click", item["click"], ""
        if item.keys() == {"fill", "text"}:
            return "fill", item["fill"], item["text"]
    raise ValueError('Each action must be {"click": selector} or {"fill": selector, "text": value}')
