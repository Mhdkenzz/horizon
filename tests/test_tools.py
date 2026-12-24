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


def test_absolute_paths_inside_the_workspace_work_and_others_are_refused(tmp_path):
    root = tmp_path / "workspace"
    (root / "pkg").mkdir(parents=True)
    (root / "pkg" / "note.txt").write_text("hello", encoding="utf-8")
    (root / ".env").write_text("secret", encoding="utf-8")
    outside = tmp_path / "outside.txt"
    outside.write_text("outside", encoding="utf-8")
    sibling = tmp_path / "workspace-other"
    sibling.mkdir()
    (sibling / "note.txt").write_text("other", encoding="utf-8")
    (root / "escape").symlink_to(outside)
    box = Toolbox(root)

    assert call(box, "list_files", {"path": str(root)})["entries"][0]["path"] == "pkg"
    read = call(box, "read_file", {"path": str(root / "pkg" / "note.txt")})
    assert read["path"] == "pkg/note.txt" and read["content"] == "hello"
    assert call(box, "search_code", {"query": "hello", "path": str(root / "pkg")})["matches"][0]["path"] == "pkg/note.txt"
    assert call(box, "write_file", {"path": str(root / "new.txt"), "content": "new"})["path"] == "new.txt"
    assert (root / "new.txt").read_text(encoding="utf-8") == "new"
    for path in ("/", str(tmp_path), str(outside), str(sibling / "note.txt"), f"{root}/../outside.txt",
                 f"{root}/pkg/../../outside.txt", str(root / "escape"), str(root / ".env")):
        assert "error" in call(box, "read_file", {"path": path}), path
        assert "error" in call(box, "write_file", {"path": path, "content": "no"}), path
    assert outside.read_text(encoding="utf-8") == "outside"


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


def test_command_output_keeps_the_tail_of_long_stderr(tmp_path):
    box = Toolbox(tmp_path, allow_terminal=True)
    result = call(box, "run_command", {"argv": [sys.executable, "-c", "import sys; sys.stderr.write('x' * 25000 + 'stderr-end')"]})
    assert result["truncated"] is True and "stderr-end" in result["stderr_tail"]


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


def test_browser_proxy_forwards_plain_http_requests_and_responses(monkeypatch):
    import horizon.tools as tools_module
    from horizon.tools import _PublicBrowserProxy

    async def check():
        received = {}

        async def upstream(reader, writer):
            received["request"] = await reader.readline()
            headers = []
            while True:
                line = await reader.readline()
                if line in (b"\r\n", b"\n", b""):
                    break
                headers.append(line)
            received["headers"] = headers
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok")
            await writer.drain()
            writer.close()
            await writer.wait_closed()

        upstream_server = await asyncio.start_server(upstream, "127.0.0.1", 0)
        upstream_port = upstream_server.sockets[0].getsockname()[1]

        async def open_public(_host, _port):
            return await asyncio.open_connection("127.0.0.1", upstream_port)

        monkeypatch.setattr(tools_module, "_open_public_connection", open_public)
        async with _PublicBrowserProxy() as proxy:
            host, port = proxy.url.removeprefix("http://").rsplit(":", 1)
            reader, writer = await asyncio.open_connection(host, int(port))
            writer.write(b"GET http://example.com/path?q=1 HTTP/1.1\r\n"
                         b"Host: example.com\r\nProxy-Connection: keep-alive\r\n"
                         b"Connection: keep-alive\r\nX-Test: yes\r\n\r\n")
            await writer.drain()
            response = await reader.read()
            writer.close()
            await writer.wait_closed()
        upstream_server.close()
        await upstream_server.wait_closed()

        assert received["request"] == b"GET /path?q=1 HTTP/1.1\r\n"
        assert b"X-Test: yes\r\n" in received["headers"]
        assert not any(line.lower().startswith(b"proxy-connection:") for line in received["headers"])
        assert response.startswith(b"HTTP/1.1 200 OK\r\n") and response.endswith(b"ok")

    asyncio.run(check())


def test_file_tools_refuse_path_swapped_to_symlink_after_check(tmp_path):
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


def test_hard_link_to_protected_state_is_not_readable(tmp_path):
    import os
    state = tmp_path / "state"
    state.mkdir()
    db = state / "dev-v1.sqlite3"
    db.write_text("db secret", encoding="utf-8")
    workspace = tmp_path / "work"
    workspace.mkdir()
    os.link(db, workspace / "innocent.txt")
    (workspace / "plain.txt").write_text("ok", encoding="utf-8")
    box = Toolbox(workspace, protected=[db])
    assert "error" in call(box, "read_file", {"path": "innocent.txt"})
    assert "error" in call(box, "search_code", {"query": "secret", "path": "."}) or \
        not call(box, "search_code", {"query": "secret", "path": "."})["matches"]
    assert call(box, "read_file", {"path": "plain.txt"})["content"] == "ok"
    # Even with no protected list passed, a multiply linked file is refused.
    assert "error" in call(Toolbox(workspace), "read_file", {"path": "innocent.txt"})


def test_apply_patch_refuses_hard_links_symlinks_and_protected_inodes(tmp_path, repo):
    import os
    import subprocess
    from horizon.coding import CodingTools
    from test_ade import PATCH

    outside = tmp_path / "outside.py"
    outside.write_text("def add(a, b):\n    return a - b\n")
    box = CodingTools(repo, [])
    (repo / "calc.py").unlink()
    os.link(outside, repo / "calc.py")
    result = asyncio.run(box.execute("apply_patch", {"patch": PATCH}))
    assert "error" in result and outside.read_text() == "def add(a, b):\n    return a - b\n"

    (repo / "calc.py").unlink()
    (repo / "calc.py").symlink_to(outside)
    result = asyncio.run(box.execute("apply_patch", {"patch": PATCH}))
    assert "error" in result and outside.read_text() == "def add(a, b):\n    return a - b\n"

    (repo / "calc.py").unlink()
    subprocess.check_call(["git", "-C", str(repo), "checkout", "-q", "calc.py"])
    guarded = CodingTools(repo, [])
    guarded.protected = (repo / "calc.py",)
    assert "error" in asyncio.run(guarded.execute("apply_patch", {"patch": PATCH}))
    assert "return a - b" in (repo / "calc.py").read_text()
    assert "applied" in asyncio.run(box.execute("apply_patch", {"patch": PATCH}))


def test_patch_naming_an_absolute_path_never_touches_the_live_file(tmp_path, repo):
    import os
    from horizon.coding import CodingTools
    live = repo / "calc.py"
    before = live.read_text()
    os.utime(live, ns=(1_000_000_000, 1_000_000_000))
    # "b/" followed by an absolute path makes git report the absolute path as the patch target.
    patch = f"--- a/{live}\n+++ b/{live}\n@@ -1,2 +1,2 @@\n def add(a, b):\n-    return a - b\n+    return a + b\n"
    result = asyncio.run(CodingTools(repo, []).execute("apply_patch", {"patch": patch}))
    assert "error" in result
    assert live.read_text() == before and live.stat().st_mtime_ns == 1_000_000_000


def test_browser_open_loads_plain_http_page_end_to_end(tmp_path, monkeypatch):
    """Real Chromium through the pinning proxy: an http:// page must load (Dec 17 review, High)."""
    import pytest
    pytest.importorskip("playwright.async_api")
    import horizon.tools as tools_module

    async def check():
        async def upstream(reader, writer):
            await reader.readuntil(b"\r\n\r\n")
            body = b"<html><head><title>Plain HTTP</title></head><body>hello over http</body></html>"
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/html\r\nContent-Length: "
                         + str(len(body)).encode() + b"\r\nConnection: close\r\n\r\n" + body)
            await writer.drain()
            writer.close()

        server = await asyncio.start_server(upstream, "127.0.0.1", 0)
        upstream_port = server.sockets[0].getsockname()[1]

        async def open_public(host, port):
            if port != 80:  # refuse any HTTPS upgrade attempt so only plain HTTP can succeed
                raise OSError("no https in this test")
            return await asyncio.open_connection("127.0.0.1", upstream_port)

        async def allow(_url):
            return None

        monkeypatch.setattr(tools_module, "_open_public_connection", open_public)
        monkeypatch.setattr(tools_module, "_validate_public_url", allow)
        try:
            return await Toolbox(tmp_path)._browser_open("http://example.com/")
        finally:
            server.close()
            await server.wait_closed()

    try:
        result = asyncio.run(check())
    except RuntimeError as exc:
        if "sandbox" in str(exc) or "Executable doesn't exist" in str(exc):
            pytest.skip(f"Chromium unavailable here: {exc}")
        raise
    assert "error" not in result, result
    assert result["url"] == "http://example.com/"
    assert result["title"] == "Plain HTTP"
    assert "hello over http" in result["text"]
