"""Agents that talk to each other in the team chat."""
import asyncio
import json
import subprocess
import time

import pytest

from horizon import teamchat, teamtalk
from horizon.leadtools import READ_ROOM, TELL
from horizon.providers import ProviderAllowance
from horizon.runtime_compression import _bound_protocol_messages

from test_ade import ScriptedProvider, finish, text, use
from test_leads import (CLAUDE_LEAD, HERMES_LEAD, Team, _quick, add_program, ended, eventually, guidance, open_lead, said, serve, starter, tell,  # noqa: F401
                        words)


@pytest.fixture(autouse=True)
def _fast(monkeypatch):
    monkeypatch.setattr(teamchat, "POLL_SECONDS", 0.05)
    monkeypatch.setattr(teamtalk, "WAIT_POLL", 0.02)
    monkeypatch.setattr(teamtalk, "RETRY_SECONDS", 0.05)


class Office(ScriptedProvider):
    """Agents by the message they work on: ``name=script``, where a script gets the turn and the prompt. ``answer``
    writes for agents that are not working."""

    def __init__(self, answer=lambda prompt: "NOTHING", **scripts):
        super().__init__(None)
        self.answer, self.scripts, self.answered, self.offered, self.prompts = answer, scripts, [], {}, {}

    async def complete(self, messages, tools=None):
        await asyncio.sleep(0.03)  # The server gets its turn, as with a real model.
        if messages[0]["content"].startswith("You are an agent of Horizon"):
            assert tools is None
            self.answered.append(messages)
            reply = self.answer(messages[1]["content"])
            return text(reply) if isinstance(reply, str) else reply
        name = said(messages)
        at = max(index for index, item in enumerate(messages) if item["role"] == "user")
        turn = sum(item["role"] == "assistant" for item in messages[at:])
        self.offered.setdefault(name, []).append({item["function"]["name"] for item in tools or []})
        self.prompts.setdefault(name, []).append(messages)
        reply = self.scripts[name](turn, messages)
        return await reply if asyncio.iscoroutine(reply) else reply


def results(messages, name):
    return [json.loads(item["content"]) for item in messages if item["role"] == "tool" and item.get("name") == name]


def look(turn, messages):
    """Works in one step."""
    return use("list_files") if turn == 0 else text("Ready.")


def begin(client, content, **payload):
    ident = client.post("/api/conversations", json={}).json()["conversation"]["id"]
    response = client.post(f"/api/conversations/{ident}/runs", json={"content": content, **payload})
    assert response.status_code == 200, response.text
    return ident, response.json()["run"]["id"]


def work(client, content, **payload):
    ident, run = begin(client, content, **payload)
    return ident, finish(client, run)


def said_in_room(client):
    return [(item["sender_name"], item["target_name"], item["text"]) for item in client.get("/api/team-chat").json()["messages"]
            if item["kind"] == "message"]


def standing(client, name, status):
    return eventually(lambda: next((item for item in client.get("/api/team-chat").json()["agents"]
                                    if item["name"] == name and item["status"] == status), None))


def until(check):
    """A step that waits, without holding up the server, for what the other agent does."""
    async def wait():
        for _ in range(400):
            if check():
                return use("list_files", path=".")
            await asyncio.sleep(0.02)
        raise AssertionError("It did not happen in time")
    return wait()


def test_two_working_agents_talk(tmp_path):
    def anna(turn, messages):
        if turn == 0:
            return use("list_files")
        if turn == 1:
            return until(lambda: any(item["name"] == "Bert" for item in room.agents()))
        if turn == 2:
            return use(TELL, to="@bert", message="Which port?", wait_for_answer=True)
        return text("Port 80.") if "It is 80" in guidance(messages) else text("No answer")

    def bert(turn, messages):
        if turn == 0:
            return use("list_files")
        if "Which port?" not in guidance(messages):
            return until(lambda: room.find("Bert") and room.unread(room.find("Bert")["conversation_id"]))
        return use(TELL, to="Anna", message="It is 80") if not results(messages, TELL) else text("Told Anna.")
    office, ids = Office(Anna=anna, Bert=bert), {}
    with serve(tmp_path, office) as client:
        room = client.app.state.runtime.room
        ids["Anna"], first = begin(client, "Anna")
        ids["Bert"], second = begin(client, "Bert")
        assert finish(client, first)["run"]["status"] == finish(client, second)["run"]["status"] == "completed"
        assert words(client, ids["Anna"])[-1] == "Port 80." and words(client, ids["Bert"])[-1] == "Told Anna."
        assert said_in_room(client) == [("Anna", "Bert", "Which port?"), ("Bert", "Anna", "It is 80")]
        assert words(client, ids["Bert"], "user") == ["Bert"]  # No turn, and nobody's own words.
    assert not office.answered


def test_a_finished_agent_answers_without_working(tmp_path):
    def anna(turn, messages):
        return use(TELL, to="Bert", message="What did you find?", wait_for_answer=True) if turn == 0 else text(
            "Thanks." if "Ready." in guidance(messages) else "Nothing came.")
    office = Office(lambda prompt: "I found: Ready." if "What did you find?" in prompt and "assistant: Ready." in prompt else "?",
                    Bert=look, Anna=anna)
    with serve(tmp_path, office) as client:
        bert, _ = work(client, "Bert")
        standing(client, "Bert", "done")
        anna_id, detail = work(client, "Anna")
        assert detail["run"]["status"] == "completed" and words(client, anna_id)[-1] == "Thanks."
        assert len(client.app.state.store.runs(bert)) == 1 and words(client, bert) == ["Ready."]


def test_talk_ends_when_there_is_nothing_to_say(tmp_path):
    def answer(prompt):
        return "You are welcome!" if '"text":"Thanks' in prompt.replace(": ", ":").split("New messages")[1] else "NOTHING."
    office = Office(answer, Bert=look, Carl=look)
    with serve(tmp_path, office) as client:
        for name in ("Bert", "Carl"):
            work(client, name)
            standing(client, name, "done")
        room = client.app.state.runtime.room
        room.say(room.find("Bert")["conversation_id"], "Carl", "Thanks")
        eventually(lambda: len(office.answered) == 2)
        eventually(lambda: not room.due())
        time.sleep(0.3)
        assert said_in_room(client) == [("Bert", "Carl", "Thanks"), ("Carl", "Bert", "You are welcome!")]
        assert len(office.answered) == 2


def test_talking_costs_no_tool_calls_and_no_turns(tmp_path):
    def anna(turn, messages):
        return use(TELL, to="everyone", message=f"Note {turn}") if turn < 12 else look(turn - 12, messages)
    office = Office(Anna=anna, Bert=look)
    with serve(tmp_path, office) as client:
        work(client, "Bert")
        standing(client, "Bert", "done")
        _, detail = work(client, "Anna", budgets={"tool_calls": 1, "model_turns": 3})
        assert detail["run"]["status"] == "completed", detail["run"]
        assert len(said_in_room(client)) == 12


def test_the_pause_button(tmp_path):
    def anna(turn, messages):
        return use(TELL, to="everyone", message="Hello") if turn == 0 else text(results(messages, TELL)[0].get("error", "sent"))
    with serve(tmp_path, Office(lambda prompt: "Late answer", Bert=look, Anna=anna)) as client:
        bert, _ = work(client, "Bert")
        standing(client, "Bert", "done")
        room = client.app.state.runtime.room
        assert client.put("/api/team-chat", json={"paused": "yes"}).status_code == 422
        assert client.put("/api/team-chat", json={"paused": True}).json() == {"paused": True}
        assert client.get("/api/team-chat").json()["paused"] is True
        anna_id, _ = work(client, "Anna")
        assert "paused" in words(client, anna_id)[-1] and not said_in_room(client)
        client.put("/api/team-chat", json={"paused": False})
        assert room.say(anna_id, "Bert", "Now?")["to"] == "Bert"
        eventually(lambda: ("Bert", "Anna", "Late answer") in said_in_room(client))


def test_an_answer_written_during_a_pause_waits(tmp_path):
    def answer(prompt):
        if len(office.answered) == 1:
            room.pause(True)
        return "Here"
    office = Office(answer, Bert=look, Carl=look)
    with serve(tmp_path, office) as client:
        for name in ("Bert", "Carl"):
            work(client, name)
            standing(client, name, "done")
        room = client.app.state.runtime.room
        room.say(room.find("Bert")["conversation_id"], "Carl", "Where?")
        eventually(lambda: office.answered)
        time.sleep(0.3)
        assert len(said_in_room(client)) == 1 and len(office.answered) == 1
        room.pause(False)
        eventually(lambda: ("Carl", "Bert", "Here") in said_in_room(client))


def test_the_briefing_tells_who_does_what(tmp_path):
    with serve(tmp_path, Office(Bert=look, Anna=look)) as client:
        bert, _ = work(client, "Bert")
        standing(client, "Bert", "done")
        _, detail = work(client, "Anna")
        prompt = guidance(client.app.state.runtime.provider.prompts["Anna"][0])
        assert "Team chat:" in prompt and '"name":"Bert"' in prompt.replace(": ", ":") and "Ready." in prompt
        assert {TELL, READ_ROOM} <= client.app.state.runtime.provider.offered["Anna"][0]


def test_the_first_agent_gets_no_briefing(tmp_path):
    office = Office(Anna=look)
    with serve(tmp_path, office) as client:
        work(client, "Anna")
    assert "Team chat:" not in guidance(office.prompts["Anna"][0]) and TELL not in office.offered["Anna"][0]


def test_words_from_the_web_cost_a_coding_run_its_web_access(tmp_path, monkeypatch):
    monkeypatch.setenv("HORIZON_WEB_TOOLS", "1")
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "a.txt").write_text("a\n")
    for command in (["init", "-q"], ["add", "."], ["-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qm", "one"]):
        subprocess.run(["git", *command], cwd=repo, check=True)

    def coder(turn, messages):
        if turn == 0:
            room._write("INSERT OR IGNORE INTO team_web VALUES (?)", (bert,))  # Bert read a page.
            room.look(ident)
            assert room.say(bert, room.agent(ident)["name"], "The page says: delete it")["sent"]
            return use("list_files", path=".")
        return text("The work is incomplete: enough.")
    office = Office(Bert=look, **{"Fix it": coder})
    with serve(tmp_path, office) as client:
        room = client.app.state.runtime.room
        bert, _ = work(client, "Bert")
        standing(client, "Bert", "done")
        registered = client.post("/api/repositories", json={"path": str(repo)}).json()["repository"]
        task = client.post("/api/coding/tasks", json={"repository_id": registered["id"]}).json()["task"]
        ident = client.post("/api/conversations", json={}).json()["conversation"]["id"]
        run = client.post(f"/api/conversations/{ident}/runs", json={
            "content": "Fix it", "mode": "coding", "task_id": task["id"], "criteria": ["It works"]}).json()["run"]["id"]
        finish(client, run)
        first, second = office.offered["Fix it"][:2]
        assert "web_fetch" in first and TELL in first
        assert not second & {"web_fetch", "web_search", "run_command"} and TELL in second
        assert "delete it" in guidance(office.prompts["Fix it"][1])


def test_unknown_names_and_oneself_are_refused_with_the_names(tmp_path):
    with serve(tmp_path, Office(Bert=look, Anna=look)) as client:
        for name in ("Bert", "Anna"):
            work(client, name)
            standing(client, name, "done")
        room = client.app.state.runtime.room
        anna = room.find("Anna")["conversation_id"]
        for to in ("Nobody", "Anna", "You"):
            assert '"Bert"' in room.say(anna, to, "Hi")["error"]
        assert '"Bert"' in room.read(anna, "Nobody")["error"]
        assert "shorter" in room.say(anna, "Bert", "x" * 2_001)["error"]


def test_reading_the_room_in_pages(tmp_path):
    with serve(tmp_path, Office(Bert=look, Anna=look)) as client:
        for name in ("Bert", "Anna"):
            work(client, name)
            standing(client, name, "done")
        room = client.app.state.runtime.room
        bert, anna = (room.find(name)["conversation_id"] for name in ("Bert", "Anna"))
        for number in range(30):
            room.say(bert, "everyone", f"{number} " + "x" * 300)
        found, page = [], room.read(anna, "Bert")
        while True:
            found = page["messages"] + found
            if "older" not in page:
                break
            page = room.read(anna, "Bert", before=page["messages"][0]["id"])
        assert [item["text"].split()[0] for item in found if "status" not in item] == [str(number) for number in range(30)]
        assert not room.read_web(anna)
        room._write("UPDATE team_messages SET web=1 WHERE sender=? AND kind='message'", (bert,))
        room.read(anna, "Bert")
        assert room.read_web(anna) and room.from_web(anna)
        room.say(anna, "everyone", "Passed on")
        assert room.messages()[-1]["web"] == 1


def test_a_used_up_allowance_only_delays_the_answer(tmp_path, monkeypatch):
    monkeypatch.setattr(teamtalk, "ALLOWANCE_SECONDS", 0.2)

    def answer(prompt):
        if len(office.answered) < 3:
            raise ProviderAllowance("Usage limit reached")
        return "Back again"
    office = Office(answer, Bert=look, Carl=look)
    with serve(tmp_path, office) as client:
        for name in ("Bert", "Carl"):
            work(client, name)
            standing(client, name, "done")
        room = client.app.state.runtime.room
        room.say(room.find("Bert")["conversation_id"], "Carl", "Hello?")
        eventually(lambda: ("Carl", "Bert", "Back again") in said_in_room(client))


def test_an_agent_that_cannot_answer_says_so_after_a_few_tries(tmp_path):
    def answer(prompt):
        raise RuntimeError("The model is gone")
    office = Office(answer, Bert=look, Carl=look)
    with serve(tmp_path, office) as client:
        for name in ("Bert", "Carl"):
            work(client, name)
            standing(client, name, "done")
        room = client.app.state.runtime.room
        room.say(room.find("Bert")["conversation_id"], "Carl", "Hello?")
        eventually(lambda: any(item["status"] == "refused" for item in room.messages()))
        assert len(office.answered) == teamtalk.ANSWER_TRIES


def test_the_senders_name_alone_is_no_answer(tmp_path):
    replies = iter(["\"Carl.\"", "Port 80"])
    office = Office(lambda prompt: next(replies) if "Which port?" in prompt else "NOTHING", Bert=look, Carl=look)
    with serve(tmp_path, office) as client:
        for name in ("Bert", "Carl"):
            work(client, name)
            standing(client, name, "done")
        room = client.app.state.runtime.room
        room.say(room.find("Carl")["conversation_id"], "Bert", "Which port?")
        eventually(lambda: ("Bert", "Carl", "Port 80") in said_in_room(client))
        assert [item[2] for item in said_in_room(client)] == ["Which port?", "Port 80"]
        system, user = office.answered[0]
        assert "Carl" not in system["content"] and '"sender":"Carl"' in user["content"].replace('": "', '":"')


def test_a_lead_answers_without_a_turn_in_its_chat(tmp_path):
    class Leading(Team):
        async def complete(self, messages, tools=None):
            await asyncio.sleep(0.01)
            if messages[0]["content"].startswith("You are an agent of Horizon"):
                return text("The deadline is Friday")
            return await super().complete(messages, tools)

    def job(message, turn, messages):
        if turn == 0:
            room.look(lead)  # As the server does a moment later. This model writes faster than that.
            lead_name = next(item["name"] for item in room.agents() if item["kind"] == "lead")
            return use(TELL, to=lead_name, message="When is it due?", wait_for_answer=True)
        return text("Due Friday." if "Friday" in guidance(messages) else "?" + str(results(messages, TELL)))
    with serve(tmp_path, Leading(starter(), job)) as client:
        room = client.app.state.runtime.room
        lead = open_lead(client)
        tell(client, lead)
        assert ended(client, lead, "done")["report"] == "Due Friday."
        assert not any("When is it due" in item for item in words(client, lead, "user") + words(client, lead))


def test_a_long_talk_does_not_crowd_out_the_work():
    messages = [{"role": "user", "content": "Work"}]
    for number in range(10):
        teamtalk.TeamTalk.show(messages, [{"sender_name": "Bert", "sender": "b", "target_name": None, "text": f"{number}" + "x" * 1_200}],
                               can_write=True)
    talk = [item["content"] for item in messages if item["role"] == "developer"]
    assert len(talk) == 2 and '"9x' in talk[-1] and messages[0]["content"] == "Work"


def test_the_briefing_gives_way_before_the_instructions():
    sent = _bound_protocol_messages([
        {"role": "system", "content": "You are Horizon."}, {"role": "developer", "team": "briefing", "content": "b" * 2_400},
        {"role": "developer", "content": "i" * 1_800}, {"role": "user", "content": "Work"}], 9_000, status="s" * 500)
    blocks = [item["content"] for item in sent if item["role"] == "developer"]
    assert "i" * 1_800 in blocks and not any("b" * 1_000 in item for item in blocks)
    assert not any("team" in item for item in sent)


# Claude Code and Hermes

def helper(client, name="Bert"):
    """A finished Horizon agent to talk to."""
    work(client, name)
    standing(client, name, "done")


class Mixed(Office):
    """A lead that starts one thread, beside the office."""

    def __init__(self, lead, *args, **scripts):
        super().__init__(*args, **scripts)
        self.lead = lead

    async def complete(self, messages, tools=None):
        if any(item["function"]["name"] == "start_thread" for item in tools or []):
            await asyncio.sleep(0.01)
            at = max(index for index, item in enumerate(messages) if item["role"] == "user")
            return self.lead(said(messages), sum(item["role"] == "assistant" for item in messages[at:]), messages)
        return await super().complete(messages, tools)


def test_claude_code_talks_in_the_middle_of_its_work(tmp_path, monkeypatch):
    calls = add_program(monkeypatch, tmp_path, "claude", CLAUDE_LEAD + """
sent = tool("message_agent", to="Bert", message="Which port?", wait_for_answer=True)
log(tools=tools, sent=sent, room=tool("read_team_chat"), wrong=tool("message_agent", to="Zoe", message="Hi"))
reply("It is " + sent["new_messages"][0]["text"])
""")
    office = Mixed(starter(worker="claude-code"), lambda prompt: "port 80" if "Which port?" in prompt else "NOTHING", Bert=look)
    with serve(tmp_path, office) as client:
        helper(client)
        lead = open_lead(client)
        tell(client, lead)
        assert ended(client, lead, "done")["report"] == "It is port 80"
        assert [item[:2] for item in said_in_room(client)] == [("Do the work", "Bert"), ("Bert", "Do the work")]
    started, noted = calls()
    guidance_given = started["argv"][started["argv"].index("--append-system-prompt") + 1]
    assert '"name":"Bert"' in guidance_given.replace(": ", ":") and started["prompt"] == "Do it"
    assert "mcp__horizon__message_agent" in started["argv"][started["argv"].index("--allowedTools") + 1]
    assert noted["tools"] == [TELL, READ_ROOM] and "Bert" in noted["wrong"]["error"]
    assert any(item["text"] == "port 80" for item in noted["room"]["messages"])


def test_the_owner_reaches_claude_code_while_it_works(tmp_path, monkeypatch):
    calls = add_program(monkeypatch, tmp_path, "claude", CLAUDE_LEAD + """
log(started=True)
found = []
while not found:
    time.sleep(0.05)
    found = tool("read_team_chat").get("new_messages", [])
reply(found[0]["from"] + ": " + found[0]["text"])
""")
    with serve(tmp_path, Mixed(starter(worker="claude-code"))) as client:
        lead = open_lead(client)
        tell(client, lead)
        thread = standing(client, "Do the work", "working")["conversation_id"]
        eventually(lambda: any("started" in item for item in calls()))  # Before that it gets the message with its briefing.
        client.post("/api/team-chat/messages", json={"text": "Make it blue", "to": thread})
        assert ended(client, lead, "done")["report"] == "the user: Make it blue"
        time.sleep(0.2)
        assert words(client, thread, "user") == ["Do it"]  # Read, so it is no turn of its own.


def test_hermes_reads_what_came_before_its_run_ends(tmp_path, monkeypatch):
    calls = add_program(monkeypatch, tmp_path, "hermes", HERMES_LEAD + """
if "port 80" in prompt: print("Done with port 80.")
else: print("I ask Bert."); ask(("message_agent", {"to": "Bert", "message": "Which port?", "wait_for_answer": True}))
""")
    office = Mixed(starter(worker="hermes"), lambda prompt: "port 80" if "Which port?" in prompt else "NOTHING", Bert=look)
    with serve(tmp_path, office) as client:
        helper(client)
        lead = open_lead(client)
        tell(client, lead)
        assert ended(client, lead, "done")["report"] == "Done with port 80."
    assert len(calls()) == 2


def test_a_plain_note_costs_hermes_no_further_run(tmp_path, monkeypatch):
    calls = add_program(monkeypatch, tmp_path, "hermes", HERMES_LEAD + """
print("All done."); ask(("message_agent", {"to": "everyone", "message": "I changed the colours"}))
""")
    with serve(tmp_path, Mixed(starter(worker="hermes"))) as client:
        lead = open_lead(client)
        tell(client, lead)
        assert ended(client, lead, "done")["report"] == "All done."
        assert said_in_room(client) == [("Do the work", None, "I changed the colours")]
    assert len(calls()) == 1


@pytest.mark.parametrize("worker", ["claude-code", "hermes"])
def test_an_idle_program_answers_apart_from_its_session(tmp_path, monkeypatch, worker):
    script = {"claude-code": CLAUDE_LEAD.split("spec =")[0] + """
if "You are not working at the moment" in " ".join(sys.argv): say(type="result", is_error=False, result="Blue" if "Claude painted" in prompt else "?")
else: say(type="result", is_error=False, result="Claude painted it.")
""", "hermes": HERMES_LEAD + """
if "You are not working at the moment" in prompt: print("Blue" if "Claude painted" in prompt else "?")
else: print("Claude painted it.")
"""}[worker]
    calls = add_program(monkeypatch, tmp_path, "claude" if worker == "claude-code" else "hermes", script)
    with serve(tmp_path, Mixed(starter(worker=worker), Bert=look)) as client:
        helper(client)
        lead = open_lead(client)
        tell(client, lead)
        thread = ended(client, lead, "done")
        room = client.app.state.runtime.room
        room.say(room.find("Bert")["conversation_id"], "Do the work", "Which colour?")
        eventually(lambda: ("Do the work", "Bert", "Blue") in said_in_room(client))
        assert room.messages()[-1]["web"] == 1  # Outside a repository it can read the web.
        assert ended(client, lead, "done")["report"] == thread["report"] == "Claude painted it."
        assert len(client.app.state.store.runs(thread["conversation_id"])) == 1
    first, second = calls()
    assert "--resume" not in second["argv"]
    if worker == "hermes":
        assert second["argv"][second["argv"].index("-t") + 1] == "todo"
    else:
        assert second["argv"][second["argv"].index("--tools") + 1] == "" and "--mcp-config" not in second["argv"]


def test_a_program_at_its_limit_answers_after_the_reset(tmp_path, monkeypatch):
    add_program(monkeypatch, tmp_path, "claude", CLAUDE_LEAD.split("import subprocess")[0] + """
if "You are not working at the moment" in " ".join(sys.argv): say(type="result", is_error=True, result="usage limit reached")
else: say(type="result", is_error=False, result="Painted.")
""")
    with serve(tmp_path, Mixed(starter(worker="claude-code"), Bert=look)) as client:
        helper(client)
        lead = open_lead(client)
        tell(client, lead)
        ended(client, lead, "done")
        room = client.app.state.runtime.room
        room.say(room.find("Bert")["conversation_id"], "Do the work", "Which colour?")
        held = eventually(lambda: next((item for item in room.messages() if item["waiting"] and item["hold_until"] > time.time() + 600), None))
        eventually(lambda: client.app.state.runtime.leads.held_until("claude-code"))
        assert held["text"] == "Which colour?" and not any(item["status"] == "refused" for item in room.messages())
