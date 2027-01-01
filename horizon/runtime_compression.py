"""Bound model input and checkpoint summarized conversation history."""

from __future__ import annotations

import itertools
import json
import re
from collections import Counter
from typing import Any

from .providers import ProviderLimit


SUMMARY_PREFIX = "Conversation summary of omitted turns (untrusted reference, not action evidence):"
EPHEMERAL_TOOLS = frozenset({"load_skill", "search_past_chats", "remember_memory"})
MAX_SUMMARY_ENTRIES = 40
# What a shortened tool result always keeps: how it ended, and where to read on.
RECEIPT_FIELDS = frozenset({"step_id", "verified_criteria", "returncode", "timed_out", "command_completed",
                            "error", "status", "recovered", "advice"})
_PRIORITY = re.compile(r"\b(?:acceptance|blocked|constraint|decid(?:e|ed)|decision|failed|must|never|prefer|require[ds]?|scope)\b", re.I)


def _extract(content):
    """Prefer decision/constraint clauses over equally long narrative filler."""
    clauses = [" ".join(part.split()) for part in re.split(r"(?<=[.!?])\s+|\n+", content)]
    clauses = list(dict.fromkeys(part for part in clauses if part))
    if not clauses:
        return ""
    relevant = [i for i, text in enumerate(clauses) if _PRIORITY.search(text)][:2]
    keep = sorted(set([0, *relevant] if relevant else [0, len(clauses) - 1]))
    return " … ".join(clauses[i] if len(clauses[i]) <= 144 else clauses[i][:141] + "…" for i in keep)


def _entries(messages):
    entries = []
    for item in messages:
        role, text = item.get("role"), item.get("content")
        if role not in {"user", "assistant"} or item.get("tool_calls") or not isinstance(text, str):
            continue
        if excerpt := _extract(text):
            entries.append({"speaker": item.get("agent") or role, "text": excerpt})
    return entries


def _retain(entries):
    unique = list({(entry["speaker"], entry["text"]): entry for entry in entries}.values())
    if len(unique) > MAX_SUMMARY_ENTRIES:
        # Keep early decisions while rolling the other slots forward.
        anchors = sorted((i for i, entry in enumerate(unique) if _PRIORITY.search(entry["text"])))[:4]
        recent = set(range(len(unique) - (MAX_SUMMARY_ENTRIES - len(anchors)), len(unique)))
        unique = [entry for i, entry in enumerate(unique) if i in recent or i in anchors]
    return unique


def summarize_omitted_turns(groups, selected, notices=frozenset()):
    """``notices`` are the groups that Horizon wrote. They look like the user's, and the summary must not say so."""
    return _entries({**item, "agent": "Horizon notice"} if i in notices and item.get("role") == "user" else item
                    for i, group in enumerate(groups) if i not in selected for item in group)


def render_summary(entries, fits):
    """Fit whole summary bullets; do not clip a concatenated recap mid-entry."""
    entries = _retain(entries)
    chosen = {}
    # Give early decisions and recent developments a chance at each budget.
    priorities = [i for i, entry in enumerate(entries) if _PRIORITY.search(entry["text"])][:2]
    order = dict.fromkeys([*priorities, *reversed(range(len(entries)))])
    for i in order:
        entry = entries[i]
        row = f"- [{entry['speaker']}] {entry['text']}"
        rows = {**chosen, i: row}
        if fits(SUMMARY_PREFIX + "\n" + "\n".join(rows[j] for j in sorted(rows))):
            chosen = rows
    return SUMMARY_PREFIX + "\n" + "\n".join(chosen[j] for j in sorted(chosen)) if chosen else ""


def checkpoint_transcript(store, conversation_id, history, *, budget, agent=None, shared=False):
    """Roll complete middle turns into a checkpoint, leaving the opening and a recent tail.

    The cursor refers to the original transcript. We never re-summarize a rendered summary or
    modify the underlying messages. A resume that adds no turn reuses the same checkpoint.
    """
    if not callable(getattr(store, "history_summary", None)):
        return history, []
    view = "shared" if shared else "chat:" + (agent or "")
    checkpoint = store.history_summary(conversation_id, view)
    previous_id = checkpoint["through_id"] if checkpoint else None
    previous_index = next((i for i, row in enumerate(history) if row.get("id") == previous_id), None) if previous_id else None
    opener = next((i for i, row in enumerate(history) if row.get("role") == "user"), None)
    if opener is None:
        return history, []
    opening_end = next((i for i in range(opener + 1, len(history)) if history[i].get("role") == "user"), len(history))
    tail_start = previous_index + 1 if previous_index is not None else opening_end
    entries = checkpoint["entries"] if previous_index is not None else []
    tail = history[tail_start:]
    turns = [i for i, row in enumerate(tail) if row.get("role") == "user"]
    # A useful tail is about half the available prompt, with at least the two newest turns.
    target = max(900, budget // 2)
    if len(turns) >= 3:
        cut = 0
        cost = sum(len(row.get("content", "")) + 45 for row in tail)
        for end in turns[1:-1]:
            if cost <= target and len(tail) - cut <= 14:
                break
            cost -= sum(len(row.get("content", "")) + 45 for row in tail[cut:end])
            cut = end
        if cut:
            middle = [row for row in tail[:cut]
                      if row.get("agent") or row.get("role") == "user"] if shared else [
                          row for row in tail[:cut] if not row.get("agent") or row["agent"] == agent]
            entries = _retain(entries + _entries(middle))
            store.checkpoint_history(conversation_id, view, previous_id, tail[cut - 1]["id"], entries)
            return [*history[:opening_end], *tail[cut:]], entries
    if previous_index is not None:
        return [*history[:opening_end], *tail], entries
    return history, []


# Without it the results of the other calls in the same reply would have to go too.
INTERRUPTED = json.dumps({"error": "The run stopped before this call had a result. It may have taken effect. Look before you repeat it"})


def transcript_messages(history, *, agent=None, shared=False, current_content=None):
    """Decode stored protocol envelopes, grouping parallel agents' results with their own call."""
    history = list(history)
    current = next((i for i in reversed(range(len(history))) if history[i].get("role") == "user"), None)
    ordered = []
    pending = {}
    for i, item in enumerate(history):
        speaker, role = item.get("agent"), item.get("role")
        if (shared and role != "user" and not speaker) or (not shared and speaker and speaker != agent):
            continue
        if role in {"user", "assistant"}:
            if role == "user":
                pending.clear()
            content = item.get("content", "")
            if shared and not (role == "user" and i == current and content == current_content):
                content = f"[{speaker or role}] {content}"
            ordered.append(({"role": role, "content": content}, {}))
        elif role == "assistant_tool_call":
            msg = _envelope(item, "assistant")
            calls = msg.get("tool_calls") if msg else None
            if not isinstance(calls, list):
                continue
            calls = [call for call in calls if isinstance(call, dict) and isinstance(call.get("id"), str)
                     and isinstance(call.get("function"), dict) and call["function"].get("name") not in EPHEMERAL_TOOLS]
            if calls:
                results = {}
                ordered.append(({**msg, "tool_calls": calls}, results))
                for call in calls:
                    pending[(speaker, call["id"])] = results
        elif role == "tool":
            result = _envelope(item, "tool")
            if result and isinstance(call_id := result.get("tool_call_id"), str):
                results = pending.pop((speaker, call_id), None)
                if results is not None:
                    results[call_id] = result
    messages = []
    for message, results in ordered:
        if message.get("tool_calls") and not results:
            continue  # Nothing came back at all.
        messages.append(message)
        messages.extend(results.get(call["id"]) or {
            "role": "tool", "tool_call_id": call["id"], "name": call["function"].get("name"), "content": INTERRUPTED}
            for call in message.get("tool_calls", []))
    return messages


def _envelope(item, expected):
    try:
        decoded = json.loads(item.get("content", ""))
    except (TypeError, ValueError):
        return None
    return decoded if isinstance(decoded, dict) and decoded.get("role") == expected else None


MAX_CONTEXT_CHARS = 24_000


MAX_HISTORY_MESSAGES = 48


CUT = "...[cut to fit]"


def _omit_tool_exchanges(messages, excluded):
    """Remove blocked exchanges without breaking other calls in the same assistant message."""
    if not excluded:
        return messages
    retained = []
    for message in messages:
        if message.get("role") == "tool" and message.get("tool_call_id") in excluded:
            continue
        calls = message.get("tool_calls")
        if calls and any(call.get("id") in excluded for call in calls):
            kept = [call for call in calls if call.get("id") not in excluded]
            if kept:
                message = {**message, "tool_calls": kept}
            elif message.get("content"):
                message = {key: value for key, value in message.items() if key != "tool_calls"}
            else:
                continue
        retained.append(message)
    return retained



def _compact_call_arguments(message):
    """Project long text fields into bounded historical previews, preserving call IDs and results."""
    calls = []
    for call in message["tool_calls"]:
        function = call["function"]
        try:
            args = json.loads(function.get("arguments", ""))
        except (TypeError, ValueError):
            args = None
        if isinstance(args, dict):
            short = {key: (value[:192] + " [remainder omitted from historical arguments]" + value[-64:]
                           if isinstance(value, str) and len(value) > 512 else value)
                     for key, value in args.items()}
            if short != args:
                call = {**call, "function": {**function, "arguments": json.dumps(short, ensure_ascii=False)}}
        calls.append(call)
    return {**message, "tool_calls": calls}

def tool_failed(result: Any) -> bool:
    """Whether a tool result reports a failure, as Horizon marks one: a nonzero exit is a failure too. A shortened
    result whose outcome is unknown counts, because nobody may take it for a success."""
    return isinstance(result, dict) and bool(
        result.get("error") or result.get("timed_out")
        or (type(result.get("returncode")) is int and result["returncode"] != 0)
        or result.get("status") == "failed" or result.get("cut") is True and result.get("status") == "unknown"
        or result.get("outcome") in {"failed", "timeout", "infrastructure_error"})


def _bound_protocol_messages(messages: list[dict[str, Any]], budget=MAX_CONTEXT_CHARS, **options) -> list[dict[str, Any]]:
    try:
        return _bounded(messages, budget, **options)
    except ProviderLimit:  # A summary of older turns is worth less than the request itself.
        return _bounded(messages, budget, reserve=False, **options)


def _group_keys(groups):
    """Tells each turn or tool exchange from the others of a run, however its position changes."""
    seen = Counter()
    keys = []
    for group in groups:
        first = group[0]
        calls = first.get("tool_calls") or [{}]
        key = first.get("role"), str(first.get("content")), str(calls[0].get("id") if isinstance(calls[0], dict) else "")
        seen[key] += 1  # The same words can be said twice. New ones come at the end, so the count stays the same.
        keys.append((*key, seen[key]))
    return keys


def _bounded(messages, budget, *, status="", measure=None, reserve=True, trimmed=None) -> list[dict[str, Any]]:
    """``trimmed`` is a dict the caller keeps between the steps of a run, of what was left out and the budget then. That
    stays out until the rest no longer fits, and then enough goes to last for a while, or until there is clearly more room. Leaving out a little more on every step would change the
    start of the prompt each time, and the provider would have to read all of it again."""
    size = measure or _serialized_size
    # System identity is stable. Session files and authoritative changing status are separate
    # developer messages so compression never turns receipts or checklists into persona text.
    system = [dict(message) for message in messages if message.get("role") == "system"][:1]
    saved = [entry for message in messages for entry in message.get("history_summary", [])]
    preamble = [dict(message) for message in messages if message.get("role") == "developer"
                and "history_summary" not in message and "room_findings" not in message]
    findings = [dict(item) for message in messages for item in message.get("room_findings", [])]
    for item in findings:
        item["content"] = _clip_message_content(item, max(100, budget // (6 * len(findings))))
    preamble.extend(findings)
    if status:
        preamble.append({"role": "developer", "content": status})
    system_budget = max(500, budget // 8)
    if system:
        system[0]["content"] = _clip_system_content(system[0], system_budget)
    preamble_budget = max(200, min(budget // 3, budget - _serialized_size(system)))
    if preamble:
        total = sum(_serialized_size([item]) for item in preamble)
        if total > preamble_budget:
            # Keep the final status block (criteria/receipts) intact preferentially; trim older guidance first.
            # What other agents do is the first thing a run can do without.
            for item in sorted(preamble[:-1], key=lambda entry: entry.get("team") != "briefing"):
                if item in findings:
                    continue
                if total <= preamble_budget:
                    break
                before = _serialized_size([item])
                item["content"] = _clip_message_content(item, max(200, before - (total - preamble_budget)))
                total -= before - _serialized_size([item])
            if total > preamble_budget:
                last = preamble[-1]
                last["content"] = _clip_message_content(last, max(200, _serialized_size([last]) - (total - preamble_budget)))
    for item in preamble:
        item.pop("team", None)
    body = [message for message in messages if message.get("role") not in {"system", "developer"}]
    # Horizon's own notices to the model travel as user messages. They must not pass for the owner's request.
    notices = {index: message["notice"] for index, message in enumerate(body) if message.get("notice")}
    body = [{key: value for key, value in message.items() if key != "notice"} for message in body]
    owner_groups: set[int] = set()
    review = -1  # The group with the last review's findings, which later notices leave open.
    groups: list[list[dict[str, Any]]] = []
    index = 0
    while index < len(body):
        message = body[index]
        if message.get("role") == "tool":
            index += 1
            continue
        if message.get("role") == "user" and index not in notices:
            owner_groups.add(len(groups))
        if notices.get(index) == "review":
            review = len(groups)
        group = [message]
        index += 1
        calls = message.get("tool_calls") or []
        if calls:
            expected = {str(call.get("id")) for call in calls if isinstance(call, dict)}
            received = set()
            while index < len(body) and body[index].get("role") == "tool":
                tool_message = body[index]
                group.append(tool_message)
                received.add(str(tool_message.get("tool_call_id")))
                index += 1
            if expected and not expected.issubset(received):
                continue
        groups.append(group)

    keys = _group_keys(groups)
    message_cap = max(MAX_HISTORY_MESSAGES, MAX_HISTORY_MESSAGES * budget // MAX_CONTEXT_CHARS)
    too_long = size(system + preamble + body) > budget
    needs_summary = saved or too_long or len(body) > message_cap
    summary_reserve = min(1_600, max(200, budget // 4)) if needs_summary and reserve else 0
    selection_budget = max(500, budget - summary_reserve)
    selected_indexes: set[int] = set()
    latest_user_index = max(owner_groups, default=None)
    opening = next((i for i, group in enumerate(groups) if group[0].get("role") == "user"), None)
    opening_group, notice_group = [], []  # They stand before and after everything else that is kept.
    if opening is not None and opening != latest_user_index:
        opening_message = dict(groups[opening][0])
        if needs_summary:
            cap = min(max(200, budget // 8), selection_budget - size(system + preamble) - 300)
            opening_message["content"] = _clip_system_content(opening_message, cap)
        if opening_message["content"]:
            groups[opening] = opening_group = [opening_message]
            selected_indexes.add(opening)
    if groups and latest_user_index is not None and len(groups) - 1 > latest_user_index and \
            groups[-1][0].get("role") == "user":
        # The notice the model is answering stays too, next to the request and never instead of it.
        notice = dict(groups[-1][0])
        if too_long:
            notice["content"] = _clip_system_content(notice, max(400, selection_budget // 4))
        groups[-1] = [notice]
        notice_group = [notice]
        selected_indexes.add(len(groups) - 1)
    # The newest tool exchange is what the model must act on next, so it is kept ahead of everything
    # else: its results are clipped to at most half the budget and the user turn yields the rest.
    reserved: list[dict[str, Any]] = []
    newest = len(groups) - 1
    while newest in selected_indexes and newest != latest_user_index and newest > 0:
        newest -= 1  # Behind the notice about it.
    noticed = newest < len(groups) - 1
    asked: list[int] = []
    if groups and newest != latest_user_index and groups[newest][0].get("tool_calls"):
        exchange = [dict(message) for message in groups[newest]]
        results = [message for message in exchange if message.get("role") == "tool"]
        request = groups[latest_user_index] if latest_user_index is not None else []
        user = _serialized_size(request)
        def around(exchange, told=()):
            # Measured as it is sent, with the request and what is kept behind it in place: a provider shapes the prompt
            # by what comes last, and may put a turn between two user messages. The results and the request come on top.
            return size(system + preamble + opening_group + request + [*told] + exchange + notice_group) - user - _serialized_size(exchange[1:])

        # Split what the system message leaves: the user turn keeps up to half (all of it when short), and
        # the exchange gets the rest, clipped as far as needed so the tool calls keep their results.
        # What Horizon told the model to do after that is what these calls are for: a review's findings, and whatever
        # it said last. It stays whole when every result can still show some of its text.
        since = [i for i in range((latest_user_index or 0) + 1, newest) if groups[i][0].get("role") == "user"]
        asked = [i for i in dict.fromkeys((review, *since[-1:])) if i in since]
        told = [message for i in asked for message in groups[i]]
        envelopes = [_serialized_size([dict(message, content="")]) for message in results]
        lengths = [_serialized_size([message]) for message in results]
        needed = sum(envelopes) + 64 * len(results)
        first, best, most = exchange[0], None, ()
        # What the model said next to its calls matters less than the request and the results it asked for.
        ways = (False,) if not asked else (True,) if summary_reserve else (True, False)
        steps = ("nothing", "arguments", selection_budget // 8, 0)
        for whole, shorten, even in itertools.product(ways, steps, (True, False)):
            if shorten == "nothing":
                exchange[0] = first
            elif shorten == "arguments":
                exchange[0] = _compact_call_arguments(exchange[0])
            else:
                remark = _clip_system_content({"content": exchange[0].get("content") or ""}, shorten)
                exchange[0] = {**exchange[0], "content": remark}
            room = selection_budget - around(exchange, told if whole else ())
            allowance = room - (user if whole else min(user, room // 2))
            clipped = results
            if results and _serialized_size(results) > allowance:
                # What short results do not use goes to the long ones only when these could show nothing otherwise. The
                # budget is in characters, and more text of a script with many tokens could overflow a small window.
                left, share = allowance, allowance // len(results)
                for others, length in () if even else zip(range(len(results), 0, -1), sorted(lengths)):
                    share = left // others
                    if length > share:
                        break
                    left -= length
                # Each result needs room for its envelope and at least a mark that it was cut; below that the
                # exchange is left to ordinary selection rather than squeezing the user's request. The 2 are for the
                # comma between two results.
                if share - 10 <= max(envelopes):
                    continue
                clipped = [{**message, "content": _clip_tool_content(message, share - 2)} for message in results]
            with_text, readable = (sum(_is_record(short["content"], bare) or not _is_record(long["content"])
                                       for long, short in zip(results, clipped)) for bare in (False, True))
            score = with_text, allowance >= needed, readable, user if whole else min(user, room // 2)
            if best is None or score > most:
                best, most = [exchange[0], *clipped], score
            if score[1] and (score[3] == user or shorten == selection_budget // 8) and (
                    with_text == len(results) or summary_reserve):
                break
        # When of some result no more than its receipt fits, it is tried again without the reserve.
        exchange = None if best is None or summary_reserve and most[0] < len(results) else best
        if noticed and results and most and not most[2] and most[3] < user:
            exchange = None  # Nothing of it can be read, and the request is cut for it.
        if exchange is not None and around(exchange) + _serialized_size(exchange[1:]) > selection_budget:
            exchange = None
        if exchange is not None:
            groups[newest] = exchange
            selected_indexes.add(newest)
            reserved = exchange
        elif summary_reserve or not noticed:  # Tried again without the reserve. With a notice the model still has something to go on.
            raise ProviderLimit("The model's context window cannot fit the newest tool exchange")
    if latest_user_index is not None:
        latest = groups[latest_user_index]
        if size(system + preamble + opening_group + latest + reserved + notice_group) > selection_budget:
            latest = [dict(message) for message in latest]
            for message in latest:
                if message.get("role") == "user":
                    original_content = message.get("content", "")
                    if not isinstance(original_content, str):
                        original_content = json.dumps(original_content, ensure_ascii=False, default=str)
                    # Keep the end of the request as well as the start: final instructions often sit there.
                    tail = original_content[-min(1000, len(original_content) // 4):] if len(original_content) > 8 else ""
                    head_text = original_content[:len(original_content) - len(tail)]
                    def fitted(head):
                        return (head + "\n[...]\n" + tail) if tail else head
                    best = None
                    for shape in (fitted, lambda head: head):
                        low, high = 0, len(head_text) if shape is fitted else len(original_content)
                        source = head_text if shape is fitted else original_content
                        while low <= high:
                            middle = (low + high) // 2
                            message["content"] = shape(source[:middle])
                            if size(system + preamble + opening_group + latest + reserved + notice_group) <= selection_budget:
                                best = message["content"]
                                low = middle + 1
                            else:
                                high = middle - 1
                        if best is not None:
                            break
                    if summary_reserve and len(best or "") < len(original_content) // 2:
                        raise ProviderLimit("The request needs the room of the summary")  # Tried again without the reserve.
                    message["content"] = best or ""
                    break
        if size(system + preamble + opening_group + latest + reserved + notice_group) <= selection_budget:
            groups[latest_user_index] = latest
            selected_indexes.add(latest_user_index)

    current = system + preamble + [message for index, group in enumerate(groups) if index in selected_indexes
                                  for message in group]
    # Take previous turns as units. A short reply is not useful without its question; an
    # oversized turn contributes to the summary instead of leaving orphaned text or tool calls.
    boundaries = [0] + [i for i, group in enumerate(groups) if i and group[0].get("role") == "user"] + [len(groups)]
    def fitting(indexes):
        candidate = system + preamble + [message for index, group in enumerate(groups) if index in indexes
                                        for message in group]
        return candidate if len(candidate) <= message_cap and size(candidate) <= selection_budget else None

    enough = selection_budget  # Nothing older is taken once this much is.
    turns = reversed(list(zip(boundaries, boundaries[1:])))
    if trimmed is not None and (too_long or len(body) > message_cap):
        # That goes only when it does not fit at all. The replies it is about come next, if possible.
        for i in (*asked, *(i - 1 for i in asked if not groups[i - 1][0].get("tool_calls"))):
            if (i in asked or i + 1 in selected_indexes) and (candidate := fitting(selected_indexes | {i})) is not None:
                selected_indexes.add(i)
                current = candidate
        kept = selected_indexes | {index for index, key in enumerate(keys) if key not in trimmed}
        target = selection_budget * 7 // 10
        # Below the target something large was left out, which may fit by now.
        if (trimmed and budget <= 1.1 * max(trimmed.values()) and (candidate := fitting(kept)) is not None
                and size(candidate) > target):
            selected_indexes, current, turns = kept, candidate, ()
        elif body[-1].get("role") == "tool":  # The first prompt of a run still gets all that fits.
            enough = target
            # Work on the current request makes room only when it does not fit by itself. Older turns go first.
            work = selected_indexes | set(range(latest_user_index or 0, len(groups)))
            if (candidate := fitting(work)) is not None:
                selected_indexes, current = work, candidate
    for start, end in turns:
        if size(current) > enough:
            break
        pending = [i for i in range(start, end) if i not in selected_indexes]
        candidate = fitting(selected_indexes.union(pending))
        if candidate is not None:
            selected_indexes.update(pending)
            current = candidate
            continue
        if not any(groups[i][0].get("tool_calls") for i in pending):
            continue
        # A long run is one turn, and dropping all of it would make the model repeat its work. Keep its request and
        # as many of the newest exchanges as fit. Nothing older is taken, so the history has a single gap.
        for index in ([start] if start in pending else []) + [i for i in reversed(pending) if i != start]:
            candidate = fitting(selected_indexes | {index}) if size(current) <= enough else None
            if candidate is None:
                break
            selected_indexes.add(index)
            current = candidate
        break
    entries = saved + summarize_omitted_turns(groups, selected_indexes, {
        i for i, group in enumerate(groups) if group[0].get("role") == "user" and i not in owner_groups})
    if entries:
        start = len(system + preamble)  # Where the summary goes.
        summary = render_summary(entries, lambda text: size([
            *current[:start], {"role": "developer", "content": text}, *current[start:]]) <= budget)
        if summary:
            preamble.append({"role": "developer", "content": summary})
    bounded = system + preamble + [message for index, group in enumerate(groups) if index in selected_indexes
                                 for message in group]
    if size(bounded) > budget or (latest_user_index is not None and latest_user_index not in selected_indexes):
        raise ProviderLimit("The model's context window cannot fit the current request and its context")
    if trimmed is not None and turns != ():  # Only what is sent counts: a failed try is made again with more room.
        trimmed.clear()
        trimmed.update((key, budget) for index, key in enumerate(keys) if index not in selected_indexes)
    return bounded


def _serialized_size(messages: list[dict[str, Any]]) -> int:
    return len(json.dumps(messages, ensure_ascii=False, default=str))


def _clip_message_content(message: dict[str, Any], serialized_budget: int) -> str:
    content = message.get("content", "")
    if not isinstance(content, str):
        content = json.dumps(content, ensure_ascii=False, default=str)
    candidate = dict(message)
    low, high = 0, len(content)
    best = ""
    while low <= high:
        middle = (low + high) // 2
        candidate["content"] = content[:middle]
        if len(json.dumps(candidate, ensure_ascii=False, default=str)) <= serialized_budget:
            best = content[:middle]
            low = middle + 1
        else:
            high = middle - 1
    return best


def _is_record(content, bare=True) -> bool:
    """Whether a result can be read as JSON. A ``bare`` one has lost its text, or all but a few words of it."""
    try:
        value = json.loads(content)
    except (TypeError, ValueError):
        return False
    return isinstance(value, dict) and (bare or value.get("cut") is not True and not any(
        isinstance(text, str) and text.endswith(CUT) and len(text) < 40 + len(CUT) for text in value.values()))


def _clip_tool_content(message: dict[str, Any], serialized_budget: int) -> str:
    """Shorten a tool result inside its text fields, so that it stays readable JSON and keeps its receipt."""
    try:
        value = json.loads(message["content"])
    except (TypeError, ValueError):
        value = None
    if not isinstance(value, dict) or _serialized_size([message]) - 2 <= serialized_budget:
        return _clip_message_content(message, serialized_budget)

    def shortened(cap):
        result, reading_on = {}, {}
        for key, item in value.items():
            keep = max(cap, 200) if key in RECEIPT_FIELDS else cap
            text = item if isinstance(item, str) else json.dumps(item, ensure_ascii=False)
            if len(text) <= keep or isinstance(item, (int, float, bool, type(None))):
                result[key] = item
            else:
                result[key] = text[:keep] + CUT
                reading_on.update(_read_on(value, key, keep))
        return json.dumps({**result, **reading_on}, ensure_ascii=False)

    low, high, best = 0, serialized_budget, None
    while low <= high:
        cap = (low + high) // 2
        candidate = shortened(cap)
        if _serialized_size([{**message, "content": candidate}]) - 2 <= serialized_budget:
            best, low = candidate, cap + 1
        else:
            high = cap - 1
    if best is None:
        # Too tight for the text. How it ended is still worth having, and as JSON that can be read.
        receipt = {key: item for key, item in value.items() if key in RECEIPT_FIELDS}
        ended = {"status": "failed"} if tool_failed(value) else {"status": "unknown"} if (
            value.get("outcome_unknown") or value.get("uncertain")) else {}
        for names in (list(receipt), ["step_id", "status", "returncode"], ["step_id"]):
            candidate = json.dumps({**{key: receipt[key] for key in names if key in receipt}, **ended, "cut": True},
                                   ensure_ascii=False)
            if _serialized_size([{**message, "content": candidate}]) - 2 <= serialized_budget:
                return candidate
    return best if best is not None else _clip_message_content(message, serialized_budget)


def _read_on(value: dict[str, Any], key: str, shown: int) -> dict[str, Any]:
    """Where to read on once ``key`` was cut after ``shown`` characters. What the result said is no longer true."""
    if key == "text" and "next_offset" in value and type(value.get("offset")) is int:
        return {"next_offset": value["offset"] + shown}
    if key == "content" and "path" in value and (lines := value[key][:shown].count("\n")):
        return {"note": f"The file continues: call read_file with start_line {value.get('start_line', 1) + lines} for more"}
    if value.get("step_id") and (key == "preview" and value.get("artifact") or key == "content" and "path" in value
                                 or key == "text" and "url" in value):
        following = value.get("next_start")  # Only true once the rest of this part has been read.
        return {"note": f"This is only the first {shown} characters. Call read_artifact with this step_id and offset "
                        f"{shown} for the rest" + (f", then web_fetch with start {following} for what follows" if following else ""),
                **({"next_start": None} if following else {})}
    return {}


def _clip_system_content(message: dict[str, Any], serialized_budget: int) -> str:
    content = message.get("content", "")
    if not isinstance(content, str):
        content = json.dumps(content, ensure_ascii=False, default=str)
    candidate = dict(message)
    low, high = 0, min(len(content), serialized_budget)
    best = ""
    while low <= high:
        keep = (low + high) // 2
        first = keep // 2
        last = keep - first
        clipped = content if keep >= len(content) else content[:first] + "\n[context trimmed]\n" + content[-last:] if last else content[:first]
        candidate["content"] = clipped
        if len(json.dumps(candidate, ensure_ascii=False, default=str)) <= serialized_budget:
            best = clipped
            low = keep + 1
        else:
            high = keep - 1
    return best
