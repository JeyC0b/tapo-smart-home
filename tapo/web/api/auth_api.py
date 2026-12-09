"""/api/auth — admin password and sessions; /api/settings."""

from __future__ import annotations

from fastapi import APIRouter
from starlette.requests import Request
from starlette.responses import Response

from ... import auth
from ...config import config
from ...errors import bad_request, fail
from ...logger import invalidate_log_level_cache, log
from ...settings import get_all_settings, set_setting
from ...util import to_number
from ..common import AppJSON, is_admin, ok, password_set, read_obj

router = APIRouter()


def set_session_cookie(response: Response, token: str) -> None:
    response.set_cookie(auth.COOKIE_NAME, token, max_age=auth.SESSION_MAX_AGE, path="/",
                        httponly=True, samesite="lax", secure=config.cookie_secure)


def clear_session_cookie(response: Response) -> None:
    response.delete_cookie(auth.COOKIE_NAME, path="/", httponly=True, samesite="lax", secure=config.cookie_secure)


def _assert_length(password: str) -> None:
    if not password or len(password) < auth.MIN_PASSWORD_LEN:
        fail(400, "auth_password_too_short",
             f"Password must be at least {auth.MIN_PASSWORD_LEN} characters long.", min=auth.MIN_PASSWORD_LEN)


def client_ip(request: Request) -> str:
    return request.client.host if request.client else "unknown"


@router.get("/api/auth")
async def auth_state(request: Request):
    return AppJSON({"is_admin": is_admin(request), "password_set": password_set(request)})


@router.post("/api/auth")
async def auth_post(request: Request):
    body = await read_obj(request)
    password = str(body.get("password") if body.get("password") is not None else "")
    action = str(body.get("action") or "login")
    user_agent = request.headers.get("user-agent", "")

    async def signed_in(message: str | None) -> Response:
        token = await auth.create_admin_session(user_agent)
        resp = ok({"ok": True, "is_admin": True, "password_set": True})
        set_session_cookie(resp, token)
        if message:
            await log("info", "auth", message)
        return resp

    if action == "set_initial":
        if await auth.is_admin_password_set():
            fail(400, "auth_password_already_set", "Password is already set. Change it on the Settings page.")
        _assert_length(password)
        await auth.set_admin_password(password)
        return await signed_in("admin password set (initial)")

    if action == "change":
        if not is_admin(request):
            fail(401, "auth_login_required", "Login required.")
        _assert_length(password)
        await auth.set_admin_password(password)
        return await signed_in("admin password changed")

    if action == "disable":
        if not is_admin(request):
            fail(401, "auth_login_required", "Login required.")
        await auth.clear_admin_password()
        resp = ok({"ok": True, "is_admin": True, "password_set": False})
        clear_session_cookie(resp)
        await log("warn", "auth", "admin password DISABLED")
        return resp

    # Standard login
    if not await auth.is_admin_password_set():
        fail(400, "auth_password_not_set", "Password has not been set yet — create one on the Settings page.")
    ip = client_ip(request)
    lock = auth.login_lock_remaining(ip)
    if lock > 0:
        await log("warn", "auth", f"login throttled ({ip})")
        fail(429, "auth_throttled", f"Too many attempts. Try again in {lock} s.", seconds=lock)
    if not await auth.verify_admin_password(password):
        auth.record_login_failure(ip)
        await log("warn", "auth", "failed login attempt", {"ip": ip})
        fail(401, "auth_bad_password", "Incorrect password.")
    auth.clear_login_failures(ip)
    return await signed_in(None)


@router.post("/api/auth/logout")
async def logout(request: Request):
    await auth.destroy_admin_session(request.cookies.get(auth.COOKIE_NAME))
    resp = ok()
    clear_session_cookie(resp)
    return resp


# ---------------------------------------------------------------- settings

SETTINGS_KEYS = {
    "poll_interval_seconds", "rules_enabled", "offline_after_failures", "verify_actions",
    "default_username", "default_password", "log_level", "default_language",
    "task_retry_minutes", "task_revert_retry_minutes", "readings_retention_days", "history_retention_days",
}
NUMERIC = {
    "poll_interval_seconds": (30, 86_400),
    "offline_after_failures": (1, 100),
    "task_retry_minutes": (0, 10_080),
    "task_revert_retry_minutes": (0, 10_080),
    "readings_retention_days": (0, 3650),
    "history_retention_days": (0, 3650),
}


def public_settings(s: dict, admin: bool) -> dict:
    return {
        "poll_interval_seconds": s["poll_interval_seconds"],
        "rules_enabled": s["rules_enabled"],
        "offline_after_failures": s["offline_after_failures"],
        "verify_actions": s["verify_actions"],
        # The password is never exposed; the Tapo account e-mail only to the admin.
        "default_username": s["default_username"] if admin else "",
        "has_default_password": bool(s["default_password"]),
        "log_level": s["log_level"],
        "default_language": s["default_language"],
        "task_retry_minutes": s["task_retry_minutes"],
        "task_revert_retry_minutes": s["task_revert_retry_minutes"],
        "readings_retention_days": s["readings_retention_days"],
        "history_retention_days": s["history_retention_days"],
    }


@router.get("/api/settings")
async def settings_get(request: Request):
    return AppJSON(public_settings(await get_all_settings(), is_admin(request)))


@router.patch("/api/settings")
async def settings_patch(request: Request):
    body = await read_obj(request)
    updates: dict[str, str] = {}
    for k, v in body.items():
        if k not in SETTINGS_KEYS:
            continue
        if k == "default_password" and (v == "" or v is None):
            continue  # never overwrite the stored password with an empty value
        if k in NUMERIC:
            n = to_number(v)
            if n is None:
                bad_request(f"Invalid value for {k}.")
            lo, hi = NUMERIC[k]
            updates[k] = str(int(min(hi, max(lo, n)) + 0.5))
        elif isinstance(v, bool):
            updates[k] = "1" if v else "0"
        elif v is None:
            updates[k] = ""
        elif isinstance(v, float) and v.is_integer():
            updates[k] = str(int(v))
        else:
            updates[k] = str(v)
        if k == "log_level" and updates[k] not in ("debug", "info", "warn", "error"):
            bad_request("Invalid value for log_level.")
        if k == "default_language" and updates[k] not in ("en", "cs"):
            bad_request("Invalid value for default_language.")
    for k, v in updates.items():
        await set_setting(k, v)
    invalidate_log_level_cache()
    return ok()
