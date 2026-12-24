import asyncio
import json

import pytest

from horizon.runtime import Runtime, _bound_protocol_messages
from horizon.store import Store
from horizon.tools import Toolbox
from tests.test_session_context import SessionProvider


def _seed(store, conversation, first, last, *, agent=None):
    for index in range(first, last):
        store.add_message(conversation, "user", f"Request {index}. " + "Background detail. " * 155)
        store.add_message(conversation, "assistant", f"Decision {index}: use schema V{index}.", agent)


def _summary(messages):
    return next((m["content"] for m in messages if m["role"] == "developer"
                 and "summary of omitted" in m["content"].lower()), "")


@pytest.mark.parametrize("mode", ["chat", "room", "group"])
def test_middle_summary_survives_repeated_compaction_and_restart(tmp_path, mode):
    path = tmp_path / "state" / "db.sqlite3"
    store = Store(path)
    conversation = store.create_conversation()["id"]
    opening = "Opening goal: preserve the customer migration."
    store.add_message(conversation, "user", opening)
    group = [{"name": "reviewer", "config": {}}] if mode == "group" else []
    agent = {"room": "analyst", "group": "reviewer"}.get(mode)
    _seed(store, conversation, 1, 7, agent=agent)

    async def run(current, *, parent=None, fail=False):
        requests = []

        def respond(turn, messages):
            requests.append(messages)
            if fail:
                raise RuntimeError("stop before final answer")
            return {"role": "assistant", "content": "Done."}

        provider = SessionProvider(respond)
        store = Store(path)
        runtime = Runtime(store, Toolbox(tmp_path / "workspace"), provider)
        if parent:
            item = runtime.resume(parent, member_profiles={"reviewer": {}} if group else None)
        else:
            config = {"allow_web": False, "budgets": {"context_tokens": 2100},
                      **({"agent_profiles": group} if group else {})}
            item = runtime.start(conversation, current, mode="room" if mode == "room" else "chat", config=config)
        await runtime.tasks[item["id"]]
        await runtime.close()
        assert store.get_run(item["id"])["status"] == ("failed" if fail else "completed")
        assert requests
        for messages in requests:
            joined = json.dumps(messages)
            assert opening in joined and current in joined
            recap = _summary(messages)
            assert recap and "Decision 1: use schema V1" in recap
            assert "[summary clipped]" not in recap
            if agent:
                assert f"[{agent}]" in recap
        return item["id"]

    asyncio.run(run("First follow-up"))
    view = "shared" if agent else "chat:"
    first = Store(path).history_summary(conversation, view)
    assert first and first["through_id"] and first["entries"]
    _seed(store, conversation, 7, 13, agent=agent)
    interrupted = asyncio.run(run("Recover my current goal", fail=True))
    second = Store(path).history_summary(conversation, view)
    assert second["through_id"] != first["through_id"]
    assert any("Decision 8: use schema V8" in entry["text"] for entry in second["entries"])
    asyncio.run(run("Recover my current goal", parent=interrupted))
    assert Store(path).history_summary(conversation, view) == second
    assert any(m["content"] == opening for m in Store(path).messages(conversation))


def test_small_window_keeps_opening_recent_tool_batch_and_receipts_separate():
    goal = {"role": "user", "content": "Opening goal: keep the import compatible."}
    middle = [{"role": "assistant", "content": "Decision: keep legacy column names. " + "background " * 430}]
    current = {"role": "user", "content": "Current task: check the import."}
    pair = [{"role": "assistant", "content": "", "tool_calls": [
        {"id": "a", "function": {"name": "read_file", "arguments": "{}"}},
        {"id": "b", "function": {"name": "read_file", "arguments": "{}"}}]},
        {"role": "tool", "content": "Exact result A", "tool_call_id": "a"},
        {"role": "tool", "content": "Exact result B", "tool_call_id": "b"}]
    bounded = _bound_protocol_messages([goal, *middle, current, *pair], budget=2000,
                                       status="Authoritative action receipt: exact-step-id")
    assert len(json.dumps(bounded, ensure_ascii=False)) <= 2000
    assert goal in bounded and current in bounded and bounded[-3:] == pair
    recap = _summary(bounded)
    assert "Decision: keep legacy column names" in recap
    assert "exact-step-id" not in recap and "Exact result" not in recap
    assert any("exact-step-id" in m["content"] for m in bounded if m["role"] == "developer")


def test_parallel_room_history_matches_results_to_the_right_turn_and_agent():
    from horizon.runtime_compression import transcript_messages

    def user(content):
        return {"role": "user", "content": content}

    def call(agent, name="read_file"):
        return {"role": "assistant_tool_call", "agent": agent, "content": json.dumps({
            "role": "assistant", "content": "", "tool_calls": [
                {"id": "same", "function": {"name": name, "arguments": "{}"}}]})}

    def tool(agent, content):
        return {"role": "tool", "agent": agent, "content": json.dumps({
            "role": "tool", "tool_call_id": "same", "content": content})}

    history = [user("First"), call("analyst"), call("critic"), tool("critic", "Critic result"),
               tool("analyst", "First result"), user("Second"), call("analyst"),
               call("critic", "search_past_chats"), tool("analyst", "Second result"),
               tool("critic", "not authorized in the next turn"), user("Third"), call("analyst")]
    messages = transcript_messages(history, shared=True)
    assert [m["content"] for m in messages if m["role"] == "tool"] == [
        "First result", "Critic result", "Second result"]
    assert sum(bool(m.get("tool_calls")) for m in messages) == 3

def test_room_history_excludes_untagged_tool_exchanges():
    from horizon.runtime_compression import transcript_messages

    history = [{"role": "user", "content": "Looking at a local coding project"},
               {"role": "assistant_tool_call", "content": json.dumps({"role": "assistant", "content": "",
                "tool_calls": [{"id": "local", "function": {"name": "read_file", "arguments": "{}"}}]})},
               {"role": "tool", "content": json.dumps({"role": "tool", "tool_call_id": "local",
                                                      "content": "project-only result"})}]
    assert "project-only result" not in json.dumps(transcript_messages(history, shared=True))
    assert "project-only result" in json.dumps(transcript_messages(history))


def test_context_does_not_keep_a_reply_without_its_turn():
    messages = [{"role": "user", "content": "Opening goal"},
                {"role": "user", "content": "Question too big to fit " + "x" * 4000},
                {"role": "assistant", "content": "Answer for that question"},
                {"role": "user", "content": "Current question"}]
    compacted = _bound_protocol_messages(messages, budget=2000)
    assert not any(m["role"] == "assistant" and "Answer for that question" in m["content"] for m in compacted)
    assert "Answer for that question" in _summary(compacted)


def test_context_refuses_an_active_tool_envelope_that_cannot_fit():
    from horizon.providers import ProviderLimit

    with pytest.raises(ProviderLimit, match="tool exchange"):
        _bound_protocol_messages([
            {"role": "user", "content": "Current question"},
            {"role": "assistant", "content": "", "tool_calls": [
                {"id": "x", "function": {"name": "read_file", "arguments": "x" * 2500}}]},
            {"role": "tool", "tool_call_id": "x", "content": "A result"},
        ], budget=2000)


def test_small_room_context_keeps_findings_from_both_active_agents(tmp_path):
    async def scenario():
        store = Store(tmp_path / "state" / "db.sqlite3")
        conversation = store.create_conversation()["id"]
        seen = []

        def respond(turn, messages):
            prompt = json.dumps(messages)
            if "Analyze the request carefully" in prompt:
                return {"role": "assistant", "content": "ALPHA finding " * 110}
            if "Look for risks" in prompt:
                return {"role": "assistant", "content": "BRAVO finding " * 110}
            seen.append(prompt)
            return {"role": "assistant", "content": "Done."}

        provider = SessionProvider(respond)
        provider.prompt_tokens = 1400
        runtime = Runtime(store, Toolbox(tmp_path / "workspace"), provider)
        run = runtime.start(conversation, "Discuss", mode="room",
                            config={"allow_web": False, "budgets": {"context_tokens": 2000}})["id"]
        await runtime.tasks[run]
        await runtime.close()
        assert store.get_run(run)["status"] == "completed"
        assert len(seen) == 1 and "ALPHA finding" in seen[0] and "BRAVO finding" in seen[0]

    asyncio.run(scenario())


def test_bounded_prompt_fits_after_ollama_role_translation():
    from horizon.providers import Provider

    provider = Provider("ollama", model="test")
    messages = [{"role": "user", "content": "Current question " + "u" * 3000}]
    messages.extend({"role": "developer", "content": '\n"' * 300} for _ in range(4))
    bounded = _bound_protocol_messages(messages, budget=2400, measure=provider.prompt_size)
    assert provider.prompt_size(bounded) <= 2400
    assert any("Current question" in m["content"] for m in bounded if m["role"] == "user")


def test_a_rejection_notice_does_not_displace_the_request_or_the_tool_results():
    from horizon.runtime_loop import _rejection_notice

    calls = [{"id": f"c{index}", "type": "function",
              "function": {"name": "read_file", "arguments": json.dumps({"path": f"f{index}.txt"})}}
             for index in range(3)]
    results = [{"role": "tool", "tool_call_id": f"c{index}", "content": f"RESULT{index} " + "r" * 1800}
               for index in range(3)]
    notice = _rejection_notice([("write_file", "text-form changes run only in coding tasks")])
    messages = [{"role": "system", "content": "sys"},
                {"role": "user", "content": "CONSTRAINT: keep the API stable. " + "u" * 3000},
                {"role": "assistant", "content": "", "tool_calls": calls}, *results, notice]
    bounded = _bound_protocol_messages(messages, 8000)
    assert [item["role"] for item in bounded].count("tool") == 3
    assert any(item["role"] == "user" and "CONSTRAINT" in item["content"] for item in bounded)
    assert any(item["role"] == "developer" and "write_file (" in item["content"] for item in bounded)


def _exchange(number, characters=1500):
    return [{"role": "assistant", "content": f"Step {number}", "tool_calls": [
        {"id": f"c{number}", "function": {"name": "read_file", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": f"c{number}", "content": f"result {number} " + "x" * characters}]


@pytest.mark.parametrize("nudged", [False, True])
def test_a_long_run_loses_its_oldest_exchanges_first(nudged):
    # The whole run is one user turn. Dropping it as a unit left only the newest call, so models redid their work.
    request, nudge = {"role": "user", "content": "Fix the import."}, {"role": "user", "content": "Not verified yet."}
    kept_before = 0
    for count in range(1, 41):
        messages = [{"role": "system", "content": "S"}, request]
        for number in range(count):
            messages += _exchange(number)
            if nudged and number == count - 3:
                messages.append(nudge)
        bounded = _bound_protocol_messages(messages, budget=24_000)
        assert len(json.dumps(bounded, ensure_ascii=False)) <= 24_000
        kept = [int(item["tool_call_id"][1:]) for item in bounded if item["role"] == "tool"]
        assert kept == list(range(count - len(kept), count))  # The newest ones, with no gap and in order.
        assert len(kept) >= kept_before - 2 and request in bounded  # Once it trims, it leaves room for a summary.
        assert not nudged or count < 3 or nudge in bounded
        kept_before = len(kept)
    assert kept_before >= 12


def test_short_exchanges_are_kept_past_eighteen_messages():
    messages = [{"role": "user", "content": "Go"}]
    for number in range(20):
        messages += _exchange(number, 50)
    assert _bound_protocol_messages(messages, budget=24_000) == messages
