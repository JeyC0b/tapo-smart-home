"""/api/devices/* — device settings and control."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter
from starlette.requests import Request

from ... import db, device_refs, layout
from ...errors import device_error, fail, invalid
from ...lights import fit, light_params
from ...logger import log
from ...poller import (
    command_fan,
    command_light,
    command_native_countdown,
    command_set_state,
)
from ...tasks import cancel_countdown, start_countdown
from ...util import clamp, local_after, name_of, parse_json, to_number
from ..common import AppJSON, is_number, ok, path_id, query_int, read_obj, text_or_none

router = APIRouter()

FLAGS = ("excluded", "is_momentary", "guest_control", "on_home")
GRID = {"home_x": (0, 11), "home_y": (0, 999), "home_width": (1, 12), "home_height": (1, 100)}
TEXTS = {"custom_name": 128, "room": 64}  # length of the columns
MAX_COUNTDOWN_SECS = 30 * 86400


def grid_value(key: str, v: Any) -> int:
    n = to_number(v)
    if n is None:
        invalid(key)
    lo, hi = GRID[key]
    return int(clamp(n, lo, hi) + 0.5)


@router.patch("/api/devices/{device_id}")
async def device_update(device_id: str, request: Request):
    did = path_id(device_id)
    b = await read_obj(request)
    values: dict[str, Any] = {}
    for k, v in b.items():
        if k in FLAGS:
            values[k] = 1 if v else 0
        elif k in GRID:
            values[k] = grid_value(k, v)
        elif k in TEXTS:
            values[k] = text_or_none(v, TEXTS[k])
        elif k == "poll_interval_seconds":
            n = to_number(v)
            if v not in (None, "") and n is None:
                invalid(k)
            values[k] = None if n is None else int(clamp(n, 30, 86_400) + 0.5)
    if not values:
        fail(400, "no_changes", "No changes provided.")

    async def run(c: db.TxConn) -> dict[str, Any] | None:
        await c.execute(f"UPDATE app_devices SET {', '.join(f'{k} = %s' for k in values)} WHERE id = %s",
                        (*values.values(), did))
        if (values.get("on_home") or values.get("excluded") == 0) and not values.keys() & GRID.keys():
            await layout.settle(c, "app_devices", did)
        rows = await c.q("SELECT * FROM app_devices WHERE id = %s", (did,))
        return rows[0] if rows else None

    row = await db.tx(run)
    if row is None:
        fail(404, "device_not_found", "Device not found.")
    return AppJSON({**row, "capabilities": parse_json(row.get("capabilities"), None)})


@router.get("/api/devices/{device_id}/usage")
async def device_usage(device_id: str):
    """Rules, timers and groups that use the device (shown before it is deleted)."""
    return AppJSON(await device_refs.usage([path_id(device_id)]))


@router.delete("/api/devices/{device_id}")
async def device_delete(device_id: str):
    did = path_id(device_id)
    dev = await db.q1("SELECT id, custom_name, tapo_alias, device_id FROM app_devices WHERE id = %s", (did,))
    if not dev:
        fail(404, "device_not_found", "Device not found.")

    async def run(c: db.TxConn) -> dict[str, list[str]]:
        rules = await device_refs.release(c, [did])
        await c.execute("DELETE FROM app_devices WHERE id = %s", (did,))
        return rules

    rules = await db.tx(run)
    await log("warn" if any(rules.values()) else "info", "api", f"device {name_of(dev)} deleted",
              rules if any(rules.values()) else None)
    return ok({"ok": True, **rules})


async def _device(did: int, columns: str = "id") -> dict[str, Any]:
    d = await db.q1(f"SELECT {columns} FROM app_devices WHERE id = %s", (did,))
    if not d:
        fail(404, "device_not_found", "Device not found.")
    return d


@router.post("/api/devices/{device_id}/state")
async def device_state(device_id: str, request: Request):
    did = path_id(device_id)
    b = await read_obj(request)
    if not isinstance(b.get("on"), bool):
        invalid("on")
    try:
        await command_set_state(did, b["on"])
    except Exception as e:  # noqa: BLE001
        await device_error(e, "set state")
    return ok()


@router.post("/api/devices/{device_id}/light")
async def device_light(device_id: str, request: Request):
    did = path_id(device_id)
    wanted = light_params(await read_obj(request))
    if not wanted:
        invalid("light parameters")
    d = await _device(did, "capabilities")
    p = fit(wanted, parse_json(d.get("capabilities"), {}))
    if not p:
        fail(400, "device_unsupported", "The device does not support this.")
    try:
        await command_light(did, **p)
    except Exception as e:  # noqa: BLE001
        await device_error(e, "light")
    return ok()


@router.post("/api/devices/{device_id}/fan")
async def device_fan(device_id: str, request: Request):
    did = path_id(device_id)
    b = await read_obj(request)
    if not is_number(b.get("speed")) or not 0 <= b["speed"] <= 4:
        invalid("speed")
    try:
        await command_fan(did, int(b["speed"]))
    except Exception as e:  # noqa: BLE001
        await device_error(e, "fan")
    return ok()


def countdown_params(b: dict[str, Any]) -> tuple[float, str]:
    if not is_number(b.get("seconds")) or not 0 < b["seconds"] <= MAX_COUNTDOWN_SECS:
        fail(400, "countdown_minutes", "Enter a time greater than 0.")
    if b.get("action") not in ("on", "off", "toggle"):
        invalid("action")
    return float(b["seconds"]), b["action"]


@router.post("/api/devices/{device_id}/countdown")
async def device_countdown(device_id: str, request: Request):
    """{seconds, action: on|off|toggle, native?} — native uses the device's own countdown (on/off only).

    A new countdown replaces the pending one of the same card.
    """
    did = path_id(device_id)
    b = await read_obj(request)
    seconds, action = countdown_params(b)
    await _device(did)
    if b.get("native") and action != "toggle":
        try:
            await command_native_countdown(did, int(seconds), action)
        except Exception as e:  # noqa: BLE001
            await device_error(e, "countdown")
        return ok({"ok": True, "mode": "native", "action": action, "run_at": local_after(seconds)})
    task_id, run_at = await start_countdown(f"device:{did}", [did], seconds, action)
    return ok({"ok": True, "mode": "app", "task_id": task_id, "action": action, "run_at": run_at})


@router.delete("/api/devices/{device_id}/countdown")
async def device_countdown_cancel(device_id: str, request: Request):
    """?task=<id> cancels one countdown of the card, otherwise all of them."""
    return ok({"ok": True, "cancelled": await cancel_countdown(f"device:{path_id(device_id)}", query_int(request, "task", 0))})
