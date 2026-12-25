"""Faults that one review of the harness audit's fixes found on 2026-12-24, each with the case that showed it."""
import asyncio
import json
import os
import threading
import time
from pathlib import Path

import httpx
import pytest

from horizon import memory as memories, testcheck, tools as file_tools
from horizon.coding import CodingTools, _readonly_workspace_masks
from horizon.completion_review import _aliased
from horizon.codex import _failed
from horizon.evaluation import compare, comparison_markdown
from horizon.goals import says_open
from horizon.learning import _both_ends
from horizon.ledger import Ledger
from horizon.memory import _grounding, same_words, store_auto_memories
from horizon.providers import Provider, ProviderError
from horizon.runtime import Runtime
from horizon.runtime_compression import _bound_protocol_messages, _clip_tool_content
from horizon.runtime_loop import _SAID_INCOMPLETE, _rejection_notice
from horizon.runtime_tools import _patch_path, _readable
from horizon.store import Store
from horizon.textcalls import MAX_TEXT_CALLS, OVER_LIMIT, parse_text_tool_calls
from horizon.tools import Toolbox

from test_ade import ScriptedProvider, text, use
from test_goals import Worker, begin, driven, serve as serve_goals, until
from test_goals import _quick  # noqa: F401  (fixture)
from test_harness_audit import patched, scores, watching
from test_leads import Team, ended, offline, ran, open_lead, serve, starter, tell

READS = {"read_file": {"type": "object", "properties": {"path": {"type": "string"}}}}


def tool_message(**value):
    return {"role": "tool", "tool_call_id": "1", "content": json.dumps(value)}


def chat(tmp_path, respond=lambda *_: text()):
    """A runtime with one running chat run, for calling its tools directly."""
    store = Store(tmp_path / "r.sqlite")
    runtime = Runtime(store, Toolbox(tmp_path), ScriptedProvider(respond), auto_memory=False)
    conversation = store.create_conversation()["id"]
    run = runtime.ledger.start(conversation, "ollama", "m", "chat", "g", {})["id"]
    return runtime, conversation, run


# The agent loop

def test_a_run_taken_over_by_another_worker_keeps_its_planned_resume(tmp_path):
    class Slow(ScriptedProvider):
        async def complete(self, messages, tools=None):
            await asyncio.sleep(30)

    async def go():
        store = Store(tmp_path / "s.sqlite")
        runtime = Runtime(store, Toolbox(tmp_path), Slow(None), auto_memory=False)
        stopped = []
        runtime.ledger.stop = stopped.append
        run = runtime.start(store.create_conversation()["id"], "Go")["id"]
        await asyncio.sleep(0.05)
        assert runtime.cancel(run, requested=False) and stopped == []
        await asyncio.gather(runtime.tasks[run], return_exceptions=True)
        await runtime.close()
    asyncio.run(go())


def test_a_shortened_page_says_where_to_read_on():
    page = tool_message(text="abcdefghij" * 300, offset=500, next_offset=3_500, step_id="s")
    value = json.loads(_clip_tool_content(page, 900))
    shown = value["text"].removesuffix("...[cut to fit]")
    assert value["next_offset"] == 500 + len(shown) and ("abcdefghij" * 300).startswith(shown)
    value = json.loads(_clip_tool_content(tool_message(content="line\n" * 900, path="a", start_line=11, note="old"), 900))
    lines = value["content"].count("\n")
    assert f"start_line {11 + lines} " in value["note"]
    value = json.loads(_clip_tool_content(tool_message(preview="x" * 3_000, artifact=True, step_id="s", note="offset 3000"), 900))
    assert f"offset {len(value['preview'].removesuffix('...[cut to fit]'))} " in value["note"]


def test_a_result_with_no_room_for_text_is_still_json():
    for budget in (170, 120):
        value = json.loads(_clip_tool_content(tool_message(**{f"field{n}": "x" * 90 for n in range(40)}, step_id="s"), budget))
        assert value["step_id"] == "s" and value["cut"]


def test_a_result_that_would_be_cut_can_always_be_read_whole(tmp_path):
    runtime, conversation, run = chat(tmp_path)
    rows = {"matches": [[n, "a"] for n in range(360)]}  # Under the limit when written without spaces, over it with them.
    assert len(json.dumps(rows, separators=(",", ":"))) < 3_800 < len(json.dumps(rows))

    class Tools(Toolbox):
        async def execute(self, name, arguments):
            return rows
    result = asyncio.run(runtime._tool(run, "search_code", {"query": "a"}, conversation, None, Tools(tmp_path)))
    assert result["artifact"] and "read_artifact" in result["note"]


def test_the_end_of_very_long_output_can_be_read():
    shown = _readable({"stdout": "start", "stdout_tail": "3 failed", "stderr": "", "truncated": True})
    assert shown.startswith("start") and shown.endswith("3 failed") and "This is its end" in shown


def test_a_notice_is_only_shortened_when_the_prompt_is_too_long():
    notice = "Fix this: " + "detail " * 200
    messages = [{"role": "system", "content": "s"}, {"role": "user", "content": "Do it"},
                {"role": "assistant", "content": "Done"}, {"role": "user", "notice": True, "content": notice}]
    assert _bound_protocol_messages(messages, 4_000)[-1]["content"] == notice


def test_an_omitted_notice_is_not_called_the_users_words():
    messages = [{"role": "system", "content": "s"}, {"role": "user", "content": "Rename foo"},
                {"role": "user", "notice": True, "content": "You must verify the criteria."},
                *({"role": "assistant", "content": "filler " * 300} for _ in range(8)),
                {"role": "user", "content": "Go on"}]
    summary = next(item["content"] for item in _bound_protocol_messages(messages, 4_000)
                   if "Conversation summary" in item["content"])
    assert "[Horizon notice] You must verify" in summary and "[user] You must" not in summary


def test_a_server_that_refuses_a_long_answer_is_asked_for_a_shorter_one():
    asked = []

    def answer(request):
        asked.append(json.loads(request.content)["max_tokens"])
        return httpx.Response(400) if asked[-1] > 1_024 else httpx.Response(200, json={
            "choices": [{"message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}]})
    env = {"OPENAI_BASE_URL": "http://127.0.0.1:1/v1", "OPENAI_MODEL": "m"}
    provider = Provider("openai", env=env, transport=httpx.MockTransport(answer))
    for _ in range(2):
        assert asyncio.run(provider.complete([{"role": "user", "content": "x"}]))["content"] == "ok"
    assert asked == [4_096, 1_024, 1_024]
    asked.clear()
    chosen = Provider("openai", env={**env, "OPENAI_MAX_TOKENS": "2000"}, transport=httpx.MockTransport(answer))
    with pytest.raises(ProviderError):
        asyncio.run(chosen.complete([{"role": "user", "content": "x"}]))
    assert asked == [2_000]


@pytest.mark.parametrize("reply", (
    '<tool_call>{"name": "read_file", "arguments": "{\\"path\\": "}</tool_call>',
    'I will look.\n<tool_call>{"name": "read_file", "arguments": {"path": }</tool_call>',
    '```json\n{"name": "read_file", "arguments": {"path": "a.py"}\n```'))
def test_every_broken_call_is_reported(reply):
    rejected = []
    assert parse_text_tool_calls(reply, READS, rejected=rejected)[0] == [] and rejected[0][0] == "read_file"


def test_json_that_is_no_call_is_left_alone():
    for reply in ('```json\n{"name": "Sam", "age": 3\n```', '{"name": "unknown", "arguments": {'):
        rejected = []
        assert parse_text_tool_calls(reply, READS, rejected=rejected) == ([], reply) and rejected == []


def test_calls_over_the_limit_can_be_sent_again():
    one = '{"name": "read_file", "arguments": {"path": "a.py"}}\n'
    rejected = []
    calls, _ = parse_text_tool_calls(one * (MAX_TEXT_CALLS + 2), READS, rejected=rejected)
    assert len(calls) == MAX_TEXT_CALLS and [reason for _, reason in rejected] == [OVER_LIMIT] * 2
    assert "again in your next reply" in _rejection_notice(rejected)["content"]


def test_not_done_yet_is_understood():
    for said in ("Not done yet: the tests fail", "The work is not complete yet. More follows"):
        assert _SAID_INCOMPLETE.match(said)
    assert not _SAID_INCOMPLETE.match("Not done by hand: a script did it")


def test_a_long_request_keeps_its_end_for_the_skill_writer():
    kept = _both_ends("start " + "x " * 5_000 + "use the exact format", 400)
    assert kept.startswith("start") and kept.endswith("use the exact format") and len(kept) <= 400


# Files

def test_uncommitted_work_in_a_tracked_file_is_copied_before_an_edit(tmp_path, repo):
    (repo / "calc.py").write_text("def add(a, b):\n    return a * b  # mine\n")
    tools = CodingTools(repo, None)
    tools.keep_replaced(tmp_path / "kept")
    for content in ("x = 1\n", "x = 2\n"):
        assert "error" not in asyncio.run(tools.execute("write_file", {"path": "calc.py", "content": content}))
    kept = [path.read_text() for path in (tmp_path / "kept").rglob("*") if path.is_file()]
    assert kept == ["def add(a, b):\n    return a * b  # mine\n"]  # Not what this run itself wrote.


def test_two_edits_of_one_file_do_not_overlap(tmp_path, monkeypatch):
    (tmp_path / "a.txt").write_text("start")
    tools = Toolbox(tmp_path)
    tools.keep_replaced(tmp_path.parent / "kept")
    inside, most, count = [], [], threading.Lock()
    real = Toolbox._keep_copy

    def slow(self, *args):
        with count:
            inside.append(1)
            most.append(len(inside))
        time.sleep(0.05)
        try:
            return real(self, *args)
        finally:
            inside.pop()
    monkeypatch.setattr(Toolbox, "_keep_copy", slow)

    async def both():
        return await asyncio.gather(*(tools.execute("write_file", {"path": "a.txt", "content": content}) for content in "xyz"))
    results = asyncio.run(both())
    assert max(most) == 1
    versions = {Path(result["previous_version"]).read_text() for result in results}
    assert versions | {(tmp_path / "a.txt").read_text()} == {"start", "x", "y", "z"}


NESTED = """class A:
    def other(self):
        return 1


class B:
    def run(self):
        return 1

    def last(self):
        return 2
"""


def test_a_nested_place_is_looked_up_inside_the_outer_one():
    patch = ("*** Begin Patch\n*** Update File: m.py\n@@ class A:\n@@     def run(self):\n-        return 1\n+        return 9\n"
             "*** End Patch")
    with pytest.raises(ValueError, match="not found"):
        patched(patch, {"m.py": NESTED})
    assert "return 9" in patched(patch.replace("class A", "class B"), {"m.py": NESTED})["m.py"]


def test_a_change_at_the_end_of_the_file_stays_in_its_place():
    patch = ("*** Begin Patch\n*** Update File: m.py\n@@ class A:\n-        return 2\n+        return 9\n*** End of File\n"
             "*** End Patch")
    with pytest.raises(ValueError):
        patched(patch, {"m.py": NESTED})
    assert patched(patch.replace("class A", "class B"), {"m.py": NESTED})["m.py"].endswith("return 9\n")


def test_unchanged_lines_may_reach_past_the_place():
    patch = ("*** Begin Patch\n*** Update File: m.py\n@@ class A:\n-        return 1\n+        return 9\n \n \n class B:\n"
             "*** End Patch")
    assert patched(patch, {"m.py": NESTED})["m.py"] == NESTED.replace("return 1", "return 9", 1)


def test_file_names_in_a_patch_keep_their_spaces(tmp_path, monkeypatch):
    assert _patch_path("b/name \t\n") == "name " and _patch_path("b/name\r\n") == "name"
    assert not _aliased(tmp_path, "gone")

    def refuse(self):
        raise PermissionError
    monkeypatch.setattr(Path, "lstat", refuse)
    assert _aliased(tmp_path, "unknown")


def test_a_patch_someone_took_back_is_not_taken_for_applied(tmp_path, repo):
    (repo / "m.py").write_text(NESTED)
    store = Store(tmp_path / "p.sqlite")
    runtime = Runtime(store, Toolbox(tmp_path), ScriptedProvider(lambda *_: text()), auto_memory=False)
    ledger, conversation, tools = runtime.ledger, store.create_conversation()["id"], CodingTools(repo, None)
    first = ledger.start(conversation, "ollama", "m", "chat", "g", {})["id"]
    patch = {"patch": "*** Begin Patch\n*** Update File: m.py\n@@ class B:\n@@     def run(self):\n-        return 1\n"
                      "+        return 9\n*** End Patch"}

    def call(run):
        return asyncio.run(runtime._tool(run, "apply_patch", patch, conversation, None, tools))
    done = call(first)
    assert done["applied"] and "digests" not in done  # Only Horizon needs them.
    ledger.finish(first, "interrupted")
    second = ledger.start(conversation, "ollama", "m", "chat", "g", {}, parent_id=first)["id"]
    again = call(second)
    assert again["recovered"] and "digests" not in again
    # The class's own change was undone, and the same lines now stand elsewhere.
    (repo / "m.py").write_text(NESTED.replace("return 1", "return 9", 1))
    runtime._turns[second] = 1
    assert "has changed since then" in call(second)["error"]
    assert "has changed since then" in call(second)["error"]  # The same reply asked twice, before it could look.
    runtime._turns[second] = 2
    assert call(second)["applied"]


def test_an_excerpt_that_overlaps_itself_is_not_unique(tmp_path):
    (tmp_path / "a.txt").write_text("banana")
    result = asyncio.run(Toolbox(tmp_path).execute("replace_text", {"path": "a.txt", "before": "ana", "after": "x"}))
    assert "occurs 2 times" in result["error"] and (tmp_path / "a.txt").read_text() == "banana"


def test_a_browser_that_does_not_close_does_not_lose_the_page(monkeypatch):
    from contextlib import asynccontextmanager
    from types import SimpleNamespace
    import playwright.async_api

    async def nothing(*_, **__):
        return None

    async def forever():
        await asyncio.sleep(60)
    page = SimpleNamespace(goto=nothing, set_default_navigation_timeout=lambda _: None, set_default_timeout=lambda _: None)

    async def new_page():
        return page
    context = SimpleNamespace(route=nothing, new_page=new_page)

    async def new_context(**_):
        return context

    async def launch(**_):
        return SimpleNamespace(new_context=new_context, close=forever)

    @asynccontextmanager
    async def fake():
        yield SimpleNamespace(chromium=SimpleNamespace(launch=launch))

    @asynccontextmanager
    async def proxy():
        yield SimpleNamespace(url="http://127.0.0.1:1")
    monkeypatch.setattr(playwright.async_api, "async_playwright", fake)
    monkeypatch.setattr(file_tools, "_PublicBrowserProxy", proxy)
    monkeypatch.setattr(file_tools, "MAX_BROWSER_CLOSE_SECONDS", 0.05)

    async def extract(_):
        return {"text": "read"}
    assert asyncio.run(asyncio.wait_for(Toolbox(".")._with_browser("https://example.com", extract), 5)) == {"text": "read"}


def test_a_link_to_itself_does_not_stop_a_check(tmp_path):
    (tmp_path / "loop").symlink_to("loop")
    assert _readonly_workspace_masks(tmp_path, CodingTools(tmp_path, ["true"])) == []


def test_a_fault_is_never_as_old_as_the_real_file(tmp_path, monkeypatch):
    source = tmp_path / "limit.py"
    source.write_text("LIMIT = 1\n")
    tools, seen = CodingTools(tmp_path, ["true"]), []

    async def sandboxed(command, timeout, *, overlay=None, **_):
        seen.append(int(os.stat(overlay[0]).st_mtime))
        return {"command_completed": True, "returncode": 0 if len(seen) == 1 else 1}
    monkeypatch.setattr(tools, "_sandboxed", sandboxed)
    asyncio.run(tools.execute("check_tests", {"path": "limit.py", "_commands": [["true"]]}))
    assert len(seen) > 1 and int(source.stat().st_mtime) not in seen and len(set(seen)) == len(seen)


def test_tested_sources_follow_packages_in_packages(tmp_path):
    for name, content in {"shop/__init__.py": "from .core import total\nimport shop.stock as stock\n",
                          "shop/core/__init__.py": "from .money import add as total\nfrom .. import core\n",
                          "shop/core/money.py": "", "shop/stock.py": "",
                          "tests/test_a.py": "from shop import total", "tests/test_b.py": "from shop import stock"}.items():
        (tmp_path / name).parent.mkdir(exist_ok=True, parents=True)
        (tmp_path / name).write_text(content)
    assert testcheck.tested_sources(tmp_path, ["tests/test_a.py"])[0] == "shop/core/money.py"
    assert testcheck.tested_sources(tmp_path, ["tests/test_b.py"])[0] == "shop/stock.py"


# Scores

def test_a_comparison_says_when_the_tasks_may_differ():
    old, new = scores({"a": (1, 2)}, a="1"), scores({"a": (2, 2)})
    row = compare(old, new)["models"][0]
    assert row["unverified"] == ["a"] and "without proof" in comparison_markdown(compare(old, new))
    old["tasks_hash"] = new["tasks_hash"] = "same"
    assert compare(old, new)["models"][0]["unverified"] == []


def test_a_lost_attempt_does_not_look_like_a_change():
    row = compare(scores({"easy": (4, 4), "hard": (0, 4)}), scores({"easy": (1, 1), "hard": (0, 4)}))["models"][0]
    assert row["change"] == 0 and row["pass_rate_before"] == row["pass_rate_after"]


def test_all_numbers_of_a_comparison_are_about_the_same_tasks():
    old, new = scores({"a": (1, 2)}), scores({"a": (1, 2), "b": (0, 2)})
    for report, wrong in ((old, {"a": 1}), (new, {"a": 0, "b": 2})):
        report["summary"][0].update(false_completions=sum(wrong.values()), median_seconds=50)
        for task, count in wrong.items():
            report["summary"][0]["by_task"][task]["false_completions"] = count
    new["attempts"] = [{"provider": "p", "model": "m", "task": task, "seconds": seconds} for task, seconds in (("a", 3), ("b", 90))]
    row = compare(old, new)["models"][0]
    assert (row["false_completions_before"], row["false_completions_after"], row["median_seconds_after"]) == (1, 0, 3)


# Memory

def test_a_number_supports_only_what_the_user_said_it_about():
    said = "I limit lines to 80 characters in Python and 20 characters in JavaScript."
    def supported(claim, words=said):
        return _grounding(claim, None, words, (), kind="preference")[0]
    assert supported("Limits lines to 80 characters in Python")
    assert supported("Limits JavaScript to 20 characters")
    assert not supported("Limits lines to 20 characters in Python")
    assert not supported("Wants an offset of 2 hours", "I want an offset of -2 hours.")
    assert supported("Wants an offset of -2 hours", "I want an offset of minus 2 hours.")


def test_a_memory_is_dated_by_the_message_that_says_it(tmp_path):
    store = Store(tmp_path / "m.sqlite")
    ledger = Ledger(store)

    def run(conversation):
        ident = ledger.start(conversation, "ollama", "m", "chat", "g", {})["id"]
        time.sleep(0.01)
        return ident
    here, there = store.create_conversation()["id"], store.create_conversation()["id"]
    first = run(here)
    ledger.finish(first, "completed")
    between = run(there)
    last = run(here)
    item = {"kind": "preference", "scope": "user", "topic": "indentation-style"}
    assert store_auto_memories(store, [{**item, "text": "Prefers tabs over spaces"}], user_text="Thanks.",
                               earlier_user_texts=("I prefer tabs over spaces.",), earlier_run_ids=(first,),
                               run_id=last, conversation_id=here)
    with store._connection() as conn:
        assert conn.execute("SELECT run_id FROM memory_sightings").fetchone()["run_id"] == first
    # Said after that message, though it is learned from later.
    assert store_auto_memories(store, [{**item, "text": "Prefers spaces over tabs"}],
                               user_text="I prefer spaces over tabs now.", run_id=between, conversation_id=there)
    assert [found["content"] for found in store.list_memories() if not found["superseded_by"]] == ["Prefers spaces over tabs"]


def test_earlier_messages_come_with_their_runs(tmp_path):
    store = Store(tmp_path / "h.sqlite")
    runtime = Runtime(store, Toolbox(tmp_path), ScriptedProvider(lambda *_: text()), auto_memory=False)
    conversation, runs = store.create_conversation()["id"], []

    async def talk():
        for message in ("I like tea", "And what else?"):
            runs.append(runtime.start(conversation, message)["id"])
            await runtime.tasks[runs[-1]]
        await runtime.close()
    asyncio.run(talk())
    _, _, earlier, earlier_runs = runtime._extraction_context(runs[1], conversation, "And what else?", None)
    assert earlier == ("I like tea",) and earlier_runs == (runs[0],)


def test_a_saved_memory_teaches_the_size_of_vectors(tmp_path):
    class Embedder:
        model = "m"

        def embed(self, texts):
            return [[1.0, 0.0, 0.0] for _ in texts]
    store = Store(tmp_path / "v.sqlite", embedder=Embedder())
    store.add_memory("User drives a car", scope="user")
    assert store._embed_dim == 3


# Goals, leads, the monitor and the command line

def test_a_goal_asks_when_an_unfinished_step_may_have_taken_effect(tmp_path):
    goals, driver, goal = driven(tmp_path, "")
    ledger, step = driver.runtime.ledger, goals.steps(goal["id"])[0]
    run = ledger.start(goal["conversation_id"], "ollama", "test-model", "chat", "Pay", {"goal_id": goal["id"]})["id"]
    arguments = driver.runtime._logged_arguments("run_command", {"argv": ["pay", "--now"]})
    ledger.finish_step(ledger.begin_step(run, "tool", "run_command", None, arguments, mutates=True), "unknown", {"timed_out": True})
    ledger.finish(run, "incomplete", error="Out of time")
    goals.set_step(step["id"], status="running", run_id=run)
    asyncio.run(driver.advance())
    now = goals.get(goal["id"])
    assert now["status"] == "waiting" and "`pay --now`" in now["question"]
    assert [item["status"] for item in goals.steps(goal["id"])] == ["unfinished", "pending"]


def test_only_the_owners_own_tasks_may_stay_open():
    left = ["Email a.txt to Sam."]
    assert same_words("The owner still has to email a.txt to Sam", left)
    assert not same_words("Email b.txt to Sam", left) and not same_words("a.txt lacks the prices", left)


def test_a_limit_that_a_thread_cannot_keep_is_refused(tmp_path):
    with serve(tmp_path, Team(starter())) as client:
        lead = open_lead(client)
        tell(client, lead)
        thread = ended(client, lead, "done")
        for conversation in (lead, thread["conversation_id"]):
            for limit in ({"tools_allow": ["read_file"]}, {"skills_deny": ["x"]},
                          *([{"agent": "reader"}] if conversation != lead else [])):
                answer = client.post(f"/api/conversations/{conversation}/runs", json={"content": "Look", **limit})
                assert answer.status_code == 422 and next(iter(limit)) in answer.json()["detail"]


def test_work_sent_again_keeps_what_was_turned_off(tmp_path):
    with serve(tmp_path, Team(starter())) as client:
        lead = open_lead(client)
        tell(client, lead)
        thread = ended(client, lead, "done")
        body = {"content": "Look only", "allow_writes": False}
        run = tell(client, thread["conversation_id"], **body)["run"]["id"]
        leads = client.app.state.runtime.leads
        started = []
        leads.runtime.start = lambda *args, config, **_: started.append(config) or {"id": "x"}
        leads.launch({**leads.thread(thread["id"]), "retries": run, "message": "Go on"}, "Go on")
        del leads.runtime.start
        assert started[0]["allow_writes"] is False and "allow_web" not in started[0]


def test_watch_connects_again_when_an_event_is_cut_off(monkeypatch, capsys):
    whole = 'id: 4\ndata: {"id": 4, "kind": "x", "data": {}}\n\n'
    client, asked = watching(monkeypatch, [whole + 'data: {"id": 5, "ki', whole.replace("4", "5")], ["completed"] * 2)
    assert client.watch("r")["status"] == "completed" and asked == ["0", "4", "5"]
    assert capsys.readouterr().out.count('"kind"') == 2


# What the last two parts of the review found

@pytest.mark.parametrize("verdict", ("**NOT MET**: a.txt lacks the prices", "I am not sure about this."))
def test_a_goal_is_not_done_without_a_clear_verdict(tmp_path, verdict):
    provider = Worker({"steps": ["Write a.txt"], "left": ["Email a.txt to Sam."]},
                      lambda message, turn, _: use("write_file", path="a.txt", content="x") if turn == 0 else text("Wrote it."),
                      [{"step_done": True, "next": []}, *({"step_done": False, "next": []} for _ in range(6))], check=verdict)
    with serve_goals(tmp_path, provider) as client:
        assert until(client, begin(client, "Write a.txt and email it to Sam"), "waiting")["question"]
    assert says_open("__NOT MET__ - the prices") == "the prices" and says_open("All good") is None


@pytest.mark.parametrize("status", ("completed", "cancelled"))
def test_a_goal_asks_before_it_repeats_an_unclear_command(tmp_path, status):
    goals, driver, goal = driven(tmp_path, {"step_done": False, "next": ["Pay again"]})
    ledger, step = driver.runtime.ledger, goals.steps(goal["id"])[0]
    run = ledger.start(goal["conversation_id"], "ollama", "test-model", "chat", "Pay", {"goal_id": goal["id"]})["id"]
    arguments = driver.runtime._logged_arguments("run_command", {"argv": ["pay", "--now"]})
    ledger.finish_step(ledger.begin_step(run, "tool", "run_command", None, arguments, mutates=True), "unknown", {"timed_out": True})
    ledger.finish(run, status)
    goals.set_step(step["id"], status="running", run_id=run)

    async def review(*_):
        return {"step_done": False, "next": ["Pay again"]}
    driver._call = review
    asyncio.run(driver.advance())
    now = goals.get(goal["id"])
    assert now["status"] == "waiting" and "`pay --now`" in now["question"]


def test_a_new_amount_replaces_the_old_one(tmp_path):
    store = Store(tmp_path / "a.sqlite")
    item = {"kind": "fact", "scope": "user", "topic": None}
    for amount in ("1,050", "900"):
        said = f"My rent is {amount} euros."
        assert store_auto_memories(store, [{**item, "kind": "preference", "text": f"Rent is {amount} euros"}], user_text=said)
    assert [found["content"] for found in store.list_memories() if not found["superseded_by"]] == ["Rent is 900 euros"]


def test_signs_and_labels_belong_to_their_numbers():
    def supported(claim, said):
        return _grounding(claim, None, said, (), kind="preference")[0]
    assert not supported("Wants an offset of 2 hours", "I want an offset of minus two hours.")
    assert supported("Wants an offset of -2 hours", "I want an offset of minus two hours.")
    both = "My limits are Python: 80 characters, JavaScript: 20 characters."
    assert not supported("Limits Python to 20 characters", both) and supported("Limits JavaScript to 20 characters", both)
    assert not supported("Limits Python to 20 characters", "My limits are Python 80 characters JavaScript 20 characters.")
    assert supported("Office hours are from 9 to 5", "My office hours are from 9 to 5.")


def test_memories_are_saved_one_chat_at_a_time(monkeypatch):
    inside, most = [], []

    def slow(store, items):
        inside.append(1)
        most.append(len(inside))
        time.sleep(0.03)
        inside.pop()
    monkeypatch.setattr(memories, "_store_auto_memories", slow)
    workers = [threading.Thread(target=store_auto_memories, args=(None, [])) for _ in range(3)]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join()
    assert most == [1, 1, 1]


@pytest.mark.parametrize("status, window", ((422, None), (400, "8192")))
def test_a_known_window_does_not_mean_a_known_answer_length(status, window):
    asked = []

    def answer(request):
        asked.append(json.loads(request.content)["max_tokens"])
        return httpx.Response(status) if asked[-1] > 1_024 else httpx.Response(200, json={
            "choices": [{"message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}]})
    env = {"OPENAI_BASE_URL": "http://127.0.0.1:1/v1", "OPENAI_MODEL": "m", **({"OPENAI_CONTEXT_TOKENS": window} if window else {})}
    provider = Provider("openai", env=env, transport=httpx.MockTransport(answer))
    assert asyncio.run(provider.complete([{"role": "user", "content": "x"}]))["content"] == "ok"
    assert len(asked) == 2 and asked[1] == 1_024


def test_a_failure_stays_a_failure_however_short_it_is_cut():
    for budget in (300, 200, 160, 130, 110):
        for ended in ({"error": "No such file " * 40}, {"returncode": 2}, {"outcome_unknown": True}):
            assert _failed(_clip_tool_content(tool_message(**ended, **{f"f{n}": "x" * 90 for n in range(30)}, step_id="s" * 36), budget))
    assert not _failed(_clip_tool_content(tool_message(**{f"f{n}": "x" * 90 for n in range(30)}, step_id="s"), 130))


def test_an_old_summary_does_not_push_out_a_prompt_that_fits():
    messages = [{"role": "system", "content": "s"}, {"role": "user", "content": "Do it"},
                {"role": "assistant", "content": "", "tool_calls": [{"id": "1", "type": "function", "function": {
                    "name": "read_file", "arguments": "{}"}}]},
                {"role": "tool", "tool_call_id": "1", "content": "x" * 200},
                {"role": "user", "notice": True, "content": "n" * 3_300}]
    saved = {"role": "developer", "content": "", "history_summary": [{"speaker": "user", "text": "Earlier words"}]}
    for given in (messages, [saved, *messages]):
        bounded = _bound_protocol_messages(given, 4_000)
        assert bounded[-1]["content"] == "n" * 3_300 and any(item["content"] == "Do it" for item in bounded)


@pytest.mark.parametrize("name, result", (
    ("web_fetch", {"url": "https://a.example", "text": "0123456789" * 800, "next_start": 8_000}),
    ("browser_open", {"url": "https://a.example", "text": "0123456789" * 800}),
    ("read_file", {"path": "a.txt", "start_line": 1, "content": "0123456789" * 700 + "\nlast"})))
def test_text_that_was_cut_can_be_read_on(tmp_path, name, result):
    runtime, conversation, run = chat(tmp_path)

    class Tools(Toolbox):
        async def execute(self, *_):
            return dict(result)
    tools = Tools(tmp_path)
    arguments = {"path": "a.txt"} if name == "read_file" else {"url": "https://a.example"}
    whole = result.get("text") or result["content"]

    async def read():
        first = await runtime._tool(run, name, arguments, conversation, None, tools)
        cut = json.loads(_clip_tool_content(tool_message(**first), 3_000))
        shown = (cut.get("text") or cut["content"]).removesuffix("...[cut to fit]")
        assert not cut.get("next_start") and f"offset {len(shown)} " in cut["note"]
        assert ("start 8000" in cut["note"]) is ("next_start" in result)
        offset = len(shown)
        while offset is not None:
            page = await runtime._tool(run, "read_artifact", {"step_id": first["step_id"], "offset": offset}, conversation, None, tools)
            shown, offset = shown + page["text"], page["next_offset"]
        return shown
    assert asyncio.run(read()) == whole


def test_calls_that_never_ran_leave_the_run_incomplete(tmp_path):
    from horizon.profiles import resolve_profile
    one = '<tool_call>{"name": "list_files", "arguments": {}}</tool_call>\n'

    class Text(ScriptedProvider):
        profile = resolve_profile("ollama", "qwen3:4b", {})
    seen = Text(lambda turn, *_: text(one * (MAX_TEXT_CALLS + 1)) if turn == 1 else text("All read."))
    assert seen.profile.text_tool_calls

    async def go():
        store = Store(tmp_path / "t.sqlite")
        runtime = Runtime(store, Toolbox(tmp_path), seen, auto_memory=False)
        run = runtime.start(store.create_conversation()["id"], "Read", config={"budgets": {"tool_calls": MAX_TEXT_CALLS}})["id"]
        await asyncio.gather(runtime.tasks[run], return_exceptions=True)
        await runtime.close()
        return store.get_run(run)["status"]
    assert asyncio.run(go()) == "incomplete"
    said = json.dumps(seen.requests[-1])
    assert "No more calls are allowed" in said and "again in your next reply" not in said


def test_only_places_where_a_call_can_stand_are_calls():
    answer = json.dumps({"log": [{"name": "read_file", "arguments": "{bad"}], "ok": True})
    rejected = []
    assert parse_text_tool_calls(answer, READS, rejected=rejected) == ([], answer) and rejected == []
    good, bad = '{"name": "read_file", "arguments": {"path": "a"}}', '{"name": "read_file", "arguments": "{bad"}'
    for reply in (f"[{good}, {bad}]", f"<tool_call>[{good}, {bad}]</tool_call>", f"{good}\n{bad}"):
        rejected = []
        calls, _ = parse_text_tool_calls(reply, READS, rejected=rejected)
        assert len(calls) == 1 and [name for name, _ in rejected] == ["read_file"]


def test_not_done_yet_as_a_heading_is_understood():
    assert _SAID_INCOMPLETE.match("**Not done yet**\n\nThe tests fail") and _SAID_INCOMPLETE.match("Not finished")


def test_a_whole_file_stands_only_byte_for_byte(tmp_path):
    (tmp_path / "a.txt").write_bytes(b"one\r\ntwo\r\n")
    in_effect = Runtime._edit_in_effect
    assert not in_effect("write_file", {"path": "a.txt", "content": "one\ntwo\n"}, Toolbox(tmp_path))
    assert in_effect("write_file", {"path": "a.txt", "content": "one\r\ntwo\r\n"}, Toolbox(tmp_path))


def test_watch_reads_once_more_for_the_answer(monkeypatch, capsys):
    first = 'data: {"id": 4, "kind": "x", "data": {}}\n\n'
    last = 'data: {"id": 5, "kind": "run_completed", "data": {}}\n\n'
    client, asked = watching(monkeypatch, [first, last], ["completed"] * 2)
    assert client.watch("r")["status"] == "completed" and asked == ["0", "4"]
    assert "run_completed" in capsys.readouterr().out


def test_one_unreadable_mail_does_not_block_the_next(tmp_path):
    from horizon.monitoring import AgentMonitor
    from test_monitoring import FakeClient, FakeResponse, _profile
    store = Store(tmp_path / "monitor.sqlite")
    Ledger(store)
    _profile(store, "reader", ["gmail"])
    url = "https://gmail.googleapis.com/gmail/v1/users/me/messages"
    mail = FakeResponse({"payload": {"headers": []}})
    routes = {"https://oauth2.googleapis.com/token": FakeResponse({"access_token": "t"}), f"{url}/1": mail, f"{url}/3": mail,
              url: FakeResponse({"messages": [{"id": "1"}, {"id": "2"}, {"id": "3"}]}), f"{url}/2": FakeResponse(["bad"])}
    monitor = AgentMonitor(store, environ={"HORIZON_GMAIL_CLIENT_ID": "i", "HORIZON_GMAIL_CLIENT_SECRET": "s",
                                           "HORIZON_GMAIL_REFRESH_TOKEN": "r"}, client_factory=lambda **_: FakeClient(routes, []))
    asyncio.run(monitor.scan_once())
    with store._connection() as conn:
        assert {row["item_id"] for row in conn.execute("SELECT item_id FROM agent_monitor_cache")} == {"1", "3"}


def test_a_stop_keeps_a_report_that_has_just_come_in(tmp_path):
    leads, supervisor, _, thread = offline(tmp_path)
    ran(leads, thread, "completed")
    before = leads.thread(thread["id"])
    supervisor._end(thread, "done", "The report")
    with pytest.raises(ValueError):
        leads.stop(before)
    assert (leads.thread(thread["id"])["status"], leads.thread(thread["id"])["report"]) == ("done", "The report")
