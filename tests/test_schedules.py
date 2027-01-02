"""Scheduled dispatch uses the real API, SQLite and runtime; only the provider is scripted."""
import asyncio
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from horizon import goals as goal_work, leads as lead_work, runtime_recovery, schedules
from horizon.errors import RunBusyError
from horizon.leads import HERMES, MAX_LEAD_TURNS
from horizon.providers import ProviderAllowance, ProviderUnavailable
from test_ade import ScriptedProvider, application, finish, text
from test_leads import CLAUDE_LEAD, add_program, lead_with, tell, words


def client_for(app):
    return TestClient(app, base_url="http://127.0.0.1")


def conversation(client):
    return client.post("/api/conversations", json={"title": "Sample chat"}).json()["conversation"]["id"]


def when(seconds):
    return datetime.fromtimestamp(time.time() + seconds, timezone.utc).isoformat()


def create(client, thread, **fields):
    response = client.post(f"/api/conversations/{thread}/schedules", json={
        "content": "Summarize the sample notes", "cadence": "once", "start_at": when(600), **fields,
    })
    assert response.status_code == 200, response.text
    return response.json()["schedule"]


def listed(client, thread):
    response = client.get(f"/api/conversations/{thread}/schedules")
    assert response.status_code == 200, response.text
    return response.json()["schedules"]


def action(client, job, name):
    return client.post(f"/api/schedules/{job['id']}/{name}", json={"revision": job["revision"]})


def test_run_now_is_durable_and_stale_requests_cannot_replay_it(tmp_path):
    provider = ScriptedProvider(lambda *_: text("Sample summary"))
    with client_for(application(tmp_path, provider)) as client:
        thread = conversation(client)
        job = create(client, thread)
    with client_for(application(tmp_path, provider)) as client:
        assert listed(client, thread) == [job]
        started = action(client, job, "run-now")
        assert started.status_code == 200, started.text
        last = started.json()["schedule"]
        assert last["next_run_at"] is None and last["last_run_at"]
        assert finish(client, last["last_run_id"])["run"]["status"] == "completed"
        assert action(client, job, "run-now").status_code == 409
    with client_for(application(tmp_path, provider)) as client:
        assert listed(client, thread)[0]["last_status"] == "completed"
        assert action(client, last, "run-now").status_code == 409
        messages = client.get(f"/api/conversations/{thread}").json()["messages"]
        assert [item["content"] for item in messages if item["role"] == "user"] == [job["content"]]
    assert len(provider.requests) == 1


def test_scheduled_goal_uses_the_normal_goal_driver_and_permissions(tmp_path, monkeypatch):
    monkeypatch.setenv("HORIZON_GOALS", "1")
    provider = ScriptedProvider(lambda *_: text('{"steps": ["Summarize notes"]}'))
    app = application(tmp_path, provider)
    with client_for(app) as client:
        thread = conversation(client)
        job = create(client, thread, kind="goal")
        response = action(client, job, "run-now")
        assert response.status_code == 200, response.text
        last = response.json()["schedule"]
        goal = client.get(f"/api/goals/{last['last_goal_id']}").json()["goal"]
        assert goal["text"] == job["content"] and goal["conversation_id"] == thread
        assert goal["access"] == []
        assert last["next_run_at"] is None and last["last_run_id"] is None
        assert [item["content"] for item in app.state.store.messages(thread) if item["role"] == "user"].count(job["content"]) == 1


def test_scheduled_lead_turns_do_not_reset_unattended_limits(tmp_path, monkeypatch):
    monkeypatch.setenv("HORIZON_LEADS", "1")
    provider = ScriptedProvider(lambda *_: text("Sample lead report"))
    app = application(tmp_path, provider)
    with client_for(app) as client:
        thread = conversation(client)
        response = client.put(f"/api/conversations/{thread}/lead", json={"enabled": True})
        assert response.status_code == 200, response.text
        leads = app.state.runtime.leads
        leads._write("UPDATE lead_chats SET turns=?,starts=3 WHERE conversation_id=?", (MAX_LEAD_TURNS - 1, thread))
        job = create(client, thread, kind="lead", cadence="daily")
        response = action(client, job, "run-now")
        assert response.status_code == 200, response.text
        last = response.json()["schedule"]
        assert finish(client, last["last_run_id"])["run"]["status"] == "completed"
        assert leads.lead(thread)["turns"] == MAX_LEAD_TURNS and leads.lead(thread)["starts"] == 3
        assert action(client, last, "run-now").status_code == 409
        assert len(app.state.store.runs(thread)) == 1


@pytest.mark.parametrize("automatic", [False, True])
def test_stale_second_server_cannot_insert_a_run_even_after_the_winner_finishes(tmp_path, monkeypatch, automatic):
    provider = ScriptedProvider(lambda *_: text("Sample summary"))
    first, second = (application(tmp_path, provider) for _ in range(2))
    ready, release = threading.Event(), threading.Event()
    clock = int(time.time())

    async def hold_polling(_):
        await asyncio.Future()  # Both servers are driven explicitly in this test.

    async def wait_before_start(_):
        ready.set()
        assert await asyncio.to_thread(release.wait, 5)

    monkeypatch.setattr(schedules.Schedules, "run", hold_polling)
    monkeypatch.setattr(schedules, "time", SimpleNamespace(time=lambda: clock))
    monkeypatch.setattr(second.state.schedules, "check_usage", wait_before_start)
    with client_for(first) as a, client_for(second) as b, ThreadPoolExecutor() as pool:
        thread = conversation(a)
        start = clock + 3600
        job = create(a, thread, cadence="daily", start_at=schedules.iso(start))
        if automatic:
            clock = start
            pending = pool.submit(b.portal.call, second.state.schedules.dispatch_due)
        else:
            pending = pool.submit(action, b, job, "run-now")
        try:
            assert ready.wait(5)
            if automatic:
                assert a.portal.call(first.state.schedules.dispatch_due)
                accepted = listed(a, thread)[0]
                assert accepted["next_run_at"] == schedules.iso(start + 86400)
            else:
                winner = action(a, job, "run-now")
                assert winner.status_code == 200, winner.text
                accepted = winner.json()["schedule"]
                assert accepted["next_run_at"] == job["next_run_at"]
            assert finish(a, accepted["last_run_id"])["run"]["status"] == "completed"
        finally:
            release.set()
        rejected = pending.result(timeout=5)
        if automatic:
            assert rejected is True  # It saw the slot, but could not commit it a second time.
        else:
            assert rejected.status_code == 409
        assert listed(b, thread) == [{**accepted, "last_status": "completed"}]
        assert [run["id"] for run in first.state.store.runs(thread)] == [accepted["last_run_id"]]
        assert sum(m["role"] == "user" for m in second.state.store.messages(thread)) == 1


def test_arc_creation_requires_asserted_owner_intent(tmp_path):
    app = application(tmp_path, ScriptedProvider(lambda *_: text()))
    with client_for(app) as client:
        thread = conversation(client)
        payload = {"kind": "chat", "content": "Write the sample brief", "cadence": "daily", "start_at": when(600)}
        with pytest.raises(HTTPException) as refusal:
            client.portal.call(app.state.schedules.create, thread, payload)
        assert refusal.value.status_code == 403 and listed(client, thread) == []
        job = client.portal.call(lambda: app.state.schedules.create(thread, payload, owner_authorized=True))
        assert listed(client, thread) == [job]


def test_schedules_refuse_cross_origin_writes_and_permission_overrides(tmp_path):
    with client_for(application(tmp_path, ScriptedProvider(lambda *_: text()))) as client:
        thread = conversation(client)
        path = f"/api/conversations/{thread}/schedules"
        payload = {"content": "Sample work", "cadence": "once", "start_at": when(600)}
        assert client.post(path, json=payload, headers={"Origin": "https://example.test"}).status_code == 403
        for forbidden in ({"access": ["commands"]}, {"allow_web": True}, {"past_chat_search": "user"},
                          {"budgets": {"tool_calls": 100}}, {"start_at": "2030-01-01T09:00"},
                          {"timezone": "Not/A_Zone"}, {"cadence": "interval", "hours": True}):
            assert client.post(path, json={**payload, **forbidden}).status_code == 422
        assert listed(client, thread) == []


def test_elapsed_schedule_waits_for_usage_and_catches_up_once(tmp_path, monkeypatch):
    class CodexStub(ScriptedProvider):
        provider_id = "codex"
        used = 90

        @property
        def codex(self):
            return self

        async def usage(self):
            return [{"used_percent": self.used}]

        async def describe(self, **_):
            return {"model": self.model, "models": [self.model], "configured": True}

        async def close(self):
            pass

    provider = CodexStub(lambda *_: text("Sample summary"))
    clock = float(int(time.time()))
    monkeypatch.setattr(schedules, "time", SimpleNamespace(time=lambda: clock))
    monkeypatch.setenv("HORIZON_GOAL_MAX_USAGE", "75")
    app = application(tmp_path, provider)
    with client_for(app) as client:
        thread = conversation(client)
        start = clock + 60
        job = create(client, thread, cadence="interval", hours=4, start_at=schedules.iso(start))
        assert action(client, job, "run-now").status_code == 503
        assert app.state.store.runs(thread) == []
    clock = start + 4 * 3600 * 3 + 60  # Three additional slots went by while the server was down.
    restarted = application(tmp_path, provider)
    with client_for(restarted) as client:
        for _ in range(50):
            held = listed(client, thread)[0]
            if held["note"]:
                break
            time.sleep(0.02)
        assert "Codex usage" in held["note"] and held["last_run_at"] is None
        assert restarted.state.store.runs(thread) == []
        provider.used = 25
        clock += 301
        client.portal.call(restarted.state.schedules.dispatch_due)
        ran = listed(client, thread)[0]
        assert ran["next_run_at"] == schedules.iso(start + 4 * 3600 * 4)
        assert finish(client, ran["last_run_id"])["run"]["status"] == "completed"
        assert not client.portal.call(restarted.state.schedules.dispatch_due)
        assert len(restarted.state.store.runs(thread)) == len(provider.requests) == 1


def test_daily_schedule_uses_original_wall_time_after_dst_gap():
    zone = ZoneInfo("America/New_York")
    first = datetime(2027, 3, 13, 2, 30, tzinfo=zone).timestamp()
    job = {"cadence": "daily", "zone": zone.key, "start_at": first, "due_at": first}
    gap = schedules.next_slot(job, first)
    assert datetime.fromtimestamp(gap, zone).strftime("%m-%d %H:%M %Z") == "03-14 03:30 EDT"
    job["due_at"] = gap
    assert datetime.fromtimestamp(schedules.next_slot(job, gap), zone).strftime("%m-%d %H:%M %Z") == "03-15 02:30 EDT"


def test_schedule_cannot_displace_a_planned_resume(tmp_path, monkeypatch):
    monkeypatch.setenv("HORIZON_AUTO_RESUME", "1")
    app = application(tmp_path, ScriptedProvider(lambda *_: text()))
    with client_for(app) as client:
        thread = conversation(client)
        job = create(client, thread)
        ledger = app.state.ledger
        previous = ledger.start(thread, "ollama", "test-model", "chat", "Original work", {})["id"]
        ledger.finish(previous, "interrupted", resume_at=time.time() + 60)
        # Simulate a previous run becoming resumable while the scheduler checks usage.
        async def mark_resume(_):
            app.state.store._transaction(lambda conn: conn.execute(
                "INSERT INTO run_resumes VALUES (?, ?, ?)", (previous, time.time() + 60, "test")))

        ledger.clear_resume(previous)
        app.state.schedules.check_usage = mark_resume
        assert action(client, job, "run-now").status_code == 409
        assert ledger.resume_planned(previous)
        assert [r["id"] for r in app.state.store.runs(thread)] == [previous]
        assert listed(client, thread) == [job]


def test_server_without_goals_leaves_due_goal_for_capable_server(tmp_path, monkeypatch):
    provider = ScriptedProvider(lambda *_: text('{"steps": ["Sample work"]}'))
    monkeypatch.setenv("HORIZON_GOALS", "1")
    capable = application(tmp_path, provider)
    with client_for(capable) as client:
        thread = conversation(client)
        goal = create(client, thread, kind="goal")
    monkeypatch.setenv("HORIZON_GOALS", "0")
    other = application(tmp_path, provider)
    with client_for(other) as client:
        other.state.store._transaction(lambda conn: conn.execute(
            "UPDATE schedules SET due_at=? WHERE id=?", (time.time() - 1, goal["id"])))
        assert not client.portal.call(other.state.schedules.dispatch_due)
        assert action(client, goal, "run-now").status_code == 503
        assert not listed(client, thread)[0]["paused"]
        assert listed(client, thread)[0]["note"] is None


async def test_usage_guard_keeps_the_existing_hermes_fallback(tmp_path, monkeypatch):
    async def unavailable():
        return []

    monkeypatch.setenv("HORIZON_GOAL_MAX_USAGE", "75")
    app = application(tmp_path, ScriptedProvider(lambda *_: text()))
    app.state.schedules.read_usage = unavailable
    await app.state.schedules.check_usage(HERMES)
    with pytest.raises(HTTPException) as blocked:
        await app.state.schedules.check_usage("codex")
    assert blocked.value.status_code == 503


def test_unattended_lead_cap_is_checked_in_the_run_transaction(tmp_path, monkeypatch):
    monkeypatch.setenv("HORIZON_LEADS", "1")
    app = application(tmp_path, ScriptedProvider(lambda *_: text()))
    with client_for(app) as client:
        thread = conversation(client)
        assert client.put(f"/api/conversations/{thread}/lead", json={"enabled": True}).is_success
        leads = app.state.runtime.leads
        lead, turn = leads.lead(thread), leads.lead_turn(thread, owner=False)
        leads._write("UPDATE lead_chats SET turns=? WHERE conversation_id=?", (MAX_LEAD_TURNS, thread))
        with pytest.raises(RunBusyError):
            client.portal.call(leads.turn, lead, "Stale unattended turn", turn)
        assert app.state.store.runs(thread) == []
        assert leads.lead(thread)["turns"] == MAX_LEAD_TURNS


async def hold(_):
    await asyncio.Future()  # The test drives this background worker itself.


def test_schedule_waits_for_a_message_the_lead_still_has_to_answer(tmp_path, monkeypatch):
    monkeypatch.setenv("HORIZON_LEADS", "1")
    monkeypatch.setattr(lead_work.Supervisor, "run", hold)
    add_program(monkeypatch, tmp_path, "claude", CLAUDE_LEAD + f"""
flag = pathlib.Path({str(tmp_path / "limited")!r})
if flag.exists(): reply("Late: " + message)
else:
    flag.write_text("")
    say(type="rate_limit_event", rate_limit_info={{"status": "rejected", "resetsAt": time.time() + 3600}})
    say(type="result", is_error=True, result="usage limit reached")
""")
    with client_for(application(tmp_path, ScriptedProvider(lambda *_: text()))) as client:
        thread, leads = lead_with(client, "claude-code"), client.app.state.runtime.leads
        assert tell(client, thread, "Hello there")["run"]["status"] == "failed"
        job = create(client, thread, kind="lead", cadence="daily")
        leads.hold_worker("claude-code", 0)  # The limit has reset, and the lead has not had its turn yet.
        refused = action(client, job, "run-now")
        assert refused.status_code == 409 and "earlier message" in refused.json()["detail"]
        client.portal.call(lead_work.Supervisor(leads).advance)
        finish(client, client.app.state.store.latest_run(thread)["id"])
        assert "Hello there" in words(client, thread)[-1]
        ran = action(client, job, "run-now")
        assert ran.status_code == 200, ran.text
        assert finish(client, ran.json()["schedule"]["last_run_id"])["run"]["status"] == "completed"


@pytest.mark.parametrize("cut_off", ["claude-code", "horizon"])
def test_schedule_waits_for_a_program_lead_that_a_restart_cut_off(tmp_path, monkeypatch, cut_off):
    monkeypatch.setenv("HORIZON_LEADS", "1")
    monkeypatch.setattr(lead_work.Supervisor, "run", hold)
    add_program(monkeypatch, tmp_path, "claude", CLAUDE_LEAD + 'reply("Back: " + message)\n')
    with client_for(application(tmp_path, ScriptedProvider(lambda *_: text()))) as client:
        thread, app = lead_with(client, "claude-code"), client.app
        job = create(client, thread, kind="lead", cadence="daily")
        # The runtime has already dropped its own plan for this run; the supervisor has not looked yet.
        program = cut_off == "claude-code"
        run = app.state.ledger.start(thread, cut_off if program else "ollama", "default", "chat", "Hello there",
                                     {"lead": True, **({"worker_seconds": 60} if program else {})})["id"]
        app.state.ledger.finish(run, "interrupted")
        app.state.ledger.clear_resume(run)
        if program:
            assert action(client, job, "run-now").status_code == 409
            client.portal.call(lead_work.Supervisor(app.state.runtime.leads).advance)
            finish(client, app.state.store.latest_run(thread)["id"])
            assert "Hello there" in words(client, thread)[-1]
        ran = action(client, job, "run-now")  # Nobody sends a Horizon lead's message again, so there is nothing to wait for.
        assert ran.status_code == 200, ran.text
        assert finish(client, ran.json()["schedule"]["last_run_id"])["run"]["status"] == "completed"


@pytest.mark.parametrize("kind", ["goal", "chat"])
@pytest.mark.parametrize("connection, paused", [("unavailable", False), ("sign_in", True)])
def test_a_short_codex_outage_does_not_pause_a_schedule(tmp_path, monkeypatch, kind, connection, paused):
    class CodexStub(ScriptedProvider):
        provider_id = "codex"
        up = False

        @property
        def codex(self):
            return self

        async def usage(self):
            return [{"used_percent": 1}]

        async def describe(self, **_):
            return {"model": self.model, "models": [self.model], "configured": True} if self.up else {
                "model": "", "models": [], "configured": False, "connection": connection, "detail": "No Codex just now"}

        async def close(self):
            pass

    monkeypatch.setenv("HORIZON_GOALS", "1")
    monkeypatch.setattr(schedules.Schedules, "run", hold)
    clock = time.time()
    monkeypatch.setattr(schedules, "time", SimpleNamespace(time=lambda: clock))
    provider = CodexStub(lambda *_: text('{"steps": ["Sample work"]}'))
    with client_for(application(tmp_path, provider)) as client:
        thread, dispatch = conversation(client), client.app.state.schedules.dispatch_due
        create(client, thread, kind=kind, cadence="daily", start_at=schedules.iso(clock + 600))
        clock += 601
        assert client.portal.call(dispatch)
        held = listed(client, thread)[0]
        assert held["note"] == "No Codex just now" and held["paused"] is paused and held["last_run_at"] is None
        provider.up = True
        clock += 301
        assert client.portal.call(dispatch) is not paused
        assert bool(listed(client, thread)[0]["last_run_at"]) is not paused


def down_for(monkeypatch, outages):
    """A provider that is down for the first ``outages`` requests. Planned retries are due at once."""
    monkeypatch.setenv("HORIZON_AUTO_RESUME", "1")
    monkeypatch.setattr(runtime_recovery, "CHAT_RETRY_WAITS", ())
    monkeypatch.setattr(runtime_recovery, "OUTAGE_DELAYS", (0, 0, 0))

    def respond(*_):
        if len(provider.requests) <= outages:
            raise ProviderUnavailable("Could not connect to provider")
        return text("Sample summary")
    provider = ScriptedProvider(respond)
    return provider


def test_a_scheduled_chat_is_sent_again_after_an_outage(tmp_path, monkeypatch):
    provider = down_for(monkeypatch, 2)
    app = application(tmp_path, provider)
    with client_for(app) as client:
        thread, runtime = conversation(client), app.state.runtime
        job = create(client, thread)  # Once: nothing else would ever start it again.
        first = action(client, job, "run-now").json()["schedule"]["last_run_id"]
        assert "continue this by itself" in finish(client, first)["run"]["error"]
        assert listed(client, thread)[0]["last_status"] == "failed"
        for _ in range(2):
            client.portal.call(runtime.resume_due)
            last = app.state.store.latest_run(thread)["id"]
            finish(client, last)
        assert app.state.store.get_run(last)["status"] == "completed"
        done = listed(client, thread)[0]
        assert done["finished"] and done["last_status"] == "completed" and done["last_run_id"] == first
        messages = [(item["role"], item["content"]) for item in app.state.store.messages(thread)]
        assert [said for role, said in messages if role == "user"] == [job["content"]]
        assert messages[-1] == ("assistant", "Sample summary")
        client.portal.call(runtime.resume_due)
        assert len(app.state.store.runs(thread)) == len(provider.requests) == 3


def test_a_scheduled_chat_is_not_sent_again_for_ever(tmp_path, monkeypatch):
    provider = down_for(monkeypatch, 100)
    app = application(tmp_path, provider)
    with client_for(app) as client:
        thread = conversation(client)
        finish(client, action(client, create(client, thread), "run-now").json()["schedule"]["last_run_id"])
        for _ in range(runtime_recovery.MAX_AUTO_RESUMES + 2):
            client.portal.call(app.state.runtime.resume_due)
            last = finish(client, app.state.store.latest_run(thread)["id"])["run"]
        assert len(app.state.store.runs(thread)) == 1 + runtime_recovery.MAX_AUTO_RESUMES
        assert last["status"] == "failed" and "by itself" not in last["error"]
        assert listed(client, thread)[0]["last_status"] == "failed"


def test_a_message_of_the_owner_is_still_not_sent_again(tmp_path, monkeypatch):
    app = application(tmp_path, down_for(monkeypatch, 100))
    with client_for(app) as client:
        thread = conversation(client)
        assert tell(client, thread, "Hello there")["run"]["status"] == "failed"
        client.portal.call(app.state.runtime.resume_due)
        assert len(app.state.store.runs(thread)) == 1


@pytest.mark.parametrize("cadence, waits", [("once", True), ("daily", False)])
def test_a_one_time_chat_waits_for_an_allowance_that_resets_days_later(tmp_path, monkeypatch, cadence, waits):
    monkeypatch.setenv("HORIZON_AUTO_RESUME", "1")
    resets = time.time() + 48 * 3600

    def respond(*_):
        if len(provider.requests) == 1:
            raise ProviderAllowance("The weekly limit is used up")
        return text("Sample summary")

    async def allowance_resets_at():
        return resets
    provider = ScriptedProvider(respond)
    provider.allowance_resets_at = allowance_resets_at
    app = application(tmp_path, provider)
    with client_for(app) as client:
        thread, store = conversation(client), app.state.store
        first = action(client, create(client, thread, cadence=cadence), "run-now").json()["schedule"]["last_run_id"]
        assert ("about 48 hours" in finish(client, first)["run"]["error"]) is waits
        assert app.state.ledger.resume_planned(first) is waits
        client.portal.call(app.state.runtime.resume_due)
        assert len(store.runs(thread)) == 1  # Not before the reset.
        store._transaction(lambda conn: conn.execute("UPDATE run_resumes SET resume_at=resume_at-?", (48 * 3600 + 120,)))
        client.portal.call(app.state.runtime.resume_due)
        finish(client, store.latest_run(thread)["id"])
        assert listed(client, thread)[0]["last_status"] == ("completed" if waits else "failed")


@pytest.mark.parametrize("stopped", ["incomplete", "cancelled", "failed"])
def test_the_status_follows_a_run_that_the_owner_resumes(tmp_path, stopped):
    app = application(tmp_path, ScriptedProvider(lambda *_: text("Sample summary")))
    with client_for(app) as client:
        thread, store = conversation(client), app.state.store
        first = action(client, create(client, thread), "run-now").json()["schedule"]["last_run_id"]
        finish(client, first)
        store._transaction(lambda conn: conn.execute("UPDATE runs SET status=? WHERE id=?", (stopped, first)))
        assert listed(client, thread)[0]["last_status"] == stopped
        tell(client, thread, "Something else")  # Another message says nothing about the job.
        assert listed(client, thread)[0]["last_status"] == stopped
        store._transaction(lambda conn: conn.execute("DELETE FROM runs WHERE id<>?", (first,)))
        resumed = client.post(f"/api/runs/{first}/resume")
        assert resumed.status_code == 200, resumed.text
        finish(client, resumed.json()["run"]["id"])
        assert listed(client, thread)[0]["last_status"] == "completed"


def test_a_planned_retry_holds_up_no_schedule_once_retries_are_switched_off(tmp_path, monkeypatch):
    monkeypatch.setenv("HORIZON_AUTO_RESUME", "1")

    def respond(*_):
        if len(provider.requests) == 1:
            raise ProviderAllowance("The weekly limit is used up")
        return text("Sample summary")

    async def allowance_resets_at():
        return time.time() + 72 * 3600
    provider = ScriptedProvider(respond)
    provider.allowance_resets_at = allowance_resets_at
    with client_for(application(tmp_path, provider)) as client:
        thread = conversation(client)
        finish(client, action(client, create(client, thread), "run-now").json()["schedule"]["last_run_id"])
        daily = create(client, thread, cadence="daily")
        assert action(client, daily, "run-now").status_code == 409  # The retry is still to come.
    monkeypatch.setenv("HORIZON_AUTO_RESUME", "0")
    with client_for(application(tmp_path, provider)) as client:
        ran = action(client, daily, "run-now")
        assert ran.status_code == 200, ran.text
        assert finish(client, ran.json()["schedule"]["last_run_id"])["run"]["status"] == "completed"


@pytest.mark.parametrize("kind", ["goal", "chat"])
def test_a_retry_that_a_newer_schedule_overtook_stays_dropped(tmp_path, monkeypatch, kind):
    """Retries are switched off while one is planned, another schedule starts, and they are switched on again."""
    monkeypatch.setenv("HORIZON_GOALS", "1")
    monkeypatch.setattr(goal_work.GoalDriver, "run", hold)
    provider = down_for(monkeypatch, 1)
    app = application(tmp_path, provider)
    with client_for(app) as client:
        thread, store, ledger = conversation(client), app.state.store, app.state.ledger
        older = ledger.start(thread, "ollama", "test-model", "chat", "Older work", {})["id"]
        ledger.finish(older, "failed")
        first = action(client, create(client, thread), "run-now").json()["schedule"]["last_run_id"]
        finish(client, first)
        assert ledger.resume_planned(first)
        # Work in a repository goes on even when it is not the latest in its chat, so each plan counts.
        store._transaction(lambda conn: conn.execute("INSERT INTO run_resumes VALUES (?,?,'test')", (older, time.time() + 3600)))
        other = conversation(client)
        elsewhere = ledger.start(other, "ollama", "test-model", "chat", "Other work", {})["id"]
        ledger.finish(elsewhere, "failed", resume_at=time.time() + 3600)

    def plans():
        with store._connection() as conn:
            return {row["run_id"]: row["resume_at"] for row in conn.execute("SELECT * FROM run_resumes")}

    monkeypatch.setenv("HORIZON_AUTO_RESUME", "0")
    with client_for(application(tmp_path, provider)) as client:
        newer = create(client, thread, kind=kind)
        kept = plans()[elsewhere]
        ran = action(client, newer, "run-now")
        assert ran.status_code == 200, ran.text
        if kind == "chat":
            finish(client, ran.json()["schedule"]["last_run_id"])
        assert plans() == {older: 0, first: 0, elsewhere: kept}
    count, asked = len(store.runs(thread)), len(provider.requests)
    monkeypatch.setenv("HORIZON_AUTO_RESUME", "1")
    again = application(tmp_path, provider)
    with client_for(again) as client:
        client.portal.call(again.state.runtime.resume_due)
        assert len(store.runs(thread)) == count and len(provider.requests) == asked
        assert plans() == {elsewhere: kept}
        assert store.events(first, kind="auto_resume_skipped")
