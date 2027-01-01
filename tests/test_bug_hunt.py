"""Faults found in a second search of the harness on 2026-12-25, each with the case that showed it."""
import asyncio
import json
import sqlite3
import time

import pytest

from horizon.providers import ProviderAllowance, ProviderError, ProviderUnavailable
from horizon.redaction import sanitize_json_value, sanitize_notes, sanitize_text
from horizon.runtime import Runtime
from horizon.autonomy import DECIDE_NUDGE
from horizon.coding import CodingTools
from horizon.ledger import Ledger
from horizon.runtime_compression import _bounded, _bound_protocol_messages, transcript_messages
from horizon.runtime_loop import _SAID_INCOMPLETE
from horizon.runtime_recovery import FAILED_CALLS, STUCK_FAILED_CALLS
from horizon.session_context import read_guidance_document
from horizon.store import Store
from horizon.teamchat import OWNER
from horizon.tools import Toolbox
from horizon.workers import owner_notes

from test_ade import PATCH, ScriptedProvider, bubblewrap, text, use  # noqa: F401  (fixture)
from test_completion_review import Reviewed, run as review_run, verdict
from test_harness_review import chat as open_chat
from test_keep_going import chat, fail, kinds, no_waiting, recovery  # noqa: F401  (fixture)

VALUE = "abcdEFGH1234ijklMNOP5678qrst"


# Secrets in text

@pytest.mark.parametrize("secret", [
    "github_pat_11ABCDEFG0abcdefghijkl_mnopqrstuvwxyz0123456789", "AKIAIOSFODNN7EXAMPLE",
    "xoxb-123456789012-123456789012-" + VALUE, "AIza" + "SyA1234567890abcdefghijklmnopqrstuv", "glpat-" + VALUE,
    "npm_" + VALUE + "12345678", "hf_" + VALUE + "abcdef"])
def test_well_known_keys_are_hidden_without_a_name(secret):
    assert secret not in sanitize_text(f"Use {secret} for it")


def test_token_variables_are_hidden():
    for shape in ("GITHUB_TOKEN={}", 'token = "{}"', "https://h/x?token={}", '{{"token": "{}", "n": 1}}', "bot-token: {}"):
        assert VALUE not in sanitize_text(shape.format(VALUE)), shape
    assert sanitize_json_value({"token": VALUE}) == {"token": "[redacted]"}


@pytest.mark.parametrize("ordinary", [
    "max_tokens=4096", "token = next(tokens)", '{"nextPageToken": "CAUQAA1234567890abcdef"}',
    '{"next_page_token": "CAUQAA1234567890abcdef"}', "token: str", "token = abcdef", "tokens: 1200", "the token_budget is 24000"])
def test_text_about_tokens_stays(ordinary):
    assert sanitize_text(ordinary) == ordinary


def test_a_private_key_that_was_cut_off_is_hidden():
    body = "MIIEvQIBADANBgkqhkiG9w0BAQEFAASC\n" * 6
    for head in ("PRIVATE KEY", "ENCRYPTED PRIVATE KEY", "RSA PRIVATE KEY"):
        assert "MIIEvQ" not in sanitize_text(f"-----BEGIN {head}-----\n{body}")
    named = 'if "-----BEGIN PRIVATE KEY-----" in text:\n    return True\n'
    assert sanitize_text(named) == named


def test_a_guidance_file_is_cleaned_before_it_is_cut(tmp_path):
    path = tmp_path / "AGENTS.md"
    secret = "sk-" + VALUE
    path.write_text("x" * 1_985 + " " + secret)
    assert "sk-abcd" not in read_guidance_document(path, sanitize=sanitize_text)


# Code that only names a secret

@pytest.mark.parametrize("code", [
    "def login(user: str, password: str) -> bool:", "password = None",
    "api_key = os.environ['KEY']", "api_key = os.getenv('KEY')", "secret = self.secret", "auth = get_auth()",
    "password=$DB_PASSWORD"])
def test_code_that_holds_no_secret_reads_as_it_is(code):
    assert sanitize_text(code) == code


@pytest.mark.parametrize("words", ["**Auth:**", "**Password:** see the vault", "**Password**: see the vault", "**Auth:**\n- the login", "__Secret:__ none yet"])
def test_a_bold_heading_with_such_a_word_stays(words):
    assert sanitize_text(words) == words


@pytest.mark.parametrize("words", ["**Password:** hunter", "**Password**: hunter", "**Password**:hunter", "**Password:** hunter (temporary)", "**Password:** hunter for now", "password:**hunter**", "PASSWORD=String", "**Password:** hunter2", "**API_KEY:** " + VALUE, '**Password:** "hunter two"', "Password: hunter"])
def test_a_value_after_a_heading_is_hidden(words):
    assert "hunter" not in sanitize_text(words) and "String" not in sanitize_text(words) and VALUE not in sanitize_text(words)


@pytest.mark.parametrize("note", [
    "Password: correct horse battery", "**Password:** correct horse battery", "**Password**: correct horse battery",
    "- Wi-Fi password: correct horse battery", "password=correct horse battery", "DB_PASSWORD = correct horse battery",
    "`Password`: #correct, horse; battery", "**Password: correct horse battery**", "Password: see horse battery", "**Password:** the horse battery",
    'Password: "correct" horse battery', "Password:\n  correct horse battery", "**Passphrase:**\r\n\r\ncorrect horse battery",
    "Password:\n```\ncorrect horse\nbattery\n```", "Password: ```correct horse battery```"])
def test_a_password_of_several_words_leaves_no_word_in_the_notes(tmp_path, note):
    (tmp_path / "USER.md").write_text(f"Prefers tabs.\n{note}\nWrites in English.\n", newline="")
    seen = owner_notes(tmp_path)
    assert not any(word in seen for word in ("correct", "horse", "battery")) and "[redacted]" in seen
    assert "Prefers tabs." in seen and "Writes in English." in seen


def test_an_older_chat_stops_showing_the_rest_of_a_password(tmp_path):
    store = Store(tmp_path / "notes.sqlite3")
    chat = store.create_conversation()["id"]
    store.freeze_conversation_context(chat, {"documents": {"USER.md": 'Password: "[redacted]" horse battery\nPrefers tabs.'}, "skills": []})
    snapshot = Runtime(store, Toolbox(tmp_path / "chat"), None)._session_snapshot(chat, None)
    assert snapshot["documents"]["USER.md"] == 'Password: "[redacted]"\nPrefers tabs.'


def test_long_blank_text_is_read_quickly():
    started = time.monotonic()
    sanitize_notes("Password:" + " " * 20_000 + "\n")
    _SAID_INCOMPLETE.match("Incomplete:" + " " * 20_000 + "0" + " " * 20_000 + "x")
    assert time.monotonic() - started < 2


def test_notes_that_hold_no_password_stay_whole():
    notes = ("Auth: use OAuth everywhere\nPassword rules: at least 12 characters\nSecrets: never commit them\nPasswordless: yes\n"
             "**Password:**\n\n## Style\nTabs, please.\n")
    assert sanitize_notes(notes).replace('"[redacted]"', "use") == notes
    assert sanitize_text("PASSWORD=hunter ./run.sh --all") == 'PASSWORD="[redacted]" ./run.sh --all'  # A command keeps its rest.


def test_empty_values_keep_their_meaning():
    value = {"auth": None, "password": "", "cookie": False}
    assert sanitize_json_value(value) == value


@pytest.mark.parametrize("name, args", [
    ("write_file", {"content": "PASSWORD = \"[redacted]\"\nDEBUG = False\n"}),
    ("replace_text", {"before": "DEBUG = True", "after": "PASSWORD = \"[redacted]\"\nDEBUG = False"})])
def test_the_mark_for_a_secret_is_never_written_over_it(tmp_path, name, args):
    runtime, conversation, run = open_chat(tmp_path)
    before = "PASSWORD = \"hunter2hunter2\"\nDEBUG = True\n"
    (tmp_path / "settings.py").write_text(before)
    result = asyncio.run(runtime._tool(run, name, {"path": "settings.py", **args}, conversation, None, runtime.toolbox))
    assert "[redacted]" in result["error"] and (tmp_path / "settings.py").read_text() == before


def test_the_mark_may_be_written_where_it_hides_nothing(tmp_path):
    runtime, conversation, run = open_chat(tmp_path)
    (tmp_path / "notes.md").write_text("Nothing here\n")
    for path in ("notes.md", "new.md"):
        result = asyncio.run(runtime._tool(run, "write_file", {"path": path, "content": "Shown as [redacted]\n"},
                                           conversation, None, runtime.toolbox))
        assert not result.get("error") and "[redacted]" in (tmp_path / path).read_text()


# The run loop

@pytest.mark.parametrize("error", [ProviderUnavailable("Could not connect to provider"),
                                   ProviderAllowance("Codex usage limit reached.")])
def test_an_outage_during_the_last_answer_is_called_an_outage(tmp_path, error):
    (tmp_path / "files").mkdir()
    store, _, run = chat(tmp_path, lambda turn, *_: use("list_files") if turn == 1 else fail(error),
                         auto_resume=lambda run_id: None, config={"budgets": {"tool_calls": 1}})
    assert run["status"] == "failed" and run["error"].startswith(str(error)) and "continue this by itself" in run["error"]


def test_any_other_failure_of_the_last_answer_is_still_the_budget(tmp_path):
    (tmp_path / "files").mkdir()
    _, _, run = chat(tmp_path, lambda turn, *_: use("list_files") if turn == 1 else fail(ProviderError("HTTP 400")),
                     config={"budgets": {"tool_calls": 1}})
    assert run["status"] == "incomplete" and "budget exhausted" in run["error"]


def test_a_passing_check_ends_a_row_of_failed_calls():
    state = recovery()
    for _ in range(STUCK_FAILED_CALLS - 1):
        state.note("read_file", {"error": "no"})
    state.note("run_verification", {"returncode": 0})
    for _ in range(FAILED_CALLS - 1):
        assert "advice" not in state.note("read_file", {"error": "no"})
    assert not state.stuck


def test_call_ids_fit_the_limit_of_openai(tmp_path):
    seen = []

    def respond(turn, messages, *_):
        seen.extend(call["id"] for item in messages for call in item.get("tool_calls", []))
        return use("list_files") if turn == 1 else text("Done")

    async def go():
        store = Store(tmp_path / "s.sqlite")
        runtime = Runtime(store, Toolbox(tmp_path), ScriptedProvider(respond), auto_memory=False)
        run = runtime.start(store.create_conversation()["id"], "Look", config={"bound_agent": "a" * 60})
        await asyncio.gather(runtime.tasks[run["id"]], return_exceptions=True)
        await runtime.close()
        return store.get_run(run["id"])
    assert asyncio.run(go())["status"] == "completed"
    assert seen and all(len(ident) <= 40 for ident in seen)


def test_a_skill_with_a_broken_test_record_can_still_be_activated(tmp_path):
    store = Store(tmp_path / "s.sqlite")
    skill = store.create_skill("T", "D", "I")
    store._transaction(lambda conn: conn.execute("UPDATE skills SET gate='{broken' WHERE id=?", (skill["id"],)))
    active = store.force_activate_skill(skill["id"])
    assert active["status"] == "active" and json.loads(active["gate"])["previous_gate"] is None


def test_the_last_reply_is_told_why_its_tools_are_gone(tmp_path):
    (tmp_path / "files").mkdir()
    store, provider, run = chat(tmp_path, lambda turn, *_: use("list_files") if turn == 1 else text("Listed the files"),
                                config={"budgets": {"tool_calls": 1}})
    assert run["status"] == "completed"
    told = [item["content"] for item in provider.requests[-1] if item["role"] == "developer"]
    assert any("used all its tool calls" in item for item in told)


def test_a_continued_run_is_asked_to_report_on_the_whole_request(tmp_path):
    runtime, conversation, run = open_chat(tmp_path)
    runtime.ledger.finish(run, "interrupted", error="Process restarted")
    again = runtime.ledger.start(conversation, "ollama", "m", "chat", "g", {}, parent_id=run)["id"]
    assert "cover the whole request" in runtime._continuation_note(again)


def test_many_unfinished_keys_do_not_hold_everything_up():
    import time
    started = time.monotonic()
    sanitize_text("-----BEGIN PRIVATE KEY-----" * 8_000)
    assert time.monotonic() - started < 3


# Found by Hermes

def test_a_masked_address_is_never_written_over_the_real_one(tmp_path):
    runtime, conversation, run = open_chat(tmp_path)
    before = "DB = 'postgres://bob:hunter2@db/x'\nDEBUG = True\n"
    (tmp_path / "settings.py").write_text(before)
    shown = asyncio.run(runtime._tool(run, "read_file", {"path": "settings.py"}, conversation, None, runtime.toolbox))
    assert "hunter2" not in shown["content"]
    copied = "DB = 'postgres://***@db/x'\nDEBUG = False\n"
    result = asyncio.run(runtime._tool(run, "write_file", {"path": "settings.py", "content": copied}, conversation, None, runtime.toolbox))
    assert "holds a secret" in result["error"] and (tmp_path / "settings.py").read_text() == before


def test_files_changed_during_the_review_are_checked_again(tmp_path, repo, bubblewrap):  # noqa: F811
    paths = []

    class Meddled(Reviewed):
        async def complete(self, messages, tools=None):
            if messages[0]["content"].startswith("You review finished work") and not self.reviews:
                path, = (path for path in tmp_path.rglob("calc.py") if path.parent != repo)
                path.write_text(path.read_text() + "# The owner's note\n")
                paths.append(path)
            return await super().complete(messages, tools)
    provider = Meddled(lambda turn, *_: use("apply_patch", patch=PATCH) if turn == 1 else text(f"Answer {turn}."), verdict(), verdict())
    detail = review_run(tmp_path, repo, provider)
    assert detail["run"]["status"] == "completed" and "owner's note" in paths[0].read_text()
    assert len(provider.requests) == 2  # The harness runs the check again itself, so it costs no reply.
    assert [item["status"] for item in detail["criteria"]] == ["verified"]
    assert len([step for step in detail["steps"] if step["name"] == "run_verification"]) == 2


def stopped_elsewhere(tmp_path, reply):
    """A chat whose stop another server saves while the model writes its second reply."""
    def respond(turn, *_):
        if turn == 1:
            return use("list_files")
        other = Store(tmp_path / "chat.sqlite")
        with other._connection() as conn:
            ident = conn.execute("SELECT id FROM runs").fetchone()["id"]
        assert Ledger(other).stop(ident) == "requested"
        return reply
    (tmp_path / "files").mkdir()
    return chat(tmp_path, respond)


def test_a_stop_saved_by_another_server_prevents_the_next_action(tmp_path):
    store, _, run = stopped_elsewhere(tmp_path, use("write_file", path="a.txt", content="x"))
    assert run["status"] == "cancelled" and not (tmp_path / "files" / "a.txt").exists()


def test_a_stop_saved_by_another_server_is_not_lost_to_a_finished_answer(tmp_path):
    store, _, run = stopped_elsewhere(tmp_path, text("All done"))
    assert run["status"] == "cancelled"
    assert not any("All done" in str(item["content"]) for item in store.messages(run["conversation_id"]))


def test_helpers_that_reach_a_limit_together_share_what_is_added(tmp_path):
    from horizon.ledger import DEFAULT_BUDGETS
    from horizon.runtime_loop import IncompleteRun

    async def go():
        runtime, conversation, run = open_chat(tmp_path, lambda *_: text("ok"))
        config = {"budgets": {**DEFAULT_BUDGETS, "model_turns": 2}, "fixed_budgets": []}
        config["_recovery"] = runtime._run_recovery("chat", config, runtime.provider)
        config["_recovery"].left["model_turns"] = 1
        config["_deadline"] = asyncio.get_running_loop().time() + 300
        step = runtime.ledger.begin_step(run, "tool", "list_files", None, {})
        runtime.ledger.finish_step(step, "succeeded", {})
        ask = [runtime._complete(run, runtime.provider, [{"role": "user", "content": "x"}], None, config, "act") for _ in range(5)]
        done = await asyncio.gather(*ask, return_exceptions=True)
        assert sum(isinstance(item, dict) for item in done) == 4 and sum(isinstance(item, IncompleteRun) for item in done) == 1
        assert runtime._turns[run] == 4
    asyncio.run(go())


def test_the_owner_is_heard_again_after_a_nudge(tmp_path):
    (tmp_path / "files").mkdir()
    looks = []

    class Room:
        def news(self, conversation, within=None):
            looks.append(conversation)
            return []

        def briefing(self, *_, **__):
            return None

        def read_web(self, *_):
            return False

        def company(self, *_):
            return False

    async def go():
        store = Store(tmp_path / "s.sqlite")
        provider = ScriptedProvider(lambda turn, *_: text("Should I look at the files?") if turn == 1 else
                                    use("list_files") if turn == 2 else text("Looked."))
        runtime = Runtime(store, Toolbox(tmp_path / "files"), provider, auto_memory=False)
        runtime.room = Room()
        run = runtime.start(store.create_conversation()["id"], "Look into it")
        await asyncio.gather(runtime.tasks[run["id"]], return_exceptions=True)
        await runtime.close()
        return provider, store.get_run(run["id"])
    provider, run = asyncio.run(go())
    assert run["status"] == "completed" and provider.requests[1][-1]["content"] == DECIDE_NUDGE
    assert len(looks) == 2  # Before the first and the third turn, not between the held reply and its second try.


def test_a_continued_run_still_knows_what_the_owner_wrote_to_it(tmp_path):
    from test_leads import serve
    with serve(tmp_path, ScriptedProvider(lambda *_: text("ok"))) as client:
        runtime = client.app.state.runtime
        room = runtime.room
        conversation = runtime.store.create_conversation()["id"]
        run = runtime.ledger.start(conversation, "ollama", "m", "chat", "g", {})["id"]
        ident = room.store._transaction(lambda conn: room._insert(conn, "message", None, OWNER, "Keep the old file"))
        other = room.store._transaction(lambda conn: room._insert(conn, "message", None, "Bert", "Hello"))
        runtime._event(run, "team_news", {"agent": None, "count": 2, "ids": [ident, other]})
        assert runtime._earlier_news(run) == []  # It is in this run's own prompt.
        runtime.ledger.finish(run, "incomplete")
        again = runtime.ledger.start(conversation, "ollama", "m", "chat", "g", {}, parent_id=run)["id"]
        assert [item["text"] for item in runtime._earlier_news(again)] == ["Keep the old file"]
        runtime.ledger.finish(again, "incomplete")
        other = runtime.ledger.start(conversation, "ollama", "m", "chat", "Something new", {}, parent_id=again)["id"]
        assert runtime._earlier_news(other) == []
        runtime.ledger.finish(other, "completed")
        after = runtime.ledger.start(conversation, "ollama", "m", "chat", "Something new", {}, parent_id=other)["id"]
        assert runtime._earlier_news(after) == []


def test_what_the_owner_wrote_is_noted_in_the_same_step_as_read(tmp_path):
    from test_leads import serve
    with serve(tmp_path, ScriptedProvider(lambda *_: text("ok"))) as client:
        runtime = client.app.state.runtime
        room, conversation = runtime.room, runtime.store.create_conversation()["id"]
        runtime.ledger.start(conversation, "ollama", "m", "chat", "g", {})
        room.store._transaction(lambda conn: room._add(conn, conversation, "Anna", {
            "kind": "chat", "status": "working", "detail": "g", "mark": "m", "worker": "horizon"}))
        room.write("Keep the old file", conversation)

        def fail(*_):
            raise RuntimeError("stopped here")
        with pytest.raises(RuntimeError):
            room.news(conversation, fail)
        assert [item["text"] for item in room.news(conversation)] == ["Keep the old file"]


def test_a_finished_call_is_remembered_when_the_next_one_was_stopped():
    calls = [{"id": ident, "function": {"name": "read_file", "arguments": "{}"}} for ident in ("a", "b")]
    messages = transcript_messages([
        {"role": "user", "content": "Go"},
        {"role": "assistant_tool_call", "content": json.dumps({"role": "assistant", "content": "", "tool_calls": calls})},
        {"role": "tool", "content": json.dumps({"role": "tool", "tool_call_id": "a", "content": "First result"})}])
    assert [item.get("tool_call_id") for item in messages] == [None, None, "a", "b"]
    assert messages[2]["content"] == "First result" and "stopped before" in messages[3]["content"]


def test_a_number_too_long_to_read_is_only_that_calls_error(tmp_path):
    (tmp_path / "files").mkdir()

    def respond(turn, messages, *_):
        if turn > 1:
            return text("Done")
        bad = {"function": {"name": "read_file", "arguments": '{"path": "a", "start_line": ' + "9" * 5_000 + "}"}}
        return text("", tool_calls=[bad, *use("list_files")["tool_calls"]])
    store, provider, run = chat(tmp_path, respond)
    results = [item["content"] for item in provider.requests[-1] if item["role"] == "tool"]
    assert run["status"] == "completed" and "JSON object" in results[0] and "error" not in results[1]


def test_a_long_remark_gives_way_to_the_results(tmp_path):
    messages = [{"role": "system", "content": "S"}, {"role": "user", "content": "Look"},
                {"role": "assistant", "content": "I think " * 1_000,
                 "tool_calls": [{"id": "a", "type": "function", "function": {"name": "list_files", "arguments": "{}"}}]},
                {"role": "tool", "tool_call_id": "a", "content": "found.txt"}]
    bounded = _bound_protocol_messages(messages, 8_000)
    assert bounded[-1]["content"] == "found.txt" and "context trimmed" in bounded[-2]["content"]


SECRET_FILE = "PASSWORD = \"hunter2hunter2\"\nDEBUG = True\n# Shown as [redacted]\n"


@pytest.mark.parametrize("name, args, refused", [
    # A mark that was in the file before does not make up for a new one.
    ("write_file", {"content": "PASSWORD = \"[redacted]\"\nDEBUG = True\n"}, True),
    ("write_file", {"content": "DB_PASSWORD='[redacted]'\nDEBUG = True\n# Shown as [redacted]\n"}, True),
    ("write_file", {"content": SECRET_FILE + "# Logs say [redacted]\n"}, False),
    ("replace_text", {"before": "DEBUG = True", "after": "DEBUG = True  # not [redacted]"}, False),
    ("replace_text", {"before": "PASSWORD = \"hunter2hunter2\"", "after": "PASSWORD = \"[redacted]\""}, True)])
def test_only_a_mark_in_place_of_a_secret_is_refused(tmp_path, name, args, refused):
    runtime, conversation, run = open_chat(tmp_path)
    (tmp_path / "settings.py").write_text(SECRET_FILE)
    result = asyncio.run(runtime._tool(run, name, {"path": "settings.py", **args}, conversation, None, runtime.toolbox))
    assert ("holds a secret" in result.get("error", "")) is refused
    assert "hunter2hunter2" in (tmp_path / "settings.py").read_text()


def test_a_patch_with_a_mark_in_place_of_a_secret_is_refused(tmp_path):
    runtime, conversation, run = open_chat(tmp_path)
    (tmp_path / "settings.py").write_text(SECRET_FILE)
    patch = ("--- a/settings.py\n+++ b/settings.py\n@@ -1,2 +1,2 @@\n-PASSWORD = \"hunter2hunter2\"\n+PASSWORD = \"[redacted]\"\n"
             " DEBUG = True\n")
    assert "holds a secret" in runtime._writes_mark("apply_patch", {"patch": patch}, runtime.toolbox)


def test_a_short_remark_next_to_a_large_edit_stays():
    messages = [{"role": "system", "content": "S"}, {"role": "user", "content": "Change it"},
                {"role": "assistant", "content": "This moves the prices.", "tool_calls": [{"id": "a", "type": "function", "function": {
                    "name": "apply_patch", "arguments": json.dumps({"patch": "+x" * 6_000})}}]},
                {"role": "tool", "tool_call_id": "a", "content": "{}"}]
    assert _bound_protocol_messages(messages, 8_000)[-2]["content"] == "This moves the prices."


def test_a_helper_that_waited_asks_again_when_the_added_calls_are_gone(tmp_path):
    (tmp_path / "files").mkdir()
    grown = []

    async def go():
        store = Store(tmp_path / "s.sqlite")
        provider = ScriptedProvider(lambda turn, *_: use("list_files") if turn == 1 else text("Done"))
        runtime = Runtime(store, Toolbox(tmp_path / "files"), provider, auto_memory=False)

        async def grow(run_id, config, kind):
            if kind != "tool_calls" or len(grown) == 2:
                return 0
            grown.append(kind)
            for budgets in (config["budgets"], config["run_budget_caps"]):
                budgets[kind] += 1
            if len(grown) == 1:  # Another helper uses it before this one goes on.
                runtime._tool_uses[run_id] = runtime._tool_uses.get(run_id, 0) + 1
            return 1
        runtime._grow = grow
        run = runtime.start(store.create_conversation()["id"], "Look", config={"budgets": {"tool_calls": 1}})
        runtime._tool_uses[run["id"]] = 1  # All used up by others.
        await asyncio.gather(runtime.tasks[run["id"]], return_exceptions=True)
        await runtime.close()
        return [item["content"] for item in provider.requests[1] if item["role"] == "tool"]
    result, = asyncio.run(go())
    assert "limit reached" not in result and len(grown) == 2


# Found by Hermes in storage and memory

def test_a_run_that_waited_to_be_saved_is_still_the_latest(tmp_path, monkeypatch):
    from horizon import ledger as module
    store = Store(tmp_path / "s.sqlite")
    ledger, conversation = Ledger(store), store.create_conversation()["id"]
    times = iter(f"2026-01-01T00:00:{second:02}.000Z" for second in range(60))
    monkeypatch.setattr(module, "_now", lambda: next(times))
    save = store._transaction

    def late(fn):
        store._transaction = save
        other = ledger.start(conversation, "ollama", "m", "chat", "First", {})["id"]
        ledger.finish(other, "completed")
        return save(fn)
    store._transaction = late
    run = ledger.start(conversation, "ollama", "m", "chat", "Second", {})["id"]
    assert store.latest_run(conversation)["id"] == run


def test_a_commitment_of_one_run_stays_with_it_and_what_continues_it(tmp_path):
    async def go():
        store = Store(tmp_path / "s.sqlite")
        provider = ScriptedProvider(lambda turn, *_: text("Done") if turn != 1 else fail(ProviderError("HTTP 400")))
        runtime = Runtime(store, Toolbox(tmp_path), provider, auto_memory=False)
        conversation, seen = store.create_conversation()["id"], []

        async def follow(run):
            await asyncio.gather(runtime.tasks[run["id"]], return_exceptions=True)
            seen.append("Only for the first" in json.dumps(provider.requests[-1]))
        first = runtime.start(conversation, "First")
        runtime.ledger.add_commitment(conversation, "Only for the first", run_id=first["id"])
        await follow(first)
        await follow(runtime.resume(first["id"]))
        await follow(runtime.start(conversation, "Something else"))
        await runtime.close()
        return seen
    assert asyncio.run(go()) == [True, True, False]


def test_vectors_of_two_servers_on_one_host_are_kept_apart(tmp_path):
    class Embedder:
        model = "m"

        def __init__(self, endpoint):
            self.endpoint = endpoint
    store = Store(tmp_path / "s.sqlite")
    seen = set()
    for endpoint in ("http://h:1/a", "http://h:1/b", "https://h:1/a", "http://h:1"):
        store.embedder = Embedder(endpoint)
        seen.add(store._embedding_base())
    assert len(seen) == 4 and "h:1|m" in seen  # The plain one as before, so that saved vectors stay valid.


def test_a_memory_replaced_during_the_search_is_not_found_next_to_its_successor(tmp_path):
    store = Store(tmp_path / "s.sqlite")

    class Embedder:
        model, endpoint, after = "m", "http://h:1", None

        def embed(self, texts):
            if self.after:
                self.after, change = None, self.after
                change()
            return [[1.0, 0.0] for _ in texts]
    store.embedder = Embedder()
    old = store.add_memory("Indent with two spaces")
    store.embedder.after = lambda: store.add_memory("Indent with four spaces", supersedes_id=old["id"])
    assert [item["content"] for item in store.search_memories("indent spaces")] == ["Indent with four spaces"]


def test_past_chats_are_found_whatever_the_case(tmp_path):
    store = Store(tmp_path / "s.sqlite")
    conversation = store.create_conversation()["id"]
    Ledger(store).start(conversation, "ollama", "m", "chat", "Wo sind die \u00c4pfel? 100% sicher", {})
    for query, found in (("\u00e4pfel", 1), ("SICHER", 1), ("birnen", 0), ("die_x", 0)):
        assert len(store.search_past_chats(query, scope="conversation", conversation_id=conversation,
                                           through_rowid=store.past_chat_boundary())) == found, query


# Found by Hermes in skills and monitoring

def test_passes_without_the_skill_do_not_count_for_it(tmp_path, monkeypatch):
    from horizon import skillgate
    from test_skilltests import draft, fake_evaluate, gate
    store = Store(tmp_path / "s.sqlite")
    fake_evaluate(monkeypatch, {"a": 1 / 3, "b": 1 / 3, "c": 1 / 3}, {"a": 1, "b": 1, "c": 1})
    working = skillgate.evaluate

    async def loaded_once(suite, targets, **options):
        data = await working(suite, targets, **options)
        if options.get("extra_skills"):
            for row in data["summary"][0]["by_task"].values():
                row["candidate_exposed"] = row["candidate_passes"] = 1
        return data
    monkeypatch.setattr(skillgate, "evaluate", loaded_once)
    result = gate(store, draft(store), "abc")
    assert result["decision"] == "inconclusive" and "never loaded the skill" in result["reason"]


def test_a_program_left_by_a_skill_test_does_not_hold_up_the_next(tmp_path, monkeypatch):
    import sys
    import time
    from horizon import skilltests
    tester = skilltests.SkillTester(Store(tmp_path / "s.sqlite"), tmp_path / "s.sqlite")
    real = asyncio.create_subprocess_exec

    async def leaves_one(*_, **options):
        return await real(sys.executable, "-c", "import subprocess; subprocess.Popen(['sleep', '30']); print('done')", **options)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", leaves_one)
    started = time.monotonic()
    assert asyncio.run(tester._test("s")) == (0, "done") and time.monotonic() - started < 10


def test_usage_is_read_again_when_the_owner_came_back_during_the_wait(tmp_path, monkeypatch):
    from horizon import skillgate, skilltests
    from horizon.codex import Codex
    from test_skilltests import draft, suite_for
    store = Store(tmp_path / "s.sqlite")
    path = tmp_path / "suite.json"
    path.write_text(json.dumps(suite_for("a")))
    readings, active = [10, 90, 20], [False, True, True, False, False, False]
    order = []

    async def usage(self):
        order.append(readings.pop(0))
        return [{"used_percent": order[-1]}]

    async def evaluate(*_, ready, **__):
        await ready()
        raise ValueError("far enough")
    real_sleep = asyncio.sleep
    monkeypatch.setattr(skilltests.asyncio, "sleep", lambda seconds: real_sleep(0))
    monkeypatch.setattr(skilltests, "user_active", lambda _: active.pop(0) if active else False)
    monkeypatch.setattr(Codex, "usage", usage)
    monkeypatch.setattr(skillgate, "evaluate", evaluate)
    asyncio.run(skilltests.run_tests(store, [draft(store)], target="codex:m", suite=str(path), when_idle=True, report=lambda _: None))
    assert order == [10, 90, 20]


def test_a_draft_edited_during_its_failed_test_does_not_wait(tmp_path, monkeypatch):
    from horizon import skilltests
    from horizon.skillgate import skill_hash
    store = Store(tmp_path / "s.sqlite")
    skill = store.create_skill("T", "D", "I")
    tester = skilltests.SkillTester(store, tmp_path / "s.sqlite")

    async def edited(ident):
        store._transaction(lambda conn: conn.execute("UPDATE skills SET instructions='New' WHERE id=?", (ident,)))
        return 1, "changed"
    monkeypatch.setattr(tester, "_next", lambda: skill["id"])
    monkeypatch.setattr(tester, "_test", edited)
    asyncio.run(tester.scan_once())
    assert set(tester.held) == {(skill["id"], skill_hash(skill))}


def gmail(tmp_path, statuses):
    """One scan of an inbox whose messages answer with these statuses. Returns which were read, and the error."""
    from horizon.monitoring import AgentMonitor
    from test_monitoring import FakeClient, FakeResponse, _profile
    store = Store(tmp_path / "m.sqlite")
    Ledger(store)
    _profile(store, "reader", ["gmail"])
    base = "https://gmail.googleapis.com/gmail/v1/users/me/messages"
    routes = {"https://oauth2.googleapis.com/token": FakeResponse({"access_token": "a"}),
              base: FakeResponse({"messages": [{"id": f"m{index}"} for index in range(len(statuses))]}),
              **{f"{base}/m{index}": FakeResponse({"payload": {"headers": []}}, status=status) for index, status in enumerate(statuses)}}
    monitor = AgentMonitor(store, environ={"HORIZON_GMAIL_CLIENT_ID": "i", "HORIZON_GMAIL_CLIENT_SECRET": "s",
                                           "HORIZON_GMAIL_REFRESH_TOKEN": "r"},
                           client_factory=lambda **_: FakeClient(routes, []))
    asyncio.run(monitor.scan_once())
    with store._connection() as conn:
        return ({row["item_id"] for row in conn.execute("SELECT item_id FROM agent_monitor_cache")},
                conn.execute("SELECT error FROM agent_monitor_sources").fetchone()["error"])


def test_one_message_that_gmail_cannot_give_does_not_block_the_rest(tmp_path):
    read, error = gmail(tmp_path, [500, 200, 503, 200])
    assert read == {"m1", "m3"} and "2 message(s) could not be read" in error


def test_a_scan_gives_up_when_gmail_itself_is_down(tmp_path):
    assert gmail(tmp_path, [200, 500, 500, 500, 200]) == ({"m0"}, "gmail scan stopped early (HTTP 500)")


def test_only_server_errors_in_a_row_end_a_scan(tmp_path):
    assert gmail(tmp_path, [200, 500, 404, 500, 404, 500, 200])[0] == {"m0", "m6"}


def test_a_draft_skill_knows_the_work_from_before_an_interruption(tmp_path):
    from horizon.learning import _tool_steps
    runtime, conversation, run = open_chat(tmp_path)

    def used(run_id, tool):
        runtime._event(run_id, "tool_started", {"activity_id": tool, "tool": tool, "arguments": {}})
        runtime._event(run_id, "tool_result", {"activity_id": tool, "tool": tool, "status": "done", "result": {"ok": True}})
    used(run, "read_file")
    runtime.ledger.finish(run, "interrupted")
    again = runtime.ledger.start(conversation, "ollama", "m", "chat", "g", {}, parent_id=run)["id"]
    assert ["read_file" in step for step in _tool_steps(runtime.store, {"run_id": again})] == [True]
    runtime.ledger.finish(again, "completed")
    other = runtime.ledger.start(conversation, "ollama", "m", "chat", "g", {}, parent_id=again)["id"]
    assert _tool_steps(runtime.store, {"run_id": other}) == []


def test_a_skill_may_hold_a_code_block():
    from horizon.learning import _parse_skill_json
    skill = {"name": "N", "steps": ["Write ```json\n{}\n``` first"]}
    assert _parse_skill_json(json.dumps(skill)) == skill
    assert _parse_skill_json("Here:\n```json\n{\"name\": \"N\"}\n```") == {"name": "N"}


# Found by Hermes in recovery and verification

def test_files_changed_while_the_tests_are_tried_are_checked_again(tmp_path, repo, bubblewrap, monkeypatch):  # noqa: F811
    async def gaps(self, run_id, *_):
        path, = (path for path in tmp_path.rglob("calc.py") if path.parent != repo)
        path.write_text(path.read_text() + "# The owner's note\n")
    monkeypatch.setattr(Runtime, "_test_gaps", gaps)
    provider = Reviewed(lambda turn, *_: use("apply_patch", patch=PATCH) if turn == 1 else text(f"Answer {turn}."), limit=0)
    detail = review_run(tmp_path, repo, provider)
    assert detail["run"]["status"] == "completed" and [item["status"] for item in detail["criteria"]] == ["verified"]
    assert len([step for step in detail["steps"] if step["name"] == "run_verification"]) == 2


def test_the_report_of_code_work_is_saved_together_with_its_end(tmp_path):
    runtime, origin, _ = open_chat(tmp_path)
    store, ledger = runtime.store, runtime.ledger

    def code_run():
        return ledger.start(store.create_conversation()["id"], "ollama", "m", "chat", "Fix it",
                            {"origin_conversation": origin, "origin_repository": "shop"})["id"]
    first, second = code_run(), code_run()
    save = store.add_message
    store.add_message = lambda *_, **__: (_ for _ in ()).throw(KeyboardInterrupt)
    with pytest.raises(KeyboardInterrupt):
        runtime._finish(first, "completed")
    assert store.get_run(first)["status"] == "running"  # Neither is saved, so a restart recovers and reports it.
    store.add_message = save
    runtime._finish(second, "completed")
    assert [item["content"] for item in store.messages(origin) if "code work in shop is done" in item["content"]]


def test_every_automatic_resume_counts_from_the_moment_it_is_saved(tmp_path):
    runtime, conversation, run = open_chat(tmp_path)
    ledger = runtime.ledger
    for attempt in (1, 2):
        ledger.finish(run, "interrupted", error="Restarted")
        run = ledger.start(conversation, "ollama", "m", "chat", "g", {}, parent_id=run, planned=True)["id"]
        assert runtime._auto_resumes(run) == attempt
        assert kinds(runtime.store, run, "auto_resumed")[0]["attempt"] == attempt


def test_a_fresh_failure_of_the_check_wins_over_a_saved_pass(tmp_path, monkeypatch):
    runtime, _, run = open_chat(tmp_path)
    task = {"repository_id": "r", "path": str(tmp_path), "id": "t"}

    async def snapshot(_):
        return "rev", True
    monkeypatch.setattr(runtime, "_verification_snapshot", snapshot)
    asked = []
    monkeypatch.setattr(runtime, "_fresh_fact", lambda *_: asked.append(1) or {"content": "passed"})
    monkeypatch.setattr(runtime, "_save_check_fact", lambda *args: asked.append(args[-1]))
    monkeypatch.setattr(runtime.store, "verification_fact", lambda *_: "new")
    failed = {"command_completed": True, "returncode": 1, "stdout": ""}
    config = {"verification": ["make", "test"], "_check_result": failed, "_check_before": ("rev", True)}
    assert asyncio.run(runtime._auto_repository_check(run, task, config)) == "new" and asked == [False]


def test_a_large_result_is_shortened_and_kept_when_a_notice_follows():
    messages = [{"role": "system", "content": "S"}, {"role": "user", "content": "Look"},
                {"role": "assistant", "content": "", "tool_calls": [{"id": "a", "type": "function", "function": {
                    "name": "read_file", "arguments": "{}"}}]},
                {"role": "tool", "tool_call_id": "a", "content": json.dumps({"content": "found it " + "x" * 20_000})},
                {"role": "user", "notice": True, "content": "One call was not run."}]
    bounded = _bound_protocol_messages(messages, 8_000)
    assert bounded[-1]["content"] == "One call was not run." and any("found it" in str(item["content"]) for item in bounded)


def test_go_without_tests_is_no_check(tmp_path):
    from horizon.autonomy import usable_check

    def tried(output):
        return usable_check(["go", "test", "./..."], {"command_completed": True, "returncode": 0, "stdout": output}, tmp_path)
    assert not tried("?   \tshop\t[no test files]\n") and not tried("ok  \tshop\t0.01s [no tests to run]\n")
    assert tried("?   \tshop\t[no test files]\nok  \tshop/prices\t0.01s\n")


def test_a_text_about_binary_patches_is_reviewed(tmp_path):
    from horizon.completion_review import review_prompt
    from horizon.coding import git
    git(tmp_path, "init", "-q")
    diff = "diff --git a/README.md b/README.md\n--- a/README.md\n+++ b/README.md\n@@ -1 +1 @@\n-Old\n+See GIT binary patch\n"
    assert review_prompt(tmp_path, lambda _: diff, "Goal", ["Done"], 20_000)


# Found by Hermes in the last review

@pytest.mark.parametrize("name, args", [
    ("replace_text", {"before": "A = 1\nPASSWORD = \"hunter2hunter2\"", "after": "A = 1\nPASSWORD = \"[redacted]\""}),
    ("write_file", {"content": "PASSWORD = \"[redacted]\"\nA = 1\nPASSWORD = \"[redacted]\"\n"})])
def test_a_mark_elsewhere_in_the_file_or_its_line_endings_do_not_let_one_through(tmp_path, name, args):
    runtime, conversation, run = open_chat(tmp_path)
    before = b"PASSWORD = \"[redacted]\"\r\nA = 1\r\nPASSWORD = \"hunter2hunter2\"\r\n"
    (tmp_path / "settings.py").write_bytes(before)
    result = asyncio.run(runtime._tool(run, name, {"path": "settings.py", **args}, conversation, None, runtime.toolbox))
    assert "holds a secret" in result["error"] and (tmp_path / "settings.py").read_bytes() == before


@pytest.mark.parametrize("patch", [
    "--- a/settings.py\n+++ b/settings.py\n@@ -2,2 +2,2 @@\n A = 1\n-PASSWORD = \"hunter2hunter2\"\n+PASSWORD = \"[redacted]\"\n",
    "*** Begin Patch\n*** Update File: settings.py\n@@\n A = 1\n-PASSWORD = \"hunter2hunter2\"\n+PASSWORD = \"[redacted]\"\n*** End Patch"])
def test_a_mark_elsewhere_in_the_file_does_not_let_a_patch_through(tmp_path, patch):
    runtime, _, _ = open_chat(tmp_path)
    (tmp_path / "settings.py").write_text("PASSWORD = \"[redacted]\"\nA = 1\nPASSWORD = \"hunter2hunter2\"\n")
    assert "holds a secret" in runtime._writes_mark("apply_patch", {"patch": patch}, runtime.toolbox)
    other = patch.replace("-PASSWORD = \"hunter2hunter2\"", " PASSWORD = \"hunter2hunter2\"").replace("PASSWORD = \"[redacted]\"", "# Not [redacted]")
    assert runtime._writes_mark("apply_patch", {"patch": other}, runtime.toolbox) is None


def test_a_report_that_cannot_be_saved_at_first_leaves_the_work_completed(tmp_path):
    runtime, origin, _ = open_chat(tmp_path)
    store = runtime.store
    run = runtime.ledger.start(store.create_conversation()["id"], "ollama", "m", "chat", "Fix it",
                               {"origin_conversation": origin, "origin_repository": "shop"})["id"]
    save, failed = store.add_message, []

    def once(*args, **options):
        if failed:
            return save(*args, **options)
        failed.append(save(*args, **options))
        raise OSError("disk")
    store.add_message = once
    assert runtime._finish(run, "completed") == "completed" and store.get_run(run)["status"] == "completed"
    assert len([item for item in store.messages(origin) if "code work in shop is done" in item["content"]]) == 1


def test_no_answer_is_published_once_a_stop_is_saved(tmp_path):
    from horizon.ledger import StopRequested
    runtime, conversation, run = open_chat(tmp_path)
    save = runtime._persist_message

    def meanwhile(*args):  # The other server cannot save its stop while the answer is being published.
        other = sqlite3.connect(runtime.store.path, timeout=0)
        with pytest.raises(sqlite3.OperationalError):
            other.execute("BEGIN IMMEDIATE")
        other.close()
        return save(*args)
    runtime._persist_message = meanwhile
    runtime._settle_reply(run, conversation, None, {"role": "assistant", "content": "First"}, None)
    runtime._persist_message = save
    assert runtime.ledger.stop(run) == "requested"
    with pytest.raises(StopRequested):
        runtime._settle_reply(run, conversation, None, {"role": "assistant", "content": "All done"}, None)
    assert [item["content"] for item in runtime.store.messages(conversation) if item["role"] == "assistant"] == ["First"]


def test_a_reader_left_over_from_an_ended_run_takes_no_news(tmp_path):
    from horizon.ledger import RunInactive
    from horizon.teamtalk import TeamTalk
    runtime, conversation, run = open_chat(tmp_path)
    runtime.room = room = TeamTalk(runtime.store, runtime)  # Not a whole server, which answers for agents that are idle.
    room.store._transaction(lambda conn: room._add(conn, conversation, "Anna", {
        "kind": "chat", "status": "working", "detail": "g", "mark": "m", "worker": "horizon"}))
    room.write("Keep the old file", conversation)
    runtime.ledger.finish(run, "interrupted")
    with pytest.raises(RunInactive):
        asyncio.run(runtime._room_news(run, conversation, None, [], can_write=True))
    assert [item["text"] for item in room.news(conversation)] == ["Keep the old file"]


def test_every_open_check_is_run_once_more(tmp_path):
    runtime, conversation, run = open_chat(tmp_path)
    items = [{"id": name, "command": name[0]} for name in ("a1", "a2", "b1")]
    done, ran = set(), []

    async def gap(*_):
        left = [item for item in items if item["id"] not in done]
        return ("open" if left else None), left

    async def verify(run_id, conversation_id, agent, toolbox, group, **_):
        ran.append([item["id"] for item in group])
        done.update(ran[-1])
        return "Ran."
    runtime._criteria_gap, runtime._verify_on_stop = gap, verify
    runtime.ledger.criterion_command = lambda _, item: [item["command"]]
    toolbox = object.__new__(CodingTools)
    assert asyncio.run(runtime._recheck(run, conversation, None, toolbox, None, False)) == (None, [], "Ran. Ran.")
    assert ran == [["a1", "a2"], ["b1"]]


def test_a_trial_on_other_files_is_no_result(tmp_path, monkeypatch):
    runtime, _, run = open_chat(tmp_path)
    task, ran = {"repository_id": "r", "path": str(tmp_path), "id": "t"}, []

    async def snapshot(_):
        return "new", False

    async def execute(self, *_):
        ran.append(1)
        return {"command_completed": True, "returncode": 1, "stdout": ""}
    monkeypatch.setattr(runtime, "_verification_snapshot", snapshot)
    monkeypatch.setattr(CodingTools, "execute", execute)
    config = {"verification": ["make", "test"], "budgets": {"verification_seconds": 5}, "_check_before": ("old", True),
              "_check_result": {"command_completed": True, "returncode": 0, "stdout": ""}}
    asyncio.run(runtime._auto_repository_check(run, task, config))
    assert ran and [item["outcome"] for item in kinds(runtime.store, run, "repository_verification")] == ["failed"]


def test_the_newest_results_get_the_room_kept_for_a_summary(tmp_path):
    calls = [{"id": str(index), "type": "function", "function": {"name": "read_file", "arguments": "{}"}} for index in range(12)]
    messages = [{"role": "system", "content": "S"}, {"role": "user", "content": "Look"},
                {"role": "assistant", "content": "", "tool_calls": calls},
                *({"role": "tool", "tool_call_id": call["id"], "content": json.dumps({"content": "found " + "x" * 2_000})} for call in calls),
                {"role": "user", "notice": True, "content": "One call was not run."}]
    kept = [budget for budget in range(3_000, 7_000, 100)
            if any(item["role"] == "tool" for item in _bound_protocol_messages(messages, budget))]
    alone = [budget for budget in range(3_000, 7_000, 100)
             if any(item["role"] == "tool" for item in _bounded(messages, budget, reserve=False))]
    assert kept == alone


def test_a_cancelled_skill_test_leaves_no_program_behind(tmp_path, monkeypatch):
    import sys
    from horizon import skilltests
    tester = skilltests.SkillTester(Store(tmp_path / "s.sqlite"), tmp_path / "s.sqlite")
    real, child = asyncio.create_subprocess_exec, tmp_path / "child"

    async def starts_one(*_, **options):
        return await real(sys.executable, "-c", "import pathlib, subprocess, sys, time\nchild = subprocess.Popen(['sleep', '30'])\n"
                          "pathlib.Path(sys.argv[1]).write_text(str(child.pid) + '.')\ntime.sleep(30)", str(child), **options)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", starts_one)

    def alive(pid):
        try:
            return open(f"/proc/{pid}/stat").read().rsplit(")", 1)[1].split()[0] != "Z"
        except OSError:
            return False

    async def scenario():
        task = asyncio.create_task(tester._test("s"))
        while not (child.exists() and child.read_text().endswith(".")):
            await asyncio.sleep(0.01)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        for _ in range(100):
            if not alive(child.read_text()[:-1]):
                return True
            await asyncio.sleep(0.02)
    assert asyncio.run(scenario())


def test_the_found_words_are_in_what_a_search_shows(tmp_path):
    runtime, conversation, _ = open_chat(tmp_path)
    runtime.store.add_message(conversation, "user", "\u00df" * 700 + " We live in the Lange Stra\u00dfe now")
    found, = runtime.store.search_past_chats("STRASSE", scope="conversation", conversation_id=conversation, through_rowid=10_000)
    assert "Lange Stra\u00dfe" in found["content"]


def test_a_draft_skill_shows_the_run_that_succeeded_first(tmp_path):
    from horizon.learning import _tool_steps
    runtime, conversation, run = open_chat(tmp_path)

    def used(run_id, number, tool):
        runtime._event(run_id, "tool_started", {"activity_id": f"{number}", "tool": tool, "arguments": {}})
        runtime._event(run_id, "tool_result", {"activity_id": f"{number}", "tool": tool, "status": "done", "result": {"ok": True}})
    for number in range(8):
        used(run, number, "read_file")
    runtime.ledger.finish(run, "interrupted")
    again = runtime.ledger.start(conversation, "ollama", "m", "chat", "g", {}, parent_id=run)["id"]
    used(again, 8, "apply_patch")
    used(again, 9, "run_verification")
    steps = _tool_steps(runtime.store, {"run_id": again})
    assert len(steps) == 8 and "apply_patch" in steps[-2] and "run_verification" in steps[-1]
