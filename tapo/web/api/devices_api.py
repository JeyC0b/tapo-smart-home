"""/api/devices/* — device settings and control."""

from __future__ import annotations

from fastapi import APIRouter
from starlette.requests import Request

from ... import db
from ...errors import bad_request, device_error, fail
from ...poller import (
    command_fan,
    command_light,
    command_native_countdown,
    command_set_state,
)
from ...tasks import schedule_in
from ...util import to_number
from ..common import AppJSON, is_number, ok, path_id, read_json, read_obj

router = APIRouter()

FLAGS = ("excluded", "is_momentary", "guest_control", "on_home")
GRID = {"home_x": (0, 11), "home_y": (0, 999), "home_width": (1, 12), "home_height": (1, 100)}
EDITABLE = ("custom_name", "room", "excluded", "is_momentary", "guest_control", "on_home",
            "home_x", "home_y", "home_width", "home_height", "poll_interval_seconds")


@router.patch("/api/devices/{device_id}")
async def device_update(device_id: str, request: Request):
    did = path_id(device_id)
    b = await read_obj(request)
    fields, vals = [], []
    for k in EDITABLE:
        if k not in b:
            continue
        v = b[k]
        if k in FLAGS:
            v = 1 if v else 0
        elif k in GRID:
            n = to_number(v)
            if n is None:
                fail(400, "invalid_input", f"Invalid value for {k}.")
            lo, hi = GRID[k]
            v = int(min(hi, max(lo, n)) + 0.5)
        elif k == "poll_interval_seconds":
            if v is None or v == "":
                v = None
            else:
                n = to_number(v)
                if n is None:
                    fail(400, "invalid_input", "Invalid poll interval.")
                v = int(min(86_400, max(30, n)) + 0.5)
        elif isinstance(v, str):
            v = v[:128] or None
        fields.append(f"{k} = %s")
        vals.append(v)
    if not fields:
        fail(400, "no_changes", "No changes provided.")
    vals.append(did)
    await db.execute(f"UPDATE app_devices SET {', '.join(fields)} WHERE id = %s", vals)
    return AppJSON(await db.q1("SELECT * FROM app_devices WHERE id = %s", (did,)))


@router.delete("/api/devices/{device_id}")
async def device_delete(device_id: str):
    await db.execute("DELETE FROM app_devices WHERE id = %s", (path_id(device_id),))
    return ok()


@router.post("/api/devices/reorder")
async def devices_reorder(request: Request):
    b = await read_json(request, default=None)
    if not isinstance(b, list):
        bad_request("expected array of {id, sort_order}")
    items = []
    for it in b:
        i = to_number((it or {}).get("id")) if isinstance(it, dict) else None
        so = to_number((it or {}).get("sort_order")) if isinstance(it, dict) else None
        if i is None or so is None:
            bad_request("invalid id/sort_order")
        items.append((int(so), int(i)))

    async def run(c: db.TxConn) -> None:
        for so, i in items:
            await c.execute("UPDATE app_devices SET sort_order = %s WHERE id = %s", (so, i))

    await db.tx(run)
    return ok({"ok": True, "updated": len(items)})


@router.post("/api/devices/{device_id}/state")
async def device_state(device_id: str, request: Request):
    did = path_id(device_id)
    b = await read_obj(request)
    if not isinstance(b.get("on"), bool):
        bad_request("on:boolean required")
    try:
        await command_set_state(did, b["on"])
    except Exception as e:  # noqa: BLE001
        await device_error(e, "set state")
    return ok()


def light_params(b: dict) -> dict:
    p: dict = {}
    if is_number(b.get("brightness")):
        p["brightness"] = int(b["brightness"])
    hsv = b.get("hsv")
    if isinstance(hsv, list) and len(hsv) == 3 and all(is_number(x) for x in hsv):
        p["hsv"] = [int(x) for x in hsv]
    if is_number(b.get("color_temp")):
        p["color_temp"] = int(b["color_temp"])
    if isinstance(b.get("effect"), str):
        p["effect"] = b["effect"]
    return p


@router.post("/api/devices/{device_id}/light")
async def device_light(device_id: str, request: Request):
    did = path_id(device_id)
    p = light_params(await read_obj(request))
    if not p:
        bad_request("no light parameters")
    try:
        await command_light(did, **p)
    except Exception as e:  # noqa: BLE001
        await device_error(e, "light")
    return ok()


@router.post("/api/devices/{device_id}/fan")
async def device_fan(device_id: str, request: Request):
    did = path_id(device_id)
    b = await read_obj(request)
    if not is_number(b.get("speed")):
        bad_request("speed:number required")
    try:
        await command_fan(did, int(b["speed"]))
    except Exception as e:  # noqa: BLE001
        await device_error(e, "fan")
    return ok()


@router.post("/api/devices/{device_id}/countdown")
async def device_countdown(device_id: str, request: Request):
    """{seconds, action: on|off|toggle, native?} — native uses the device's own countdown (on/off only)."""
    did = path_id(device_id)
    b = await read_obj(request)
    if not is_number(b.get("seconds")) or b["seconds"] <= 0:
        bad_request("seconds:>0")
    if b.get("action") not in ("on", "off", "toggle"):
        bad_request("action: on|off|toggle")
    try:
        if b.get("native") and b["action"] != "toggle":
            await command_native_countdown(did, int(b["seconds"]), b["action"])
            return ok({"ok": True, "mode": "native"})
        task_id = await schedule_in(did, b["seconds"], b["action"], f"countdown {b['action']} {_num(b['seconds'])}s")
        return ok({"ok": True, "mode": "app", "task_id": task_id})
    except Exception as e:  # noqa: BLE001
        await device_error(e, "countdown")


def _num(v: float) -> str:
    return str(int(v)) if float(v).is_integer() else str(v)
