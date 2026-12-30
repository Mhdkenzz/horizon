"""Git workspaces and user-selected verification commands for coding runs."""
from __future__ import annotations

import ast
import asyncio
import contextlib
import errno
import fcntl
import functools
import glob
import hashlib
import json
import os
import platform
import signal
import shutil
import socket
import stat
import struct
import subprocess
import tempfile
import threading
import time
import uuid
import warnings
from pathlib import Path

from . import testcheck
from .codexpatch import apply_changes, is_codex_patch, parse_patch, patch_paths
from .tools import MAX_FILE_BYTES, MAX_REPLACED_BYTES, Toolbox, _run_edit, content_digest, trusted_executable

ENV = {"PATH": os.defpath, "LANG": "C.UTF-8", "GIT_CONFIG_NOSYSTEM": "1",
       "GIT_CONFIG_GLOBAL": os.devnull, "GIT_TERMINAL_PROMPT": "0", "GIT_ATTR_NOSYSTEM": "1"}
MAX_DIFF = 1_000_000
EDIT_TOOLS = frozenset({"replace_text", "write_file", "apply_patch", "move_file", "delete_file", "restore_file"})
MAX_FAULTS = 250  # Deliberate faults check_tests tries in one call, a few at a time, for at most this long.
FAULT_WORKERS = 4
FAULT_SECONDS = 90
FAULT_MEMORY_MB = (2048, 8192)  # A fault can make a loop endless and eat memory. The larger is for checks that need it.
MAX_FAULT_LISTING = 2_600  # Characters, so the list reaches the model whole.
CLOSE_GAPS = (
    "For each missed fault, find an input where the documentation promises a result that the fault changes, and test "
    "that. Skip a fault that changes nothing documented: tests must not depend on such details. These faults are "
    "samples, so test the other documented rules, limits and unusual cases too.")


def _local_git_overrides(path):
    """Disable repository-configured commands and filters for every Git operation."""
    prefix = ["git", "-C", str(path)]
    repository = subprocess.run([*prefix, "rev-parse", "--git-dir"], env=ENV,
                                capture_output=True, timeout=20)
    if repository.returncode:
        return []  # Git will report the original not-a-repository error for the requested operation.
    configured = subprocess.run([*prefix, "config", "--null", "--name-only", "--list", "--includes"],
                                env=ENV, capture_output=True, timeout=20)
    if configured.returncode:
        error = configured.stderr.decode("utf-8", "replace").strip()
        raise ValueError(error[:700] or "Could not inspect repository Git configuration")
    # Section and variable names are case-insensitive, but subsection (driver) names are case-sensitive,
    # so match on a normalized form and override with the key exactly as Git printed it.
    keys = {key.decode("utf-8", "surrogateescape") for key in configured.stdout.split(b"\0") if key}
    overrides = ["core.hooksPath=/dev/null", "core.fsmonitor=false", "core.sshCommand=false"]
    for key in sorted(keys):
        parts = key.split(".")
        section, variable = parts[0].casefold(), parts[-1].casefold()
        normalized = f"{section}.{variable}" if len(parts) == 2 else None
        if (normalized in {"diff.external", "credential.helper", "core.askpass", "core.pager", "core.editor",
                           "interactive.difffilter", "sequence.editor"}
                or len(parts) > 2 and section == "filter" and variable in {"clean", "smudge", "process"}
                or len(parts) > 2 and section == "diff" and variable in {"command", "textconv"}
                or len(parts) > 2 and section == "merge" and variable == "driver"):
            value = "false" if normalized == "core.askpass" else ""
            overrides.append(f"{key}={value}")
    return overrides


def git(path, *args, text=None, allowed=(0,), index=None, binary=False, object_directory=None,
        alternate_object_directories=(), timeout=20):
    overrides = _local_git_overrides(path)
    argv = ["git", *(item for override in overrides for item in ("-c", override)), "-C", str(path), *args]
    env = ENV.copy()
    if index:
        env["GIT_INDEX_FILE"] = str(index)
    if object_directory:
        env["GIT_OBJECT_DIRECTORY"] = str(object_directory)
    if alternate_object_directories:
        # Git accepts C-style quoted entries, so a separator within a path stays part of that path.
        env["GIT_ALTERNATE_OBJECT_DIRECTORIES"] = os.pathsep.join(
            '"' + str(directory).replace("\\", "\\\\").replace('"', '\\"') + '"'
            for directory in alternate_object_directories)
    with subprocess.Popen(argv, env=env, start_new_session=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          stdin=subprocess.PIPE if text is not None else None,
                          encoding=None if binary else "utf-8", errors=None if binary else "replace") as proc:
        try:
            stdout, stderr = proc.communicate(input=text, timeout=timeout)
        except BaseException:
            # Do not drain again: a descendant holding a pipe open could extend the timeout.
            with contextlib.suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
            raise
    if proc.returncode not in allowed:
        error = stderr if isinstance(stderr, str) else stderr.decode("utf-8", "replace")
        raise ValueError(error.strip()[:700] or "Git operation failed")
    return stdout


def worktree_digest(path):
    """Hash Git-visible worktree files, including untracked but non-ignored entries."""
    root = Path(path)
    digest = hashlib.sha256()
    try:
        paths = git(root, "ls-files", "-z", "--cached", "--others", "--exclude-standard", binary=True)
    except (ValueError, subprocess.TimeoutExpired) as exc:
        if not root.is_dir():
            return digest.hexdigest()
        # Callers treat OSError as "digest unavailable" (stale evidence), never as a server error.
        raise OSError(f"Could not list worktree files: {exc}") from None
    for relpath in sorted(filter(None, paths.split(b"\0"))):
        entry = root / os.fsdecode(relpath)
        try:
            info = entry.lstat()
        except (FileNotFoundError, NotADirectoryError):
            continue

        item = hashlib.sha256()
        item.update(len(relpath).to_bytes(4, "big"))
        item.update(relpath)
        item.update(stat.S_IFMT(info.st_mode).to_bytes(4, "big"))
        item.update(stat.S_IMODE(info.st_mode).to_bytes(4, "big"))
        if stat.S_ISLNK(info.st_mode):
            try:
                target = os.fsencode(os.readlink(entry))
            except (FileNotFoundError, NotADirectoryError):
                continue
            item.update(len(target).to_bytes(8, "big"))
            item.update(target)
        elif stat.S_ISREG(info.st_mode):
            descriptor = None
            try:
                descriptor = os.open(entry, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
                                     | getattr(os, "O_NONBLOCK", 0))
                opened = os.fstat(descriptor)
                if (not stat.S_ISREG(opened.st_mode)
                        or (opened.st_dev, opened.st_ino) != (info.st_dev, info.st_ino)
                        or opened.st_mode != info.st_mode):
                    continue
                info = opened
                content = hashlib.sha256()
                size = 0
                with os.fdopen(descriptor, "rb") as handle:
                    descriptor = None
                    while chunk := handle.read(1 << 20):
                        size += len(chunk)
                        content.update(chunk)
                item.update(size.to_bytes(8, "big"))
                item.update(content.digest())
            except (FileNotFoundError, NotADirectoryError):
                continue
            finally:
                if descriptor is not None:
                    os.close(descriptor)
        elif not stat.S_ISDIR(info.st_mode):
            continue  # Git can list special untracked entries; they are not file content.

        try:
            current = entry.lstat()
        except (FileNotFoundError, NotADirectoryError):
            continue
        if ((current.st_dev, current.st_ino) != (info.st_dev, info.st_ino)
                or current.st_mode != info.st_mode):
            continue
        digest.update(item.digest())
    return digest.hexdigest()


SANDBOX_LIMITS = {"memory_mb": (64, 65536), "cpu_seconds": (1, 3600), "file_mb": (1, 10240),
                  "open_files": (16, 65536), "processes": (1, 4096)}
MAX_MOUNTS = 8
SCRATCH_MAX_BYTES = 512 * 1024 * 1024
_PRIVATE_HOME = (".ssh", ".gnupg", ".aws", ".azure", ".config", ".codex", ".claude", ".docker", ".kube",
                 ".netrc", ".password-store", ".pki", ".local/share/keyrings", ".mozilla", ".git-credentials")


MOUNT_SCAN_LIMIT = 100_000
_SECRET_NAMES = (".ssh", ".gnupg", ".netrc", ".git-credentials", ".pgpass", ".npmrc", ".pypirc", ".aws",
                 ".docker", ".kube", ".azure", ".gcloud", ".config", ".password-store", ".vault-token",
                 "credentials", "credentials.json", ".htpasswd", ".horizon", ".codex", ".claude")
_SECRET_SUFFIXES = (".pem", ".key", ".p12", ".pfx", ".kdbx", ".sqlite3")


def _secret_name(name):
    return (name.startswith(".env") or name in _SECRET_NAMES or name in (".git", ".horizon")
            or name.startswith(("id_rsa", "id_ed25519", "id_ecdsa")) or name.endswith(_SECRET_SUFFIXES))


def _mount_problem(path):
    """Scan an approved mount for things that must never enter the sandbox. Returns a reason or None."""
    count = 0
    def fail(error):
        raise error

    for directory, subdirectories, files in os.walk(path, followlinks=False, onerror=fail):
        for name in subdirectories + files:
            count += 1
            if count > MOUNT_SCAN_LIMIT:
                return "is too large to check; mount a narrower directory"
            if _secret_name(name):
                return f"contains private data ({name})"
            entry = Path(directory) / name
            try:
                if stat.S_ISSOCK(entry.lstat().st_mode):
                    return f"contains a socket ({name}), which could reach a host service"
            except OSError as exc:
                raise OSError(f"Could not inspect sandbox mount entry {entry}: {exc}") from exc
    return None


def sandbox_profile(value, *, private_roots=()):
    """Validate a declarative verification sandbox profile.

    workspace: "read_only" (default) mounts the task worktree read-only. "scratch" runs against a
    disposable writable copy, so builds can write output without touching the worktree.
    ``mounts``: absolute host paths (dependency caches, toolchains) bound read-only at the same path.
    They may not contain or lie inside private data, sockets, temporary or runtime directories.
    Limits cap memory, CPU time, file size and open files per process, plus processes per user. They are
    not aggregate CPU or memory limits for the whole check.
    """
    if value is None:
        return {}
    if not isinstance(value, dict) or value.keys() - {"workspace", "mounts", *SANDBOX_LIMITS}:
        raise ValueError("Sandbox profile has workspace, mounts, memory_mb, cpu_seconds, file_mb, open_files and processes")
    profile = {}
    workspace = value.get("workspace", "read_only")
    if workspace not in ("read_only", "scratch"):
        raise ValueError("Sandbox workspace must be read_only or scratch")
    if workspace != "read_only":
        profile["workspace"] = workspace
    mounts = value.get("mounts", [])
    if not isinstance(mounts, list) or len(mounts) > MAX_MOUNTS:
        raise ValueError(f"Sandbox mounts must be a list of at most {MAX_MOUNTS} paths")
    home = Path.home().resolve()
    runtime_dir = os.environ.get("XDG_RUNTIME_DIR")
    denied = {(home / name).resolve() for name in _PRIVATE_HOME} | {Path(root).resolve() for root in private_roots} | {
        Path(item).resolve() for item in ("/etc/ssh", "/root", "/proc", "/sys", "/dev", "/run", "/tmp", "/var/tmp",
                                          "/var/run", tempfile.gettempdir(), *([runtime_dir] if runtime_dir else []))}
    resolved = []
    for mount in mounts:
        if not isinstance(mount, str) or not mount.startswith("/") or "\0" in mount or len(mount) > 1024:
            raise ValueError("Each sandbox mount must be an absolute path")
        path = Path(mount).resolve(strict=False)
        # /tmp is not listed: temporary directories are refused below as private data.
        reserved = (Path("/workspace"), Path("/proc"), Path("/sys"), Path("/dev"),
                    Path("/usr"), Path("/bin"), Path("/lib"), Path("/lib64"), Path("/grader"))
        if any(path.is_relative_to(item) or item.is_relative_to(path) for item in reserved):
            raise ValueError(f"Sandbox mount destination overlaps a reserved sandbox path: {mount}")
        if not path.is_dir():
            raise ValueError(f"Sandbox mount must be an existing directory: {mount}")
        if path == Path("/") or home.is_relative_to(path):
            raise ValueError(f"Mount a specific directory, not {mount}")
        if path.is_relative_to(Path("/usr")):
            raise ValueError(f"{mount} is already available read-only inside the sandbox")
        # The mount itself and every directory above it get the same name check as its contents, so
        # /srv/build/.docker is refused as surely as a .docker found inside a mount.
        if any(path.is_relative_to(item) or item.is_relative_to(path) for item in denied) or any(
                _secret_name(part) for part in path.parts[1:]):
            raise ValueError(f"Sandbox mount points at or contains private data: {mount}")
        try:
            problem = _mount_problem(path)
        except OSError as exc:
            raise ValueError(f"Sandbox mount could not be fully scanned: {exc}") from exc
        if problem:
            raise ValueError(f"Sandbox mount {mount} {problem}")
        resolved.append(str(path))
    if resolved:
        profile["mounts"] = list(dict.fromkeys(resolved))
    for name, (low, high) in SANDBOX_LIMITS.items():
        if name in value:
            if type(value[name]) is not int or not low <= value[name] <= high:
                raise ValueError(f"{name} must be between {low} and {high}")
            profile[name] = value[name]
    return profile


def _scratch_copy(source, target, toolbox=None, refuse_aliased=False, stopped=None):
    """Copy a worktree's regular files, directories and symlinks, without Git metadata, into a
    disposable directory. The walk holds a descriptor for each directory and opens entries relative to
    it without following links, so swapping a file or a parent directory mid-copy cannot pull in host
    files. Protected paths and inodes are omitted, and bytes are counted as copied so growing files
    cannot pass the size cap. ``refuse_aliased`` also omits what only a chat's file tools refuse: hard links,
    and symlinks that lead to a refused place, whose name alone can be private. ``stopped`` is an event that ends it."""
    total = 0
    target = Path(target)
    def fail(error):
        raise error

    toolbox = toolbox or Toolbox(source)
    protected_inodes = toolbox._protected_inodes()

    def refused_link(path):
        with contextlib.suppress(OSError, ValueError, RuntimeError):
            toolbox._path(path.as_posix())
            return False
        with contextlib.suppress(OSError, RuntimeError):
            # The sandbox shows /usr anyway, and a virtual environment needs its link to Python.
            end = (toolbox.workspace / path).resolve(strict=True)
            if end.is_relative_to("/usr") and not any(end.is_relative_to(item) for item in toolbox.protected):
                return False
        return refuse_aliased

    for directory, subdirectories, files, dir_fd in os.fwalk(source, follow_symlinks=False, onerror=fail):
        relative = Path(directory).relative_to(source)
        opened_dir = os.fstat(dir_fd)
        try:
            toolbox._path(relative.as_posix())
        except ValueError:
            subdirectories.clear()
            continue
        if (opened_dir.st_dev, opened_dir.st_ino) in protected_inodes:
            subdirectories.clear()
            continue
        if relative != Path("."):
            (target / relative).mkdir(exist_ok=True)
        subdirectories[:] = [name for name in subdirectories
                             if name != ".git" and not Toolbox._private_part(name)]
        files = [name for name in files if name != ".git" and not Toolbox._private_part(name)]
        for name in list(subdirectories):
            info = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
            if stat.S_ISLNK(info.st_mode):
                if not refused_link(relative / name):
                    (target / relative / name).symlink_to(os.readlink(name, dir_fd=dir_fd))
                subdirectories.remove(name)
        for name in files:
            if stopped and stopped.is_set():
                raise ValueError("Stopped")
            destination = target / relative / name
            info = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
            if stat.S_ISLNK(info.st_mode):
                if not refused_link(relative / name):
                    destination.symlink_to(os.readlink(name, dir_fd=dir_fd))
                continue
            try:
                toolbox._path((relative / name).as_posix())
            except ValueError:
                continue
            if not stat.S_ISREG(info.st_mode):
                continue  # FIFOs, sockets and devices are not copied.
            handle = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd)
            with os.fdopen(handle, "rb") as reader:
                opened = os.fstat(reader.fileno())
                if not stat.S_ISREG(opened.st_mode):
                    continue
                if (opened.st_dev, opened.st_ino) in protected_inodes:
                    continue  # Do not copy aliases of protected Horizon state.
                if refuse_aliased:
                    try:
                        toolbox._refuse_aliased(opened)
                    except ValueError:
                        continue
                with open(destination, "wb") as writer:
                    while chunk := reader.read(1 << 20):
                        total += len(chunk)
                        if stopped and stopped.is_set():
                            raise ValueError("Stopped")
                        if total > SCRATCH_MAX_BYTES:
                            raise ValueError("Worktree is too large for a scratch verification copy")
                        writer.write(chunk)
            os.chmod(destination, stat.S_IMODE(info.st_mode))


def _readonly_workspace_masks(workspace, toolbox):
    """Find paths to mask after binding the real worktree read-only; fail closed on an incomplete scan."""
    workspace = Path(workspace).resolve()
    protected_inodes = toolbox._protected_inodes()
    protected_paths = toolbox.protected
    masks = []
    count = 0

    def fail(error):
        raise error

    for directory, subdirectories, files in os.walk(workspace, followlinks=False, onerror=fail):
        for name in subdirectories + files:
            count += 1
            if count > MOUNT_SCAN_LIMIT:
                raise ValueError("Worktree has too many entries to scan safely for verification")
            path = Path(directory) / name
            try:
                info = path.lstat()
                if stat.S_ISLNK(info.st_mode):
                    continue  # A link shows only what is mounted, and its target has its own mask. Links cannot be mounted over.
                resolved = path.resolve(strict=False)
            except (OSError, RuntimeError) as exc:
                raise OSError(f"Could not inspect verification worktree entry {path}: {exc}") from exc

            relative = path.relative_to(workspace)
            try:
                resolved_relative = resolved.relative_to(workspace)
            except ValueError:
                resolved_relative = None
            private = (any(Toolbox._private_part(part) for part in relative.parts)
                       or resolved_relative is not None and any(
                           Toolbox._private_part(part) for part in resolved_relative.parts))
            protected = any(
                not (workspace != item and workspace.is_relative_to(item))
                and (resolved == item or resolved.is_relative_to(item))
                for item in protected_paths
            )
            if private or protected:
                if stat.S_ISDIR(info.st_mode):
                    masks.append(("directory", "/workspace/" + relative.as_posix()))
                    if name in subdirectories:
                        subdirectories.remove(name)
                else:
                    masks.append(("null", "/workspace/" + relative.as_posix()))
                continue
            if stat.S_ISREG(info.st_mode) and (info.st_dev, info.st_ino) in protected_inodes:
                masks.append(("null", "/workspace/" + relative.as_posix()))
            elif not (stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode)):
                masks.append(("null", "/workspace/" + relative.as_posix()))
    return masks


def _horizon_package_data_mask(package_dir, readonly_roots=("/usr",)):
    """Return packaged eval data visible through one of the sandbox's read-only mounts."""
    package = Path(package_dir).resolve(strict=False)
    evals = package / "evals"
    roots = (Path(root).resolve(strict=False) for root in readonly_roots)
    return str(evals) if any(evals.is_relative_to(root) for root in roots) else None


# The last two load every program, from a folder below /usr/lib on some systems.
_SANDBOX_NEEDS = ("/usr/bin", "/usr/lib", "/usr/lib64", "/lib64/ld-linux-x86-64.so.2", "/lib/ld-linux-aarch64.so.1")


def _usr_masks(paths):
    """Hide workspaces and protected paths that lie in /usr, which the sandbox shows whole. For a file, or a path
    that does not exist yet, its folder is hidden: a database's side files come and go while the code runs."""
    folders = set()
    for path in (Path(path).resolve() for path in paths):
        if path.is_relative_to("/usr"):
            while not path.is_dir():
                path = path.parent
            if any(Path(needed).resolve().is_relative_to(path) for needed in _SANDBOX_NEEDS):
                raise ValueError(f"The sandbox needs {path}, so it cannot hide the private files there. "
                                 "Give Horizon's workspace and data a folder of their own")
            folders.add(str(path))
    return [("directory", folder) for folder in sorted(folders)]  # Parents come first.


# By machine: the kernel's number for its call convention, those of socket and socketpair, and those of add_key,
# request_key, keyctl and io_uring_setup.
_SYSTEM_CALLS = {"x86_64": (0xC000003E, (41, 53), (248, 249, 250, 425)),
                 "aarch64": (0xC00000B7, (198, 199), (217, 218, 219, 425))}
_SOCKET_FAMILIES = (socket.AF_UNIX, socket.AF_INET, socket.AF_INET6, socket.AF_NETLINK)


def _call_filter(machine=None):
    """A seccomp program against what no namespace confines. Only socket families that a network namespace holds are
    allowed: others, such as VSOCK, reach the host from inside one. The kernel's keyrings are closed, because the
    server's own is inherited, and so is io_uring, which opens sockets without a call that seccomp sees."""
    machine = machine or platform.machine()
    if machine not in _SYSTEM_CALLS:
        raise ValueError(f"The sandbox cannot be closed on this kind of computer ({machine})")
    convention, (single, pair), closed = _SYSTEM_CALLS[machine]
    load, equal, at_least, end = 0x20, 0x15, 0x35, 0x06
    allow, kill, refuse = 0x7FFF0000, 0x80000000, 0x00050000
    program = [
        (load, 0, 0, 4), (equal, 1, 0, convention), (end, 0, 0, kill),
        (load, 0, 0, 0), (at_least, 0, 1, 0x40000000), (end, 0, 0, refuse | errno.ENOSYS),  # The x32 calls.
        *(step for number in closed for step in ((equal, 0, 1, number), (end, 0, 0, refuse | errno.ENOSYS))),
        (equal, 2, 0, single), (equal, 1, 0, pair), (end, 0, 0, allow),
        (load, 0, 0, 16),  # The first argument, the family. A match jumps to the last line.
        *((equal, len(_SOCKET_FAMILIES) - index, 0, family) for index, family in enumerate(_SOCKET_FAMILIES)),
        (end, 0, 0, refuse | errno.EAFNOSUPPORT), (end, 0, 0, allow)]
    return b"".join(struct.pack("=HBBI", *step) for step in program)


async def _in_scratch(function, *args, on_stop=None):
    """Run work on a scratch copy in a thread, and return only when it has ended, also when cancelled. A thread goes on
    after a cancellation, and the copy cannot be removed while files are still being added to it."""
    # Not a task: a server that shuts down cancels every task, and one would then be done before its thread is.
    work = asyncio.get_running_loop().run_in_executor(None, functools.partial(function, *args))
    try:
        return await asyncio.shield(work)
    except asyncio.CancelledError:
        if on_stop:
            on_stop()
        while not work.done():
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.wait({work})
        if not work.cancelled():
            work.exception()  # Seen, so that asyncio does not log it. The cancellation is what counts.
        raise


def command_args(value, longest=2000):
    if (not isinstance(value, list) or not 1 <= len(value) <= 40
            or any(not isinstance(arg, str) or not arg or "\0" in arg or len(arg) > longest for arg in value)):
        raise ValueError("Verification command must be a nonempty array of arguments")
    return value


class Workspaces:
    def __init__(self, store, root, database=None):
        self.store = store
        self.root = Path(root).resolve()
        self.database = Path(database).resolve() if database is not None else None

    def protected_paths(self):
        """Horizon's database, its SQLite sidecars and the managed worktree root."""
        paths = [self.root]
        if self.database is not None:
            paths += [self.database, *(self.database.with_name(self.database.name + suffix)
                                       for suffix in ("-wal", "-shm", "-journal"))]
        return paths

    @contextlib.contextmanager
    def _root_lock(self):
        """Serialize task creation and reconciliation across processes sharing this worktree root."""
        self.root.mkdir(parents=True, exist_ok=True)
        with open(self.root / ".horizon-lock", "a+") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(handle, fcntl.LOCK_UN)

    def _rows(self, query, args=()):
        with self.store._connection() as conn:
            return [dict(row) for row in conn.execute(query, args)]

    def repositories(self):
        return self._rows("SELECT * FROM repositories ORDER BY path")

    def register(self, directory):
        path = Path(directory).expanduser().resolve(strict=True)
        root = Path(git(path, "rev-parse", "--show-toplevel").strip()).resolve(strict=True)
        if root.is_relative_to(self.root):
            raise ValueError("Select a source repository outside Horizon worktrees")
        if any(item.is_relative_to(root) for item in self.protected_paths()):
            raise ValueError("Select a source repository that does not contain Horizon's database or worktrees")
        git(root, "rev-parse", "--verify", "HEAD")
        def register(conn):
            conn.execute("INSERT OR IGNORE INTO repositories VALUES (?,?)", (str(uuid.uuid4()), str(root)))
            return dict(conn.execute("SELECT * FROM repositories WHERE path=?", (str(root),)).fetchone())
        return self.store._transaction(register)

    def task(self, task_id):
        rows = self._rows("SELECT t.*, r.path AS repository FROM coding_tasks t JOIN repositories r "
                          "ON r.id=t.repository_id WHERE t.id=?", (task_id,))
        return rows[0] if rows else None

    def tasks(self):
        return self._rows("SELECT t.*, r.path AS repository FROM coding_tasks t JOIN repositories r "
                          "ON r.id=t.repository_id ORDER BY t.rowid DESC")

    def require_owned(self, task_id):
        """Refuse operations unless the recorded task is still its owned open worktree."""
        task = self.task(task_id) if not isinstance(task_id, dict) else task_id
        if not task or task["status"] != "open" or self._owned_worktree(task) is None:
            raise ValueError("Coding workspace is not this task's owned open worktree")
        return task

    def create(self, repository_id):
        repos = self._rows("SELECT * FROM repositories WHERE id=?", (repository_id,))
        if not repos:
            raise ValueError("Repository not found")
        source = repos[0]["path"]
        base = git(source, "rev-parse", "--verify", "HEAD").strip()
        task_id = str(uuid.uuid4())
        path = self.root / task_id
        branch = f"horizon/task-{task_id}"
        with self._root_lock():
            # Record ownership before the worktree exists, so startup reconciliation can finish or undo a
            # creation interrupted by a crash without guessing which directories belong to Horizon.
            self.store._transaction(lambda c: c.execute(
                "INSERT INTO coding_tasks VALUES (?,?,?,?,?,'creating',NULL)",
                (task_id, repository_id, str(path), base, branch)))
            try:
                git(source, "worktree", "add", "--detach", str(path), base)
            except BaseException:
                self.store._transaction(lambda c: c.execute(
                    "UPDATE coding_tasks SET status='failed' WHERE id=? AND status='creating'", (task_id,)))
                raise
            # Mark the worktree's own Git admin directory. A later checkout at the same path gets a fresh
            # admin directory without this marker, so cleanup can tell Horizon's checkout from a person's.
            admin = Path(git(path, "rev-parse", "--path-format=absolute", "--git-dir").strip())
            (admin / "horizon-task").write_text(task_id, encoding="utf-8")
            self.store._transaction(lambda c: c.execute(
                "UPDATE coding_tasks SET status='open' WHERE id=? AND status='creating'", (task_id,)))
        return self.task(task_id)

    def _owned_worktree(self, task):
        """Return the task's worktree path only if it is a real Horizon checkout of the task's repository."""
        path = Path(task["path"])
        if path.is_symlink() or not path.is_dir() or path.parent.resolve() != self.root or path.name != task["id"]:
            return None
        try:
            top = Path(git(path, "rev-parse", "--show-toplevel").strip()).resolve()
            common = Path(git(path, "rev-parse", "--path-format=absolute", "--git-common-dir").strip()).resolve()
            source = Path(git(task["repository"], "rev-parse", "--path-format=absolute",
                              "--git-common-dir").strip()).resolve()
            admin = Path(git(path, "rev-parse", "--path-format=absolute", "--git-dir").strip())
            marker_file = admin / "horizon-task"
            marker = marker_file.read_text(encoding="utf-8").strip() if marker_file.exists() else None
            if task["status"] == "creating":
                # A crash before the task was marked open. With or without the marker, only a checkout still
                # untouched at the base commit is Horizon's to remove. --ignored too: a file such as .env added
                # since is ignored by Git but is still someone's data.
                head = git(path, "rev-parse", "HEAD").strip()
                dirty = git(path, "status", "--porcelain", "--untracked-files=all", "--ignored").strip()
                untouched = head == task["base"] and not dirty
                if marker is None and untouched:
                    marker = task["id"]  # Under the root lock only Horizon creates checkouts at this fresh path.
                elif not untouched:
                    marker = None
        except (ValueError, OSError, subprocess.TimeoutExpired):
            return None
        return path if top == path.resolve() and common == source and marker == task["id"] else None

    def reconcile(self):
        """Bring task records and their worktrees back in line after a crash.

        Call this at startup, before any run or task creation. It only touches worktrees recorded in
        this database's coding_tasks, and only after checking each one is a real checkout of its task's
        repository under Horizon's root. Unrecorded directories under the root are reported, never removed.
        """
        with self._root_lock():
            return self._reconcile()

    def _reconcile(self):
        report = {"cleaned": [], "missing": [], "abandoned": [], "unrecorded": [], "errors": []}
        tasks = self.tasks()
        for task in tasks:
            path = Path(task["path"])
            present = path.exists() or path.is_symlink()
            if task["status"] in ("creating", "failed") and present:
                owned = self._owned_worktree(task)
                if owned is None:
                    report["errors"].append({"task_id": task["id"],
                                             "error": "Path is not this task's Horizon worktree; left in place"})
                    continue
                try:
                    git(task["repository"], "worktree", "remove", "--force", str(owned))
                    report["cleaned"].append(task["id"])
                except (ValueError, OSError, subprocess.TimeoutExpired) as exc:
                    report["errors"].append({"task_id": task["id"], "error": str(exc)[:300]})
                    continue
            if task["status"] == "creating":
                self.store._transaction(lambda c, tid=task["id"]: c.execute(
                    "UPDATE coding_tasks SET status='failed' WHERE id=? AND status='creating'", (tid,)))
                report["abandoned"].append(task["id"])
            elif task["status"] == "open" and not present:
                self.store._transaction(lambda c, tid=task["id"]: c.execute(
                    "UPDATE coding_tasks SET status='missing' WHERE id=? AND status='open'", (tid,)))
                report["missing"].append(task["id"])
        recorded = {Path(task["path"]).name for task in tasks}
        if self.root.is_dir():
            report["unrecorded"] = sorted(child.name for child in self.root.iterdir()
                                          if child.name not in recorded and child.name != ".horizon-lock")
        return report

    def _stamp_decided(self, task, replace=False):
        """Record when a task was decided, as a file in the worktree's Git admin directory."""
        try:
            admin = Path(git(task["path"], "rev-parse", "--path-format=absolute", "--git-dir").strip())
            stamp = admin / "horizon-decided"
            if replace or not stamp.exists():
                stamp.write_text(str(int(time.time())), encoding="utf-8")
            return float(stamp.read_text(encoding="utf-8"))
        except (ValueError, OSError, subprocess.TimeoutExpired):
            return None

    def cleanup(self, max_age_days=7):
        """Remove worktrees of accepted or discarded tasks decided more than max_age_days ago.

        Never touches open, creating, failed or missing tasks, or a worktree with a running run. Removal
        is non-forced. A worktree with ignored files, staged changes or changed private files (such as .env) is
        skipped, since the snapshot cannot hold them. One with only unstaged or untracked edits has them saved
        as a patch under ``<root>/archive/`` first. Tasks decided before this feature get their clock started on the first call.
        """
        if max_age_days < 0:
            raise ValueError("Age must not be negative")
        report = {"removed": [], "archived": [], "skipped": [], "errors": [], "pruned": False}
        cutoff = time.time() - max_age_days * 86400
        with self._root_lock():
            for task in self.tasks():
                if task["status"] not in ("accepted", "discarded") or not Path(task["path"]).exists():
                    continue
                try:
                    self._cleanup_one(task, cutoff, report)
                except (ValueError, OSError, subprocess.TimeoutExpired) as exc:
                    report["errors"].append({"task_id": task["id"], "error": str(exc)[:300]})
            repositories = {task["repository"] for task in self.tasks()}
            for repository in sorted(repositories):
                try:
                    git(repository, "worktree", "prune")
                    report["pruned"] = True
                except (ValueError, OSError, subprocess.TimeoutExpired) as exc:
                    report["errors"].append({"repository": repository, "error": str(exc)[:300]})
        return report

    def _cleanup_one(self, task, cutoff, report):
        owned = self._owned_worktree(task)
        if owned is None:
            report["skipped"].append({"task_id": task["id"], "reason": "not this task's Horizon worktree"})
            return
        decided = self._stamp_decided(task)
        if decided is None or decided > cutoff:
            return
        with self.store._connection() as conn:
            if conn.execute("SELECT 1 FROM runs r JOIN run_inputs i ON r.id=i.run_id "
                            "WHERE i.task_id=? AND r.status='running'", (task["id"],)).fetchone():
                report["skipped"].append({"task_id": task["id"], "reason": "a run is active"})
                return
        status = git(owned, "status", "--porcelain", "--untracked-files=all", "--ignored")
        lines = [line for line in status.splitlines() if line]
        if any(line.startswith("!!") or (line[0] not in " ?") for line in lines):
            report["skipped"].append({"task_id": task["id"], "reason": "has ignored files or staged changes"})
            return
        # The archive leaves private-looking names (.env, token files) out, so removal would lose them for good.
        changed = git(owned, "status", "--porcelain", "-z", "--no-renames", "--untracked-files=all",
                      binary=True).split(b"\0")
        if any(Toolbox._private_part(os.fsdecode(part)) for entry in changed for part in entry[3:].split(b"/") if part):
            report["skipped"].append({"task_id": task["id"], "reason": "has private files the archive cannot hold"})
            return
        # A patch can record a Gitlink but cannot recover the nested checkout or its Git metadata.
        def fail(error):
            raise error

        for directory, subdirectories, files in os.walk(owned, onerror=fail):
            if directory != str(owned) and (".git" in subdirectories or ".git" in files):
                report["skipped"].append({"task_id": task["id"], "reason": "has a nested Git checkout the archive cannot hold"})
                return
        force = False
        if lines:
            diff, _ = self._snapshot(task, binary=True)
            archive = self.root / "archive"
            archive.mkdir(exist_ok=True)
            patch = archive / f"{task['id']}.patch"
            patch.write_bytes(diff)
            with tempfile.TemporaryDirectory(prefix="horizon-archive-index-") as directory:
                index = Path(directory) / "index"
                git(owned, "read-tree", task["base"], index=index)
                git(owned, "apply", "--cached", "--check", "--binary",
                    text=patch.read_bytes(), index=index, binary=True)
            report["archived"].append(task["id"])
            force = True
        git(task["repository"], "worktree", "remove", *(["--force"] if force else []), str(owned))
        report["removed"].append(task["id"])

    def _diff(self, task):
        if task["status"] == "discarded":
            raise ValueError("Workspace was discarded")
        if task["status"] == "accepted":
            return git(task["repository"], "diff", "--no-ext-diff", "--binary", task["base"], task["commit_id"], "--")
        return self._snapshot(task)[0]

    def changes(self, task, context=3):
        """The open task's diff against its base with ``context`` lines around each change, also mid-run."""
        self.require_owned(task)
        with self._snapshot_context(task, context=context) as snapshot:
            return snapshot[0]

    @contextlib.contextmanager
    def _snapshot_context(self, task, *, binary=False, context=3):
        path = task["path"]
        if git(path, "rev-parse", "--verify", "HEAD").strip() != task["base"]:
            raise ValueError("Workspace HEAD changed outside Horizon")
        with tempfile.TemporaryDirectory(prefix="horizon-index-") as directory:
            index = Path(directory) / "index"
            objects = Path(directory) / "objects"
            objects.mkdir()
            source_objects = Path(git(path, "rev-parse", "--path-format=absolute", "--git-path", "objects").strip())
            alternates = (source_objects,)
            git(path, "read-tree", task["base"], index=index, object_directory=objects,
                alternate_object_directories=alternates)
            candidates = git(path, "ls-files", "-z", "--cached", "--others", "--exclude-standard",
                             index=index, binary=True).split(b"\0")
            allowed = [entry for entry in candidates if entry and not any(
                Toolbox._private_part(os.fsdecode(part)) for part in entry.split(b"/"))]
            if allowed:
                git(path, "--literal-pathspecs", "add", "--all", "--pathspec-from-file=-", "--pathspec-file-nul",
                    text=b"\0".join(allowed) + b"\0", index=index, binary=True, object_directory=objects,
                    alternate_object_directories=alternates)
            tree = git(path, "write-tree", index=index, object_directory=objects,
                       alternate_object_directories=alternates).strip()
            diff = git(path, "diff", "--no-ext-diff", "--binary", f"--unified={context}", task["base"], tree, "--",
                       binary=binary, object_directory=objects, alternate_object_directories=alternates)
            yield diff, tree, objects, source_objects

    def _snapshot(self, task, *, binary=False):
        with self._snapshot_context(task, binary=binary) as snapshot:
            return snapshot[0], snapshot[1]

    @staticmethod
    def _promote_snapshot_objects(objects, destination):
        """Persist snapshot objects only after the user-approved digest has matched."""
        destination = Path(destination)
        for source in Path(objects).rglob("*"):
            if not source.is_file():
                continue
            target = destination / source.relative_to(objects)
            target.parent.mkdir(parents=True, exist_ok=True)
            if not target.exists():
                shutil.copyfile(source, target)

    def _idle(self, conn, task_id):
        row = conn.execute("SELECT 1 FROM runs r JOIN run_inputs i ON r.id=i.run_id "
                           "WHERE i.task_id=? AND r.status='running'", (task_id,)).fetchone()
        if row:
            raise ValueError("Wait for the active run to stop before reviewing the workspace")

    def review(self, task_id):
        def review(conn):
            self._idle(conn, task_id)
            task = self.task(task_id)
            return self._review(task) if task else None
        return self.store._transaction(review)

    def _review(self, task):
        if task["status"] == "open":
            self.require_owned(task)
            diff, tree = self._snapshot(task)
        else:
            diff = self._diff(task)
            tree = git(task["repository"], "rev-parse", f"{task['commit_id']}^{{tree}}").strip()
        raw = diff.encode("utf-8")
        if len(raw) > MAX_DIFF:
            raise ValueError("Diff is too large to review")
        return {"task": task, "diff": diff, "digest": self._approval_digest(tree, raw)}

    @staticmethod
    def _approval_digest(tree, diff):
        return hashlib.sha256(tree.encode("ascii") + b"\0" + diff).hexdigest()

    def decide(self, task_id, decision, digest=None):
        def decide(conn):
            self._idle(conn, task_id)
            task = self.task(task_id)
            if not task:
                return None
            if task["status"] != "open":
                if task["status"] == decision:
                    return task
                raise ValueError("Workspace already closed")
            self.require_owned(task)
            commit = None
            if decision == "accepted":
                reviewed_diff, reviewed_tree = self._snapshot(task)
                with self._snapshot_context(task) as (diff, tree, objects, source_objects):
                    if (reviewed_diff, reviewed_tree) != (diff, tree):
                        raise ValueError("Workspace changed while preparing acceptance; review it again")
                    raw = diff.encode("utf-8")
                    if not raw or len(raw) > MAX_DIFF or self._approval_digest(tree, raw) != digest:
                        raise ValueError("The diff is empty or has changed; review it before accepting")
                    self._promote_snapshot_objects(objects, source_objects)
                    path = task["path"]
                    commit = git(path, "-c", "user.name=Horizon", "-c", "user.email=horizon@localhost",
                                 "commit-tree", tree, "-p", task["base"], "-m", f"Horizon task {task_id}").strip()
                    existing = git(task["repository"], "for-each-ref", "--format=%(objectname)",
                                   f"refs/heads/{task['branch']}").strip()
                    if existing:
                        prior = git(task["repository"], "rev-parse", f"{existing}^{{tree}}").strip()
                        parent = git(task["repository"], "rev-parse", f"{existing}^").strip()
                        if prior != tree or parent != task["base"]:
                            raise ValueError("Horizon branch already exists with different contents")
                        commit = existing
                    else:
                        git(task["repository"], "update-ref", f"refs/heads/{task['branch']}", commit,
                            "0" * len(commit))
            conn.execute("UPDATE coding_tasks SET status=?,commit_id=? WHERE id=?", (decision, commit, task_id))
            self._stamp_decided(task)
            return {**task, "status": decision, "commit_id": commit}
        # Serialize decisions with task creation and recovery under the shared worktree root.
        with self._root_lock():
            return self.store._transaction(decide)


def schema(name, description, properties, required):
    return {"type": "function", "function": {"name": name, "description": description, "parameters": {
        "type": "object", "properties": properties, "required": required, "additionalProperties": False}}}


def _fault_workers(memory_mb):
    """How many faulty runs fit in half the memory that is free now, so that they cannot starve the computer."""
    try:
        with open("/proc/meminfo", encoding="ascii") as handle:
            free = next(int(line.split()[1]) // 1024 for line in handle if line.startswith("MemAvailable:"))
    except (OSError, ValueError, StopIteration):
        return 1
    return max(1, min(FAULT_WORKERS, free // 2 // memory_mb))


SYNTAX_CHECK_BYTES = 200_000


class CodingTools(Toolbox):
    moves_files = False

    def __init__(self, path, verification, verification_seconds=60, *, bound_checks=False, sandbox=None,
                 private_roots=(), readonly_binds=(), workspace_guard=None):
        super().__init__(path, protected=private_roots)
        self.private_roots = tuple(private_roots)
        self.workspace_guard = workspace_guard
        self.verification = verification
        self.bound_checks = bound_checks
        self.sandbox = sandbox or {}
        self.verification_seconds = verification_seconds
        self.extra_fds: tuple[int, ...] = ()  # inherited by the sandboxed command (e.g. the grade nonce pipe)
        self.readonly_binds = tuple(readonly_binds)
        self._written: dict[str, str | None] = {}  # The digest of each file as this run's last edit left it.

    def schemas(self):
        tools = super().schemas()
        tools.append(schema("apply_patch", "Edit, add or delete files in this task workspace with a unified git diff "
                            "or a '*** Begin Patch' patch",
                            {"patch": {"type": "string"}}, ["patch"]))
        if self.verification or self.bound_checks:
            tools.append(schema("run_verification", "Run the user-approved check bound to the named acceptance criteria. "
                                "Criteria with different checks must be verified in separate calls. A passing run "
                                "verifies the criteria that carry their own check; no check_criterion call is needed for those.",
                                {"criteria": {"type": "array", "items": {"type": "string"}, "minItems": 1}},
                                ["criteria"]))
            tools.append(schema("check_tests", "Find out what your tests miss. Makes small faults in a Python source "
                                "file, one at a time and never in the real file, runs the approved check on each and "
                                "lists the faults no test noticed. Use it after writing or changing tests. path is the "
                                "source file they test, never a test file. It verifies no criterion.",
                                {"path": {"type": "string"}, "start_line": {"type": "integer", "minimum": 1}}, ["path"]))
        return tools

    async def execute(self, name, arguments):
        try:
            # The ownership guard runs several Git commands, so it stays off the event loop. Both edit tools run it
            # themselves, right before they touch a file.
            if self.workspace_guard and name == "run_verification":
                await asyncio.to_thread(self.workspace_guard)
            if name in EDIT_TOOLS:
                return await _run_edit(self._edit, name, arguments)
            command = arguments.get("_argv") or self.verification if name == "run_verification" else None
            if name == "run_verification" and command:
                return await self._sandboxed(command, self.verification_seconds)
            if name == "check_tests":
                commands = arguments.get("_commands") or ([self.verification] if self.verification else [])
                return await self._check_tests(arguments["path"], arguments.get("start_line", 1), commands)
            return await super().execute(name, arguments) if name in {
                "list_files", "read_file", "search_code", "web_search", "web_fetch", "browser_search", "browser_open"} else {
                "error": "Tool is disabled in the coding workspace"}
        except (ValueError, OSError, subprocess.TimeoutExpired) as exc:
            return {"error": str(exc)}

    def _edit(self, name, arguments):
        if name == "replace_text":
            result = self._replace(arguments["path"], arguments["before"], arguments["after"])
        elif name == "write_file":
            result = self._write_whole(arguments["path"], arguments["content"])
        elif name == "apply_patch":
            result = self._apply(arguments["patch"])
        else:
            raise ValueError("Move, delete and restore files with apply_patch")
        self._written.update(result.get("digests") or {})
        if not result.get("error"):
            broken = self._broken_python(result.get("paths") or [arguments["path"]])
            if broken:
                result = {**result, "syntax_error": broken}
        return result

    def _broken_python(self, paths):
        """Where an edited Python file no longer parses, so the model can fix it before running the check."""
        for path in paths:
            if not str(path).endswith(".py"):
                continue
            try:
                source = self._read_bytes(self._path(path), SYNTAX_CHECK_BYTES).decode("utf-8-sig")
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore")
                    ast.parse(source)
            except SyntaxError as exc:
                line = exc.lineno or 0
                lines = source.splitlines()
                shown = "\n".join(f"{number}: {lines[number - 1][:200]}"
                                  for number in range(max(1, line - 2), min(len(lines), line + 1) + 1))
                return f"The edit was saved, but {path} no longer parses: {exc.msg} at line {line}.\n{shown}"
            except (OSError, ValueError, RecursionError, MemoryError):
                continue  # Deleted, too large or not text: nothing useful to report.
        return None

    def _write_whole(self, path, content):
        if self.workspace_guard:
            self.workspace_guard()
        target = self._path(path, allow_missing=True)
        if target != self.workspace / path or (target.exists() and not target.is_file()):
            raise ValueError("Edit path must point to a regular file")
        if git(self.workspace, "check-ignore", "--", f"./{path}", allowed=(0, 1)).strip():
            raise ValueError("Cannot write to an ignored path")
        self._check_chain(path)
        try:
            expected = self._read_snapshot(target)
        except FileNotFoundError:
            expected = (None, None)
        return self._write_file(path, content, expected=expected, create_mode=0o644)

    async def _sandboxed(self, command, timeout, *, overlay=None, masks=None, memory_mb=None, prepared=None,
                         finished=None, scratch_refuse_aliased=False):
        """Run an approved check in the sandbox. ``overlay`` (file, workspace path) shows that file in place of the
        workspace's own. ``masks`` are a scan made just before, for a caller that runs the check many times.
        ``prepared`` gets the scratch copy before the command starts, and ``finished`` gets it with the result."""
        bubblewrap = trusted_executable("bwrap")
        if not bubblewrap:
            return {"error": "Bubblewrap is required for repository verification"}
        with tempfile.TemporaryDirectory(prefix="horizon-scratch-") as scratch, \
                tempfile.TemporaryFile() as status_file, tempfile.TemporaryFile() as call_filter:
            call_filter.write(_call_filter())
            call_filter.seek(0)
            if self.sandbox.get("workspace") == "scratch":
                stopped = threading.Event()
                await _in_scratch(_scratch_copy, self.workspace, scratch, self, scratch_refuse_aliased, stopped,
                                  on_stop=stopped.set)
                if prepared:
                    await _in_scratch(prepared, scratch)
                workspace_mount = ["--bind", scratch, "/workspace"]
                workspace_masks = []
                command_cwd = scratch
            else:
                workspace_mount = ["--ro-bind", str(self.workspace), "/workspace"]
                workspace_masks = masks if masks is not None else await asyncio.to_thread(
                    _readonly_workspace_masks, self.workspace, self)
                command_cwd = self.workspace
            argv = [bubblewrap, "--unshare-all", "--new-session", "--die-with-parent", "--cap-drop", "ALL",
                    "--ro-bind", "/usr", "/usr",
                    "--symlink", "usr/bin", "/bin", "--symlink", "usr/lib", "/lib",
                    "--symlink", "usr/lib64", "/lib64", "--dev", "/dev", "--proc", "/proc",
                    # It names the keys of the server's session. A kernel without keyrings lacks it.
                    *(("--ro-bind", "/dev/null", "/proc/keys") if os.path.exists("/proc/keys") else ()),
                    "--tmpfs", "/tmp", *workspace_mount]
            for kind, destination in [*workspace_masks, *_usr_masks((self.workspace, *self.protected))]:
                if kind == "directory":
                    argv.extend(["--tmpfs", destination])
                else:
                    argv.extend(["--ro-bind", "/dev/null", destination])
            if overlay:
                argv.extend(["--ro-bind", str(overlay[0]), "/workspace/" + overlay[1]])
                # Python would use the compiled original when both files have the same size and second.
                shown = Path(overlay[1])
                for compiled in (Path(command_cwd) / shown.parent / "__pycache__").glob(f"{glob.escape(shown.stem)}.*.pyc"):
                    if compiled.is_file() and not compiled.is_symlink():
                        argv.extend(["--ro-bind", "/dev/null",
                                     "/workspace/" + (shown.parent / "__pycache__" / compiled.name).as_posix()])
            argv.extend(["--chdir", "/workspace", "--setenv", "HOME", "/tmp",
                         "--setenv", "TMPDIR", "/tmp"])
            for source, destination in self.readonly_binds:
                argv.extend(["--dir", destination, "--ro-bind", str(source), destination])
            package_mask = _horizon_package_data_mask(
                Path(__file__).resolve().parent, ("/usr", *self.sandbox.get("mounts", [])))
            if package_mask:
                argv.extend(["--tmpfs", package_mask])
            for mount in self.sandbox.get("mounts", []):
                argv.extend(["--ro-bind", mount, mount])
            # Bubblewrap reports a command's exit separately from setup and exec failures.
            fd = status_file.fileno()
            argv.extend(["--seccomp", str(call_filter.fileno()), "--json-status-fd", str(fd), "--", *command])
            limits = {**({"memory_mb": memory_mb} if memory_mb else {}),
                      **{name: self.sandbox[name] for name in SANDBOX_LIMITS if name in self.sandbox}}
            # Recheck immediately before process launch. A concurrent host change after this scan
            # remains a TOCTOU risk until Bubblewrap opens each bind source.
            if self.sandbox.get("mounts"):
                current = sandbox_profile({"mounts": self.sandbox["mounts"]},
                                          private_roots=self.private_roots).get("mounts", [])
                if current != self.sandbox["mounts"]:
                    return {"error": "A sandbox mount changed since it was approved; nothing was run"}
            if self.workspace_guard and masks is None:
                await asyncio.to_thread(self.workspace_guard)
            result = await self._run_command(argv, env={"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8",
                                                        "PYTHONDONTWRITEBYTECODE": "1"},
                                             timeout=timeout, pass_fds=(fd, call_filter.fileno(), *self.extra_fds),
                                             limits=limits, cwd=command_cwd)
            if finished:
                await _in_scratch(finished, scratch, result)
            status_file.seek(0)
            try:
                reports = [json.loads(line) for line in status_file.read(8192).splitlines()]
            except ValueError:
                reports = []
        result["command_completed"] = any(
            isinstance(report, dict) and type(report.get("exit-code")) is int
            and report["exit-code"] == result["returncode"] for report in reports)
        result["argv"] = command
        if self.sandbox:
            result["sandbox"] = self.sandbox
        return result

    async def _check_tests(self, path, start_line, commands):
        """Which small faults in ``path`` the approved checks do not notice."""
        if self.workspace_guard:
            await asyncio.to_thread(self.workspace_guard)
        target = self._path(path)
        if target != self.workspace / path or not target.is_file() or target.suffix != ".py":
            return {"error": "path must be a Python file in the workspace: the source file the tests exercise"}
        if testcheck.is_test(path):
            sources = await asyncio.to_thread(testcheck.tested_sources, self.workspace, [path])
            return {"error": "This is a test file. Give the source file it tests"
                             + (": " + ", ".join(sources[:5]) if sources else "")}
        if not commands:
            return {"error": "No approved check to run"}
        raw = await asyncio.to_thread(self._read_bytes, target)
        found = await asyncio.to_thread(testcheck.faults, raw, start_line, MAX_FAULTS)
        if not found:
            return {"error": "Nothing to change in this file from that line on"}
        scratch = self.sandbox.get("workspace") == "scratch"
        masks = [] if scratch else await asyncio.to_thread(_readonly_workspace_masks, self.workspace, self)
        clock = asyncio.get_running_loop().time
        deadline = clock() + FAULT_SECONDS

        with tempfile.TemporaryDirectory(prefix="horizon-faults-") as directory:
            async def outcome(content, number, seconds, memory_mb):
                """How the checks end with this content: passed, noticed, slow, or unknown when they could not run."""
                file = Path(directory) / f"{number}.py"
                file.write_bytes(content)
                shutil.copymode(target, file)
                # Python takes a compiled copy for current when size and second match, wherever its cache is kept.
                second = int(target.stat().st_mtime) - 1 - (number + 1 if isinstance(number, int) else 0)
                os.utime(file, (second, second))
                try:
                    for command in commands:
                        left = deadline - clock()
                        if left <= 0:
                            return "unknown"
                        result = await self._sandboxed(command, min(seconds, left), overlay=(file, path), masks=masks,
                                                       memory_mb=memory_mb)
                        if result.get("timed_out"):
                            return "slow" if seconds <= left else "unknown"
                        if not result.get("command_completed"):
                            return "unknown"
                        if result["returncode"]:
                            return "noticed"
                    return "passed"
                except (ValueError, OSError):
                    return "unknown"
                finally:
                    file.unlink()

            for memory_mb in FAULT_MEMORY_MB:
                began = clock()
                unchanged = await outcome(raw, "original", self.verification_seconds, memory_mb)
                took = clock() - began
                if unchanged == "passed":
                    break
            else:
                return {"error": "The approved check does not pass on the unchanged files here, within "
                                 f"{FAULT_SECONDS} seconds and {FAULT_MEMORY_MB[-1] // 1024} GB of memory. If "
                                 "run_verification fails too, fix that first. If it passes, this check is too large for "
                                 "check_tests: carry on without it"}
            # Enough for a slow run, while an endless loop is stopped soon.
            seconds = min(self.verification_seconds, 2 + 5 * took)
            queue = iter(enumerate(found[:MAX_FAULTS]))
            outcomes = {}

            async def work():
                for number, fault in queue:
                    if clock() >= deadline:
                        return
                    content = fault.applied(raw)
                    if content is not None:
                        outcomes[number] = await outcome(content, number, seconds, memory_mb)

            async with asyncio.TaskGroup() as group:
                for _ in range(_fault_workers(memory_mb)):
                    group.create_task(work())
        tried = [number for number, ended in sorted(outcomes.items()) if ended != "unknown"]
        if not tried:
            return {"error": "No fault could be tried in time: this check is too slow for check_tests. Carry on without it"}
        missed = [found[number] for number in tried if outcomes[number] == "passed"]
        slow = sum(outcomes[number] == "slow" for number in tried)
        listing, used = [], 0
        for fault in missed:
            entry = f"line {fault.line}: {fault.was}  =>  {fault.now}"
            if used + len(entry) > MAX_FAULT_LISTING:
                break
            listing.append(entry)
            used += len(entry) + 6
        result = {"path": path, "faults_tried": len(tried), "noticed": len(tried) - len(missed) - slow, "missed": listing}
        if slow:
            result["stopped_as_too_slow"] = slow  # Usually an endless loop, which the check would notice too.
        # Continue where the list or the trying stopped, but always past the first line, so that a caller gets on.
        rest = missed[len(listing):] + found[tried[-1] + 1:]
        if len(listing) < len(missed):
            result["missed_not_shown"] = len(missed) - len(listing)
        later = [fault.line for fault in rest if fault.line > found[0].line]
        if later:
            result["next_start_line"] = min(later)
        if missed:
            result["next"] = CLOSE_GAPS
        return result

    def _diff_paths(self, patch):
        """The files a Git diff touches, and the extra ``git apply`` options it needs."""
        if any(line.startswith(("old mode ", "new mode ", "rename ", "copy ", "GIT binary patch"))
               or line.startswith("new file mode ") and line != "new file mode 100644"
               for line in patch.splitlines()):
            raise ValueError("Patch must contain regular text file edits")
        options = ()
        try:
            entries = git(self.workspace, "apply", "--numstat", "-z", "-", text=patch)
        except ValueError as exc:
            if "No valid patches" in str(exc):
                raise ValueError("Patch must be a unified git diff with '--- a/file' and '+++ b/file' lines, "
                                 "or start with '*** Begin Patch'") from None
            if "corrupt patch" not in str(exc):
                raise
            # Models often miscount the lines in an "@@ -1,3 +1,4 @@" header. Git can count them itself, and the
            # surrounding lines must still match the file.
            options = ("--recount",)
            try:
                entries = git(self.workspace, "apply", *options, "--numstat", "-z", "-", text=patch)
            except ValueError:
                raise exc from None
        paths = []
        for entry in filter(None, entries.split("\0")):
            added, deleted, path = entry.split("\t", 2)
            if not added.isdecimal() or not deleted.isdecimal() or not path:
                raise ValueError("Patch must contain regular text file edits")
            paths.append(path)
        return paths, options

    @staticmethod
    def _diff_outputs(patch, options, snapshots, modes):
        """Apply a Git diff to copies of the files and return their new contents (None for a deleted file)."""
        with tempfile.TemporaryDirectory(prefix="horizon-patch-") as directory:
            staged = Path(directory)
            for path, (content, _identity) in snapshots.items():
                if content is None:
                    continue
                target = staged / path
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(content)
                target.chmod(modes[path])
            git(staged, "apply", *options, "--check", "-", text=patch)
            git(staged, "apply", *options, "-", text=patch)
            outputs = {}
            for path in snapshots:
                target = staged / path
                try:
                    info = target.lstat()
                except FileNotFoundError:
                    outputs[path] = None
                    continue
                if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_FILE_BYTES:
                    raise ValueError("Patch output must be a bounded regular text file")
                outputs[path] = target.read_bytes().decode("utf-8")
        return outputs

    def _apply(self, patch):
        if self.workspace_guard:
            self.workspace_guard()
        if len(patch.encode("utf-8")) > 65_536 or "\0" in patch:
            raise ValueError("Patch must be a text diff of at most 65536 bytes")
        changes, options = None, ()
        if is_codex_patch(patch):
            changes = parse_patch(patch)
            for change in changes:  # Models often repeat the workspace's absolute path, as in the other file tools.
                change.path = self.relative_path(change.path)
                change.move_to = self.relative_path(change.move_to)
            candidates = patch_paths(changes)
        else:
            candidates, options = self._diff_paths(patch)
        paths = []
        for path in candidates:
            # Staging joins each path onto a scratch directory, and an absolute path would escape it to the live file.
            if Path(path).is_absolute():
                raise ValueError("Patch paths must be relative to the workspace")
            target = self._path(path, allow_missing=True)
            if target != self.workspace / path or (target.exists() and not target.is_file()):
                raise ValueError("Patch paths must point to regular files")
            if git(self.workspace, "check-ignore", "--", f"./{path}", allowed=(0, 1)).strip():
                raise ValueError("Patch cannot target ignored paths")
            self._check_chain(path)
            paths.append(path)
        if not paths:
            raise ValueError("No patch changes")
        snapshots, modes = {}, {}
        for path in paths:
            try:
                target = self._path(path, allow_missing=True)
                content, identity = self._read_snapshot(target)
                snapshots[path] = (content, identity)
                modes[path] = stat.S_IMODE(os.stat(target, follow_symlinks=False).st_mode)
            except FileNotFoundError:
                snapshots[path] = (None, None)
                modes[path] = 0o644

        applied = []
        try:
            if changes is None:
                outputs = self._diff_outputs(patch, options, snapshots, modes)
            else:
                outputs = apply_changes(changes, {
                    path: None if content is None else content.decode("utf-8")
                    for path, (content, _identity) in snapshots.items()})
                for change in changes:
                    if change.move_to:
                        modes[change.move_to] = modes[change.path]
                if any(output and len(output.encode("utf-8")) > MAX_FILE_BYTES for output in outputs.values()):
                    raise ValueError("Patch output must be a bounded regular text file")

            for path, snapshot in snapshots.items():
                target = self._path(path, allow_missing=True)
                if snapshot[0] is None:
                    if os.path.lexists(target):
                        raise ValueError("File changed after patch validation; patch was not applied")
                else:
                    current = self._read_snapshot(target)
                    if current != snapshot:
                        raise ValueError("File changed after patch validation; patch was not applied")

            for path in paths:
                output = outputs[path]
                if self.workspace_guard:
                    self.workspace_guard()
                target = self._path(path, allow_missing=True)
                expected = snapshots[path]
                if output is None:
                    if expected[0] is not None:
                        if self.replaced is not None:
                            self._keep_copy(target, None)
                        self._unlink_expected(path, expected)
                        applied.append(path)
                else:
                    self._write_file(path, output, expected=expected, create_mode=modes[path])
                    applied.append(path)
            for path in paths:
                if outputs[path] is not None:
                    self._check_chain(path, allow_missing=False)
        except Exception as exc:
            if applied:
                return {"applied": True, "uncertain": True, "paths": applied,
                        "error": f"Patch writes may have landed, but post-write validation failed: {exc}"}
            raise
        return {"applied": True, "paths": paths, "digests": {
            path: None if outputs[path] is None else content_digest(outputs[path].encode("utf-8")) for path in paths}}

    def _keep_copy(self, path, updated):
        """Git still has a tracked file as it was last staged or committed. Anything else needs a copy."""
        name = path.relative_to(self.workspace).as_posix()
        try:
            content = self._read_bytes(path, MAX_REPLACED_BYTES)
        except FileNotFoundError:
            return None
        except ValueError:
            return super()._keep_copy(path, updated)  # Says what is wrong with the file.
        # What this run wrote itself is no loss either: the steps of the run record it.
        if self._written.get(name) == content_digest(content) and git(
                self.workspace, "ls-files", "--", f":(literal){name}").strip():
            return None
        stored = {line.split()[1] for line in git(
            self.workspace, "ls-files", "--stage", "--", f":(literal){name}").splitlines()}
        stored.add(git(self.workspace, "rev-parse", "--verify", "--quiet", f"HEAD:{name}", allowed=(0, 1, 128)).strip())
        if git(self.workspace, "hash-object", "--no-filters", "--stdin", text=content, binary=True).decode().strip() in stored:
            return None
        return super()._keep_copy(path, updated)

    def _unlink_expected(self, path, expected):
        target = self._path(path)
        parts = target.relative_to(self.workspace).parts
        directory = self._walk_dir(parts[:-1])
        try:
            info = os.stat(parts[-1], dir_fd=directory, follow_symlinks=False)
            if not stat.S_ISREG(info.st_mode) or (info.st_dev, info.st_ino) != expected[1]:
                raise ValueError("File changed after patch validation; patch was not applied")
            fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=directory)
            with os.fdopen(fd, "rb") as handle:
                opened = os.fstat(handle.fileno())
                if ((opened.st_dev, opened.st_ino) != expected[1]
                        or self._read_limited(handle, MAX_FILE_BYTES + 1) != expected[0]):
                    raise ValueError("File changed after patch validation; patch was not applied")
            os.unlink(parts[-1], dir_fd=directory)
        finally:
            os.close(directory)
