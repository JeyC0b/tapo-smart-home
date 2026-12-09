"""/api/groups — device groups and group control (fan-out to members)."""

from __future__ import annotations

import asyncio
from typing import Any

from fastapi import APIRouter
from starlette.requests import Request

from ... import db
from ...errors import bad_request, device_error, fail
from ...poller import command_light, command_set_state
from ...tasks import schedule_in
from ...util import dumps, parse_json, to_number
from ..common import AppJSON, is_admin, is_number, ok, path_id, read_obj
from .devices_api import light_params

router = APIRouter()


def group_state(members: list[dict[str, Any]]) -> dict[str, Any]:
    total = len(members)
    on = sum(1 for m in members if m.get("state") == 1)
    return {"total": total, "on": on, "any_on": on > 0, "all_on": total > 0 and on == total}


@router.get("/api/groups")
async def groups_list():
    groups = await db.q("SELECT id, name, icon, room, enabled, config, created_at FROM app_device_groups ORDER BY name")
    members = await db.q(
        """SELECT m.group_id, m.device_id, m.position, d.custom_name, d.tapo_alias, d.kind, d.state, d.online
             FROM app_device_group_members m JOIN app_devices d ON d.id = m.device_id
            ORDER BY m.position, m.device_id"""
    )
    by_group: dict[int, list] = {}
    for m in members:
        by_group.setdefault(m["group_id"], []).append(m)
    out = []
    for g in groups:
        ms = by_group.get(g["id"], [])
        out.append({**g, "config": parse_json(g.get("config"), None), "members": ms, **group_state(ms)})
    return AppJSON({"groups": out})


@router.post("/api/groups")
async def groups_create(request: Request):
    b = await read_obj(request)
    name = str(b.get("name") or "").strip()[:128]
    if not name:
        bad_request("name required")
    cfg = dumps(b["config"]) if isinstance(b.get("config"), dict) else None
    _, gid = await db.execute(
        "INSERT INTO app_device_groups (name, icon, room, enabled, config) VALUES (%s,%s,%s,1,%s)",
        (name, b.get("icon") or None, b.get("room") or None, cfg),
    )
    return ok({"ok": True, "id": gid})


@router.patch("/api/groups/{group_id}")
async def groups_update(group_id: str, request: Request):
    gid = path_id(group_id)
    b = await read_obj(request)

    async def run(c: db.TxConn) -> None:
        fields, vals = [], []
        for k in ("name", "icon", "room", "enabled"):
            if k in b:
                v = b[k]
                if k == "enabled":
                    v = 1 if v else 0
                elif k == "name":
                    v = str(v or "").strip()[:128]
                    if not v:
                        bad_request("name required")
                elif v == "":
                    v = None
                fields.append(f"{k} = %s")
                vals.append(v)
        if "config" in b:
            fields.append("config = %s")
            vals.append(dumps(b["config"]) if isinstance(b["config"], dict) else None)
        if fields:
            vals.append(gid)
            await c.execute(f"UPDATE app_device_groups SET {', '.join(fields)} WHERE id = %s", vals)
        if isinstance(b.get("device_ids"), list):
            await c.execute("DELETE FROM app_device_group_members WHERE group_id = %s", (gid,))
            pos = 0
            for raw in b["device_ids"]:
                dev = to_number(raw)
                if dev is None:
                    continue
                await c.execute(
                    "INSERT IGNORE INTO app_device_group_members (group_id, device_id, position) VALUES (%s,%s,%s)",
                    (gid, int(dev), pos),
                )
                pos += 1

    await db.tx(run)
    return ok()


@router.delete("/api/groups/{group_id}")
async def groups_delete(group_id: str):
    await db.execute("DELETE FROM app_device_groups WHERE id = %s", (path_id(group_id),))
    return ok()


async def _members(gid: int, request: Request, columns: str) -> list[dict[str, Any]]:
    rows = await db.q(
        f"""SELECT m.device_id, d.guest_control, {columns}
              FROM app_device_group_members m JOIN app_devices d ON d.id = m.device_id
             WHERE m.group_id = %s""",
        (gid,),
    )
    if not rows:
        fail(400, "group_empty", "The group has no members.")
    # The per-device guest lock also applies through groups.
    allowed = [m for m in rows if is_admin(request) or m.get("guest_control") == 1]
    if not allowed:
        fail(403, "group_not_allowed", "This group has no devices you are allowed to control.")
    return allowed


@router.post("/api/groups/{group_id}/toggle")
async def groups_toggle(group_id: str, request: Request):
    """{on?: bool} — without `on`: everything off if any member is on, otherwise everything on."""
    gid = path_id(group_id)
    b = await read_obj(request)
    members = await _members(gid, request, "d.state")
    target = b["on"] if isinstance(b.get("on"), bool) else not any(m.get("state") == 1 for m in members)
    errors: list[str] = []

    async def switch(m: dict[str, Any]) -> None:
        try:
            await command_set_state(m["device_id"], target)
        except Exception as e:  # noqa: BLE001
            errors.append(f"{m['device_id']}: {e}")

    await asyncio.gather(*(switch(m) for m in members))
    if len(errors) == len(members):
        await device_error(RuntimeError("; ".join(errors)), "group toggle")
    return ok({"ok": True, "state": target, "failed": len(errors)})


@router.post("/api/groups/{group_id}/light")
async def groups_light(group_id: str, request: Request):
    gid = path_id(group_id)
    p = light_params(await read_obj(request))
    if not p:
        bad_request("no light parameters")
    members = await _members(gid, request, "d.kind, d.capabilities")
    errors: list[str] = []
    applied = 0

    async def apply(m: dict[str, Any]) -> None:
        nonlocal applied
        caps = parse_json(m.get("capabilities"), {}) or {}
        if not (caps.get("brightness") or caps.get("color") or caps.get("color_temp")):
            return  # light parameters only make sense for lights
        try:
            await command_light(m["device_id"], **p)
            applied += 1
        except Exception as e:  # noqa: BLE001
            errors.append(f"{m['device_id']}: {e}")

    await asyncio.gather(*(apply(m) for m in members))
    if not applied and errors:
        await device_error(RuntimeError("; ".join(errors)), "group light")
    return ok({"ok": True, "applied": applied, "failed": len(errors)})


@router.post("/api/groups/{group_id}/countdown")
async def groups_countdown(group_id: str, request: Request):
    gid = path_id(group_id)
    b = await read_obj(request)
    if not is_number(b.get("seconds")) or b["seconds"] <= 0:
        bad_request("seconds:>0")
    if b.get("action") not in ("on", "off", "toggle"):
        bad_request("action: on|off|toggle")
    members = await _members(gid, request, "d.kind")
    seconds = int(b["seconds"]) if float(b["seconds"]).is_integer() else b["seconds"]
    task_ids: list[int] = []
    errors: list[str] = []
    for m in members:
        try:
            task_ids.append(await schedule_in(m["device_id"], b["seconds"], b["action"],
                                              f"group {gid} countdown {b['action']} {seconds}s"))
        except Exception as e:  # noqa: BLE001
            errors.append(f"{m['device_id']}: {e}")
    if not task_ids:
        await device_error(RuntimeError("; ".join(errors)), "group countdown")
    return ok({"ok": True, "mode": "app", "task_ids": task_ids, "failed": len(errors)})
