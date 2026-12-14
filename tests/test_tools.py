import asyncio
import sys

from horizon.tools import MAX_OUTPUT_BYTES, Toolbox


def call(toolbox, name, args):
    return asyncio.run(toolbox.execute(name, args))


def test_file_tools_are_workspace_scoped_and_hide_private_paths(tmp_path):
    root = tmp_path / "workspace"
    root.mkdir()
    (root / "note.txt").write_text("hello", encoding="utf-8")
    (root / ".env").write_text("secret", encoding="utf-8")
    (root / ".horizon").mkdir()
    (root / ".horizon" / "private.txt").write_text("secret", encoding="utf-8")
    outside = tmp_path / "outside.txt"
    outside.write_text("outside", encoding="utf-8")
    (root / "escape").symlink_to(outside)
    (root / "env-alias").symlink_to(root / ".env")
    (root / ".ssh").mkdir()
    (root / ".ssh" / "id_ed25519").write_text("key", encoding="utf-8")
    box = Toolbox(root)

    listing = call(box, "list_files", {})
    names = {entry["name"] for entry in listing["entries"]}
    assert names == {"note.txt"}
    assert listing["entries"][0]["path"] == "note.txt"
    assert call(box, "read_file", {"path": "note.txt"})["content"] == "hello"
    assert "error" in call(box, "read_file", {"path": "../outside.txt"})
    assert "error" in call(box, "read_file", {"path": "escape"})
    assert "error" in call(box, "read_file", {"path": "env-alias"})
    assert "error" in call(box, "read_file", {"path": ".env"})
    assert "error" in call(box, "read_file", {"path": ".ssh/id_ed25519"})
    assert "error" in call(box, "write_file", {"path": ".horizon/x", "content": "no"})
    written = call(box, "write_file", {"path": "nested/new.txt", "content": "new"})
    assert written["bytes_written"] == 3
    assert (root / "nested" / "new.txt").read_text(encoding="utf-8") == "new"


def test_terminal_is_opt_in_and_argv_only(tmp_path):
    disabled = Toolbox(tmp_path)
    assert all(t["function"]["name"] != "run_command" for t in disabled.schemas())
    assert "error" in call(disabled, "run_command", {"argv": ["echo", "no"]})

    enabled = Toolbox(tmp_path, allow_terminal=True)
    assert any(t["function"]["name"] == "run_command" for t in enabled.schemas())
    result = call(enabled, "run_command", {"argv": [sys.executable, "-c", "print('ok')"]})
    assert result["returncode"] == 0
    assert result["stdout"].strip() == "ok"
    assert "error" in call(enabled, "run_command", {"argv": "echo nope"})


def test_command_output_is_bounded(tmp_path):
    box = Toolbox(tmp_path, allow_terminal=True)
    result = call(box, "run_command", {"argv": [sys.executable, "-c", "print('x' * 50000)"]})
    assert result["truncated"] is True
    assert len(result["stdout"].encode()) <= MAX_OUTPUT_BYTES


def test_command_timeout_and_cancellation_clean_up_process_group(tmp_path):
    import horizon.tools as tools_module

    box = Toolbox(tmp_path, allow_terminal=True)
    previous = tools_module.MAX_COMMAND_SECONDS
    tools_module.MAX_COMMAND_SECONDS = 0.15
    try:
        timeout = call(box, "run_command", {"argv": [sys.executable, "-c", "import time; time.sleep(5)"]})
        assert timeout["timed_out"] is True
        closed_output = call(box, "run_command", {"argv": [sys.executable, "-c", "import os,time; os.close(1); os.close(2); time.sleep(5)"]})
        assert closed_output["timed_out"] is True
        descendant = call(box, "run_command", {"argv": [sys.executable, "-c", "import subprocess,sys; subprocess.Popen([sys.executable,'-c','import time; time.sleep(5)'])"]})
        assert descendant["timed_out"] is True

        async def cancel_run():
            task = asyncio.create_task(box.execute("run_command", {"argv": [sys.executable, "-c", "import time; time.sleep(5)"]}))
            await asyncio.sleep(0.05)
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                return
            raise AssertionError("expected cancellation")

        asyncio.run(cancel_run())
    finally:
        tools_module.MAX_COMMAND_SECONDS = previous


def test_coding_browser_tools_are_executable(tmp_path, monkeypatch):
    from horizon.coding import CodingTools

    toolbox = CodingTools(tmp_path, [])
    async def fake_open(url):
        return {"url": url}
    monkeypatch.setattr(toolbox, "_browser_open", fake_open)
    names = {item["function"]["name"] for item in toolbox.schemas()}
    assert "browser_open" in names
    result = asyncio.run(toolbox.execute("browser_open", {"url": "https://example.com"}))
    assert result == {"url": "https://example.com"}


def test_browser_proxy_rejects_private_connect_targets():
    from horizon.tools import _PublicBrowserProxy

    async def check():
        async with _PublicBrowserProxy() as proxy:
            host, port = proxy.url.removeprefix("http://").rsplit(":", 1)
            reader, writer = await asyncio.open_connection(host, int(port))
            writer.write(b"CONNECT 127.0.0.1:443 HTTP/1.1\r\nHost: 127.0.0.1:443\r\n\r\n")
            await writer.drain()
            response = await reader.readline()
            writer.close()
            await writer.wait_closed()
            assert response == b"HTTP/1.1 403 Forbidden\r\n"

    asyncio.run(check())


def test_file_tools_refuse_path_swapped_to_symlink_after_check(tmp_path):
    import pytest
    root = tmp_path / "ws"
    (root / "sub").mkdir(parents=True)
    (root / "sub" / "f.txt").write_text("inside", encoding="utf-8")
    outside = tmp_path / "out"
    outside.mkdir()
    (outside / "f.txt").write_text("secret", encoding="utf-8")
    box = Toolbox(root)
    real_path = box._path

    def swapping(raw, **kwargs):
        resolved = real_path(raw, **kwargs)
        (root / "sub").rename(tmp_path / "sub-moved")
        (root / "sub").symlink_to(outside)
        return resolved
    box._path = swapping
    assert "error" in call(box, "read_file", {"path": "sub/f.txt"})
    assert "error" in call(box, "write_file", {"path": "sub/f.txt", "content": "pwn"})
    assert (outside / "f.txt").read_text(encoding="utf-8") == "secret"
    assert list(outside.iterdir()) == [outside / "f.txt"]


def test_file_tools_refuse_protected_state_paths(tmp_path):
    state = tmp_path / "state"
    state.mkdir()
    db = state / "dev-v1.sqlite3"
    db.write_text("db", encoding="utf-8")
    (state / "other.txt").write_text("ok", encoding="utf-8")
    box = Toolbox(state, protected=[db, state / "dev-v1.sqlite3-wal"])
    assert "error" in call(box, "read_file", {"path": "dev-v1.sqlite3"})
    assert "error" in call(box, "write_file", {"path": "dev-v1.sqlite3", "content": "x"})
    assert "error" in call(box, "write_file", {"path": "dev-v1.sqlite3-wal", "content": "x"})
    assert db.read_text(encoding="utf-8") == "db"
    assert call(box, "read_file", {"path": "other.txt"})["content"] == "ok"


def test_workspace_overlapping_state_directory_is_rejected(tmp_path):
    import pytest
    from horizon.api import create_app
    with pytest.raises(ValueError, match="must not contain"):
        create_app(db_path=tmp_path / "state" / "dev-v1.sqlite3", workspace=tmp_path / "state")
    with pytest.raises(ValueError, match="must not contain"):
        create_app(db_path=tmp_path / "state" / "dev-v1.sqlite3", workspace=tmp_path)


def test_launchers_resolve_from_trusted_dirs_not_path(tmp_path, monkeypatch):
    import os
    from horizon.tools import trusted_executable
    fake = tmp_path / "bwrap"
    fake.write_text("#!/bin/sh\n")
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path))
    found = trusted_executable("bwrap")
    assert found is None or (os.path.isabs(found) and not found.startswith(str(tmp_path)))
    monkeypatch.setenv("HORIZON_BWRAP_PATH", str(fake))
    assert trusted_executable("bwrap") == str(fake)
    monkeypatch.setenv("HORIZON_BWRAP_PATH", "bwrap")
    assert trusted_executable("bwrap") is None
