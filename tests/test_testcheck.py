"""check_tests: small faults in a source file, to find what its tests do not notice."""
import asyncio
import subprocess
import time

import pytest

from horizon import coding
from horizon.coding import CodingTools, worktree_digest
from horizon.testcheck import faults
from test_ade import bubblewrap, text, use  # noqa: F401
from test_completion_review import Reviewed, author, run, verdict
from test_stop_nudge import criterion_of, last_tool

SOURCE = '''"""Prices."""


def price(count, unit=5):
    """Ten or more are half price. Fewer than none is a ValueError."""
    if count < 0:
        raise ValueError("count")
    total = count * unit
    if count >= 10:
        total = total // 2
    return total
'''
WEAK = "from prices import price\nassert price(1) == 5\nassert price(20) == 50\n"
STRONG = WEAK + '''assert price(0) == 0 and price(9) == 45 and price(10) == 25 and price(3, 7) == 21
try:
    price(-1)
except ValueError:
    pass
else:
    raise SystemExit("accepted -1")
'''


def project(tmp_path, tests, source=SOURCE):
    folder = tmp_path / "project"
    folder.mkdir()
    subprocess.run(["git", "init", "-q", folder], check=True)
    (folder / "prices.py").write_text(source, encoding="utf-8")
    (folder / "check.py").write_text(tests, encoding="utf-8")
    (folder / "notes.txt").write_text("Notes", encoding="utf-8")
    return folder


def check(folder, sandbox=None, **arguments):
    box = CodingTools(folder, ["python3", "check.py"], 20, sandbox=sandbox)
    return asyncio.run(box.execute("check_tests", {"path": "prices.py", **arguments}))


@pytest.mark.parametrize("sandbox", [None, {"workspace": "scratch"}], ids=["read-only", "scratch"])
def test_lists_the_faults_weak_tests_miss_and_leaves_the_files_alone(tmp_path, bubblewrap, sandbox):  # noqa: F811
    folder = project(tmp_path, WEAK)
    before = worktree_digest(folder)
    result = check(folder, sandbox)
    assert any(item.startswith("line 9:") and item.endswith("if count > 10:") for item in result["missed"]), result
    assert any(item.startswith("line 6:") and item.endswith("if False:") for item in result["missed"])
    assert result["noticed"] + len(result["missed"]) == result["faults_tried"] and "documentation" in result["next"]
    assert worktree_digest(folder) == before


def test_strong_tests_leave_nothing_documented(tmp_path, bubblewrap):  # noqa: F811
    result = check(project(tmp_path, STRONG))
    assert result["missed"] == [] and result["faults_tried"] > 10 and "next" not in result


def test_start_line_skips_what_came_before(tmp_path, bubblewrap):  # noqa: F811
    assert all(int(item.split(":")[0][5:]) >= 9 for item in check(project(tmp_path, WEAK), start_line=9)["missed"])


def test_a_long_file_is_continued_from_the_next_line(tmp_path, bubblewrap, monkeypatch):  # noqa: F811
    monkeypatch.setattr(coding, "MAX_FAULTS", 6)
    result = check(project(tmp_path, WEAK))
    assert result["faults_tried"] == 6 and result["next_start_line"] > 4


def test_an_endless_loop_counts_as_noticed_and_does_not_hang(tmp_path, bubblewrap):  # noqa: F811
    source = "def price(count):\n    while count > 0:\n        count -= 1\n    return count\n"
    folder = project(tmp_path, "from prices import price\nassert price(3) == 0\n", source)
    began = time.monotonic()
    result = check(folder)
    assert time.monotonic() - began < 15
    assert not any("count -= 1  =>  pass" in item for item in result["missed"]), result


@pytest.mark.parametrize("path, tests, message", [
    ("prices.py", "raise SystemExit(1)\n", "does not pass on the unchanged files"),
    ("missing.py", WEAK, "No such file"),
    ("notes.txt", WEAK, "Python file"),
    ("../outside.py", WEAK, ""),
    (".git/config", WEAK, ""),
])
def test_refusals(tmp_path, bubblewrap, path, tests, message):  # noqa: F811
    result = check(project(tmp_path, tests), path=path)
    assert message in result["error"] and "missed" not in result


def test_broken_source_is_reported():
    with pytest.raises(ValueError, match="not valid UTF-8 Python"):
        faults(b"def broken(:\n")


def test_faults_are_valid_python_and_skip_wording():
    source = ('def f(name, limit: "int" = 3):\n    """Doc 1."""\n    é = f"{name + 1}"\n    if not name or len(name) > limit:\n'
              '        raise ValueError("over 9" + name)\n    return sorted(x.strip() for x in name if x), é\n').encode()
    found = faults(source)
    assert all(fault.applied(source) for fault in found)
    changed = [(fault.line, fault.now) for fault in found]
    assert (1, 'def f(name, limit: "int" = 4):') in changed
    assert (4, "if not name:") in changed and (4, "if not name or len(name) >= limit:") in changed
    assert (6, "return list((x.strip() for x in name if x)), é") in changed
    assert (6, "return sorted(x for x in name if x), é") in changed and (3, "pass") in changed
    assert not any(line in (2, 5) for line, _ in changed)


def test_a_run_can_use_it_but_it_proves_no_criterion(tmp_path, repo, bubblewrap):  # noqa: F811
    seen = []

    def respond(turn, messages, _):
        if turn == 1:
            return author(turn, messages, _)
        if turn == 2:
            return use("check_tests", path="calc.py")
        if turn == 3:
            seen.append(last_tool(messages))
            return use("check_criterion", criterion_id=criterion_of(messages), step_id=seen[0]["step_id"], note="done")
        if turn == 4:
            seen.append(last_tool(messages))
        return text("Done.")

    detail = run(tmp_path, repo, Reviewed(respond, verdict()))
    assert seen[0]["faults_tried"] >= 1 and "returncode" not in seen[0], seen
    assert "error" in seen[1]  # Only the approved check on the real files is evidence.
    assert detail["run"]["status"] == "completed"  # Horizon ran that check itself.
