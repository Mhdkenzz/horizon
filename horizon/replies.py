"""How the server answers what the page asks for often."""

from __future__ import annotations

import hashlib
import json
from typing import Any

from fastapi import Request
from fastapi.responses import Response


def json_reply(data: Any, request: Request | None = None) -> Response:
    """Plain data as JSON. FastAPI would first copy it value by value, which takes longer than reading it.
    With ``request`` the answer is empty (304) when the page already has exactly this."""
    body = json.dumps(data, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()
    headers = {}
    if request is not None:
        headers["ETag"] = tag = f'"{hashlib.blake2b(body, digest_size=16).hexdigest()}"'
        if request.headers.get("if-none-match") == tag:
            return Response(status_code=304, headers=headers)
    return Response(body, media_type="application/json", headers=headers)
