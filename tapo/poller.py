"""Polling hubs into `app_devices` / `app_readings`, and the device command paths.

Offline handling is *sticky*: a failed poll increments `fail_count` and the
devices only flip to `online = 0` after `offline_after_failures` consecutive
failures. A hub child that the hub itself reports as offline is treated the
same way, without overwriting its last known values.

Hub failures are logged on state changes only (first failure, marked
offline, still offline every 6 h, recovered) instead of on every poll.
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from typing import Any

from . import db
from .errors import DeviceCommandError
from .kasa_service import DeviceUnreachable, service
from .logger import log
from .settings import get_number, get_setting
from .util import dumps, name_of

REMINDER_EVERY = 6 * 3600


@dataclass
class _HubHealth:
    streak: int = 0                 # consecutive failed polls
    since: float = 0.0              # wall-clock time of the first failure of the streak
    reminded_at: float = 0.0
    marked_offline: bool = False


_health: dict[int, _HubHealth] = {}
_unavailable_children: set[str] = set()


def hub_fail_streak(hub_id: int) -> int:
    h = _health.get(hub_id)
    return h.streak if h else 0


def forget_hub(hub_id: int) -> None:
    _health.pop(hub_id, None)


async def _offline_after() -> int:
    return max(1, int(await get_number("offline_after_failures", 3)))


async def poll_all() -> None:
    t0 = time.monotonic()
    hubs = await db.q("SELECT * FROM app_hubs WHERE enabled = 1")
    offline_after = await _offline_after()
    await log("debug", "poll", f"pollAll start ({len(hubs)} hubs)")
    await asyncio.gather(*(_poll_hub_safe(h, offline_after) for h in hubs))
    await log("debug", "poll", f"pollAll done in {int((time.monotonic() - t0) * 1000)} ms")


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
        await log("error", "poll", f"hub {hub['name']}", {"err": str(e)})
        return False


async def _poll_hub(hub: dict[str, Any], offline_after: int) -> bool:
    t0 = time.monotonic()
    try:
        snaps = await service.status(hub["ip"], hub["username"], hub["password"])
    except Exception as e:  # noqa: BLE001
        await _hub_failed(hub, offline_after, e)
        return False

    await _hub_recovered(hub)
    for snap in snaps:
        if snap.get("device_id"):
            await _store_snapshot(hub, snap, offline_after)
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
                  fail_count = fail_count + 1
            WHERE hub_id = %s""",
        (offline_after, hub["id"]),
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


_UPSERT = """
INSERT INTO app_devices
  (hub_id, device_id, parent_device_id, kind, device_type, tapo_alias, model, mac, rssi,
   capabilities, is_momentary, online, fail_count, temperature, humidity, state,
   brightness, hsv, color_temp, fan_speed, battery, motion,
   energy_w, energy_today, energy_month, last_seen_at)
VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s, 1, 0, %s,%s,%s, %s,%s,%s,%s,%s,%s, %s,%s,%s, NOW())
ON DUPLICATE KEY UPDATE
  id = LAST_INSERT_ID(id),
  hub_id = VALUES(hub_id),
  parent_device_id = VALUES(parent_device_id),
  kind = VALUES(kind),
  device_type = VALUES(device_type),
  tapo_alias = COALESCE(app_devices.tapo_alias, VALUES(tapo_alias)),
  model = VALUES(model),
  mac = VALUES(mac),
  rssi = VALUES(rssi),
  capabilities = VALUES(capabilities),
  is_momentary = GREATEST(app_devices.is_momentary, VALUES(is_momentary)),
  online = 1,
  fail_count = 0,
  temperature = VALUES(temperature),
  humidity = VALUES(humidity),
  state = VALUES(state),
  brightness = VALUES(brightness),
  hsv = VALUES(hsv),
  color_temp = VALUES(color_temp),
  fan_speed = VALUES(fan_speed),
  battery = VALUES(battery),
  motion = VALUES(motion),
  energy_w = VALUES(energy_w),
  energy_today = VALUES(energy_today),
  energy_month = VALUES(energy_month),
  last_seen_at = NOW()
"""

# A child the hub reports as offline: register it if it is new, otherwise only
# count the failure — its last known values stay as they are.
_UNAVAILABLE = """
INSERT INTO app_devices
  (hub_id, device_id, parent_device_id, kind, device_type, tapo_alias, model, mac,
   capabilities, is_momentary, online, fail_count)
VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s, 0, 1)
ON DUPLICATE KEY UPDATE
  hub_id = VALUES(hub_id),
  tapo_alias = COALESCE(app_devices.tapo_alias, VALUES(tapo_alias)),
  online = CASE WHEN app_devices.fail_count + 1 >= %s THEN 0 ELSE app_devices.online END,
  fail_count = app_devices.fail_count + 1
"""


async def _store_snapshot(hub: dict[str, Any], d: dict[str, Any], offline_after: int) -> None:
    caps = d.get("capabilities")
    energy = d.get("energy") or {}
    hsv = d.get("hsv")
    device_id = d["device_id"]

    if d.get("available") is False:
        await db.execute(_UNAVAILABLE, (
            hub["id"], device_id, d.get("parent_device_id"), d.get("kind"), d.get("device_type"),
            d.get("tapo_alias"), d.get("model"), d.get("mac"),
            dumps(caps) if caps else None, 1 if (caps or {}).get("is_momentary") else 0,
            offline_after,
        ))
        if device_id not in _unavailable_children:
            _unavailable_children.add(device_id)
            await log("warn", "poll", f"{d.get('tapo_alias') or device_id} is offline (reported by HUB {hub['name']})")
        return
    if device_id in _unavailable_children:
        _unavailable_children.discard(device_id)
        await log("info", "poll", f"{d.get('tapo_alias') or device_id} is back online (HUB {hub['name']})")

    motion = d.get("motion")
    _, row_id = await db.execute(_UPSERT, (
        hub["id"], device_id, d.get("parent_device_id"), d.get("kind"), d.get("device_type"),
        d.get("tapo_alias"), d.get("model"), d.get("mac"), d.get("rssi"),
        dumps(caps) if caps else None,
        1 if (caps or {}).get("is_momentary") else 0,
        d.get("temperature"), d.get("humidity"), d.get("state"),
        d.get("brightness"), ",".join(str(x) for x in hsv) if hsv else None, d.get("color_temp"),
        d.get("fan_speed"), d.get("battery"), None if motion is None else (1 if motion else 0),
        energy.get("power_w"), energy.get("today_kwh"), energy.get("month_kwh"),
    ))
    if not row_id:
        row = await db.q1("SELECT id FROM app_devices WHERE device_id = %s", (device_id,))
        row_id = row["id"] if row else None
    if row_id:
        await db.execute(
            "INSERT INTO app_readings (device_id, temperature, humidity, state, energy_w) VALUES (%s,%s,%s,%s,%s)",
            (row_id, d.get("temperature"), d.get("humidity"), d.get("state"), energy.get("power_w")),
        )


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


async def command_set_state(device_id: int, on: bool) -> None:
    """Switch a device; with `verify_actions` the new state is read back and confirmed.

    Momentary devices (Tapo S200B button …) have no stable state: no verification.
    """
    d = await load_device_with_hub(device_id)
    verify_setting = (await get_setting("verify_actions", "1")) == "1"
    momentary = bool(d.get("is_momentary"))
    verify = verify_setting and not momentary
    await log("debug", "cmd", f"commandSetState {name_of(d)} on={on} verify={verify} momentary={momentary}")

    r = await service.set_state(d["hub_ip"], d["hub_user"], d["hub_pass"], d["device_id"], on,
                                verify=verify, allow_momentary=momentary)
    if verify and r.get("verified") is False:
        await log("error", "cmd", f"Set FAILED to verify {name_of(d)} → {'ON' if on else 'OFF'} (actual={r.get('actual')})")
        raise DeviceCommandError(f"Verification failed: device did not switch (actual={r.get('actual')})", "not_verified")

    if not momentary:
        await db.execute("UPDATE app_devices SET state = %s WHERE id = %s", (1 if on else 0, device_id))
    suffix = " (verified)" if verify else (" (momentary)" if momentary else "")
    if r.get("simulated"):
        suffix += " [simulated]"
    await log("info", "cmd", f"{name_of(d)} → {'ON' if on else 'OFF'}{suffix}")


async def command_light(device_id: int, *, brightness: int | None = None, hsv: list[int] | None = None,
                        color_temp: int | None = None, effect: str | None = None) -> None:
    d = await load_device_with_hub(device_id)
    r = await service.set_light(d["hub_ip"], d["hub_user"], d["hub_pass"], d["device_id"],
                                brightness=brightness, hsv=hsv, color_temp=color_temp, effect=effect)
    sets: list[str] = []
    vals: list[Any] = []
    if brightness is not None:
        sets.append("brightness = %s")
        vals.append(brightness)
    if hsv:
        sets.append("hsv = %s")
        vals.append(",".join(str(int(x)) for x in hsv))
    if color_temp is not None:
        sets.append("color_temp = %s")
        vals.append(color_temp)
    # An off bulb is switched on before the light parameters are applied.
    if (r.get("applied") or {}).get("auto_on"):
        sets.append("state = %s")
        vals.append(1)
    if sets:
        vals.append(device_id)
        await db.execute(f"UPDATE app_devices SET {', '.join(sets)} WHERE id = %s", vals)
    params = {k: v for k, v in (("brightness", brightness), ("hsv", hsv), ("color_temp", color_temp),
                                ("effect", effect)) if v is not None}
    await log("info", "cmd", f"{name_of(d)} light{' [simulated]' if r.get('simulated') else ''}", params)


async def command_fan(device_id: int, speed: int) -> None:
    d = await load_device_with_hub(device_id)
    r = await service.set_fan(d["hub_ip"], d["hub_user"], d["hub_pass"], d["device_id"], speed)
    # The fan speed also drives device_on (0 = off, 1–4 = on).
    await db.execute("UPDATE app_devices SET fan_speed = %s, state = %s WHERE id = %s",
                     (speed, 1 if speed > 0 else 0, device_id))
    await log("info", "cmd", f"{name_of(d)} fan = {speed}{' [simulated]' if r.get('simulated') else ''}")


async def command_native_countdown(device_id: int, seconds: int, action: str) -> None:
    d = await load_device_with_hub(device_id)
    r = await service.set_countdown(d["hub_ip"], d["hub_user"], d["hub_pass"], d["device_id"], seconds, action)
    await log("info", "cmd", f"{name_of(d)} native countdown {action} in {seconds}s"
                             f"{' [simulated]' if r.get('simulated') else ''}")
