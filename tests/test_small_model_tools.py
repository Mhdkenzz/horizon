"""Tool results and edits that a small model can act on: whole files, usable errors, no silent repeats."""
import asyncio
import json
import subprocess

import pytest

from horizon.coding import ENV, CodingTools
from horizon.providers import ProviderLimit
from horizon.runtime_loop import _RepeatedCalls
from horizon.runtime_tools import READ_FILE_CHARS, _file_page, _validate_arguments
from horizon.redaction import sanitize_text
from horizon.tools import Toolbox
from test_ade import bubblewrap, use  # noqa: F401  (fixture)
from test_coverage import _verify_run


@pytest.fixture
def tools(tmp_path):
    root = tmp_path / "work"
    root.mkdir()
    subprocess.check_call(["git", "init", "-q", str(root)], env=ENV)
    (root / ".gitignore").write_text("secret.txt\n")
    (root / "calc.py").write_text("def add(a, b):\n    return a - b\n\n\ndef sub(a, b):\n    return a - b\n")
    return CodingTools(root, [])


def run(tools, name, **arguments):
    return asyncio.run(tools.execute(name, arguments))


# --- Reading files ---

def test_a_file_over_the_old_preview_size_reaches_the_model_whole(tmp_path, repo, bubblewrap):  # noqa: F811
    body = "".join(f"value_{number} = {number}\n" for number in range(400))
    (repo / "long.py").write_text(body)
    subprocess.check_call(["git", "-C", str(repo), "add", "long.py"], env=ENV)
    seen, *_ = _verify_run(tmp_path, repo, "a - b",
                           lambda turn, ids, last: use("read_file", path="long.py") if turn == 1 else None)
    assert 4000 < len(body) < READ_FILE_CHARS
    assert seen["results"][0]["content"] == body and "note" not in seen["results"][0]


def test_a_longer_file_comes_in_pages_of_whole_lines_that_join_up():
    lines = [f"line {number} " + "x" * 60 + "\n" for number in range(1, 400)]
    content, first, read = "".join(lines), 1, ""
    while True:
        rest = "".join(lines[first - 1:])
        page = _file_page({"path": "a", "content": rest, **({"start_line": first, "total_lines": 399} if first > 1 else {})})
        read += page["content"]
        assert len(page["content"]) <= READ_FILE_CHARS and page["content"].endswith("\n")
        if "note" not in page:
            break
        assert page["total_lines"] == 399 and page["artifact"]
        first = page["start_line"] + page["content"].count("\n")
        assert f"start_line {first} for more" in page["note"]
    assert read == content


def test_unknown_arguments_are_named():
    definition = {"properties": {"path": {"type": "string"}}, "additionalProperties": False}
    assert _validate_arguments({"file": "a"}, definition) == "Unexpected tool arguments: file. Allowed: path"


# --- Editing files ---

def test_a_missing_excerpt_shows_the_text_the_model_meant(tools):
    error = run(tools, "replace_text", path="calc.py", before="def add(a, b):\n  return a - b", after="x")["error"]
    assert "Only the spacing differs" in error and "from line 1, is:\ndef add(a, b):\n    return a - b" in error
    error = run(tools, "replace_text", path="calc.py", before="def add(a, c):", after="x")["error"]
    assert "closest text in the file, from line 1, is:\ndef add(a, b):" in error
    error = run(tools, "replace_text", path="calc.py", before="zzzzzzzz", after="x")["error"]
    assert error == "This excerpt is not in calc.py. Supply an exact excerpt that occurs once"


def test_an_ambiguous_excerpt_says_where_it_occurs(tools):
    error = run(tools, "replace_text", path="calc.py", before="return a - b", after="return a + b")["error"]
    assert "occurs 2 times in calc.py, starting at lines 2, 6" in error


def test_an_edit_that_breaks_python_is_saved_and_reported(tools):
    result = run(tools, "replace_text", path="calc.py", before="def sub(a, b):", after="def sub(a, b:")
    assert "error" not in result and "calc.py no longer parses" in result["syntax_error"]
    assert "5: def sub(a, b:" in result["syntax_error"]
    fixed = run(tools, "replace_text", path="calc.py", before="def sub(a, b:", after="def sub(a, b):")
    assert "error" not in fixed and "syntax_error" not in fixed


def test_write_file_creates_and_replaces_but_respects_the_workspace(tools):
    assert "error" not in run(tools, "write_file", path="pkg/new.py", content="A = 1\n")
    assert (tools.workspace / "pkg/new.py").read_text() == "A = 1\n"
    assert "error" not in run(tools, "write_file", path="calc.py", content="B = 2\n")
    assert (tools.workspace / "calc.py").read_text() == "B = 2\n"
    assert "ignored" in run(tools, "write_file", path="secret.txt", content="x")["error"]
    for path in ("../outside.py", ".git/config"):
        assert run(tools, "write_file", path=path, content="x")["error"]
    assert not (tools.workspace.parent / "outside.py").exists()


# --- Repeated calls ---

def test_a_repeat_is_named_then_answered_without_the_result():
    calls, args = _RepeatedCalls(), {"path": "a.py"}
    result = {"content": "text", "step_id": "s1"}
    assert calls.note("read_file", args, result, "c1") == result
    second = calls.note("read_file", args, {**result, "step_id": "s2"}, "c2")
    assert second["content"] == "text" and second["repeated"] == 2 and "Do not make it again" in second["advice"]
    calls.visible = {"c2"}
    third = calls.note("read_file", args, {**result, "step_id": "s3"}, "c3")
    assert "content" not in third and third["repeated"] == 3 and third["step_id"] == "s3"
    calls.visible = {"other"}  # The earlier copy was trimmed from the prompt, so the model needs it again.
    assert calls.note("read_file", args, {**result, "step_id": "s4"}, "c4")["content"] == "text"


def test_an_edit_or_a_changed_result_makes_a_call_new_again():
    calls, args = _RepeatedCalls(), {"path": "a.py"}
    calls.note("read_file", args, {"content": "old"}, "c1")
    assert calls.note("read_file", args, {"content": "new"}, "c2") == {"content": "new"}
    calls.note("replace_text", {"path": "a.py"}, {"path": "a.py"}, "c3")
    assert calls.note("read_file", args, {"content": "new"}, "c4") == {"content": "new"}
    assert calls.note("run_verification", {}, {"returncode": 1}, "c5") == {"returncode": 1}
    assert calls.note("run_verification", {}, {"returncode": 1}, "c6") == {"returncode": 1}


def test_a_failed_edit_sent_again_keeps_its_error():
    calls, args = _RepeatedCalls(), {"path": "a.py", "before": "x", "after": "y"}
    for count in range(1, 5):
        calls.visible = {f"c{count - 1}"}
        answer = calls.note("replace_text", args, {"error": "not found"}, f"c{count}")
        assert answer["error"] == "not found" and answer.get("repeated", 1) == count


def test_a_looping_model_sees_the_notice_in_a_run(tmp_path, repo, bubblewrap):  # noqa: F811
    seen, *_ = _verify_run(tmp_path, repo, "a - b",
                           lambda turn, ids, last: use("read_file", path="calc.py") if turn < 4 else None)
    assert [item.get("repeated") for item in seen["results"][:3]] == [None, 2, 3]
    assert "content" in seen["results"][1] and "content" not in seen["results"][2]
    assert json.dumps(seen["results"][2]).count("nothing has changed") == 1


# --- Cut replies ---

@pytest.mark.parametrize("empty", [False, True])
def test_a_cut_reply_runs_nothing_and_the_model_may_go_on(tmp_path, repo, bubblewrap, empty):  # noqa: F811
    def script(turn, ids, last):
        if turn == 1:
            if empty:
                raise ProviderLimit("Provider reached its output limit without producing a final answer")
            return {**use("replace_text", path="calc.py", before="return a - b", after="broken"),
                    "content": "x" * 5000, "finish_reason": "length"}
        return use("run_verification", criteria=[ids["Subtracts numbers"]]) if turn == 2 else None

    seen, status, detail = _verify_run(tmp_path, repo, "a - b", script)
    assert detail["run"]["status"] == "completed", detail["run"]
    assert set(status.values()) == {"verified"}
    assert not any(step["name"] == "replace_text" and step["status"] == "failed" for step in detail["steps"])


def test_a_model_that_keeps_running_on_is_stopped(tmp_path, repo, bubblewrap):  # noqa: F811
    turns = []

    def script(turn, ids, last):
        turns.append(turn)
        return {"role": "assistant", "content": "and so on " * 50, "finish_reason": "length"}

    _, _, detail = _verify_run(tmp_path, repo, "a - b", script)
    assert detail["run"]["status"] == "incomplete" and "truncated" in detail["run"]["error"]
    assert len(turns) == 3


def test_pages_count_lines_as_read_file_does(tmp_path):
    """A form feed or a Unicode line separator also ends a line there."""
    lines = [f"{number} " + "x" * 90 + ("\x0c" if number % 3 else "\n") for number in range(200)]
    (tmp_path / "a.txt").write_text("".join(lines))
    toolbox = Toolbox(tmp_path)
    page = _file_page(toolbox._read_file("a.txt"))
    following = int(page["note"].rsplit("start_line ", 1)[1].split()[0])
    assert page["content"] + "".join(lines[following - 1:]) == "".join(lines)


def test_pages_skip_and_repeat_nothing_around_a_removed_secret(tmp_path):
    key = "-----BEGIN PRIVATE KEY-----\n" + "abcd\n" * 40 + "-----END PRIVATE KEY-----\n"
    for before in (5, 86):  # The key lies inside the first page, or across its end.
        lines = [f"{number} " + "x" * 90 + "\n" for number in range(before)] + key.splitlines(keepends=True) + [
            f"after {number} " + "y" * 90 + "\n" for number in range(100)]
        source = "".join(lines)
        page = _file_page({"path": "a", "content": sanitize_text(source)}, source)
        following = int(page["note"].rsplit("start_line ", 1)[1].split()[0])
        assert "abcd" not in page["content"]
        assert page["content"] + sanitize_text("".join(lines[following - 1:])) == sanitize_text(source)
