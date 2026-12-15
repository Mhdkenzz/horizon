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
