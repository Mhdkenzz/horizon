import asyncio
import json

import pytest
from fastapi.testclient import TestClient

from horizon.api import create_app
from horizon.providers import Provider
from horizon.runtime import Runtime
from horizon.store import Store
from horizon.tools import Toolbox


class SearchProvider(Provider):
    provider_id = model = "test"

    def __init__(self, scope=None, *, stop=False):
        self.scope, self.stop, self.requests = scope, stop, []

    async def complete(self, messages, tools=None, model=None):
        self.requests.append((messages, tools))
        if self.stop:
            raise ValueError("stopped")
        latest = next((row for row in reversed(messages) if row["role"] in {"user", "tool"}), {})
        if latest.get("role") == "tool":
            return {"role": "assistant", "content": "Done."}
        args = {"query": "umbrella"}
        if self.scope is not None:
            args["scope"] = self.scope
        return {"role": "assistant", "tool_calls": [{"function": {
            "name": "search_past_chats", "arguments": json.dumps(args)}}]}

    def schema(self):
        return next((item["function"] for item in self.requests[0][1] or []
                     if item["function"]["name"] == "search_past_chats"), None)

    def reply(self):
        return json.loads(next(row["content"] for row in reversed(self.requests[-1][0]) if row["role"] == "tool"))


def fixtures(tmp_path):
    store = Store(tmp_path / "state" / "db.sqlite3")
    first = store.create_conversation(title="first")["id"]
    second = store.create_conversation(title="second")["id"]
    store.add_message(first, "user", "local umbrella")
    store.add_message(first, "tool", "ineligible tool umbrella")
    store.add_message(second, "assistant", "other umbrella")
    return store, Toolbox(tmp_path / "workspace"), first, second


@pytest.mark.parametrize("text", ["Do not search past chats for umbrella.",
    'She said "search my past chats for umbrella".', "Search earlier room conversations for umbrella.",
    "Search my past chats for umbrella."])
def test_free_text_never_authorizes_search(tmp_path, text):
    store, toolbox, first, _ = fixtures(tmp_path)
    provider = SearchProvider("conversation")

    async def run():
        runtime = Runtime(store, toolbox, provider)
        run_id = runtime.start(first, text)["id"]
        assert "error" in await runtime._execute_tool("search_past_chats", {"query": "umbrella"}, first, toolbox, run_id=run_id)
        await runtime.tasks[run_id]
        await runtime.close()

    asyncio.run(run())
    assert provider.schema() is None
    assert "error" in provider.reply()


def test_structured_search_is_bounded_to_granted_conversation_and_prior_turns(tmp_path):
    store, toolbox, first, second = fixtures(tmp_path)
    provider = SearchProvider()
    store.add_message(first, "assistant", "umbrella " + "x" * 4000)

    async def run():
        runtime = Runtime(store, toolbox, provider)
        run_id = runtime.start(first, "current invocation umbrella", past_chat_search={})["id"]
        for conversation, args in [(first, {"scope": "user"}), (second, {})]:
            assert "error" in await runtime._execute_tool("search_past_chats", {"query": "umbrella", **args}, conversation, toolbox, run_id=run_id)
        await runtime.tasks[run_id]
        await runtime.close()
        assert store.get_run(run_id)["status"] == "completed"

    asyncio.run(run())
    assert provider.schema()["parameters"]["properties"]["scope"]["enum"] == ["conversation"]
    assert [hit["content"][:20] for hit in provider.reply()["matches"]] == ["umbrella " + "x" * 11, "local umbrella"]
    assert all(len(hit["content"]) <= 500 for hit in provider.reply()["matches"])
    assert not any("local umbrella" in row["content"] for row in store.messages(first) if row["role"] == "tool")


def test_owner_scope_requires_local_owner_request_and_excludes_other_contexts(tmp_path):
    store, toolbox, first, _ = fixtures(tmp_path)
    provider = SearchProvider("user")
    for mode, text in (("agent_room", "room umbrella"), ("coding", "coding umbrella"), ("chat", "archived umbrella")):
        conversation = store.create_conversation(title=text, mode=mode)["id"]
        store.add_message(conversation, "user", text)
        if mode == "chat":
            store._transaction(lambda c: c.execute("INSERT INTO archived_conversations VALUES (?)", (conversation,)))
    runtime = Runtime(store, toolbox, provider)
    with pytest.raises(ValueError, match="owner"):
        runtime.start(first, "umbrella", past_chat_search={"scope": "user"})
    app = create_app(store.path, toolbox.workspace, runtime=runtime)
    path = f"/api/conversations/{first}/runs"
    body = {"content": "current umbrella", "past_chat_search": {"scope": "user"}}
    with TestClient(app, base_url="http://localhost") as client:
        assert client.post(path, json=body, headers={"Origin": "https://not-owner.test"}).status_code == 403
        assert client.post(path, json={**body, "mode": "agent_room"}).status_code == 422
        result = client.post(path, json=body)
        assert result.status_code < 300, result.text
        run_id = result.json()["run"]["id"]
        assert client.get(f"/api/runs/{run_id}/events").status_code == 200
        assert client.post(path, json={"content": "try room", "mode": "agent_room"}).status_code == 422
    assert {hit["content"] for hit in provider.reply()["matches"]} == {"local umbrella", "other umbrella"}


def test_resume_requires_fresh_structured_grant(tmp_path):
    store, toolbox, first, _ = fixtures(tmp_path)
    provider = SearchProvider(stop=True)

    async def run():
        runtime = Runtime(store, toolbox, provider)
        parent = runtime.start(first, "search umbrella", past_chat_search={})["id"]
        await runtime.tasks[parent]
        assert provider.schema()
        provider.requests.clear()
        child = runtime.resume(parent)["id"]
        await runtime.tasks[child]
        assert provider.schema() is None
        provider.requests.clear()
        fresh = runtime.resume(child, past_chat_search={})["id"]
        await runtime.tasks[fresh]
        assert provider.schema()
        await runtime.close()

    asyncio.run(run())


def test_api_resume_requires_a_fresh_local_owner_request(tmp_path):
    store, toolbox, first, _ = fixtures(tmp_path)
    provider = SearchProvider("user", stop=True)
    app = create_app(store.path, toolbox.workspace, runtime=Runtime(store, toolbox, provider))
    body = {"content": "Find the umbrella", "past_chat_search": {"scope": "user"}}
    with TestClient(app, base_url="http://localhost") as client:
        run_path = f"/api/conversations/{first}/runs"
        assert client.post(run_path, json={**body, "past_chat_search": {"scope": "room"}}).status_code == 422
        assert client.post(run_path, json={**body, "past_chat_search": None}).status_code == 422
        first_run = client.post(run_path, json=body).json()["run"]["id"]
        assert client.get(f"/api/runs/{first_run}/events").status_code == 200
        assert provider.schema()
        provider.requests.clear()
        child = client.post(f"/api/runs/{first_run}/resume").json()["run"]["id"]
        assert client.get(f"/api/runs/{child}/events").status_code == 200
        assert provider.schema() is None
        provider.requests.clear()
        resume = f"/api/runs/{child}/resume"
        grant = {"past_chat_search": {"scope": "user"}}
        assert client.post(resume, json=grant, headers={"Origin": "https://not-owner.test"}).status_code == 403
        fresh = client.post(resume, json=grant).json()["run"]["id"]
        assert client.get(f"/api/runs/{fresh}/events").status_code == 200
        assert provider.schema()["parameters"]["properties"]["scope"]["enum"] == ["user"]


def test_cancelled_turn_immediately_loses_grant(tmp_path):
    store, toolbox, first, _ = fixtures(tmp_path)

    async def run():
        runtime = Runtime(store, toolbox, SearchProvider())
        run_id = runtime.start(first, "search umbrella", past_chat_search={})["id"]
        assert runtime.cancel(run_id)
        result = await runtime._execute_tool("search_past_chats", {"query": "umbrella"}, first, toolbox, run_id=run_id)
        assert "error" in result
        await asyncio.gather(runtime.tasks[run_id], return_exceptions=True)
        assert run_id not in runtime._past_chat_search_authorized
        await runtime.close()

    asyncio.run(run())

def test_owner_search_excludes_one_off_agents_and_centers_late_matches(tmp_path):
    from horizon.ledger import Ledger

    store, _, personal, _ = fixtures(tmp_path)
    agent_chat = store.create_conversation()["id"]
    ledger = Ledger(store)
    run = ledger.start(agent_chat, "test", "test", "chat", "agent-only umbrella", {"agent_profile": "reviewer"})
    ledger.finish(run["id"], "completed")
    store.add_message(personal, "assistant", "Filler. " * 100 + "Late umbrella marker.")
    hits = store.search_past_chats("umbrella", scope="user", conversation_id=personal,
                                  through_rowid=store.past_chat_boundary())
    assert not store.allows_owner_history(agent_chat)
    assert all(hit["conversation_id"] != agent_chat for hit in hits)
    assert any("Late umbrella marker" in hit["content"] for hit in hits)

    owner_run = ledger.start(personal, "test", "test", "chat", "search", {})
    step = ledger.begin_step(owner_run["id"], "tool", "search_past_chats", None, {"scope": "user"})
    ledger.finish_step(step, "succeeded", {"count": 1})
    ledger.finish(owner_run["id"], "completed")
    with pytest.raises(ValueError, match="owner-wide"):
        ledger.start(personal, "test", "test", "chat", "share with reviewer", {"agent_profile": "reviewer"})