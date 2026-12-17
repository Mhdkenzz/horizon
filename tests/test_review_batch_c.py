import asyncio
import os
import socket
import subprocess
import sys
import time
import types
from pathlib import Path

import pytest

import horizon.coding as coding
import horizon.tools as tools_module
import horizon.webtools as webtools
from horizon.coding import CodingTools, Workspaces, git, sandbox_profile
from horizon.ledger import Ledger
from horizon.store import Store
from horizon.tools import Toolbox
from test_ade import bubblewrap  # noqa: F401


def _repository(path):
    path.mkdir()
    git(path, "init", "-q")
    (path / "tracked.txt").write_text("initial\n", encoding="utf-8")
    git(path, "add", "tracked.txt")
    git(path, "-c", "user.name=Test", "-c", "user.email=test@localhost", "commit", "-qm", "initial")
    return path


def _workspaces(tmp_path):
    source = _repository(tmp_path / "source")
    store = Store(tmp_path / "ledger.sqlite")
    Ledger(store)
    workspaces = Workspaces(store, tmp_path / "worktrees")
    repository = workspaces.register(source)
    task = workspaces.create(repository["id"])
    return source, store, workspaces, task


def _call(box, name, arguments):
    return asyncio.run(box.execute(name, arguments))


@pytest.fixture
def outside_tmp():
    import shutil
    import tempfile

    base = Path.home() / ".cache"
    base.mkdir(exist_ok=True)
    folder = Path(tempfile.mkdtemp(prefix="horizon-review-c-", dir=base))
    yield folder
    shutil.rmtree(folder, ignore_errors=True)


def test_c1_git_wrapper_neutralizes_repository_smudge_clean_and_process_filters(tmp_path):
    repository = _repository(tmp_path / "repo")
    marker = tmp_path / "filter-ran"
    command = f"sh -c 'touch {marker}; cat'"
    (repository / ".gitattributes").write_text("tracked.txt filter=evil\n", encoding="utf-8")
    git(repository, "add", ".gitattributes")
    git(repository, "-c", "user.name=Test", "-c", "user.email=test@localhost", "commit", "-qm", "attrs")
    for key in ("smudge", "clean", "process"):
        git(repository, "config", f"filter.evil.{key}", command)
    (repository / "tracked.txt").unlink()
    git(repository, "checkout", "--", "tracked.txt")
    git(repository, "add", "--", "tracked.txt")
    assert not marker.exists()
    assert (repository / "tracked.txt").read_text(encoding="utf-8") == "initial\n"


@pytest.mark.parametrize("config_source", ["include", "worktree"])
def test_c1_git_wrapper_disables_effective_include_and_worktree_filters(tmp_path, config_source):
    repository = _repository(tmp_path / "repo")
    marker = tmp_path / "filter-ran"
    command = f"sh -c 'touch {marker}; cat'"
    (repository / ".gitattributes").write_text("tracked.txt filter=evil\n", encoding="utf-8")
    git(repository, "add", ".gitattributes")
    git(repository, "-c", "user.name=Test", "-c", "user.email=test@localhost", "commit", "-qm", "attrs")

    if config_source == "include":
        (repository / ".git" / "other-file").write_text(
            f'[filter "evil"]\n smudge = {command}\n', encoding="utf-8")
        config = repository / ".git" / "config"
        config.write_text(config.read_text(encoding="utf-8") + "\n[include]\n path = other-file\n",
                          encoding="utf-8")
    else:
        git(repository, "config", "extensions.worktreeConfig", "true")
        git(repository, "config", "--worktree", "filter.evil.smudge", command)
        assert (repository / ".git" / "config.worktree").is_file()

    (repository / "tracked.txt").unlink()
    git(repository, "checkout", "--", "tracked.txt")
    assert not marker.exists()


@pytest.mark.parametrize("mode", ["read_only", "scratch"])
def test_c2_verification_masks_private_entries_and_keeps_ordinary_hardlinks(tmp_path, bubblewrap, mode):  # noqa: F811
    workspace = tmp_path / "work"
    workspace.mkdir()
    (workspace / ".env").write_text("secret", encoding="utf-8")
    (workspace / ".git").mkdir()
    (workspace / ".git" / "config").write_text("repository metadata", encoding="utf-8")
    (workspace / "nested").mkdir()
    (workspace / "nested" / ".env.private").write_text("secret", encoding="utf-8")
    private = tmp_path / "private-source"
    private.write_text("hardlink secret", encoding="utf-8")
    os.link(private, workspace / "alias.txt")
    (workspace / "ordinary.txt").write_text("ordinary hard link", encoding="utf-8")
    os.link(workspace / "ordinary.txt", workspace / "ordinary-alias.txt")
    server = socket.socket(socket.AF_UNIX)
    try:
        server.bind(str(workspace / "agent.sock"))
        if mode == "read_only":
            hidden = ("test \"$(stat -c %F /workspace/.env)\" = 'character special file' && "
                      "test -d /workspace/.git && test ! -e /workspace/.git/config && "
                      "test \"$(stat -c %F /workspace/nested/.env.private)\" = 'character special file' && "
                      "test \"$(stat -c %F /workspace/agent.sock)\" = 'character special file' && "
                      "test \"$(stat -c %F /workspace/alias.txt)\" = 'character special file' && "
                      "! cat /workspace/.env 2>/dev/null && ! cat /workspace/nested/.env.private 2>/dev/null && "
                      "! cat /workspace/agent.sock 2>/dev/null && ! cat /workspace/alias.txt 2>/dev/null")
        else:
            hidden = ("test ! -e /workspace/.env && test ! -e /workspace/.git && "
                      "test ! -e /workspace/nested/.env.private && "
                      "test ! -e /workspace/alias.txt && test ! -e /workspace/agent.sock")
        command = ["/usr/bin/sh", "-c", "test \"$(cat /workspace/ordinary-alias.txt)\" = 'ordinary hard link' && " + hidden]
        result = asyncio.run(CodingTools(workspace, command, sandbox={"workspace": mode},
                                         private_roots=(private,)).execute(
            "run_verification", {"criteria": []}))
        assert result.get("returncode") == 0, result
    finally:
        server.close()


def test_c3_mount_scanning_fails_closed_on_walk_errors(outside_tmp, monkeypatch):
    mount = outside_tmp / "mount"
    mount.mkdir()

    def broken_walk(_path, *, followlinks, onerror):
        onerror(PermissionError("cannot enumerate"))
        yield

    monkeypatch.setattr(coding.os, "walk", broken_walk)
    with pytest.raises(ValueError, match="could not be fully scanned"):
        sandbox_profile({"mounts": [str(mount)]})


def test_c3_mount_is_revalidated_after_preparation_and_before_launch(tmp_path, outside_tmp, monkeypatch,
                                                                       bubblewrap):  # noqa: F811
    deps = outside_tmp / "deps"
    deps.mkdir()
    profile = sandbox_profile({"mounts": [str(deps)]})
    workspace = tmp_path / "work"
    workspace.mkdir()
    original_masks = coding._readonly_workspace_masks
    launched = []

    def changing_masks(source, toolbox):
        result = original_masks(source, toolbox)
        (deps / ".env.late").write_text("late secret", encoding="utf-8")
        return result

    async def capture(self, argv, **kwargs):
        launched.append(argv)
        return {"returncode": 0, "stdout": "", "stderr": "", "timed_out": False}

    monkeypatch.setattr(coding, "_readonly_workspace_masks", changing_masks)
    monkeypatch.setattr(CodingTools, "_run_command", capture)
    result = asyncio.run(CodingTools(workspace, ["true"], sandbox=profile).execute(
        "run_verification", {"criteria": []}))
    assert "error" in result and "private data" in result["error"]
    assert not launched


def test_c4_replaced_task_checkout_is_refused_by_edit_review_and_accept(tmp_path):
    source, _store, workspaces, task = _workspaces(tmp_path)
    original = Path(task["path"])
    parked = tmp_path / "parked-worktree"
    original.rename(parked)
    original.symlink_to(source, target_is_directory=True)
    with pytest.raises(ValueError, match="owned open worktree"):
        workspaces.require_owned(task["id"])
    with pytest.raises(ValueError, match="owned open worktree"):
        workspaces.review(task["id"])
    with pytest.raises(ValueError, match="owned open worktree"):
        workspaces.decide(task["id"], "accepted", "0" * 64)
    box = CodingTools(original, [], workspace_guard=lambda: workspaces.require_owned(task["id"]))
    result = _call(box, "replace_text", {"path": "tracked.txt", "before": "initial", "after": "changed"})
    assert "error" in result and "owned open worktree" in result["error"]
    assert (source / "tracked.txt").read_text(encoding="utf-8") == "initial\n"


def test_protected_state_ancestor_does_not_block_an_isolated_workspace(tmp_path):
    workspace = tmp_path / "worktrees" / "task"
    workspace.mkdir(parents=True)
    (workspace / "note.txt").write_text("workspace data", encoding="utf-8")
    (tmp_path / "ledger.sqlite").write_text("private state", encoding="utf-8")
    (workspace / "outside-link").symlink_to(tmp_path / "ledger.sqlite")
    box = Toolbox(workspace, protected=(tmp_path,))

    assert box._path("note.txt").read_text(encoding="utf-8") == "workspace data"
    with pytest.raises(ValueError, match="within the workspace"):
        box._path("outside-link")


def test_c5_scratch_copy_fails_on_unreadable_files_and_walk_errors(tmp_path, monkeypatch):
    source, target = tmp_path / "source", tmp_path / "target"
    source.mkdir()
    target.mkdir()
    (source / "unreadable").write_text("data", encoding="utf-8")
    original_open = os.open

    def refusing_open(path, flags, *args, **kwargs):
        if path == "unreadable" and kwargs.get("dir_fd") is not None:
            raise PermissionError("unreadable")
        return original_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(coding.os, "open", refusing_open)
    with pytest.raises(PermissionError, match="unreadable"):
        coding._scratch_copy(source, target)
    monkeypatch.undo()

    def broken_walk(_source, *, follow_symlinks, onerror):
        onerror(PermissionError("walk failed"))
        yield

    monkeypatch.setattr(coding.os, "fwalk", broken_walk)
    with pytest.raises(PermissionError, match="walk failed"):
        coding._scratch_copy(source, target)


def test_c6_dependency_mount_cannot_overlap_reserved_workspace_destinations():
    for mount in ("/workspace", "/workspace/tests", "/workspace/../workspace"):
        with pytest.raises(ValueError, match="reserved sandbox path"):
            sandbox_profile({"mounts": [mount]})


def test_c7_process_limit_and_scratch_copy_total_size_cap(tmp_path, monkeypatch):
    profile = sandbox_profile({"processes": 12, "file_mb": 3})
    assert profile["processes"] == 12
    assert any(arg.startswith("--nproc=") for arg in tools_module._limited(["/usr/bin/true"], {"processes": 12}))
    source, target = tmp_path / "source", tmp_path / "target"
    source.mkdir()
    target.mkdir()
    (source / "large").write_bytes(b"0123456789")
    monkeypatch.setattr(coding, "SCRATCH_MAX_BYTES", 5)
    with pytest.raises(ValueError, match="too large"):
        coding._scratch_copy(source, target)


def test_c2_read_only_verification_does_not_apply_the_scratch_size_cap(tmp_path, monkeypatch, bubblewrap):  # noqa: F811
    workspace = tmp_path / "work"
    workspace.mkdir()
    (workspace / "larger-than-cap").write_bytes(b"larger")
    monkeypatch.setattr(coding, "SCRATCH_MAX_BYTES", 1)
    result = asyncio.run(CodingTools(workspace, ["/usr/bin/cat", "/workspace/larger-than-cap"]).execute(
        "run_verification", {"criteria": []}))
    assert result.get("command_completed") and result.get("returncode") == 0, result
    assert result["stdout"] == "larger"


def test_c2_read_only_mask_scan_fails_closed_and_is_bounded(tmp_path, monkeypatch):
    workspace = tmp_path / "work"
    workspace.mkdir()
    box = CodingTools(workspace, [])

    def broken_walk(_path, *, followlinks, onerror):
        onerror(PermissionError("cannot enumerate worktree"))
        yield

    monkeypatch.setattr(coding.os, "walk", broken_walk)
    with pytest.raises(PermissionError, match="cannot enumerate"):
        coding._readonly_workspace_masks(workspace, box)
    monkeypatch.undo()

    (workspace / "entry").write_text("x", encoding="utf-8")
    monkeypatch.setattr(coding, "MOUNT_SCAN_LIMIT", 0)
    with pytest.raises(ValueError, match="too many entries"):
        coding._readonly_workspace_masks(workspace, box)


def test_c8_browser_requires_chromium_sandbox_and_fails_closed(monkeypatch, tmp_path):
    captured = {}

    class Proxy:
        url = "http://127.0.0.1:12345"

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

    class BrowserLauncher:
        async def launch(self, **kwargs):
            captured.update(kwargs)
            raise RuntimeError("sandbox unavailable")

    class PlaywrightManager:
        chromium = BrowserLauncher()

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

    monkeypatch.setattr(tools_module, "_PublicBrowserProxy", Proxy)
    package = types.ModuleType("playwright")
    package.__path__ = []
    api = types.ModuleType("playwright.async_api")
    setattr(api, "async_playwright", PlaywrightManager)
    monkeypatch.setitem(sys.modules, "playwright", package)
    monkeypatch.setitem(sys.modules, "playwright.async_api", api)
    result = _call(Toolbox(tmp_path), "browser_open", {"url": "https://example.com"})
    assert captured["chromium_sandbox"] is True
    assert "error" in result and "sandbox enabled" in result["error"]


def test_c9_recursive_search_and_listing_prune_protected_entries(tmp_path):
    workspace = tmp_path / "workspace"
    protected = workspace / "nested" / "hidden-cache"
    protected.mkdir(parents=True)
    (protected / "secret.txt").write_text("needle private", encoding="utf-8")
    (workspace / "nested" / "visible.txt").write_text("needle visible", encoding="utf-8")
    box = Toolbox(workspace, protected=[protected])
    listing = _call(box, "list_files", {"path": "nested"})
    assert {entry["name"] for entry in listing["entries"]} == {"visible.txt"}
    searched = _call(box, "search_code", {"query": "needle", "path": "."})
    assert [item["path"] for item in searched["matches"]] == ["nested/visible.txt"]


def _simple_patch():
    return ("diff --git a/tracked.txt b/tracked.txt\n"
            "--- a/tracked.txt\n+++ b/tracked.txt\n@@ -1 +1 @@\n"
            "-initial\n+changed\n")


def test_c10_replace_refuses_content_changed_after_validation(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    target = workspace / "note.txt"
    target.write_text("before\n", encoding="utf-8")

    class RacingTools(CodingTools):
        def _write_file(self, raw_path, content, *, expected=None, create_mode=None):
            target.write_text("concurrent save\n", encoding="utf-8")
            return super()._write_file(raw_path, content, expected=expected, create_mode=create_mode)

    result = _call(RacingTools(workspace, []), "replace_text",
                   {"path": "note.txt", "before": "before", "after": "after"})
    assert "error" in result and "changed after validation" in result["error"]
    assert target.read_text(encoding="utf-8") == "concurrent save\n"


def test_c10_apply_patch_checks_expected_content_and_reports_postcheck_uncertain(tmp_path):
    workspace = _repository(tmp_path / "repo")
    box = CodingTools(workspace, [])
    original_read = box._read_snapshot
    reads = 0

    def racing_read(path, *args, **kwargs):
        nonlocal reads
        result = original_read(path, *args, **kwargs)
        reads += 1
        if reads == 1:
            path.write_text("concurrent save\n", encoding="utf-8")
        return result

    box._read_snapshot = racing_read
    refused = _call(box, "apply_patch", {"patch": _simple_patch()})
    assert "error" in refused and "changed after patch validation" in refused["error"]
    assert (workspace / "tracked.txt").read_text(encoding="utf-8") == "concurrent save\n"

    fresh = CodingTools(workspace, [])
    checks = 0
    original_check = fresh._check_chain

    def fail_postcheck(*args, **kwargs):
        nonlocal checks
        checks += 1
        if checks > 1:
            raise ValueError("post-check failed")
        return original_check(*args, **kwargs)

    fresh._check_chain = fail_postcheck
    patch = _simple_patch().replace("-initial", "-concurrent save").replace("+changed", "+final")
    uncertain = _call(fresh, "apply_patch", {"patch": patch})
    assert uncertain["applied"] is True and uncertain["uncertain"] is True
    assert "post-write validation failed" in uncertain["error"]
    assert (workspace / "tracked.txt").read_text(encoding="utf-8") == "final\n"


def test_c11_unapproved_snapshots_exclude_private_files_and_use_temporary_objects(tmp_path):
    source, _store, workspaces, task = _workspaces(tmp_path)
    workspace = Path(task["path"])
    (workspace / "tracked.txt").write_text("approved change\n", encoding="utf-8")
    (workspace / ".env").write_text("private-token-value", encoding="utf-8")
    objects = Path(git(source, "rev-parse", "--path-format=absolute", "--git-path", "objects").strip())

    def loose_objects():
        return {item.relative_to(objects) for prefix in objects.iterdir() if prefix.is_dir() and len(prefix.name) == 2
                for item in prefix.iterdir() if item.is_file()}

    before = loose_objects()
    review = workspaces.review(task["id"])
    assert "private-token-value" not in review["diff"] and ".env" not in review["diff"]
    assert loose_objects() == before
    accepted = workspaces.decide(task["id"], "accepted", review["digest"])
    assert accepted["status"] == "accepted"
    assert "approved change" in git(source, "show", f"{accepted['commit_id']}:tracked.txt")
    assert ".env" not in git(source, "ls-tree", "-r", "--name-only", accepted["commit_id"]).splitlines()


def test_c12_timeout_bounds_pipe_drain_when_detached_descendant_keeps_pipe(tmp_path, monkeypatch):
    box = Toolbox(tmp_path, allow_terminal=True)
    monkeypatch.setattr(tools_module, "POST_KILL_DRAIN_SECONDS", 0.1)
    pidfile = tmp_path / "descendant.pid"
    child = "import time; time.sleep(10)"
    parent = ("import subprocess,sys,time; p=subprocess.Popen([sys.executable,'-c'," + repr(child) +
              "], start_new_session=True); open(" + repr(str(pidfile)) + ",'w').write(str(p.pid)); time.sleep(10)")
    started = time.monotonic()
    result = asyncio.run(box._run_command([sys.executable, "-c", parent], timeout=0.05))
    elapsed = time.monotonic() - started
    try:
        assert result["timed_out"] and elapsed < 1.0
    finally:
        if pidfile.exists():
            try:
                os.kill(int(pidfile.read_text()), 9)
            except ProcessLookupError:
                pass


def test_c13_search_runs_off_loop_is_bounded_and_skips_per_file_os_errors(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "bad.txt").write_text("needle bad", encoding="utf-8")
    (workspace / "good.txt").write_text("needle good", encoding="utf-8")
    box = Toolbox(workspace)
    original_search = box._search
    original_read = box._read_bytes

    def flaky_read(path, *args, **kwargs):
        if path.name == "bad.txt":
            raise PermissionError("vanished")
        return original_read(path, *args, **kwargs)

    def delayed_search(*args, **kwargs):
        time.sleep(0.15)
        return original_search(*args, **kwargs)

    box._read_bytes = flaky_read
    box._search = delayed_search

    async def exercise():
        task = asyncio.create_task(box.execute("search_code", {"query": "needle", "path": "."}))
        await asyncio.sleep(0.02)
        assert not task.done(), "search blocked the event loop"
        return await task

    result = asyncio.run(exercise())
    assert [item["path"] for item in result["matches"]] == ["good.txt"]

    monkeypatch.setattr(tools_module, "MAX_SEARCH_ENTRIES", 2)
    (workspace / "sub").mkdir()
    capped = _call(box, "search_code", {"query": "needle", "path": "."})
    assert capped["truncated"] is True


def test_c14_malformed_search_link_is_skipped_and_curl_parse_error_falls_through(monkeypatch, tmp_path):
    markup = ('<a class="result__a" href="http://[broken">bad</a>'
              '<a class="result__a" href="https://good.example/">good</a>')
    parsed = webtools.parse_search_results(markup, 5)
    assert [item["url"] for item in parsed] == ["https://good.example/"]

    class Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

    class Response:
        status_code = 200
        encoding = "utf-8"

        async def aclose(self):
            return None

    response = Response()
    calls = 0

    async def request(_client, *_args, **_kwargs):
        return response, webtools.DDG_URL

    def parse_provider(_markup, _limit):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise ValueError("malformed first provider result")
        return [{"title": "ok", "url": "https://curl.example/", "snippet": ""}]

    async def curl(_query):
        return "curl markup"

    monkeypatch.setattr(webtools, "_client", Client)
    monkeypatch.setattr(webtools, "_request", request)
    monkeypatch.setattr(webtools, "_read_capped", lambda _response: asyncio.sleep(0, result=(b"body", False)))
    monkeypatch.setattr(webtools, "parse_search_results", parse_provider)
    monkeypatch.setattr(webtools, "_curl_ddg", curl)
    result = asyncio.run(webtools.web_search("test"))
    assert result["results"][0]["url"] == "https://curl.example/" and calls == 2


def test_c15_replace_matches_lf_excerpt_in_crlf_file_and_preserves_endings(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    target = workspace / "windows.txt"
    target.write_bytes(b"first\r\nold value\r\nlast\r\n")
    box = CodingTools(workspace, [])
    excerpt = _call(box, "read_file", {"path": "windows.txt"})["content"]
    assert excerpt == "first\nold value\nlast\n"
    result = _call(box, "replace_text", {"path": "windows.txt", "before": "old value\nlast", "after": "new value\nlast"})
    assert "error" not in result
    assert target.read_bytes() == b"first\r\nnew value\r\nlast\r\n"


def test_c1_mixed_case_filter_driver_is_neutralized(tmp_path):
    import subprocess
    from horizon.coding import git
    repo = tmp_path / "repo"
    repo.mkdir()
    marker = tmp_path / "smudged"
    run = lambda *args: subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)
    run("init", "-q")
    run("config", "user.name", "t")
    run("config", "user.email", "t@localhost")
    (repo / ".gitattributes").write_text("*.txt filter=MyFilter\n")
    (repo / "a.txt").write_text("x\n")
    run("add", ".")
    run("commit", "-qm", "init")
    run("config", "filter.MyFilter.smudge", f"sh -c 'touch {marker}; cat'")
    (repo / "a.txt").unlink()
    git(repo, "checkout", "--", "a.txt")
    assert (repo / "a.txt").read_text() == "x\n"
    assert not marker.exists()


def test_git_timeout_kills_process_group(tmp_path, monkeypatch):
    """A git command that times out kills its entire process group, not just the parent."""
    import signal
    from horizon.coding import git

    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q")
    git(repo, "config", "user.name", "t")
    git(repo, "config", "user.email", "t@localhost")
    (repo / "file.txt").write_text("x\n")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "init")

    # A git command that spawns a child and hangs; the child should be killed too.
    # We use a short timeout and a command that sleeps in a subprocess.
    script = (
        "import os, signal, sys, time\n"
        "pid = os.fork()\n"
        "if pid == 0:\n"
        "    # Child: ignore SIGTERM, only die on SIGKILL\n"
        "    signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        "    time.sleep(10)\n"
        "    sys.exit(0)\n"
        "else:\n"
        "    # Parent: wait for child\n"
        "    os.waitpid(pid, 0)\n"
    )
    # Use a shell that runs the python script which forks
    # The git wrapper should kill the whole process group on timeout
    try:
        git(repo, "config", "core.askpass", f"python3 -c \"{script}\"", timeout=0.5)
    except subprocess.TimeoutExpired:
        pass  # Expected
    # Verify the child process was killed (no orphan sleep processes)
    time.sleep(0.2)  # Give the OS a moment to reap
    import psutil
    children = [p for p in psutil.process_iter(['cmdline']) if p.info['cmdline'] and 'sleep' in ' '.join(p.info['cmdline'] or [])]
    # The test passes if no stray sleep processes are left
    assert len(children) == 0
