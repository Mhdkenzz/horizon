"""Plan and verify coding runs using durable receipt-backed evidence."""

from __future__ import annotations

import asyncio
import datetime
import hashlib
import json
import re
import subprocess
from typing import Any
from uuid import uuid4

from .autonomy import candidate_checks, usable_check
from .coding import CLOSE_GAPS, FAULT_SECONDS, CodingTools, git, worktree_digest
from .common import utc_stamp
from .completion_review import MAX_FINDINGS, MAX_RULES, _split_diff, parse_review, review_prompt
from .ledger import ALREADY_PASSING, NOTHING_CHANGED, RunInactive, _may_edit, encode
from .providers import ProviderLimit, prepare_provider
from .runtime_compression import MAX_CONTEXT_CHARS, _clip_message_content, _serialized_size
from .runtime_support import _safe_error
from .runtime_tools import _command_completed, _confirmed_pass, _truncate_result
from .testcheck import is_test, tested_sources


MIN_REVIEW_SECONDS = 30  # With less than this left, a run ends on its checks alone.
MAX_GAP_FILES = 2  # Tested files tried for gaps, those named like the tests first.
MIN_GAP_SECONDS, MIN_GAP_CALLS = 90, 6  # What must be left to close the gaps, or they are not looked for.
CONFIRM_WITH = "the step_id for check_criterion is"  # In the note when only the model's confirmation is missing.
SHARED_PASS = "The shared check passed, but its exit status alone does not verify multiple requirements"


def _fit_criteria_prompt(goal, budget):
    """The criteria request clipped so its serialized size, escaping included, fits ``budget``."""
    prompt = _criteria_prompt(goal)
    if _serialized_size(prompt) > budget:
        prompt[1]["content"] = _clip_message_content(prompt[1], max(200, budget - _serialized_size(prompt[:1]) - 10))
    return prompt


def _criteria_prompt(goal):
    return [
        {"role": "system", "content": "Extract 1 to 6 observable acceptance criteria from the task. "
         "Copy each requirement or constraint verbatim as a contiguous excerpt from the user message. "
         "Do not add requirements or paraphrase. Return only a JSON array of strings."},
        {"role": "user", "content": goal[:8000]},
    ]


def _extract_criteria(goal, raw):
    raw = re.sub(r"^\s*```(?:json)?\s*|\s*```\s*$", "", raw or "")
    values = json.loads(raw)
    if not isinstance(values, list):
        return []
    return list(dict.fromkeys(item.strip() for item in values[:6] if isinstance(item, str)
                              and 6 <= len(item.strip()) <= 350 and item.strip() in goal))


def _fallback_criteria(goal):
    return list(dict.fromkeys(part.strip()[:350] for part in re.split(r"(?<=[.!?])\s+|\n+", goal)
                              if part.strip()))[:6]


def _verification_detail(result):
    """The end of what a failed check printed: both streams, since either can hold the actual error."""
    if not isinstance(result, dict):
        return ""
    streams = [str(result.get(f"{name}_tail") or result.get(name) or "").strip() for name in ("stdout", "stderr")]
    shown = [item for item in streams if item] or [str(result.get("error") or "")]
    return "\n".join(item[-600 // len(shown):] for item in shown)


class TaskVerification:
    """Runtime component; shares run state through the lifecycle facade."""

    async def draft_criteria(self, goal, provider_id=None, model=None):
        """Draft a checklist for a person to edit before any run starts. Nothing is saved."""
        provider = self._resolve_provider(provider_id, model)
        try:
            await prepare_provider(provider)
            window = getattr(provider, "prompt_tokens", None)
            prompt = _fit_criteria_prompt(goal, int(window * 3) if window else MAX_CONTEXT_CHARS)
            reply = await asyncio.wait_for(provider.complete(prompt, tools=None), 120)
            drafted = _extract_criteria(goal, reply.get("content") if isinstance(reply, dict) else None)
        except (RuntimeError, ValueError, AttributeError, TimeoutError):
            drafted = []
        return {"criteria": drafted or _fallback_criteria(goal), "source": "model" if drafted else "prompt"}


    async def _plan(self, run_id, provider, goal, config):
        if not self.ledger.criteria(run_id):
            items = config.get("criteria") or []
            if not items:
                try:
                    prompt = _fit_criteria_prompt(goal, self._context_budget(run_id, config, provider))
                    reply = await self._complete(run_id, provider, prompt, None, config, "plan")
                    items = _extract_criteria(goal, reply.get("content"))
                except (RuntimeError, ValueError, AttributeError):
                    pass
            if not items:
                items = _fallback_criteria(goal)
            unique = {}
            for item in items:
                unique.setdefault(item["description"] if isinstance(item, dict) else item, item)
            self.ledger.set_plan(run_id, list(unique.values()))
        await self._plan_event(run_id)


    async def _plan_event(self, run_id):
        # Reading criteria hashes the worktree, so only that part leaves the event loop.
        def read():
            criteria = self.ledger.criteria(run_id)
            return {"criteria": criteria, "coverage_warnings": self.ledger.coverage(run_id, criteria)["warnings"]}
        self._event(run_id, "checklist", await asyncio.to_thread(read))


    @staticmethod
    def _verification_identity(repository_id, argv, sandbox=None):
        # A different sandbox can change a check's outcome, so it is part of the identity. Runs without
        # one keep the original identity, so facts saved before sandbox profiles stay valid.
        identity = {"repository_id": repository_id, "argv": argv, **({"sandbox": sandbox} if sandbox else {})}
        command_id = hashlib.sha256(encode(identity).encode()).hexdigest()
        key = "repository-verification:" + command_id
        return command_id, key


    async def _verification_snapshot(self, task):
        try:
            source_head, task_head, task_status = await asyncio.gather(
                asyncio.to_thread(git, task["repository"], "rev-parse", "--verify", "HEAD"),
                asyncio.to_thread(git, task["path"], "rev-parse", "--verify", "HEAD"),
                asyncio.to_thread(git, task["path"], "status", "--porcelain", "--untracked-files=all", "--ignored"))
            revision = source_head.strip()
            clean = (revision == task["base"] == task_head.strip() and not task_status.strip())
            return revision, clean
        except (OSError, ValueError, subprocess.SubprocessError):
            return None, False


    async def _saved_check_facts(self, run_id, task, config):
        """Reuse fresh saved results for criteria's own checks. These are looked up, never run here."""
        planned = self.ledger.criteria(run_id) or [item for item in config.get("criteria") or []
                                                    if isinstance(item, dict)]
        commands = {encode(item["check"]): item["check"] for item in planned if item.get("check")}
        if (config.get("sandbox") or {}).get("mounts"):
            return []  # Mounted dependencies can change in place, so their past results are not reused.
        commands.pop(encode(config.get("verification")), None)
        if not commands:
            return []
        revision, clean = await self._verification_snapshot(task)
        if not clean:
            return []
        identities = [self._verification_identity(task["repository_id"], argv, config.get("sandbox"))[0]
                      for argv in commands.values()]
        return [saved for ident in identities if (saved := self._fresh_fact(task["repository_id"], ident, revision))]


    def _fresh_fact(self, repository_id, command_id, revision):
        """The saved result of a check at this revision, or None when there is none or it has expired."""
        saved = self.store.verification_fact(repository_id, command_id, revision)
        try:
            if saved and (datetime.datetime.fromisoformat(saved["expires_at"].replace("Z", "+00:00"))
                          > datetime.datetime.now(datetime.timezone.utc)):
                return saved
        except (TypeError, ValueError, AttributeError):
            pass  # A saved result without a usable expiry counts as expired.
        return None


    def _save_check_fact(self, repository_id, command_id, key, revision, step, observed_at, passed):
        """Keep a check's result for an hour. ``passed`` is None when it did not complete, which drops older results."""
        checked_at = utc_stamp(observed_at, "microseconds")
        if passed is None:
            self.store.invalidate_verification_facts(repository_id, command_id, revision, checked_at)
            return
        self.store.record_verification_fact(
            content=("Approved repository verification completed successfully (exit 0)." if passed
                     else "Approved repository verification completed with a nonzero exit status."),
            repository_id=repository_id, key=key, command_id=command_id, revision=revision, checked_at=checked_at,
            expires_at=utc_stamp(observed_at + datetime.timedelta(hours=1), "microseconds"),
            receipt_step_id=step, passed=passed)


    async def _choose_check(self, run_id, task, config):
        """Settle on a check for a coding run that was given none, so it can finish without asking for one.

        An earlier run on the same task supplies its check. Otherwise a standard test command that fits the
        repository is tried in the sandbox, and the first one that really runs tests is used."""
        given = config.get("verification") or any(isinstance(item, dict) and item.get("check")
                                                  for item in [*(config.get("criteria") or []),
                                                               *self.ledger.criteria(run_id)])
        if given or not _may_edit(config):
            return config
        chosen, source = await asyncio.to_thread(self.ledger.task_check, run_id, task["id"]), "earlier_run"
        if chosen and config.get("sandbox"):
            chosen["sandbox"] = config["sandbox"]
        if not chosen:
            source = "repository"
            for command in await asyncio.to_thread(candidate_checks, task["path"]):
                before = await self._verification_snapshot(task)
                result = await CodingTools(task["path"], command, config["budgets"]["verification_seconds"],
                                           sandbox=config.get("sandbox"), private_roots=self._private_roots(),
                                           workspace_guard=lambda: self._require_task_owned(task["id"])).execute(
                    "run_verification", {"criteria": []})
                if usable_check(command, result, task["path"]):
                    chosen = {"verification": command, "_check_result": result, "_check_before": before}  # So nobody has to run it again.
                    break
                if isinstance(result, dict) and result.get("timed_out"):
                    break  # The other commands would run the same slow tests.
        if not chosen:
            return config
        config = {**config, **chosen}
        await asyncio.to_thread(self.ledger.set_check, run_id,
                                {key: value for key, value in config.items() if not key.startswith("_")})
        self._event(run_id, "check_selected", {"command": chosen["verification"], "source": source})
        return config


    async def _auto_repository_check(self, run_id, task, config):
        argv, result, before = config["verification"], config.pop("_check_result", None), config.pop("_check_before", None)
        command_id, key = self._verification_identity(task["repository_id"], argv, config.get("sandbox"))
        revision, clean = await self._verification_snapshot(task)
        if before not in (None, (revision, clean)):
            result = None  # It says nothing about the files as they are now.
        if result is None and clean and not (config.get("sandbox") or {}).get("mounts"):
            if saved := self._fresh_fact(task["repository_id"], command_id, revision):
                return saved
        step = self.ledger.begin_step(run_id, "tool", "repository_verification_precheck", None,
                                      {"command_id": command_id, "revision": revision})
        if result is None:
            result = await CodingTools(task["path"], argv, config["budgets"]["verification_seconds"],
                                       sandbox=config.get("sandbox"), private_roots=self._private_roots(),
                                       workspace_guard=lambda: self._require_task_owned(task["id"])).execute(
                "run_verification", {"criteria": []})
        if not isinstance(result, dict):
            result = {}  # No usable result: recorded as an infrastructure error, never as a pass.
        observed_at = datetime.datetime.now(datetime.timezone.utc)
        completed = _command_completed(result)
        passed = completed and result["returncode"] == 0
        status = "succeeded" if passed else "failed"
        summary = {"command_id": command_id, "revision": revision,
                   "outcome": ("passed" if passed else "failed") if completed else
                       ("timeout" if result.get("timed_out") else "infrastructure_error"),
                   **({"returncode": result["returncode"]} if completed else
                      {"timed_out": bool(result.get("timed_out")), "error": "Verification infrastructure unavailable"})}
        self.ledger.finish_step(step, status, summary)
        after_revision, after_clean = await self._verification_snapshot(task)
        stable = clean and after_clean and revision == after_revision
        if stable:
            self._save_check_fact(task["repository_id"], command_id, key, revision, step, observed_at,
                                  passed if completed else None)
        self._event(run_id, "repository_verification", summary)
        if completed and stable:
            return self.store.verification_fact(task["repository_id"], command_id, revision)
        return None


    def _record_baseline(self, run_id, task, config, digest, facts):
        """Save what was true before the model acts, so a pass that needed no work is not taken as proof of it."""
        # A check run on edited files is not saved as a fact, so its result is read from the run's own event.
        observed = [event["data"] for event in self.store.events(run_id, kind="repository_verification")]
        passed = {item.get("command_id") for item in [*observed, *(fact.get("provenance") or {} for fact in facts)]
                  if item.get("outcome") == "passed"}
        commands = [config.get("verification"), *(item.get("check") for item in config.get("criteria") or []
                                                  if isinstance(item, dict)),
                    *(item["check"] for item in self.ledger.criteria(run_id))]
        passing = {encode(argv): argv for argv in commands if argv and self._verification_identity(
            task["repository_id"], argv, config.get("sandbox"))[0] in passed}
        self._event(run_id, "workspace_baseline", {"digest": digest, "passing": list(passing.values())})


    async def _unproven(self, run_id, unverified, *, confirm_shared_checks=False):
        """Why passing checks still leave these criteria open, or None when a check is failing, stale or missing."""
        def read():
            baseline = self.ledger.baseline(run_id)
            if not baseline or not unverified:
                return None
            digest = worktree_digest(self.workspaces.task(self.ledger.inputs(run_id)["task_id"])["path"])
            latest = {criterion: step for step in self.ledger.steps(run_id) if step["name"] == "run_verification"
                      for criterion in step["input"].get("criteria", [])}
            for item in unverified:
                step = latest.get(item["id"])
                if not step or step["status"] != "succeeded" or step["result"].get("worktree_digest") != digest:
                    return None
            if digest == baseline["digest"]:
                return NOTHING_CHANGED
            if all(self.ledger.criterion_command(run_id, item) in baseline["passing"] for item in unverified):
                return ALREADY_PASSING
            if confirm_shared_checks:
                # Requirements the model has confirmed count too: the last open one is no better proven by the pass.
                commands = [self.ledger.criterion_command(run_id, item) for item in self.ledger.criteria(run_id)]
                if any(not item.get("check") and latest[item["id"]]["input"].get("harness")
                       and commands.count(self.ledger.criterion_command(run_id, item)) > 1 for item in unverified):
                    return SHARED_PASS
            return None
        try:
            return await asyncio.to_thread(read)
        except OSError:
            return None


    async def _criteria_gap(self, run_id, policy):
        """Why a run cannot complete yet, judged from one checklist snapshot read off the event loop.

        Returns ``(reason, unverified)``. ``reason`` is None only when every criterion of a coding run is verified,
        since only coding runs require verified evidence to complete. The snapshot hashes the worktree."""
        if not policy.verification:
            return None, []
        criteria = await asyncio.to_thread(self.ledger.criteria, run_id)
        if not criteria:
            return "No acceptance criteria were recorded, so nothing was verified", []
        unverified = [item for item in criteria if item["status"] != "verified"]
        return ("One or more acceptance criteria lack successful verification" if unverified else None), unverified


    async def _review_work(self, run_id, provider, config, agent, previous, reply, rules=None, incomplete=None):
        """Review one saved rule list against one unchanged worktree snapshot."""
        def event(outcome, findings=(), **extra):
            self._event(run_id, "completion_review", {"agent": agent, "outcome": outcome,
                                                      "findings": list(findings), **extra})

        def prepare(pending=None, limit=MAX_RULES, refresh=False):
            if self.ledger.baseline(run_id) is None:
                return None
            inputs = self.ledger.inputs(run_id)
            task = self.workspaces.task(inputs["task_id"])
            digest = worktree_digest(task["path"])
            built = review_prompt(task["path"], lambda lines: self.workspaces.changes(task, lines), inputs["goal"],
                                  [item["description"] for item in self.ledger.criteria(run_id)],
                                  self._context_budget(run_id, config, provider), previous=previous, reply=reply,
                                  rules=pending if pending is not None else rules, rule_limit=limit,
                                  refresh_rules=refresh)
            return (built, digest, task["path"]) if built is not None else None

        turns = min(config.get("run_budget_caps", config["budgets"])["model_turns"], config["budgets"]["model_turns"])
        longest = getattr(getattr(provider, "profile", None), "review_seconds", 300)
        try:
            if config["_deadline"] - asyncio.get_running_loop().time() - 10 < MIN_REVIEW_SECONDS:
                event("skipped", reason="The run has no time left for a review")
                return None
            prepared = await asyncio.to_thread(prepare)
            if prepared is None:
                event("skipped", reason="No change could be reviewed")
                return None
            built, snapshot, task_path = prepared
            prompt, shown, omitted = built
            all_rules = list(rules) if rules is not None else shown + omitted
            pending, findings, calls, rule_limit, reason = all_rules, [], 0, MAX_RULES, None
            review_again, snapshot_pending, rounds, refresh = False, False, 0, False
            while rounds < 3 and (calls == 0 or review_again or any(not item.get("unreadable") for item in pending)):
                if calls:
                    if config["_deadline"] - asyncio.get_running_loop().time() - 10 < MIN_REVIEW_SECONDS:
                        reason = "No time remained to prepare pending review rules"
                        break
                    try:
                        prepared = await asyncio.to_thread(prepare, all_rules if refresh else pending, rule_limit, refresh)
                    except RunInactive:
                        raise
                    except Exception:
                        reason = "Could not prepare the pending review rules"
                        break
                    if prepared is None:
                        reason = "Could not prepare the pending review rules"
                        break
                    built, current, task_path = prepared
                    if refresh:
                        prompt, shown, omitted = built
                        all_rules = shown + omitted
                        pending = all_rules
                    if current != snapshot:
                        snapshot, findings, pending, reason = current, [], all_rules, None
                        review_again, snapshot_pending, refresh, rounds = True, True, True, rounds + 1
                        if rounds >= 3:
                            reason = "Worktree restarts used all three review rounds"
                            break
                        continue
                    prompt, shown, omitted = built
                    refresh = False
                review_again = False
                left = config["_deadline"] - asyncio.get_running_loop().time() - 10
                if left < MIN_REVIEW_SECONDS or self._turns.get(run_id, 0) >= turns:
                    reason = "No time or model turns remained to review the pending rules"
                    if calls == 0:
                        event("skipped", reason=reason)
                        return {"findings": list(previous), "incomplete": incomplete, "rules": all_rules}
                    break
                call_rules = shown + omitted
                calls += 1
                rounds += 1
                try:
                    response = await asyncio.wait_for(
                        self._complete(run_id, provider, prompt, None, config, "review", agent), min(longest, left))
                    truncated = isinstance(response, dict) and response.get("finish_reason") in {"length", "max_tokens"}
                    try:
                        new_findings, missing = parse_review(response.get("content") if isinstance(response, dict) else None,
                                                             shown)
                    except ValueError:
                        if not truncated:
                            raise
                        new_findings, missing = [], [item["id"] for item in shown]
                except ProviderLimit:
                    new_findings, missing, truncated = [], [item["id"] for item in shown], True
                except RunInactive:
                    raise
                except Exception as exc:
                    if calls == 1:
                        event("skipped", reason=_safe_error(exc))
                        return {"findings": list(previous), "incomplete": incomplete, "rules": all_rules}
                    pending, reason = call_rules, "A follow-up review call failed"
                    break
                try:
                    current = await asyncio.to_thread(worktree_digest, task_path)
                except OSError:
                    current = None
                if current != snapshot:
                    findings, pending = [], all_rules
                    snapshot_pending = True
                    if rounds < 3:
                        snapshot, reason, review_again, refresh = current, None, True, True
                        continue
                    reason = "The worktree changed during the final review call"
                    break
                snapshot_pending = False
                for finding in new_findings:
                    if not any(item["where"] == finding["where"] and item["proof"] == finding["proof"]
                               for item in findings) and len(findings) < MAX_FINDINGS:
                        findings.append(finding)
                pending = omitted + [item for item in shown if item["id"] in set(missing)]
                if truncated:
                    rule_limit = max(1, len(shown) // 2)
                if findings and self._turns.get(run_id, 0) >= turns - 1:
                    reason = ("No model turn remained to ask for a fix" if self._turns.get(run_id, 0) >= turns
                              else "Stopped follow-up calls to reserve the last model turn for a fix")
                    break
            missing = [f"{item['id']} ({item['text']})" for item in pending]
        except RunInactive:
            raise
        except Exception as exc:
            event("skipped", reason=_safe_error(exc))
            return None
        outcome = "incomplete" if pending or snapshot_pending else "problems" if findings else "clean"
        if pending and not reason:
            reason = f"Review stopped with {len(pending)} unchecked rules"
        if pending:
            reason = (reason + ": " if reason else "Unchecked rules: ") + "; ".join(missing)
        event(outcome, findings, reason=reason, rules_total=len(all_rules), rules_checked=len(all_rules) - len(pending),
              rules_missing=missing, rules_omitted=len(omitted), review_calls=calls)
        return {"findings": findings, "incomplete": reason if pending or snapshot_pending else None, "rules": all_rules}


    async def _test_gaps(self, run_id, conversation_id, agent, toolbox, config) -> str | None:
        """When the whole change is tests, what to tell their author about faults in the tested files they miss.

        Models rarely call check_tests by themselves. Like a review, it never fails work whose checks passed."""
        def prepare():
            if self.ledger.baseline(run_id) is None:
                return []  # The run may not edit, or its changes cannot be told from earlier ones.
            task = self.workspaces.task(self.ledger.inputs(run_id)["task_id"])
            changed = list(_split_diff(self.workspaces.changes(task)))
            if not changed or not all(is_test(name) for name in changed):
                return []
            return tested_sources(toolbox.workspace, [name for name in changed if name.endswith(".py")])[:MAX_GAP_FILES]

        budgets = config.get("run_budget_caps", config["budgets"])
        try:
            sources = await asyncio.to_thread(prepare)
        except (ValueError, OSError, subprocess.TimeoutExpired):
            return None
        missed = []
        for path in sources:
            left = config["_deadline"] - asyncio.get_running_loop().time()
            if (left < FAULT_SECONDS + MIN_GAP_SECONDS
                    or self._turns.get(run_id, 0) + MIN_GAP_CALLS > min(budgets["model_turns"], config["budgets"]["model_turns"])
                    or self._tool_uses.get(run_id, 0) + MIN_GAP_CALLS > min(budgets["tool_calls"], config["budgets"]["tool_calls"])):
                break  # Finding gaps helps only while there is room to close them.
            activity_id, call_id = f"tool-{uuid4().hex}", f"harness-{uuid4().hex}"
            self._event(run_id, "tool_started", {"activity_id": activity_id, "agent": agent, "tool_call_id": call_id,
                                                 "tool": "check_tests", "arguments": {"path": path}, "harness": True})
            result = await self._tool(run_id, "check_tests", {"path": path}, conversation_id, agent, toolbox, harness=True)
            self._tool_result_event(run_id, agent, activity_id, call_id, "check_tests", result, _truncate_result(result),
                                    "failed" if result.get("error") else "done")
            if result.get("missed"):
                more = result.get("missed_not_shown", 0)
                missed.append(f"{path}:\n" + "\n".join(result["missed"]) + (f"\n({more} more not shown)" if more else ""))
        if not missed:
            return None
        return ("The checks pass, but your tests miss things. Each line below is one small fault that Horizon put into a "
                "copy of the tested file, as it was => with the fault. No test failed for any of them.\n"
                + "\n\n".join(missed) + "\n\n" + CLOSE_GAPS + " Keep the tests you have, also those of ordinary "
                "public use such as operators and len(). The exception is a test that reads private or undocumented "
                "attributes or exact wording: make it use the public behaviour instead. "
                "Then run the verification again and give your complete final answer.")


    async def _verify_on_stop(self, run_id, conversation_id, agent, toolbox, unverified, *,
                              confirm_shared_checks=False) -> str:
        """Run the approved check once for the unverified criteria and record it through the ledger.

        Criteria are only marked verified by ledger.check from a real, passing run_verification receipt."""
        ledger = self.ledger
        groups: dict[str, list[dict[str, Any]]] = {}
        for item in unverified:
            command = ledger.criterion_command(run_id, item)
            if command:
                groups.setdefault(encode(command), []).append(item)
        if not groups:
            return ""
        group = max(groups.values(), key=len)
        ids = [item["id"] for item in group]
        # The harness check runs once per stop and is not charged to the model's tool-call budget.
        activity_id, call_id = f"tool-{uuid4().hex}", f"harness-{uuid4().hex}"
        self._event(run_id, "tool_started", {"activity_id": activity_id, "agent": agent, "tool_call_id": call_id,
                                             "tool": "run_verification", "arguments": {"criteria": ids},
                                             "harness": True})
        try:
            result = await self._tool(run_id, "run_verification", {"criteria": ids},
                                      conversation_id, agent, toolbox, harness=True)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._tool_result_event(run_id, agent, activity_id, call_id, "run_verification", None,
                                    {"error": _safe_error(exc)}, "failed")
            raise
        # Only a clean, well-formed pass counts. An empty, malformed or failed result leaves the criteria unverified.
        passed = _confirmed_pass(result) and bool(result.get("step_id"))
        self._tool_result_event(run_id, agent, activity_id, call_id, "run_verification", result,
                                _truncate_result(result), "done" if passed else "failed")
        if not passed:
            detail = _verification_detail(result)
            return ("The harness ran the verification check for " + ", ".join(ids) +
                    " and it failed" + (": " + detail if detail else "") + ".")
        refusals = {}
        # A person tied a criterion's own check to it, and the passing run has already recorded those.
        shared = [item for item in group if not item.get("check")]
        doubt = await self._unproven(run_id, shared, confirm_shared_checks=confirm_shared_checks)
        for item in group:
            if doubt and item in shared:
                refusals[item["id"]] = doubt
                continue
            checked = await asyncio.to_thread(
                ledger.check, run_id, item["id"], result["step_id"],
                "Harness ran the bound verification check; it passed")
            if "verified" not in checked:
                refusals[item["id"]] = str(checked.get("error") or "unknown error")
        # Judge from the saved checklist, not the check's reply: a fresh pass can be stale by the time it is read.
        current = {item["id"]: item["status"] for item in await asyncio.to_thread(ledger.criteria, run_id)}
        verified = [item["id"] for item in group if current.get(item["id"]) == "verified"]
        refused = [item["id"] for item in group if item["id"] not in verified]
        head = "The harness ran the verification check and it passed"
        if not refused:
            return f"{head} for {', '.join(verified)}."
        if all(refusals.get(criterion) == NOTHING_CHANGED for criterion in refused):
            return f"{head}. {NOTHING_CHANGED}. Do the work first. If the task needs no change, say why."
        if doubt in (ALREADY_PASSING, SHARED_PASS) and set(refused) == {item["id"] for item in shared}:
            if confirm_shared_checks:
                reason = doubt if doubt == SHARED_PASS else f"{head}. {doubt}"
                return (f"{reason}. Compare the files with the full request and any referenced requirements, "
                        "not just the checklist. Identify what the check actually exercises and what the files show "
                        "for anything it misses. Fix any gaps first. If the work is done, "
                        f"{CONFIRM_WITH} {result['step_id']}, and each note must cite that criterion's evidence. "
                        "If you cannot finish or verify a requirement, reply 'Incomplete:' and say which one and why.")
            return (f"{head}. {ALREADY_PASSING}. Compare your changes with every requirement and finish anything "
                    f"missing. If nothing is missing, {CONFIRM_WITH} {result['step_id']}, and each "
                    "note must say which change meets that criterion.")
        reasons = "; ".join(f"{criterion} ({refusals.get(criterion, 'the ledger did not record it')})"
                            for criterion in refused)
        if not verified:
            return f"{head}, but the result could not be recorded for {reasons}."
        return f"{head} for {', '.join(verified)}, but the result could not be recorded for {reasons}."
