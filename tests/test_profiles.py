import asyncio
import json
import time

import httpx
import pytest

from horizon.evaluation import evaluate, load_suite, select_tasks
from horizon.profiles import SMALL_MODEL_GUIDANCE, model_billions, resolve_profile
from horizon.providers import Provider, ProviderError, ProviderRegistry
from horizon.textcalls import MAX_TEXT_CALLS, parse_text_tool_calls
from test_ade import bubblewrap, text  # noqa: F401  (fixture)

TOOLS = {"read_file", "replace_text", "run_verification", "check_criterion"}


@pytest.mark.parametrize("model,size", [("qwen3:4b-instruct", 4), ("llama3.2:3b", 3), ("phi4-mini:3.8b", 3.8),
                                        ("qwen2.5-coder:32b-instruct-q4_K_M", 32), ("mistral:latest", None),
                                        ("gemma3:1b-it-qat", 1)])
def test_model_sizes_are_read_from_ollama_tags(model, size):
    assert model_billions(model) == size


def test_builtin_profiles_fit_the_kind_of_model():
    small = resolve_profile("ollama", "qwen3:4b-instruct")
    assert small.name == "ollama-small" and small.text_tool_calls and small.instructions == SMALL_MODEL_GUIDANCE
    assert small.timeout == 900 and small.context_tokens == 16384 and small.output_tokens == 2048
    assert resolve_profile("ollama", "qwen2.5-coder:32b").name == "ollama"
    assert not resolve_profile("ollama", "qwen2.5-coder:32b").instructions
    codex = resolve_profile("codex", "gpt-5")
    assert codex.name == "codex" and codex.timeout == 600 and not codex.text_tool_calls and codex.budgets_for("coding")["context_tokens"]
    assert resolve_profile("openai", "anything").describe()["name"] == "default"
    assert small.budgets_for("chat") == {"seconds": 900}


def test_only_small_models_confirm_shared_checks_unless_overridden(tmp_path):
    assert resolve_profile("ollama", "qwen3:4b").describe()["confirm_shared_checks"] is True
    assert resolve_profile("ollama", "qwen3:32b").describe()["confirm_shared_checks"] is False
    path = tmp_path / "profiles.json"
    path.write_text(json.dumps([{"provider": "ollama", "confirm_shared_checks": False}]))
    assert not resolve_profile("ollama", "qwen3:4b", {"HORIZON_MODEL_PROFILES": str(path)}).confirm_shared_checks


def test_stop_nudges_default_to_two_and_can_be_overridden(tmp_path):
    assert resolve_profile("ollama", "qwen3:4b").stop_nudges == 2
    path = tmp_path / "profiles.json"
    path.write_text(json.dumps([{"provider": "ollama", "stop_nudges": 0}]))
    assert resolve_profile("ollama", "qwen3:4b", {"HORIZON_MODEL_PROFILES": str(path)}).stop_nudges == 0


def test_profile_file_overrides_builtin_settings(tmp_path):
    path = tmp_path / "profiles.json"
    path.write_text(json.dumps([{"provider": "ollama", "model": "qwen3:*", "name": "qwen", "timeout": 600,
                                 "budgets": {"chat": {"tool_calls": 8}}}]))
    env = {"HORIZON_MODEL_PROFILES": str(path)}
    profile = resolve_profile("ollama", "qwen3:4b-instruct", env)
    # Fields the entry leaves out keep their built-in values.
    assert (profile.name, profile.timeout, profile.context_tokens, profile.text_tool_calls) == ("qwen", 600, 16384, True)
    assert profile.budgets_for("chat") == {"seconds": 900, "tool_calls": 8}
    assert resolve_profile("ollama", "llama3.2:3b", env).name == "ollama-small"
    provider = Provider("ollama", model="qwen3:4b-instruct", env=env)
    assert provider.timeout == 600
    assert Provider("ollama", model="qwen3:4b-instruct", env=env, timeout=45).timeout == 45


@pytest.mark.parametrize("entry,message", [
    ({"model": "*"}, "provider"), ({"provider": "ollama", "speed": 1}, "unknown"),
    ({"provider": "ollama", "timeout": 0}, "timeout"), ({"provider": "ollama", "temperature": 3}, "temperature"),
    ({"provider": "ollama", "budgets": {"chat": {"tool_calls": 999}}}, "tool_calls"),
    ({"provider": "ollama", "budgets": {"room": {}}}, "budgets"),
    ({"provider": "ollama", "stop_nudges": -1}, "stop_nudges"),
    ({"provider": "ollama", "confirm_shared_checks": 1}, "confirm_shared_checks"),
])
def test_bad_profile_files_are_rejected(tmp_path, entry, message):
    path = tmp_path / "profiles.json"
    path.write_text(json.dumps([entry]))
    with pytest.raises(ValueError, match=message):
        resolve_profile("ollama", "x", {"HORIZON_MODEL_PROFILES": str(path)})


def test_ollama_requests_use_the_profile_window():
    bodies = []

    def handler(request):
        bodies.append(json.loads(request.content))
        return httpx.Response(200, json={"message": {"role": "assistant", "content": "hi"}, "done": True})

    provider = Provider("ollama", model="mistral-large:123b", env={}, transport=httpx.MockTransport(handler))
    asyncio.run(provider.complete([{"role": "user", "content": "x"}]))
    assert bodies[0]["options"] == {"num_ctx": 16384, "num_predict": 2048}
    assert provider.prompt_tokens == 16384 - 2048 and provider.get_profile()["model_profile"]["name"] == "ollama"


def test_openai_requests_use_the_profile_limits(tmp_path):
    bodies = []

    def handler(request):
        bodies.append(json.loads(request.content))
        return httpx.Response(200, json={"choices": [{"message": {"role": "assistant", "content": "hi"}}]})

    path = tmp_path / "profiles.json"
    path.write_text(json.dumps([{"provider": "openai", "model": "m", "context_tokens": 4096, "output_tokens": 128}]))
    env = {"OPENAI_MODEL": "m", "OPENAI_API_KEY": "k", "HORIZON_MODEL_PROFILES": str(path)}
    provider = Provider("openai", env=env, transport=httpx.MockTransport(handler))
    asyncio.run(provider.complete([{"role": "user", "content": "x"}]))
    assert bodies[0]["max_tokens"] == 128 and provider.prompt_tokens == 4096 - 128


def test_a_model_override_uses_that_models_settings():
    bodies, timeouts = [], []

    def handler(request):
        bodies.append(json.loads(request.content))
        timeouts.append(request.extensions["timeout"]["read"])
        return httpx.Response(200, json={"message": {"role": "assistant", "content": "hi"}, "done": True})

    transport = httpx.MockTransport(handler)
    provider = Provider("ollama", model="mistral-large:123b", env={}, transport=transport)
    asyncio.run(provider.complete([{"role": "user", "content": "x"}], model="qwen3:4b-instruct"))
    assert bodies[0]["options"]["temperature"] == 0.2 and timeouts[0] == 900
    fixed = Provider("ollama", model="mistral-large:123b", env={}, timeout=45, transport=transport)
    asyncio.run(fixed.complete([{"role": "user", "content": "x"}], model="qwen3:4b-instruct"))
    assert timeouts[1] == 45 and bodies[1]["options"]["temperature"] == 0.2


@pytest.mark.parametrize("content,expected,rest", [
    ('<tool_call>\n{"name": "read_file", "arguments": {"path": "a.py"}}\n</tool_call>', [("read_file", {"path": "a.py"})], ""),
    ('Let me look.\n<tool_call>{"name": "read_file", "arguments": "{\\"path\\": \\"b\\"}"}</tool_call>',
     [("read_file", {"path": "b"})], "Let me look."),
    ('```json\n{"name": "replace_text", "parameters": {"path": "c", "before": "a", "after": "b"}}\n```',
     [("replace_text", {"path": "c", "before": "a", "after": "b"})], ""),
    ('{"function": {"name": "read_file", "arguments": {"path": "d"}}}', [("read_file", {"path": "d"})], ""),
    ('[{"name": "read_file", "arguments": {"path": "e"}}, {"name": "read_file", "arguments": {"path": "f"}}]',
     [("read_file", {"path": "e"}), ("read_file", {"path": "f"})], ""),
    # An unclosed tag at the end of a reply is still a call.
    ('<tool_call>{"name": "read_file", "arguments": {"path": "g"}}', [("read_file", {"path": "g"})], ""),
])
def test_text_tool_calls_are_recovered(content, expected, rest):
    calls, remaining = parse_text_tool_calls(content, TOOLS)
    assert [(call["function"]["name"], json.loads(call["function"]["arguments"])) for call in calls] == expected
    assert remaining == rest and all(call["type"] == "function" and call["id"] for call in calls)


def test_text_tool_call_parser_bounds_and_handles_deep_json():
    nested = "[" * 5_000 + "0" + "]" * 5_000
    assert parse_text_tool_calls(nested, TOOLS) == ([], nested)
    oversized = '{"name":"read_file","arguments":{}}' + " " * 100_000
    assert parse_text_tool_calls(oversized, TOOLS) == ([], oversized)


def test_text_tool_call_parser_keeps_calls_inside_invalid_or_truncated_lists():
    call = '{"name": "read_file", "arguments": {"path": "a"}}'
    for content in ("[" + call + ",]", "[" + call):
        calls, _ = parse_text_tool_calls(content, TOOLS)
        assert [item["function"]["name"] for item in calls] == ["read_file"]


def test_text_tool_call_parser_is_linear_on_malformed_input():
    import time
    started = time.monotonic()
    for content in ("[1," * 33_000 + "x", '[{"a":' * 16_000 + "x", "[" * 99_000, "{" * 99_000):
        parse_text_tool_calls(content, TOOLS)
    assert time.monotonic() - started < 5


@pytest.mark.parametrize("content", [
    "Done. The fix is in calc.py.",
    'The config looks like {"name": "read_file", "arguments": {"path": "x"}} in the docs.',  # JSON inside prose.
    '{"name": "shell", "arguments": {"cmd": "rm -rf /"}}',  # Untagged, and not an exposed tool.
    '```json\n{"ok": true, "data": [1, 2]}\n```',  # An answer that happens to be JSON.
    '<tool_call>not json</tool_call>',
    # Example calls shown in a final answer are not run.
    'Fixed. To check it yourself, call:\n```json\n{"name": "read_file", "arguments": {"path": "calc.py"}}\n```',
    '```python\nwrite_file = {"name": "write_file", "arguments": {"path": "x", "content": ""}}\n```',
    'Example: <tool_call>{"name": "read_file", "arguments": {"path": "x"}}</tool_call>',
    'Quoted: "<tool_call>{"name": "read_file", "arguments": {"path": "x"}}</tool_call>"',
    '```json\n{"name": "read_file", "arguments": {"path": "a"}}\n```\nThen ```json\n{"name": "read_file"}\n```',
])
def test_ordinary_answers_are_not_mistaken_for_calls(content):
    assert parse_text_tool_calls(content, TOOLS) == ([], content)


def test_quoted_tagged_examples_are_neither_run_nor_removed():
    example = 'Use it like ```\n<tool_call>{"name": "write_file", "arguments": {"path": "x"}}</tool_call>\n```'
    inline = 'or `<tool_call>{"name": "write_file", "arguments": {}}</tool_call>`.'
    assert parse_text_tool_calls(example, TOOLS) == ([], example)
    assert parse_text_tool_calls(inline, TOOLS) == ([], inline)
    labeled = 'Example: <tool_call>{"name": "read_file", "arguments": {"path": "x"}}</tool_call>'
    assert parse_text_tool_calls(labeled, TOOLS) == ([], labeled)
    broken = '<tool_call>not json</tool_call>'
    real = '<tool_call>{"name": "read_file", "arguments": {"path": "a"}}</tool_call>'
    calls, remaining = parse_text_tool_calls(f"{example}\n{broken}\n{real}\nDone.", TOOLS)
    assert [call["function"]["name"] for call in calls] == ["read_file"]
    # Only the block that became a call is removed; the example and the unparsable block stay.
    assert remaining == f"{example}\n{broken}\n\nDone."


def test_tagged_envelope_rejects_trailing_json_and_prose():
    content = '<tool_call>{"name":"read_file","arguments":{"path":"a"}} then {"name":"read_file","arguments":{"path":"b"}}</tool_call>'
    assert parse_text_tool_calls(content, TOOLS) == ([], content)


def test_tagged_array_envelope_recovers_only_call_objects():
    content = '<tool_call>[{"name":"read_file","arguments":{"path":"a"}},{"name":"read_file","arguments":{"path":"b"}}]</tool_call>'
    calls, remaining = parse_text_tool_calls(content, TOOLS)
    assert [json.loads(call["function"]["arguments"]) for call in calls] == [{"path": "a"}, {"path": "b"}]
    assert remaining == ""


def test_text_mutations_require_one_clean_envelope():
    tools = {"read_file", "write_file"}
    mutating = {"write_file"}
    clean = '<tool_call>{"name":"write_file","arguments":{"path":"x","content":"y"}}</tool_call>'
    prose = 'I will create the file now.\n' + clean
    salvaged = '[{"name":"write_file","arguments":{"path":"x","content":"y"}},]'
    calls, _ = parse_text_tool_calls(clean, tools, mutating_tools=mutating, coding_run=True)
    assert [call["function"]["name"] for call in calls] == ["write_file"]
    rejected = []
    assert parse_text_tool_calls(prose, tools, mutating_tools=mutating, coding_run=True,
                                 rejected=rejected) == ([], prose)
    assert parse_text_tool_calls(salvaged, tools, mutating_tools=mutating, coding_run=True,
                                 rejected=rejected) == ([], salvaged)
    assert [name for name, _ in rejected] == ["write_file", "write_file"]


def test_text_mutations_outside_coding_tasks_are_not_run_and_are_reported():
    tools = {"read_file", "write_file"}
    write = '<tool_call>{"name":"write_file","arguments":{"path":"x","content":"y"}}</tool_call>'
    fenced = '```json\n{"name": "write_file", "arguments": {"path": "x", "content": "y"}}\n```'
    for content in (write, fenced):
        rejected = []
        assert parse_text_tool_calls(content, tools, mutating_tools={"write_file"}, rejected=rejected) == ([], content)
        assert [name for name, _ in rejected] == ["write_file"]
    # Reads are not affected by where the run is.
    read = '<tool_call>{"name":"read_file","arguments":{"path":"x"}}</tool_call>'
    calls, _ = parse_text_tool_calls(read, tools, mutating_tools={"write_file"})
    assert [call["function"]["name"] for call in calls] == ["read_file"]


def test_text_tool_call_closing_tag_inside_a_json_string_is_part_of_the_call():
    content = ('Reading it.\n<tool_call>{"name": "read_file", "arguments": {"path": "a</tool_call>b"}}</tool_call>\n'
               'Done.')
    calls, remaining = parse_text_tool_calls(content, TOOLS)
    assert [json.loads(call["function"]["arguments"]) for call in calls] == [{"path": "a</tool_call>b"}]
    assert remaining == "Reading it.\n\nDone."
    # A closing tag inside a string of a call that is never closed is still part of its value.
    unclosed = '<tool_call>{"name": "read_file", "arguments": {"path": "c</tool_call>d"}}'
    calls, _ = parse_text_tool_calls(unclosed, TOOLS)
    assert [json.loads(call["function"]["arguments"]) for call in calls] == [{"path": "c</tool_call>d"}]


def test_text_call_mixing_a_read_and_a_rejected_write_reports_the_write():
    tools = {"read_file", "write_file"}
    read = '<tool_call>{"name": "read_file", "arguments": {"path": "a"}}</tool_call>'
    write = '<tool_call>{"name": "write_file", "arguments": {"path": "a", "content": "x"}}</tool_call>'
    rejected = []
    calls, remaining = parse_text_tool_calls(f"{read}\n{write}", tools, mutating_tools={"write_file"},
                                             rejected=rejected)
    assert [call["function"]["name"] for call in calls] == ["read_file"]
    assert [name for name, _ in rejected] == ["write_file"] and remaining == ""
    # In a coding task the write still needs the reply to be that call alone, so it is reported here too.
    rejected = []
    calls, _ = parse_text_tool_calls(f"{read}\n{write}", tools, mutating_tools={"write_file"}, coding_run=True,
                                     rejected=rejected)
    assert [call["function"]["name"] for call in calls] == ["read_file"]
    assert [name for name, _ in rejected] == ["write_file"]


def test_tagged_unexposed_tool_call_is_inert():
    content = '<tool_call>{"name":"shell","arguments":{"cmd":"ls"}}</tool_call>'
    assert parse_text_tool_calls(content, TOOLS) == ([], content)


def test_a_batch_in_one_envelope_is_not_a_sole_mutation():
    tools = {"read_file", "replace_text"}
    edit = '{"name": "replace_text", "arguments": {"path": "a", "before": "x", "after": "y"}}'
    read = '{"name": "read_file", "arguments": {"path": "a"}}'
    batch = f"<tool_call>[{edit}, {edit}]</tool_call>"
    rejected = []
    assert parse_text_tool_calls(batch, tools, mutating_tools={"replace_text"}, coding_run=True,
                                 rejected=rejected) == ([], batch)
    assert [name for name, _ in rejected] == ["replace_text", "replace_text"]
    # A bare array holding a read and an edit runs the read only; the edit waits for a reply of its own.
    rejected = []
    calls, _ = parse_text_tool_calls(f"[{read}, {edit}]", tools, mutating_tools={"replace_text"}, coding_run=True,
                                     rejected=rejected)
    assert [call["function"]["name"] for call in calls] == ["read_file"]
    assert [name for name, _ in rejected] == ["replace_text"]


def test_tagged_example_nested_tags_stay_inert():
    noop = '<tool_call>{"name": "noop", "arguments": {}}</tool_call>'
    tools = {"read_file", "noop"}
    for content in (f"For example:\n<tool_call>\n{noop}\n</tool_call>",
                     f"Like this: <tool_call>\n{noop}\n</tool_call>"):
        assert parse_text_tool_calls(content, tools) == ([], content)
    # Quoted code ends where its quote ends, so a real call after it still runs.
    read = '<tool_call>{"name": "read_file", "arguments": {"path": "a"}}</tool_call>'
    calls, remaining = parse_text_tool_calls(f"Use `<tool_call>` tags.\n{read}", tools)
    assert [call["function"]["name"] for call in calls] == ["read_file"]
    assert remaining == "Use `<tool_call>` tags."


def test_calls_beyond_the_reply_cap_are_reported_not_dropped():
    tools = {"read_file"}
    blocks = [f'<tool_call>{{"name": "read_file", "arguments": {{"path": "f{index}"}}}}</tool_call>'
              for index in range(MAX_TEXT_CALLS + 1)]
    rejected = []
    calls, remaining = parse_text_tool_calls("\n".join(blocks), tools, rejected=rejected)
    assert len(calls) == MAX_TEXT_CALLS and remaining == ""
    assert len(rejected) == 1 and rejected[0][0] == "read_file" and "no more than" in rejected[0][1]


def test_a_tagged_request_for_an_unexposed_tool_is_seen_when_asked_for():
    content = '<tool_call>{"name": "write_file", "arguments": {"path": "x", "content": "y"}}</tool_call>'
    assert parse_text_tool_calls(content, TOOLS) == ([], content)  # Unexposed tagged calls stay inert.
    rejected = []
    calls, _ = parse_text_tool_calls(content, TOOLS, mutating_tools={"write_file"}, rejected=rejected,
                                     any_tagged=True)
    assert calls == [] and [name for name, _ in rejected] == ["write_file"]
    calls, _ = parse_text_tool_calls(content.replace("write_file", "shell"), TOOLS, any_tagged=True)
    assert [call["function"]["name"] for call in calls] == ["shell"]  # Seen; the summary turn never dispatches it.


class TextAgent:
    """Repairs calc.py but writes every tool call as Hermes-style text, as small local models do."""

    provider_id = "ollama"

    def __init__(self, model, text_calls):
        self.model = model
        self.profile = resolve_profile("ollama", "qwen3:4b-instruct")
        if not text_calls:
            from dataclasses import replace
            self.profile = replace(self.profile, text_tool_calls=False)
        self.turn = 0
        self.systems = []

    async def complete(self, messages, tools=None):
        if tools is None:
            return text("[]")
        self.turn += 1
        system = "\n".join(item["content"] for item in messages if item.get("role") in {"system", "developer"})
        self.systems.append(system)
        criteria = json.JSONDecoder().raw_decode(system.split("Horizon saved checklist: ", 1)[1])[0]
        last = next((json.loads(item["content"]) for item in reversed(messages) if item.get("role") == "tool"), None)
        if self.turn == 1:
            call = ("replace_text", {"path": "calc.py", "before": "a - b", "after": "a + b"})
        elif self.turn == 2:
            call = ("run_verification", {"criteria": [item["id"] for item in criteria]})
        elif self.turn < 3 + len(criteria):
            if self.turn == 3:
                self.proof = last["step_id"]
            call = ("check_criterion", {"criterion_id": criteria[self.turn - 3]["id"], "step_id": self.proof,
                                        "note": "ok"})
        else:
            return text("Fixed and verified.")
        return text(f"<tool_call>\n{json.dumps({'name': call[0], 'arguments': call[1]})}\n</tool_call>")


class TextRegistry(ProviderRegistry):
    def __init__(self):
        self.agents = []

    def resolve(self, provider_id=None, model=None):
        agent = TextAgent(model, text_calls=model == "texter")
        self.agents.append(agent)
        return agent


def test_text_tool_calls_complete_a_coding_run(tmp_path, bubblewrap):  # noqa: F811
    suite = select_tasks(load_suite(), ["fix-operator"])
    registry = TextRegistry()
    report = asyncio.run(evaluate(suite, ["ollama:texter", "ollama:strict"], registry=registry, workdir=tmp_path))
    rows = {row["model"]: row for row in report["summary"]}
    assert rows["texter"]["graded_pass"] == 1 and rows["texter"]["completed"] == 1, report["attempts"]
    assert rows["texter"]["text_tool_calls"] == 4 and rows["texter"]["no_tool_runs"] == 0
    # Without the fallback the first text reply is taken as the final answer and nothing changes.
    assert rows["strict"]["graded_pass"] == 0 and rows["strict"]["no_tool_runs"] == 1
    assert rows["texter"]["profile"]["name"] == "ollama-small"
    # The small-model guidance reaches the system prompt.
    assert SMALL_MODEL_GUIDANCE in registry.agents[1].systems[0]  # agents[0] is the settings snapshot.


def test_eval_reports_the_settings_each_attempt_used(tmp_path, bubblewrap):  # noqa: F811
    class Timed(TextRegistry):
        def resolve(self, provider_id=None, model=None):
            agent = super().resolve(provider_id, model)
            agent.timeout = 45 if len(self.agents) <= 2 else 999  # Settings change after the attempt.
            return agent

    suite = select_tasks(load_suite(), ["fix-operator"])
    report = asyncio.run(evaluate(suite, ["ollama:texter"], registry=Timed(), workdir=tmp_path))
    assert report["attempts"][0]["profile"]["timeout"] == 45
    assert report["summary"][0]["profile"]["timeout"] == 45


def test_profile_budgets_apply_under_user_budgets(tmp_path):
    from horizon.runtime import Runtime
    from horizon.store import Store
    from horizon.tools import Toolbox

    class Idle:
        provider_id = "ollama"
        model = "qwen3:4b-instruct"
        profile = resolve_profile("ollama", "qwen3:4b-instruct")

        async def complete(self, messages, tools=None):
            return text("[]" if tools is None else "hello")

    class OneRegistry(ProviderRegistry):
        def __init__(self):
            pass

        def resolve(self, provider_id=None, model=None):
            return Idle()

    async def go():
        store = Store(tmp_path / "db.sqlite3")
        runtime = Runtime(store, Toolbox(tmp_path / "chat"), OneRegistry())
        budgets = []
        for overrides in ({}, {"seconds": 30}, {"context_chars": 8000}):
            conversation = store.create_conversation(title="x", mode="coding")["id"]
            run = runtime.start(conversation, "hi", mode="coding", config={"budgets": overrides})
            await asyncio.gather(runtime.tasks[run["id"]], return_exceptions=True)
            budgets.append(runtime.ledger.inputs(run["id"])["config"]["budgets"])
        return budgets
    profiled, overridden, capped = asyncio.run(go())
    assert profiled["seconds"] == 1800 and profiled["context_tokens"] == 14000 and (profiled["model_turns"], profiled["tool_calls"]) == (50, 40)
    assert overridden["seconds"] == 30 and overridden["context_tokens"] == 14000
    # A character cap the user set is not overridden by the profile's token window.
    assert capped["context_chars"] == 8000 and "context_tokens" not in capped and capped["seconds"] == 1800


def test_context_token_budget_is_also_capped_by_context_chars():
    from horizon.runtime import Runtime

    runtime = object.__new__(Runtime)
    runtime._chars_per_token = {"run": 3.0}
    config = {"budgets": {"context_chars": 8000, "context_tokens": 14000}}
    assert runtime._context_budget("run", config) == 8000


def _chat_runtime(tmp_path, agent):
    from horizon.runtime import Runtime
    from horizon.store import Store
    from horizon.tools import Toolbox

    class OneRegistry(ProviderRegistry):
        def __init__(self):
            pass

        def resolve(self, provider_id=None, model=None):
            return agent

    chat = tmp_path / "chat"
    chat.mkdir(exist_ok=True)
    return Runtime(Store(tmp_path / "db.sqlite3"), Toolbox(chat), OneRegistry())


def _run_chat(runtime, content, budgets=None, **config):
    async def go():
        conversation = runtime.store.create_conversation(title="x")["id"]
        run = runtime.start(conversation, content, config={"budgets": budgets or {}, **config})
        await asyncio.gather(runtime.tasks[run["id"]], return_exceptions=True)
        return run["id"]
    run_id = asyncio.run(go())
    return runtime.ledger.detail(run_id)["run"], run_id


class _Scripted:
    provider_id = "ollama"
    model = "qwen3:4b-instruct"
    profile = resolve_profile("ollama", "qwen3:4b-instruct")

    def __init__(self, replies):
        self.replies = list(replies)
        self.requests = []

    async def complete(self, messages, tools=None):
        if tools is None:
            return text("[]")
        self.requests.append(messages)
        return self.replies.pop(0)


READ_A = '<tool_call>{"name": "read_file", "arguments": {"path": "a.txt"}}</tool_call>'
WRITE_A = '<tool_call>{"name": "write_file", "arguments": {"path": "a.txt", "content": "new"}}</tool_call>'


def test_long_text_tool_call_after_long_prose_is_run_not_clipped(tmp_path):
    from horizon.runtime import MAX_ASSISTANT_CHARS

    prose = "x" * (MAX_ASSISTANT_CHARS + 4000)
    agent = _Scripted([text(f"{prose}\n{READ_A}"), text("Read.")])
    runtime = _chat_runtime(tmp_path, agent)
    (tmp_path / "chat" / "a.txt").write_text("old")
    run, _ = _run_chat(runtime, "read it")
    assert run["status"] == "completed", run
    assert len(agent.requests) == 2  # The call after the long prose ran, and the model answered after it.


def test_text_write_outside_a_coding_task_is_not_run(tmp_path):
    write = '{"name": "write_file", "arguments": {"path": "a.txt", "content": "new"}}'
    agent = _Scripted([text(write), text("I cannot change files here.")])
    runtime = _chat_runtime(tmp_path, agent)
    (tmp_path / "chat" / "a.txt").write_text("old")
    run, run_id = _run_chat(runtime, "change it")
    assert (tmp_path / "chat" / "a.txt").read_text() == "old"
    # The refused call is recorded, the model is told, and its next answer is the one saved as the answer.
    assert run["status"] == "completed", run
    events = runtime.store.events(run_id, kind="text_tool_calls_ignored")
    assert [event["data"]["tools"] for event in events] == [["write_file"]]
    assert any(item["role"] == "developer" and "write_file (" in item["content"] for item in agent.requests[1])
    answers = [message["content"] for message in runtime.store.messages(run["conversation_id"])
               if message.get("role") == "assistant"]
    assert answers[-1] == "I cannot change files here."  # The final answer is the model's next reply.


def test_text_write_refused_again_and_again_is_incomplete_not_an_answer(tmp_path):
    write = '{"name": "write_file", "arguments": {"path": "a.txt", "content": "new"}}'
    agent = _Scripted([text(write), text(write), text(write)])
    runtime = _chat_runtime(tmp_path, agent)
    (tmp_path / "chat" / "a.txt").write_text("old")
    run, _ = _run_chat(runtime, "change it")
    assert run["status"] == "incomplete", run
    assert (tmp_path / "chat" / "a.txt").read_text() == "old"
    assert len(agent.requests) == 3  # Two chances to explain, then the run stops.


def test_rejected_text_call_is_reported_to_the_model(tmp_path):
    agent = _Scripted([text(f"{READ_A}\n{WRITE_A}"), text("Done.")])
    runtime = _chat_runtime(tmp_path, agent)
    (tmp_path / "chat" / "a.txt").write_text("old")
    run, _ = _run_chat(runtime, "read and change it")
    assert run["status"] == "completed", run
    assert (tmp_path / "chat" / "a.txt").read_text() == "old"
    notes = [item["content"] for item in agent.requests[1] if item.get("role") == "developer"]
    assert any("write_file (" in note and "not run" in note for note in notes), notes
    # The notice is not a user turn: the user's request and the read result still lead the next prompt.
    assert [item["role"] for item in agent.requests[1] if item.get("role") in {"user", "tool"}][:2] == ["user", "tool"]


def test_text_request_on_the_budget_summary_turn_is_not_a_final_answer(tmp_path):
    class Summarizer(_Scripted):
        async def complete(self, messages, tools=None):
            if tools is None:
                self.requests.append(messages)
                return text(READ_A)  # The summary turn may not call a tool, so this is not an answer.
            self.requests.append(messages)
            return {"role": "assistant", "content": "", "finish_reason": "stop", "tool_calls": [
                {"id": "c1", "type": "function",
                 "function": {"name": "read_file", "arguments": json.dumps({"path": "a.txt"})}}]}

    agent = Summarizer([])
    runtime = _chat_runtime(tmp_path, agent)
    (tmp_path / "chat" / "a.txt").write_text("old")
    run, _ = _run_chat(runtime, "read it", budgets={"tool_calls": 1})
    assert run["status"] == "incomplete", run
    assert len(agent.requests) == 2  # One tool turn, then the summary turn; the text request was not dispatched.


def test_tagged_write_request_on_the_summary_turn_is_not_a_final_answer_when_writes_are_off(tmp_path):
    class Summarizer(_Scripted):
        async def complete(self, messages, tools=None):
            self.requests.append(messages)
            if tools is None:  # The summary turn: the write tool is not exposed here, but it is still asked for.
                return text(WRITE_A)
            return text(READ_A)

    agent = Summarizer([])
    runtime = _chat_runtime(tmp_path, agent)
    (tmp_path / "chat" / "a.txt").write_text("old")
    run, _ = _run_chat(runtime, "read it", budgets={"tool_calls": 1}, allow_writes=False)
    assert run["status"] == "incomplete", run
    assert (tmp_path / "chat" / "a.txt").read_text() == "old"


def test_a_partial_budget_override_keeps_the_other_defaults(tmp_path):
    path = tmp_path / "profiles.json"
    path.write_text(json.dumps([{"provider": "ollama", "budgets": {"coding": {"seconds": 60},
                                                                   "chat": {"model_turns": 5}}}]))
    profile = resolve_profile("ollama", "qwen3:4b", {"HORIZON_MODEL_PROFILES": str(path)})
    assert profile.budgets == {"coding": {"context_tokens": 14000, "seconds": 60, "model_turns": 50, "tool_calls": 40},
                               "chat": {"seconds": 900, "model_turns": 5}}


def test_room_agents_get_the_model_profile_instructions(tmp_path):
    from horizon.runtime import Runtime
    from horizon.store import Store
    from horizon.tools import Toolbox

    systems = []

    class Small:
        provider_id = "ollama"
        model = "qwen3:4b-instruct"
        profile = resolve_profile("ollama", "qwen3:4b-instruct")

        async def complete(self, messages, tools=None):
            if tools is None:
                return text("[]")
            systems.append("\n".join(item["content"] for item in messages
                                     if item.get("role") in {"system", "developer"}))
            return text("ok")

    class OneRegistry(ProviderRegistry):
        def __init__(self):
            pass

        def resolve(self, provider_id=None, model=None):
            return Small()

    async def go():
        store = Store(tmp_path / "db.sqlite3")
        runtime = Runtime(store, Toolbox(tmp_path / "chat"), OneRegistry())
        conversation = store.create_conversation(title="x", mode="agent_room")["id"]
        run = runtime.start(conversation, "discuss", mode="room", config={"budgets": {}})
        await asyncio.gather(runtime.tasks[run["id"]], return_exceptions=True)
        return runtime.ledger.detail(run["id"])["run"]
    run = asyncio.run(go())
    assert run["status"] == "completed", run
    assert len(systems) == 3 and all(SMALL_MODEL_GUIDANCE in system for system in systems)


CALL = '<tool_call>{"name": "write_file", "arguments": {"path": "x", "content": "y"}}</tool_call>'
TOOLS_W = TOOLS | {"write_file"}


@pytest.mark.parametrize("content", [
    f"I could run {CALL} if you like.",  # Mid-sentence.
    f"Sure.\n~~~\n{CALL}\n~~~",  # Tilde fence.
    f"As the docs say:\n> {CALL}",  # Blockquote.
    f"For example:\n{CALL}",  # Lead-in.
])
def test_unanchored_tagged_calls_are_inert(content):
    assert parse_text_tool_calls(content, TOOLS_W) == ([], content)


def test_standalone_tagged_call_after_prose_line_still_runs():
    calls, remaining = parse_text_tool_calls(f"Writing the file now.\n{CALL}", TOOLS_W)
    assert [call["function"]["name"] for call in calls] == ["write_file"]
    assert remaining == "Writing the file now."


def test_structured_call_after_long_prose_is_kept(tmp_path):
    from horizon.runtime import MAX_ASSISTANT_CHARS, Runtime
    from horizon.store import Store
    from horizon.tools import Toolbox

    class Talker:
        provider_id = "ollama"
        model = "qwen3:4b-instruct"
        profile = resolve_profile("ollama", "qwen3:4b-instruct")

        def __init__(self):
            self.turn = 0

        async def complete(self, messages, tools=None):
            if tools is None:
                return text("[]")
            self.turn += 1
            if self.turn == 1:
                args = json.dumps({"path": "s.txt", "content": "ok"})
                return {"role": "assistant", "content": "p" * (MAX_ASSISTANT_CHARS + 500), "finish_reason": "stop",
                        "tool_calls": [{"id": "c1", "type": "function",
                                        "function": {"name": "write_file", "arguments": args}}]}
            return text("Done.")

    class OneRegistry(ProviderRegistry):
        def __init__(self):
            pass

        def resolve(self, provider_id=None, model=None):
            return Talker()

    async def go():
        runtime = Runtime(Store(tmp_path / "db.sqlite3"), Toolbox(tmp_path / "chat"), OneRegistry())
        conversation = runtime.store.create_conversation(title="x")["id"]
        run = runtime.start(conversation, "write it", config={"budgets": {}})
        await asyncio.gather(runtime.tasks[run["id"]], return_exceptions=True)
    asyncio.run(go())
    assert (tmp_path / "chat" / "s.txt").read_text() == "ok"


def test_text_tool_calls_mixed_with_prose_never_dispatch_and_salvage_is_read_only():
    read = '{"name": "read_file", "arguments": {"path": "a"}}'
    write = '{"name": "write_file", "arguments": {"path": "a", "content": "x"}}'
    tools = set(TOOLS) | {"write_file"}
    # Prose between or after objects: an answer, not a call.
    assert parse_text_tool_calls(read + " then I would run " + write, tools, mutating_tools={"write_file"})[0] == []
    assert parse_text_tool_calls(read + " and that is all", tools, mutating_tools={"write_file"})[0] == []
    # One complete envelope may mutate, in a coding task only.
    calls, _ = parse_text_tool_calls(write, tools, mutating_tools={"write_file"}, coding_run=True)
    assert [call["function"]["name"] for call in calls] == ["write_file"]
    assert parse_text_tool_calls(write, tools, mutating_tools={"write_file"}) == ([], write)
    # Salvaged (not one complete JSON value) keeps only read-only calls.
    calls, _ = parse_text_tool_calls("[" + read + ", " + write + ",]", tools, mutating_tools={"write_file"},
                                     coding_run=True)
    assert [call["function"]["name"] for call in calls] == ["read_file"]


# --- Ollama streaming ---

def _ndjson(*chunks):
    return "".join(json.dumps(c) + "\n" for c in chunks).encode()


class _SlowStream(httpx.AsyncByteStream):
    def __init__(self, parts):
        self.parts = parts  # (delay seconds, bytes)

    async def __aiter__(self):
        for delay, data in self.parts:
            await asyncio.sleep(delay)
            yield data


def _streaming_provider(parts, env=None, bodies=None, **kw):
    def handler(request):
        if bodies is not None:
            bodies.append(json.loads(request.content))
        return httpx.Response(200, stream=_SlowStream(parts))
    return Provider("ollama", model="m:123b", env=env or {}, transport=httpx.MockTransport(handler), **kw)


def _profile_env(tmp_path, **settings):
    path = tmp_path / "p.json"
    path.write_text(json.dumps([{"provider": "ollama", **settings}]))
    return {"HORIZON_MODEL_PROFILES": str(path)}


def test_ollama_stream_chunks_assemble_into_one_reply():
    call = {"function": {"name": "read_file", "arguments": {"path": "a"}}}
    parts = [(0, _ndjson({"message": {"role": "assistant", "content": "Hel"}, "done": False},
                         {"message": {"role": "assistant", "content": "lo"}, "done": False},
                         {"message": {"role": "assistant", "content": "", "tool_calls": [call]}, "done": False})),
             (0, _ndjson({"message": {"role": "assistant", "content": ""}, "done": True, "done_reason": "stop",
                          "prompt_eval_count": 7, "eval_count": 3}))]
    bodies = []
    result = asyncio.run(_streaming_provider(parts, bodies=bodies).complete([{"role": "user", "content": "x"}]))
    assert bodies[0]["stream"] is True and bodies[0]["keep_alive"] == "30m"
    assert result == {"role": "assistant", "content": "Hello", "finish_reason": "stop", "refused": False,
                      "usage": {"prompt_tokens": 7, "completion_tokens": 3, "total_tokens": 10},
                      "tool_calls": [{"id": "ollama-call-0", "type": "function",
                                      "function": {"name": "read_file", "arguments": '{"path": "a"}'}}]}


def test_keep_alive_and_idle_timeout_are_profile_settings(tmp_path):
    bodies = []
    env = _profile_env(tmp_path, keep_alive="2h", idle_timeout=5)
    ok = _ndjson({"message": {"content": "hi"}, "done": True})
    provider = _streaming_provider([(0, ok)], env=env, bodies=bodies)
    asyncio.run(provider.complete([{"role": "user", "content": "x"}]))
    assert bodies[0]["keep_alive"] == "2h" and provider.profile.idle_timeout == 5


def test_stalled_stream_hits_the_idle_timeout(tmp_path):
    env = _profile_env(tmp_path, idle_timeout=1, timeout=30)
    first = _ndjson({"message": {"content": "part"}, "done": False})
    provider = _streaming_provider([(0, first), (5, b"")], env=env)
    started = time.monotonic()
    with pytest.raises(ProviderError, match="nothing for 1 seconds"):
        asyncio.run(provider.complete([{"role": "user", "content": "x"}]))
    assert time.monotonic() - started < 4


@pytest.mark.parametrize("settings,timeout,idle", [({}, None, 900), ({}, 45, 45), ({"idle_timeout": 7}, None, 7)])
def test_silence_is_limited_only_when_the_profile_says_so(tmp_path, monkeypatch, settings, timeout, idle):
    # Ollama sends nothing while it writes a tool call, so a long call from a slow model looks like a stall.
    seen = {}

    async def stream(url, **options):
        seen.update(options)
        return {"message": {"role": "assistant", "content": "hi"}, "done": True}

    monkeypatch.setattr("horizon.providers._ollama_stream", stream)
    provider = Provider("ollama", model="qwen3:4b-instruct", env=_profile_env(tmp_path, **settings), timeout=timeout)
    asyncio.run(provider.complete([{"role": "user", "content": "x"}]))
    assert seen["idle"] == idle and seen["overall"] == (timeout or 900)


def test_progressing_stream_outlives_the_idle_timeout(tmp_path):
    env = _profile_env(tmp_path, idle_timeout=1, timeout=30)
    parts = [(0.6, _ndjson({"message": {"content": str(i)}, "done": False})) for i in range(4)]
    parts.append((0.6, _ndjson({"message": {"content": ""}, "done": True, "done_reason": "stop"})))
    result = asyncio.run(_streaming_provider(parts, env=env).complete([{"role": "user", "content": "x"}]))
    assert result["content"] == "0123"  # Over 3s in total, never 1s of silence.


def test_overall_cap_still_applies_to_a_progressing_stream():
    parts = [(0.4, _ndjson({"message": {"content": "x"}, "done": False})) for _ in range(20)]
    provider = _streaming_provider(parts, timeout=1)
    with pytest.raises(ProviderError, match="timed out"):
        asyncio.run(provider.complete([{"role": "user", "content": "x"}]))


def test_stream_error_chunk_and_http_error_are_provider_errors():
    parts = [(0, _ndjson({"message": {"content": "a"}, "done": False}, {"error": "model crashed"}))]
    with pytest.raises(ProviderError, match="model crashed"):
        asyncio.run(_streaming_provider(parts).complete([]))
    http = Provider("ollama", env={}, transport=httpx.MockTransport(lambda r: httpx.Response(500)))
    with pytest.raises(ProviderError, match="HTTP 500"):
        asyncio.run(http.complete([]))
    empty = _streaming_provider([(0, _ndjson({"message": {"content": ""}, "done": True, "done_reason": "stop"}))])
    with pytest.raises(ProviderError, match="empty"):
        asyncio.run(empty.complete([]))


def test_stream_that_ends_without_done_is_an_error():
    parts = [(0, _ndjson({"message": {"content": "partial"}, "done": False}))]
    with pytest.raises(ProviderError, match="ended before done"):
        asyncio.run(_streaming_provider(parts).complete([{"role": "user", "content": "x"}]))
    with pytest.raises(ProviderError, match="ended before done"):
        asyncio.run(_streaming_provider([]).complete([{"role": "user", "content": "x"}]))


def test_unterminated_oversized_line_is_refused_while_buffering():
    parts = [(0, b'{"message": {"content": "' + b"x" * 4000)] + [(0, b"y" * 4000)] * 300
    with pytest.raises(ProviderError, match="size limit"):
        asyncio.run(_streaming_provider(parts).complete([{"role": "user", "content": "x"}]))
    multibyte = [(0, "é".encode() * 4000)] * 300  # Bytes, not characters, are counted.
    with pytest.raises(ProviderError, match="size limit"):
        asyncio.run(_streaming_provider(multibyte).complete([{"role": "user", "content": "x"}]))


def test_keep_alive_zero_is_sent_as_zero(tmp_path):
    bodies = []
    ok = _ndjson({"message": {"content": "hi"}, "done": True})
    asyncio.run(_streaming_provider([(0, ok)], env=_profile_env(tmp_path, keep_alive=0), bodies=bodies)
                .complete([{"role": "user", "content": "x"}]))
    assert bodies[0]["keep_alive"] == 0


@pytest.mark.parametrize("entry", [{"keep_alive": ""}, {"keep_alive": 1.5}, {"idle_timeout": 0},
                                   {"keep_alive": -1}, {"keep_alive": "-1"}, {"keep_alive": "soon"},
                                   {"keep_alive": "10 minutes"}, {"idle_timeout": 60, "timeout": 30},
                                   {"idle_timeout": 1000}])
def test_bad_streaming_settings_are_rejected(tmp_path, entry):
    path = tmp_path / "p.json"
    path.write_text(json.dumps([{"provider": "ollama", **entry}]))
    with pytest.raises(ValueError):
        resolve_profile("ollama", "x", {"HORIZON_MODEL_PROFILES": str(path)})


@pytest.mark.parametrize("value", ["30m", "1h30m", "90s", "0", 0, 300])
def test_valid_keep_alive_values_are_accepted(tmp_path, value):
    path = tmp_path / "p.json"
    path.write_text(json.dumps([{"provider": "ollama", "keep_alive": value}]))
    assert resolve_profile("ollama", "x", {"HORIZON_MODEL_PROFILES": str(path)}).keep_alive == value


def test_idle_timeout_longer_than_the_effective_timeout_fails_at_provider_setup(tmp_path):
    env = _profile_env(tmp_path, idle_timeout=100)
    with pytest.raises(ValueError, match="idle_timeout"):
        _streaming_provider([], env=env, timeout=30)  # An explicit timeout shorter than the idle timeout.


def test_empty_keep_alive_falls_back_to_the_default(tmp_path):
    from dataclasses import replace
    bodies = []
    ok = _ndjson({"message": {"content": "hi"}, "done": True})
    provider = _streaming_provider([(0, ok)], env=_profile_env(tmp_path, keep_alive="5m"), bodies=bodies)
    provider.profile = replace(provider.profile, keep_alive="")  # config rejects "", so set it directly
    asyncio.run(provider.complete([{"role": "user", "content": "x"}]))
    assert bodies[0]["keep_alive"] == "30m"


def test_byte_stream_generator_is_closed_when_done_ends_reading_early():
    closed = []

    class Tracked(_SlowStream):
        async def __aiter__(self):
            try:
                async for data in super().__aiter__():
                    yield data
            finally:
                closed.append(True)

    done = _ndjson({"message": {"content": "hi"}, "done": True})
    parts = [(0, done + b'{"message": {"content": "late"}}\n'), (0, b"more")]
    provider = Provider("ollama", model="m:123b", env={}, transport=httpx.MockTransport(
        lambda request: httpx.Response(200, stream=Tracked(parts))))
    asyncio.run(provider.complete([{"role": "user", "content": "x"}]))
    assert closed == [True]


def test_small_model_guidance_matches_what_run_verification_accepts():
    from horizon.profiles import SMALL_MODEL_GUIDANCE
    assert "every criterion id" not in SMALL_MODEL_GUIDANCE
    assert "share one check" in SMALL_MODEL_GUIDANCE and "separate run_verification call" in SMALL_MODEL_GUIDANCE


def test_text_call_to_a_tool_this_run_may_not_use_is_reported():
    fetch = '<tool_call>{"name": "web_fetch", "arguments": {"url": "https://example.org/"}}</tool_call>'
    for content in (fetch, '{"name": "web_fetch", "arguments": {"url": "https://example.org/"}}'):
        rejected = []
        assert parse_text_tool_calls(content, TOOLS, rejected=rejected, denied={"web_fetch"}) == ([], content)
        assert rejected == [("web_fetch", "this tool is not available in this run")]
    rejected = []
    calls, remaining = parse_text_tool_calls(f"Found the bug in a.py.\n{fetch}", TOOLS, rejected=rejected,
                                             denied={"web_fetch"}, strip_rejected=True)
    assert calls == [] and remaining == "Found the bug in a.py." and len(rejected) == 1
