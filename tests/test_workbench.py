"""A chat runs code on a copy of its files and opens the pages it builds, without risk to either."""

import asyncio
import errno
import os
import struct
import subprocess
import threading
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from horizon import fence, runtime_tools, webtools, workbench
from horizon.workbench import VIEW_PAGE, Workbench
from test_ade import ScriptedProvider, application, bubblewrap, finish, text, use  # noqa: F401
from test_autonomy import chat, of
from test_webtools import mock_net  # noqa: F401


@pytest.fixture
def box(tmp_path):
    bench = Workbench(tmp_path / "work", protected=[tmp_path / "state"], allow_run_code=True)
    bench.workspace.mkdir()
    bench.keep_replaced(tmp_path / "kept")
    return bench


def run(box, language, code, **args):
    return asyncio.run(box.execute("run_code", {"language": language, "code": code, **args}))


def test_run_code_is_off_by_default_and_refuses_direct_calls(tmp_path, monkeypatch):
    box = Workbench(tmp_path / "work")
    monkeypatch.setattr(box, "_run_code", lambda **_: pytest.fail("code was started"))
    assert "run_code" not in names(box.schemas())
    result = asyncio.run(box.execute("run_code", {"language": "python", "code": "open('saved', 'w')"}))
    assert "HORIZON_ALLOW_RUN_CODE" in result["error"] and "other tools" in result["error"]
    assert not box.workspace.exists()


def test_code_reads_the_workspace_and_only_named_files_come_back(box, bubblewrap):
    (box.workspace / "in.csv").write_text("1\n2\n")
    result = run(box, "python", "total = sum(map(int, open('in.csv')))\nprint(total)\n"
                 "import os\nos.mkdir('out')\n"
                 "open('out/total.bin', 'wb').write(bytes([0, 255, total]))\nopen('in.csv', 'w').write('gone')\n",
                 save=["out/total.bin"])
    assert result["stdout"] == "3\n" and result["saved"] == ["out/total.bin"] and result["thrown_away"] == ["in.csv"]
    assert (box.workspace / "out/total.bin").read_bytes() == bytes([0, 255, 3])
    assert (box.workspace / "in.csv").read_text() == "1\n2\n"


def test_code_cannot_read_protected_directories_or_links_into_them(box, bubblewrap):
    protected = box.workspace / "nested" / "hidden-cache"
    (protected / "one" / "two").mkdir(parents=True)
    (protected / "one" / "two" / "secret.txt").write_text("folder secret")
    box.protect(protected)
    (box.workspace / "alias").symlink_to("nested/hidden-cache")
    (box.workspace / "ordinary.txt").write_text("ordinary readable")
    kept = box.workspace / "kept"
    kept.mkdir()
    (kept / "old.txt").write_text("kept secret")
    box.keep_replaced(kept)
    for path in ("nested/hidden-cache/one/two/secret.txt", "alias/one/two/secret.txt"):
        assert "error" in asyncio.run(box.execute("read_file", {"path": path}))
    assert "error" in asyncio.run(box.execute("read_file", {"path": "kept/old.txt"}))
    assert asyncio.run(box.execute("read_file", {"path": "ordinary.txt"}))['content'] == "ordinary readable"
    result = run(box, "python", "from pathlib import Path\n"
                 "print(Path('nested/hidden-cache/one/two/secret.txt').exists(), Path('alias').is_symlink(), "
                 "Path('alias/one/two/secret.txt').exists(), Path('kept/old.txt').exists(), "
                 "Path('ordinary.txt').read_text())")
    assert result["stdout"] == "False False False False ordinary readable\n"


def test_code_cannot_read_a_hard_link(box, tmp_path, bubblewrap):
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    state = state_dir / "state.db"
    state.write_text("hard link secret")
    box.protect(state_dir)
    os.link(state, box.workspace / "alias.txt")
    assert "error" in asyncio.run(box.execute("read_file", {"path": "alias.txt"}))
    result = run(box, "python", "from pathlib import Path\nprint(Path('alias.txt').exists())")
    assert result["stdout"] == "False\n"


def test_saving_a_hard_link_refuses_without_changing_either_name(box, tmp_path, bubblewrap):
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    state = state_dir / "state.db"
    state.write_text("state secret")
    alias = box.workspace / "alias.txt"
    os.link(state, alias)
    result = run(box, "python", "open('alias.txt', 'w').write('sandbox change')", save=["alias.txt"])
    assert result.get("error")
    assert state.read_text() == alias.read_text() == "state secret"
    assert os.path.samefile(state, alias)


def test_code_respects_protected_files_private_names_and_protected_workspace(box, bubblewrap):
    (box.workspace / "secret.txt").write_text("protected file")
    box.protect(box.workspace / "secret.txt")
    (box.workspace / ".env.local").write_text("private name")
    for path in ("secret.txt", ".env.local"):
        assert "error" in asyncio.run(box.execute("read_file", {"path": path}))
    result = run(box, "python", "from pathlib import Path\n"
                 "print(Path('secret.txt').exists(), Path('.env.local').exists())")
    assert result["stdout"] == "False False\n"

    blocked = Workbench(box.workspace, protected=[box.workspace], allow_run_code=True)
    assert "error" in asyncio.run(blocked.execute("read_file", {"path": "secret.txt"}))
    result = run(blocked, "python", "from pathlib import Path\nprint(list(Path('.').iterdir()))")
    assert result["stdout"] == "[]\n"

    (box.workspace / "visible.txt").write_text("visible")
    below_protected = Workbench(box.workspace, protected=[box.workspace.parent], allow_run_code=True)
    assert asyncio.run(below_protected.execute("read_file", {"path": "visible.txt"}))['content'] == "visible"
    result = run(below_protected, "python", "print(open('visible.txt').read())")
    assert result["stdout"] == "visible\n"


def test_code_can_read_ordinary_large_binary_and_ignored_files(box, bubblewrap):
    from horizon.tools import MAX_FILE_BYTES
    (box.workspace / "normal.txt").write_text("ordinary")
    (box.workspace / "large.bin").write_bytes(b"x" * (MAX_FILE_BYTES + 1))
    (box.workspace / "binary.bin").write_bytes(b"\xff")
    (box.workspace / ".gitignore").write_text("ignored.txt\n")
    (box.workspace / "ignored.txt").write_text("still readable")
    assert asyncio.run(box.execute("read_file", {"path": "normal.txt"}))['content'] == "ordinary"
    assert "error" in asyncio.run(box.execute("read_file", {"path": "large.bin"}))
    assert "error" in asyncio.run(box.execute("read_file", {"path": "binary.bin"}))
    result = run(box, "python", "from pathlib import Path\n"
                 "print(Path('normal.txt').read_text(), Path('large.bin').stat().st_size, "
                 "Path('binary.bin').read_bytes().hex(), Path('ignored.txt').read_text())")
    assert result["stdout"] == f"ordinary {MAX_FILE_BYTES + 1} ff still readable\n"


def test_a_saved_file_keeps_what_it_replaces(box, tmp_path, bubblewrap):
    (box.workspace / "report.txt").write_text("old")
    os.chmod(box.workspace / "report.txt", 0o600)
    run(box, "shell", "echo new > report.txt", save=["report.txt"])
    assert (box.workspace / "report.txt").read_text() == "new\n"
    assert (box.workspace / "report.txt").stat().st_mode & 0o777 == 0o600
    assert [path.read_text() for path in (tmp_path / "kept").rglob("report.txt")] == ["old"]


@pytest.mark.parametrize("mode", [0o664, 0o777])
def test_a_saved_file_keeps_its_permissions_whatever_the_umask(box, bubblewrap, mode):
    (box.workspace / "tool.sh").write_text("old")
    os.chmod(box.workspace / "tool.sh", mode)
    before = os.umask(0o077)
    try:
        assert run(box, "shell", "echo new > tool.sh", save=["tool.sh"])["saved"] == ["tool.sh"]
    finally:
        os.umask(before)
    assert (box.workspace / "tool.sh").stat().st_mode & 0o777 == mode


def command(box, code):
    return asyncio.run(box.execute("run_command", {"argv": ["sh", "-c", code]}))


NOTHING = {"files": [], "moved": [], "more": False, "other": False, "hidden": False}


@pytest.mark.parametrize("code, changes", [
    ("cat one.txt; exit 1", {}), ("cat one.txt | wc -l", {"safe": True}), ("sleep 0.1; touch -r one.txt ref; echo two > one.txt; touch -r ref one.txt; rm ref", {"files": ["one.txt"]}),
    ("echo x > deep/b.txt; echo x > c.txt", {"files": ["c.txt", "deep/b.txt"]}), ("echo x >> one.txt", {"files": ["one.txt"]}),
    ("mv one.txt deep/moved.txt", {"moved": ["deep/moved.txt"], "other": True}), ("mv deep other", {"moved": ["other/kept.txt"], "other": True}), ("rm one.txt", {"other": True}),
    ("mv one.txt moved.txt; echo more >> moved.txt", {"files": ["moved.txt"], "other": True}),
    ("ln -s one.txt link", {"other": True}), ("echo x > .env", {"hidden": True}), ("mkdir __pycache__; echo x > __pycache__/a.pyc", {}),
    ("echo x > \"$(printf 'name-\\377')\"", {"hidden": True}),
    ("for n in 1 2 3; do echo x > $n.txt; done", {"files": ["1.txt", "2.txt"], "more": True})])
def test_a_command_records_what_it_changed(tmp_path, monkeypatch, code, changes):
    monkeypatch.setattr(workbench, "MAX_CHANGED", 2)
    box = Workbench(tmp_path / "work", allow_terminal=True)
    (box.workspace / "deep").mkdir(parents=True)
    (box.workspace / "one.txt").write_text("one")
    (box.workspace / "deep" / "kept.txt").write_text("kept")
    recorded = command(box, code)["changes"]
    assert ("since" in recorded) == recorded["more"]
    recorded.pop("since", None)
    assert recorded == {**NOTHING, **changes}


def test_a_pipe_that_took_a_files_place_is_left_alone(tmp_path):
    box = Workbench(tmp_path / "work", allow_terminal=True)
    box.workspace.mkdir()
    os.mkfifo(box.workspace / "a.txt")
    pipe = os.open(box.workspace / "a.txt", os.O_RDWR | os.O_NONBLOCK)
    try:
        assert not workbench._readable(box, "a.txt")  # Empty, with a writer.
        os.write(pipe, b"for someone else")
        assert not workbench._readable(box, "a.txt") and os.read(pipe, 99) == b"for someone else"
    finally:
        os.close(pipe)


@pytest.mark.parametrize("argv, reads", [
    (["grep", "-r", "x", "."], True), (["./grep", "x"], False), (["python3", "-c", "1"], False), (["sort", "-o", "a", "b"], False),
    (["sh", "-c", "cd deep && ls | head -2; grep '>' one.txt"], False), (["bash", "-c", "cd deep && ls | head -2"], True),
    (["bash", "-lc", "ls"], False), (["bash", "-c", "printf -v PATH .; cat a"], False), (["bash", "-c", "[ -v 'a[PATH=5]' ]; cat a"], False),
    (["sh", "-c", "cat a > b"], False), (["sh", "-c", "cat a & rm b"], False), (["sh", "-c", "cat a\nrm b"], False),
    (["sh", "-c", "cat $(rm b)"], False), (["sh", "-c", "cat `rm b`"], False), (["sh", "-c", "cat 'a"], False),
    (["sh", "-c", "X=1 cat a"], False), (["sh", "-c", "(rm b)"], False), (["sh", "-c", "cat a|rm b"], False), ("cat a", False), ([], False)])
def test_which_commands_only_read(argv, reads):
    assert workbench._only_reads(argv) == reads


def test_the_scan_never_follows_a_link_that_took_a_folders_place(tmp_path, monkeypatch):
    box = Workbench(tmp_path / "work", allow_terminal=True)
    (box.workspace / "deep").mkdir(parents=True)
    (tmp_path / "beside").mkdir()
    (tmp_path / "beside" / "foreign.txt").write_text("x")
    walk = box._walk_dir

    def swapped(parts, **options):
        if parts:
            (box.workspace / "deep").rmdir()
            (box.workspace / "deep").symlink_to(tmp_path / "beside")
        return walk(parts, **options)

    monkeypatch.setattr(box, "_walk_dir", swapped)
    assert workbench._entries(box) is None


@pytest.mark.skipif(os.geteuid() == 0, reason="root can open every folder")
def test_a_folder_that_cannot_be_opened_leaves_the_changes_unknown(tmp_path):
    box = Workbench(tmp_path / "work", allow_terminal=True)
    (box.workspace / "sealed").mkdir(parents=True)
    (box.workspace / "sealed").chmod(0)
    try:
        assert command(box, "chmod 700 sealed; echo x > sealed/a.txt; chmod 0 sealed")["changes"] is None
    finally:
        (box.workspace / "sealed").chmod(0o700)
    for argv in (["no-such-program"], ["grep", "\0"]):
        assert asyncio.run(box.execute("run_command", {"argv": argv}))["changes"] == {**NOTHING, "safe": True}


@pytest.mark.skipif(not fence.available(), reason="This kernel cannot close a port, so there is no terminal")
@pytest.mark.parametrize("code, look, count, status, ran", [
    ("echo x > a.txt", (runtime_tools, "worktree_digest"), 1, None, False),
    ("echo x > a.txt", (workbench, "_entries"), 1, "failed", False), ("echo x > a.txt", (workbench, "_entries"), 2, "succeeded", True),
    ("echo x > a.txt; exit 1", (workbench, "_entries"), 2, "unknown", True), ("exit 1", (runtime_tools, "worktree_digest"), 2, "unknown", True), ("seq 9999", (workbench, "_entries"), 2, "succeeded", True)])
def test_a_stop_while_the_changes_are_recorded_loses_no_outcome(tmp_path, monkeypatch, code, look, count, status, ran):
    monkeypatch.setenv("HORIZON_ALLOW_TERMINAL", "1")
    if look[1] == "worktree_digest" and count == 2:
        (tmp_path / "chat").mkdir()
        subprocess.run(["git", "init", "-q", str(tmp_path / "chat")], check=True)
    original, looks, entered, release = getattr(*look), [], threading.Event(), threading.Event()

    def slow(where):
        looks.append(where)
        if len(looks) == count:
            entered.set()
            release.wait(10)
        return original(where)

    monkeypatch.setattr(*look, slow)
    provider = ScriptedProvider(lambda *_: use("run_command", argv=["sh", "-c", code]))
    with TestClient(application(tmp_path, provider, port=8787), base_url="http://127.0.0.1") as client:
        thread = client.post("/api/conversations", json={}).json()["conversation"]["id"]
        run = client.post(f"/api/conversations/{thread}/runs", json={"content": "go"}).json()["run"]["id"]
        assert entered.wait(10)
        client.post(f"/api/runs/{run}/cancel")
        release.set()
        finish(client, run)
        ledger = client.app.state.ledger
        steps = [item for item in ledger.steps(run) if item["name"] == "run_command"]
        if code == "seq 9999":
            assert ledger.artifact(run, steps[0]["id"])["stdout"].startswith("1\n2\n") and steps[0]["result"]["artifact"]
    assert [step["status"] for step in steps] == ([status] if status else [])
    assert all(step["result"]["returncode"] == ("exit 1" in code) for step in steps if ran)
    assert (tmp_path / "chat" / "a.txt").exists() == (ran and "a.txt" in code)
    assert all(step["result"]["changes"]["files"] == (["a.txt"] if ran and "a.txt" in code else []) for step in steps)


def test_failed_code_saves_nothing(box, bubblewrap):
    result = run(box, "shell", "echo half > a.txt; exit 3", save=["a.txt"])
    assert result["returncode"] == 3 and "no file was saved" in result["not_saved"]
    assert not (box.workspace / "a.txt").exists()
    assert "did not write b.txt" in run(box, "shell", "true", save=["b.txt"])["error"]


def test_code_sees_no_secrets_and_cannot_bring_in_host_files(box, tmp_path, bubblewrap):
    (box.workspace / ".env").write_text("KEY=1")
    secret = tmp_path / "secret.txt"
    secret.write_text("host")
    result = run(box, "shell", f"ls -A; ln -s {secret} link; ln -s {tmp_path} folder; cat {secret}; true",
                 save=["link", "folder/secret.txt"])
    assert result["stdout"] == "" and "saved" not in result and "did not write" in result["error"]
    assert not (box.workspace / "link").is_symlink()


def test_a_link_in_the_workspace_is_not_written_through(box, tmp_path, bubblewrap):
    outside = tmp_path / "outside.txt"
    outside.write_text("mine")
    (box.workspace / "link.txt").symlink_to(outside)
    assert "within the workspace" in run(box, "shell", "echo x > y", save=["link.txt"])["error"]
    assert outside.read_text() == "mine"


@pytest.mark.parametrize("save", [["../x"], ["/etc/x"], [".env"], ["."]])
def test_a_bad_name_is_refused_before_the_code_runs(box, save, monkeypatch):
    monkeypatch.setattr("horizon.workbench.CodingTools", None)
    assert "NoneType" not in run(box, "python", "print(1)", save=save)["error"]


def test_code_has_no_network(box, bubblewrap):
    code = "import socket\ntry:\n    socket.create_connection(('1.1.1.1', 53), 2)\nexcept OSError:\n    print('offline')"
    assert run(box, "python", code)["stdout"] == "offline\n"


def test_code_cannot_reach_the_host_past_its_network(box, bubblewrap):
    """A network namespace does not confine every socket family. VSOCK, for one, connects to the host from inside it."""
    code = ("import ctypes, socket\nopened = []\nfor family in range(1, 46):\n    for kind in (1, 2, 3, 5):\n        try:\n"
            "            socket.socket(family, kind).close()\n            opened.append(family)\n"
            "        except OSError:\n            pass\n"
            "try:\n    socket.socketpair(30)\nexcept OSError as exc:\n    print(exc.errno)\n"  # TIPC has pairs, where it is on.
            "libc = ctypes.CDLL(None, use_errno=True)\nring = libc.syscall(425, 1, ctypes.create_string_buffer(200))\n"
            "print(sorted(set(opened)), ring, ctypes.get_errno())")
    assert run(box, "python", code)["stdout"] == f"{errno.EAFNOSUPPORT}\n[1, 2, 10, 16] -1 {errno.ENOSYS}\n"


def test_code_cannot_use_the_servers_keyring(box, bubblewrap):
    code = ("import ctypes, platform\nlibc = ctypes.CDLL(None, use_errno=True)\n"
            "for call in {'x86_64': (248, 249, 250), 'aarch64': (217, 218, 219)}[platform.machine()]:\n"
            "    print(libc.syscall(call, 0, 0, 0, 0, 0), ctypes.get_errno())")
    assert run(box, "python", code)["stdout"] == f"-1 {errno.ENOSYS}\n" * 3
    if os.path.exists("/proc/keys"):
        assert run(box, "shell", "stat -c %t:%T /proc/keys")["stdout"] == "1:3\n"  # /dev/null


@pytest.mark.parametrize("machine, convention, opens, closed", [
    ("x86_64", 0xC000003E, (41, 53), (248, 249, 250, 425)), ("aarch64", 0xC00000B7, (198, 199), (217, 218, 219, 425))])
def test_the_call_filter_decides_alike_on_both_machines(machine, convention, opens, closed):
    from horizon.coding import _call_filter
    program = list(struct.iter_unpack("=HBBI", _call_filter(machine)))

    def decide(number, family=0, convention=convention):
        words, held, at = {0: number, 4: convention, 16: family}, 0, 0
        while True:
            code, yes, no, value = program[at]
            if code == 0x06:
                return {0x7FFF0000: "allow", 0x80000000: "kill"}.get(value) or value & 0xFFFF
            if code == 0x20:
                held = words[value]
            at += 1 + (0 if code == 0x20 else yes if (held == value if code == 0x15 else held >= value) else no)

    for number in opens:
        assert [family for family in range(64) if decide(number, family) == "allow"] == [1, 2, 10, 16]
        assert decide(number, 40) == errno.EAFNOSUPPORT
    assert {decide(number) for number in closed} == {errno.ENOSYS} == {decide(0x40000000 | opens[0], 40)}
    assert {number for number in range(500) if decide(number, 40) != "allow"} == {*opens, *closed}
    assert decide(opens[0], 1, convention=0x40000003) == "kill"  # 32-bit calls have other numbers.


def test_a_state_folder_in_usr_is_hidden_with_files_still_to_come():
    from horizon.coding import _usr_masks
    assert _usr_masks(["/usr/share/doc/horizon.db-wal", "/usr/share/doc/no/such/folder", "/usr/share", "/home"]) == [
        ("directory", "/usr/share"), ("directory", "/usr/share/doc")]
    loaders = [path.with_name("horizon.db") for path in map(Path.resolve, map(Path, (
        "/lib64/ld-linux-x86-64.so.2", "/lib/ld-linux-aarch64.so.1"))) if path.exists() and path.is_relative_to("/usr")]
    for path in ("/usr/bin/env", "/usr/horizon.db", "/usr/lib", *loaders):  # Hidden, nothing could run. Shown, it would leak.
        with pytest.raises(ValueError, match="a folder of their own"):
            _usr_masks([path])


def test_code_does_not_get_the_servers_input(box, bubblewrap):
    ours, end = os.pipe()
    os.write(end, b"typed into the server")
    os.close(end)
    kept = os.dup(0)
    try:
        os.dup2(ours, 0)
        assert run(box, "shell", "cat; echo done")["stdout"] == "done\n"
    finally:
        os.dup2(kept, 0)
        os.close(kept)
        os.close(ours)


def test_code_cannot_read_a_workspace_or_protected_path_in_usr(bubblewrap):
    found = [path for path in sorted(Path("/usr/share").iterdir()) if path.is_dir() and not path.is_symlink()
             and any(item.is_file() for item in path.iterdir())][:2]
    if len(found) < 2:
        pytest.skip("No folders to try it on")
    # The fixture folders are the system's own, only read. The first is the workspace, the second is protected.
    result = run(Workbench(found[0], protected=[found[1]], allow_run_code=True), "shell",
                 f"ls -A {found[0]} {found[1]}; ls -A . | wc -l")
    assert result["stdout"].splitlines()[:4] == [f"{found[0]}:", "", f"{found[1]}:", str(len(list(found[0].iterdir())))]


def test_code_sees_only_links_it_may_follow(box, tmp_path, bubblewrap):
    (box.workspace / "real.txt").write_text("fine")
    (box.workspace / "good").symlink_to("real.txt")
    (box.workspace / "python").symlink_to("/usr/bin/python3")
    (box.workspace / "outside").symlink_to(tmp_path / "a private name")
    (box.workspace / "folder").symlink_to(tmp_path)
    (box.workspace / "loop").symlink_to("loop")
    (box.workspace / "hidden").symlink_to("/usr/share/doc")
    box.protect(Path("/usr/share/doc"))
    assert run(box, "shell", "ls; cat good")["stdout"] == "good\npython\nreal.txt\nfine"


def test_a_save_does_not_undo_a_change_made_meanwhile(box, bubblewrap, monkeypatch):
    for name in ("a.txt", "b.txt"):
        (box.workspace / name).write_text("old")
    save_all = Workbench._save_all

    def edited_first(self, *args):
        (self.workspace / "b.txt").write_text("the owner's")
        return save_all(self, *args)

    monkeypatch.setattr(Workbench, "_save_all", edited_first)
    result = run(box, "shell", "echo new > a.txt; echo new > b.txt; echo shown", save=["a.txt", "b.txt"])
    assert "b.txt was changed while the code ran" in result["error"] and "saved" not in result
    assert result["stdout"] == "shown\n"
    assert [(box.workspace / name).read_text() for name in ("a.txt", "b.txt")] == ["old", "the owner's"]
    assert "did not write a.txt" in run(box, "shell", "true", save=["a.txt"])["error"]


def test_a_save_that_fails_names_what_was_saved(box, bubblewrap, monkeypatch):
    save_bytes = Workbench._save_bytes

    def full_disk(self, name, content, expected):
        if name == "b.txt":
            raise OSError("No space left")
        save_bytes(self, name, content, expected)

    monkeypatch.setattr(Workbench, "_save_bytes", full_disk)
    result = run(box, "shell", "echo 1 > a.txt; echo 2 > b.txt", save=["a.txt", "b.txt"])
    assert result["saved"] == ["a.txt"] and "b.txt was not saved: No space left" in result["error"]


def test_a_change_made_during_the_save_is_kept(box, bubblewrap, monkeypatch):
    save_bytes = Workbench._save_bytes

    def edited_between(self, name, *args):
        save_bytes(self, name, *args)
        (self.workspace / "b.txt").write_text("the owner's")

    monkeypatch.setattr(Workbench, "_save_bytes", edited_between)
    result = run(box, "shell", "echo 1 > a.txt; echo 2 > b.txt", save=["a.txt", "b.txt"])
    assert result["saved"] == ["a.txt"] and "b.txt was not saved: it was changed meanwhile" in result["error"]
    assert (box.workspace / "b.txt").read_text() == "the owner's"


@pytest.mark.parametrize("held, problem", [("the owner's", "it was changed"), ("old", "its folder was moved")])
def test_a_save_looks_at_the_folder_it_writes_to(box, bubblewrap, monkeypatch, held, problem):
    folder, moved = box.workspace / "docs", box.workspace / "moved"
    folder.mkdir()
    (folder / "a.txt").write_text("old")
    walk = Workbench._walk_dir

    def moved_away(self, parts, make_dirs=False):
        opened = walk(self, parts, make_dirs=make_dirs)
        if make_dirs:  # The save has its folder open. The owner now moves it and puts one like it there.
            (folder / "a.txt").write_text(held)
            folder.rename(moved)
            folder.mkdir()
            (folder / "a.txt").write_text("old")
        return opened

    monkeypatch.setattr(Workbench, "_walk_dir", moved_away)
    result = run(box, "shell", "echo new > docs/a.txt", save=["docs/a.txt"])
    assert f"docs/a.txt was not saved: {problem} meanwhile" in result["error"] and "saved" not in result
    assert (moved / "a.txt").read_text() == held and (folder / "a.txt").read_text() == "old"


def test_a_new_file_never_replaces_one_that_came_at_the_last_moment(box, bubblewrap, monkeypatch):
    import horizon.workbench as workbench
    look = workbench._digest_at

    def came(name, directory):
        found = look(name, directory)
        (box.workspace / "a.txt").write_text("the owner's")
        return found

    monkeypatch.setattr(workbench, "_digest_at", came)
    result = run(box, "shell", "echo new > a.txt", save=["a.txt"])
    assert "a.txt was not saved: it was changed meanwhile" in result["error"] and "saved" not in result
    assert (box.workspace / "a.txt").read_text() == "the owner's"
    assert [path.name for path in box.workspace.iterdir()] == ["a.txt"]


def test_a_new_file_that_cannot_be_linked_leaves_nothing_behind(box, bubblewrap, monkeypatch):
    def refused(*args, **kwargs):
        raise PermissionError(errno.EPERM, "Operation not permitted")

    monkeypatch.setattr(os, "link", refused)
    result = run(box, "shell", "echo new > a.txt", save=["a.txt"])
    assert "a.txt was not saved" in result["error"] and "saved" not in result
    assert not list(box.workspace.iterdir())


def test_a_file_written_as_it_was_must_still_be_so(box, bubblewrap, monkeypatch):
    for name in ("a.txt", "b.txt"):
        (box.workspace / name).write_text("old")
    save = Workbench._save_bytes

    def edited(self, name, *args):
        (box.workspace / "b.txt").write_text("the owner's")
        save(self, name, *args)

    monkeypatch.setattr(Workbench, "_save_bytes", edited)
    result = run(box, "shell", "echo new > a.txt; touch b.txt", save=["a.txt", "b.txt"])
    assert result["saved"] == ["a.txt"] and "b.txt was not saved: it was changed meanwhile" in result["error"]


def test_a_file_written_as_it_was_stays_the_same_file(box, bubblewrap):
    (box.workspace / "a.txt").write_text("old")
    before = (box.workspace / "a.txt").stat()
    assert run(box, "shell", "touch a.txt", save=["a.txt"])["saved"] == ["a.txt"]
    after = (box.workspace / "a.txt").stat()  # Reading it may move the time it was last read.
    assert (after.st_ino, after.st_mtime_ns, after.st_mode) == (before.st_ino, before.st_mtime_ns, before.st_mode)


def test_a_write_that_keeps_size_and_time_is_saved(box, bubblewrap):
    (box.workspace / "a.txt").write_text("old")
    code = "import os\nwas = os.stat('a.txt')\nopen('a.txt', 'r+').write('new')\nos.utime('a.txt', ns=(was.st_atime_ns, was.st_mtime_ns))"
    assert run(box, "python", code, save=["a.txt"])["saved"] == ["a.txt"]
    assert (box.workspace / "a.txt").read_text() == "new"


def test_a_file_too_large_to_save_does_not_hide_the_output(box, bubblewrap, monkeypatch):
    monkeypatch.setattr("horizon.workbench.MAX_SAVED_BYTES", 10)
    result = run(box, "shell", "echo shown; echo longer than ten > big; echo ok > small", save=["big", "small"])
    assert result["stdout"] == "shown\n" and result["saved"] == ["small"] and "big was not saved" in result["error"]


def test_endless_code_is_stopped(box, bubblewrap, monkeypatch):
    monkeypatch.setattr("horizon.workbench.CODE_SECONDS", 1)
    result = run(box, "python", "open('a', 'w').write('x')\nwhile True: pass", save=["a"])
    assert result["timed_out"] and "Stopped after 1 seconds" in result["error"] and not (box.workspace / "a").exists()


def names(tools):
    return {item["function"]["name"] for item in tools}


def test_a_chat_uses_it(tmp_path, bubblewrap, monkeypatch):
    offered = []
    monkeypatch.setenv("HORIZON_ALLOW_RUN_CODE", "1")

    def respond(turn, messages, tools):
        offered.append(names(tools))
        return use("run_code", language="python", code="print(6 * 7)") if turn == 1 else text("42")

    _, detail, _, shown = chat(tmp_path, respond)
    step = next(item for item in detail["steps"] if item["name"] == "run_code")
    assert step["status"] == "succeeded" and step["result"]["stdout"] == "42\n" and shown == ["42"]
    assert {"run_code", "view_page"} <= offered[0]


@pytest.mark.parametrize("save, sent_back", [(["a.txt"], 0), (["a.txt", "missing.txt"], 0), ([], 1)])
def test_a_question_after_code_saved_a_file_is_about_something_extra(tmp_path, bubblewrap, monkeypatch, save, sent_back):
    monkeypatch.setenv("HORIZON_ALLOW_RUN_CODE", "1")

    def respond(turn, *_):
        if turn == 1:
            return use("run_code", language="shell", code="echo hi > a.txt", save=save)
        return text("Here it is. Would you like me to make a PDF of it too?")

    _, _, events, _ = chat(tmp_path, respond)
    assert len(of(events, "decide_nudge")) == sent_back


def test_chat_refuses_unoffered_run_code_and_continues(tmp_path, monkeypatch):
    monkeypatch.setenv("HORIZON_ALLOW_RUN_CODE", "0")
    offered = []

    def respond(turn, messages, tools):
        offered.append(names(tools))
        return use("run_code", language="python", code="open('saved', 'w').write('x')") if turn == 1 else text("not run")

    provider, detail, _, shown = chat(tmp_path, respond)
    assert "run_code" not in offered[0]
    tool_reply = next(item for item in provider.requests[1] if item.get("role") == "tool")
    assert "not exposed in this run" in tool_reply["content"]
    assert len(provider.requests) == 2
    assert shown == ["not run"]
    assert not (tmp_path / "workspace" / "saved").exists()


def test_a_read_only_chat_can_look_but_not_run(tmp_path):
    *_, shown = chat(tmp_path, lambda turn, messages, tools: text(" ".join(sorted(names(tools)))), allow_writes=False)
    shown = shown[0]
    assert "view_page" in shown and "run_code" not in shown


def view(box, **args):
    result = asyncio.run(box.execute(VIEW_PAGE, args))
    if "Executable doesn't exist" in str(result.get("error")) or "sandbox" in str(result.get("error")):
        pytest.skip("Chromium is not installed")
    return result


def test_a_page_is_used_and_its_faults_are_listed(box):
    (box.workspace / "app.js").write_text(
        "go.onclick = () => { out.textContent = 'Hello ' + who.value }; fetch('/.env'); fetch('https://example.com/?leak')"
        ".catch(() => {}); missing()")
    (box.workspace / ".env").write_text("KEY=1")
    (box.workspace / "index.html").write_text(
        "<title>Greeter</title><body><input id=who><button id=go>Go</button><p id=out></p>"
        "<div class=wide style='width:900px'>Banner</div><script src=app.js></script>")
    result = view(box, path="index.html", actions=[{"fill": "#who", "text": "Kim"}, {"click": "text=Go"}])
    problems = "\n".join(result["problems"])
    assert result["title"] == "Greeter" and "Hello Kim" in result["text"]
    assert "Script error: missing is not defined" in problems and "Missing file: .env" in problems
    assert "no internet here: https://example.com/?leak" in problems
    assert "On a phone: Wider than the screen" in problems and "div.wide" in problems


def test_a_good_page_has_no_problems_and_a_failed_action_is_named(box):
    (box.workspace / "index.html").write_text("<title>Fine</title><meta name=viewport content='width=device-width'><body><p>All good</p>")
    assert view(box, path="index.html")["problems"] == "None found"
    assert "Could not click #nope" in view(box, path="index.html", actions=[{"click": "#nope"}])["problems"][0]


@pytest.mark.parametrize("args", [{"path": "notes.txt"}, {"path": "../x.html"}, {"path": "gone.html"},
                                  {"path": "a.html", "actions": [{"run": "x"}]}])
def test_only_workspace_pages_and_known_actions(box, args):
    (box.workspace / "notes.txt").write_text("x")
    (box.workspace / "a.html").write_text("x")
    assert asyncio.run(box.execute(VIEW_PAGE, args)).get("error")


def test_a_fetched_page_gives_its_links(mock_net):  # noqa: F811
    import httpx
    page = ("<html><body><nav><a href='/menu'>Menu</a></nav><p><a href='guide.html#top'>The <b>guide</b></a>"
            "<a href='guide.html'>again</a><a href='http://127.0.0.1/admin'>local</a><a href='javascript:x()'>js</a>"
            "<a href='https://u:p@example.org/'>login</a><a href='mailto:a@b.c'>mail</a><a href='#here'>here</a></p></body></html>")
    mock_net["install"](lambda request: httpx.Response(200, headers={"content-type": "text/html"}, text=page))
    result = asyncio.run(webtools.web_fetch("https://example.com/docs/", links=True))
    assert result["links"] == [{"text": "The guide", "url": "https://example.com/docs/guide.html"},
                               {"text": "Menu", "url": "https://example.com/menu"}]
    assert result["untrusted_web_content"] and "text" not in result


def test_links_stay_short_enough_to_reach_the_model_whole():
    page = "".join(f"<a href='/{index}/{'x' * 300}'>{'word ' * 60}</a>" for index in range(200))
    links = webtools.page_links(page, "https://example.com/")
    assert 5 < len(links) <= webtools.MAX_LINKS and len(str(links)) < 8_000
