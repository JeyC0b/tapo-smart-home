"""API error contract: `{"message": "...", "code": "...", ...vars}` + HTTP status.

The browser translates `errors.<code>` through the i18n dictionary and falls
back to `message`, so failures read in the user's language. Raw device / DB /
network internals are logged server-side and never sent to the (possibly
guest) client.
"""

from __future__ import annotations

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


def invalid(field: str) -> NoReturn:
    """A value the UI does not normally send. Translated in general terms; `field` helps API users."""
    fail(400, "invalid_input", f"Invalid value: {field}.", field=field)


class DeviceCommandError(Exception):
    """A device command failed; `kind` maps to the API error code."""

    def __init__(self, message: str, kind: str = "failed"):
        super().__init__(message)
        self.kind = kind


# kind of the exception → (HTTP status, code, message)
_DEVICE_ERRORS = {
    "not_found": (404, "device_not_found", "Device not found."),
    "no_hub": (409, "device_no_hub", "Device has no hub assigned."),
    "not_verified": (502, "device_not_verified", "Device did not confirm the new state."),
    "unreachable": (502, "device_offline", "The device is offline."),
    "unsupported": (400, "device_unsupported", "The device does not support this."),
}


def describe(e: BaseException) -> str:
    """Reason of a failure for the log; a timeout has no text of its own."""
    return str(e) or type(e).__name__


async def device_error(e: BaseException, ctx: str) -> NoReturn:
    """Convert a device/DB/network failure into a clean API error. Always raises."""
    if isinstance(e, ApiError):
        raise e
    kind = str(getattr(e, "kind", "") or "")
    await log("warn" if kind in _DEVICE_ERRORS else "error", "api", f"{ctx} failed", {"err": describe(e)})
    status, code, message = _DEVICE_ERRORS.get(kind, (502, "device_command_failed", "Device command failed."))
    fail(status, code, message)
