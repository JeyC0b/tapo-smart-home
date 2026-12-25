"""Polling hubs into `app_devices` / `app_readings`, and the device command paths.

Offline handling is *sticky*: a failed poll increments `fail_count` and the
devices only flip to `online = 0` after `offline_after_failures` consecutive
failures. A hub child that the hub itself reports as offline, or no longer
reports at all (unpaired), is treated the same way, without overwriting its last
known values: rules must never decide on a frozen temperature.

Hub failures are logged on state changes only (first failure, marked
offline, still offline every 6 h, recovered) instead of on every poll.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import time
from dataclasses import dataclass
from typing import Any

from . import db, layout
from .errors import DeviceCommandError
from .kasa_service import DeviceUnreachable, service
from .logger import log, log_throttled
from .settings import get_number, get_setting
from .util import dumps, name_of, now, parse_json

REMINDER_EVERY = 6 * 3600
MAX_FAIL_COUNT = 30_000  # app_devices.fail_count is a SMALLINT and a dead sensor may stay paired for months


@dataclass
class _HubHealth:
    streak: int = 0                 # consecutive failed polls
    since: float = 0.0              # wall-clock time of the first failure of the streak
    reminded_at: float = 0.0
    marked_offline: bool = False


_health: dict[int, _HubHealth] = {}
_unavailable_children: set[str] = set()
_commanded_at: dict[int, float] = {}  # device row → monotonic time of its last successful command
_ends: dict[int, tuple[dt.datetime, dt.datetime | None]] = {}  # device row → last_command_at as the end of a window has set it, and before
_placing = asyncio.Lock()             # hubs are read in parallel; new devices must not get the same free place
_rechecks: set[int] = set()           # hubs that will be read again shortly
RECHECK_SECS = 20


def hub_fail_streak(hub_id: int) -> int:
    h = _health.get(hub_id)
    return h.streak if h else 0


def forget_hub(hub_id: int) -> None:
    _health.pop(hub_id, None)


async def _offline_after() -> int:
    return max(1, int(await get_number("offline_after_failures", 3)))


async def poll_all() -> dict[str, Any]:
    """Poll every enabled hub now → {"hubs": count, "failed": [names of the hubs that did not answer]}."""
    t0 = time.monotonic()
    hubs = await db.q("SELECT * FROM app_hubs WHERE enabled = 1 ORDER BY name")
    offline_after = await _offline_after()
    await log("debug", "poll", f"pollAll start ({len(hubs)} hubs)")
    answered = await asyncio.gather(*(_poll_hub_safe(h, offline_after) for h in hubs))
    await log("debug", "poll", f"pollAll done in {int((time.monotonic() - t0) * 1000)} ms")
    return {"hubs": len(hubs), "failed": [h["name"] for h, good in zip(hubs, answered, strict=True) if not good]}


async def poll_one(hub_id: int) -> bool:
    """Poll one hub now. Returns True when the hub answered."""
    hub = await db.q1("SELECT * FROM app_hubs WHERE id = %s", (hub_id,))
    if not hub:
        return False
    return await _poll_hub_safe(hub, await _offline_after())


async def _poll_hub_safe(hub: dict[str, Any], offline_after: int) -> bool:
    try:
        return await _poll_hub(hub, offline_after)
    except Exception as e:  # noqa: BLE001 - one broken hub must not stop the others
        if db.error_code(e) == db.ER_NO_REFERENCED_ROW:
            await log("debug", "poll", f"hub {hub['name']} was deleted while being polled")
            return False
        await log("error", "poll", f"hub {hub['name']}", {"err": str(e) or type(e).__name__})
        return False
    finally:
        try:  # also after a manual refresh: the scheduler need not read the same hub again right away
            await db.execute("UPDATE app_hubs SET last_polled_at = NOW() WHERE id = %s", (hub["id"],))
        except Exception:  # noqa: BLE001 - the database is down, the scheduler reports that
            pass


async def _poll_hub(hub: dict[str, Any], offline_after: int) -> bool:
    t0 = time.monotonic()
    try:
        snaps = await service.status(hub["ip"], hub["username"], hub["password"])
    except Exception as e:  # noqa: BLE001
        await _hub_failed(hub, offline_after, e)
        return False

    taken_at = time.monotonic()
    # The hub may have been disabled, deleted or moved to another address while it was being read.
    current = await db.q1("SELECT ip FROM app_hubs WHERE id = %s AND enabled = 1", (hub["id"],))
    if not current or current["ip"] != hub["ip"]:
        return True
    await _hub_recovered(hub)
    await _store(hub, [s for s in snaps if s.get("device_id")], offline_after, taken_at)
    await log("debug", "poll", f"hub {hub['name']}: {len(snaps)} devices in {int((time.monotonic() - t0) * 1000)} ms")
    return True


def _describe(e: BaseException) -> str:
    if isinstance(e, DeviceUnreachable):
        return "not reachable"
    if isinstance(e, TimeoutError):
        return "timed out"
    text = str(e) or type(e).__name__
    return text[:300]


async def _hub_failed(hub: dict[str, Any], offline_after: int, e: BaseException) -> None:
    # `online` is computed from the PRE-increment fail_count + 1 and assigned first,
    # which is correct whether the server evaluates SET left-to-right or simultaneously.
    await db.execute(
        """UPDATE app_devices
              SET online = CASE WHEN fail_count + 1 >= %s THEN 0 ELSE online END,
                  fail_count = LEAST(fail_count + 1, %s)
            WHERE hub_id = %s""",
        (offline_after, MAX_FAIL_COUNT, hub["id"]),
    )
    h = _health.setdefault(hub["id"], _HubHealth())
    h.streak += 1
    now = time.time()
    label = f"HUB {hub['name']} ({hub['ip']})"
    reason = _describe(e)
    if h.streak == 1:
        h.since = now
        await log("warn", "poll", f"{label} did not answer: {reason}")
    elif h.streak >= offline_after and not h.marked_offline:
        h.marked_offline = True
        h.reminded_at = now
        await log("warn", "poll", f"{label} unreachable {h.streak}× in a row — its devices are now offline",
                  {"err": reason})
    elif h.marked_offline and now - h.reminded_at >= REMINDER_EVERY:
        h.reminded_at = now
        hours = (now - h.since) / 3600
        await log("warn", "poll", f"{label} still unreachable ({hours:.0f} h, {h.streak} failed polls)",
                  {"err": reason})
    else:
        await log("debug", "poll", f"{label} poll failed ({h.streak}×)", {"err": reason})


async def _hub_recovered(hub: dict[str, Any]) -> None:
    h = _health.pop(hub["id"], None)
    if h is None or h.streak == 0:
        return
    label = f"HUB {hub['name']} ({hub['ip']})"
    if h.marked_offline:
        minutes = (time.time() - h.since) / 60
        await log("info", "poll", f"{label} is back online after {h.streak} failed polls (~{minutes:.0f} min)")
    else:
        await log("debug", "poll", f"{label} answered again after {h.streak} failed poll(s)")


# Columns every successful read overwrites, in the order of _live_values().
_LIVE = ("hub_id", "parent_device_id", "kind", "device_type", "model", "mac", "rssi", "capabilities",
         "temperature", "humidity", "state", "brightness", "hsv", "color_temp", "fan_speed", "battery", "motion",
         "energy_w", "energy_today", "energy_month")


def _live_values(hub: dict[str, Any], d: dict[str, Any]) -> list[Any]:
    caps, hsv, motion, energy = d.get("capabilities"), d.get("hsv"), d.get("motion"), d.get("energy") or {}
    return [
        hub["id"], d.get("parent_device_id"), d.get("kind"), d.get("device_type"), d.get("model"), d.get("mac"),
        d.get("rssi"), dumps(caps) if caps else None,
        d.get("temperature"), d.get("humidity"), d.get("state"), d.get("brightness"),
        ",".join(str(x) for x in hsv) if hsv else None, d.get("color_temp"), d.get("fan_speed"), d.get("battery"),
        None if motion is None else (1 if motion else 0),
        energy.get("power_w"), energy.get("today_kwh"), energy.get("month_kwh"),
    ]


def _undoes_all(e: BaseException) -> bool:
    """An error that concerns the whole transaction and not just the row that was being written."""
    return (db.is_connection_error(e) or db.is_conflict(e)
            or db.error_code(e) in (db.ER_NO_REFERENCED_ROW, db.ER_LOCK_WAIT_TIMEOUT))


async def _store(hub: dict[str, Any], snaps: list[dict[str, Any]], offline_after: int, taken_at: float) -> None:
    """Write what a hub reported: one transaction, one UPDATE per device and one INSERT for all readings.

    Known devices are updated by id. (INSERT … ON DUPLICATE KEY would use up an AUTO_INCREMENT value
    per device and poll, which made the ids of new devices jump by millions.)
    """
    if not snaps:
        return
    seen = [s["device_id"] for s in snaps]
    marks = ",".join(["%s"] * len(seen))
    known = await db.q(
        f"""SELECT id, device_id, hub_id, tapo_alias, custom_name FROM app_devices
             WHERE hub_id = %s OR device_id IN ({marks})""",
        (hub["id"], *seen),
    )
    by_uid = {r["device_id"]: r for r in known}
    # Logged afterwards: a log line needs a connection of its own, and eight hubs that wait for one inside their
    # transactions would hold all connections of the pool for ever.
    notes: list[tuple[str, str]] = []
    bad: dict[str, tuple[str, str]] = {}

    async def write(c: db.TxConn) -> None:
        bad.clear()
        readings: list[tuple[Any, ...]] = []
        for d in snaps:
            try:
                await _store_one(c, hub, d, by_uid.get(d["device_id"]), offline_after, taken_at, readings, notes)
            except Exception as e:  # noqa: BLE001 - one bad row must not freeze the rest of the hub
                if _undoes_all(e):
                    raise
                bad[d["device_id"]] = (d.get("tapo_alias") or d["device_id"], str(e))
        for r in known:
            if r["hub_id"] == hub["id"] and r["device_id"] not in seen:
                await _count_failure(c, r["id"], offline_after)
                _note_unavailable(r["device_id"], name_of(r), f"no longer reported by HUB {hub['name']}", notes)
        if readings:
            try:
                await c.execute(
                    "INSERT INTO app_readings (device_id, temperature, humidity, state, energy_w) VALUES "
                    + ",".join(["(%s,%s,%s,%s,%s)"] * len(readings)),
                    [v for row in readings for v in row],
                )
            except Exception as e:  # noqa: BLE001 - a full disk refuses the history, the current values still count
                if _undoes_all(e):
                    raise
                bad["readings"] = (f"HUB {hub['name']}, history", str(e))

    if all(uid in by_uid for uid in seen):
        await db.tx(write)
    else:
        async with _placing:
            await db.tx(write)
    for uid, (name, err) in bad.items():
        await log_throttled(f"store:{uid}", 3600, "error", "poll", f"{name}: values not stored", {"err": err})
    for level, message in dict.fromkeys(notes):  # each once, also when the transaction had to be repeated
        await log(level, "poll", message)


def _note_unavailable(uid: str, name: str, why: str, notes: list[tuple[str, str]]) -> None:
    if uid not in _unavailable_children:
        _unavailable_children.add(uid)
        notes.append(("warn", f"{name} is offline ({why})"))


async def _count_failure(c: db.TxConn, row_id: int, offline_after: int) -> None:
    await c.execute(
        """UPDATE app_devices
              SET online = CASE WHEN fail_count + 1 >= %s THEN 0 ELSE online END,
                  fail_count = LEAST(fail_count + 1, %s)
            WHERE id = %s""",
        (offline_after, MAX_FAIL_COUNT, row_id),
    )


async def _store_one(c: db.TxConn, hub: dict[str, Any], d: dict[str, Any], row: dict[str, Any] | None, offline_after: int,
                     taken_at: float, readings: list[tuple[Any, ...]], notes: list[tuple[str, str]]) -> None:
    uid, alias = d["device_id"], d.get("tapo_alias")
    momentary = 1 if (d.get("capabilities") or {}).get("is_momentary") else 0
    available = d.get("available") is not False
    label = name_of(row) if row else (alias or uid)

    if not available:
        _note_unavailable(uid, label, f"reported by HUB {hub['name']}", notes)
        if row:  # only count the failure: the last known values stay as they are
            await _count_failure(c, row["id"], offline_after)
            await c.execute("UPDATE app_devices SET hub_id = %s, tapo_alias = COALESCE(%s, tapo_alias) WHERE id = %s",
                            (hub["id"], alias, row["id"]))
            return
    elif uid in _unavailable_children:
        _unavailable_children.discard(uid)
        notes.append(("info", f"{label} is back online (HUB {hub['name']})"))

    if row is None:
        # A new device gets a free place under the existing tiles (a hub itself has nothing to show there).
        on_home = 0 if d.get("kind") in ("hub", "unknown") else 1
        x, y = await layout.free_slot(c.q, 4, 4, below=True) if on_home else (0, 0)
        _, row_id = await c.execute(
            f"""INSERT INTO app_devices
                  (device_id, tapo_alias, is_momentary, on_home, home_x, home_y, home_width, home_height,
                   online, fail_count, last_seen_at, {', '.join(_LIVE)})
                VALUES (%s,%s,%s, %s,%s,%s,4,4, %s,%s,{'NOW()' if available else 'NULL'}, {','.join(['%s'] * len(_LIVE))})""",
            (uid, alias, momentary, on_home, x, y, 1 if available else 0, 0 if available else 1, *_live_values(hub, d)),
        )
        notes.append(("info", f"new device: {label} ({d.get('model') or d.get('kind')}, HUB {hub['name']})"))
    else:
        row_id = row["id"]
        if _commanded_at.get(row_id, 0.0) > taken_at:
            return  # switched after this snapshot was taken: its state is already out of date
        await c.execute(
            f"""UPDATE app_devices
                   SET tapo_alias = COALESCE(%s, tapo_alias), is_momentary = GREATEST(is_momentary, %s),
                       online = 1, fail_count = 0, last_seen_at = NOW(), {', '.join(f'{k} = %s' for k in _LIVE)}
                 WHERE id = %s""",
            (alias, momentary, *_live_values(hub, d), row_id),
        )
    reading = (d.get("temperature"), d.get("humidity"), d.get("state"), (d.get("energy") or {}).get("power_w"))
    if available and any(v is not None for v in reading):
        readings.append((row_id, *reading))


# ---------------------------------------------------------------- commands

async def load_device_with_hub(device_id: int) -> dict[str, Any]:
    d = await db.q1(
        """SELECT d.*, h.ip AS hub_ip, h.username AS hub_user, h.password AS hub_pass
             FROM app_devices d
             LEFT JOIN app_hubs h ON h.id = d.hub_id
            WHERE d.id = %s""",
        (device_id,),
    )
    if not d:
        raise DeviceCommandError("device not found", "not_found")
    if not d.get("hub_ip"):
        raise DeviceCommandError("device has no hub", "no_hub")
    return d


async def _commanded(device_id: int, at: dt.datetime | None, is_end: bool = False, **columns: Any) -> None:
    """Remember a successful command: the changed columns and when it was meant to happen.

    `at` is the planned time of a timer (default: now). A timer still retrying an older command
    compares it with its own planned time and gives way (tasks._still_wanted).
    `is_end`: nobody has decided that, see `last_decision`.
    """
    _commanded_at[device_id] = time.monotonic()
    at = at or now()
    if is_end:
        last = (await db.q1("SELECT last_command_at FROM app_devices WHERE id = %s", (device_id,)) or {}).get("last_command_at")
        _ends[device_id] = (max(at, last or at), last_decision(device_id, last))
    elif device_id in _ends:  # planned before that end, but carried out after it
        ended_at, before = _ends[device_id]
        _ends[device_id] = (ended_at, max(at, before or at))
    sets = [f"{k} = %s" for k in columns] + ["last_command_at = GREATEST(COALESCE(last_command_at, %s), %s)"]
    await db.execute(f"UPDATE app_devices SET {', '.join(sets)} WHERE id = %s", (*columns.values(), at, at, device_id))


def last_decision(device_id: int, last_command_at: dt.datetime | None) -> dt.datetime | None:
    """When somebody has decided about the device for the last time. Its last command may have been the end of "on for N
    minutes", or a dependency that needed it: a timer that was planned before must not give way to those."""
    ended_at, before = _ends.get(device_id, (None, None))
    return before if last_command_at == ended_at else last_command_at


def _recheck(hub_id: int) -> None:
    async def run() -> None:
        try:
            await asyncio.sleep(RECHECK_SECS)
        finally:
            _rechecks.discard(hub_id)
        await poll_one(hub_id)

    if hub_id not in _rechecks:
        _rechecks.add(hub_id)
        db.spawn(run, name=f"recheck-{hub_id}")


async def command_set_state(device_id: int, on: bool, *, at: dt.datetime | None = None, is_end: bool = False) -> None:
    """Switch a device; with `verify_actions` the new state is read back and confirmed.

    Momentary devices (Tapo S200B button …) have no stable state: no verification.
    """
    d = await load_device_with_hub(device_id)
    verify_setting = (await get_setting("verify_actions", "1")) == "1"
    momentary = bool(d.get("is_momentary"))
    verify = verify_setting and not momentary
    await log("debug", "cmd", f"commandSetState {name_of(d)} on={on} verify={verify} momentary={momentary}")

    try:
        r = await service.set_state(d["hub_ip"], d["hub_user"], d["hub_pass"], d["device_id"], on,
                                    verify=verify, allow_momentary=momentary)
    except DeviceUnreachable:
        # Not only after several failed polls: a lamp cut off at the wall while it was lit would keep
        # its group "on", and the group button would send OFF for ever. It may also have been a short
        # Wi-Fi hiccup, so look again soon.
        await db.execute("UPDATE app_devices SET online = 0 WHERE id = %s", (device_id,))
        _recheck(d["hub_id"])
        raise
    if verify and r.get("verified") is False:
        await log("error", "cmd", f"Set FAILED to verify {name_of(d)} → {'ON' if on else 'OFF'} (actual={r.get('actual')})")
        raise DeviceCommandError(f"Verification failed: device did not switch (actual={r.get('actual')})", "not_verified")

    await _commanded(device_id, at, is_end, **({} if momentary else {"state": 1 if on else 0}))
    suffix = " (verified)" if r.get("verified") else (" (momentary)" if momentary else "")
    if r.get("simulated"):
        suffix += " [simulated]"
    await log("info", "cmd", f"{name_of(d)} → {'ON' if on else 'OFF'}{suffix}")


async def command_light(device_id: int, *, brightness: int | None = None, hsv: list[int] | None = None,
                        color_temp: int | None = None, effect: str | None = None, only_lit: bool = False) -> None:
    """Set the light of a lamp and switch it on, or (`only_lit`) leave it alone when it is off by now."""
    d = await load_device_with_hub(device_id)
    try:
        r = await service.set_light(d["hub_ip"], d["hub_user"], d["hub_pass"], d["device_id"], brightness=brightness, hsv=hsv,
                                    color_temp=color_temp, effect=effect, only_lit=only_lit)
    except Exception as e:
        if getattr(e, "auto_on", False):
            await _commanded(device_id, None, state=1)
        raise
    if r.get("unlit"):
        return
    columns: dict[str, Any] = {}
    if brightness is not None:
        columns["brightness"] = brightness
    if hsv:
        # V of a colour is the brightness, and a coloured bulb reports white temperature 0.
        columns["hsv"] = ",".join(str(int(x)) for x in hsv)
        columns["brightness"] = int(hsv[2])
        if d.get("color_temp") is not None:
            columns["color_temp"] = 0
    if color_temp is not None:
        columns["color_temp"] = color_temp
    caps, applied = parse_json(d.get("capabilities"), None), r.get("applied") or {}
    running = applied.get("effect") or ("Off" if hsv or color_temp is not None else None)
    if running and isinstance(caps, dict) and isinstance(caps.get("light_effect"), dict):
        # The cards and the rules read the running effect from here; a colour or a white ends it.
        columns["capabilities"] = dumps({**caps, "light_effect": {**caps["light_effect"], "current": running}})
    # An off bulb is switched on before the light parameters are applied.
    if applied.get("auto_on"):
        columns["state"] = 1
        await _commanded(device_id, None, **columns)
    elif columns:
        await db.execute(f"UPDATE app_devices SET {', '.join(f'{k} = %s' for k in columns)} WHERE id = %s",
                         (*columns.values(), device_id))
    params = {k: v for k, v in (("brightness", brightness), ("hsv", hsv), ("color_temp", color_temp),
                                ("effect", effect)) if v is not None}
    await log("info", "cmd", f"{name_of(d)} light{' [simulated]' if r.get('simulated') else ''}", params)


async def command_fan(device_id: int, speed: int) -> None:
    d = await load_device_with_hub(device_id)
    r = await service.set_fan(d["hub_ip"], d["hub_user"], d["hub_pass"], d["device_id"], speed)
    # The fan speed also drives device_on (0 = off, 1–4 = on).
    await _commanded(device_id, None, fan_speed=speed, state=1 if speed > 0 else 0)
    await log("info", "cmd", f"{name_of(d)} fan = {speed}{' [simulated]' if r.get('simulated') else ''}")


async def command_native_countdown(device_id: int, seconds: int, action: str) -> None:
    d = await load_device_with_hub(device_id)
    r = await service.set_countdown(d["hub_ip"], d["hub_user"], d["hub_pass"], d["device_id"], seconds, action)
    await log("info", "cmd", f"{name_of(d)} native countdown {action} in {seconds}s"
                             f"{' [simulated]' if r.get('simulated') else ''}")


def may_have_switched(e: BaseException) -> bool:
    """After a failed command: could the device have received it all the same?

    True for a missing confirmation, a timeout or a lost connection. Whoever counts on a
    counter-action ("on for 30 minutes") must then queue it: a surplus OFF does no harm.
    """
    if isinstance(e, DeviceCommandError):
        return e.kind == "not_verified"
    return bool(getattr(e, "sent", True))


def is_permanent(e: BaseException) -> bool:
    """Trying again cannot help. ("not_found" is not permanent: a hub may leave a child out for a moment.)"""
    return isinstance(e, DeviceCommandError) and e.kind in ("no_hub", "unsupported")
