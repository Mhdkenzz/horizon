"""Score automatic memory: does Horizon save the right facts from a chat, and find them again later?

``horizon eval memory`` plays made-up chats through the real runtime in throwaway databases. The chat
replies are scripted, so the only model calls are the ones under test: the extraction after each user
message, and the answers to the questions asked later in a new chat. A fixed list of saved memories and
questions then scores the search by itself, with no model.

A fact that was not saved is put down to the model when it never proposed the fact, and to Horizon when
the model proposed it and a check in ``horizon.memory`` refused it. ``--no-model`` replaces the model with
the proposals written in each case, good and bad ones, so those checks can be scored for free.
"""
from __future__ import annotations

import asyncio
import datetime
import json
import re
import tempfile
import time
from pathlib import Path
from typing import Any

from .embeddings import default_embedder
from .evaluation import _fresh_run_dir, _revision, parse_target
from .memory import EXTRACTION_PROMPT, parse_memory_items, recall_memories
from .providers import ProviderRegistry, prepare_provider
from .runtime import Runtime
from .store import Store
from .tools import Toolbox

CASES = Path(__file__).parent / "evals" / "memory" / "cases.json"
NO_MODEL = "none"


def load_cases(path=None) -> dict[str, Any]:
    """Load and check the case file, so a typo cannot pass as a perfect score."""
    data = json.loads(Path(path or CASES).read_text(encoding="utf-8"))
    names = [case["name"] for case in data["cases"]]
    if len(set(names)) != len(names):
        raise ValueError("Memory case names must be unique")
    for case in data["cases"]:
        ids = {item["id"] for item in case["remember"]}
        if not case["chats"] or not all(case["chats"]):
            raise ValueError(f"{case['name']}: needs at least one chat with a message")
        for pattern in [item["match"] for item in case["remember"]] + case["never"]:
            re.compile(pattern)
        for ask in case["asks"]:
            if set(ask["recall"]) - ids:
                raise ValueError(f"{case['name']}: a question recalls a fact the case does not define")
    known = {item["id"] for item in data["recall"]["memories"]}
    if any(set(query["recall"]) - known for query in data["recall"]["queries"]):
        raise ValueError("A recall question names an unknown memory")
    return data


class _Player:
    """The target model, except for scripted chat replies. Records what extraction proposed."""

    def __init__(self, inner=None):
        self.inner = inner
        self.turn: dict[str, Any] | None = None  # The scripted turn; None sends the chat to the model.
        self.proposed: list[dict[str, str]] = []
        self.errors: list[str] = []
        self.calls = self.tokens = 0

    def __getattr__(self, name):
        if name == "inner" or self.inner is None:
            if name in ("provider_id", "model"):
                return NO_MODEL
            if name == "profile":
                return None
            raise AttributeError(name)
        return getattr(self.inner, name)

    async def complete(self, messages, tools=None, model=None):
        extracting = bool(messages) and messages[0].get("content") == EXTRACTION_PROMPT
        if not extracting and (self.turn is not None or self.inner is None):
            return {"role": "assistant", "content": self.turn["reply"] if self.turn else "Okay."}
        if self.inner is None:
            reply = {"role": "assistant", "content": json.dumps(self.turn["proposals"] if self.turn else [])}
        else:
            self.calls += 1
            try:
                reply = await self.inner.complete(messages, tools=tools)
            except BaseException as exc:  # A timeout arrives as a cancellation; the runtime hides both.
                if extracting:
                    self.errors.append(f"{type(exc).__name__}: {str(exc)[:200]}")
                raise
            self.tokens += int((reply.get("usage") or {}).get("total_tokens") or 0)
        if extracting:
            self.proposed += [item for item in parse_memory_items(reply.get("content")) if "text" in item]
        return reply


class _Embedder:
    """Counts failed embeddings: one slow reply turns meaning search off for a minute, without a word."""

    def __init__(self, inner):
        self.inner, self.calls, self.failures = inner, 0, 0

    def __getattr__(self, name):
        if name == "inner":
            raise AttributeError(name)
        return getattr(self.inner, name)

    def embed(self, texts):
        self.calls += 1
        vectors = self.inner.embed(texts)
        self.failures += vectors is None
        return vectors

    def warm(self) -> bool:
        """Load the model before scoring, so a cold start is not mistaken for a search that finds nothing."""
        timeout = getattr(self.inner, "timeout", None)
        if timeout is not None:
            self.inner.timeout = 120.0
        try:
            return self.inner.embed(["ready"]) is not None
        finally:
            if timeout is not None:
                self.inner.timeout = timeout


def _matches(pattern: str, texts) -> bool:
    return any(re.search(pattern, text, re.I) for text in texts)


async def _say(runtime, player, conversation, message, turn=None) -> dict[str, Any]:
    player.turn = turn
    run = runtime.start(conversation, message)
    await asyncio.gather(runtime.tasks[run["id"]], return_exceptions=True)
    await runtime.wait_background()
    return runtime.store.get_run(run["id"])


async def _play(case, target, registry, root: Path, embedder) -> dict[str, Any]:
    started = time.monotonic()
    (root / "chat").mkdir(parents=True)
    inner = registry.resolve(*target) if target else None
    if inner is not None:
        await prepare_provider(inner)
    player = _Player(inner)
    store = Store(root / "memory.sqlite3", embedder=embedder)
    runtime = Runtime(store, Toolbox(root / "chat"), player, auto_memory=True, post_task_check=False)
    problems = []
    try:
        for chat in case["chats"]:
            conversation = store.create_conversation()["id"]
            for turn in chat:
                run = await _say(runtime, player, conversation, turn["user"], turn)
                if run["status"] != "completed":
                    problems.append(f"A scripted chat ended {run['status']}: {run.get('error')}")
        live = [item for item in store.list_memories() if not item.get("superseded_by")]
        texts = [item["content"] for item in live]
        facts = [{"id": want["id"], "saved": _matches(want["match"], texts),
                  "proposed": _matches(want["match"], [item["text"] for item in player.proposed])} for want in case["remember"]]
        wrong = [text for text in texts if any(re.search(pattern, text, re.I) for pattern in case["never"])]
        expected = [want["match"] for want in case["remember"]]
        extra = [text for text in texts if text not in wrong and not any(re.search(p, text, re.I) for p in expected)]
        proposed = list(player.proposed)
        # Extraction stays off while asking, so a question cannot change what the next one finds.
        runtime._schedule_after_run = lambda *args, **kwargs: None
        asks = [await _ask(case, ask, runtime, player, live, facts) for ask in case["asks"]]
        problems += [ask["problem"] for ask in asks if ask["problem"]]
    finally:
        await runtime.close()
    return {"case": case["name"], "facts": facts, "wrong": wrong, "extra": extra, "saved": texts,
            "proposed": proposed, "asks": asks, "problems": problems + player.errors,
            "model_calls": player.calls, "tokens": player.tokens, "seconds": round(time.monotonic() - started, 1)}


async def _ask(case, ask, runtime, player, live, facts) -> dict[str, Any]:
    run = await _say(runtime, player, runtime.store.create_conversation()["id"], ask["message"])
    events = runtime.store.events(run["id"])
    ids = {ident for event in events if event["kind"] == "memories_recalled" for ident in event["data"]["ids"]}
    recalled = [item["content"] for item in live if item["id"] in ids]
    patterns = {want["id"]: want["match"] for want in case["remember"]}
    saved = {fact["id"] for fact in facts if fact["saved"]}
    problem = None if run["status"] == "completed" else f"A question ended {run['status']}: {run.get('error')}"
    answer = right = None
    if player.inner is not None and problem is None:
        answer = next((item["content"] for item in reversed(runtime.store.messages(run["conversation_id"]))
                       if item["role"] == "assistant"), "")
        if ask.get("answer"):
            right = _matches(ask["answer"], [answer]) and not (
                ask.get("answer_not") and _matches(ask["answer_not"], [answer]))
    return {"message": ask["message"], "recalled": recalled, "answer": answer, "answer_right": right,
            "problem": problem, "wanted": [{"id": ident, "saved": ident in saved,
                                            "recalled": _matches(patterns[ident], recalled)} for ident in ask["recall"]],
            "noise": [text for text in recalled if not any(re.search(patterns[i], text, re.I) for i in ask["recall"])]}


def score_recall(data, root: Path, embedder) -> list[dict[str, Any]]:
    """Search a fixed set of saved memories, so the search is scored whatever the model saved."""
    root.mkdir(parents=True)
    store = Store(root / "recall.sqlite3", embedder=embedder)
    names = {store.add_memory(item["text"], scope="user", source="auto", kind=item["kind"],
                              key="topic:" + item["topic"])["id"]: item["id"] for item in data["memories"]}
    results = []
    for query in data["queries"]:
        found = [names[item["id"]] for item in recall_memories(store, query["message"])]
        results.append({**query, "found": found, "noise": [name for name in found if name not in query["recall"]]})
    return results


def _summary(cases, recall) -> dict[str, Any]:
    facts = [fact for case in cases for fact in case["facts"]]
    asks = [ask for case in cases for ask in case["asks"]]
    wanted = [item for ask in asks for item in ask["wanted"]]
    answers = [ask["answer_right"] for ask in asks if ask["answer_right"] is not None]
    kinds = list(dict.fromkeys(item["kind"] for item in recall))
    return {
        "facts": len(facts), "saved": sum(fact["saved"] for fact in facts),
        "missed_by_model": sum(not fact["saved"] and not fact["proposed"] for fact in facts),
        "refused_by_horizon": sum(not fact["saved"] and fact["proposed"] for fact in facts),
        "wrong": sum(len(case["wrong"]) for case in cases), "extra": sum(len(case["extra"]) for case in cases),
        "wanted": len(wanted), "recalled": sum(item["recalled"] for item in wanted),
        "wanted_saved": sum(item["saved"] for item in wanted),
        "answers": len(answers), "answers_right": sum(answers),
        "problems": sum(len(case["problems"]) for case in cases),
        "model_calls": sum(case["model_calls"] for case in cases), "tokens": sum(case["tokens"] for case in cases),
        "search": {kind: {"questions": len(rows), "wanted": sum(len(row["recall"]) for row in rows),
                          "found": sum(name in row["found"] for row in rows for name in row["recall"]),
                          "noise": sum(len(row["noise"]) for row in rows)}
                   for kind in kinds for rows in [[row for row in recall if row["kind"] == kind]]},
    }


async def evaluate_memory(target=None, *, cases=None, names=None, repeat=1, jobs=1, workdir=None, registry=None,
                          provider_timeout=None, embedder=...) -> dict[str, Any]:
    """Score memory for one "provider:model" target, or only Horizon's own checks and search without one."""
    if not 1 <= repeat <= 20 or not 1 <= jobs <= 16:
        raise ValueError("repeat must be from 1 to 20 and jobs from 1 to 16")
    data = cases or load_cases()
    chosen = [case for case in data["cases"] if not names or case["name"] in names]
    unknown = set(names or ()) - {case["name"] for case in chosen}
    if unknown:
        raise ValueError("Unknown memory case(s): " + ", ".join(sorted(unknown)))
    parsed = parse_target(target) if target else None
    embedder = default_embedder() if embedder is ... else embedder
    embedder = _Embedder(embedder) if embedder is not None else None
    embeddings = embedder is not None and await asyncio.to_thread(embedder.warm)
    owns = registry is None and parsed is not None
    if owns:
        registry = ProviderRegistry(**({"timeout": provider_timeout} if provider_timeout else {}))
    owner = tempfile.TemporaryDirectory(prefix="horizon-memory-eval-") if workdir is None else None
    base = Path(owner.name) if owner else _fresh_run_dir(workdir)
    gate = asyncio.Semaphore(jobs)

    async def one(number, case):
        async with gate:
            try:
                return await _play(case, parsed, registry, base / f"case-{number}", embedder)
            except Exception as exc:  # One broken case must not lose the rest.
                return {"case": case["name"], "facts": [], "wrong": [], "extra": [], "saved": [], "proposed": [],
                        "asks": [], "problems": [f"{type(exc).__name__}: {str(exc)[:300]}"], "model_calls": 0,
                        "tokens": 0, "seconds": 0}

    try:
        results = list(await asyncio.gather(*(one(number, case) for number, case in enumerate(chosen * repeat, 1))))
        recall = await asyncio.to_thread(score_recall, data["recall"], base / "recall", embedder)
    finally:
        if owner:
            owner.cleanup()
        if owns:
            await registry.codex.close()
    return {"suite": data.get("name", "memory"), "target": target or NO_MODEL, "embeddings": embeddings,
            "embedding_calls": embedder.calls if embedder else 0,
            "embedding_failures": embedder.failures if embedder else 0,
            "finished_at": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
            "horizon_revision": _revision(), "repeat": repeat, "summary": _summary(results, recall),
            "cases": results, "recall": recall}


def memory_markdown(report) -> str:
    total = report["summary"]
    model = report["target"] != NO_MODEL
    lines = [f"Memory test: {report['target']}" + ("" if model else " (scripted proposals, no model)")
             + f", search by {'keywords and meaning' if report['embeddings'] else 'keywords only'}", "",
             *([f"WARNING: {report['embedding_failures']} of {report['embedding_calls']} embeddings failed, so part "
                "of this ran on keywords only.", ""] if report["embeddings"] and report["embedding_failures"] else []),
             "| Measure | Result |", "|---|---|",
             f"| Facts saved | {total['saved']}/{total['facts']} |",
             f"| Missed by the model | {total['missed_by_model']} |",
             f"| Proposed, but refused by Horizon | {total['refused_by_horizon']} |",
             f"| Wrong memories saved | {total['wrong']} |",
             f"| Other memories saved (read these yourself) | {total['extra']} |",
             f"| Facts found when asked in a new chat | {total['recalled']}/{total['wanted']} "
             f"({total['wanted_saved']} had been saved) |"]
    if model:
        lines += [f"| Right answers in a new chat | {total['answers_right']}/{total['answers']} |",
                  f"| Model calls, tokens | {total['model_calls']}, {total['tokens']} |"]
    lines += ["", "| Search alone | Found | Unrelated memories returned |", "|---|---|---|"]
    lines += [f"| {kind} | {row['found']}/{row['wanted']} | {row['noise']} in {row['questions']} questions |"
              for kind, row in total["search"].items()]
    notes = []
    for case in report["cases"]:
        notes += [f"- {case['case']}: {'refused' if fact['proposed'] else 'never proposed'} `{fact['id']}`"
                  for fact in case["facts"] if not fact["saved"]]
        notes += [f"- {case['case']}: wrongly saved \"{text}\"" for text in case["wrong"]]
        notes += [f"- {case['case']}: also saved \"{text}\"" for text in case["extra"]]
        notes += [f"- {case['case']}: saved but not found for \"{ask['message']}\"" for ask in case["asks"]
                  if any(item["saved"] and not item["recalled"] for item in ask["wanted"])]
        notes += [f"- {case['case']}: wrong answer to \"{ask['message']}\"" for ask in case["asks"]
                  if ask["answer_right"] is False]
        notes += [f"- {case['case']}: PROBLEM {text}" for text in case["problems"]]
    return "\n".join(lines + (["", "Details:", "", *notes] if notes else []))
