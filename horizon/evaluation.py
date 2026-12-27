"""Headless evaluation of coding runs: the same repository tasks across several models.

Each attempt gets a fresh Git repository, database and worktree, so attempts cannot see each other.
A run's own verdict is reported next to an independent grading check that the model never sees.
The grade command only reports values, as JSON on its last line of output; Horizon compares them with
the task's expected values outside the sandbox, and the expected values never enter the sandbox.
The grade runs as a separate process under a supervisor (``_BOOTSTRAP``). The supervisor is non-dumpable,
gets a per-attempt random nonce through a pipe that it drains and closes (the nonce is in no argv,
environment, file or open descriptor of the grader), starts the grader as a fresh interpreter whose output
goes only to pipes the supervisor holds, and reports the grader's final stdout line tagged with the nonce.
Output without the nonce is ignored.

What this guarantees: code under test, and the grader itself, cannot learn the nonce or reach the real
output channel (no shared frames or memory, no /proc/<ppid> memory, environment or descriptors, no
inherited descriptors), so it cannot print or write a fake verdict past the supervisor. What it does not:
the grader process still decides what it prints, so code it imports can change its final line (for
instance by printing a value and exiting 0). That only matters if the code knows the expected values,
which are hidden from the model. A process of the same user can also kill the supervisor, which yields
no verdict, never a pass.

Tasks carry tags (category, difficulty, family) for per-category scores, an optional reference
solution that ``check_suite`` uses to prove each task is solvable and not already solved, and optional
memories seeded into the attempt's owner Markdown so memory use can be measured. ``compare`` diffs two reports,
so a harness change can be scored against the same models before and after.

Tasks may also carry ``skills`` (objects with name, description and instructions, ``body`` accepted for
instructions) that are seeded as active skills, and ``evaluate(extra_skills=...)`` seeds a candidate skill
list into every attempt, so a skill can be A/B tested with ``skills=False`` versus the same suite with it.

Fast gate recipe for a small local model (memory and skill experiments)::

    horizon eval run --target ollama:qwen3:4b --tags easy --repeat 3 --jobs 3 --output new.json \\
        --baseline old.json
    horizon eval run --target ollama:qwen3:4b --tags easy --repeat 3 --jobs 3 --no-skills --output off.json
    horizon eval run --target ollama:qwen3:4b --tags easy --repeat 3 --jobs 3 --skills-file cand.json

``--jobs N`` runs N attempts at once (every attempt has its own store and directory); reports keep a
deterministic order. ``--tags`` and ``--tag`` are the same option.
"""
from __future__ import annotations

import asyncio
import datetime
import hashlib
import json
import re
import os
import secrets
import statistics
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

from .coding import CodingTools, Workspaces, command_args, git, sandbox_profile
from .ledger import Ledger, budgets_for
from .providers import prepare_provider
from .runtime import Runtime
from .session_context import DOCUMENT_LIMIT, write_owner_document
from .store import Store, skill_hash
from .tools import Toolbox

SUITES_DIRECTORY = Path(__file__).parent / "evals"
BUILTIN_SUITES = {path.stem: path for path in sorted(SUITES_DIRECTORY.glob("*.json"))}
DEFAULT_SUITE = "core"
BUILTIN_SUITE = BUILTIN_SUITES[DEFAULT_SUITE]
MEMORY_KINDS = ("preference", "decision")
# Grade programs reach the sandbox through a pipe, not argv, so they may be longer than other commands.
GRADE_CODE_LIMIT = 20_000
# Tool steps the harness takes on its own before the model acts; they are not the model's tool calls.
HARNESS_STEPS = {"repository_verification_precheck"}


def load_suite(path=None) -> dict[str, Any]:
    """Load a built-in suite by name ("core", "hard", "holdout", "repair") or a suite JSON file by path."""
    path = BUILTIN_SUITES.get(path, path) if isinstance(path, str) else path
    return validate_suite(json.loads(Path(path or BUILTIN_SUITE).read_text(encoding="utf-8")))


# Two programs run inside the grade sandbox.
#
# The supervisor (``_SUPERVISOR``, started with ``python3 -I`` so nothing in the repository can shadow its
# imports) is the only holder of the nonce:
#   1. it marks itself non-dumpable (prctl PR_SET_DUMPABLE=0), so other processes of the same user cannot read
#      its memory, environment or descriptors through /proc/<pid>/{mem,environ,fd} or ptrace it;
#   2. it reads the nonce and the grade command from an inherited pipe (argv holds only the descriptor number,
#      so the hidden test program is not in /proc/*/cmdline), drains and closes it;
#   3. it starts the grader as a brand-new interpreter process (subprocess, close_fds, stdin from /dev/null,
#      stdout and stderr on pipes only it reads), so code under test shares no memory, frames or descriptors
#      with it, and the nonce is in no child argv, environment, file or pipe;
#      and hands the program to it over a second pipe the runner drains and closes before running it;
#   4. it keeps only the tail of the grader's output (bounded memory) and, when the grader exits 0, writes
#      the grader's last stdout line tagged with the nonce to its own stdout. Any other outcome reports nothing.
# The runner (``_RUNNER``) is the grader process's entry point: it captures what the grader prints, runs the
# command (-c code, -m module or script) and ends with os._exit after one final write, so atexit hooks and
# early sys.exit calls in the code under test cannot print after, or instead of, the grader's final line.
# The runner holds no secret and no descriptor beyond stdio; stdout is a pipe to the supervisor alone.
_RUNNER = r"""
import collections, io, json, os, sys, traceback
class Tail(io.TextIOBase):
    # Keeps only the last CAP characters of what the grader prints, so a flood cannot exhaust memory.
    CAP = 262144
    def __init__(self):
        self.chunks = collections.deque()
        self.size = 0
    def writable(self):
        return True
    def write(self, data):
        if len(data) >= self.CAP:
            self.chunks.clear()
            data = data[-self.CAP:]
            self.size = 0
        if data:
            self.chunks.append(data)
            self.size += len(data)
        while self.size > self.CAP:  # trim from the front only when over the cap
            extra = self.size - self.CAP
            head = self.chunks[0]
            if len(head) <= extra:
                self.chunks.popleft()
                self.size -= len(head)
            else:
                self.chunks[0] = head[extra:]
                self.size -= extra
        return len(data)
    @property
    def text(self):
        return "".join(self.chunks)
def run(kind, rest):
    capture = sys.stdout = Tail()
    sys.path.insert(0, "/grader")
    sys.path.append("/workspace")
    namespace = {"__name__": "__main__"}
    try:
        import runpy
        if kind == "-c":
            sys.argv = ["-c", *rest[1:]]
            exec(compile(rest[0], "<string>", "exec"), namespace)
        elif kind == "-m":
            sys.argv = list(rest)
            runpy.run_module(rest[0], run_name="__main__", alter_sys=True)
        else:
            sys.argv = list(rest)
            sys.path.insert(0, os.path.dirname(os.path.abspath(rest[0])))
            runpy.run_path(rest[0], run_name="__main__")
    except BaseException:
        sys.stdout = sys.__stderr__
        traceback.print_exc()
        os._exit(1)
    last = capture.text.strip().rsplit("\n", 1)[-1]
    os.write(1, ("\n" + last + "\n").encode())
    os._exit(0)
def main():
    # The program to grade arrives on an inherited pipe (argv holds only the descriptor number), so it is
    # in no argv, environment or file that code under test could read through /proc.
    fd = int(sys.argv[1])
    chunks = []
    while True:
        chunk = os.read(fd, 65536)
        if not chunk:
            break
        chunks.append(chunk)
    os.close(fd)
    plan = json.loads(b"".join(chunks).decode())
    run(plan["kind"], plan["rest"])
main()
"""

_SUPERVISOR = r"""
import ctypes, json, os, selectors, subprocess, sys
OUT_CAP, ERR_CAP, LINE_CAP = 262144, 16384, 8000  # the verdict line must fit tools.OUTPUT_TAIL_BYTES
def split(args):
    index = 0
    while index < len(args):
        if args[index] in ("-c", "-m"):
            return args[:index], args[index], args[index + 1:]
        if args[index] in ("-W", "-X"):
            index += 1
        elif not args[index].startswith("-") or args[index] == "-":
            return args[:index], "script", args[index:]
        index += 1
    os._exit(1)
def main():
    libc = ctypes.CDLL(None, use_errno=True)
    libc.prctl(4, 0, 0, 0, 0)  # PR_SET_DUMPABLE = 0
    if libc.prctl(3, 0, 0, 0, 0) != 0:  # PR_GET_DUMPABLE: refuse to hold the nonce if this did not stick
        os._exit(1)
    fd = int(sys.argv[1])
    chunks = []
    while True:
        chunk = os.read(fd, 65536)
        if not chunk:
            break
        chunks.append(chunk)
    os.close(fd)
    plan = json.loads(b"".join(chunks).decode())
    nonce = plan["nonce"]
    flags, kind, rest = split(plan["args"])
    if "-I" not in flags:
        flags.insert(0, "-I")
    plan_read, plan_write = os.pipe()
    proc = subprocess.Popen([sys.executable, *flags, "-c", RUNNER, str(plan_read)], stdin=subprocess.DEVNULL,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, close_fds=True, pass_fds=(plan_read,))
    os.close(plan_read)
    try:
        data = json.dumps({"kind": kind, "rest": rest}).encode()
        while data:
            data = data[os.write(plan_write, data):]
    except OSError:
        pass
    os.close(plan_write)
    tails = {proc.stdout: b"", proc.stderr: b""}
    caps = {proc.stdout: OUT_CAP, proc.stderr: ERR_CAP}
    selector = selectors.DefaultSelector()
    for stream in tails:
        os.set_blocking(stream.fileno(), False)
        selector.register(stream, selectors.EVENT_READ)
    def pump(timeout):
        for key, _ in selector.select(timeout):
            try:
                chunk = os.read(key.fd, 65536)
            except BlockingIOError:
                continue
            if chunk:
                tails[key.fileobj] = (tails[key.fileobj] + chunk)[-caps[key.fileobj]:]
            else:
                selector.unregister(key.fileobj)
    while proc.poll() is None and selector.get_map():
        pump(0.2)
    code = proc.wait()
    for _ in range(64):  # what the grader left in the pipes; stray grandchildren holding them open are ignored
        if not selector.get_map():
            break
        pump(0)
    if tails[proc.stderr]:
        os.write(2, tails[proc.stderr])
    if code != 0:
        os._exit(1)
    last = tails[proc.stdout].decode("utf-8", "replace").strip().rsplit("\n", 1)[-1]
    if len(last.encode("utf-8", "replace")) > LINE_CAP:
        last = ""
    data = ("\n" + nonce + " " + last + "\n").encode()
    while data:
        data = data[os.write(1, data):]
    os._exit(0)
main()
"""
_BOOTSTRAP = f"RUNNER = {_RUNNER!r}\n" + _SUPERVISOR


def _grade_command_problem(command):
    """Why a grade command cannot run under the supervisor, or None. Supports -c code, -m module, a
    script path, and interpreter flags such as -u or -I."""
    if not isinstance(command, list) or len(command) < 2 or command[0] not in ("python", "python3"):
        return "grade must be a python3 command"
    kind, target, _ = _grade_target(command)
    if kind in ("-c", "-m"):
        return None if target else f"{kind} needs an argument"
    if kind == "script":
        return None if target != "-" else "grade cannot read its program from standard input"
    return "grade needs -c code, -m module or a script path"


def _bootstrap_command(command, nonce_fd):
    """Wrap a Python grade command in the supervisor. Its argv holds only the descriptor ``nonce_fd``, which
    carries the nonce and the command (see ``_plan``), so the grade program is never in argv or environment."""
    problem = _grade_command_problem(command)
    if problem:
        raise ValueError(problem)
    return ["python3", "-I", "-c", _BOOTSTRAP, str(nonce_fd)]


def _plan(command, nonce) -> bytes:
    return json.dumps({"nonce": nonce, "args": list(command[1:])}).encode()


def _verdict(grading, nonce):
    """The JSON value on the nonce-tagged line of a grade's output; (value, found)."""
    output = grading.get("stdout_tail") if grading.get("truncated") and "stdout_tail" in grading else grading.get("stdout")
    for line in reversed((output or "").split("\n")):  # Unicode line separators can be literal JSON text.
        if line.startswith(nonce + " "):
            try:
                return json.loads(line[len(nonce) + 1:]), True
            except ValueError:
                return None, False
    return None, False


def _grade_target(command):
    """Locate a Python command's inline code, module, or script target."""
    args, index = command[1:], 0
    while index < len(args):
        arg = args[index]
        if arg in ("-c", "-m"):
            return arg, args[index + 1] if index + 1 < len(args) else None, index + 1
        if arg in ("-W", "-X"):
            index += 2
        elif arg.startswith("-") and arg != "-":
            index += 1
        else:
            return "script", arg, index
    return None, None, None


def _copy_grade_file(files, relative, destination):
    text = files.get(relative)
    if not isinstance(text, str):
        return False
    target = destination / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")
    return True


def _trusted_grade_command(task, directory, destination):
    """Resolve suite-local grader code from the immutable suite fixture, never the edited worktree."""
    command = list(task["grade"])
    kind, target, index = _grade_target(command)
    files = task.get("files", {})
    if kind == "-c" or kind is None:
        return command, False

    if kind == "script":
        script = Path(target)
        if target.startswith("/workspace/"):
            relative = Path(target).relative_to("/workspace").as_posix()
        elif script.is_absolute():
            return command, False  # An absolute non-workspace script is not candidate-editable.
        else:
            relative = script.as_posix()
        normalized = Path(relative)
        if normalized.is_absolute() or ".." in normalized.parts:
            raise ValueError("Grade script must be a suite file or an absolute trusted path")
        relative = normalized.as_posix().removeprefix("./")
        if not _copy_grade_file(files, relative, destination):
            if (Path(directory) / relative).exists():
                raise ValueError(f"Grade script {relative} is in the candidate worktree, not the suite")
            raise ValueError(f"Grade script {relative} is missing from the suite files")
        command[index + 1] = "/grader/" + relative
        return command, True

    # For -m, snapshot any suite-local module and its package initializers. A module added only to
    # the editable worktree is refused instead of becoming trusted grader code.
    if not re.fullmatch(r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*", target):
        return command, False
    module_path = target.replace(".", "/")
    candidates = (module_path + ".py", module_path + "/__main__.py")
    module_file = next((path for path in candidates if path in files), None)
    if module_file is None:
        if any((Path(directory) / path).exists() for path in candidates):
            raise ValueError(f"Grade module {target} is in the candidate worktree, not the suite")
        return command, False
    _copy_grade_file(files, module_file, destination)
    parts = module_path.split("/")
    for end in range(1, len(parts) + 1):
        init_file = "/".join(parts[:end]) + "/__init__.py"
        if init_file in files:
            _copy_grade_file(files, init_file, destination)
    return command, True


async def _run_grader(task, directory):
    """Grade the files in ``directory``; return (grading result, reported value, found)."""
    with tempfile.TemporaryDirectory(prefix="horizon-grader-") as trusted_dir:
        grade_command, has_trusted_files = _trusted_grade_command(task, directory, Path(trusted_dir))
        return await _run_grader_command(task, directory, grade_command, trusted_dir, has_trusted_files)


async def _run_grader_command(task, directory, grade_command, trusted_dir, has_trusted_files):
    nonce = secrets.token_hex(16)
    read, write = os.pipe()

    def feed():  # off the event loop: the plan may exceed the pipe buffer
        try:
            data = _plan(grade_command, nonce)
            while data:
                data = data[os.write(write, data):]
        except Exception:
            pass
        finally:
            try:
                os.close(write)
            except OSError:
                pass

    feeder = threading.Thread(target=feed, daemon=True)
    try:
        tools = CodingTools(directory, _bootstrap_command(grade_command, read), 120,
                            sandbox=sandbox_profile(task.get("sandbox")),
                            readonly_binds=(((trusted_dir, "/grader"),) if has_trusted_files else ()))
        tools.extra_fds = (read,)
        feeder.start()
        grading = await tools.execute("run_verification", {"criteria": []})
    finally:
        started = feeder.ident is not None
        if not started:
            os.close(write)  # the thread never ran, so nothing else will close it
        os.close(read)  # a feeder still writing gets EPIPE and stops
        if started:
            await asyncio.to_thread(feeder.join, 5)
    value, found = _verdict(grading, nonce)
    return grading, value, found


# Git metadata and files that change how Git behaves; .gitignore and .github are ordinary files.
_GIT_METADATA = {".git", ".gitattributes", ".gitmodules"}


def _valid_files(files) -> bool:
    return isinstance(files, dict) and all(
        isinstance(path, str) and path and not Path(path).is_absolute() and ".." not in Path(path).parts
        and not any(part in _GIT_METADATA for part in Path(path).parts) and isinstance(text, str)
        for path, text in files.items())


def _skills(skills, where="skills") -> list[dict[str, str]]:
    """Normalize seeded skills to the store's schema (title, description, instructions)."""
    if not isinstance(skills, list):
        raise ValueError(f"{where}: skills is a list of objects with name, description and instructions")
    result = []
    for item in skills:
        if not isinstance(item, dict) or not set(item) <= {"name", "title", "description", "instructions", "body"}:
            raise ValueError(f"{where}: skills are objects with name, description and instructions")
        title, body = item.get("name", item.get("title")), item.get("instructions", item.get("body"))
        if not all(isinstance(value, str) and value.strip() for value in (title, item.get("description"), body)):
            raise ValueError(f"{where}: each skill needs a name, description and instructions")
        result.append({"title": title, "description": item["description"], "instructions": body})
    return result


def validate_suite(suite) -> dict[str, Any]:
    if not isinstance(suite, dict) or not isinstance(suite.get("tasks"), list) or not suite["tasks"]:
        raise ValueError("A suite is a JSON object with a nonempty tasks list")
    names = set()
    for task in suite["tasks"]:
        if not isinstance(task, dict) or not isinstance(task.get("name"), str) or task["name"] in names:
            raise ValueError("Each task needs a unique name")
        names.add(task["name"])
        if not task.get("files") or not _valid_files(task["files"]):
            raise ValueError(f"{task['name']}: files maps relative paths to text, with no Git metadata")
        if "reference" in task and (not task["reference"] or not _valid_files(task["reference"])):
            raise ValueError(f"{task['name']}: reference maps relative paths to text, with no Git metadata")
        if not isinstance(task.get("tags", []), list) or not all(
                isinstance(tag, str) and tag.strip() for tag in task.get("tags", [])):
            raise ValueError(f"{task['name']}: tags must be a list of names")
        memories = task.get("memories", [])
        if not isinstance(memories, list) or not all(
                isinstance(item, dict) and item.get("kind") in MEMORY_KINDS and set(item) <= {"kind", "key", "content"}
                and all(isinstance(item.get(key), str) and item[key].strip() for key in ("key", "content"))
                for item in memories):
            raise ValueError(f"{task['name']}: memories are objects with kind (preference or decision), key "
                             "and content")
        if len("\n".join(_memory_lines(memories))) > DOCUMENT_LIMIT:
            raise ValueError(f"{task['name']}: memory fixture must fit in a {DOCUMENT_LIMIT}-character MEMORY.md")
        _skills(task.get("skills", []), task["name"])
        if not isinstance(task.get("prompt"), str) or not task["prompt"].strip():
            raise ValueError(f"{task['name']}: prompt is required")
        for key in ("verification", "grade", "expect"):
            if key not in task:
                raise ValueError(f"{task['name']}: {key} is required")
        try:
            json.dumps(task["expect"], allow_nan=False)
        except (TypeError, ValueError):
            raise ValueError(f"{task['name']}: expect must be plain JSON, without NaN or infinity") from None
        command_args(task["verification"])
        try:
            _bootstrap_command(command_args(task["grade"], GRADE_CODE_LIMIT), 0)
        except ValueError as exc:
            raise ValueError(f"{task['name']}: {exc}") from None
        sandbox_profile(task.get("sandbox"))
        budgets_for("coding", task.get("budgets", {}))
    return suite


def _same_json(left, right) -> bool:
    """Equal as JSON documents: true is not 1 and 1 is not 1.0, unlike Python's ==."""
    try:  # NaN and infinities are not JSON, so a result containing them never matches.
        return json.dumps(left, sort_keys=True, allow_nan=False) == json.dumps(right, sort_keys=True, allow_nan=False)
    except ValueError:
        return False


def _failed_checks(reported, expect) -> list[str] | None:
    """Names of the hidden checks that did not match, for grades that report an object of named checks."""
    if not isinstance(expect, dict) or not isinstance(reported, dict):
        return None
    return [name for name in expect if name not in reported or not _same_json(reported[name], expect[name])]


def parse_target(value: str) -> tuple[str, str]:
    """Split "provider:model". Model names may contain colons, as Ollama's do."""
    provider, _, model = value.partition(":")
    if not provider or not model:
        raise ValueError("Targets look like provider:model, e.g. ollama:qwen3:4b-instruct")
    return provider, model


def _repository(directory: Path, files: dict[str, str]) -> Path:
    directory.mkdir(parents=True)
    for relative, text in files.items():
        target = directory / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    # Horizon's git helper disables hooks and ignores system and global configuration.
    git(directory, "init", "-q")
    git(directory, "add", "-A")
    git(directory, "-c", "user.name=Horizon eval", "-c", "user.email=eval@localhost", "commit", "-qm", "fixture")
    return directory


def _memory_lines(items):
    return [f"- {item['kind'].title()} ({item['key']}): {item['content']}" for item in items]


class _EvaluationRuntime(Runtime):
    """Measure which fixture entries reach the actual bounded model prompt."""

    def __init__(self, *args, seeded=(), **kwargs):
        super().__init__(*args, **kwargs)
        self.seeded = seeded
        self.memory_exposed = set()
        self.skills_exposed: set[str] = set()

    async def _complete(self, run_id, provider, messages, tools, config, phase, agent=None,
                        instructions_hash=None):
        for message in messages:  # Before the call, so a reply that never arrives does not hide what was sent.
            content = message.get("content", "")
            if self.seeded and message.get("role") == "developer" and "MEMORY.md (" in content:
                self.memory_exposed.update(index for index, line in enumerate(self.seeded) if line in content)
            if message.get("role") == "tool" and message.get("name") == "load_skill":
                try:
                    page = json.loads(content)
                except (TypeError, ValueError):
                    continue  # A clipped or non-JSON receipt is not evidence of exposure.
                if (isinstance(page, dict) and isinstance(page.get("skill_id"), str)
                        and isinstance(page.get("text"), str) and page["text"].strip()):
                    self.skills_exposed.add(page["skill_id"])
        return await super()._complete(run_id, provider, messages, tools, config, phase, agent, instructions_hash)


async def _attempt(task, provider_id, model, registry, root: Path, memories=True, skills=True,
                   extra_skills=()) -> dict[str, Any]:
    started = time.monotonic()
    profile = await _profile(registry, provider_id, model)
    store = Store(root / "eval.sqlite3")
    ledger = Ledger(store)
    workspaces = Workspaces(store, root / "worktrees")
    seeded = _memory_lines(task.get("memories", [])) if memories else []
    if seeded:
        write_owner_document(root, "MEMORY.md", "\n".join(seeded))
    runtime = _EvaluationRuntime(store, Toolbox(root / "chat"), registry, workspaces=workspaces,
                                 auto_memory=False, post_task_check=False, seeded=seeded)
    repository = workspaces.register(_repository(root / "repo", task["files"]))
    workspace = workspaces.create(repository["id"])
    candidate_ids: set[str] = set()
    task_skills = _skills(task.get("skills", [])) if skills else []
    extra_skills_list = _skills(list(extra_skills), "extra skills") if skills else []
    for position, item in enumerate(task_skills + extra_skills_list):
        created = store.create_skill(item["title"], item["description"], item["instructions"])
        if created is not None:
            store.set_skill_gate(created["id"], "draft", {"decision": "activated", "skill_hash": skill_hash(created),
                                                          "reason": "seeded into a throwaway evaluation store"})
            store.update_skill(created["id"], status="active", require_gate=True)
            if position >= len(task_skills):
                candidate_ids.add(created["id"])
    conversation = store.create_conversation(title=task["name"], mode="coding")["id"]
    config = {"verification": task["verification"], "budgets": task.get("budgets", {}),
              **({"criteria": task["criteria"]} if task.get("criteria") else {}),
              **({"sandbox": sandbox_profile(task["sandbox"])} if task.get("sandbox") else {})}
    record = {"task": task["name"], "provider": provider_id, "model": model, "tags": list(task.get("tags", [])),
              "profile": profile}
    try:
        run = runtime.start(conversation, task["prompt"], model=model, mode="coding", provider_id=provider_id,
                            config=config, task_id=workspace["id"])
    except (ValueError, RuntimeError) as exc:
        workspaces.decide(workspace["id"], "discarded")
        return {**record, "status": "not_started", "error": str(exc)[:300], "graded": False,
                "grade_error": "The run could not start", "infra_failure": True,
                **({"candidate_exposed": False} if extra_skills else {})}
    else:
        await asyncio.gather(runtime.tasks[run["id"]], return_exceptions=True)
    finally:
        await runtime.close()
    detail = ledger.detail(run["id"])
    grading, reported, parsed = await _run_grader(task, workspace["path"])
    # A grade that ran out of time ran: the patch under test hung it, which is a failure, not a harness error.
    grade_ran = grading.get("command_completed") is True or bool(grading.get("timed_out"))
    events = store.events(run["id"])
    usage = [event["data"].get("usage") for event in events if event["kind"] == "model_step"]
    tokens = sum(int(item.get("total_tokens") or 0) for item in usage if isinstance(item, dict))

    run_error = detail["run"].get("error")
    infra = detail["run"]["status"] == "failed" and _infrastructure_error(run_error)
    steps = detail["steps"]
    calls = [step for step in steps if step["kind"] == "tool" and step.get("name") not in HARNESS_STEPS
             and not (step.get("input") or {}).get("harness")]
    try:
        diff = workspaces.review(workspace["id"])["diff"]
    except ValueError:
        diff = None  # Too large to review; reported, not fatal to the comparison.
    workspaces.decide(workspace["id"], "discarded")
    return {
        **record,
        "status": detail["run"]["status"],
        "error": detail["run"].get("error"),
        "criteria": len(detail["criteria"]),
        "criteria_verified": sum(item["status"] == "verified" for item in detail["criteria"]),
        # An attempt cut short by an outage says nothing about the model either way, so it never counts as a pass.
        "graded": not infra and grade_ran and grading.get("returncode") == 0 and parsed and _same_json(reported, task["expect"]),
        "grade_error": ("Infrastructure failure: " + str(run_error)[:200]) if infra else
                       None if grade_ran else (grading.get("error") or "Grading did not run"),
        "infra_failure": bool(infra) or not grade_ran,
        "failed_checks": _failed_checks(reported, task["expect"]) if parsed and not infra else None,
        **({"candidate_exposed": bool(candidate_ids & runtime.skills_exposed)} if extra_skills else {}),
        "grade_returncode": grading.get("returncode"),
        "model_turns": sum(step["kind"] == "model" for step in steps),
        "tool_calls": len(calls),
        "failed_tool_calls": sum(step["status"] != "succeeded" for step in calls),
        # Calls the model wrote as text that the harness recovered (see horizon.textcalls).
        "text_tool_calls": sum(len(event["data"].get("tools", [])) for event in events
                               if event["kind"] == "text_tool_calls"),
        "tokens": tokens or None,
        # Reviews of finished work: what each ended in, and their share of the tokens above.
        "reviews": [event["data"].get("outcome") for event in events if event["kind"] == "completion_review"],
        "review_tokens": sum(int((event["data"].get("usage") or {}).get("total_tokens") or 0) for event in events
                             if event["kind"] == "model_step" and event["data"].get("phase") == "review"),
        "token_phases": _token_phases(events),
        # Seeded memories the run actually put in front of the model; None when the task seeds none.
        "memories_retrieved": len(runtime.memory_exposed) if seeded else None,
        "diff_lines": None if diff is None else sum(
            line.startswith(("+", "-")) and not line.startswith(("+++", "---")) for line in diff.splitlines()),
        "seconds": round(time.monotonic() - started, 2),
    }


def _token_phases(events) -> dict[str, dict[str, int | None]]:
    """What a run spent on the work, on reviews of it, and on fixing what they found.

    A reply can hold calls from a request already counted, so ``requests`` can be lower than ``replies``.
    ``uncached`` leaves out input the provider read from its cache, which costs far less than new input. It is None
    when any reply in the phase did not say how much was cached."""
    phases = {name: {"tokens": 0, "uncached": 0, "replies": 0, "requests": 0} for name in ("work", "review", "fix")}
    reviewed = False
    for event in events:
        if event["kind"] == "completion_review":
            data = event["data"]
            reviewed = reviewed or data.get("outcome") in {"problems", "incomplete"} or bool(data.get("findings"))
        if event["kind"] != "model_step":
            continue
        usage = event["data"].get("usage") or {}
        phase = phases["review" if event["data"].get("phase") == "review" else "fix" if reviewed else "work"]
        phase["replies"] += 1
        if usage.get("requests") == 0 and "total_tokens" not in usage:
            continue  # Its numbers come with the next reply.
        total, cached = int(usage.get("total_tokens") or 0), usage.get("cached_tokens")
        phase["tokens"] += total
        phase["requests"] += int(usage.get("requests", 1))
        phase["uncached"] = None if cached is None or phase["uncached"] is None else phase["uncached"] + total - cached
    for phase in phases.values():
        if phase["replies"] and not phase["requests"]:
            phase["uncached"] = None  # The numbers never came, which is not the same as costing nothing.
    return phases


_INFRA_ERROR = re.compile(r"Provider returned HTTP (?:408|425|429|5\d\d)\b|Provider request timed out|"
                          r"Provider sent nothing for|LM Studio (?:first-token deadline|stream idle timeout|stream ended)|"
                          r"Could not connect to provider|Provider response exceeded|Provider returned invalid JSON|"
                          # Codex reports outages in its own words: no allowance, no sign-in, no working app server.
                          r"Codex request timed out|Codex usage limit reached|Codex app server|"
                          r"Could not start the Codex app server|Codex could not complete the request|"
                          r"Codex needs a valid ChatGPT sign-in|Connect your ChatGPT account|Install Codex CLI|"
                          r"This Codex CLI does not support|Codex sign-in|ChatGPT sign-in failed|"
                          r"The selected model is unavailable to this Codex account|"
                          r"Codex returned an invalid (?:or oversized )?protocol|"
                          # The server refused the request or broke off its reply. "Provider error:" is left out: a server
                          # may word a model's malformed tool call that way.
                          r"Provider returned HTTP 40[134]\b|Provider stream ended before done|"
                          r"LM Studio returned invalid SSE JSON|LM Studio did not return an SSE chat stream")


def _infrastructure_error(error) -> bool:
    """A provider outage (rate limit, timeout, 5xx, connection) rather than something the model did."""
    return bool(_INFRA_ERROR.search(str(error or "")))


def select_tasks(suite, names=None, tags=None) -> dict[str, Any]:
    """Keep the named tasks and the tasks carrying any of the tags; with neither, keep the suite as is."""
    suite = validate_suite(suite)
    if not names and not tags:
        return suite
    known = {task["name"] for task in suite["tasks"]}
    unknown = sorted(set(names or ()) - known)
    if unknown:
        raise ValueError("Unknown task(s): " + ", ".join(unknown))
    chosen = [task for task in suite["tasks"]
              if task["name"] in set(names or ()) or set(task.get("tags", [])) & set(tags or ())]
    if not chosen:
        raise ValueError("No task has any of the tags: " + ", ".join(tags or ()))
    return {**suite, "tasks": chosen}


def _revision() -> str | None:
    """The Horizon checkout's commit, so a report says which harness produced it."""
    try:
        return git(Path(__file__).resolve().parent.parent, "rev-parse", "--short=12", "HEAD").strip() or None
    except Exception:  # Installed from a wheel, or Git is unavailable.
        return None


def _tasks_hash(tasks) -> str:
    """Tells whether a saved report ran these exact tasks, not just tasks with the same names."""
    return hashlib.sha256(json.dumps(tasks, sort_keys=True).encode()).hexdigest()


async def _profile(registry, provider_id, model, *, identity=False):
    """The settings the target runs with, taken when an attempt starts, so a report shows what produced it."""
    try:
        provider = registry.resolve(provider_id, model)
        await prepare_provider(provider)
    except Exception:  # A target that cannot be configured is reported by its attempt.
        return None
    profile = getattr(provider, "profile", None)
    if profile is None:
        return None
    # The provider's effective limits, which a caller's timeout can override, not just the profile's.
    effective = {key: getattr(provider, key) for key in ("timeout", "context_tokens", "output_tokens")
                 if isinstance(getattr(provider, key, None), int)}
    return {**(profile.identity() if identity else profile.describe()), **effective}


def _median(values):
    return statistics.median(values) if values else None


def _row(mine) -> dict[str, Any]:
    graded = sum(not item.get("grade_error") for item in mine)
    passed = sum(bool(item["graded"]) and not item.get("grade_error") for item in mine)
    return {
        "attempts": len(mine),
        # Attempts the harness could not grade are not counted against the model.
        "graded_attempts": graded,
        "graded_pass": passed,
        "pass_rate": round(passed / graded, 3) if graded else None,
        "completed": sum(item["status"] == "completed" for item in mine),
        # A run that claims completion while the hidden grade fails is the failure that matters most.
        "false_completions": sum(item["status"] == "completed" and not item["graded"]
                                 and not item.get("grade_error") for item in mine),
        # The opposite mistake: right work the harness would not mark complete.
        "missed_completions": sum(bool(item["graded"]) and item["status"] != "completed" for item in mine),
        "median_review_tokens": _median([item["review_tokens"] for item in mine if "review_tokens" in item]),
        "grading_errors": sum(bool(item.get("grade_error")) for item in mine),
        # Provider outages and harness failures: not the model's fault, and they make a comparison inconclusive.
        "infra_failures": sum(bool(item.get("infra_failure")) for item in mine),
        # Attempts where the candidate (extra) skill was retrieved or loaded; None when no candidate was seeded.
        "candidate_exposed": (sum(item.get("candidate_exposed") is True for item in mine)
                              if any("candidate_exposed" in item for item in mine) else None),
        # Passing attempts that loaded it. Only these can be the skill's doing.
        "candidate_passes": (sum(item.get("candidate_exposed") is True and bool(item["graded"]) for item in mine)
                             if any("candidate_exposed" in item for item in mine) else None),
        # Runs that never made a tool call: often a model writing calls as plain text.
        "no_tool_runs": sum(item.get("tool_calls") == 0 for item in mine if not item.get("grade_error")),
        "failed_tool_calls": sum(item.get("failed_tool_calls") or 0 for item in mine),
        "text_tool_calls": sum(item.get("text_tool_calls") or 0 for item in mine),
        "median_seconds": _median([item["seconds"] for item in mine if "seconds" in item]),
        "median_tokens": _median([item["tokens"] for item in mine if item.get("tokens")]),
        "median_model_turns": _median([item["model_turns"] for item in mine if "model_turns" in item]),
    }


async def evaluate(suite, targets, *, registry=None, repeat=1, workdir=None, provider_timeout=None,
                   memories=True, skills=True, extra_skills=(), jobs=1, ready=None) -> dict[str, Any]:
    """Run every task against every target ``repeat`` times and summarize the results.

    ``memories=False`` skips the memories a task seeds, to measure what saved memory contributes.
    ``skills=False`` skips every seeded skill (a task's own and ``extra_skills``); ``extra_skills`` seeds
    a candidate skill list into every attempt. ``jobs`` attempts run at once; the report's order does not
    depend on which finishes first. ``ready`` is awaited before each attempt, so a caller can hold the run;
    an error it raises stops the whole evaluation.
    """
    if not 1 <= repeat <= 20:
        raise ValueError("repeat must be between 1 and 20")
    if not 1 <= jobs <= 64:
        raise ValueError("jobs must be between 1 and 64")
    extra_skills = _skills(list(extra_skills), "extra skills")
    suite = validate_suite(suite)
    targets = [parse_target(item) if isinstance(item, str) else tuple(item) for item in targets]
    # Everything is validated before a registry exists, so a bad argument cannot leak one.
    owns_registry = registry is None
    if registry is None:
        from .providers import ProviderRegistry
        registry = ProviderRegistry(**({"timeout": provider_timeout} if provider_timeout else {}))
    attempts = []
    owner = tempfile.TemporaryDirectory(prefix="horizon-eval-") if workdir is None else None
    base = Path(owner.name) if owner else _fresh_run_dir(workdir)
    try:
        gate = asyncio.Semaphore(jobs)

        async def one(number, task, provider_id, model):
            record = {"task": task["name"], "provider": provider_id, "model": model,
                      "tags": list(task.get("tags", []))}
            async with gate:
                if ready:
                    await ready()
                try:
                    return await _attempt(task, provider_id, model, registry, base / f"attempt-{number}",
                                          memories=memories, skills=skills, extra_skills=extra_skills)
                except Exception as exc:  # One broken attempt must not lose the rest of the comparison.
                    return {**record, "status": "harness_error", "error": f"{type(exc).__name__}: "
                            f"{str(exc)[:300]}", "graded": False, "grade_error": "Attempt failed",
                            "infra_failure": True, **({"candidate_exposed": False} if extra_skills else {})}

        # gather returns results in argument order, so the report is deterministic whatever finishes first.
        jobs_list = [(provider_id, model, task) for provider_id, model in targets
                     for task in suite["tasks"] for _ in range(repeat)]
        running = [asyncio.ensure_future(one(number, task, provider_id, model))
                   for number, (provider_id, model, task) in enumerate(jobs_list, 1)]
        try:
            attempts = list(await asyncio.gather(*running))
        except BaseException:  # Stop the other attempts before their folders and provider are cleaned up.
            for item in running:
                item.cancel()
            await asyncio.gather(*running, return_exceptions=True)
            raise
    finally:
        if owner:
            owner.cleanup()
        if owns_registry:
            # A registry made here may hold a Codex app server open; stop it even when cancelled.
            await registry.codex.close()
    summary, tags = [], sorted({tag for task in suite["tasks"] for tag in task.get("tags", [])})
    for provider_id, model in targets:
        mine = [item for item in attempts if (item["provider"], item["model"]) == (provider_id, model)]
        summary.append({
            "provider": provider_id, "model": model, "profile": next((item["profile"] for item in mine if item.get("profile")), None),
            **_row(mine),
            "by_tag": {tag: _row([item for item in mine if tag in item.get("tags", [])]) for tag in tags},
            "by_task": {task["name"]: _row([item for item in mine if item["task"] == task["name"]])
                        for task in suite["tasks"]},
        })
    return {"suite": suite.get("name", "custom"),
            "finished_at": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
            "horizon_revision": _revision(), "tasks_hash": _tasks_hash(suite["tasks"]),
            "task_hashes": {task["name"]: _tasks_hash([task]) for task in suite["tasks"]}, "repeat": repeat, "memories": memories,
            "skills": skills, "extra_skills": [item["title"] for item in extra_skills], "jobs": jobs,
            "tasks": [task["name"] for task in suite["tasks"]],
            "summary": summary, "attempts": attempts}


def _cell(row) -> str:
    return f"{row['graded_pass']}/{row['graded_attempts']}" if row["attempts"] else "-"


def markdown(report) -> str:
    lines = [f"Suite: {report['suite']}", "",
             "| Model | Graded pass | Run completed | False completions | Right but not completed | Not graded | No tool calls | "
             "Text calls recovered | Median s | Median tokens |",
             "|---|---|---|---|---|---|---|---|---|---|"]
    for row in report["summary"]:
        lines.append(f"| {row['provider']}:{row['model']} | {row['graded_pass']}/{row['graded_attempts']} | "
                     f"{row['completed']}/{row['attempts']} | {row['false_completions']} | "
                     f"{row.get('missed_completions', '-')} | {row['grading_errors']} | "
                     f"{row.get('no_tool_runs', '-')} | {row.get('text_tool_calls', '-')} | "
                     f"{row['median_seconds'] if row['median_seconds'] is not None else '-'} | "
                     f"{row['median_tokens'] if row['median_tokens'] is not None else '-'} |")
    rows = [row for row in report["summary"] if row.get("by_task")]
    if rows and len(report.get("tasks", [])) > 1:
        header = "| Task | " + " | ".join(f"{row['provider']}:{row['model']}" for row in rows) + " |"
        lines += ["", "Graded passes by task:", "", header, "|---|" + "---|" * len(rows)]
        for task in report["tasks"]:
            lines.append(f"| {task} | " + " | ".join(_cell(row["by_task"][task]) for row in rows) + " |")
        tags = sorted({tag for row in rows for tag in row.get("by_tag", {})})
        if tags:
            lines += ["", "Graded passes by tag:", "", header.replace("| Task |", "| Tag |"),
                      "|---|" + "---|" * len(rows)]
            for tag in tags:
                lines.append(f"| {tag} | " + " | ".join(_cell(row["by_tag"][tag]) for row in rows) + " |")
    return "\n".join(lines)


def compare(baseline, report) -> dict[str, Any]:
    """Score ``report`` against ``baseline`` for every model and task both of them ran.

    A task counts as fixed when its pass rate rose and as regressed when it fell, so repeated
    attempts are compared as rates rather than raw counts.
    """
    def rows(item):
        return {f"{row['provider']}:{row['model']}": row for row in item.get("summary", [])}

    def rate(row):
        return row["graded_pass"] / row["graded_attempts"] if row and row.get("graded_attempts") else None

    old, new = rows(baseline), rows(report)
    was, now = baseline.get("task_hashes") or {}, report.get("task_hashes") or {}
    changed = sorted(task for task in was.keys() & now.keys() if was[task] != now[task])
    # Without a hash for each task on both sides, only the whole suite's hash can show that the tasks are the same.
    same_suite = bool(baseline.get("tasks_hash")) and baseline.get("tasks_hash") == report.get("tasks_hash")
    models = []
    for name in [name for name in new if name in old]:
        both = [task for task in new[name].get("by_task", {})
                if task in old[name].get("by_task", {}) and task not in changed]
        # A task that an outage kept from being graded on one side would shift the rate without any real change.
        tasks = [task for task in both if all(side[name]["by_task"][task].get("graded_attempts") for side in (old, new))]
        fixed, regressed = [], []
        for task in tasks:
            before, after = rate(old[name]["by_task"][task]), rate(new[name]["by_task"][task])
            if before is not None and after is not None and after != before:
                (fixed if after > before else regressed).append(task)
        # Rates over the shared tasks only, so adding or removing tasks does not look like a change.
        legacy = not old[name].get("by_task") and not new[name].get("by_task")  # Reports without per-task data.

        def counts(row):
            """Raw (passes, graded attempts) over the shared tasks; None when nothing can be compared."""
            if not tasks and not legacy:
                return None  # No common tasks: there is nothing to compare, so no rate and no delta.
            items = [row["by_task"][task] for task in tasks] if tasks else [row]
            return sum(item["graded_pass"] for item in items), sum(item["graded_attempts"] for item in items)

        def shared(row):
            if not tasks:
                pair = counts(row)
                return round(pair[0] / pair[1], 3) if pair and pair[1] else None
            # Each task weighs the same on both sides. Else a lost attempt at an easy task looks like a change.
            weights = {task: sum(side[name]["by_task"][task]["graded_attempts"] for side in (old, new)) for task in tasks}
            return round(sum(weights[task] * rate(row["by_task"][task]) for task in tasks) / sum(weights.values()), 3)

        def over_tasks(item, row):
            """False completions and median seconds over the same tasks as the rates; None when the report cannot say."""
            if set(tasks) == set(row.get("by_task") or ()):
                return row["false_completions"], row["median_seconds"]
            mine = [row["by_task"][task] for task in tasks]
            wrong = [part.get("false_completions") for part in mine]
            seconds = [attempt["seconds"] for attempt in item.get("attempts", ())
                       if f"{attempt.get('provider')}:{attempt.get('model')}" == name and attempt.get("task") in tasks
                       and "seconds" in attempt]
            return None if None in wrong or not mine else sum(wrong), _median(seconds)
        before, after = shared(old[name]), shared(new[name])
        raw_before, raw_after = counts(old[name]), counts(new[name])
        wrong_before, seconds_before = over_tasks(baseline, old[name])
        wrong_after, seconds_after = over_tasks(report, new[name])
        models.append({"model": name, "tasks": len(tasks), "comparable": before is not None and after is not None,
                       "raw_before": raw_before, "raw_after": raw_after,
                       "pass_rate_before": before, "pass_rate_after": after,
                       "change": None if before is None or after is None else round(after - before, 3),
                       "false_completions_before": wrong_before, "false_completions_after": wrong_after,
                       "median_seconds_before": seconds_before, "median_seconds_after": seconds_after,
                       "unverified": [] if same_suite else [
                           task for task in tasks if task not in was or task not in now],
                       "ungraded": [task for task in both if task not in tasks],
                       "fixed": fixed, "regressed": regressed})
    return {"baseline": {key: baseline.get(key) for key in ("suite", "finished_at", "horizon_revision")},
            "report": {key: report.get(key) for key in ("suite", "finished_at", "horizon_revision")},
            "models": models, "changed_tasks": changed,
            "only_in_baseline": sorted(set(old) - set(new)), "only_in_report": sorted(set(new) - set(old))}


def comparison_markdown(result) -> str:
    def label(side):
        return side.get("horizon_revision") or side.get("finished_at") or "?"

    def number(value, sign=False):
        return "-" if value is None else (f"{value:+.3f}" if sign else f"{value:.3f}")

    def count(value):
        return "-" if value is None else str(value)

    lines = [f"Baseline {label(result['baseline'])} -> {label(result['report'])}", "",
             "| Model | Tasks | Pass rate before | After | Change | False completions | Fixed | Regressed |",
             "|---|---|---|---|---|---|---|---|"]
    for row in result["models"]:
        lines.append(f"| {row['model']} | {row['tasks']} | {number(row['pass_rate_before'])} | "
                     f"{number(row['pass_rate_after'])} | {number(row['change'], True)} | "
                     f"{count(row['false_completions_before'])} -> {count(row['false_completions_after'])} | "
                     f"{', '.join(row['fixed']) or '-'} | {', '.join(row['regressed']) or '-'} |")
    for key, text in (("only_in_baseline", "Only in the baseline"), ("only_in_report", "Only in this report")):
        if result[key]:
            lines += ["", f"{text}: " + ", ".join(result[key])]
    if result.get("changed_tasks"):
        lines += ["", "Left out because the task itself changed: " + ", ".join(result["changed_tasks"])]
    if ungraded := sorted({task for row in result["models"] for task in row.get("ungraded", ())}):
        lines += ["", "Left out because one side has no graded attempt: " + ", ".join(ungraded)]
    if unverified := sorted({task for row in result["models"] for task in row.get("unverified", ())}):
        lines += ["", "Compared without proof that the task is the same, because a report has no hash for it: "
                  + ", ".join(unverified)]
    return "\n".join(lines)


def _fresh_run_dir(workdir) -> Path:
    """A new, exclusively created run directory inside ``workdir``; an existing run's database or files are
    never reused, and a symlinked workdir cannot redirect the run elsewhere."""
    parent = Path(workdir)
    if parent.is_symlink():
        raise ValueError("The eval workdir must not be a symlink")
    parent.mkdir(parents=True, exist_ok=True)
    if parent.is_symlink():
        raise ValueError("The eval workdir must not be a symlink")
    return Path(tempfile.mkdtemp(prefix="run-", dir=parent))


async def _grade(task, files, root: Path):
    """Run a task's grade and verification against these files; return (reported value, verified)."""
    root.mkdir(parents=True)
    repository = _repository(root / "repo", files)
    directory = root / "workspace"
    git(repository, "worktree", "add", "--detach", str(directory), "HEAD")
    sandbox = sandbox_profile(task.get("sandbox"))
    grading, value, found = await _run_grader(task, directory)
    if grading.get("error") or (grading.get("command_completed") is not True and not grading.get("timed_out")):
        raise RuntimeError(grading.get("error") or "Grading did not run")
    limits = budgets_for("coding", task.get("budgets", {}))
    checks = [task["verification"]]
    checks.extend(item["check"] for item in task.get("criteria", [])
                  if isinstance(item, dict) and item.get("check"))
    distinct_checks = list({tuple(command_args(check)): command_args(check) for check in checks}.values())
    verified = True
    for check in distinct_checks:
        verifying = await CodingTools(directory, check, limits["verification_seconds"], sandbox=sandbox).execute(
            "run_verification", {"criteria": []})
        verified = (verifying.get("command_completed") is True and verifying.get("returncode") == 0
                    and not verifying.get("timed_out") and not verifying.get("error")) and verified
    if grading.get("returncode") != 0:
        value, found = None, False
    return value, found, verified


async def check_suite(suite, workdir=None) -> list[dict[str, Any]]:
    """Prove each task is gradable without a model: the starting files must fail the grade, and the
    reference solution must pass both the grade and the task's verification check. ``check_passes_at_start``
    marks tasks whose visible check already passes before any work, so a run that does nothing can look finished."""
    suite = validate_suite(suite)
    owner = tempfile.TemporaryDirectory(prefix="horizon-eval-check-") if workdir is None else None
    base = Path(owner.name) if owner else _fresh_run_dir(workdir)
    results = []
    try:
        for number, task in enumerate(suite["tasks"]):
            problems, at_start = [], None
            try:
                before, found, at_start = await _grade(task, task["files"], base / f"{number}-start")
                if found and _same_json(before, task["expect"]):
                    problems.append("the starting files already pass the grade")
                if "reference" not in task:
                    problems.append("no reference solution to check")
                else:
                    after, found, verified = await _grade(task, {**task["files"], **task["reference"]},
                                                   base / f"{number}-reference")
                    if not found or not _same_json(after, task["expect"]):
                        problems.append(f"the reference solution fails the grade (reported {json.dumps(after)[:200]})")
                    if not verified:
                        problems.append("the reference solution fails the verification check")
            except (RuntimeError, OSError, ValueError) as exc:
                problems.append(str(exc)[:300])
            results.append({"task": task["name"], "ok": not problems, "problems": problems,
                            "check_passes_at_start": at_start})
    finally:
        if owner:
            owner.cleanup()
    return results
