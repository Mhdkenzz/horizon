"""Regressions for the bugs Hermes found in its second round, in the file and web tools."""

import errno
import gzip
import stat
from pathlib import Path

import httpx
import pytest

from horizon import tools, webtools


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
