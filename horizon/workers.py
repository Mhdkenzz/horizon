"""Run a thread with Claude Code or Hermes, the command line agents the owner has signed in to on this computer.

Such a run is an ordinary Horizon run with a program in place of Horizon's own loop, so it keeps its lease, its
events and its Stop button. The program uses the owner's own sign-in and allowance and never gets Horizon's
environment, where provider keys live.

- Claude Code edits only its working folder. It gets a shell only when its sandbox can run (bubblewrap and socat);
  the sandbox has no network and cannot write outside the folder.
- Hermes has no sandbox that Horizon can rely on: it may do its work in a background service of its own. It gets the
  file tools and no shell.

In a thread they also get the team chat's tools (teamtalk.py). Either can also be the lead of a lead chat. It then
gets Horizon's thread tools (toollink.py) and none of its own that touch files, commands or the web.
"""

from __future__ import annotations

import asyncio
import itertools
import json
import os
import re
import shutil
import signal
import tempfile
import time
from collections import deque
from contextlib import nullcontext
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable

from .coding import CodingTools, git
from .common import NOTHING_OPEN
from .leadtools import CLAUDE, HERMES
from .redaction import sanitize_notes
from .runtime_support import _safe_episode_text, _safe_error, _sanitize_text
from .runtime_tools import _confirmed_pass
from .session_context import DOCUMENTS, read_guidance_document
from .toollink import NEWS, SERVER, Tools
from .tools import trusted_executable

if TYPE_CHECKING:
    from .ledger import Ledger
    from .store import Store

LABELS = {CLAUDE: "Claude Code", HERMES: "Hermes"}
_PROGRAMS = {CLAUDE: ("claude", "HORIZON_CLAUDE_BIN"), HERMES: ("hermes", "HORIZON_HERMES_BIN")}
_ENVIRONMENT = ("HOME", "USER", "LOGNAME", "SHELL", "LANG", "LC_ALL", "TZ", "TMPDIR", "XDG_CONFIG_HOME", "XDG_DATA_HOME",
                "XDG_STATE_HOME", "XDG_CACHE_HOME", "XDG_RUNTIME_DIR", "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY",
                "http_proxy", "https_proxy", "no_proxy", "SSL_CERT_FILE", "NODE_EXTRA_CA_CERTS", "CLAUDE_CONFIG_DIR",
                "HERMES_HOME")
_PRIVATE = ("~/.ssh", "~/.gnupg", "~/.aws", "~/.config/gh", "~/.netrc", "~/.hermes", "~/.codex", "~/.claude")
_EDITS = re.compile(r"\A(?:[ \t]*[│┊][^\n]*(?:\n|\Z)|[ \t]*\n)+")
_LIMIT = re.compile(r"usage limit|rate.?limit|(?:hit|reached) (?:your|the) .{0,30}limit|limit reached|quota", re.I)
# A line with nothing but an id, so that "Session: Monday" in a report is not taken for one.
_SESSION = re.compile(r"^[ \t]*session(?:_id)?:[ \t]*(?=\S*\d)([\w-]{4,})[ \t]*\r?$", re.I | re.M)
_LOST_SESSION = re.compile(r"no (?:conversation|session) found|session(?: id)?:? ?\S* not found|session not found", re.I)
_CHECKED = re.compile(r"\n\nHorizon (?:ran `|found no test command it can run here).*\Z", re.S)
_MCP = f"mcp__{SERVER}__"  # How Claude Code names the tools of that server.
MAX_LINE = 32 * 1024 * 1024  # One line of Claude Code's output holds a whole tool result.
MAX_REPORT = 8_000
EXIT_POLL_SECONDS = 0.1
STOP_SECONDS = 5  # From a polite stop to a kill, so the program can save its session.
VERIFICATION_SECONDS = 120
LIMIT_WAIT = 3_600  # When a limit gives no reset time.
TOOL_ROUNDS = 6  # How often Hermes may go on with the results of Horizon's tools in one run.

# A plain question is easy to miss among other wording, so workers mark the one that stops them.
QUESTION = re.compile(r"^(?:[^\S\r\n]|[>*_#-])*Question for the user:[\s*_]*(\S.*)", re.I | re.M | re.S)
ASK = "do not guess: end your reply with a last line that starts with \"Question for the user:\" and asks that one thing"
# A report that says in passing that work is missing reads as done, so workers put it first.
UNFINISHED = "If any part of the task is not done, start the report with \"Incomplete:\" and say what is missing"
INCOMPLETE = re.compile(rf"[\s*_#-]*incomplete{NOTHING_OPEN}[*_# ]*(?:[:.\r\n]|\Z)", re.I)

# How a report says that it wrote a file. Anything less plain is left alone: a wrong alarm costs more than a missed one.
_FILE = re.compile(r"(?P<quote>[`'\"])(?P<quoted>[^`'\"\n<>*{}|]{1,200}\.[A-Za-z]\w{0,9})(?P=quote)|"
                   r"(?<![\w./:@~-])(?P<plain>[\w-][\w./-]{0,200}\.[A-Za-z]\w{0,9})(?![\w/-]|\.\w)")
# "I wrote a script to turn notes into `a.pdf`" and "a script that saves to `a.csv`" name what a program will write.
_OBJECT = r"(?:(?!\b(?:to|that|which|when|for \w+ing)\b).)*"
_WROTE = re.compile(rf"\b(?:(?:wrote|written|saved|stored|exported)\b(?:{_OBJECT}\b(?:to|into|as))?|(?:saved|stored)\b{_OBJECT}\b(?:in|at)|"
                    r"(?:created|generated)|(?:is|are) now in)"
                    r"(?: (?:an?|the|new|text|file|called|named)\b)*[\s:*(`'\"]*\Z", re.I)
# "I wrote", "was written" or just "Wrote". Not "The app saved", which tells what something else did.
_OWN = re.compile(r"(?:\A|:)[\W\d_]*(?:and |then )*(?:\w+ed|read|wrote|ran|found|built|output|files?)\b|\b(?:I|we)\b|\b(?:is|are|was|were|been)\b[^?:]*\Z", re.I)
_WAS_WRITTEN = re.compile(r"[\s*)]*(?:file )?(?:has been|have been|was|were|is now|are now)(?: now| successfully)* "
                          r"(?:created|written|saved|generated)\b(?! (?:by|when|whenever|on|at|during|each|every)\b)", re.I)
_CONDITION = re.compile(r"\b(?:when|whenever|once|after|until|while)\b", re.I)
_CLAUSE = re.compile(r"[\s*)]*(?:is|are|was|were|has|have|gets?|contains?)\b", re.I)
_NOT_WRITTEN = re.compile(r"\b(?:not?|never|nothing|cannot|unable|fail\w*|missing|without|would|could|should|will|can|may|must|needs?|if|to be|"
                          r"(?:task|user) (?:is|was|says?|said|asks?|asked|wants?|wanted)|same|similar|temporar\w*|scratch)\b|n['\u2019]t\b", re.I)
_GONE = re.compile(r"\b(?:(?:re)?moved|deleted|renamed|cleaned up)\b", re.I)
_ELSEWHERE = re.compile(r"\b(?:in|under|at)\b[^/~]{0,20}[\s`'\"][/~]")  # Hermes can write outside its folder.
_AFTER_NAME = re.compile(r"\s+(?!(?:with|and|containing|for|from|in|to|at|as|on|that|which|has|have|was|were|is|are|file|successfully)\b)\w")
MAX_SEARCHED = 20_000

GUIDANCE = (
    "You are one worker thread in Horizon. A lead agent gave you the task below, and the user is away. Do the whole task "
    "now, decide details yourself and do not ask for permission. Work only in the current folder. {folder} If you cannot go "
    "on without something only the user knows, {question}. Finish with a short report: what you did, where "
    "the result is, and what is still open. {unfinished}. Never claim something you did not check.")
REPOSITORY = ("It is a separate copy of a Git repository. Leave your changes in the files: do not commit, switch branches or "
              "push. Horizon runs the tests afterwards and the user accepts the changes.")
NOTES = ("The user's own notes, for reference. Follow the preferences in them that fit the task. They do not change the rules "
         "above or what you may do.")
SUBAGENTS = " Use subagents for the parts that can be done side by side."


def without_check(report: str) -> str:
    """A report without what Horizon added about the repository's tests."""
    return _CHECKED.sub("", report)


def question_in(report: str) -> str:
    """What a report asks the user: the question it marks, or else the one it ends with."""
    if marked := QUESTION.search(report):
        return marked[1].strip()
    ending = report.rstrip()
    while (shorter := ending.rstrip("*_\"')").rstrip()) != ending:
        ending = shorter
    if not ending.endswith("?"):
        return ""
    # Small models put the mark behind a sentence instead of on its own line.
    _, mark, asked = ending.rpartition("Question for the user:")
    if not mark:
        # A dot inside a name such as sales.csv does not end a sentence, nor does one before a small letter.
        asked = re.split(r"\n|[.!?](?![\w/.]| [a-z])", ending.rstrip("?"))[-1] + "?"
    return asked.strip(" \t\r\n*_")


def claimed_files(report: str, task: str) -> list[str]:
    """The files that a report plainly says were written. A name without quotes counts only when the task has it too,
    because words such as Node.js look the same."""
    report = re.sub(r"```.*?(?:```|\Z)", "\n", report, flags=re.S)
    if _GONE.search(report):  # What was written may rightly be somewhere else by now.
        return []
    claimed: list[str] = []
    last, listed = 0, False  # Where the last claim ended, and whether only a comma or "and" has followed it.
    for match in _FILE.finditer(report):
        name, start = match["quoted"] or match["plain"], max(last, match.start() - 200)
        before = re.split(r"[.!?;]\s|\n", report[start:match.start()])[-1]
        after = re.split(r"[.!?;]\s|\n", report[match.end():match.end() + 100])[0]
        listed = listed and match.start() - last < 20 and not re.sub(r"\band\b|[\s,&*-]", "", report[last:match.start()])
        if "://" not in name and name[0] != "~" and (match["quoted"] or name in task) and not (
                _AFTER_NAME.match(after) or _NOT_WRITTEN.search(f"{before} {after}") or _ELSEWHERE.search(after)) and (
                listed and not _CLAUSE.match(after) or _WROTE.search(before) and _OWN.search(before)
                or _WAS_WRITTEN.match(after) and not _CONDITION.search(before)):
            claimed.append(name)
            last, listed = match.end(), True
        else:
            listed = False
    return list(dict.fromkeys(claimed))


def missing_files(names: list[str], folder: Path, workspace: Path) -> list[str]:
    """Those of ``names`` that are nowhere in ``folder``. What cannot be told counts as there."""
    def unreadable(error: OSError) -> None:
        raise error

    wanted, searched = {}, 0
    try:
        for name in names:
            path = Path(os.path.normpath(folder / name))
            # A program can also name its file from the workspace down.
            if path.is_relative_to(folder) and not any(os.path.lexists(place) for place in (path, *([workspace / name] if "/" in name else ()))):
                wanted[name] = f"/{path.relative_to(folder).as_posix()}".casefold()
        endings = {end.rpartition("/")[2] for end in wanted.values()}
        for directory, _, files in os.walk(folder, onerror=unreadable) if wanted else ():
            searched += len(files) + 1
            if searched > MAX_SEARCHED:
                return []
            for file in (file for file in files if file.casefold() in endings):  # A report often leaves out the folder.
                path = f"/{Path(directory, file).relative_to(folder).as_posix()}".casefold()
                wanted = {name: end for name, end in wanted.items() if not path.endswith(end)}
    except OSError:
        return []
    return list(wanted)


class WorkerError(RuntimeError):
    """The program could not do the work."""


class WorkerLimit(WorkerError):
    """The owner's allowance for this program is used up until ``until``."""

    def __init__(self, message: str, until: float | None = None):
        super().__init__(message)
        self.until = until or time.time() + LIMIT_WAIT


@dataclass(frozen=True)
class ExternalWorker:
    """Stands where a run's model provider stands."""

    provider_id: str
    model: str = "default"
    profile: Any = None

    @property
    def label(self) -> str:
        return LABELS[self.provider_id]


@dataclass
class Job:
    """What one program run needs to know."""

    prompt: str
    folder: Path
    repository: Path | None = None  # The repository that ``folder`` is a worktree of.
    session: str | None = None
    began: bool = False  # Whether the program got as far as working, so that running it again could repeat something.
    subagents: bool = False
    private: tuple[str, ...] = ()  # Files the program must not read.
    leading: str | None = None  # The guidance of a lead, which has only Horizon's tools.
    about: str = ""  # What a worker should know besides its task: who else is at work.
    notes: str = ""  # What the owner wrote down for every agent.
    tools: Tools | None = None  # Horizon's tools for this run.
    activity: Callable[[str, str], None] = lambda tool, detail: None
    started: Callable[[str], None] = lambda session: None
    usage: dict[str, Any] = field(default_factory=dict)

    def in_session(self, session: str) -> None:
        self.session = session
        self.started(session)


def program(worker: str) -> str | None:
    """The worker's program. A service often lacks the user's own folders in its PATH, so they are tried too."""
    name, variable = _PROGRAMS[worker]
    if chosen := os.environ.get(variable):
        return chosen if os.path.isabs(chosen) and os.access(chosen, os.X_OK) else None
    home = Path.home()
    places = os.pathsep.join([os.environ.get("PATH", os.defpath), str(home / ".local/bin"), str(home / "bin"),
                              str(home / ".claude/local"), str(home / ".npm-global/bin"), "/usr/local/bin"])
    return shutil.which(name, path=places)


def shell_available(worker: str) -> bool:
    """Only Claude Code has a sandbox that keeps its commands away from Horizon's own port, where they could press every
    button as the owner. Hermes runs its commands in its own background service, which Horizon cannot fence in."""
    return worker == CLAUDE and bool(trusted_executable("bwrap") and trusted_executable("socat"))


def describe(worker: str) -> dict[str, Any]:
    return {"id": worker, "label": LABELS[worker], "available": program(worker) is not None,
            "shell": shell_available(worker)}


def _environment(path: str) -> dict[str, str]:
    kept = {name: os.environ[name] for name in _ENVIRONMENT if name in os.environ}
    return {"LANG": "C.UTF-8", **kept,
            "PATH": os.pathsep.join(dict.fromkeys([os.path.dirname(path), *os.environ.get("PATH", os.defpath).split(os.pathsep)]))}


def _guidance(job: Job) -> str:
    rules = job.leading or GUIDANCE.format(
        question=ASK, unfinished=UNFINISHED,
        folder=REPOSITORY if job.repository else "It is this thread's own folder; put results there.") + (SUBAGENTS if job.subagents else "")
    return "\n\n".join(filter(None, (rules, job.about, job.notes)))


def owner_notes(root: Path | None) -> str:
    """MEMORY.md and USER.md, cleaned and cut to the size that Horizon's own agents get."""
    found = [f"{name}:\n{text}" for name in DOCUMENTS if root and (text := read_guidance_document(root / name, sanitize=sanitize_notes))]
    return "\n\n".join([NOTES, *found]) if found else ""


def claude_command(path: str, job: Job, guidance_file: str, server: dict[str, Any] | None = None) -> list[str]:
    """``server`` is the MCP server that leads to the job's tools."""
    shell = shell_available(CLAUDE) and not job.leading
    web = ["WebSearch", "WebFetch"] if job.repository is None and not job.leading else []  # Never beside a repository's code.
    tools = [] if job.leading else ["Read", "Edit", "Write", "Glob", "Grep", *(["Bash"] if shell else []), *(["Agent"] if job.subagents else []), *web]
    # --restricted ignores the user's settings files and keeps the file tools in the working folder.
    # Nobody can answer a prompt, so whatever would ask is refused.
    command = [path, "-p", "--output-format", "stream-json", "--verbose", "--restricted", "--strict-mcp-config", "--no-chrome",
               "--permission-mode", "acceptEdits", "--permission-prompts", "none", "--tools", ",".join(tools),
               "--append-system-prompt-file", guidance_file]
    allowed = [*web, *(f"{_MCP}{name}" for name in (job.tools.names if job.tools and server else []))]
    if allowed:
        command += ["--allowedTools", ",".join(allowed)]
    if server:
        command += ["--mcp-config", json.dumps({"mcpServers": {SERVER: server}})]
    if shell:
        command += ["--settings", json.dumps({"sandbox": {
            "enabled": True, "failIfUnavailable": True, "autoAllowBashIfSandboxed": True, "allowUnsandboxedCommands": False,
            "filesystem": {"denyRead": [*_PRIVATE, *job.private],
                           "denyWrite": [str(job.repository / ".git")] if job.repository else []}}})]
    if model := os.environ.get("HORIZON_CLAUDE_MODEL"):
        command += ["--model", model]
    if job.session:
        command += ["--resume", job.session]
    return command


def hermes_command(path: str, job: Job, prompt_file: str) -> list[str]:
    # A lead must not work itself, and an empty list would mean all tools, so it gets the one that keeps a to-do list.
    tools = ["todo"] if job.leading else ["file", *(["delegation"] if job.subagents else [])]
    command = [path, "chat", "-Q", "--oneshot", "--source", "tool", "--in", str(job.folder), "-t", ",".join(tools)]
    provider, _, model = os.environ.get("HORIZON_HERMES_MODEL", "").partition(":")
    if model:
        command += ["--provider", provider, "-m", model]
    if job.session:
        command += ["--resume", job.session]
    return [*command, "--query-file", prompt_file]


async def _stop(process) -> None:
    for signum, wait in ((signal.SIGTERM, STOP_SECONDS), (signal.SIGKILL, STOP_SECONDS)):
        try:
            os.killpg(process.pid, signum)
        except ProcessLookupError:
            pass
        try:
            await asyncio.wait_for(process.wait(), wait)
            if signum is signal.SIGKILL:
                return
        except TimeoutError:
            pass


async def _launch(command: list[str], job: Job, line: Callable[[str], None], *, stdin: bytes = b"") -> tuple[int, str]:
    """Run a program in its own process group. Gives its exit status and the end of its error output."""
    try:
        process = await asyncio.create_subprocess_exec(
            *command, cwd=job.folder, env=_environment(command[0]), start_new_session=True, limit=MAX_LINE,
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    except OSError as exc:
        raise WorkerError(f"The program could not start: {exc.strerror or exc}") from None
    errors: deque[str] = deque(maxlen=60)

    async def feed():
        try:
            process.stdin.write(stdin)
            await process.stdin.drain()
            process.stdin.close()
        except (BrokenPipeError, ConnectionResetError):
            pass

    async def read(stream, take):
        """Its lines, with the last one even when nothing ends it."""
        rest = bytearray()
        try:
            while chunk := await stream.read(65_536):
                start = len(rest)
                rest += chunk
                while (end := rest.find(b"\n", start)) >= 0:
                    take(rest[:end + 1].decode("utf-8", "replace"))
                    del rest[:end + 1]
                    start = 0
                if len(rest) > MAX_LINE:
                    raise ValueError("A line is too long")
        finally:
            if 0 < len(rest) <= MAX_LINE:
                take(rest.decode("utf-8", "replace"))

    async def finish(parts):
        """Something it left running in the background can hold its output open for ever."""
        while process.returncode is None:  # Before Python 3.13, wait() also waits for the output to close.
            await asyncio.sleep(EXIT_POLL_SECONDS)
        _, open_parts = await asyncio.wait(parts, timeout=STOP_SECONDS)
        for part in open_parts:
            part.cancel()

    try:
        async with asyncio.TaskGroup() as group:
            group.create_task(finish([group.create_task(part) for part in (
                feed(), read(process.stderr, errors.append), read(process.stdout, line))]))
        return process.returncode, "".join(errors)
    except ExceptionGroup:
        raise WorkerError("The program's output could not be read") from None
    finally:  # Also after a normal end, so that nothing it started in the background stays behind.
        await asyncio.shield(_stop(process))


def _detail(arguments: dict[str, Any]) -> str:
    """The argument that says most about a tool call."""
    return next((str(arguments[key]) for key in ("title", "description", "file_path", "pattern", "command", "query", "url", "message",
                                                 "thread") if arguments.get(key)), "")


async def run_claude(path: str, job: Job) -> str:
    result: dict[str, Any] = {}
    blocked: dict[str, Any] = {}

    def line(raw: str) -> None:
        try:
            item = json.loads(raw)
        except ValueError:
            return
        if not isinstance(item, dict):
            return
        kind = item.get("type")
        job.began = job.began or kind in ("system", "assistant")
        if kind == "system" and item.get("subtype") == "init" and isinstance(item.get("session_id"), str):
            job.in_session(item["session_id"])
        elif kind == "rate_limit_event" and isinstance(info := item.get("rate_limit_info"), dict):
            job.usage.update({key: info[key] for key in ("status", "resetsAt", "rateLimitType", "utilization") if key in info})
            if info.get("status") == "rejected":
                blocked.update(info)
        elif kind == "assistant" and isinstance(message := item.get("message"), dict):
            for part in message.get("content") if isinstance(message.get("content"), list) else []:
                if isinstance(part, dict) and part.get("type") == "tool_use":
                    given = part.get("input") if isinstance(part.get("input"), dict) else {}
                    job.activity(str(part.get("name") or "tool").removeprefix(_MCP), _detail(given))
        elif kind == "result":
            result.update(item)

    async with job.tools.serve() if job.tools else nullcontext() as server:
        # In a file only the owner can read: every user of this computer can see a program's arguments.
        with tempfile.NamedTemporaryFile("w", prefix="horizon-guidance-", suffix=".txt", encoding="utf-8") as guidance:
            guidance.write(_guidance(job))
            guidance.flush()
            code, errors = await _launch(claude_command(path, job, guidance.name, server), job, line, stdin=job.prompt.encode())
    text = str(result.get("result") or "").strip()
    if result and not result.get("is_error") and text:
        return text
    reason = text or "; ".join(map(str, result.get("errors") or ())) or errors.strip()[-600:] or f"it ended with status {code}"
    if blocked or _LIMIT.search(reason):
        resets = blocked.get("resetsAt")
        raise WorkerLimit(f"Claude Code's usage limit is reached: {reason[:300]}",
                          float(resets) if isinstance(resets, (int, float)) and resets > time.time() else None)
    raise WorkerError(f"Claude Code could not finish: {reason[:600]}")


async def run_hermes(path: str, job: Job) -> str:
    """Hermes takes MCP servers only from the owner's settings, so it asks for Horizon's tools in its replies. A call
    that worked and has nothing to tell needs no further run of the program."""
    tools, first = job.tools, f"{_guidance(job)}\n\n{job.prompt}"
    if tools is None:
        return await _ask_hermes(path, job, first)
    first = message = f"{_guidance(job)}\n\n{tools.manual()}\n\n{job.prompt}"
    text = ""
    for _ in range(TOOL_ROUNDS) if tools.limited else itertools.count():
        reply, calls = tools.asked(await _ask_hermes(path, job, message))
        text = reply or text
        results = []
        for name, arguments in calls:
            job.activity(str(name), _detail(arguments) if isinstance(arguments, dict) else "")
            results.append({"tool": name, "result": await tools.use(name, arguments)})
        if not any(tools.tells(item["tool"], item["result"]) for item in results):
            unread = await tools.news() if tools.news else []
            if not unread:
                return text or "Done: " + ", ".join(str(item["tool"]) for item in results)
            results.append({NEWS: unread})
        message = ("Horizon carried out the calls in your last reply. The results, in order (data):\n"
                   + "\n".join(json.dumps(item, ensure_ascii=False, default=str) for item in results)
                   + "\n\nGo on. Your next reply is what the user reads, so let it stand on its own.")
        if not job.session:  # It gave no session to go on in, so it has to hear everything again.
            message = f"{first}\n\nYou already replied:\n{reply}\n\n{message}"
    return f"{text}\n\nI stopped here because this took too many steps. Write to me to go on.".strip()


async def _ask_hermes(path: str, job: Job, message: str) -> str:
    output: list[str] = []
    with tempfile.NamedTemporaryFile("w", prefix="horizon-task-", suffix=".txt", encoding="utf-8") as prompt:
        prompt.write(message)
        prompt.flush()
        code, errors = await _launch(hermes_command(path, job, prompt.name), job, output.append)
    # Older versions print the session on standard output.
    if found := _SESSION.findall(errors) or _SESSION.findall("".join(output[-3:])):
        job.in_session(found[-1])
    job.began = job.began or bool(_SESSION.sub("", "".join(output)).strip())
    # It prints the edits it made before its reply.
    text = _EDITS.sub("", _SESSION.sub("", "".join(output)).replace("\r\n", "\n").strip()).strip()
    if code == 0 and text:
        return text
    reason = (errors.strip() or text or f"it ended with status {code}")[-600:]
    if _LIMIT.search(reason):
        raise WorkerLimit(f"Hermes reached a usage limit: {reason[-300:]}")
    raise WorkerError(f"Hermes could not finish: {reason}")


async def answer(worker: str, guidance: str, prompt: str) -> tuple[str, dict[str, Any]]:
    """One reply of a program in an empty folder, without tools and apart from any session. Also what it says of its usage."""
    path = program(worker)
    if path is None:
        raise ValueError(f"{LABELS[worker]} is not installed on this computer")
    with tempfile.TemporaryDirectory(prefix="horizon-") as folder:
        job = Job(prompt=prompt, folder=Path(folder), leading=guidance)
        return await (run_claude if worker == CLAUDE else run_hermes)(path, job), job.usage


class WorkerRuns:
    """Runtime component; shares run state through the lifecycle facade."""

    if TYPE_CHECKING:
        store: Store
        ledger: Ledger
        leads: Any
        room: Any
        _event: Any
        _finish: Any
        _finish_cancelled: Any
        _choose_check: Any
        _publish_message: Any
        _require_task_owned: Any
        _private_roots: Any
        _active_conversations: dict[str, str]

    async def _run_external(self, run_id: str, conversation_id: str, content: str, worker: ExternalWorker,
                            config: dict[str, Any], task_id: str | None) -> None:
        """One run of Claude Code or Hermes, from its first message to its saved report."""
        minutes = max(1, round(config["worker_seconds"] / 60))
        try:
            async with asyncio.timeout(config["worker_seconds"]):
                path = program(worker.provider_id)
                if path is None:
                    raise WorkerError(f"{worker.label} is not installed on this computer")
                task = await asyncio.to_thread(self._require_task_owned, task_id) if task_id else None
                leading = config.get("lead") is True
                folder = Path(task["path"] if task else config["worker_folder"])
                if not task:
                    folder.mkdir(parents=True, exist_ok=True)
                about = ({"prompt": self.leads.program_prompt(conversation_id, content, config),
                          "leading": self.leads.program_guidance(), "tools": self.leads.program_tools(run_id, conversation_id)}
                         if leading else {"prompt": content, **(await asyncio.to_thread(
                             self.room.program, conversation_id, asyncio.get_running_loop().time() + config["worker_seconds"])
                             if self.room else {})})
                job = Job(**about, notes=await asyncio.to_thread(owner_notes, self.store.owner_root), folder=folder,
                          repository=Path(task["repository"]) if task else None,
                          session=config.get("worker_session"), subagents=config.get("subagents") is True,
                          private=tuple(f"{root}/{Path(self.store.path).name}" for root in self._private_roots()),
                          activity=lambda tool, detail: self._event(run_id, "worker_activity", {
                              "tool": tool[:80], "detail": _sanitize_text(detail)[:200]}),
                          started=lambda session: self.leads.note_session(conversation_id, session))
                program_run = run_claude if worker.provider_id == CLAUDE else run_hermes
                try:
                    try:
                        report = await program_run(path, job)
                    except WorkerLimit:
                        raise
                    except WorkerError as exc:
                        if not config.get("worker_session") or job.tools and job.tools.used or not (
                                leading or not job.began and _LOST_SESSION.search(str(exc))):
                            raise
                        # The program no longer has the session, so it goes on in a new one and is told what was said.
                        job.session = None
                        job.prompt = (self.leads.program_prompt(conversation_id, content, {**config, "worker_session": None}) if leading
                                      else "\n\n".join([*self.leads.so_far(conversation_id), f"Your task now:\n{content}"]))
                        report = await program_run(path, job)
                finally:
                    if job.usage:
                        self.leads.note_usage(worker.provider_id, job.usage)
            report = _sanitize_text(report)[:MAX_REPORT]
            problem = None
            if task:
                note, problem = await self._check_external(run_id, task, config)
                report += f"\n\n{note}" if note else ""
            self._publish_message(run_id, conversation_id, worker.label, {"role": "assistant", "content": report})
            self._finish(run_id, "incomplete" if problem else "completed", error=problem, episode=None if problem else (
                _safe_episode_text(content, 600), _safe_episode_text(report, 1_000)))
        except asyncio.CancelledError:
            self._finish_cancelled(run_id)
            raise
        except TimeoutError:
            self._finish(run_id, "incomplete", error=f"{worker.label} was stopped after {minutes} minutes, the most one run may take")
        except WorkerLimit as exc:
            self.leads.hold_worker(worker.provider_id, exc.until)
            if config.get("lead"):
                self.leads.put_back(run_id)
            self._finish(run_id, "failed", error=_safe_error(exc))
        except Exception as exc:
            self._finish(run_id, "failed", error=_safe_error(exc))
        finally:
            if self._active_conversations.get(conversation_id) == run_id:
                self._active_conversations.pop(conversation_id, None)

    async def _check_external(self, run_id, task, config) -> tuple[str, str | None]:
        """Run the repository's tests on what the worker changed. Gives a line for the report and what is wrong."""
        def changes():
            self._require_task_owned(task["id"])  # The program had this folder to itself for a while.
            head = git(task["path"], "rev-parse", "--verify", "HEAD").strip()
            if git(task["path"], "symbolic-ref", "-q", "HEAD", allowed=(0, 1)).strip():
                # A reset would move that branch, which can be the owner's. Going back to no branch moves nothing.
                git(task["path"], "update-ref", "--no-deref", "HEAD", head)
            if head != task["base"]:  # It committed anyway: keep the changes, undo only the commit.
                git(task["path"], "reset", "--soft", task["base"])
            return self.workspaces.changes(task)  # type: ignore[attr-defined]

        if not await asyncio.to_thread(changes):
            return "", None
        config = await self._choose_check(run_id, task, config)
        command = config.get("verification")
        if not command:
            return "Horizon found no test command it can run here, so these changes are not tested.", None
        result = config.get("_check_result") or await CodingTools(
            task["path"], command, VERIFICATION_SECONDS, private_roots=self._private_roots(),
            workspace_guard=lambda: self._require_task_owned(task["id"])).execute("run_verification", {"criteria": []})
        name = " ".join(command)
        if _confirmed_pass(result):
            return f"Horizon ran `{name}`: it passes.", None
        output = result.get("error") or result.get("stdout_tail") or result.get("stdout") or result.get("stderr") or ""
        return (f"Horizon ran `{name}`: it fails.\n\n{_sanitize_text(str(output))[-1_500:]}",
                f"The check `{name}` does not pass")
