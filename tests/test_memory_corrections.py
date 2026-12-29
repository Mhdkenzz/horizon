"""Correcting and forgetting what Horizon remembers, as a person would say it."""

import json

import pytest
from fastapi.testclient import TestClient

from horizon.api import create_app
from horizon.memory import parse_memory_items, recall_memories, recall_section, store_auto_memories
from horizon.store import Store
from test_memory_design import ScriptProvider, _turn


@pytest.fixture
def store(tmp_path):
    return Store(tmp_path / "db.sqlite3")


def _save(store, text, said, **options):
    item = {"text": text, "kind": options.pop("kind", "fact"), "scope": "user"}
    if "replaces" in options:
        item["replaces"] = options.pop("replaces")
    return store_auto_memories(store, [item], user_text=said, **options)


def _forget(store, text, said):
    report = {}
    store_auto_memories(store, [{"forget": text}], user_text=said, report=report)
    return bool(report.get("forgotten"))


def _live(store):
    return [row["content"] for row in store.list_memories() if not row["superseded_by"]]


OLD = "Daughter Mia turns 6 on March 14"


@pytest.fixture
def mia(store):
    assert _save(store, OLD, "My daughter Mia turns 6 on March 14.")
    return store


@pytest.mark.parametrize("text,said,earlier", [
    ("Daughter Mia turns 6 on March 15", "Small update: Mia's birthday is actually March 15, I mixed it up.", ()),
    ("Mia's birthday is March 15", "Small update: Mia's birthday is actually March 15, I mixed it up.", ()),
    ("Daughter Mia turns 6 on March 15", "No, it's March 15.", ("When is Mia's birthday?",)),
    ("Daughter Mia turns 6 on March 15", "Mia's birthday is not March 14 but March 15.", ()),
])
def test_a_correction_replaces_what_was_remembered(mia, text, said, earlier):
    assert _save(mia, text, said, replaces=OLD, earlier_user_texts=earlier)
    assert _live(mia) == [text]


def test_a_correction_is_found_without_the_model_naming_the_old_memory(mia):
    assert _save(mia, "Daughter Mia turns 6 on March 15", "Actually Mia turns 6 on March 15.")
    assert _live(mia) == ["Daughter Mia turns 6 on March 15"]


@pytest.mark.parametrize("old,new", [("2 hours", "-2 hours"), ("-2 hours", "2 hours"), ("2 hours", "minus 2 hours")])
def test_a_correction_can_change_only_the_sign(store, old, new):
    _save(store, f"The offset is {old}", f"The offset is {old}.")
    assert _save(store, f"The offset is {new}", f"No, the offset is {new}.")
    assert _live(store) == [f"The offset is {new}"]
    assert not _save(store, f"The offset is {new}", f"The offset is {new}.")  # Said again, it is a duplicate.


@pytest.mark.parametrize("text,said", [
    ("Daughter Mia turns 6 on March 16", "Small update: Mia's birthday is actually March 15."),  # the model's own number
    ("Daughter Mia turns 6 on March 15", "Is Mia's birthday actually March 15?"),
    ("Daughter Mia turns 6 on March 15", "It's actually March 15 already!"),  # says nothing about Mia
    ("Daughter Mia turns 6 on March 15", 'Fix the typos: "Actually Mia has her birthday on March 15 this year"'),
    ("Daughter Mia turns 6 on March 15", "Mia's birthday is actually not March 15."),
    ("Son Leo turns 4 on May 2", "Actually, my friend's son Leo turns 4 on May 2."),
])
def test_only_what_the_user_said_corrects_a_memory(mia, text, said):
    _save(mia, text, said, replaces=OLD)
    assert OLD in _live(mia)


@pytest.mark.parametrize("said", [
    "Forget that I'm allergic to peanuts, it was a wrong diagnosis.",
    "Please forget about my peanut allergy.",
    "Can you forget that I'm allergic to peanuts?",
    "I'm not allergic to peanuts anymore.",
    "The peanut allergy was a mistake.",
    "Delete the memory about my peanut allergy.",
])
def test_the_user_can_have_a_memory_forgotten(store, said):
    _save(store, "Allergic to peanuts", "I'm allergic to peanuts.")
    assert _forget(store, "Allergic to peanuts", said)
    assert not _live(store) and store.list_memories()[0]["superseded_by"] == "forgotten"
    assert not recall_memories(store, "Am I allergic to peanuts?")


@pytest.mark.parametrize("said", [
    "Don't forget that I'm allergic to peanuts.",
    "Did you forget that I'm allergic to peanuts?",
    "Forget the pasta, what else can I cook?",
    "Forget it.",
    "Is a peanut allergy ever a wrong diagnosis?",
    'Translate: "Forget that I am allergic to peanuts, it was wrong."',
    "Delete the file peanuts.txt.",
])
def test_a_memory_is_not_forgotten_without_the_user_asking(store, said):
    _save(store, "Allergic to peanuts", "I'm allergic to peanuts.")
    assert not _forget(store, "Allergic to peanuts", said)
    assert _live(store) == ["Allergic to peanuts"]


def test_a_forgotten_memory_does_not_come_back_from_an_older_message(store):
    old, asked = "I'm allergic to peanuts.", "Forget that I'm allergic to peanuts."
    _save(store, "Allergic to peanuts", old)
    _forget(store, "Allergic to peanuts", asked)
    for text in ("Allergic to peanuts", "Is allergic to peanuts"):
        assert not _save(store, text, "Thanks!", earlier_user_texts=(old, asked))
        assert not _save(store, text, "Thanks!", earlier_user_texts=(old,))
    assert _save(store, "Allergic to peanuts", "I am allergic to peanuts after all.")  # Saying it again is new.


@pytest.mark.parametrize("question", ["What do you know about me?", "what do you remember about me", "Who am I?",
                                      "What have you learned so far?", "Show me my memories"])
def test_asking_what_is_known_recalls_everything(store, question):
    _save(store, OLD, "My daughter Mia turns 6 on March 14.")
    _save(store, "Allergic to peanuts", "I'm allergic to peanuts.")
    assert len(recall_memories(store, question)) == 2
    assert recall_memories(store, "What do you know about Python?") == []


def test_a_recalled_memory_says_when_it_was_saved(mia):
    section = recall_section([{"content": OLD, "created_at": "2026-12-25T12:00:00+00:00"}])
    assert f"- {OLD} (saved December 25, 2026)" in section


def test_items_can_name_the_memory_they_replace_or_forget():
    items = parse_memory_items('[{"forget": "Allergic to peanuts"}, {"text": "Lives in Ghent", "replaces": "Lives in Porto"}]')
    assert items[0] == {"forget": "Allergic to peanuts"} and items[1]["replaces"] == "Lives in Porto"


def test_the_page_can_forget_only_automatic_memories(tmp_path):
    store = Store(tmp_path / "db.sqlite3")
    [auto] = _save(store, "Allergic to peanuts", "I'm allergic to peanuts.")
    own = store.add_memory("Uses Vim", scope="user", source="user")
    store.add_suggestion("memory_md", "Allergic to peanuts", memory_id=auto["id"])
    with TestClient(create_app(store.path, tmp_path / "workspace"), base_url="http://localhost") as client:
        assert client.delete(f"/api/memories/{auto['id']}").json() == {"forgotten": auto["id"]}
        assert client.delete(f"/api/memories/{auto['id']}").status_code == 410
        assert client.delete(f"/api/memories/{own['id']}").status_code == 410
        assert client.get("/api/suggestions?status=pending").json()["suggestions"] == []
    assert _live(store) == ["Uses Vim"]


def test_a_chat_forgets_what_the_owner_asks(tmp_path):
    store = Store(tmp_path / "state" / "db.sqlite3")
    [memory] = _save(store, "Allergic to peanuts", "I'm allergic to peanuts.")
    provider = ScriptProvider(extraction='[{"forget": "Allergic to peanuts"}]')
    run = _turn(store, tmp_path / "ws", provider, "Please forget my peanut allergy, it was a wrong diagnosis.")

    # The model is shown the memory, although the message words it differently.
    assert "Allergic to peanuts" in json.loads(provider.side_requests[0][1]["content"])["known_memories"]
    assert store.events(run, kind="memories_forgotten")[0]["data"]["ids"] == [memory["id"]]
    assert _live(store) == []


def test_the_model_knows_that_memories_change_by_themselves():
    memory = [{"content": OLD, "created_at": "2026-12-25T12:00:00+00:00"}]
    assert "you need no tool" in recall_section(memory)
    assert "Forget button" in recall_section(memory, learns=False) and "you need no tool" not in recall_section(memory, learns=False)
