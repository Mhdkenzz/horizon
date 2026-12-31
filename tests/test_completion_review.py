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
    assert "Complete the task." in prompt and "R2. Acceptance criterion 1: Task is done" in prompt
    assert "+" in prompt and "calc.py" in prompt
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


@pytest.mark.parametrize("broken", [RuntimeError("offline"), text("Looks good to me")], ids=["outage", "not-json"])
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
    result = review_prompt(root, lambda lines: git(root, "diff", "--binary", f"--unified={lines}", "HEAD"),
                           kw.pop("goal", "Fix it as docs/RULES.md says."), ["It works"], budget, **kw)
    return result and result[0][1]["content"]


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
    for bad in ("", None, "fine", '{"problems": [1'):
        with pytest.raises(ValueError):
            parse_review(bad, rules)
    assert parse_review('{"problems": []}', rules) == ([], ["R1"])
    assert parse_review('{"problems": [{"where":"x"}]}', rules) == ([], ["R1"])
    assert parse_review("[]", rules) == ([], ["R1"])


def test_problem_duplicate_of_broken_verdict_is_reported_once():
    rule = {"id": "R1", "text": "Use floats"}
    proof = "add(0.5, 0.5) gives 1"
    response = {"verdicts": [{"id": "R1", "verdict": "broken", "where": "calc.py add", "example": proof}],
                "problems": [{"requirement": "Use floats", "where": "calc.py add", "proof": proof}]}
    findings, missing = parse_review(json.dumps(response), [rule])
    assert len(findings) == 1 and not missing


def test_parse_review_ignores_bad_types_and_conflicts_but_keeps_broken_finding():
    rules = [{"id": "R1", "text": "Use floats"}, {"id": "R2", "text": "Return sums"}]
    values = {"verdicts": [
        {"id": [], "verdict": "holds", "where": "x", "example": "x"},
        {"id": "R1", "verdict": "broken", "where": "calc.py add", "example": "0.5 + 0.5 gives 1"},
        {"id": "R1", "verdict": "holds", "where": "calc.py add", "example": "ordinary sum works"},
        {"id": "R2", "verdict": "holds", "where": [], "example": "bad evidence"}], "problems": []}
    findings, missing = parse_review(json.dumps(values), rules)
    assert len(findings) == 1 and missing == ["R1", "R2"]


def test_rules_split_markdown_and_skip_code():
    rules = split_rules("# Heading\nThis paragraph wraps at the\ncent. line and keeps going.\n"
                        "The list requires:\n- A bullet split across\n  physical lines.\n"
                        "| Text | One part | Each part of several |\n|---|---:|---:|\n"
                        "| Only ASCII | 160 | 153 |\n    hidden code\n```py\nfenced code\n```", "Doc")
    assert rules == ["Heading: This paragraph wraps at the cent. line and keeps going.",
                     "Heading: The list requires: A bullet split across physical lines.",
                     "Heading: Text: Only ASCII; One part: 160; Each part of several: 153"]


def test_split_rules_keeps_nested_items_tables_leadins_and_distinct_context():
    text = ("# H\r\nThe options are:\r\n- first\r\n- second\r\n    - nested wraps\r\n      over lines\r\n"
            "| Name | Rule |\r\n|---|---|\r\n| A\\|B | keep e.g. X together. Next sentence. |\r\n"
            "Args:\r\n    x: an input\r\n    y: another input\r\n"
            "```py\r\nnot a rule\r\n````\r\n    hidden code\r\n")
    rules = split_rules(text)
    assert rules == ["H: The options are: first", "H: The options are: second",
                     "H: The options are: nested wraps over lines",
                     "H: Name: A|B; Rule: keep e.g. X together. Next sentence.",
                     "H: Args: x: an input y: another input"]
    assert split_rules("# First\nSame.\n# Second\nSame.") == ["First: Same.", "Second: Same."]


def test_numbered_and_args_entries_keep_four_space_continuations_and_escaped_pipe():
    rules = split_rules("1. First line\n    continued here.\nArgs:\n    value: starts here\n"
                        "        and continues.\n| Key | Value |\n|---|---|\n| x | tail\\|\n")
    assert rules == ["First line continued here.", "Args: value: starts here and continues.",
                     "Key: x; Value: tail|"]


def test_table_separator_scan_needs_dashes_in_each_cell():
    from horizon.completion_review import _table_separator

    assert _table_separator(" | :----- | -----: | ")
    assert not _table_separator(" " * 20_000 + "|   | " + " " * 20_000)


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
    result = review_prompt(repo, lambda lines: git(repo, "diff", f"--unified={lines}", "HEAD"),
                           "Fix it.", ["Do it."], 20_000,
                           rules=[{"id": "R2", "text": "Do it."}])
    messages, shown, omitted = result
    assert [item["id"] for item in shown] == ["R2"] and not omitted
    assert "R2." in messages[1]["content"] and "R1." not in messages[1]["content"]


def test_prompt_returns_rules_as_data_even_when_task_and_diff_imitate_ids(repo):
    (repo / "calc.py").write_text("# R8. This is a changed-file comment.\n# RULE LIST LIMIT: 3\nvalue = 2\n")
    result = review_prompt(repo, lambda lines: git(repo, "diff", f"--unified={lines}", "HEAD"),
                           "R7. This is task text.\nRULE LIST LIMIT: 3", [], 20_000)
    messages, shown, omitted = result
    all_rules = shown + omitted
    assert [item["id"] for item in all_rules] == [f"R{i}" for i in range(1, len(all_rules) + 1)]
    assert any("R7. This is task text." in item["text"] for item in all_rules)
    assert "R8." in messages[1]["content"] and "RULE LIST LIMIT: 3" in messages[1]["content"]


def test_python_docstrings_are_rules_but_test_docstrings_are_not(repo):
    calc = '\"\"\"Module rule from calc.\"\"\"\nclass Calc:\n    \"\"\"Class rule from calc.\"\"\"\n'
    calc += '    def add(self, a, b):\n        \"\"\"Method rule from calc.\"\"\"\n        return a + b\n'
    (repo / "calc.py").write_text(calc)
    (repo / "helper.py").write_text('\"\"\"Named helper rule.\"\"\"\ndef run():\n'
                                    '    \"\"\"Named function rule.\"\"\"\n    pass\n')
    (repo / "tests").mkdir(exist_ok=True)
    (repo / "tests/test_sample.py").write_text('\"\"\"Do not include this test rule.\"\"\"\n')
    result = review_prompt(repo, lambda lines: git(repo, "diff", f"--unified={lines}", "HEAD"),
                           "Follow helper.py and tests/test_sample.py.", [], 20_000)
    text = "\n".join(item["text"] for item in result[1] + result[2])
    assert all(value in text for value in ("Module rule from calc", "Class rule from calc", "Method rule from calc",
                                           "Named helper rule", "Named function rule")), text
    assert "Do not include this test rule" not in text


def test_named_rule_sources_resolve_paths_and_respect_private_symlinks(repo):
    from horizon.completion_review import _rules, _safe_path

    (repo / "docs").mkdir()
    (repo / "docs/RULES.md").write_text("Named rule that is too large to show.\n" * 20_000)
    (repo / "private").mkdir()
    (repo / "private/x.py").write_text('"""Secret docstring."""\n')
    (repo / "linked").symlink_to(repo / "private", target_is_directory=True)
    assert not _safe_path(repo, "linked/x.py")
    changed = {"docs/RULES.md": "diff --git a/docs/RULES.md b/docs/RULES.md\n"}
    rules = _rules(repo, "Read ./docs/RULES.md and private/x.py and linked/x.py", [], changed)
    assert any("could not read docs/RULES.md" in item["text"] for item in rules)
    assert not any("Secret" in item["text"] for item in rules)


def test_changed_comment_does_not_name_documents_as_rules(repo):
    from horizon.completion_review import _rules

    (repo / "docs").mkdir()
    (repo / "docs/EXTRA.md").write_text("Do this extra thing.\n")
    changed = {"calc.py": "diff --git a/calc.py b/calc.py\n+++ b/calc.py\n@@ -0,0 +1 @@\n+# Follow docs/EXTRA.md\n"}
    rules = _rules(repo, "Fix calc.py", [], changed)
    assert not any("Do this extra thing" in item["text"] for item in rules)


def test_named_basename_resolves_one_nonprivate_document(repo):
    from horizon.completion_review import _rules

    (repo / "docs").mkdir()
    (repo / "docs/X.md").write_text("Named document sentence.\n")
    rules = _rules(repo, "Follow X.md", [], {"calc.py": "diff --git a/calc.py b/calc.py\n"})
    assert any("docs/X.md: Named document sentence." == item["text"] for item in rules)


def test_restart_refreshes_rules_without_changing_saved_ids(repo):
    (repo / "docs").mkdir()
    (repo / "docs/X.md").write_text("New document requirement.\n")
    (repo / "calc.py").write_text("value = 1\n")
    saved = [{"id": "R7", "text": "Saved requirement."}]
    result = review_prompt(repo, lambda lines: git(repo, "diff", f"--unified={lines}", "HEAD"),
                           "Follow docs/X.md", [], 20_000, rules=saved, refresh_rules=True)
    all_rules = result[1] + result[2]
    assert all_rules[0] == saved[0]
    assert [item["id"] for item in all_rules] == ["R7", "R8", "R9"]
    assert any("New document requirement." in item["text"] for item in all_rules)


def test_symlink_loop_is_an_unreadable_rule_source(repo):
    from horizon.completion_review import _rules, _safe_path

    (repo / "docs").mkdir()
    (repo / "docs/LOOP.md").symlink_to("LOOP.md")
    assert not _safe_path(repo, "docs/LOOP.md")
    rules = _rules(repo, "Read docs/LOOP.md", [], {"calc.py": "diff --git a/calc.py b/calc.py\n"})
    assert any(item.get("unreadable") for item in rules)


def test_unreadable_named_rules_never_accept_a_verdict(repo):
    from horizon.completion_review import _rules

    (repo / "docs").mkdir()
    (repo / "docs/HUGE.md").write_text("X" * 100_000)
    (repo / "calc.py").write_text("value = 1\n")
    rules = _rules(repo, "Follow docs/HUGE.md", [], {"calc.py": "diff --git a/calc.py b/calc.py\n"})
    [rule] = [item for item in rules if item.get("unreadable")]
    result = review_prompt(repo, lambda lines: git(repo, "diff", f"--unified={lines}", "HEAD"),
                           "Follow docs/HUGE.md", [], 20_000, rules=rules)
    assert rule not in result[1] and rule in result[2]
    findings, missing = parse_review(json.dumps({"verdicts": [{"id": rule["id"], "verdict": "holds",
        "where": "docs/HUGE.md", "example": "not shown"}], "problems": []}), [rule])
    assert not findings and missing == [rule["id"]]


def test_deleted_named_document_is_unreadable_and_unanswerable(repo):
    from horizon.completion_review import _rules

    changed = {"docs/GONE.md": "diff --git a/docs/GONE.md b/docs/GONE.md\n--- a/docs/GONE.md\n+++ /dev/null\n"}
    rules = _rules(repo, "Follow docs/GONE.md", [], changed)
    [rule] = [item for item in rules if item.get("unreadable")]
    _, missing = parse_review(json.dumps({"verdicts": [{"id": rule["id"], "verdict": "holds",
        "where": "docs/GONE.md", "example": "gone"}], "problems": []}), [rule])
    assert missing == [rule["id"]]


def test_deletion_only_change_marks_docstring_function_changed():
    from horizon.completion_review import _changed_lines, _docstring_rules

    diff = "@@ -1,4 +1,3 @@\n def run():\n     \"\"\"Run as documented.\"\"\"\n-    old_line()\n     return True\n"
    lines = _changed_lines(diff)
    assert lines and _docstring_rules("app.py", "def run():\n    \"\"\"Run as documented.\"\"\"\n    return True\n",
                                     set(), lines)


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
    holder, config, provider, events, prompts = review_harness(repo, [first, None, None])
    # Answer each call from the exact pending rules in its prompt.
    async def complete(run_id, provider, prompt, tools, config, phase, agent):
        prompts.append(prompt[1]["content"])
        if len(prompts) == 1:
            return {"content": first}
        ids = [f"R{len(prompts)}"]
        return {"content": json.dumps({"verdicts": [{"id": ident, "verdict": "holds", "where": "calc.py add",
                                                       "example": "sum returns the required value"} for ident in ids],
                                      "problems": []})}
    holder._complete = complete
    result = asyncio.run(TaskVerification._review_work(holder, "run", provider, config, "agent", [], ""))
    assert result["findings"] == [] and result["incomplete"] is None, (events, prompts)
    assert len(prompts) == 3 and "R2." in prompts[1] and "R1." not in prompts[1]
    assert "R3." in prompts[2] and "R1." not in prompts[2] and "R2." not in prompts[2]
    assert events[0]["outcome"] == "clean" and events[0]["rules_checked"] == events[0]["rules_total"]


def test_empty_problems_without_verdicts_requests_coverage_instead_of_skipping(repo):
    holder, config, provider, events, prompts = review_harness(repo, [])
    async def complete(run_id, provider, prompt, tools, config, phase, agent):
        prompts.append(prompt[1]["content"])
        if len(prompts) == 1:
            return {"content": '{"problems": []}'}
        return {"content": full_reply(prompt[1]["content"])}
    holder._complete = complete
    result = asyncio.run(TaskVerification._review_work(holder, "run", provider, config, "agent", [], ""))
    assert result["findings"] == [] and result["incomplete"] is None
    assert len(prompts) == 2 and events[0]["outcome"] == "clean"


def test_unproven_problem_does_not_skip_review(repo):
    holder, config, provider, events, prompts = review_harness(repo, [])
    async def complete(run_id, provider, prompt, tools, config, phase, agent):
        prompts.append(prompt[1]["content"])
        reply = '{"problems": [{"where": "calc.py add"}]}' if len(prompts) == 1 else full_reply(prompt[1]["content"])
        return {"content": reply}
    holder._complete = complete
    result = asyncio.run(TaskVerification._review_work(holder, "run", provider, config, "agent", [], ""))
    assert result["findings"] == [] and result["incomplete"] is None
    assert events[0]["outcome"] == "clean" and len(prompts) == 2


def test_missing_after_retry_is_incomplete_and_keeps_proven_finding(repo):
    broken = {"id": "R1", "verdict": "broken", "where": "calc.py add", "example": "add(0, 0) gives 1"}
    first = json.dumps({"verdicts": [broken], "problems": []})
    holder, config, provider, events, prompts = review_harness(
        repo, [first, json.dumps({"verdicts": [], "problems": []}), json.dumps({"verdicts": [], "problems": []})])
    result = asyncio.run(TaskVerification._review_work(holder, "run", provider, config, "agent", [], ""))
    assert result["findings"][0]["proof"] == "add(0, 0) gives 1"
    assert "R2 (Task: Handle zero values.)" in result["incomplete"]
    assert "R3 (Acceptance criterion 1: Return the sum.)" in result["incomplete"]
    assert events[0]["outcome"] == "incomplete" and len(prompts) == 3


def test_retry_outage_is_incomplete_but_keeps_findings(repo):
    broken = {"id": "R1", "verdict": "broken", "where": "calc.py add", "example": "zero gives one"}
    holder, config, provider, events, _ = review_harness(
        repo, [json.dumps({"verdicts": [broken], "problems": []}), RuntimeError("offline")])
    result = asyncio.run(TaskVerification._review_work(holder, "run", provider, config, "agent", [], ""))
    assert result["findings"] and result["incomplete"] and events[0]["outcome"] == "incomplete"


@pytest.mark.parametrize("cutoff", ["max_tokens", "provider_limit"])
def test_output_cutoff_retries_pending_rules(repo, cutoff):
    from horizon.providers import ProviderLimit

    holder, config, provider, events, prompts = review_harness(repo, [])
    rules = [{"id": "R1", "text": "First requirement."}, {"id": "R2", "text": "Second requirement."}]
    async def complete(run_id, provider, prompt, tools, config, phase, agent):
        prompts.append(prompt[1]["content"])
        if len(prompts) == 1:
            if cutoff == "provider_limit":
                raise ProviderLimit("opaque output limit")
            return {"content": '{"verdicts": []}', "finish_reason": "max_tokens"}
        return {"content": full_reply(prompt[1]["content"])}
    holder._complete = complete
    result = asyncio.run(TaskVerification._review_work(holder, "run", provider, config, "agent", [], "", rules))
    assert result["incomplete"] is None and events[0]["outcome"] == "clean" and len(prompts) == 3


def test_duplicate_findings_from_different_calls_do_not_fill_limit(repo):
    holder, config, provider, events, prompts = review_harness(repo, [])
    fault = {"verdict": "broken", "where": "calc.py add", "example": "zero gives one"}
    async def complete(run_id, provider, prompt, tools, config, phase, agent):
        prompts.append(prompt[1]["content"])
        ids = re.findall(r"(?m)^(R\d+)\. ", prompt[1]["content"])
        if len(prompts) == 1:
            verdicts = [{"id": "R1", **fault}]
        else:
            verdicts = [{"id": ident, "verdict": "broken" if ident == "R2" else "holds",
                         "where": fault["where"], "example": fault["example"] if ident == "R2"
                         else "sum returns value"} for ident in ids]
        return {"content": json.dumps({"verdicts": verdicts, "problems": []})}
    holder._complete = complete
    result = asyncio.run(TaskVerification._review_work(holder, "run", provider, config, "agent", [], ""))
    assert len(result["findings"]) == 1 and result["findings"][0]["proof"] == fault["example"]


def test_worktree_change_restarts_review_with_new_snapshot(repo, monkeypatch):
    import horizon.runtime_verification as verification

    holder, config, provider, events, prompts = review_harness(repo, [])
    digest_calls = iter(["before", "after", "after", "after"])
    monkeypatch.setattr(verification, "worktree_digest", lambda _: next(digest_calls))
    async def complete(run_id, provider, prompt, tools, config, phase, agent):
        prompts.append(prompt[1]["content"])
        return {"content": full_reply(prompt[1]["content"])}
    holder._complete = complete
    result = asyncio.run(TaskVerification._review_work(holder, "run", provider, config, "agent", [], ""))
    assert result["findings"] == [] and result["incomplete"] is None
    assert events[0]["outcome"] == "clean" and len(prompts) == 2


def test_restart_detected_while_preparing_uses_a_review_round(repo, monkeypatch):
    import horizon.runtime_verification as verification

    holder, config, provider, events, prompts = review_harness(repo, [])
    digests = iter(["before", "before", "changed", "changed", "changed"])
    monkeypatch.setattr(verification, "worktree_digest", lambda _: next(digests))
    async def complete(run_id, provider, prompt, tools, config, phase, agent):
        prompts.append(prompt[1]["content"])
        return {"content": '{"verdicts": []}' if len(prompts) == 1 else full_reply(prompt[1]["content"])}
    holder._complete = complete
    result = asyncio.run(TaskVerification._review_work(holder, "run", provider, config, "agent", [], ""))
    assert result["incomplete"] is None and len(prompts) == 2 and events[0]["outcome"] == "clean"


def test_problem_on_the_last_turn_does_not_claim_a_turn_was_reserved(repo):
    holder, config, provider, events, _ = review_harness(repo, [])
    holder._turns = {"run": 0}
    async def complete(run_id, provider, prompt, tools, config, phase, agent):
        holder._turns[run_id] = 5
        ids = re.findall(r"(?m)^(R\d+)\. ", prompt[1]["content"])
        return {"content": json.dumps({"verdicts": [{"id": ident, "verdict": "broken" if ident == "R1" else "holds",
            "where": "calc.py add", "example": "zero gives one"} for ident in ids], "problems": []})}
    holder._complete = complete
    asyncio.run(TaskVerification._review_work(holder, "run", provider, config, "agent", [], ""))
    assert "No model turn remained" in events[0]["reason"]
    assert "reserve the last model turn" not in events[0]["reason"]


def test_skipped_second_review_keeps_prior_unchecked_rules(repo):
    holder, config, provider, events, _ = review_harness(repo, [RuntimeError("offline")])
    rules = [{"id": "R1", "text": "Task: Keep the API."}]
    earlier = "A prior review left R1 (Task: Keep the API.) unchecked"
    result = asyncio.run(TaskVerification._review_work(holder, "run", provider, config, "agent", [], "fixed",
                                                        rules, earlier))
    assert result["incomplete"] == earlier and result["rules"] == rules
    assert events[0]["outcome"] == "skipped"


@pytest.mark.parametrize("weak", [None, "The check passed before the work began"])
def test_verification_failure_reason_keeps_review_findings_and_unchecked_text(weak):
    from horizon.runtime_loop import ConversationLoop, _review_reason

    settled = {}
    async def why_weak(*_, **__):
        return weak
    holder = SimpleNamespace(_unproven=why_weak, _settle_reply=lambda *args, unproven: settled.update(
        reason=args[4], unproven=unproven))
    finding = {"requirement": "Preserve values", "where": "calc.py add", "proof": "0.5 + 0.5 gives 1"}
    asyncio.run(ConversationLoop._settle_reviewed(holder, "run", "thread", None, {}, "Verification failed", [], False,
                                                  _review_reason([finding], "Unchecked R2: Keep fractions")))
    for text_ in filter(None, (settled["reason"], settled["unproven"])):
        assert "0.5 + 0.5 gives 1" in text_ and "Keep fractions" in text_
    assert "Verification failed" in settled["reason"]
    assert bool(settled["unproven"]) == bool(weak)  # A failing check is a failure, not merely unproven work.


def test_unreadable_document_costs_no_further_calls_and_ends_incomplete(repo):
    holder, config, provider, events, prompts = review_harness(repo, [])
    (repo / "docs").mkdir()
    (repo / "docs/RULES.md").write_bytes(b"\xff\xfe not text")
    holder.ledger.inputs = lambda _: {"task_id": "t", "goal": "Follow docs/RULES.md."}
    async def complete(run_id, provider, prompt, tools, config, phase, agent):
        prompts.append(prompt[1]["content"])
        return {"content": full_reply(prompt[1]["content"])}
    holder._complete = complete
    result = asyncio.run(TaskVerification._review_work(holder, "run", provider, config, "agent", [], ""))
    assert len(prompts) == 1 and "could not read docs/RULES.md" in result["incomplete"]


def test_initial_review_outage_still_skips(repo):
    holder, config, provider, events, _ = review_harness(repo, [RuntimeError("offline")])
    result = asyncio.run(TaskVerification._review_work(holder, "run", provider, config, "agent", [], ""))
    assert result["rules"] and not result["findings"] and events[0]["outcome"] == "skipped"


def test_post_fix_review_uses_full_rule_list_across_followups(repo):
    holder, config, provider, events, prompts = review_harness(repo, [], budget=6_000)
    holder.ledger = SimpleNamespace(baseline=lambda _: {}, inputs=lambda _: {"task_id": "t", "goal": "\n".join(
        f"Rule {i} must be upheld." for i in range(30))}, criteria=lambda _: [])
    async def complete(run_id, provider, prompt, tools, config, phase, agent):
        prompts.append(prompt[1]["content"])
        return {"content": full_reply(prompt[1]["content"])}
    holder._complete = complete
    earlier = "A prior review left a rule unchecked"
    result = asyncio.run(TaskVerification._review_work(holder, "run", provider, config, "agent", [PROBLEM], "fixed",
                                                        incomplete=earlier))
    assert all(f"R{i}." in prompts[0] for i in range(1, 4)) and "Earlier review" in prompts[0]
    assert result["incomplete"] is None and events[0]["outcome"] == "clean", (len(prompts),
                                                                                [re.findall(r"(?m)^(R\d+)\. ", p)
                                                                                 for p in prompts], events)
    assert len(prompts) <= 3 and all("Earlier review" in prompt and "fixed" in prompt for prompt in prompts)
    assert events[0]["rules_checked"] == events[0]["rules_total"]


def test_prompt_reports_rules_that_do_not_fit(repo):
    (repo / "calc.py").write_text("value = 1\n")
    result = review_prompt(repo, lambda lines: git(repo, "diff", f"--unified={lines}", "HEAD"),
                           "\n".join(f"Rule {i} must hold." for i in range(100)), [], 6_000)
    _, shown, omitted = result
    assert shown and omitted and "pending for a follow-up call because they do not fit" in result[0][1]["content"]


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
