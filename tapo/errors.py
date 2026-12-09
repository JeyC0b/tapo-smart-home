"""API error contract: `{"message": "...", "code": "...", ...vars}` + HTTP status.

The browser translates `errors.<code>` through the i18n dictionary and falls
back to `message`, so failures read in the user's language. Raw device / DB /
network internals are logged server-side and never sent to the (possibly
guest) client.
"""

from __future__ import annotations

import re
from typing import Any, NoReturn

from .logger import log


class ApiError(Exception):
    def __init__(self, status: int, code: str | None, message: str, **extra: Any):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.extra = extra

    def body(self) -> dict[str, Any]:
        out: dict[str, Any] = {**self.extra, "message": self.message}
        if self.code:
            out["code"] = self.code
        return out


def fail(status: int, code: str, message: str, **extra: Any) -> NoReturn:
    raise ApiError(status, code, message, **extra)


def bad_request(message: str, status: int = 400) -> NoReturn:
    """A specific, already human-readable validation message (shown as is)."""
    raise ApiError(status, None, message)


class DeviceCommandError(Exception):
    """A device command failed; `kind` maps to the API error code."""

    def __init__(self, message: str, kind: str = "failed"):
        super().__init__(message)
        self.kind = kind


async def device_error(e: BaseException, ctx: str) -> NoReturn:
    """Convert a device/DB/network failure into a clean API error. Always raises."""
    msg = str(e)
    kind = getattr(e, "kind", None)
    if kind == "not_found" or re.search(r"not found", msg, re.I):
        fail(404, "device_not_found", "Device not found.")
    if kind == "no_hub" or re.search(r"no hub", msg, re.I):
        fail(409, "device_no_hub", "Device has no hub assigned.")
    if kind == "not_verified" or re.search(r"verif", msg, re.I):
        fail(502, "device_not_verified", "Device did not confirm the new state.")
    await log("error", "api", f"{ctx} failed", {"err": msg})
    fail(502, "device_command_failed", "Device command failed.")
