"""Read the two account-wide subscription windows without exposing provider output."""

import asyncio
import json
import subprocess
from datetime import datetime, timezone
from pathlib import Path

from .providers import ProviderError
from .workers import HERMES, _environment, program

WINDOWS = (300, 10080)
CLAUDE_WINDOWS = {"Current session": 300, "Current week": 10080}
CLAUDE_TIMEOUT = 20


def _reset(value):
    try:
        if type(value) in (int, float):
            stamp = datetime.fromtimestamp(value, tz=timezone.utc)
        elif isinstance(value, str):
            stamp = datetime.fromisoformat(value)
            if stamp.tzinfo is None:
                return None
        else:
            return None
        return stamp.astimezone(timezone.utc).isoformat()
    except (ValueError, OverflowError, OSError):
        return None


def _usage(windows, unavailable):
    found = {}
    for window in windows:
        if not isinstance(window, dict):
            continue
        duration, percent = window.get("duration_minutes"), window.get("used_percent")
        if type(duration) is int and duration in WINDOWS and type(percent) in (int, float) and 0 <= percent <= 100:
            found.setdefault(duration, {"duration_minutes": duration, "used_percent": percent,
                                        "resets_at": _reset(window.get("resets_at"))})
    return {"windows": [found[duration] for duration in WINDOWS if duration in found],
            "error": None if found else unavailable}


def _read_claude():
    unavailable = "Could not read usage. Check the Claude subscription login in Hermes and try again."
    executable = program(HERMES)
    if not executable:
        return _usage([], "Hermes CLI was not found on the Horizon server.")
    executable = str(Path(executable).absolute())
    try:
        result = subprocess.run([executable, "usage", "--provider", "anthropic", "--json"],
                                check=True, timeout=CLAUDE_TIMEOUT, cwd=Path.home(), env=_environment(executable),
                                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        payload = json.loads(result.stdout)
    except subprocess.TimeoutExpired:
        return _usage([], "Hermes did not respond in time. Try refreshing.")
    except (OSError, subprocess.CalledProcessError, ValueError):
        return _usage([], unavailable)
    if (not isinstance(payload, dict) or payload.get("provider") != "anthropic"
            or payload.get("unavailable_reason") or not isinstance(payload.get("windows"), list)):
        return _usage([], unavailable)
    # Hermes also reports model-specific weekly windows. Those are not the account's 7-day window.
    return _usage(({**window, "duration_minutes": CLAUDE_WINDOWS.get(window["label"])}
                   for window in payload["windows"] if isinstance(window, dict) and isinstance(window.get("label"), str)),
                  unavailable)


async def _read_codex(codex):
    unavailable = "Could not read usage. Check the Codex login on the Horizon server and try again."
    if codex is None:
        return _usage([], "Codex is not available on the Horizon server.")
    try:
        windows = await codex.usage()
    except (ProviderError, OSError, TypeError, ValueError, AttributeError):
        return _usage([], unavailable)
    return _usage(windows if isinstance(windows, list) else [], unavailable)


async def read_usage(codex):
    claude, codex_usage = await asyncio.gather(asyncio.to_thread(_read_claude), _read_codex(codex))
    return {"claude": claude, "codex": codex_usage}
