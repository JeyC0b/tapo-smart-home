"""Single admin password, admin sessions and request authorisation rules.

Password hashes are byte-compatible with the previous Node.js implementation,
so an existing installation keeps its password and sessions:

* current format: ``scrypt$<hex>`` — scrypt(N=16384, r=8, p=1, 64 bytes) of
  the password with the stored hex salt *string* as salt;
* legacy format: bare hex SHA-256 of ``salt + ':' + password`` — still
  accepted and transparently upgraded to scrypt on the next login.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import hashlib
import hmac
import math
import re
import secrets
import time

from . import db
from .logger import log
from .settings import get_setting, set_setting
from .util import now

COOKIE_NAME = "tapo_admin"
SESSION_TTL_DAYS = 30
SESSION_MAX_AGE = SESSION_TTL_DAYS * 24 * 3600
MIN_PASSWORD_LEN = 8

_SCRYPT_PREFIX = "scrypt$"
_SCRYPT_KEYLEN = 64


def _scrypt(plain: str, salt: str) -> bytes:
    return hashlib.scrypt(
        plain.encode("utf-8"), salt=salt.encode("utf-8"), n=16384, r=8, p=1, dklen=_SCRYPT_KEYLEN,
        maxmem=64 * 1024 * 1024,
    )


def _scrypt_hash(plain: str, salt: str) -> str:
    return _SCRYPT_PREFIX + _scrypt(plain, salt).hex()


async def is_admin_password_set() -> bool:
    return bool(await get_setting("admin_password_hash", ""))


async def _store(salt: str, hashed: str) -> None:
    """Both with one statement: of two changes at the same moment one has to win as a whole."""
    await db.execute("INSERT INTO app_settings (k, v) VALUES ('admin_password_salt', %s), ('admin_password_hash', %s)"
                     " ON DUPLICATE KEY UPDATE v = VALUES(v)", (salt, hashed))


async def set_admin_password(plain: str) -> None:
    if not plain or len(plain) < MIN_PASSWORD_LEN:
        raise ValueError(f"Password must be at least {MIN_PASSWORD_LEN} characters long.")
    salt = secrets.token_hex(16)
    hashed = await asyncio.to_thread(_scrypt_hash, plain, salt)
    await _store(salt, hashed)
    # The password changed — every existing session is invalid now.
    await db.execute("DELETE FROM app_admin_sessions")


async def clear_admin_password() -> None:
    await _store("", "")
    await db.execute("DELETE FROM app_admin_sessions")


async def verify_admin_password(plain: str) -> bool:
    salt = await get_setting("admin_password_salt", "")
    stored = await get_setting("admin_password_hash", "")
    if not salt or not stored:
        return False
    try:
        if stored.startswith(_SCRYPT_PREFIX):
            expected = bytes.fromhex(stored[len(_SCRYPT_PREFIX):])
            # scrypt is slow on purpose: not on the event loop, which also runs the timers and rules.
            return hmac.compare_digest(await asyncio.to_thread(_scrypt, plain, salt), expected)
        legacy = hashlib.sha256(f"{salt}:{plain}".encode()).digest()
        if not hmac.compare_digest(legacy, bytes.fromhex(stored)):
            return False
        try:  # upgrade the legacy hash
            await set_setting("admin_password_hash", _scrypt_hash(plain, salt))
        except Exception:  # noqa: BLE001
            pass
        return True
    except ValueError:
        return False


async def create_admin_session(user_agent: str | None) -> str:
    token = secrets.token_hex(32)
    expires = dt.datetime.now().replace(microsecond=0) + dt.timedelta(days=SESSION_TTL_DAYS)
    await db.execute(
        "INSERT INTO app_admin_sessions (token, expires_at, user_agent) VALUES (%s, %s, %s)",
        (token, expires, (user_agent or "")[:250]),
    )
    await log("info", "auth", "admin session created")
    return token


async def destroy_admin_session(token: str | None) -> None:
    if token:
        await db.execute("DELETE FROM app_admin_sessions WHERE token = %s", (token,))


async def is_valid_session(token: str | None) -> bool:
    if not token or len(token) > 64:
        return False
    row = await db.q1(
        """SELECT last_seen_at IS NULL OR last_seen_at < %s AS stale
             FROM app_admin_sessions WHERE token = %s AND expires_at > NOW() LIMIT 1""", (now() - dt.timedelta(hours=1), token)
    )
    if not row:
        return False
    if row["stale"]:  # not on every request: each one would be a committed write
        try:
            await db.execute("UPDATE app_admin_sessions SET last_seen_at = NOW() WHERE token = %s", (token,))
        except Exception:  # noqa: BLE001
            pass
    return True


async def purge_expired_sessions() -> int:
    n, _ = await db.execute("DELETE FROM app_admin_sessions WHERE expires_at <= NOW()")
    return n


# ---------------------------------------------------------------- RBAC

# Reads that expose the installation's configuration (hub IPs, the Tapo account
# e-mail, rules, timers, widget definitions). GET is otherwise open because the
# dashboard must work for guests.
_ADMIN_ONLY_READS = [
    re.compile(r"^/api/hubs(/|$)"),
    re.compile(r"^/api/devices(/|$)"),      # what uses a device; guests only send commands
    re.compile(r"^/api/rules(/|$)"),
    re.compile(r"^/api/dependencies(/|$)"),
    re.compile(r"^/api/timers(/|$)"),
    re.compile(r"^/api/discover(/|$)"),
    re.compile(r"^/api/groups$"),           # the group LIST; /api/groups/:id/* stays guest-usable
    re.compile(r"^/api/widgets$"),          # the widget LIST; /api/widgets/:id/value stays public
]

_ADMIN_ONLY_PAGES = re.compile(r"^/(settings|devices|rules|widgets|logs|timers|groups)(/|$)")

_GUEST_CONTROL = [
    re.compile(r"^/api/devices/\d+/state$"),
    re.compile(r"^/api/devices/\d+/light$"),
    re.compile(r"^/api/devices/\d+/fan$"),
    re.compile(r"^/api/devices/\d+/countdown$"),
    re.compile(r"^/api/groups/\d+/toggle$"),
    re.compile(r"^/api/groups/\d+/light$"),
    re.compile(r"^/api/groups/\d+/countdown$"),
]

GUEST_DEVICE_PATH = re.compile(r"^/api/devices/(\d+)/")


def is_admin_only_read(path: str) -> bool:
    # /api/settings GET stays readable for guests; it redacts the account itself.
    return any(r.search(path) for r in _ADMIN_ONLY_READS)


def is_admin_only_page(path: str) -> bool:
    return bool(_ADMIN_ONLY_PAGES.search(path))


def mutation_role(path: str, method: str) -> str:
    """'always' | 'guest-ok' | 'admin-only' for an API request."""
    m = method.upper()
    if m in ("GET", "HEAD", "OPTIONS"):
        return "always"
    if path in ("/api/auth", "/api/auth/logout"):
        return "always"
    if any(r.search(path) for r in _GUEST_CONTROL):
        return "guest-ok"
    return "admin-only"


# ---------------------------------------------------------------- login throttle

_WINDOW = 15 * 60
_MAX_ATTEMPTS = 10
_LOCK = 15 * 60
_attempts: dict[str, dict[str, float]] = {}


def login_lock_remaining(ip: str) -> int:
    e = _attempts.get(ip)
    if not e:
        return 0
    now = time.time()
    return math.ceil(e["locked_until"] - now) if e["locked_until"] > now else 0


def record_login_failure(ip: str) -> None:
    now = time.time()
    for k in [k for k, v in _attempts.items() if now - v["first"] > _WINDOW and v["locked_until"] <= now]:
        _attempts.pop(k, None)
    e = _attempts.get(ip)
    if not e or now - e["first"] > _WINDOW:
        e = {"count": 0, "first": now, "locked_until": 0}
    e["count"] += 1
    if e["count"] >= _MAX_ATTEMPTS:
        e["locked_until"] = now + _LOCK
    _attempts[ip] = e


def clear_login_failures(ip: str) -> None:
    _attempts.pop(ip, None)
