import asyncio
from pathlib import Path

import pytest

from horizon.coding import CodingTools, sandbox_profile
from test_ade import bubblewrap  # noqa: F401  (fixture)


@pytest.fixture
def outside_tmp():
    """Mounts may not live under /tmp, so mount fixtures go in a private folder under the cache dir."""
    import shutil
    import tempfile
    base = Path.home() / ".cache"
    base.mkdir(exist_ok=True)
    folder = Path(tempfile.mkdtemp(prefix="horizon-test-", dir=base))
    yield folder
    shutil.rmtree(folder, ignore_errors=True)


def verify(workspace, command, sandbox):
    return asyncio.run(CodingTools(workspace, command, 30, sandbox=sandbox).execute("run_verification", {"criteria": []}))


def test_profile_validation_rejects_private_and_broad_mounts(tmp_path, outside_tmp):
    assert sandbox_profile(None) == {}
    assert sandbox_profile({"workspace": "read_only"}) == {}
    assert sandbox_profile({"workspace": "scratch", "mounts": [str(outside_tmp)], "memory_mb": 512}) == {
        "workspace": "scratch", "mounts": [str(outside_tmp.resolve())], "memory_mb": 512}
    with pytest.raises(ValueError, match="private"):
        sandbox_profile({"mounts": [str(tmp_path)]})  # Temporary directories can hold host sockets.
    home = Path.home()
    for bad in ({"workspace": "rw"}, {"mounts": "/opt"}, {"mounts": ["relative"]}, {"mounts": ["/"]},
                {"mounts": [str(home)]}, {"mounts": ["/usr/lib"]}, {"mounts": [str(tmp_path / "missing")]},
                {"memory_mb": 1}, {"cpu_seconds": True}, {"network": True}, {"mounts": ["/proc"]}):
        with pytest.raises(ValueError):
            sandbox_profile(bad)
    secret = outside_tmp / ".env.d"
    secret.mkdir()
    with pytest.raises(ValueError, match="private"):
        sandbox_profile({"mounts": [str(secret)]})
    data = outside_tmp / "srv" / "state"
    data.mkdir(parents=True)
    with pytest.raises(ValueError, match="private"):
        sandbox_profile({"mounts": [str(data / ".")]}, private_roots=(data,))
    # A parent of private data would expose it too.
    with pytest.raises(ValueError, match="private"):
        sandbox_profile({"mounts": [str(outside_tmp / "srv")]}, private_roots=(data,))
    nested = outside_tmp / "cache"
    (nested / "pkg").mkdir(parents=True)
    (nested / "pkg" / ".env").write_text("TOKEN=x")
    with pytest.raises(ValueError, match="private data"):
        sandbox_profile({"mounts": [str(nested)]})


def test_mounts_containing_sockets_are_refused(outside_tmp):
    import socket
    folder = outside_tmp / "sock"
    folder.mkdir()
    server = socket.socket(socket.AF_UNIX)
    try:
        server.bind(str(folder / "agent.sock"))
        with pytest.raises(ValueError, match="socket"):
            sandbox_profile({"mounts": [str(folder)]})
    finally:
        server.close()


def test_read_only_workspace_rejects_build_output(tmp_path, bubblewrap):  # noqa: F811
    result = verify(tmp_path, ["/usr/bin/sh", "-c", "mkdir build && echo ok > build/out"], {})
    assert result["returncode"] != 0 and not (tmp_path / "build").exists()


def test_scratch_workspace_allows_build_output_without_touching_the_worktree(tmp_path, bubblewrap):  # noqa: F811
    (tmp_path / "src.txt").write_text("source")
    result = verify(tmp_path, ["/usr/bin/sh", "-c", "mkdir build && cat src.txt > build/out && cat build/out"],
                    {"workspace": "scratch"})
    assert result["returncode"] == 0 and result["stdout"].strip() == "source", result
    assert not (tmp_path / "build").exists() and result["sandbox"] == {"workspace": "scratch"}


@pytest.mark.parametrize("profile", [{}, {"workspace": "scratch"}])
def test_coding_check_keeps_sandbox_protections_when_chat_code_is_off(tmp_path, monkeypatch, bubblewrap, profile):  # noqa: F811
    import os
    monkeypatch.setenv("HORIZON_ALLOW_RUN_CODE", "0")
    captured = {}
    run_command = CodingTools._run_command

    async def capture(self, argv, **kwargs):
        captured["argv"] = argv
        captured.update(kwargs)
        return {"returncode": 0, "stdout": "ok\n", "stderr": "", "timed_out": False}

    monkeypatch.setattr(CodingTools, "_run_command", capture)
    tools = CodingTools(tmp_path, ["true"], sandbox=profile)
    result = asyncio.run(tools.execute("run_verification", {"criteria": []}))
    argv = captured["argv"]
    assert result["returncode"] == 0
    assert "--unshare-all" in argv and "--seccomp" in argv
    if os.path.exists("/proc/keys"):
        assert ("--ro-bind", "/dev/null", "/proc/keys") == tuple(
            argv[argv.index("/dev/null") - 1:argv.index("/dev/null") + 2])
    assert captured["pass_fds"] and "stdin" not in captured

    process_args = {}

    class Stream:
        async def read(self, _):
            return b""

    class Process:
        returncode = 0
        stdout = stderr = Stream()

        async def communicate(self):
            return b"", b""

        async def wait(self):
            return 0

    async def launch(*args, **kwargs):
        process_args.update(kwargs)
        return Process()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", launch)
    asyncio.run(run_command(tools, ["true"], timeout=1))
    assert process_args["stdin"] == asyncio.subprocess.DEVNULL


def test_coding_scratch_copy_skips_protected_directories_and_keeps_ordinary_hardlinks(tmp_path, bubblewrap):  # noqa: F811
    import os
    protected = tmp_path / "repo" / "cache"
    protected.mkdir(parents=True)
    workspace = protected / "task"
    workspace.mkdir()
    (workspace / "secret.txt").write_text("hidden")
    (workspace / "one.txt").write_text("ordinary hardlink")
    os.link(workspace / "one.txt", workspace / "two.txt")
    # The workspace may sit below a protected ancestor, while a protected directory inside it is omitted.
    cache_data = workspace / "cache-data"
    (cache_data / "one" / "two").mkdir(parents=True)
    (cache_data / "one" / "two" / "secret.txt").write_text("nested hidden")
    tools = CodingTools(workspace, [], sandbox={"workspace": "scratch"}, private_roots=(protected, cache_data))
    assert asyncio.run(tools.execute("read_file", {"path": "secret.txt"}))["content"] == "hidden"
    assert "error" in asyncio.run(tools.execute("read_file", {"path": "cache-data/one/two/secret.txt"}))
    result = asyncio.run(tools._sandboxed(
        ["/usr/bin/python3", "-c", "from pathlib import Path; print(Path('secret.txt').exists(), "
         "Path('cache-data/one/two/secret.txt').exists(), Path('one.txt').read_text(), "
         "Path('two.txt').read_text())"], 30))
    assert result["returncode"] == 0 and result["stdout"] == "True False ordinary hardlink ordinary hardlink\n", result


def test_scratch_copy_clears_subdirectories_when_protected_directory_is_swapped_in(tmp_path, monkeypatch,
                                                                                   bubblewrap):  # noqa: F811
    import horizon.coding as coding
    workspace = tmp_path / "work"
    ordinary = workspace / "ordinary"
    protected = tmp_path / "protected"
    ordinary.mkdir(parents=True)
    (protected / "nested").mkdir(parents=True)
    (protected / "nested" / "secret.txt").write_text("protected content")
    tools = CodingTools(workspace, [], sandbox={"workspace": "scratch"}, private_roots=(protected,))
    fwalk = coding.os.fwalk

    def swapping_walk(*args, **kwargs):
        walk = fwalk(*args, **kwargs)
        yield next(walk)
        ordinary.rename(workspace / "ordinary-old")
        protected.rename(workspace / "ordinary")
        yield from walk

    monkeypatch.setattr(coding.os, "fwalk", swapping_walk)
    result = asyncio.run(tools._sandboxed(
        ["/usr/bin/python3", "-c", "from pathlib import Path; print(Path('ordinary/nested/secret.txt').exists())"], 30))
    assert result["returncode"] == 0 and result["stdout"] == "False\n", result


def test_mounts_are_visible_read_only(tmp_path, outside_tmp, bubblewrap):  # noqa: F811
    deps = outside_tmp / "deps"
    deps.mkdir()
    (deps / "lib.txt").write_text("dependency")
    work = tmp_path / "work"
    work.mkdir()
    profile = sandbox_profile({"mounts": [str(deps)]})
    path = profile["mounts"][0]
    readable = verify(work, ["/usr/bin/cat", f"{path}/lib.txt"], profile)
    assert readable["returncode"] == 0 and readable["stdout"] == "dependency"
    writable = verify(work, ["/usr/bin/sh", "-c", f"echo x > {path}/new.txt"], profile)
    assert writable["returncode"] != 0 and not (deps / "new.txt").exists()
    hidden = verify(work, ["/usr/bin/cat", f"{path}/lib.txt"], {})
    assert hidden["returncode"] != 0
    # A mount replaced after approval is refused at launch.
    (deps / "lib.txt").unlink()
    deps.rmdir()
    deps.symlink_to(work)
    swapped = verify(work, ["/usr/bin/touch", "/workspace/ran"], profile)
    assert swapped.get("error") and "returncode" not in swapped and not (work / "ran").exists()


def test_file_size_limit_stops_oversized_output(tmp_path, bubblewrap):  # noqa: F811
    result = verify(tmp_path, ["/usr/bin/sh", "-c", "head -c 3000000 /dev/zero > /tmp/big; ls -l /tmp/big"],
                    {"workspace": "scratch", "file_mb": 1})
    assert result["command_completed"], result  # The check itself ran; bubblewrap did not fail to start.
    assert " 1048576 " in result["stdout"], result


def test_limits_are_clamped_to_the_hard_ceiling():
    import resource
    from horizon.tools import _limited
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    argv = _limited(["/usr/bin/true"], {"open_files": 65536})
    expected = 65536 if hard == resource.RLIM_INFINITY else min(65536, hard)
    assert f"--nofile={expected}" in argv and argv[-1] == "/usr/bin/true"


def test_scratch_copy_skips_special_files_and_keeps_links(tmp_path):
    import os
    from horizon.coding import _scratch_copy
    source, target = tmp_path / "src", tmp_path / "dst"
    (source / "pkg").mkdir(parents=True)
    target.mkdir()
    (source / "pkg" / "a.py").write_text("x")
    (source / "link").symlink_to("pkg/a.py")
    os.mkfifo(source / "pipe")
    (source / ".git").write_text("gitdir: elsewhere")
    _scratch_copy(source, target)
    assert (target / "pkg" / "a.py").read_text() == "x" and os.readlink(target / "link") == "pkg/a.py"
    assert not (target / "pipe").exists() and not (target / ".git").exists()


def test_sandbox_changes_verification_identity_but_not_legacy_ids():
    from horizon.runtime import Runtime
    plain = Runtime._verification_identity("repo", ["true"])
    assert plain == Runtime._verification_identity("repo", ["true"], {})
    assert plain != Runtime._verification_identity("repo", ["true"], {"workspace": "scratch"})


def test_horizon_eval_data_is_masked_only_when_packaged_under_usr(monkeypatch, tmp_path, bubblewrap):  # noqa: F811
    import horizon.coding as coding
    from horizon.coding import _horizon_package_data_mask

    assert _horizon_package_data_mask("/usr/local/lib/python3.11/site-packages/horizon") == \
        "/usr/local/lib/python3.11/site-packages/horizon/evals"
    assert _horizon_package_data_mask("/opt/horizon") is None
    assert _horizon_package_data_mask("/opt/horizon", ("/usr", "/opt")) == "/opt/horizon/evals"
    monkeypatch.setattr(coding, "__file__", "/usr/lib/python3.11/site-packages/horizon/coding.py")
    commands = []

    async def capture(self, argv, **kwargs):
        commands.extend(argv)
        return {"returncode": 0, "stdout": "", "stderr": "", "timed_out": False}

    monkeypatch.setattr(coding.CodingTools, "_run_command", capture)
    asyncio.run(coding.CodingTools(tmp_path, ["true"]).execute("run_verification", {"criteria": []}))
    assert any(arg == "--tmpfs" and commands[index + 1] ==
               "/usr/lib/python3.11/site-packages/horizon/evals"
               for index, arg in enumerate(commands[:-1]))


def test_sandbox_only_for_coding_runs(tmp_path):
    from fastapi.testclient import TestClient
    from test_ade import ScriptedProvider, application, text
    with TestClient(application(tmp_path, ScriptedProvider(lambda *_: text())), base_url="http://127.0.0.1") as client:
        thread = client.post("/api/conversations", json={}).json()["conversation"]["id"]
        response = client.post(f"/api/conversations/{thread}/runs", json={
            "content": "Do it.", "sandbox": {"workspace": "scratch"}})
        assert response.status_code in (409, 422) and "coding" in response.text


@pytest.mark.parametrize("name", [".docker", ".kube", "credentials", ".git", "keys.pem"])
def test_a_mount_named_like_private_data_is_refused(outside_tmp, name):
    folder = outside_tmp / "srv" / "build" / name
    folder.mkdir(parents=True)
    (folder / "config.json").write_text("{}")
    with pytest.raises(ValueError, match="private data"):
        sandbox_profile({"mounts": [str(folder)]})
    with pytest.raises(ValueError, match="private data"):
        sandbox_profile({"mounts": [str(folder / ".." / name)]})
