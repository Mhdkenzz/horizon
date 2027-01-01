"""Horizon CLI. All state changes go through the same API as the browser."""
from __future__ import annotations

import argparse
import ipaddress
import json
import os
import sys
import time
from pathlib import Path
from urllib.parse import quote, urlsplit

import httpx

from .session_context import DOCUMENTS


def _min_gain(text):
    import math
    try:
        value = float(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{text!r} is not a number") from None
    if not math.isfinite(value) or not 0 <= value < 1:
        raise argparse.ArgumentTypeError("min-gain must be a finite number with 0 <= value < 1")
    return value


def subcommands(parser, names):
    actions = parser.add_subparsers(dest="action", required=True)
    return {name: actions.add_parser(name) for name in names.split()}


def options(parser, names):
    for name in names.split():
        parser.add_argument(name)


def message_options(parser, *, new=True):
    parser.add_argument("message", help="Message text, or - to read stdin")
    parser.add_argument("--thread", help="Thread ID. Defaults to the shared selection.")
    if new:
        parser.add_argument("--new", action="store_true", help="Create a new thread")
    parser.add_argument("--agent", help="Saved agent profile")
    parser.add_argument("--provider")
    parser.add_argument("--model")
    parser.add_argument("--criteria", action="append", help="One explicit acceptance criterion. Repeat as needed.")
    parser.add_argument("--plan", type=json.loads, dest="plan",
                        help='Edited checklist as JSON, e.g. \'[{"description":"Adds two numbers","check":["python3","-m","unittest","tests.test_add"]}]\'')
    parser.add_argument("--ignore-memory", dest="memory_overrides", action="append", metavar="KEY",
                        help="Ignore a saved memory topic for this run. Repeat as needed.")
    parser.add_argument("--past-chat-search", nargs="?", const="conversation", choices=("conversation", "user"),
                        help="Authorize past-chat search for this turn only (defaults to this conversation)")
    parser.add_argument("--budgets", type=json.loads, help="JSON object overriding execution budgets")
    parser.add_argument("--read-only", action="store_true")
    parser.add_argument("--wait", action="store_true", help="Stream the run until it stops")


def parser():
    root = argparse.ArgumentParser(prog="horizon", description="Operate your local Horizon workspace.")
    root.add_argument("--url", default=None, help="Local Horizon API base URL (HORIZON_URL, default http://127.0.0.1:8787)")
    groups = root.add_subparsers(dest="group", required=True)
    serve = groups.add_parser("serve", help="Start the local server")
    serve.add_argument("--port", type=int, default=8787)
    message_options(groups.add_parser("send", help="Send a chat message"))
    for group in ("thread", "room"):
        actions = subcommands(groups.add_parser(group), "create list show switch rename archive restore send")
        actions["create"].add_argument("title", nargs="?", default="New conversation")
        actions["list"].add_argument("--archived", action="store_true", help="Include archived threads")
        for action in ("show", "switch", "archive", "restore"):
            options(actions[action], "id")
        options(actions["rename"], "id title")
        message_options(actions["send"])
    actions = subcommands(groups.add_parser("run"), "list show watch cancel resume artifact outcome start uncertain resolve export")
    actions["list"].add_argument("--thread")
    actions["list"].add_argument("--limit", type=int, default=50, help="Newest runs to list, at most 500")
    actions["watch"].add_argument("--after", type=int, default=0, help="Only stream events after this cursor")
    for action in ("show", "watch", "cancel", "resume", "artifact", "outcome", "uncertain", "resolve", "export"):
        options(actions[action], "id")
    actions["export"].add_argument("--output", help="Write the export to this file instead of printing it")
    options(actions["resolve"], "step")
    actions["resolve"].add_argument("outcome", choices=("applied", "not_applied"),
                                    help="What you found when you inspected the workspace")
    actions["resolve"].add_argument("--note", default="")
    actions["resume"].add_argument("--wait", action="store_true")
    actions["resume"].add_argument("--past-chat-search", nargs="?", const="conversation", choices=("conversation", "user"),
                                   help="Freshly authorize past-chat search for the resumed turn")
    options(actions["artifact"], "step")
    actions["outcome"].add_argument("outcome", choices=("succeeded", "failed"))
    message_options(actions["start"])
    actions = subcommands(groups.add_parser("eval", help="Compare models on repository tasks, headless"),
                          "run compare check memory handoff")
    actions["memory"].description = "Score automatic memory: what it saves from chats, and what it finds later."
    source = actions["memory"].add_mutually_exclusive_group(required=True)
    source.add_argument("--target", metavar="PROVIDER:MODEL", help="Model to test, e.g. codex:YOUR_MODEL")
    source.add_argument("--no-model", action="store_true",
                        help="Score only Horizon's own checks and search, using the proposals written in each case")
    actions["memory"].add_argument("--case", action="append", help="Only this case. Repeat for more.")
    actions["memory"].add_argument("--repeat", type=int, default=1, help="Times to play every case")
    actions["memory"].add_argument("--jobs", type=int, default=1, help="Cases to play at once (default 1)")
    actions["memory"].add_argument("--provider-timeout", type=int, help="Seconds to wait for each model reply")
    actions["memory"].add_argument("--output", help="Write the full JSON report here")
    actions["handoff"].description = "Score how agents hand work to each other, and whether you hear how it really ended."
    actions["handoff"].add_argument("--target", required=True, metavar="PROVIDER:MODEL", help="Model to test, e.g. codex:YOUR_MODEL")
    actions["handoff"].add_argument("--case", action="append", help="Only this case. Repeat for more.")
    actions["handoff"].add_argument("--leader", choices=("claude-code", "hermes"),
                                    help="Also have this program lead a chat. It uses your own allowance for it")
    actions["handoff"].add_argument("--repeat", type=int, default=1, help="Times to play every case")
    actions["handoff"].add_argument("--provider-timeout", type=int, help="Seconds to wait for each model reply")
    actions["handoff"].add_argument("--output", help="Write the full JSON report here")
    actions["run"].add_argument("--target", action="append", required=True, metavar="PROVIDER:MODEL",
                                help="Model to evaluate, e.g. ollama:qwen3:4b-instruct. Repeat to compare.")
    for action in ("run", "check"):
        actions[action].add_argument("--suite", help="Built-in suite name (core, hard, holdout, repair) or a suite JSON file. "
                                                     "Defaults to core.")
        actions[action].add_argument("--task", action="append", help="Only this task. Repeat for more.")
        actions[action].add_argument("--tag", "--tags", dest="tag", action="append", nargs="+", metavar="TAG",
                                     help="Only tasks with this tag, e.g. --tags easy. Repeat or list several.")
    actions["run"].add_argument("--repeat", type=int, default=1, help="Attempts per task and model")
    actions["run"].add_argument("--jobs", type=int, default=1, help="Attempts to run at once (default 1)")
    actions["run"].add_argument("--no-skills", action="store_true", help="Do not seed any skills")
    actions["run"].add_argument("--skills-file", help="JSON list of skills (name, description, instructions) "
                                                      "seeded as active skills into every attempt")
    actions["run"].add_argument("--output", help="Write the full JSON report here")
    actions["run"].add_argument("--provider-timeout", type=int, help="Seconds to wait for each model reply")
    actions["run"].add_argument("--baseline", help="An earlier JSON report to score this run against")
    actions["run"].add_argument("--no-memories", action="store_true",
                                help="Do not seed the memories tasks define, to measure what memory adds")
    actions["compare"].add_argument("baseline", help="Earlier JSON report")
    actions["compare"].add_argument("report", help="Later JSON report")
    actions = subcommands(groups.add_parser("skills", help="Test learned skills on eval tasks (runs in this process)"),
                          "list gate test")
    for action in actions.values():
        action.add_argument("--db", help="Database file (default: HORIZON_DB or the standard location)")
    actions["test"].add_argument("skill", nargs="*", help="Skill ids or exact names (default: every untested draft)")
    actions["test"].add_argument("--target", metavar="PROVIDER:MODEL",
                                 help="Model to test with (default: HORIZON_SKILL_TEST_TARGET, else your default model)")
    actions["test"].add_argument("--suite", help="Suite names or JSON files, comma separated "
                                                    "(default: HORIZON_SKILL_TEST_SUITE, else core,hard)")
    actions["test"].add_argument("--when-idle", action="store_true",
                                 help="Hold the test while Horizon is running something for you")
    actions["gate"].add_argument("skill", help="Skill id or exact name")
    actions["gate"].add_argument("--target", required=True, metavar="PROVIDER:MODEL", help="Model to evaluate with")
    actions["gate"].add_argument("--suite", help="Built-in suite name or suite JSON file (default core)")
    actions["gate"].add_argument("--tags", nargs="+", default=["easy"], metavar="TAG", help="Only tasks with these tags")
    actions["gate"].add_argument("--repeat", type=int, default=5,
                                 help="Attempts per task and run (default 5; more repeats make a lucky pass less likely)")
    actions["gate"].add_argument("--jobs", type=int, default=1)
    actions["gate"].add_argument("--baseline", help="Cached without-skill report.json for this target; skips that run")
    actions["gate"].add_argument("--min-gain", type=_min_gain, default=0.0,
                                 help="Pass-rate gain that must be exceeded, 0 <= value < 1")
    actions["gate"].add_argument("--min-extra-passes", type=int, default=2,
                                 help="Passing attempts the skill must add over the baseline, as a noise margin")
    actions["gate"].add_argument("--max-luck", type=float, default=0.05,
                                 help="Highest accepted chance that the gain is luck (default 0.05; 1 turns this off)")
    actions["gate"].add_argument("--max-regressions", type=int, default=0, help="Tasks allowed to get worse")
    actions["gate"].add_argument("--provider-timeout", type=int)
    actions = subcommands(groups.add_parser("plan", help="Draft a checklist to edit before running"), "draft")
    actions["draft"].add_argument("message", help="Task text, or - to read stdin")
    actions["draft"].add_argument("--provider")
    actions["draft"].add_argument("--model")
    actions = subcommands(groups.add_parser("model"), "list select")
    options(actions["select"], "provider model")
    actions["select"].add_argument("--thread", help="Save the model to a specific thread")
    actions = subcommands(groups.add_parser("agent"), "list set delete")
    for action in ("set", "delete"):
        options(actions[action], "name")
    for flag in ("provider", "model", "instructions"):
        actions["set"].add_argument(f"--{flag}")
    actions["set"].add_argument("--budgets", type=json.loads)
    actions["set"].add_argument("--read-only", action="store_true", help="Same as --no-allow-writes")
    actions["set"].add_argument("--allow-writes", action=argparse.BooleanOptionalAction, default=None,
                                help="Let the agent write (--allow-writes) or not (--no-allow-writes)")
    actions["set"].add_argument("--clear", action="append", choices=("instructions", "sources", "scan_interval_minutes", "allow_web"),
                                default=[], help="Remove a saved optional field")
    actions["set"].add_argument("--allow-web", dest="allow_web", action=argparse.BooleanOptionalAction, default=None,
                                help="allow web_search/web_fetch (default: on, but off for --read-only agents; a read-only agent never gets "
                                     "web tools, even with --allow-web, because they could send workspace files out)")
    actions = subcommands(groups.add_parser("memory"), "list show edit")
    actions["list"].add_argument("--query", help="Search read-only SQLite memory history")
    for action in ("show", "edit"):
        actions[action].add_argument("document", choices=DOCUMENTS)
    actions["edit"].add_argument("content", help="Complete replacement text or - to read stdin")
    actions = subcommands(groups.add_parser("suggestions", help="Review automatic memory and improvement suggestions"),
                          "list accept dismiss start")
    actions["list"].add_argument("--status", choices=("pending", "accepted", "dismissed", "all"), default="pending",
                                 help="Which suggestions to list (default: pending)")
    actions["list"].add_argument("--limit", type=int, choices=range(1, 501), metavar="1-500", default=100)
    for action in ("accept", "dismiss", "start"):
        options(actions[action], "id")
    actions = subcommands(groups.add_parser("goal", help="Give Horizon a goal to work on until it is met"),
                          "start list show answer pause resume stop")
    actions["start"].add_argument("text", help="The goal, or - to read stdin")
    actions["start"].add_argument("--thread", help="Work in this thread (default: a new one)")
    actions["start"].add_argument("--repo", dest="repository_id", help="Work in this registered repository; needs --verify")
    actions["start"].add_argument("--verify", dest="verification", type=json.loads,
                                  help='Approved check, e.g. \'["python3","-m","unittest"]\'. '
                                       'Needs --repo (or an existing coding --thread).')
    actions["start"].add_argument("--criteria", action="append",
                                  help="One acceptance criterion. Repeat as needed. Needs --repo (or an existing coding --thread).")
    actions["start"].add_argument("--max-steps", type=int, help="Steps before Horizon asks to go on (default 12)")
    options(actions["start"], "--provider --model")
    for action in ("start", "answer"):
        actions[action].add_argument("--allow", dest="access", action="append", choices=("web", "commands"),
                                     help="Allow web pages or terminal commands for this goal")
    actions["list"].add_argument("--all", action="store_true", help="Include finished and stopped goals")
    for action in ("show", "answer", "pause", "resume", "stop"):
        options(actions[action], "id")
    actions["answer"].add_argument("text", nargs="?", default="")
    actions = subcommands(groups.add_parser("skill"), "list show create edit activate pause reject")
    actions["list"].add_argument("--status", choices=("draft", "active", "paused", "rejected"))
    for action in ("show", "edit", "activate", "pause", "reject"):
        options(actions[action], "id")
    actions["activate"].add_argument("--force", action="store_true",
                                     help="Activate a draft or rejected skill that has not passed the eval gate "
                                          "(recorded on the skill)")
    for flag in ("title", "description", "instructions"):
        actions["edit"].add_argument(f"--{flag}")
        actions["create"].add_argument(f"--{flag}", required=True)
    actions = subcommands(groups.add_parser("repo"), "list add")
    options(actions["add"], "path")
    actions = subcommands(groups.add_parser("code"), "list start review accept discard reconcile cleanup")
    options(actions["start"], "repository")
    message_options(actions["start"], new=False)
    actions["start"].add_argument("--verify", type=json.loads, help='Approved argv, e.g. \'["python3","-m","unittest"]\' (default: a standard test command that works)')
    actions["start"].add_argument("--sandbox", type=json.loads,
                                  help='Verification sandbox, e.g. \'{"workspace":"scratch","mounts":["/opt/venv"],"memory_mb":2048}\'')
    for action in ("review", "accept", "discard"):
        options(actions[action], "id")
    actions["discard"].add_argument("--yes", action="store_true", help="Confirm that the changes should be discarded")
    actions["cleanup"].add_argument("--days", type=float, default=7,
                                    help="Remove worktrees of accepted or discarded tasks older than this (default 7)")
    actions["accept"].add_argument("--digest", required=True, help="Digest returned by code review")
    return root

RUN_ENDS = {"run_completed", "run_incomplete", "run_failed", "run_cancelled", "run_interrupted"}
WATCH_RETRIES = 10  # Connections in a row that brought no event.


class Client:
    def __init__(self, url):
        address = urlsplit(url)
        host = address.hostname
        if (address.scheme not in {"http", "https"} or not host or address.username or address.password
                or address.path not in {"", "/"} or address.query or address.fragment or not self.loopback(host)):
            raise ValueError("Horizon URL must be a loopback HTTP origin")
        self.http = httpx.Client(base_url=url.rstrip("/") + "/api/", timeout=45, trust_env=False)

    @staticmethod
    def loopback(host):
        if host == "localhost":
            return True
        try:
            return ipaddress.ip_address(host).is_loopback
        except ValueError:
            return False

    @staticmethod
    def check(response):
        if response.is_error:
            try:
                detail = response.json().get("detail")
            except ValueError:
                detail = None
            raise ValueError(detail or f"HTTP {response.status_code}")

    def call(self, method, path, body=None, **params):
        response = self.http.request(method, path, json=body, params=params)
        self.check(response)
        return response.json()

    def watch(self, run_id, after=0):
        """Print a run's events until it ends. A dropped connection goes on after the last event it showed."""
        path, connected, misses = f"runs/{quote(run_id, safe='')}", False, 0
        ended = looked_again = False
        while True:
            try:
                with self.http.stream("GET", f"{path}/events", params={"after": after},
                                      timeout=httpx.Timeout(30, read=None)) as response:
                    if response.is_error:
                        response.read()
                        self.check(response)
                    connected = True
                    for line in response.iter_lines():
                        if line.startswith("data: "):
                            try:
                                event = json.loads(line[6:])
                            except ValueError:  # Cut off in the middle of an event, which the next connection sends again.
                                raise httpx.ReadError("The event stream was cut off") from None
                            print(json.dumps(event, ensure_ascii=_ascii_only()), flush=True)
                            after, misses = event.get("id", after), 0
                            ended = ended or event.get("kind") in RUN_ENDS
                run = self.call("GET", path)["run"]
                if run["status"] != "running":
                    if ended or looked_again:
                        return run
                    looked_again = True  # The stream closed before the answer came, and the run has ended since.
                    continue
            except httpx.TransportError:
                if not connected:
                    raise
            misses += 1
            if misses > WATCH_RETRIES:
                raise ValueError("Lost the connection to Horizon, and the run may still be going. Follow it with: "
                                 f"horizon run watch {run_id} --after {after}")
            time.sleep(min(misses, 5))

    def selected(self, requested=None):
        return requested or self.call("GET", "selection")["conversation_id"]

    def select(self, ident):
        return self.call("PUT", "selection", {"conversation_id": ident})

    def create(self, title, mode):
        value = self.call("POST", "conversations", {"title": title, "mode": mode})
        self.select(value["conversation"]["id"])
        return value


def output(value):
    print(json.dumps(value, ensure_ascii=_ascii_only(), indent=2), flush=True)


def fields(args, names):
    return {name: getattr(args, name) for name in names.split() if getattr(args, name) is not None}


def send(client, args, mode=None):
    goal = sys.stdin.read() if args.message == "-" else args.message
    if not goal.strip() or len(goal) > 100_000:
        raise ValueError("Message must contain 1 to 100000 characters")
    if getattr(args, "new", False) and args.thread:
        raise ValueError("Choose either --new or --thread")
    if mode == "agent_room" and not args.thread and not args.new:
        selected = client.selected()
        if selected and client.call("GET", f"conversations/{quote(selected, safe='')}")["conversation"]["mode"] != mode:
            args.new = True
    thread = None if getattr(args, "new", False) else client.selected(args.thread)
    if thread and mode == "agent_room":
        if client.call("GET", f"conversations/{quote(thread, safe='')}")["conversation"]["mode"] != mode:
            raise ValueError("Select an Agent Room thread")
    if not thread or mode == "coding" and not args.thread:
        thread = client.create("New conversation", mode or "chat")["conversation"]["id"]
    if mode == "coding" and args.thread and thread:
        conversation = client.call("GET", f"conversations/{quote(thread, safe='')}")["conversation"]
        if conversation.get("agents"):
            raise ValueError("Saved agent conversations cannot use coding tasks; select or create an unbound coding conversation")
    if getattr(args, "plan", None) is not None and args.criteria:
        raise ValueError("Choose either --criteria or --plan")
    payload = {"content": goal, **fields(args, "agent provider model criteria budgets")}
    if getattr(args, "plan", None) is not None:
        payload["criteria"] = args.plan
    if getattr(args, "memory_overrides", None):
        payload["memory_overrides"] = args.memory_overrides
    if getattr(args, "past_chat_search", None):
        payload["past_chat_search"] = {"scope": args.past_chat_search}
    if mode:
        payload["mode"] = mode
    if args.read_only:
        payload["allow_writes"] = False
    task = None
    if mode == "coding":
        if args.verify is not None:
            payload["verification"] = args.verify
        if args.sandbox is not None:
            payload["sandbox"] = args.sandbox
        client.call("POST", f"conversations/{quote(thread, safe='')}/runs/validate", payload)
        task = client.call("POST", "coding/tasks", {"repository_id": args.repository})["task"]
        payload["task_id"] = task["id"]
    try:
        result = client.call("POST", f"conversations/{quote(thread, safe='')}/runs", payload)
    except Exception as exc:
        if task:
            raise ValueError(f"Run launch failed after creating task {task['id']}: {exc}") from None
        raise
    client.select(thread)
    if task:
        result["task"] = task
    return follow(client, result, args.wait)


def follow(client, result, wait):
    if not wait:
        return result
    output(result)
    return {"run": client.watch(result["run"]["id"])}


def dispatch(client, args):
    group, action = args.group, getattr(args, "action", None)
    ident = quote(getattr(args, "id", ""), safe="")
    if group == "goal":
        if action == "start":
            text = sys.stdin.read() if args.text == "-" else args.text
            return client.call("POST", "goals", {"text": text, **({"conversation_id": args.thread} if args.thread else {}),
                **fields(args, "repository_id verification criteria max_steps provider model access")})
        if action == "list":
            return client.call("GET", "goals", all=args.all)
        if action == "show":
            return client.call("GET", f"goals/{ident}")
        if action == "answer":
            return client.call("POST", f"goals/{ident}/answer", {"text": args.text, **fields(args, "access")})
        return client.call("POST", f"goals/{ident}/{action}")
    if group == "suggestions" and action == "start":
        return client.call("POST", f"suggestions/{ident}/start")
    if group == "send" or action in {"send", "start"}:
        return send(client, args, {"room": "agent_room", "code": "coding"}.get(group))
    if group in {"thread", "room"}:
        mode = "agent_room" if group == "room" else "chat"
        if action == "create":
            return client.create(args.title, mode)
        if action == "list":
            data = client.call("GET", "conversations", include_archived=args.archived)
            return {"conversations": [item for item in data["conversations"]
                                      if group != "room" or item["mode"] == mode]}
        if action == "show":
            return client.call("GET", f"conversations/{ident}")
        if action == "switch":
            return client.select(args.id)
        changes = {"title": args.title} if action == "rename" else {"archived": action == "archive"}
        return client.call("PATCH", f"conversations/{ident}", changes)
    if group == "run":
        if action == "list":
            thread = client.selected(args.thread)
            if not thread:
                raise ValueError("Select a thread or pass --thread")
            return client.call("GET", f"conversations/{quote(thread, safe='')}/runs", limit=args.limit)
        if action == "show":
            return client.call("GET", f"runs/{ident}")
        if action == "watch":
            return {"run": client.watch(args.id, args.after)}
        if action == "artifact":
            return client.call("GET", f"runs/{ident}/artifacts/{quote(args.step, safe='')}")
        if action == "outcome":
            return client.call("POST", f"runs/{ident}/outcome", {"outcome": args.outcome})
        if action == "uncertain":
            return client.call("GET", f"runs/{ident}/uncertain")
        if action == "export":
            exported = client.call("GET", f"runs/{ident}/export")
            if args.output:
                Path(args.output).write_text(json.dumps(exported, indent=2), encoding="utf-8")
                return {"exported": args.output, "runs": len(exported["lineage"])}
            return exported
        if action == "resolve":
            return client.call("POST", f"runs/{ident}/steps/{quote(args.step, safe='')}/resolution",
                               {"outcome": args.outcome, "note": args.note})
        if action == "resume" and args.past_chat_search:
            result = client.call("POST", f"runs/{ident}/resume", {"past_chat_search": {"scope": args.past_chat_search}})
        else:
            result = client.call("POST", f"runs/{ident}/{action}")
        return follow(client, result, args.wait) if action == "resume" else result
    if group == "plan":
        goal = sys.stdin.read() if args.message == "-" else args.message
        return client.call("POST", "plan/draft", {"content": goal, **fields(args, "provider model")})
    if group == "model":
        if action == "select":
            path = f"conversations/{quote(args.thread, safe='')}/model" if args.thread else "models/default"
            return client.call("PUT", path, {"provider": args.provider, "model": args.model})
        return client.call("GET", "config")
    if group == "agent":
        if action == "list":
            return client.call("GET", "agents")
        path = f"agents/{quote(args.name, safe='')}"
        if action == "delete":
            return client.call("DELETE", path)
        profile = fields(args, "provider model instructions budgets")
        if args.read_only and args.allow_writes:
            raise ValueError("--read-only conflicts with --allow-writes")
        if args.allow_writes is not None:
            profile["allow_writes"] = args.allow_writes
        elif args.read_only:
            profile["allow_writes"] = False
        if args.allow_web is not None:
            profile["allow_web"] = args.allow_web
        for name in args.clear:
            profile[name] = None
        return client.call("PUT", path, profile)
    if group == "memory":
        if action == "list":
            return client.call("GET", "memories", **({"q": args.query} if args.query else {}))
        path = f"memory/documents/{args.document}"
        if action == "show":
            return client.call("GET", path)
        content = sys.stdin.read() if args.content == "-" else args.content
        return client.call("PUT", path, {"content": content})
    if group == "suggestions":
        if action == "list":
            filters = {"status": args.status} if args.status != "all" else {}
            return client.call("GET", "suggestions", limit=args.limit, **filters)
        return client.call("POST", f"suggestions/{ident}/{action}")
    if group == "skill":
        if action == "list":
            return client.call("GET", "skills", **({"status": args.status} if args.status else {}))
        if action == "show":
            return client.call("GET", f"skills/{ident}")
        if action == "create":
            return client.call("POST", "skills", fields(args, "title description instructions"))
        changes = fields(args, "title description instructions") if action == "edit" else {
            "status": {"activate": "active", "pause": "paused", "reject": "rejected"}[action]}
        if action == "activate" and args.force:
            changes["force"] = True
        return client.call("PATCH", f"skills/{ident}", changes)
    if group == "repo":
        if action == "list":
            return client.call("GET", "repositories")
        return client.call("POST", "repositories", {"path": args.path})
    if action == "list":
        return client.call("GET", "coding/tasks")
    if action == "review":
        return client.call("GET", f"coding/tasks/{ident}/review")
    if action == "reconcile":
        return client.call("GET", "coding/reconcile")
    if action == "cleanup":
        return client.call("POST", "coding/cleanup", {"days": args.days})
    if action == "discard" and not args.yes:
        raise ValueError("Discarding needs confirmation: pass --yes")
    payload = ({"decision": "accepted", "digest": args.digest} if action == "accept"
               else {"decision": "discarded", "confirm": True})
    return client.call("POST", f"coding/tasks/{ident}/decision", payload)


def _ascii_only():
    """JSON escapes keep output valid JSON on a console that cannot encode every character."""
    return (getattr(sys.stdout, "encoding", None) or "").lower().replace("-", "") not in ("utf8", "utf16", "utf32")


def _print(text):
    encoding = getattr(sys.stdout, "encoding", None) or "utf-8"
    print(text.encode(encoding, "replace").decode(encoding))  # Suite and model names may not fit a narrow console.


def run_eval(args):
    """Run an evaluation in this process; it needs no server and touches no Horizon data."""
    import asyncio

    from .evaluation import (check_suite, compare, comparison_markdown, evaluate, load_suite, markdown,
                             select_tasks)
    try:
        if args.action == "compare":
            _print(comparison_markdown(compare(*(json.loads(Path(path).read_text(encoding="utf-8"))
                                                 for path in (args.baseline, args.report)))))
            return 0
        if args.action == "memory":
            from .memoryeval import evaluate_memory, memory_markdown
            report = asyncio.run(evaluate_memory(args.target, names=args.case, repeat=args.repeat, jobs=args.jobs,
                                                 provider_timeout=args.provider_timeout))
            if args.output:
                Path(args.output).write_text(json.dumps(report, indent=2), encoding="utf-8")
            _print(memory_markdown(report))
            return 1 if report["summary"]["problems"] else 0
        if args.action == "handoff":
            from .handoffeval import evaluate_handoffs, handoff_markdown
            report = asyncio.run(evaluate_handoffs(args.target, names=args.case, repeat=args.repeat, leader=args.leader,
                                                   provider_timeout=args.provider_timeout))
            if args.output:
                Path(args.output).write_text(json.dumps(report, indent=2), encoding="utf-8")
            _print(handoff_markdown(report))
            return 1 if report["summary"]["not_graded"] else 0
        suite = select_tasks(load_suite(args.suite), args.task,
                              [tag for group in args.tag or () for tag in group])
        if args.action == "check":
            results = asyncio.run(check_suite(suite))
            for item in results:
                _print(("ok    " if item["ok"] else "FAIL  ") + item["task"] +
                       ("  (visible check already passes before any work)" if item["check_passes_at_start"] else "") +
                       "".join("\n      " + problem for problem in item["problems"]))
            return 0 if all(item["ok"] for item in results) else 1
        baseline = json.loads(Path(args.baseline).read_text(encoding="utf-8")) if args.baseline else None
        extra_skills = json.loads(Path(args.skills_file).read_text(encoding="utf-8")) if args.skills_file else []
        report = asyncio.run(evaluate(suite, args.target, repeat=args.repeat,
                                      provider_timeout=args.provider_timeout, memories=not args.no_memories, skills=not args.no_skills,
                                      extra_skills=extra_skills, jobs=args.jobs))
        if args.output:
            Path(args.output).write_text(json.dumps(report, indent=2), encoding="utf-8")
    except (ValueError, OSError) as exc:
        print(f"horizon: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130
    _print(markdown(report) + ("\n\n" + comparison_markdown(compare(baseline, report)) if baseline else ""))
    ungraded = sum(row["grading_errors"] for row in report["summary"])
    if ungraded:
        print(f"horizon: {ungraded} attempt(s) could not be graded; see grade_error in the report", file=sys.stderr)
        return 1
    return 0


def run_skills(args):
    """List skills with their last gate result, or gate one against an eval suite. No server needed."""
    import asyncio
    import os

    from .api import state_root
    from .store import Store
    store = Store(args.db or os.environ.get("HORIZON_DB") or state_root() / "dev-v1.sqlite3")
    if args.action == "list":
        for skill in store.list_skills():
            gate = json.loads(skill["gate"]) if skill.get("gate") else None
            note = f"  gate: {gate['decision']} ({gate['reason']})" if gate else ""
            _print(f"{skill['id']}  {skill['status']:<8}  {skill['title']}{note}")
        return 0
    if args.action == "test":
        from .skilltests import run_tests
        try:
            return asyncio.run(run_tests(store, args.skill, target=args.target, suite=args.suite,
                                         when_idle=args.when_idle, report=_print))
        except (ValueError, OSError) as exc:
            print(f"horizon: {exc}", file=sys.stderr)
            return 2
        except KeyboardInterrupt:
            return 130
    from .evaluation import load_suite
    from .skillgate import gate_skill
    try:
        result = asyncio.run(gate_skill(store, args.skill, load_suite(args.suite), args.target, tags=args.tags,
                                        repeat=args.repeat, jobs=args.jobs, baseline=args.baseline,
                                        min_gain=args.min_gain, max_regressions=args.max_regressions,
                                        min_extra_passes=args.min_extra_passes, max_luck=args.max_luck,
                                        provider_timeout=args.provider_timeout))
    except (ValueError, OSError) as exc:
        print(f"horizon: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130
    _print(f"{result['decision']}: {result['reason']}")
    if result["decision"] == "passed":
        _print(f"Waiting for your approval: horizon skill activate {result['skill']['id']}")
    return 0 if result["decision"] == "passed" else 1


def main(argv=None):
    for stream in (sys.stdout, sys.stderr):  # Plain messages may not fit a narrow console encoding.
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="backslashreplace")
    args = parser().parse_args(sys.argv[1:] if argv is None else argv)
    if args.group == "serve":
        from .__main__ import serve
        serve(args.port)
        return 0
    if args.group == "eval":
        return run_eval(args)
    if args.group == "skills":
        if args.url is not None:
            print("horizon: `skills` works on the local database directly and ignores --url; use --db FILE",
                  file=sys.stderr)
            return 2
        return run_skills(args)
    try:
        client = Client(args.url or os.getenv("HORIZON_URL") or "http://127.0.0.1:8787")
        with client.http:
            result = dispatch(client, args)
            output(result)
            if isinstance(result, dict) and result.get("run", {}).get("status") in {
                "incomplete", "failed", "cancelled", "interrupted"
            } and (getattr(args, "wait", False) or getattr(args, "action", None) == "watch"):
                return 1
    except (ValueError, httpx.HTTPError) as exc:
        print(f"horizon: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130
    return 0
