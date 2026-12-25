"""Faults found in a second search of the harness on 2026-12-25, each with the case that showed it."""
import asyncio
import json

import pytest

from horizon.providers import ProviderAllowance, ProviderError, ProviderUnavailable
from horizon.redaction import sanitize_json_value, sanitize_text
from horizon.runtime import Runtime
from horizon.runtime_recovery import FAILED_CALLS, STUCK_FAILED_CALLS
from horizon.session_context import read_guidance_document
from horizon.store import Store
from horizon.tools import Toolbox

from test_ade import ScriptedProvider, text, use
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


def test_empty_values_keep_their_meaning():
    value = {"auth": None, "password": "", "cookie": False}
    assert sanitize_json_value(value) == value


@pytest.mark.parametrize("name, args", [
    ("write_file", {"content": "PASSWORD = \"[redacted]\"\nDEBUG = False\n"}),
    ("replace_text", {"before": "DEBUG = True", "after": "DEBUG = False  # PASSWORD = \"[redacted]\""})])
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
