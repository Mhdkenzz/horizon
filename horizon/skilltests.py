"""Tests new skills on their own while Horizon is idle, then leaves the ones that help for the owner to approve.

A test runs in a separate ``horizon skills test`` process, so eval runs cannot slow or crash the server. It
waits between runs while the owner is using Horizon, and finished tasks are kept beside the database, so a
restart loses at most the task that was running.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import signal
import sys
import tempfile
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .common import switched_on, utc_stamp
from .providers import ProviderError, ProviderRegistry
from .store import skill_hash
from .tools import trusted_executable

log = logging.getLogger(__name__)

REPEAT = 3
# Easy enough for a small model to gain on, and hard enough for a strong one. A suite this version lacks is skipped.
DEFAULT_SUITES = ("core", "hard")
POLL_SECONDS = 60
IDLE_MINUTES = 10  # no run for this long before a test starts or goes on
SETTLE_MINUTES = 10  # a new draft may still be rewritten by the model or edited by the owner
RETRY_HOURS = 6  # after a failed test process or an outage; doubles after each further outage
MAX_OUTAGE_TRIES = 6
CACHE_DAYS = 30
STOP_SECONDS = 10
HOLD_CHECK_SECONDS = 15
# A run already going can still add a few percent, so the default leaves room below 80%.
MAX_USAGE = 75
USAGE_CHECK_SECONDS = 300
USAGE_READ_TRIES = 3
USAGE_RETRY_SECONDS = 30
USAGE_WAIT_HOURS = 6  # outlasts the 5-hour window; a full weekly one ends the test instead, to be tried again later


class DefaultModelChanged(Exception):
    """The owner picked another default model while an automatic test was going."""


def max_usage() -> float:
    """The Codex usage percentage at which tests wait. 100 turns the limit off."""
    raw = os.environ.get("HORIZON_SKILL_TEST_MAX_USAGE", "").strip()
    try:
        value = float(raw or MAX_USAGE)
    except ValueError:
        value = 0
    if not 0 < value <= 100:
        raise ValueError("HORIZON_SKILL_TEST_MAX_USAGE must be a number above 0 and at most 100")
    return value


async def wait_for_usage(read_usage: Any, limit: float, report=print) -> None:
    """Hold while any Codex usage window is at the limit. Usage that cannot be read is an error, never 0%."""
    failures, reported, waited = 0, False, 0
    while True:
        try:
            used = max(window["used_percent"] for window in await read_usage())
        except ProviderError as exc:
            failures += 1
            if failures >= USAGE_READ_TRIES:
                raise ValueError(f"Could not read Codex usage: {exc}") from exc
            await asyncio.sleep(USAGE_RETRY_SECONDS)
            continue
        failures = 0
        if used < limit:
            return
        if not reported:
            report(f"Codex usage is at {used:g}%; waiting until it is below {limit:g}%.")
            reported = True
        if waited >= USAGE_WAIT_HOURS * 3600:
            raise ValueError(f"Codex usage stayed at or above {limit:g}% for {USAGE_WAIT_HOURS} hours")
        await asyncio.sleep(USAGE_CHECK_SECONDS)
        waited += USAGE_CHECK_SECONDS


def _cutoff(**ago) -> str:
    return utc_stamp(datetime.now(timezone.utc) - timedelta(**ago))


def user_active(store: Any) -> bool:
    """Whether Horizon is running something for the owner, or was within the last few minutes."""
    with store._connection() as conn:
        return conn.execute("SELECT 1 FROM runs WHERE status = 'running' OR updated_at > ? LIMIT 1",
                            (_cutoff(minutes=IDLE_MINUTES),)).fetchone() is not None


def default_target(store: Any) -> str | None:
    """HORIZON_SKILL_TEST_TARGET, else the model picked as Horizon's default, else the provider's own default."""
    chosen = os.environ.get("HORIZON_SKILL_TEST_TARGET", "").strip()
    if chosen:
        return chosen
    try:
        picked = store.preferred_model()
        if not (picked.get("provider") and picked.get("model")):
            profile = ProviderRegistry().get_profile()
            picked = {"provider": profile.get("id"), "model": profile.get("model")}
    except Exception:
        log.warning("Could not read the default model for skill tests", exc_info=True)
        return None
    return f"{picked['provider']}:{picked['model']}" if picked.get("provider") and picked.get("model") else None


def load_suites(names: str | None = None) -> dict[str, Any]:
    """One suite from a comma-separated list of built-in names or JSON files (default: DEFAULT_SUITES)."""
    from .evaluation import BUILTIN_SUITES, load_suite
    chosen = [name.strip() for name in (names or "").split(",") if name.strip()] \
        or [name for name in DEFAULT_SUITES if name in BUILTIN_SUITES]
    suites = [load_suite(name) for name in chosen]
    if len(suites) == 1:
        return suites[0]
    return {"name": "+".join(str(suite.get("name", "custom")) for suite in suites),
            "tasks": [task for suite in suites for task in suite["tasks"]]}


def configuration(store: Any, target: str | None = None, suite: str | None = None) -> tuple[dict[str, Any], str, str]:
    """(suite, target, key) of an automatic test. The key changes with the tasks, the model or the repeats."""
    from .evaluation import parse_target, validate_suite
    from .skillgate import suite_key
    target = target or default_target(store)
    if not target:
        raise ValueError("No model to test with; pick a default model or set HORIZON_SKILL_TEST_TARGET")
    target = ":".join(parse_target(target))
    tasks = validate_suite(load_suites(suite or os.environ.get("HORIZON_SKILL_TEST_SUITE")))
    return tasks, target, suite_key(tasks, target, REPEAT)


def pending(store: Any, key: str, *, settled: bool = True) -> list[dict[str, Any]]:
    """Drafts with no usable result for their current text, oldest first."""
    found = []
    for skill in reversed(store.list_skills(status="draft")):
        if settled and (skill["updated_at"] or "") > _cutoff(minutes=SETTLE_MINUTES):
            continue
        try:
            gate = json.loads(skill.get("gate") or "null")
        except ValueError:
            gate = None
        if not isinstance(gate, dict) or gate.get("skill_hash") != skill_hash(skill):
            found.append(skill)
        elif gate.get("decision") == "inconclusive":
            # Other tasks or another model may settle it; the same ones only after an outage.
            tries = gate.get("tries") or 1
            outage = gate.get("cause") == "infra" and tries < MAX_OUTAGE_TRIES \
                and skill["updated_at"] < _cutoff(hours=RETRY_HOURS * 2 ** (tries - 1))
            if gate.get("test_key") != key or outage:
                found.append(skill)
    return found


def cache_directory(store: Any) -> Path:
    return Path(store.path).resolve().parent / "skill-tests"


@contextmanager
def _one_at_a_time(directory: Path):
    try:
        import fcntl
    except ImportError:
        yield
        return
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / "lock").open("a") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError("Another skill test is already running") from None
        yield


def _prune(directory: Path) -> None:
    oldest = time.time() - CACHE_DAYS * 86_400
    for path in [*directory.glob("*.json"), *directory.glob("*.tmp")]:
        try:
            if path.stat().st_mtime < oldest:
                path.unlink()
        except OSError:
            pass


async def run_tests(store: Any, skills=(), *, target=None, suite=None, when_idle=False, report=print) -> int:
    """Test these skills, or every untested draft. Returns 0 once each has a result, 1 if one could not run."""
    from .skillgate import gate_skill
    following = default_target(store) if when_idle and not target else None
    tasks, target, key = configuration(store, target, suite)
    directory = cache_directory(store)
    limit = max_usage()
    codex = ProviderRegistry().codex if target.startswith("codex:") and limit < 100 else None

    async def idle():
        while when_idle and await asyncio.to_thread(user_active, store):
            await asyncio.sleep(HOLD_CHECK_SECONDS)

    async def same_model():
        now = await asyncio.to_thread(default_target, store) if following else None
        if now and now != following:  # None: it could not be read just now
            raise DefaultModelChanged

    async def read_usage():
        await same_model()  # a wait for Codex ends once the owner picks another model
        return await codex.usage()

    async def ready():
        await idle()
        while codex:
            await wait_for_usage(read_usage, limit, report)
            if not when_idle or not await asyncio.to_thread(user_active, store):
                break
            await idle()  # The owner came back during the wait and may have used Codex, so its usage is read again.
        await same_model()

    # A plain kill skips cleanup and leaves temporary repositories behind; unwind as Ctrl+C does.
    try:
        asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, signal.raise_signal, signal.SIGINT)
    except (NotImplementedError, RuntimeError, ValueError):
        pass
    failed = 0
    with _one_at_a_time(directory):
        _prune(directory)
        chosen = list(skills) or [skill["id"] for skill in pending(store, key, settled=False)]
        if not chosen:
            report("No untested skills.")
        for ident in chosen:
            try:
                result = await gate_skill(store, ident, tasks, target, tags=None, repeat=REPEAT, jobs=1,
                                          cache_dir=directory, ready=ready)
            except DefaultModelChanged:  # the server's next check starts it again with the new model
                report("The default model changed, so the test stopped. It will start again with the new one.")
                return failed
            except ValueError as exc:  # edited, approved or removed meanwhile
                report(f"{ident}: not tested: {exc}")
                failed = 1
                continue
            report(f"{result['skill']['title']}: {result['decision']}: {result['reason'].removeprefix('inconclusive: ')}")
            if result["decision"] == "passed":
                report(f"  Waiting for your approval: horizon skill activate {result['skill']['id']}")
    return failed


class SkillTester:
    """The server's background worker: one test at a time, only while the owner is not using Horizon."""

    def __init__(self, store: Any, database: str | Path):
        self.store, self.database = store, str(database)
        self.testing: str | None = None
        self.held: dict[tuple[str, str], float] = {}  # tests whose process failed, and when to try again

    def enabled(self) -> bool:
        return switched_on("HORIZON_SKILL_TESTS") and self.database != ":memory:" and trusted_executable("bwrap") is not None

    async def run(self) -> None:
        while True:
            try:
                await self.scan_once()
            except Exception as exc:
                log.warning("Skill test check failed (%s). It will try again.", type(exc).__name__)
            await asyncio.sleep(POLL_SECONDS)

    def _next(self) -> str | None:
        """The id of the next skill to test, or None. Blocking."""
        if not self.store.list_skills(status="draft") or user_active(self.store) or not default_target(self.store):
            return None
        key = configuration(self.store)[2]
        now = time.monotonic()
        return next((skill["id"] for skill in pending(self.store, key)
                     if self.held.get((skill["id"], skill_hash(skill)), 0) < now), None)

    async def scan_once(self) -> None:
        ident = await asyncio.to_thread(self._next)
        if not ident:
            return
        before = await asyncio.to_thread(self.store.get_skill, ident)
        self.testing = ident
        try:
            code, output = await self._test(ident)
        finally:
            self.testing = None
        if code and before:  # A draft edited meanwhile is another one and need not wait.
            self.held[(ident, skill_hash(before))] = time.monotonic() + RETRY_HOURS * 3600
            log.warning("Skill test for %s stopped with code %s: %s", ident, code, output[-500:])

    async def _test(self, ident: str) -> tuple[int, str]:
        # Into a file: a program that the test left running would keep a pipe open, and the wait would never end.
        with tempfile.TemporaryFile() as output:
            process = await asyncio.create_subprocess_exec(
                sys.executable, "-m", "horizon", "skills", "test", ident, "--when-idle", "--db", self.database,
                stdin=asyncio.subprocess.DEVNULL, stdout=output, stderr=asyncio.subprocess.STDOUT, start_new_session=True)
            try:
                code = await process.wait()
            except asyncio.CancelledError:
                await self._stop(process)
                raise
            try:
                os.killpg(process.pid, signal.SIGKILL)  # Whatever is left of the test.
            except (ProcessLookupError, PermissionError):
                pass
            output.seek(0)
            return code, output.read().decode("utf-8", "replace").strip()

    @staticmethod
    async def _stop(process) -> None:
        if process.returncode is not None:
            return
        process.terminate()
        try:
            await asyncio.wait_for(process.wait(), STOP_SECONDS)
        except (TimeoutError, asyncio.CancelledError):
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
