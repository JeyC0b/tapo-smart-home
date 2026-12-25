"""Helpers shared by the API routers and pages."""

from __future__ import annotations

import json
from typing import Any

from starlette.requests import Request
from starlette.responses import JSONResponse

from ..errors import bad_request, invalid
from ..util import dumps, to_number

MAX_ID = 2**31 - 1
MAX_BODY = 1_000_000  # bytes, far more than the pages ever send: anybody in the network may send a request


class AppJSON(JSONResponse):
    """JSON with the app's encoder (local ISO datetimes, TIME as HH:MM:SS, UTF-8)."""

    def render(self, content: Any) -> bytes:
        return dumps(content).encode("utf-8")


def ok(content: Any = None, status: int = 200) -> AppJSON:
    return AppJSON({"ok": True} if content is None else content, status_code=status)


async def read_json(request: Request, default: Any = None) -> Any:
    """Request body as JSON; `default` ({} unless given) when it is missing or invalid."""
    raw = bytearray()
    async for part in request.stream():
        raw += part
        if len(raw) > MAX_BODY:
            bad_request("The request is too large.", status=413)
    try:
        text = raw.decode("utf-8-sig", "replace")
        body = json.loads(text)
        if "\\ud" in text.lower():  # may be half of an emoji that was cut off: that is no text, and cannot be stored
            body = json.loads(dumps(body).encode("utf-8", "ignore"))
        return body
    except (ValueError, RecursionError):
        return {} if default is None else default


async def read_obj(request: Request) -> dict[str, Any]:
    b = await read_json(request)
    return b if isinstance(b, dict) else {}


def is_admin(request: Request) -> bool:
    return bool(getattr(request.state, "is_admin", False))


def password_set(request: Request) -> bool:
    return bool(getattr(request.state, "password_set", False))


def path_id(raw: Any) -> int:
    n = to_number(raw)
    if n is None or n != int(n) or not 0 < n <= MAX_ID:
        invalid("id")
    return int(n)


def text_or_none(v: Any, limit: int) -> str | None:
    """Trimmed text cut to the length of its column; empty or not a text → None."""
    if isinstance(v, bool) or not isinstance(v, (str, int, float)):
        return None
    return str(v).strip()[:limit] or None


def is_number(v: Any) -> bool:
    """`typeof v === 'number'` for JSON values (bool is not a number)."""
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def query_int(request: Request, name: str, default: int) -> int:
    n = to_number(request.query_params.get(name))
    return default if n is None else int(max(-MAX_ID, min(MAX_ID, n)))
