"""Finished coding work gets a second look before it is marked complete."""
import asyncio
import json
import re
import time
from dataclasses import replace
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from horizon.coding import git
from horizon.completion_review import MAX_REVIEW_CHARS, _split_diff, parse_review, review_prompt, split_rules
from horizon.profiles import resolve_profile
from horizon.runtime_verification import TaskVerification

from test_ade import PATCH, ScriptedProvider, application, finish, start, text, use
from test_ade import bubblewrap  # noqa: F401  (fixture)

ADD = ["python3", "-c", "import calc; assert calc.add(2, 3) == 5"]
PROBLEM = {"requirement": "add keeps floats", "where": "calc.py add", "proof": "add(0.5, 0.5) must be 1.0, gives 1"}


def verdict(*problems, verdicts=None):
    return text(json.dumps({"problems": list(problems), **({"verdicts": verdicts} if verdicts is not None else {})}))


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
            data = json.loads(answer["content"])
            if "verdicts" not in data:
                ids = re.findall(r"(?m)^(R\d+)\. ", messages[1]["content"])
                data["verdicts"] = [{"id": ident, "verdict": "holds", "where": "calc.py add",
                                     "example": "add(2, 3): returns the required 5"} for ident in ids]
                answer = text(json.dumps(data))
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


def test_slow_review_ends_at_the_profile_limit(tmp_path, repo, bubblewrap):  # noqa: F811
    class Slow(Reviewed):
        async def complete(self, messages, tools):
            if tools is None:
                await asyncio.sleep(30)
            return await super().complete(messages, tools)

    provider = Slow(author)
    provider.profile = replace(provider.profile, review_seconds=1)
    detail = run(tmp_path, repo, provider)
    assert detail["run"]["status"] == "completed" and detail["outcomes"] == ["skipped"]
    assert resolve_profile("lmstudio", "qwen3-4b-instruct").review_seconds == 900
    assert resolve_profile("codex", "gpt-6-luna").review_seconds == 300


def prompt_for(root, budget=100_000, **kw):
    git(root, "add", "-N", ".")
    messages = review_prompt(root, lambda lines: git(root, "diff", "--binary", f"--unified={lines}", "HEAD"),
                             kw.pop("goal", "Fix it as docs/RULES.md says."), ["It works"], budget, **kw)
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
    rules = [{"id": "R1", "text": "Rule one"}]
    holds = {"id": "R1", "verdict": "holds", "where": "x f", "example": "input gives required result"}
    assert parse_review('```json\n{"verdicts": [{"id":"R1","verdict":"holds","where":"x f",'
                        '"example":"input gives required result"}], "problems": []}\n```', rules) == ([], [])
    assert parse_review("Here it is: " + json.dumps({"verdicts": [holds], "problems": [PROBLEM,
                        {"where": "no proof"}, "x"]}), rules) == ([PROBLEM], [])
    for bad in ("", None, "fine", "[]", '{"ok": true}', '{"problems": "none"}', '{"problems": [1'):
        with pytest.raises(ValueError):
            parse_review(bad, rules)


def test_rules_split_markdown_and_skip_code():
    rules = split_rules("# Heading\nA first sentence. A second sentence.\n- A bullet\n| left | right |\n"
                        "```py\nignore this\n```", "Doc")
    assert rules == ["Heading: A first sentence.", "Heading: A second sentence.", "Heading: A bullet",
                     "Heading: left", "Heading: right"]


@pytest.mark.parametrize("entry", [
    {"id": "R1", "verdict": "holds", "where": "x f", "example": "input gives required result"},
    {"id": "R1", "verdict": "broken", "where": "x f", "example": "input gives wrong result"},
])
def test_rule_verdicts_need_complete_proof_and_broken_verdict_is_a_finding(entry):
    findings, missing = parse_review(json.dumps({"verdicts": [entry], "problems": []}),
                                     [{"id": "R1", "text": "Rule one"}])
    assert missing == []
    assert bool(findings) == (entry["verdict"] == "broken")
    for incomplete in ({**entry, "where": ""}, {**entry, "example": ""},
                       {**entry, "verdict": "not_applicable", "reason": ""}):
        _, missing = parse_review(json.dumps({"verdicts": [incomplete], "problems": []}),
                                  [{"id": "R1", "text": "Rule one"}])
        assert missing == ["R1"]


def test_retry_prompt_lists_only_missing_rules(repo):
    (repo / "calc.py").write_text("def add(a, b):\n    return a + b\n")
    prompt = prompt_for(repo, only_rules=["R2"])
    assert "R2." in prompt and "R1." not in prompt


def review_harness(repo, replies, budget=48_000):
    (repo / "calc.py").write_text("def add(a, b):\n    return a + b\n\ndef extra():\n    return 17\n")
    task = {"path": str(repo)}
    events, prompts = [], []

    class Harness:
        _turns = {}
        ledger = SimpleNamespace(baseline=lambda _: {}, inputs=lambda _: {"task_id": "t", "goal": "Keep the API. "
                                  "Handle zero values."}, criteria=lambda _: [{"description": "Return the sum."}])
        workspaces = SimpleNamespace(task=lambda _: task,
                                     changes=lambda _task, lines=100_000: git(repo, "diff", f"--unified={lines}", "HEAD"))

        def _event(self, run_id, kind, data):
            events.append(data)

        def _context_budget(self, *args):
            return budget

        async def _complete(self, run_id, provider, prompt, tools, config, phase, agent):
            prompts.append(prompt[1]["content"])
            answer = replies.pop(0)
            if isinstance(answer, Exception):
                raise answer
            return {"content": answer}

    config = {"_deadline": time.monotonic() + 120,
              "budgets": {"model_turns": 5}, "run_budget_caps": {"model_turns": 5}}
    provider = SimpleNamespace(profile=SimpleNamespace(review_seconds=30))
    return Harness(), config, provider, events, prompts


def full_reply(prompt, broken=None):
    ids = re.findall(r"(?m)^(R\d+)\. ", prompt)
    vals = [{"id": ident, "verdict": "broken" if broken and ident == "R2" else "holds",
             "where": "calc.py add", "example": "add(0, 0) must return zero and does"} for ident in ids]
    return json.dumps({"verdicts": vals, "problems": []})


def test_missing_rules_retry_only_missing_then_full_coverage_cleans(repo):
    first = json.dumps({"verdicts": [{"id": "R1", "verdict": "holds", "where": "calc.py add",
                                      "example": "add(0, 0) returns zero"}], "problems": []})
    holder, config, provider, events, prompts = review_harness(repo, [first, None])
    # Generate the retry answer from the exact missing-only prompt.
    async def complete(run_id, provider, prompt, tools, config, phase, agent):
        prompts.append(prompt[1]["content"])
        if len(prompts) == 1:
            return {"content": first}
        ids = re.findall(r"(?m)^(R\d+)\. ", prompt[1]["content"])
        return {"content": json.dumps({"verdicts": [{"id": ident, "verdict": "holds", "where": "calc.py add",
                                                       "example": "sum returns the required value"} for ident in ids],
                                      "problems": []})}
    holder._complete = complete
    result = asyncio.run(TaskVerification._review_work(holder, "run", provider, config, "agent", [], ""))
    assert result == {"findings": [], "incomplete": None}, (events, prompts)
    assert "R2." in prompts[1] and "R1." not in prompts[1]
    assert events[0]["outcome"] == "clean" and events[0]["rules_checked"] == events[0]["rules_total"]


def test_missing_after_retry_is_incomplete_and_keeps_proven_finding(repo):
    broken = {"id": "R1", "verdict": "broken", "where": "calc.py add", "example": "add(0, 0) gives 1"}
    first = json.dumps({"verdicts": [broken], "problems": []})
    holder, config, provider, events, prompts = review_harness(repo, [first, json.dumps({"verdicts": [], "problems": []})])
    result = asyncio.run(TaskVerification._review_work(holder, "run", provider, config, "agent", [], ""))
    assert result["findings"][0]["proof"] == "add(0, 0) gives 1"
    assert "Unchecked rules after the review retry: R2, R3" == result["incomplete"]
    assert events[0]["outcome"] == "incomplete" and len(prompts) == 2


def test_retry_outage_is_skipped_but_keeps_findings(repo):
    broken = {"id": "R1", "verdict": "broken", "where": "calc.py add", "example": "zero gives one"}
    holder, config, provider, events, _ = review_harness(
        repo, [json.dumps({"verdicts": [broken], "problems": []}), RuntimeError("offline")])
    from horizon.runtime_verification import TaskVerification
    result = asyncio.run(TaskVerification._review_work(holder, "run", provider, config, "agent", [], ""))
    assert result["findings"] and result["incomplete"] is None and events[0]["outcome"] == "skipped"


def test_initial_review_outage_still_skips(repo):
    holder, config, provider, events, _ = review_harness(repo, [RuntimeError("offline")])
    result = asyncio.run(TaskVerification._review_work(holder, "run", provider, config, "agent", [], ""))
    assert result is None and events[0]["outcome"] == "skipped"


def test_post_fix_review_uses_full_rule_list_and_overflow_is_reported(repo):
    holder, config, provider, events, prompts = review_harness(repo, [], budget=6_000)
    holder.ledger = SimpleNamespace(baseline=lambda _: {}, inputs=lambda _: {"task_id": "t", "goal": "\n".join(
        f"Rule {i} must be upheld." for i in range(100))}, criteria=lambda _: [])
    async def complete(run_id, provider, prompt, tools, config, phase, agent):
        prompts.append(prompt[1]["content"])
        return {"content": full_reply(prompt[1]["content"])}
    holder._complete = complete
    result = asyncio.run(TaskVerification._review_work(holder, "run", provider, config, "agent", [PROBLEM], "fixed"))
    assert all(f"R{i}." in prompts[0] for i in range(1, 4)) and "Earlier review" in prompts[0]
    assert result["incomplete"] and "rules did not fit" in result["incomplete"]
    assert events[0]["rules_omitted"] > 0 and events[0]["outcome"] == "incomplete"


def test_prompt_reports_rules_that_do_not_fit(repo):
    (repo / "calc.py").write_text("value = 1\n")
    prompt = prompt_for(repo, budget=6_000, goal="\n".join(f"Rule {i} must hold." for i in range(100)))
    assert "RULE LIST LIMIT:" in prompt


def test_every_changed_file_is_found_whatever_its_name(tmp_path):
    run = lambda *args: git(tmp_path, "-c", "user.name=t", "-c", "user.email=t@example.com", *args)
    run("init", "-q")
    (tmp_path / "gone.py").write_text("old\n")
    run("add", ".")
    run("commit", "-qm", "base")
    (tmp_path / "gone.py").unlink()
    for name in ("two words.py", "tab\there.py", "caf\u00e9.py"):
        (tmp_path / name).write_text("++ b/other.py\n")
    (tmp_path / "empty\t.py").write_text("")
    (tmp_path / "plain.bin").write_bytes(b"\0\1")
    run("add", ".")
    assert set(_split_diff(run("diff", "--cached", "--binary", "HEAD"))) == {
        "gone.py", "two words.py", "tab\there.py", "caf\u00e9.py", "empty\t.py", "plain.bin"}
