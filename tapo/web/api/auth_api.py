"""/api/auth — admin password and sessions; /api/settings."""

from __future__ import annotations

import asyncio

from fastapi import APIRouter
from kasa.exceptions import AuthenticationError
from starlette.requests import Request
from starlette.responses import Response

from ... import auth, db, poller
from ...config import config
from ...errors import fail, invalid
from ...kasa_service import service as kasa
from ...logger import invalidate_log_level_cache, log
from ...settings import LANGUAGES, LOG_LEVELS, get_all_settings, get_setting, set_setting
from ...util import clamp, to_number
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
    # Counted before the slow check: requests sent at the same moment must not all slip through.
    auth.record_login_failure(ip)
    if not await auth.verify_admin_password(password):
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

NUMERIC = {  # key: (minimum, maximum)
    "poll_interval_seconds": (30, 86_400),
    "offline_after_failures": (1, 100),
    "task_retry_minutes": (0, 10_080),
    "task_revert_retry_minutes": (0, 10_080),
    "readings_retention_days": (0, 3650),
    "history_retention_days": (0, 3650),
    "log_retention_days": (0, 3650),
    "task_runs_retention_days": (0, 3650),
}
FLAGS = ("rules_enabled", "verify_actions")
CHOICES = {"log_level": LOG_LEVELS, "default_language": LANGUAGES}
TEXTS = {"default_username": 128, "default_password": 255}


def public_settings(s: dict, admin: bool) -> dict:
    out = {k: s[k] for k in (*NUMERIC, *FLAGS, *CHOICES)}
    # The password is never exposed; the Tapo account e-mail only to the admin.
    out["default_username"] = s["default_username"] if admin else ""
    out["has_default_password"] = bool(s["default_password"])
    return out


@router.get("/api/settings")
async def settings_get(request: Request):
    return AppJSON(public_settings(await get_all_settings(), is_admin(request)))


@router.patch("/api/settings")
async def settings_patch(request: Request):
    """Saves the given keys and returns all settings as stored (numbers are limited to their range)."""
    body = await read_obj(request)
    updates: dict[str, str] = {}
    for k, v in body.items():
        if k in NUMERIC:
            n = to_number(v)
            if n is None:
                invalid(k)
            updates[k] = str(int(clamp(n, *NUMERIC[k]) + 0.5))
        elif k in FLAGS:
            updates[k] = "1" if v else "0"
        elif k in CHOICES:
            if v not in CHOICES[k]:
                invalid(k)
            updates[k] = v
        elif k == "default_username":
            updates[k] = str(v or "").strip()[:TEXTS[k]]
        elif k == "default_password" and v:  # never overwrite the stored password with an empty value
            updates[k] = str(v)[:TEXTS[k]]
    hubs, others = [], []
    if "default_password" in updates:
        login = tuple([updates[k] if k in updates else await get_setting(k) for k in TEXTS])
        hubs, others = await _taking_over(login)
    for k, v in updates.items():
        await set_setting(k, v)
    invalidate_log_level_cache()
    for h in hubs:
        await db.execute("UPDATE app_hubs SET username = %s, password = %s, last_polled_at = NULL WHERE id = %s", (*login, h["id"]))
        poller.forget_hub(h["id"])
    return AppJSON({**public_settings(await get_all_settings(), True), "hubs_updated": len(hubs), "hubs_left": [h["name"] for h in others]})


async def _taking_over(login: tuple[str, str]) -> tuple[list[dict], list[dict]]:
    """(connections that get the new login, connections of the same account that keep theirs for now).

    Every hub keeps its own copy of the login. After the password of the Tapo account was changed, those that use the
    same account follow. It is tried first: with a typing error, or while the devices still know the old password, they
    would all go offline. (Another e-mail is another account, meant for new devices: existing connections keep theirs.)

    Compared with what they have: some may have refused it, or not have answered, when it was saved for the first time.
    """
    if not all(login):
        return [], []
    hubs = [h for h in await db.q("SELECT id, name, ip, enabled, password FROM app_hubs WHERE username = %s ORDER BY name", (login[0],))
            if h.pop("password") != login[1]]

    async def accepts(h: dict) -> bool | None:
        if not h["enabled"]:
            return None  # not asked: it follows the others
        try:
            async with asyncio.timeout(20):
                await kasa.status(h["ip"], *login)
            return True
        except AuthenticationError:
            return False
        except Exception:  # noqa: BLE001 - it does not answer at the moment
            return None

    answers = await asyncio.gather(*(accepts(h) for h in hubs))
    if False in answers and True not in answers:
        fail(400, "hub_auth_failed", "The device refused the Tapo e-mail or password.")
    follow = [a or (a is None and True in answers) for a in answers]
    return [h for h, yes in zip(hubs, follow, strict=True) if yes], [h for h, yes in zip(hubs, follow, strict=True) if not yes]
