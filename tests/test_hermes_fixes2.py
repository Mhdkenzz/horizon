"""Regressions for the bugs Hermes found in its second round, in the file and web tools, Codex and the providers."""

import asyncio
import errno
import gzip
import json
import stat
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from horizon import tools, webtools
from horizon.codex import Codex, _rpc_error
from horizon.providers import Provider, ProviderError


@pytest.fixture
def box(tmp_path):
    box = tools.Toolbox(tmp_path / "workspace")
    box.keep_replaced(tmp_path / "kept")
    box.workspace.mkdir()
    return box


@pytest.mark.parametrize("mode", [0o600, 0o700], ids=["private-file", "owner-only-script"])
async def test_restore_keeps_the_old_file_permissions_without_exposing_the_copy(box, mode):
    original = box.workspace / "nested" / "notes.txt"
    original.parent.mkdir()
    original.write_text("old notes")
    original.chmod(mode)
    deleted = await box.execute("delete_file", {"path": "nested/notes.txt"})
    assert stat.S_IMODE(Path(deleted["previous_version"]).stat().st_mode) == 0o600

    result = await box.execute("restore_file", {"path": "nested/notes.txt"})

    assert result.get("restored") == "nested/notes.txt", result
    assert original.read_text() == "old notes"
    assert stat.S_IMODE(original.stat().st_mode) == mode


async def test_move_without_hard_links_does_not_replace_a_file_that_just_appeared(box, monkeypatch):
    source, target = box.workspace / "draft.txt", box.workspace / "final.txt"
    source.write_text("draft")

    def unsupported(*args, **kwargs):
        target.write_text("another editor's file")
        raise PermissionError(errno.EPERM, "Hard links are unavailable")

    monkeypatch.setattr(tools.os, "link", unsupported)
    result = await box.execute("move_file", {"path": source.name, "to": target.name})

    assert "already exists" in result.get("error", ""), result
    assert source.read_text() == "draft"
    assert target.read_text() == "another editor's file"


@pytest.mark.parametrize("to", ["archive/draft.txt", "archive/"], ids=["file", "directory"])
async def test_move_treats_a_dangling_destination_symlink_as_taken(box, to):
    archive = box.workspace / "archive"
    archive.mkdir()
    source = box.workspace / "draft.txt"
    source.write_text("draft")
    link = archive / source.name
    link.symlink_to("missing.txt")

    result = await box.execute("move_file", {"path": source.name, "to": to})

    assert "archive/draft.txt already exists" in result.get("error", ""), result
    assert source.read_text() == "draft"
    assert link.is_symlink() and not link.exists()


class _WireBody(httpx.AsyncByteStream):
    def __init__(self, *chunks):
        self.chunks = chunks

    async def __aiter__(self):
        for chunk in self.chunks:
            yield chunk


FIRST, SECOND = gzip.compress(b"First line.\n"), gzip.compress(b"Second line.\n")


@pytest.mark.parametrize(("chunks", "text"), [
    ((FIRST + SECOND,), "First line.\nSecond line.\n"),
    ((FIRST, SECOND[:1], SECOND[1:]), "First line.\nSecond line.\n"),
    ((FIRST + b"\0\0", b"\0" + SECOND), "First line.\nSecond line.\n"),
    ((FIRST + b"stray bytes", b"and more"), "First line.\n"),
], ids=["same-chunk", "split-chunks", "zero-padding", "stray-bytes"])
async def test_web_fetch_reads_all_gzip_members(chunks, text, monkeypatch):
    def respond(request):
        return httpx.Response(200, headers={"Content-Encoding": "gzip", "Content-Type": "text/plain"},
                              stream=_WireBody(*chunks))

    monkeypatch.setattr(webtools, "_client", lambda: httpx.AsyncClient(transport=httpx.MockTransport(respond)))
    result = await webtools.web_fetch("https://example.com/notes")

    assert result["text"] == text
    assert result["truncated"] is False


async def test_gzip_members_share_one_decoded_byte_limit(monkeypatch):
    wire = gzip.compress(b"a" * 80) + gzip.compress(b"b" * 80)
    monkeypatch.setattr(webtools, "MAX_DOWNLOAD_BYTES", 100)
    assert len(wire) < webtools.MAX_DOWNLOAD_BYTES
    response = httpx.Response(200, headers={"Content-Encoding": "gzip"}, stream=_WireBody(wire))

    body, capped = await webtools._read_capped(response)

    assert capped and body == b"a" * 80 + b"b" * 20


@pytest.mark.parametrize("bad_arguments", ["[]", "null", '"a.py"', "[" * 100_000, '{"a": ' + "1" * 5_000 + "}"],
                         ids=["list", "null", "text", "deep", "long-number"])
async def test_ollama_can_continue_after_rejecting_non_object_tool_arguments(bad_arguments):
    async def answer(request):
        messages = json.loads(request.content)["messages"]
        assert messages[1]["tool_calls"][0]["function"]["arguments"] == {}
        assert messages[2]["content"] == '{"error": "Invalid tool arguments"}'
        return httpx.Response(200, text='{"message":{"content":"I will correct the call."},"done":true}\n')

    provider = Provider("ollama", env={}, transport=httpx.MockTransport(answer))
    reply = await provider.complete([
        {"role": "user", "content": "Read a.py"},
        {"role": "assistant", "tool_calls": [
            {"id": "call_1", "function": {"name": "read_file", "arguments": bad_arguments}},
        ]},
        {"role": "tool", "tool_call_id": "call_1", "name": "read_file",
         "content": '{"error": "Invalid tool arguments"}'},
    ])
    assert reply["content"] == "I will correct the call."


@pytest.mark.parametrize(("code", "previously_connected", "connection"), [
    (-32603, False, "unavailable"), (-32603, True, "connected"), (-32600, True, "upgrade_required"),
], ids=["passing-fault", "passing-fault-after-success", "request-refused"])
async def test_only_a_refused_request_marks_the_codex_cli_as_too_old(monkeypatch, code, previously_connected, connection):
    class Server:
        async def request(self, method, params):
            if method == "account/read":
                return {"account": {"type": "chatgpt"}}
            assert method == "thread/start"
            error = _rpc_error({"message": "Could not start the thread"})
            error.rpc_code = code
            raise error

    @asynccontextmanager
    async def app_server():
        yield Server(), "."

    codex = Codex({})
    if previously_connected:
        codex._save_status(codex._profile(connected=True))
    monkeypatch.setattr(codex, "executable", lambda: "codex-stub")
    monkeypatch.setattr(codex, "app_server", app_server)

    assert (await codex.describe(refresh=True))["connection"] == connection


async def test_openai_retries_shorter_output_after_http_400_with_an_unreadable_body():
    class BrokenBody(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b"error"
            raise httpx.ReadError("connection lost while reading the error body")

    limits = []

    async def answer(request):
        limits.append(json.loads(request.content)["max_tokens"])
        if len(limits) == 1:
            return httpx.Response(400, stream=BrokenBody())
        return httpx.Response(200, json={"choices": [{"message": {"content": "Done."}}]})

    provider = Provider("openai", model="test", env={"OPENAI_COMPATIBLE_ENDPOINT": "http://model.invalid/v1"},
                        transport=httpx.MockTransport(answer))
    assert (await provider.complete([]))["content"] == "Done."
    assert limits == [4096, 1024]


async def test_failed_codex_sign_in_check_does_not_close_a_new_shared_server(monkeypatch):
    checking = asyncio.Event()
    finish_check = asyncio.Event()

    class Server:
        closed = False

        async def request(self, method, params):
            assert method == "account/read"
            if self is expired:
                checking.set()
                await finish_check.wait()
                return {"account": None}
            return {"account": {"type": "chatgpt"}}

        async def close(self):
            self.closed = True

    expired, signed_in = Server(), Server()
    servers = iter((expired, signed_in))

    async def spawn():
        return next(servers), SimpleNamespace(cleanup=lambda: None)

    codex = Codex({})
    monkeypatch.setattr(codex, "_spawn", spawn)
    async with asyncio.timeout(1):
        async with asyncio.TaskGroup() as tasks:
            async def fail_sign_in():
                with pytest.raises(ProviderError, match="Connect your ChatGPT account"):
                    await codex.complete([], None, "model", 1)

            tasks.create_task(fail_sign_in())
            await checking.wait()
            replacement = tasks.create_task(codex._shared())
            await asyncio.sleep(0)  # The replacement now waits for the first startup to unlock.
            finish_check.set()
    try:
        assert replacement.result() is signed_in
        assert expired.closed and not signed_in.closed and codex._server is signed_in
    finally:
        await codex.close()


async def test_ollama_profile_sends_trimmed_keep_alive_duration(tmp_path):
    profile = tmp_path / "profiles.json"
    profile.write_text(json.dumps([{"provider": "ollama", "keep_alive": " 30m "}]), encoding="utf-8")

    async def answer(request):
        if json.loads(request.content)["keep_alive"] != "30m":
            return httpx.Response(400, json={"error": "invalid duration"})
        return httpx.Response(200, json={"message": {"content": "Done."}, "done": True})

    provider = Provider("ollama", env={"HORIZON_MODEL_PROFILES": str(profile)}, transport=httpx.MockTransport(answer))
    assert (await provider.complete([]))["content"] == "Done."
