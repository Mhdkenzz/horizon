"""apply_patch accepts the patch format Codex models write, and Git diffs with miscounted line numbers."""
import asyncio
import os
import subprocess

import pytest

from horizon.coding import CodingTools
from horizon.runtime import Runtime

CODE = "class A:\n    def run(self):\n        x = 1\n        return x\n\n\nclass B:\n    def run(self):\n        x = 1\n        return x\n"


@pytest.fixture
def box(tmp_path):
    root = tmp_path / "work"
    root.mkdir()
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    (root / "a.py").write_text(CODE)
    (root / "note.txt").write_text("one\ntwo\nthree\n")
    return CodingTools(root, [])


def patch(box, *lines):
    return asyncio.run(box.execute("apply_patch", {"patch": "\n".join(("*** Begin Patch", *lines, "*** End Patch"))}))


def read(box, name):
    return (box.workspace / name).read_bytes().decode()


def test_update_add_and_delete_in_one_patch(box):
    result = patch(box, "*** Update File: a.py", "@@ class B:", "     def run(self):", "-        x = 1", "+        x = 2",
                   "         return x", "*** Add File: new/b.py", "+B = 1", "+", "*** Delete File: note.txt")
    assert result["applied"] and result["paths"] == ["a.py", "new/b.py", "note.txt"]
    assert list(result["digests"]) == result["paths"] and result["digests"]["note.txt"] is None
    assert read(box, "a.py") == CODE[:CODE.index("class B")] + CODE[CODE.index("class B"):].replace("x = 1", "x = 2")
    assert read(box, "new/b.py") == "B = 1\n\n"
    assert not (box.workspace / "note.txt").exists()


def test_delete_then_add_replaces_a_file_in_one_patch_or_two(box):
    assert patch(box, "*** Delete File: note.txt", "*** Add File: note.txt", "+new")["applied"]
    assert read(box, "note.txt") == "new\n"
    assert patch(box, "*** Delete File: note.txt")["applied"]
    assert patch(box, "*** Add File: note.txt", "+again")["applied"]
    assert read(box, "note.txt") == "again\n"


def test_move_keeps_the_mode(box):
    (box.workspace / "note.txt").chmod(0o755)
    result = patch(box, "*** Update File: note.txt", "*** Move to: docs/note.txt", "@@", "-two", "+2")
    assert result["applied"] and read(box, "docs/note.txt") == "one\n2\nthree\n"
    assert not (box.workspace / "note.txt").exists()
    assert os.stat(box.workspace / "docs/note.txt").st_mode & 0o777 == 0o755


def test_several_changes_anchors_and_end_of_file(box):
    result = patch(box, "*** Update File: a.py", "@@ class A:", "@@     def run(self):", "+        # first",
                   "@@ class B:", "-        return x", "+        return -x", "*** End of File")
    assert result.get("applied"), result
    lines = read(box, "a.py").split("\n")
    assert lines[2] == "        # first" and lines[-2] == "        return -x" and lines.count("        return x") == 1


def test_git_line_numbers_and_a_blank_line_before_the_next_header_are_tolerated(box):
    assert patch(box, "*** Update File: note.txt", "@@ -1,2 +1,2 @@", " one", "-two", "+2", "",
                 "*** Add File: c.txt", "+c")["applied"]
    assert read(box, "note.txt") == "one\n2\nthree\n"


def test_line_endings_and_spacing_of_the_file_are_kept(box):
    (box.workspace / "note.txt").write_bytes(b"one  \r\ntwo\r\nthree")
    assert patch(box, "*** Update File: note.txt", "@@", " one", "-two", "+2", " three", "+four")["applied"]
    assert read(box, "note.txt") == "one  \r\n2\r\nthree\r\nfour"


@pytest.mark.parametrize("lines, message", [
    (("*** Update File: a.py", "@@", "-        x = 1", "+        x = 2"), "occur 2 times"),
    (("*** Update File: note.txt", "@@", "-absent", "+x"), "not found"),
    (("*** Update File: note.txt", "@@ absent", "-two", "+x"), "not found"),
    (("*** Update File: note.txt", "@@", "-three", "+3", "@@", "-one", "+1"), "file order"),
    (("*** Update File: missing.txt", "@@", "-two", "+x"), "does not exist"),
    (("*** Update File: note.txt",), "is empty"),
    (("*** Add File: note.txt", "+x"), "already exists"),
    (("*** Add File: x.txt", "x"), "start with '+'"),
    (("*** Update File: note.txt", "*** Move to: a.py", "@@", "-two", "+x"), "already exists"),
    (("*** Add File: ../x.txt", "+x"), "within the workspace"),
    (("*** Add File: /tmp/x.txt", "+x"), "relative"),
    (("*** Add File: .git/hooks/x", "+x"), "not allowed"),
    (("hello",), "name a file"),
    ((), "No patch changes"),
])
def test_refused_patches_say_why_and_change_nothing(box, lines, message):
    # The good first change must not land when a later one is refused.
    before = {name: read(box, name) for name in ("a.py", "note.txt")}
    good = ("*** Add File: good.txt", "+good") if lines and lines[0].startswith("***") else ()
    result = patch(box, *good, *lines)
    assert message in result["error"]
    assert {name: read(box, name) for name in before} == before and not (box.workspace / "good.txt").exists()


def test_absolute_paths_inside_the_workspace_are_accepted(box):
    root = box.workspace
    result = patch(box, f"*** Update File: {root}/note.txt", f"*** Move to: {root}/docs/n.txt", "@@", "-two", "+2",
                   f"*** Add File: {root}/b.txt", "+b")
    assert result["applied"] and result["paths"] == ["docs/n.txt", "note.txt", "b.txt"]
    assert read(box, "docs/n.txt") == "one\n2\nthree\n" and read(box, "b.txt") == "b\n"


def test_unchanged_lines_place_the_next_change(box):
    assert patch(box, "*** Update File: a.py", "@@", " class B:", "     def run(self):", "@@",
                 "-        x = 1", "+        x = 2")["applied"]
    assert read(box, "a.py").count("x = 2") == 1 and read(box, "a.py").index("x = 2") > CODE.index("class B")
    assert "not found" in patch(box, "*** Update File: a.py", "@@", " class C:", "@@", "-class A:", "+class D:")["error"]


def test_a_patch_that_changes_nothing_is_refused(box):
    assert patch(box, "*** Update File: note.txt", "@@", "-two", "+two")["error"] == "No patch changes"
    assert patch(box, "*** Update File: note.txt", "@@", " two")["error"] == "No patch changes"


def test_symlinks_and_ignored_files_are_refused(box):
    (box.workspace / "link.txt").symlink_to("note.txt")
    (box.workspace / ".gitignore").write_text("ignored.txt\n")
    assert "error" in patch(box, "*** Update File: link.txt", "@@", "-two", "+x")
    assert "ignored" in patch(box, "*** Add File: ignored.txt", "+x")["error"]
    assert read(box, "note.txt") == "one\ntwo\nthree\n"


def test_git_diff_with_wrong_line_counts_is_applied(box):
    diff = "--- a/note.txt\n+++ b/note.txt\n@@ -1,3 +1,9 @@\n one\n-two\n+2\n three\n"
    assert asyncio.run(box.execute("apply_patch", {"patch": diff}))["paths"] == ["note.txt"]
    assert read(box, "note.txt") == "one\n2\nthree\n"
    wrong = "--- a/note.txt\n+++ b/note.txt\n@@ -1,3 +1,9 @@\n one\n-absent\n+2\n three\n"
    assert "error" in asyncio.run(box.execute("apply_patch", {"patch": wrong}))


def test_text_in_neither_format_names_both(box):
    error = asyncio.run(box.execute("apply_patch", {"patch": "note.txt: two -> 2"}))["error"]
    assert "git diff" in error and "*** Begin Patch" in error


def test_logged_paths_and_repeat_detection(box):
    text = "*** Begin Patch\n*** Update File: ./note.txt\n@@\n one\n+one and a half\n*** End Patch"
    args = {"patch": text}
    assert Runtime._logged_arguments("apply_patch", args) == {"patch_chars": len(text), "paths": ["note.txt"]}
    assert not Runtime._edit_in_effect("apply_patch", args, box)
    assert asyncio.run(box.execute("apply_patch", args))["applied"]
    assert Runtime._edit_in_effect("apply_patch", args, box)
    (box.workspace / "note.txt").write_text("one\ntwo\n")
    assert not Runtime._edit_in_effect("apply_patch", args, box)
    assert Runtime._logged_arguments("apply_patch", {"patch": "*** Begin Patch\nbroken"})["paths"] == []
