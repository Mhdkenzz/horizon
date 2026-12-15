"""Git workspaces and user-selected verification commands for coding runs."""
from __future__ import annotations

import asyncio
import contextlib
import fcntl
import hashlib
import json
import os
import shutil
import stat
import subprocess
import tempfile
import time
import uuid
from pathlib import Path

from .tools import Toolbox, trusted_executable

ENV = {"PATH": os.defpath, "LANG": "C.UTF-8", "GIT_CONFIG_NOSYSTEM": "1",
       "GIT_CONFIG_GLOBAL": os.devnull, "GIT_TERMINAL_PROMPT": "0"}
MAX_DIFF = 1_000_000


def git(path, *args, text=None, allowed=(0,), index=None, binary=False):
    options = {"input": text, "capture_output": True,
               "env": {**ENV, **({"GIT_INDEX_FILE": str(index)} if index else {})}, "timeout": 20}
    if not binary:
        options.update(encoding="utf-8", errors="replace")
    reply = subprocess.run(
        ["git", "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false", "-C", str(path), *args],
        **options,
    )
    if reply.returncode not in allowed:
        error = reply.stderr.decode("utf-8", "replace") if isinstance(reply.stderr, bytes) else reply.stderr
        raise ValueError(error.strip()[:700] or "Git operation failed")
    return reply.stdout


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
                  "open_files": (16, 65536)}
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
    for directory, subdirectories, files in os.walk(path, followlinks=False):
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
            except OSError:
                continue
    return None


def sandbox_profile(value, *, private_roots=()):
    """Validate a declarative verification sandbox profile.

    workspace: "read_only" (default) mounts the task worktree read-only. "scratch" runs against a
    disposable writable copy, so builds can write output without touching the worktree.
    mounts: absolute host paths (dependency caches, toolchains) bound read-only at the same path.
    They may not contain or lie inside private data, sockets, temporary or runtime directories.
    Limits cap memory, CPU time, file size and open files for each process of the check. They are
    per process, not a total for the whole check.
    """
    if value is None:
        return {}
    if not isinstance(value, dict) or value.keys() - {"workspace", "mounts", *SANDBOX_LIMITS}:
        raise ValueError("Sandbox profile has workspace, mounts, memory_mb, cpu_seconds, file_mb and open_files")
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
        problem = _mount_problem(path)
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


def _scratch_copy(source, target):
    """Copy a worktree's regular files, directories and symlinks, without Git metadata, into a
    disposable directory. The walk holds a descriptor for each directory and opens entries relative to
    it without following links, so swapping a file or a parent directory mid-copy cannot pull in host
    files. Bytes are counted as they are copied, so growing files cannot pass the size cap."""
    total = 0
    target = Path(target)
    for directory, subdirectories, files, dir_fd in os.fwalk(source, follow_symlinks=False):
        relative = Path(directory).relative_to(source)
        if relative == Path("."):
            subdirectories[:] = [name for name in subdirectories if name != ".git"]
            files = [name for name in files if name != ".git"]
        for name in list(subdirectories):
            info = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
            if stat.S_ISLNK(info.st_mode):
                (target / relative / name).symlink_to(os.readlink(name, dir_fd=dir_fd))
                subdirectories.remove(name)
            else:
                (target / relative / name).mkdir()
        for name in files:
            destination = target / relative / name
            info = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
            if stat.S_ISLNK(info.st_mode):
                destination.symlink_to(os.readlink(name, dir_fd=dir_fd))
                continue
            if not stat.S_ISREG(info.st_mode):
                continue  # FIFOs, sockets and devices are not copied.
            try:
                handle = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd)
            except OSError:
                continue
            with os.fdopen(handle, "rb") as reader:
                if not stat.S_ISREG(os.fstat(reader.fileno()).st_mode):
                    continue
                with open(destination, "wb") as writer:
                    while chunk := reader.read(1 << 20):
                        total += len(chunk)
                        if total > SCRATCH_MAX_BYTES:
                            raise ValueError("Worktree is too large for a scratch verification copy")
                        writer.write(chunk)
            os.chmod(destination, stat.S_IMODE(info.st_mode))


def _horizon_package_data_mask(package_dir, readonly_roots=("/usr",)):
    """Return packaged eval data visible through one of the sandbox's read-only mounts."""
    package = Path(package_dir).resolve(strict=False)
    evals = package / "evals"
    roots = (Path(root).resolve(strict=False) for root in readonly_roots)
    return str(evals) if any(evals.is_relative_to(root) for root in roots) else None


def command_args(value):
    if (not isinstance(value, list) or not 1 <= len(value) <= 40
            or any(not isinstance(arg, str) or not arg or "\0" in arg or len(arg) > 2000 for arg in value)):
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
        is non-forced. A worktree with ignored files or staged changes is skipped, since Git's own
        snapshot cannot hold them. One with only unstaged or untracked edits has them saved as a patch under
        ``<root>/archive/`` first. Tasks decided before this feature get their clock started on the first call.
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

    def _snapshot(self, task, *, binary=False):
        path = task["path"]
        if git(path, "rev-parse", "--verify", "HEAD").strip() != task["base"]:
            raise ValueError("Workspace HEAD changed outside Horizon")
        with tempfile.TemporaryDirectory(prefix="horizon-index-") as directory:
            index = Path(directory) / "index"
            git(path, "read-tree", task["base"], index=index)
            git(path, "add", "--all", "--", ".", index=index)
            tree = git(path, "write-tree", index=index).strip()
        return git(path, "diff", "--no-ext-diff", "--binary", task["base"], tree, "--",
                   binary=binary), tree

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
            commit = None
            if decision == "accepted":
                diff, tree = self._snapshot(task)
                raw = diff.encode("utf-8")
                if not raw or len(raw) > MAX_DIFF or self._approval_digest(tree, raw) != digest:
                    raise ValueError("The diff is empty or has changed; review it before accepting")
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
                    git(task["repository"], "update-ref", f"refs/heads/{task['branch']}", commit, "0" * len(commit))
            conn.execute("UPDATE coding_tasks SET status=?,commit_id=? WHERE id=?", (decision, commit, task_id))
            self._stamp_decided(task)
            return {**task, "status": decision, "commit_id": commit}
        # Serialize decisions with task creation and recovery under the shared worktree root.
        with self._root_lock():
            return self.store._transaction(decide)


def schema(name, description, properties, required):
    return {"type": "function", "function": {"name": name, "description": description, "parameters": {
        "type": "object", "properties": properties, "required": required, "additionalProperties": False}}}


class CodingTools(Toolbox):
    def __init__(self, path, verification, verification_seconds=60, *, bound_checks=False, sandbox=None,
                 private_roots=(), readonly_binds=()):
        super().__init__(path)
        self.private_roots = tuple(private_roots)
        self.verification = verification
        self.bound_checks = bound_checks
        self.sandbox = sandbox or {}
        self.verification_seconds = verification_seconds
        self.extra_fds: tuple[int, ...] = ()  # inherited by the sandboxed command (e.g. the grade nonce pipe)
        self.readonly_binds = tuple(readonly_binds)

    def schemas(self):
        tools = [item for item in super().schemas() if item["function"]["name"] != "write_file"]
        tools.append(schema("replace_text", "Replace one exact, unique text excerpt in an existing file",
                            {key: {"type": "string"} for key in ("path", "before", "after")}, ["path", "before", "after"]))
        tools.append(schema("apply_patch", "Apply a unified git diff to this task workspace",
                            {"patch": {"type": "string"}}, ["patch"]))
        if self.verification or self.bound_checks:
            tools.append(schema("run_verification", "Run the user-approved check bound to the named acceptance criteria. "
                                "Criteria with different checks must be verified in separate calls. A passing run "
                                "verifies the criteria that carry their own check; no check_criterion call is needed for those.",
                                {"criteria": {"type": "array", "items": {"type": "string"}, "minItems": 1}},
                                ["criteria"]))
        return tools

    async def execute(self, name, arguments):
        try:
            if name == "replace_text":
                return self._replace(arguments["path"], arguments["before"], arguments["after"])
            if name == "apply_patch":
                task = asyncio.create_task(asyncio.to_thread(self._apply, arguments["patch"]))
                try:
                    return await asyncio.shield(task)
                except asyncio.CancelledError:
                    await asyncio.gather(task, return_exceptions=True)
                    raise
            command = arguments.get("_argv") or self.verification if name == "run_verification" else None
            if name == "run_verification" and command:
                bubblewrap = trusted_executable("bwrap")
                if not bubblewrap:
                    return {"error": "Bubblewrap is required for repository verification"}
                # Validate the mounts again just before launch, so a path changed since the run was
                # requested (or resumed) is refused rather than mounted.
                if self.sandbox.get("mounts"):
                    current = sandbox_profile({"mounts": self.sandbox["mounts"]},
                                              private_roots=self.private_roots).get("mounts", [])
                    if current != self.sandbox["mounts"]:
                        return {"error": "A sandbox mount changed since it was approved; nothing was run"}
                with tempfile.TemporaryDirectory(prefix="horizon-scratch-") as scratch, \
                        tempfile.TemporaryFile() as status_file:
                    if self.sandbox.get("workspace") == "scratch":
                        await asyncio.to_thread(_scratch_copy, self.workspace, scratch)
                        workspace_mount = ["--bind", scratch, "/workspace"]
                    else:
                        workspace_mount = ["--ro-bind", str(self.workspace), "/workspace"]
                    argv = [bubblewrap, "--unshare-all", "--new-session", "--die-with-parent", "--cap-drop", "ALL",
                            "--ro-bind", "/usr", "/usr",
                            "--symlink", "usr/bin", "/bin", "--symlink", "usr/lib", "/lib",
                            "--symlink", "usr/lib64", "/lib64", "--dev", "/dev", "--proc", "/proc",
                            "--tmpfs", "/tmp", *workspace_mount, "--chdir", "/workspace",
                            "--setenv", "HOME", "/tmp", "--setenv", "TMPDIR", "/tmp"]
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
                    argv.extend(["--json-status-fd", str(fd), "--", *command])
                    limits = {name: self.sandbox[name] for name in SANDBOX_LIMITS if name in self.sandbox}
                    result = await self._run_command(argv, env={"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8",
                                                                "PYTHONDONTWRITEBYTECODE": "1"},
                                                     timeout=self.verification_seconds, pass_fds=(fd, *self.extra_fds),
                                                     limits=limits, cwd=scratch)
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
            return await super().execute(name, arguments) if name in {
                "list_files", "read_file", "search_code", "web_search", "web_fetch", "browser_search", "browser_open"} else {
                "error": "Tool is disabled in the coding workspace"}
        except (ValueError, OSError, subprocess.TimeoutExpired) as exc:
            return {"error": str(exc)}

    def _replace(self, path, before, after):
        target = self._path(path)
        if target != self.workspace / path or not target.is_file():
            raise ValueError("Edit path must point to a regular file")
        if not before or before == after:
            raise ValueError("Provide a nonempty existing excerpt and different replacement")
        try:
            content = self._read_bytes(target).decode("utf-8")
        except ValueError as exc:
            if "byte limit" in str(exc):
                raise ValueError("File exceeds the allowed size for targeted replacement") from None
            raise
        if content.count(before) != 1:
            raise ValueError("Read the file again and supply an exact excerpt that occurs once")
        return self._write_file(path, content.replace(before, after, 1))

    def _apply(self, patch):
        if len(patch.encode("utf-8")) > 65_536 or "\0" in patch:
            raise ValueError("Patch must be a text diff of at most 65536 bytes")
        if any(line.startswith(("old mode ", "new mode ", "rename ", "copy ", "GIT binary patch"))
               or line.startswith("new file mode ") and line != "new file mode 100644"
               for line in patch.splitlines()):
            raise ValueError("Patch must contain regular text file edits")
        entries = git(self.workspace, "apply", "--numstat", "-z", "-", text=patch).split("\0")
        paths = []
        for entry in filter(None, entries):
            added, deleted, path = entry.split("\t", 2)
            if not added.isdecimal() or not deleted.isdecimal() or not path:
                raise ValueError("Patch must contain regular text file edits")
            target = self._path(path, allow_missing=True)
            if target != self.workspace / path or (target.exists() and not target.is_file()):
                raise ValueError("Patch paths must point to regular files")
            if git(self.workspace, "check-ignore", "--", path, allowed=(0, 1)).strip():
                raise ValueError("Patch cannot target ignored paths")
            self._check_chain(path)
            paths.append(path)
        if not paths:
            raise ValueError("No patch changes")
        git(self.workspace, "apply", "--check", "-", text=patch)
        for path in paths:  # git apply works from paths: look again right before it runs, and after.
            self._check_chain(path)
        git(self.workspace, "apply", "-", text=patch)
        for path in paths:
            self._check_chain(path)
        return {"applied": True, "paths": paths}
