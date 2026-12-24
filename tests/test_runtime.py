import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

import httpx

from horizon.providers import DEFAULT_OLLAMA_MODEL, Provider, ProviderError, ProviderRegistry
from horizon.runtime import MAX_CONTEXT_CHARS, Runtime, _bound_protocol_messages
from horizon.store import Store


class FakeToolbox:
    def __init__(self):
        self.executed = []

    def schemas(self):
        return [
            {"type": "function", "function": {"name": "read_file", "parameters": {"type": "object"}}},
            {"type": "function", "function": {"name": "write_file", "parameters": {"type": "object"}}},
        ]

    async def execute(self, name, arguments):
        self.executed.append((name, arguments))
        return {"ok": True, "name": name}


class QueueProvider:
    provider_id = "ollama"
    model = DEFAULT_OLLAMA_MODEL

    def __init__(self, responses):
        self.responses = list(responses)
        self.requests = []

    async def complete(self, messages, tools=None):
        self.requests.append((json.loads(json.dumps(messages)), tools))
        value = self.responses.pop(0)
        if isinstance(value, Exception):
            raise value
        return value


def assistant(content="done", tool_calls=None):
    result = {"role": "assistant", "content": content}
    if tool_calls is not None:
        result["tool_calls"] = tool_calls
    return result


def test_learning_and_runtime_share_full_credential_redaction():
    from horizon.learning import _sanitize_text as learning_redactor
    from horizon.runtime import _sanitize_text as runtime_redactor

    assert learning_redactor is runtime_redactor
    text = ("Authorization: Basic basic-secret\n"
            "Authorization: Bearer bearer-secret\n"
            "Authorization: Digest username=alice, response=digest-secret\n"
            "authorization = Custom custom-secret\n"
            "URL https://alice:password-secret@example.com/path")
    cleaned = runtime_redactor(text)
    assert "basic-secret" not in cleaned
    assert "bearer-secret" not in cleaned
    assert "digest-secret" not in cleaned and "username=alice" not in cleaned
    assert "custom-secret" not in cleaned
    assert "password-secret" not in cleaned
    assert "https://***@example.com/path" in cleaned


class ProviderTests(unittest.IsolatedAsyncioTestCase):
    async def test_profiles_redact_secrets_and_default_to_confirmed_model(self):
        registry = ProviderRegistry({"OPENAI_API_KEY": "secret"})
        self.assertEqual(registry.get_profile()["model"], DEFAULT_OLLAMA_MODEL)
        configured = ProviderRegistry({
            "HORIZON_PROVIDER": "openai", "OPENAI_MODEL": "gpt-test", "OPENAI_API_KEY": "secret"
        }).get_config()
        self.assertEqual(configured["api_key"], "********")
        self.assertNotIn("secret", json.dumps(configured))

    async def test_native_ollama_url_options_and_tool_normalization(self):
        requests = []

        def handler(request):
            requests.append(request)
            return httpx.Response(200, json={"message": {
                "role": "assistant", "content": "", "tool_calls": [{
                    "function": {"name": "read_file", "arguments": {"path": "a.txt"}}
                }]
            }, "done_reason": "stop", "done": True})

        provider = Provider(env={}, transport=httpx.MockTransport(handler))
        result = await provider.complete([{"role": "system", "content": "stable"},
                                          {"role": "developer", "content": "live receipt"},
                                          {"role": "user", "content": "read"}], tools=[])
        self.assertEqual(requests[0].url.path, "/api/chat")
        body = json.loads(requests[0].content)
        self.assertFalse(body["think"])
        self.assertEqual([item["role"] for item in body["messages"]], ["system", "user"])
        self.assertEqual(body["messages"][0]["content"], "stable")
        self.assertIn("live receipt", body["messages"][1]["content"])
        # qwen3:4b-instruct, the default, gets the small local model profile.
        self.assertEqual(body["options"], {"num_ctx": 16384, "num_predict": 2048, "temperature": 0.2})
        self.assertEqual(result["tool_calls"][0]["function"]["arguments"], '{"path": "a.txt"}')

    async def test_openai_compatible_request_bounds_tokens_and_keeps_canonical_json(self):
        requests = []

        def handler(request):
            requests.append(request)
            return httpx.Response(200, json={"choices": [{"finish_reason": "stop", "message": {
                "role": "assistant", "content": "ok", "tool_calls": [{"id": "tc1", "type": "function",
                    "function": {"name": "read_file", "arguments": {"path": "x"}}}]
            }}]})

        provider = Provider("openai", env={"OPENAI_COMPATIBLE_ENDPOINT": "http://local/v1",
                           "OPENAI_COMPATIBLE_MODEL": "local-model", "OPENAI_MAX_TOKENS": "321"},
                            transport=httpx.MockTransport(handler))
        prior = [{"role": "assistant", "content": "", "tool_calls": [{"id": "tc0", "type": "function",
                 "function": {"name": "read_file", "arguments": '{"path": "x"}'}}]}]
        result = await provider.complete(prior)
        payload = json.loads(requests[0].content)
        self.assertEqual(requests[0].url.path, "/v1/chat/completions")
        self.assertEqual(payload["max_tokens"], 321)
        self.assertEqual(payload["messages"][0]["tool_calls"][0]["function"]["arguments"], '{"path": "x"}')
        self.assertEqual(result["tool_calls"][0]["function"]["arguments"], '{"path": "x"}')

    async def test_length_without_content_is_a_failure(self):
        provider = Provider("openai", env={"OPENAI_COMPATIBLE_ENDPOINT": "http://local/v1",
                           "OPENAI_COMPATIBLE_MODEL": "local"}, transport=httpx.MockTransport(
            lambda request: httpx.Response(200, json={"choices": [{"finish_reason": "length",
                "message": {"content": None}}]})))
        with self.assertRaises(ProviderError):
            await provider.complete([])

    async def test_empty_responses_fail_and_supported_refusals_survive(self):
        empty = Provider(env={}, transport=httpx.MockTransport(lambda request: httpx.Response(
            200, json={"message": {"role": "assistant", "content": ""}, "done_reason": "stop"})))
        with self.assertRaises(ProviderError):
            await empty.complete([])
        refusal = Provider("openai", env={"OPENAI_COMPATIBLE_ENDPOINT": "http://local/v1",
                              "OPENAI_COMPATIBLE_MODEL": "local"}, transport=httpx.MockTransport(
            lambda request: httpx.Response(200, json={"choices": [{"finish_reason": "stop",
                "message": {"content": None, "refusal": "Cannot answer that."}}]})))
        self.assertEqual((await refusal.complete([]))["content"], "Cannot answer that.")


class RuntimeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.store = Store(Path(self._tmp.name) / "runtime.sqlite3")
        self.c1 = self.store.create_conversation()["id"]
        self.c2 = self.store.create_conversation()["id"]
        self.toolbox = FakeToolbox()

    def status(self, run):
        return self.store.get_run(run["id"])["status"]

    async def finish(self, runtime, run):
        task = runtime.tasks[run["id"]]
        await asyncio.gather(task, return_exceptions=True)
        await asyncio.sleep(0)

    async def test_chat_persists_messages_events_and_provider_selection(self):
        provider = QueueProvider([assistant("Hello")])
        runtime = Runtime(self.store, self.toolbox, provider)
        run = runtime.start(self.c1, "Hi")
        self.assertEqual(run["status"], "running")
        await self.finish(runtime, run)
        self.assertEqual(self.status(run), "completed")
        kinds = [item["kind"] for item in self.store.events(run["id"])]
        self.assertEqual(kinds[0], "run_started")
        self.assertEqual(kinds[-1], "run_completed")
        self.assertLess(kinds.index("model_started"), kinds.index("model_step"))
        self.assertLess(kinds.index("model_step"), kinds.index("message"))
        self.assertEqual(runtime.ledger.inputs(run["id"])["provider"], "ollama")
        message_event = next(event for event in self.store.events(run["id"]) if event["kind"] == "message")
        self.assertEqual(message_event["data"]["id"], self.store.messages(self.c1)[-1]["id"])
        self.assertFalse(runtime.tasks)

    async def test_text_reply_with_prose_cannot_dispatch_a_mutating_tool(self):
        content = ('I will create the file now.\n<tool_call>'
                   '{"name":"write_file","arguments":{"path":"note.txt","content":"unsafe"}}'
                   '</tool_call>')
        provider = QueueProvider([assistant(content), assistant("I cannot change files from text.")])
        provider.profile = SimpleNamespace(text_tool_calls=True, instructions="",
                                           budgets_for=lambda _mode: {})
        runtime = Runtime(self.store, self.toolbox, provider)
        run = runtime.start(self.c1, "Do something")
        await self.finish(runtime, run)
        self.assertEqual(self.toolbox.executed, [])
        self.assertEqual(self.status(run), "completed")
        # The refused call is not saved as the answer: the model's next reply is.
        self.assertEqual(self.store.messages(self.c1)[-1]["content"], "I cannot change files from text.")

    async def test_calls_past_the_per_reply_limit_are_reported_to_the_model(self):
        calls = [{"id": f"c{index}", "type": "function", "function": {"name": "read_file", "arguments": "{}"}}
                 for index in range(18)]
        provider = QueueProvider([assistant("", calls), assistant("done")])
        runtime = Runtime(self.store, self.toolbox, provider)
        run = runtime.start(self.c1, "Read everything", config={"budgets": {"tool_calls": 40}})
        await self.finish(runtime, run)
        self.assertEqual(self.status(run), "completed")
        self.assertEqual(len(self.toolbox.executed), 16)
        self.assertIn("The last 2 were ignored", json.dumps(provider.requests[1][0]))

    async def test_overflow_notice_is_sent_once_and_never_on_the_toolless_summary_turn(self):
        calls = [{"id": f"c{index}", "type": "function", "function": {"name": "read_file", "arguments": "{}"}}
                 for index in range(18)]
        provider = QueueProvider([assistant("", calls), assistant("", calls[:1]), assistant("done")])
        runtime = Runtime(self.store, self.toolbox, provider)
        await self.finish(runtime, runtime.start(self.c1, "Read", config={"budgets": {"tool_calls": 40}}))
        sent = ["were ignored and have no results" in json.dumps(messages) for messages, _ in provider.requests]
        self.assertEqual(sent, [False, True, False])

        provider = QueueProvider([assistant("", calls), assistant("summary")])
        runtime = Runtime(self.store, self.toolbox, provider)
        await self.finish(runtime, runtime.start(self.c2, "Read", config={"budgets": {"tool_calls": 4}}))
        self.assertIsNone(provider.requests[1][1])
        self.assertNotIn("were ignored", json.dumps(provider.requests[1][0]))

    def text_call_provider(self, *replies):
        provider = QueueProvider([assistant(reply) if isinstance(reply, str) else reply for reply in replies])
        provider.profile = SimpleNamespace(text_tool_calls=True, instructions="", budgets_for=lambda _mode: {})
        return provider

    async def test_text_call_to_a_denied_web_tool_is_refused_not_saved_as_the_answer(self):
        raw = '<tool_call>{"name":"web_fetch","arguments":{"url":"https://example.org/"}}</tool_call>'
        provider = self.text_call_provider(raw, "I cannot use the web here.")
        runtime = Runtime(self.store, self.toolbox, provider)
        run = runtime.start(self.c1, "Fetch it", config={"allow_writes": False})
        await self.finish(runtime, run)
        self.assertEqual(self.status(run), "completed")
        self.assertIn("this tool is not available in this run", json.dumps(provider.requests[1][0]))
        self.assertEqual(self.store.messages(self.c1)[-1]["content"], "I cannot use the web here.")

    async def test_long_refused_text_call_still_gets_the_refusal_retry(self):
        raw = ('<tool_call>' + json.dumps({"name": "write_file", "arguments": {"path": "a", "content": "x" * 9000}})
               + '</tool_call>')
        provider = self.text_call_provider(raw, "I cannot write files here.")
        runtime = Runtime(self.store, self.toolbox, provider)
        run = runtime.start(self.c1, "Write it")
        await self.finish(runtime, run)
        self.assertEqual((self.status(run), self.toolbox.executed), ("completed", []))
        self.assertEqual(self.store.messages(self.c1)[-1]["content"], "I cannot write files here.")

    async def test_findings_beside_a_tool_request_survive_an_exhausted_budget(self):
        call = {"id": "c", "type": "function", "function": {"name": "read_file", "arguments": "{}"}}
        provider = self.text_call_provider(
            assistant("", [call]),
            'The bug is in a.py.\n<tool_call>{"name":"read_file","arguments":{"path":"b.py"}}</tool_call>')
        runtime = Runtime(self.store, self.toolbox, provider)
        run = runtime.start(self.c1, "Find the bug", config={"budgets": {"tool_calls": 1}})
        await self.finish(runtime, run)
        self.assertEqual(self.status(run), "incomplete")
        saved = self.store.messages(self.c1)[-1]["content"]
        self.assertIn("Partial answer, not verified:\nThe bug is in a.py.", saved)
        self.assertNotIn("tool_call", saved)

    async def test_long_latest_user_request_is_kept_and_total_context_is_bounded(self):
        provider = QueueProvider([assistant("received")])
        runtime = Runtime(self.store, self.toolbox, provider)
        run = runtime.start(self.c1, "word " * 4_800)
        await self.finish(runtime, run)
        messages = provider.requests[0][0]
        self.assertEqual(messages[-1]["role"], "user")
        self.assertTrue(messages[-1]["content"])
        self.assertLessEqual(len(json.dumps(messages, ensure_ascii=False)), MAX_CONTEXT_CHARS)

    async def test_total_context_budget_includes_oversized_system_and_latest_user(self):
        messages = _bound_protocol_messages([
            {"role": "system", "content": "S" * 13_000},
            {"role": "user", "content": "U" * 15_000},
        ])
        self.assertEqual(messages[0]["role"], "system")
        self.assertEqual(messages[-1]["role"], "user")
        self.assertTrue(messages[-1]["content"])
        self.assertLessEqual(len(json.dumps(messages, ensure_ascii=False)), MAX_CONTEXT_CHARS)

    async def test_invalid_unknown_and_malformed_tool_calls_each_get_matching_response(self):
        calls = [
            {"id": "bad-json", "function": {"name": "read_file", "arguments": "{"}},
            {"id": "unknown", "function": {"name": "shell", "arguments": "{}"}},
            {"id": "bad-shape", "function": None},
        ]
        provider = QueueProvider([assistant("", calls), assistant("finished")])
        runtime = Runtime(self.store, self.toolbox, provider)
        run = runtime.start(self.c1, "go")
        await self.finish(runtime, run)
        results = [event["data"] for event in self.store.events(run["id"]) if event["kind"] == "tool_result"]
        self.assertEqual(len(results), 3)
        self.assertEqual(len({item["tool_call_id"] for item in results}), 3)
        self.assertEqual(len([m for m in provider.requests[1][0] if m["role"] == "tool"]), 3)
        self.assertEqual(self.toolbox.executed, [])

    async def test_budget_exhaustion_requests_a_final_no_tools_answer(self):
        calls = [{"id": f"tc{i}", "function": {"name": "read_file", "arguments": "{}"}}
                 for i in range(4)]
        provider = QueueProvider([assistant("", calls), assistant("Summary")])
        runtime = Runtime(self.store, self.toolbox, provider)
        run = runtime.start(self.c1, "inspect", config={"budgets": {"tool_calls": 4}})
        await self.finish(runtime, run)
        self.assertEqual(len(self.toolbox.executed), 4)
        self.assertIsNone(provider.requests[1][1])
        self.assertIn("tool_budget_exhausted", [event["kind"] for event in self.store.events(run["id"])])
        self.assertIn("Summary", [m["content"] for m in self.store.messages(self.c1) if m["role"] == "assistant"])

    async def test_budget_finalization_keeps_result_pairs_with_bounded_argument_previews(self):
        calls = [{"id": f"tc{i}", "function": {"name": "read_file",
                  "arguments": json.dumps({"path": "dir " * 2_500})}} for i in range(4)]
        provider = QueueProvider([assistant("", calls), assistant("Summary")])
        runtime = Runtime(self.store, self.toolbox, provider)
        run = runtime.start(self.c1, "inspect", config={"budgets": {"tool_calls": 4}})
        await self.finish(runtime, run)
        self.assertEqual(len(provider.requests), 2)
        final_messages = provider.requests[-1][0]
        self.assertLessEqual(len(json.dumps(final_messages, ensure_ascii=False)), MAX_CONTEXT_CHARS)
        tool_ids = [m["tool_call_id"] for m in final_messages if m["role"] == "tool"]
        assistant_ids = [call["id"] for m in final_messages if m.get("tool_calls") for call in m["tool_calls"]]
        self.assertEqual(len(tool_ids), len(calls))
        self.assertEqual(tool_ids, assistant_ids)
        self.assertIn("omitted from historical arguments", json.dumps(final_messages))
        self.assertEqual(len(self.toolbox.executed), 4)
        self.assertEqual(self.status(run), "completed")

    async def test_empty_fake_provider_response_fails_run_without_empty_message(self):
        provider = QueueProvider([assistant("")])
        runtime = Runtime(self.store, self.toolbox, provider)
        run = runtime.start(self.c1, "question")
        await self.finish(runtime, run)
        self.assertEqual(self.status(run), "failed")
        self.assertFalse([message for message in self.store.messages(self.c1) if message["role"] == "assistant"])

    async def test_room_agents_run_parallel_then_synthesizer_sees_contributions(self):
        class RoomProvider(QueueProvider):
            async def complete(inner, messages, tools=None):
                inner.requests.append((json.loads(json.dumps(messages)), tools))
                role = "\n".join(item["content"] for item in messages if item["role"] == "developer")
                if "Analyze the request" in role:
                    return assistant("analysis result")
                if "Look for risks" in role:
                    return assistant("critic result")
                return assistant("combined")

        provider = RoomProvider([])
        runtime = Runtime(self.store, self.toolbox, provider)
        run = runtime.start(self.c1, "Discuss", mode="room")
        await self.finish(runtime, run)
        synthesis_messages = provider.requests[-1][0]
        joined = json.dumps(synthesis_messages)
        self.assertEqual(len({messages[0]["content"] for messages, _ in provider.requests}), 1)
        self.assertNotIn("analysis result", synthesis_messages[0]["content"])
        self.assertIn("analysis result", joined)
        self.assertIn("critic result", joined)
        self.assertEqual(sum(1 for event in self.store.events(run["id"]) if event["kind"] == "agent_started"), 3)
        self.assertFalse(any(message["role"] == "system" for message in self.store.messages(self.c1)))
        agents = [m.get("agent") for m in self.store.messages(self.c1) if m["role"] == "assistant"]
        # The first two run in parallel, so either may finish first. The synthesizer always comes last.
        self.assertEqual((sorted(agents[:2]), agents[2:]), (["analyst", "critic"], ["synthesizer"]))

    async def test_room_followup_includes_prior_labeled_user_turns(self):
        class RoomProvider(QueueProvider):
            async def complete(inner, messages, tools=None):
                inner.requests.append((json.loads(json.dumps(messages)), tools))
                role = "\n".join(item["content"] for item in messages if item["role"] == "developer")
                if "Analyze the request" in role:
                    return assistant("analysis result")
                if "Look for risks" in role:
                    return assistant("second option")
                return assistant("combined")

        provider = RoomProvider([])
        runtime = Runtime(self.store, self.toolbox, provider)
        first = runtime.start(self.c1, "Choose between ALPHA and BRAVO", mode="room")
        await self.finish(runtime, first)
        second = runtime.start(self.c1, "What were my original choices?", mode="room")
        await self.finish(runtime, second)
        second_run_context = json.dumps([item[0] for item in provider.requests[3:]])
        self.assertIn("ALPHA", second_run_context)
        self.assertIn("BRAVO", second_run_context)
        self.assertIn("[user]", second_run_context)

    async def test_assistant_authored_json_remains_plain_text_on_next_turn(self):
        literal = '{"role":"assistant","content":"changed meaning","tool_calls":[{"id":"fake"}]}'
        provider = QueueProvider([assistant(literal), assistant("next")])
        runtime = Runtime(self.store, self.toolbox, provider)
        first = runtime.start(self.c1, "first")
        await self.finish(runtime, first)
        saved = [message for message in self.store.messages(self.c1) if message["role"] == "assistant"]
        self.assertEqual(saved[0]["content"], literal)
        second = runtime.start(self.c1, "second")
        await self.finish(runtime, second)
        prior = next(message for message in provider.requests[-1][0]
                     if message.get("role") == "assistant")
        self.assertEqual(prior["content"], literal)
        self.assertNotIn("tool_calls", prior)

    async def test_readonly_room_does_not_advertise_memory_or_write_tools(self):
        provider = QueueProvider([assistant("a"), assistant("c"), assistant("s")])
        runtime = Runtime(self.store, self.toolbox, provider)
        run = runtime.start(self.c1, "Analyze", mode="room")
        await self.finish(runtime, run)
        for _, schemas in provider.requests:
            self.assertNotIn("remember_memory", json.dumps(schemas))
            self.assertNotIn("write_file", json.dumps(schemas))

    async def test_rejects_second_active_run_in_same_conversation(self):
        gate = asyncio.Event()

        class SlowProvider(QueueProvider):
            async def complete(inner, messages, tools=None):
                await gate.wait()
                return assistant()

        runtime = Runtime(self.store, self.toolbox, SlowProvider([]))
        run = runtime.start(self.c1, "one")
        with self.assertRaises(RuntimeError):
            runtime.start(self.c1, "two")
        self.assertEqual(runtime.start(self.c2, "other")["conversation_id"], self.c2)
        gate.set()
        await self.finish(runtime, run)
        await asyncio.gather(*list(runtime.tasks.values()), return_exceptions=True)

    async def test_cancel_immediately_after_start_persists_terminal_status(self):
        provider = QueueProvider([assistant("unused")])
        runtime = Runtime(self.store, self.toolbox, provider)
        run = runtime.start(self.c1, "cancel")
        self.assertTrue(runtime.cancel(run["id"]))
        await self.finish(runtime, run)
        self.assertEqual(self.status(run), "cancelled")
        self.assertEqual([event["kind"] for event in self.store.events(run["id"])].count("run_cancelled"), 1)


def test_shared_redactor_covers_connection_urls_and_keeps_context():
    from horizon.redaction import sanitize_text
    assert "p4ss" not in sanitize_text("postgres://admin:p4ss@db:5432/app")
    assert "hunter2" not in sanitize_text("git clone https://bob:hunter2@github.com/a/b")
    curl = sanitize_text('curl -H "Authorization: Basic dXNlcjpwYXNz" https://api.example.com/x')
    assert "dXNlcjpwYXNz" not in curl and "https://api.example.com/x" in curl
    assert sanitize_text("see https://example.com/?a=b@c") == "see https://example.com/?a=b@c"
