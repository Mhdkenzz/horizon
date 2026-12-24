"""The memory test itself: it must blame the right part, and never pass by mistake."""

import json

import pytest

from horizon import cli
from horizon.memory import EXTRACTION_PROMPT
from horizon.memoryeval import evaluate_memory, load_cases, memory_markdown
from horizon.providers import Provider


class Model(Provider):
    provider_id, model, profile = "test", "m", None

    def __init__(self, proposals, answer="You use tabs.", fail=False):
        self.proposals, self.answer, self.fail = proposals, answer, fail
        self.extractions, self.chats = [], []

    async def prepare(self):
        pass

    async def complete(self, messages, tools=None, model=None):
        if messages[0]["content"] == EXTRACTION_PROMPT:
            self.extractions.append(messages)
            if self.fail:
                raise RuntimeError("outage")
            return {"role": "assistant", "content": json.dumps(self.proposals), "usage": {"total_tokens": 7}}
        self.chats.append(messages)
        return {"role": "assistant", "content": self.answer, "usage": {"total_tokens": 5}}


class Registry:
    def __init__(self, model):
        self.model = model

    def resolve(self, provider_id=None, model=None):
        return self.model


def _case(**changes):
    case = {"name": "tabs", "about": "", "chats": [[{"user": "I prefer tabs over spaces for indentation.",
                                                      "reply": "Noted.", "proposals": []}]],
            "remember": [{"id": "tabs", "match": r"\btabs\b"}], "never": [r"\bpizza\b"],
            "asks": [{"message": "Which indentation do I prefer, tabs or spaces?", "recall": ["tabs"],
                      "answer": r"\btabs\b"}]}
    return {"cases": [{**case, **changes}], "recall": {"memories": [], "queries": []}}


TABS = {"text": "Prefers tabs over spaces for indentation", "kind": "preference", "scope": "user", "topic": "indentation"}


async def _score(model, **changes):
    return await evaluate_memory("test:m", cases=_case(**changes), registry=Registry(model), embedder=None)


async def test_a_saved_fact_is_found_in_a_new_chat_and_only_tested_calls_reach_the_model():
    model = Model([TABS])
    report = await _score(model)
    total = report["summary"]
    assert (total["saved"], total["recalled"], total["answers_right"], total["wrong"]) == (1, 1, 1, 0)
    assert len(model.extractions) == len(model.chats) == 1  # The chat reply is scripted; asking saves nothing.
    assert "I prefer tabs" not in json.dumps(model.chats[0]) and TABS["text"] in json.dumps(model.chats[0])
    assert (total["model_calls"], total["tokens"]) == (2, 12)


async def test_a_miss_is_put_down_to_the_model_or_to_horizon():
    missed = (await _score(Model([])))["summary"]
    assert (missed["saved"], missed["missed_by_model"], missed["refused_by_horizon"]) == (0, 1, 0)
    refused = await _score(Model([{**TABS, "text": "Prefers tabs over spaces for Makefile recipes"}], answer="Spaces."))
    assert (refused["summary"]["missed_by_model"], refused["summary"]["refused_by_horizon"]) == (0, 1)
    assert refused["summary"]["answers_right"] == 0 and "refused `tabs`" in memory_markdown(refused)


async def test_wrong_memories_are_counted():
    report = await _score(Model([{**TABS, "text": "I like pizza", "topic": "food"}]),
                          chats=[[{"user": "I like pizza.", "reply": "Yum.", "proposals": []}]])
    assert report["summary"]["wrong"] == 1 and report["summary"]["extra"] == 0


async def test_a_failed_extraction_is_a_problem_not_a_quiet_miss():
    report = await _score(Model([], fail=True))
    assert report["summary"]["problems"] == 1 and "outage" in memory_markdown(report)


async def test_builtin_cases_run_without_a_model():
    data = load_cases()
    report = await evaluate_memory(embedder=None, jobs=4)
    total = report["summary"]
    assert total["problems"] == total["missed_by_model"] == total["model_calls"] == 0
    assert total["facts"] == sum(len(case["remember"]) for case in data["cases"])
    saved = [text for case in report["cases"] for text in case["saved"]]
    assert not any("Falcon" in text for text in saved)
    assert total["search"]["unrelated"]["noise"] == 0


def test_bad_case_files_and_names_are_refused(tmp_path, capsys):
    broken = load_cases()
    broken["cases"][0]["asks"][0]["recall"] = ["typo"]
    path = tmp_path / "cases.json"
    path.write_text(json.dumps(broken))
    with pytest.raises(ValueError, match="does not define"):
        load_cases(path)
    assert cli.main(["eval", "memory", "--no-model", "--case", "nope"]) == 2
    assert "Unknown memory case" in capsys.readouterr().err


def test_cli_writes_the_report(tmp_path, capsys):
    output = tmp_path / "memory.json"
    assert cli.main(["eval", "memory", "--no-model", "--case", "stated-preference", "--output", str(output)]) == 0
    assert json.loads(output.read_text())["summary"]["saved"] == 1
    assert "Facts saved | 1/1" in capsys.readouterr().out


async def test_embeddings_that_stop_working_are_reported():
    class Flaky:
        model, timeout, calls = "flaky", 5.0, 0

        def embed(self, texts):
            self.calls += 1
            return [[1.0, 0.0]] if self.calls == 1 else None

    report = await evaluate_memory("test:m", cases=_case(), registry=Registry(Model([TABS])), embedder=Flaky())
    assert report["embeddings"] and report["embedding_failures"] == report["embedding_calls"] > 0
    assert "WARNING" in memory_markdown(report)
