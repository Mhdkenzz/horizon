"""check_tests: small faults in a source file, to find what its tests do not notice."""
import asyncio
import subprocess
import time

import pytest

from horizon import coding, testcheck
from horizon.coding import CodingTools, worktree_digest
from horizon.testcheck import faults, is_test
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
    assert result["stopped_as_too_slow"] >= 1


def test_a_slow_check_stops_at_the_time_limit_and_says_so(tmp_path, bubblewrap, monkeypatch):  # noqa: F811
    monkeypatch.setattr(coding, "FAULT_SECONDS", 1)
    began = time.monotonic()
    result = check(project(tmp_path, "import time\ntime.sleep(8)\n"))
    assert time.monotonic() - began < 6 and "carry on without it" in result["error"]


def test_a_check_that_reserves_much_memory_still_works(tmp_path, bubblewrap):  # noqa: F811
    result = check(project(tmp_path, "import mmap\nmmap.mmap(-1, 3 << 30)\n" + WEAK))
    assert result.get("missed"), result


def test_a_list_too_long_to_show_says_where_to_continue(tmp_path, bubblewrap, monkeypatch):  # noqa: F811
    monkeypatch.setattr(coding, "MAX_FAULT_LISTING", 90)
    result = check(project(tmp_path, WEAK))
    assert result["missed_not_shown"] > 0
    shown = [int(item.split(":")[0][5:]) for item in result["missed"]]
    assert result["next_start_line"] >= max(shown)


def test_one_line_with_too_many_faults_does_not_stop_the_caller(tmp_path, bubblewrap, monkeypatch):  # noqa: F811
    monkeypatch.setattr(coding, "MAX_FAULTS", 3)
    source = "TABLE = [1, 2, 3, 4, 5, 6]\nLIMIT = 3\nMORE = 4\n"
    assert check(project(tmp_path, "import prices\n", source))["next_start_line"] == 2


def test_a_change_late_in_a_long_line_is_tried_and_shown():
    line = "result = " + " + ".join(f"value_{number}" for number in range(20)) + " if total > limit else 0\n"
    late = [fault for fault in faults(line.encode()) if "total >= limit" in fault.now]
    assert late and "total > limit" in late[0].was and len(late[0].now) < 130
    assert all(fault.was != fault.now for fault in faults(line.encode()))


def test_old_mac_line_endings_show_one_line():
    assert ("a = 1", "a = 2") in [(fault.was, fault.now) for fault in faults(b"a = 1\rb = 5\r")]


def test_a_large_file_is_searched_only_as_far_as_needed():
    raw = b"value = 1\n" * 50_000
    assert len(faults(raw, limit=250)) < 260
    assert faults(raw, start_line=49_999, limit=250)[0].line == 49_999


def test_deep_nesting_has_its_own_error():
    with pytest.raises(ValueError, match="nested"):
        faults(b"x = " + b" + ".join([b"1"] * 5_000) + b"\n")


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


def new_file(path, *lines):
    return "\n".join([f"diff --git a/{path} b/{path}", "new file mode 100644", "--- /dev/null", f"+++ b/{path}",
                      f"@@ -0,0 +1,{len(lines)} @@", *("+" + line for line in lines)]) + "\n"


TESTS = new_file("test_calc.py", "import calc", "assert calc.add(2, 3) == 5")


@pytest.fixture
def fixed_repo(repo):  # noqa: F811
    (repo / "calc.py").write_text("def add(a, b, scale=1):\n    return (a + b) * scale\n", encoding="utf-8")
    subprocess.run(["git", "-C", repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qam", "fix"], check=True)
    return repo


def gap_messages(provider):
    return [item["content"] for item in provider.requests[-1]
            if item["role"] == "user" and "your tests miss things" in item["content"]]


def test_horizon_sends_the_gaps_in_new_tests_back_once_before_the_review(tmp_path, fixed_repo, bubblewrap):  # noqa: F811
    def respond(turn, messages, _):
        if turn == 1:
            return use("apply_patch", patch=TESTS)
        if turn == 2:
            return use("run_verification", criteria=[criterion_of(messages)])
        if turn == 3:
            return use("check_criterion", criterion_id=criterion_of(messages), step_id=last_tool(messages)["step_id"], note="ok")
        if turn == 5:
            assert "(a + b) // scale" in messages[-1]["content"] and "calc.py:" in messages[-1]["content"]
            return use("replace_text", path="test_calc.py", before="== 5", after="== 5 and calc.add(1, 1, 2) == 4")
        if turn == 6:
            return use("run_verification", criteria=[criterion_of(messages)])
        if turn == 7:
            return use("check_criterion", criterion_id=criterion_of(messages), step_id=last_tool(messages)["step_id"], note="ok")
        return text(f"Answer {turn}.")

    provider = Reviewed(respond, verdict())
    detail = run(tmp_path, fixed_repo, provider)
    own = [step for step in detail["steps"] if step["name"] == "check_tests"]
    assert len(own) == 1 and own[0]["input"].get("harness"), detail["steps"]
    assert len(gap_messages(provider)) == 1 and len(provider.reviews) == 1
    assert detail["run"]["status"] == "completed" and detail["replies"][-1] == "Answer 8."


def test_other_work_is_not_tried_for_gaps(tmp_path, repo, bubblewrap):  # noqa: F811
    provider = Reviewed(author, verdict())
    detail = run(tmp_path, repo, provider)
    assert detail["run"]["status"] == "completed" and not gap_messages(provider)
    assert not any(step["name"] == "check_tests" for step in detail["steps"])


def test_a_test_file_is_refused_and_its_source_named(tmp_path, bubblewrap):  # noqa: F811
    folder = project(tmp_path, WEAK)
    (folder / "test_prices.py").write_text(WEAK, encoding="utf-8")
    assert check(folder, path="test_prices.py")["error"].endswith("source file it tests: prices.py")


def test_finding_the_files_that_tests_import(tmp_path):
    for name in ("src/shop/__init__.py", "src/shop/cart.py", "src/shop/tax.py", "tests/helper.py", "util.py"):
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text("", encoding="utf-8")
    (tmp_path / "tests/test_tax.py").write_text(
        "import json, util\nfrom shop import cart, tax\nfrom .helper import x\nfrom ... import outside\n", encoding="utf-8")
    found = testcheck.tested_sources(tmp_path, ["tests/test_tax.py", "tests/missing.py"])
    assert found[0] == "src/shop/tax.py" and set(found) == {
        "src/shop/tax.py", "src/shop/cart.py", "src/shop/__init__.py", "util.py"}
    assert is_test("tests/helper.py") and is_test("a/cart_test.py") and is_test("conftest.py")
    assert not is_test("latest_prices.py") and not is_test("contest.py")
