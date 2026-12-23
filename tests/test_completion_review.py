"""Finished coding work gets a second look before it is marked complete."""
import json
from dataclasses import replace

import pytest
from fastapi.testclient import TestClient

from horizon.coding import git
from horizon.completion_review import MAX_REVIEW_CHARS, parse_review, review_prompt
from horizon.profiles import resolve_profile

from test_ade import PATCH, ScriptedProvider, application, finish, start, text, use
from test_ade import bubblewrap  # noqa: F401  (fixture)

ADD = ["python3", "-c", "import calc; assert calc.add(2, 3) == 5"]
PROBLEM = {"requirement": "add keeps floats", "where": "calc.py add", "proof": "add(0.5, 0.5) must be 1.0, gives 1"}


def verdict(*problems):
    return text(json.dumps({"problems": list(problems)}))


class Reviewed(ScriptedProvider):
    """Scripts the author and the reviewer apart; a review is the call whose prompt says so."""

    def __init__(self, author, *reviews, limit=2):
        super().__init__(author)
        self.verdicts, self.reviews = list(reviews), []
        self.profile = replace(resolve_profile("openai", "x"), reviews=limit)

    async def complete(self, messages, tools=None):
        if messages[0]["content"].startswith("You review finished work"):
            assert tools is None
            self.reviews.append(messages[1]["content"])
            answer = self.verdicts.pop(0)
            if isinstance(answer, Exception):
                raise answer
            return answer
        return await super().complete(messages, tools)


def author(turn, messages, _):
    return use("apply_patch", patch=PATCH) if turn == 1 else text(f"Answer {turn}.")


def run(tmp_path, repo, provider, **payload):
    with TestClient(application(tmp_path, provider), base_url="http://127.0.0.1") as client:
        registered = client.post("/api/repositories", json={"path": str(repo)}).json()["repository"]
        task = client.post("/api/coding/tasks", json={"repository_id": registered["id"]}).json()["task"]
        ident = start(client, mode="coding", task_id=task["id"], verification=ADD, **payload)
        detail = finish(client, ident)
        thread = detail["run"]["conversation_id"]
        detail["replies"] = [item["content"] for item in client.get(
            f"/api/conversations/{thread}").json()["messages"] if item["role"] == "assistant"]
        detail["outcomes"] = [event["data"]["outcome"] for event in client.app.state.runtime.store.events(
            ident, kind="completion_review")]
        return detail


def test_clean_review_completes_with_one_extra_call(tmp_path, repo, bubblewrap):  # noqa: F811
    provider = Reviewed(author, verdict())
    detail = run(tmp_path, repo, provider)
    assert detail["run"]["status"] == "completed", detail["run"]
    assert detail["outcomes"] == ["clean"] and detail["replies"] == ["Answer 2."]
    [prompt] = provider.reviews
    assert "Complete the task." in prompt and "1. Task is done" in prompt and "+" in prompt and "calc.py" in prompt
    assert "Answer 2." not in prompt  # The reviewer judges the work, not the author's claim.


def test_problem_goes_back_to_the_author_and_the_fix_is_reviewed(tmp_path, repo, bubblewrap):  # noqa: F811
    def respond(turn, messages, _):
        if turn == 3:
            assert "add(0.5, 0.5) must be 1.0" in messages[-1]["content"]
            return use("replace_text", path="calc.py", before="return a + b", after="return b + a")
        return author(turn, messages, _)

    provider = Reviewed(respond, verdict(PROBLEM), verdict())
    detail = run(tmp_path, repo, provider)
    assert detail["run"]["status"] == "completed", detail["run"]
    assert detail["outcomes"] == ["problems", "clean"] and detail["replies"][-1] == "Answer 4."
    assert "Answer 2." not in detail["replies"]
    assert "add(0.5, 0.5)" in provider.reviews[1] and "Answer 4." in provider.reviews[1]
    checks = [step for step in detail["steps"] if step["name"] == "run_verification"]
    assert len(checks) == 2  # The edit made the first pass stale, so the harness checked again.


def test_fix_starts_without_the_old_tool_results(tmp_path, repo, bubblewrap):  # noqa: F811
    def respond(turn, messages, tools):
        if turn == 1:
            return use("read_file", path="calc.py")
        if turn == 2:
            return use("apply_patch", patch=PATCH)
        if turn == 4:
            said = [item.get("content") or "" for item in messages]
            assert tools and "add(0.5, 0.5)" in said[-1] and "Answer 3." in said
            assert any("Complete the task." in item for item in said)
            assert not any(item["role"] == "tool" or item.get("tool_calls") for item in messages)
            assert sum("read what you need again" in item for item in said) == 1
        return text(f"Answer {turn}.")

    detail = run(tmp_path, repo, Reviewed(respond, verdict(PROBLEM), verdict()))
    assert detail["run"]["status"] == "completed" and detail["outcomes"] == ["problems", "clean"], detail["run"]


def test_fix_context_keeps_loaded_skills_and_drops_old_reminders():
    from horizon.runtime_loop import _fix_context

    def call(name, ident):
        return [{"role": "assistant", "content": "", "tool_calls": [{"id": ident, "function": {"name": name}}]},
                {"role": "tool", "tool_call_id": ident, "content": name}]

    began = [{"role": "system", "content": "s"}, *call("read_file", "old"), {"role": "user", "content": "task"}]
    skill, answer = call("load_skill", "b"), {"role": "assistant", "content": "Done"}
    since = [*call("read_file", "a"), *skill, {"role": "assistant", "content": "Almost"},
             {"role": "user", "content": "You stopped; call run_verification"}, *call("run_verification", "c"), answer]
    assert _fix_context(began + since, len(began)) == [*began, *skill, answer]


def test_fix_that_breaks_the_check_is_caught_without_the_author_running_it(tmp_path, repo, bubblewrap):  # noqa: F811
    def respond(turn, messages, _):
        if turn == 3:
            assert "without running the verification" in messages[-1]["content"]
            return use("replace_text", path="calc.py", before="return a + b", after="return a * b")
        if turn == 5:
            assert "it failed" in messages[-1]["content"]  # The author only answered; Horizon ran the check.
        return author(turn, messages, _)

    provider = Reviewed(respond, verdict(PROBLEM))
    detail = run(tmp_path, repo, provider)
    # The pass from before the fix does not count, and the broken fix never gets as far as a second review.
    assert detail["run"]["status"] == "incomplete" and detail["outcomes"] == ["problems"], detail["run"]


def test_unsettled_problem_keeps_the_run_incomplete_and_the_answer(tmp_path, repo, bubblewrap):  # noqa: F811
    provider = Reviewed(author, verdict(PROBLEM), verdict(PROBLEM))
    detail = run(tmp_path, repo, provider)
    assert detail["run"]["status"] == "incomplete" and "add(0.5, 0.5)" in detail["run"]["error"]
    assert "not marked complete" in detail["replies"][-1] and detail["replies"][-1].endswith("Answer 3.")


def test_author_can_talk_the_reviewer_out_of_a_wrong_problem(tmp_path, repo, bubblewrap):  # noqa: F811
    provider = Reviewed(author, verdict(PROBLEM), verdict())
    assert run(tmp_path, repo, provider)["run"]["status"] == "completed"
    assert "Answer 3." in provider.reviews[1]


@pytest.mark.parametrize("broken", [RuntimeError("offline"), text("Looks good to me"), text('{"problems": [{"where": "x"}]}')],
                         ids=["outage", "not-json", "no-proof"])
def test_failed_review_does_not_fail_checked_work(tmp_path, repo, bubblewrap, broken):  # noqa: F811
    detail = run(tmp_path, repo, Reviewed(author, broken))
    assert detail["run"]["status"] == "completed" and detail["outcomes"] == ["skipped"]


def test_failed_check_detail_shows_the_end_of_both_streams():
    from horizon.runtime_verification import _verification_detail

    detail = _verification_detail({"stdout": "start", "stdout_tail": "x" * 700 + "1 failed",
                                   "stderr": "Traceback: boom"})
    assert "1 failed" in detail and "Traceback: boom" in detail and "start" not in detail and len(detail) <= 601
    assert _verification_detail({"error": "no bwrap"}) == "no bwrap" and _verification_detail(None) == ""


def test_failed_second_review_does_not_clear_the_first(tmp_path, repo, bubblewrap):  # noqa: F811
    detail = run(tmp_path, repo, Reviewed(author, verdict(PROBLEM), RuntimeError("offline")))
    assert detail["run"]["status"] == "incomplete" and detail["outcomes"] == ["problems", "skipped"]


def test_no_review_when_off_unverified_or_out_of_turns(tmp_path, repo, bubblewrap):  # noqa: F811
    for name, provider, payload, status in [
            ("off", Reviewed(author, limit=0), {}, "completed"),
            ("unverified", Reviewed(lambda *_: text("Done.")), {}, "incomplete"),
            ("turns", Reviewed(author), {"budgets": {"model_turns": 2}}, "completed")]:
        (tmp_path / name).mkdir()
        detail = run(tmp_path / name, repo, provider, **payload)
        assert detail["run"]["status"] == status and not provider.reviews, name


def test_last_answer_after_the_tool_budget_is_reviewed_too(tmp_path, repo, bubblewrap):  # noqa: F811
    detail = run(tmp_path, repo, Reviewed(author, verdict(PROBLEM)), budgets={"tool_calls": 1})
    assert detail["run"]["status"] == "incomplete" and "add(0.5, 0.5)" in detail["run"]["error"]


def test_small_models_do_not_review_and_the_limit_can_be_set(tmp_path):
    assert resolve_profile("codex", "gpt-6-luna").reviews == 2
    assert resolve_profile("ollama", "qwen3:4b").reviews == 0
    path = tmp_path / "profiles.json"
    path.write_text(json.dumps([{"provider": "ollama", "reviews": 1}]))
    assert resolve_profile("ollama", "qwen3:4b", {"HORIZON_MODEL_PROFILES": str(path)}).reviews == 1


def prompt_for(root, budget=100_000, **kw):
    git(root, "add", "-N", ".")
    messages = review_prompt(root, lambda lines: git(root, "diff", "--binary", f"--unified={lines}", "HEAD"),
                             "Fix it as docs/RULES.md says.", ["It works"], budget, **kw)
    return messages and messages[1]["content"]


def test_prompt_shows_untouched_callers_and_named_docs_but_no_private_files(repo):
    (repo / "docs").mkdir()
    for name, content in {"docs/RULES.md": "Rule one.\n", "caller.py": "import calc\ncalc.add(1, 2)\n",
                          ".env": "KEY=hunter2\n", "elsewhere/zebra.txt": "stripes\n"}.items():
        (repo / name).parent.mkdir(exist_ok=True)
        (repo / name).write_text(content)
    git(repo, "add", "-f", ".")
    git(repo, "-c", "user.name=T", "-c", "user.email=t@localhost", "commit", "-qm", "files")
    assert prompt_for(repo) is None  # Nothing changed, so there is nothing to review.
    (repo / "calc.py").write_text("def add(a, b):\n    return a + b\n")
    (repo / ".env").write_text("KEY=hunter3\n")
    prompt = prompt_for(repo)
    assert "## docs/RULES.md\nRule one." in prompt and "## caller.py" in prompt
    assert "hunter" not in prompt and "stripes" not in prompt and "elsewhere/zebra.txt" in prompt


def test_prompt_stays_in_budget_and_says_what_was_cut(repo):
    for number in range(40):
        (repo / f"big{number}.py").write_text(f"value_{number} = 1\n" * 2_000)
    prompt = prompt_for(repo)
    assert len(prompt) <= MAX_REVIEW_CHARS and "cut: the rest is not shown" in prompt
    assert len(prompt_for(repo, 6_000)) <= 6_000 and "too large to show" in prompt_for(repo, 6_000)


def test_parse_review_reads_fenced_json_and_refuses_anything_else():
    assert parse_review('```json\n{"problems": []}\n```') == []
    assert parse_review("Here it is: " + json.dumps({"problems": [PROBLEM, {"where": "no proof"}, "x"]})) == [PROBLEM]
    for bad in ("", None, "fine", "[]", '{"ok": true}', '{"problems": "none"}', '{"problems": [1'):
        with pytest.raises(ValueError):
            parse_review(bad)
