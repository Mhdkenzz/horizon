"""Small helpers that several parts of Horizon share. Imports nothing from the package."""

from __future__ import annotations

import json
import os
import re
from collections.abc import Mapping
from datetime import datetime
from typing import Any

# After "Incomplete" at the start of a report: it says that nothing is left. That is a count, as in "Incomplete, skipped or
# failed checks: 0", or the whole report is "Incomplete: none", because what follows such a line can be more unfinished work.
_NOTHING = r"[\s*_]*+(?:0|zero|none|nothing)\b[ \t*_]*+"
NOTHING_OPEN = (r"(?![\s*_]*(?::" + _NOTHING + r"\.?[\s*_]*+\Z"
                r"|,(?:[ ,&/]|(?:and|or|skipped|failed|failing|missing|pending|blocked|unverified|open|remaining)\b)+"
                r"(?:(?:checks?|tests?|criteria|items?|tasks?|steps?|parts?)\b)?[*_]*:" + _NOTHING +
                r"(?:[.;)](?!\d)|,(?!\s*(?:but|however|though)\b)|[\r\n]|\Z)))")

# Opens the message with the checklist and receipts, which changes on almost every step. The rest stays the same.
STATUS_HEADING = "Current user turn is the highest-priority task context"
RECEIPT = '{"step_id"'  # Opens the line of each receipt, so that a new one can be told apart from those already sent.
CHECK_REFERENCE = "Prior repository check reference"


def is_status(text: str) -> bool:
    """Whether a message is Horizon's live status. It has to open it: other agents' text can quote the heading."""
    return text.lstrip("\n").startswith(STATUS_HEADING)


def switched_on(name: str, *, default: bool = True, env: Mapping[str, str] | None = None) -> bool:
    """An on/off setting from the environment. A value that is neither on nor off leaves the default."""
    value = str((os.environ if env is None else env).get(name, "")).strip().lower()
    return value not in {"0", "false", "no", "off"} if default else value in {"1", "true", "yes", "on"}


def first_json(text: Any, opening: str) -> Any:
    """The first JSON object (``opening`` is "{") or array ("[") in a model's reply, or None."""
    if not isinstance(text, str):
        return None
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.S)
    decoder = json.JSONDecoder()
    for match in re.finditer(re.escape(opening), text):
        try:
            return decoder.raw_decode(text, match.start())[0]
        except ValueError:
            continue
    return None


def utc_stamp(moment: datetime, timespec: str = "milliseconds") -> str:
    """A UTC time as the database keeps it, ending in Z."""
    return moment.isoformat(timespec=timespec).replace("+00:00", "Z")
