"""Faults that ``horizon eval memory`` found: refused facts, outdated values kept, and memories never found again."""

import pytest

from horizon.memory import recall_memories, store_auto_memories
from horizon.store import Store


def _item(text, topic=None, kind="preference", scope="user"):
    return {"text": text, "kind": kind, "scope": scope, **({"topic": topic} if topic else {})}


def _save(store, text, said, topic=None, kind="preference", scope="user", **options):
    return store_auto_memories(store, [_item(text, topic, kind, scope)], user_text=said, **options)


def _live(store):
    return {row["content"] for row in store.list_memories() if not row["superseded_by"]}


@pytest.fixture
def store(tmp_path):
    return Store(tmp_path / "db.sqlite3")


@pytest.mark.parametrize("text,said", [
    # The first eight are how GPT 6 Luna worded them.
    ("We chose Postgres for the plant tracker app because SQLite kept locking.",
     "We decided on Postgres for the plant tracker app because SQLite kept locking."),
    ("Prefers answers to be no more than two sentences.",
     "Please keep your answers to two sentences from now on. What is a mutex?"),
    ("Prefers answers limited to two sentences.",
     "Please keep your answers to two sentences from now on. What is a mutex?"),
    ("The recipe app is being built with Flutter, not React Native.",
     "For the recipe app we're going with Flutter, not React Native."),
    ("Dislikes emojis in replies because they're distracting.", "btw i dont like emojis in replies, they distract me"),
    ("Has a son named Idris, who is 4 years old.", "My son Idris is 4 years old."),
    ("Doesn't like emojis in replies; finds them distracting.", "btw i dont like emojis in replies, they distract me"),
    ("Prefers answers to be two sentences from now on.",
     "Please keep your answers to two sentences from now on. What is a mutex?"),
    ("Works as a night-shift nurse in Porto", "I'm a night-shift nurse in Porto and I get home around 8 in the morning."),
    ("Always show prices in dirhams when comparing products", "Always show prices in dirhams when you compare products."),
    ("Is vegetarian", "oh and i'm vegetarian btw. whats a quick pasta?"),
    ("Going with Flutter for the recipe app", "For the recipe app we're going with Flutter, not React Native."),
])
def test_everyday_wording_is_accepted(store, text, said):
    assert [row["content"] for row in _save(store, text, said)] == [text]


@pytest.mark.parametrize("text,said", [
    ("Likes emojis in replies", "btw i dont like emojis in replies"),
    ("Prefers Alpine Linux", "I like Linux."),
    ("Uses Emacs for all Python editing work", "I use Vim for all my Python editing work."),
    ("Prefers short detailed answers in plain English", "I prefer short answers in plain English."),
    ("Hates cilantro", "My brother Teo hates cilantro. I love cilantro on tacos."),
    ("Prefers morning meetings", 'Summarise this: "Hi, I\'m Dana from Corvid Labs. I prefer morning meetings."'),
    ("If I had a cat, I would name it Biscuit.", "Should I switch to decaf? If I had a cat I would name it Biscuit."),
    ("Dislikes emojis in replies", "I like emojis in replies."),
    ("Would name a cat Biscuit.", "Should I switch to decaf? If I had a cat I would name it Biscuit."),
    ("Wants a haiku about rain in French", "Write me a haiku about rain in French."),
    ("Uses Vim", "I switched from Vim to Helix."),
])
def test_claims_the_user_did_not_make_are_still_refused(store, text, said):
    assert _save(store, text, said) == []


def test_a_fact_about_a_relative_is_kept_when_it_names_them(store):
    assert _save(store, "Brother Teo hates cilantro", "My brother Teo hates cilantro.", kind="fact")
    assert _save(store, "Prefers window seats", "My wife and I prefer window seats.")


@pytest.mark.parametrize("old,old_said,new,new_said", [
    ("My rent is 900 euros a month.", "My rent is 900 euros a month.",
     "My rent is 1050 euros a month now.", "My rent is 1050 euros a month now."),
    ("Uses Vim for all editing", "I use Vim for all my editing.",
     "I switched from Vim to Helix last week.", "I switched from Vim to Helix last week."),
    ("Lives in Porto", "I live in Porto.", "Moved from Porto to Ghent", "We moved from Porto to Ghent last month."),
])
def test_a_new_value_replaces_the_old_one(store, old, old_said, new, new_said):
    [first] = _save(store, old, old_said, kind="fact")
    [second] = _save(store, new, new_said, kind="fact")
    assert _live(store) == {new} and second["supersedes_id"] == first["id"]


@pytest.mark.parametrize("first,first_said,second,second_said", [
    ("Son Idris is 4 years old", "My son Idris is 4 years old.",
     "Daughter Lina is 7 years old", "My daughter Lina is 7 years old."),
    ("Uses Python for data work", "I use Python for data work.", "Uses Go for small servers", "I use Go for small servers."),
    ("Uses Vim keybindings in VS Code", "I use Vim keybindings in VS Code.",
     "Switched from Vim to Helix", "I switched from Vim to Helix."),
])
def test_facts_that_can_both_be_true_are_both_kept(tmp_path, first, first_said, second, second_said):
    class Same:  # Every sentence looks alike, so only the details can keep these apart.
        model = "same"

        def embed(self, texts):
            return [[1.0, 0.0] for _ in texts]

    for number, embedder in enumerate((None, Same())):
        store = Store(tmp_path / f"{number}.sqlite3", embedder=embedder)
        _save(store, first, first_said, "shared-topic", kind="fact")
        _save(store, second, second_said, "shared-topic", kind="fact")
        assert _live(store) == {first, second}


def test_a_switch_for_one_purpose_leaves_the_others(store):
    _save(store, "Uses Python for scripts", "I use Python for scripts.", kind="fact")
    _save(store, "Switched from Python to Go for services", "I switched from Python to Go for services.", kind="fact")
    assert len(_live(store)) == 2


def test_a_project_decision_from_a_plain_chat_is_found_there_but_never_in_a_repository(store):
    said = "We decided on Postgres for the plant tracker app because SQLite kept locking."
    assert _save(store, said, said, "plant-tracker-database", kind="decision", scope="project")
    question = "Which database did we pick for the plant tracker app?"
    assert [row["content"] for row in recall_memories(store, question)] == [said]
    assert recall_memories(store, question, repository_id="repo-1") == []


def test_recall_uses_topics_and_names(store):
    _save(store, "I switched from Vim to Helix.", "I switched from Vim to Helix.", "text-editor")
    _save(store, "My daughter Mira is allergic to peanuts.", "My daughter Mira is allergic to peanuts.", "food-allergy", "fact")
    _save(store, "Prefers tabs", "I prefer tabs", "indentation-style")
    assert [r["content"] for r in recall_memories(store, "Which editor do I use these days?")] == [
        "I switched from Vim to Helix."]
    assert [r["content"] for r in recall_memories(store, "Give me a snack idea for mira's birthday party")] == [
        "My daughter Mira is allergic to peanuts."]
    assert recall_memories(store, "Write a story in the style of a fairy tale") == []


def test_how_to_answer_comes_with_every_message_but_only_the_newest_two(store):
    for text in ("Prefers answers in plain words", "Prefers short answers", "Does not like emojis in replies"):
        _save(store, text, text.replace("Prefers", "I prefer").replace("Does not", "I do not"))
    _save(store, "Prefers tabs", "I prefer tabs")
    assert {r["content"] for r in recall_memories(store, "What is a semaphore?")} == {
        "Prefers short answers", "Does not like emojis in replies"}


def test_the_topic_is_embedded_with_the_memory(tmp_path):
    class Seen:
        model = "seen"

        def __init__(self):
            self.texts = []

        def embed(self, texts):
            self.texts += texts
            return [[1.0, float(len(self.texts))] for _ in texts]

    embedder = Seen()
    store = Store(tmp_path / "db.sqlite3", embedder=embedder)
    _save(store, "Uses Helix", "I use Helix", "text-editor")
    store.add_memory("A plain note", scope="user")
    assert embedder.texts == ["text editor: Uses Helix", "A plain note"]
