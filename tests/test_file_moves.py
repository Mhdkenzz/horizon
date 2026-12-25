"""Renaming, moving and deleting workspace files from a chat."""
import asyncio
import os
from pathlib import Path

import pytest

from horizon.coding import CodingTools
from horizon.ledger import MUTATING_TOOLS
from horizon.runtime_tools import ToolDispatch
from horizon.tools import Toolbox


@pytest.fixture
def box(tmp_path):
    (tmp_path / "ws").mkdir()
    tools = Toolbox(tmp_path / "ws")
    tools.keep_replaced(tmp_path / "kept")
    return tools


def call(box, name, **arguments):
    return asyncio.run(box.execute(name, arguments))


def names(box):
    return {item["function"]["name"] for item in box.schemas()}


def test_rename_move_and_delete(box):
    (box.workspace / "trip.txt").write_text("Japan")
    (box.workspace / "old").mkdir()
    moved = call(box, "move_file", path="trip.txt", to="japan-trip.txt")
    assert (moved["moved"], moved["path"]) == ("trip.txt", "japan-trip.txt")
    assert not (box.workspace / "trip.txt").exists() and (box.workspace / "japan-trip.txt").read_text() == "Japan"
    assert call(box, "move_file", path=str(box.workspace / "japan-trip.txt"), to="old")["path"] == "old/japan-trip.txt"
    assert call(box, "move_file", path="old/japan-trip.txt", to="new/folder/")["path"] == "new/folder/japan-trip.txt"
    gone = call(box, "delete_file", path="new/folder/japan-trip.txt")
    assert not (box.workspace / "new/folder/japan-trip.txt").exists()
    assert Path(gone["previous_version"]).read_text() == "Japan"


def test_a_move_never_replaces_a_file(box):
    for name in ("a.txt", "b.txt"):
        (box.workspace / name).write_text(name)
    assert "already exists" in call(box, "move_file", path="a.txt", to="b.txt")["error"]
    assert "already has that name" in call(box, "move_file", path="a.txt", to="./a.txt")["error"]
    assert {path.name: path.read_text() for path in box.workspace.iterdir()} == {"a.txt": "a.txt", "b.txt": "b.txt"}


@pytest.mark.parametrize("path, to", [("a.txt", "../out.txt"), ("a.txt", ".git/config"), (".env", "env.txt"), ("a.txt", ""),
                                      ("folder", "other"), ("link.txt", "c.txt"), ("missing.txt", "c.txt"), ("a.txt", None)])
def test_places_that_stay_out_of_reach(box, tmp_path, path, to):
    (box.workspace / "a.txt").write_text("a")
    (box.workspace / ".env").write_text("KEY=1")
    (box.workspace / "folder").mkdir()
    os.symlink("a.txt", box.workspace / "link.txt")
    before = sorted(str(item) for item in tmp_path.rglob("*"))
    assert "error" in call(box, "move_file", path=path, to=to)
    if path != "a.txt":
        assert "error" in call(box, "delete_file", path=path)
    assert sorted(str(item) for item in tmp_path.rglob("*")) == before


def test_only_offered_where_a_copy_is_kept(box, tmp_path):
    assert {"move_file", "delete_file", "restore_file"} <= names(box) and {"move_file", "delete_file"} <= MUTATING_TOOLS
    (box.workspace / "a.txt").write_text("a")
    bare = Toolbox(box.workspace)
    assert not {"move_file", "delete_file", "restore_file"} & names(bare)
    assert "error" in call(bare, "delete_file", path="a.txt")
    coding = CodingTools(box.workspace, None)
    coding.keep_replaced(tmp_path / "kept")
    assert not {"move_file", "delete_file", "restore_file"} & names(coding)
    assert "apply_patch" in call(coding, "delete_file", path="a.txt")["error"]
    assert (box.workspace / "a.txt").exists()


def test_recovery_sees_whether_the_edit_still_stands(box):
    (box.workspace / "a.txt").write_text("a")
    digests = call(box, "move_file", path="a.txt", to="b.txt")["digests"]
    assert ToolDispatch._files_match(digests, box)
    (box.workspace / "a.txt").write_text("again")
    assert not ToolDispatch._files_match(digests, box)
    assert ToolDispatch._mutating_targets("move_file", {"path": "a.txt", "to": "b.txt"}) == {"a.txt", "b.txt"}


def test_a_deleted_or_overwritten_file_comes_back(box, tmp_path):
    (box.workspace / "notes").mkdir()
    (box.workspace / "notes/a.bin").write_bytes(b"\xff\x00one")
    call(box, "delete_file", path="notes/a.bin")
    back = call(box, "restore_file", path="notes/a.bin")
    assert back["restored"] == "notes/a.bin" and (box.workspace / "notes/a.bin").read_bytes() == b"\xff\x00one"
    assert ToolDispatch._files_match(back["digests"], box)
    assert "No earlier version" in call(box, "restore_file", path="notes/a.bin")["error"]
    call(box, "write_file", path="notes/a.bin", content="two")
    call(box, "restore_file", path="notes/a.bin")
    assert (box.workspace / "notes/a.bin").read_bytes() == b"\xff\x00one"
    call(box, "restore_file", path="notes/a.bin")  # And what the restore replaced was kept too.
    assert (box.workspace / "notes/a.bin").read_text() == "two"
    # Copies of another workspace are kept in the same place, and stay out of reach.
    (tmp_path / "other").mkdir()
    other = Toolbox(tmp_path / "other")
    other.keep_replaced(box.replaced)
    assert "No earlier version" in call(other, "restore_file", path="notes/a.bin")["error"]
    assert "error" in call(box, "restore_file", path="../other/x") and "error" in call(box, "restore_file", path="notes")
