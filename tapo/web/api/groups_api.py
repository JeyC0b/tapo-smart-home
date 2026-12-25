"""/api/groups — device groups and group control (fan-out to members)."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

from fastapi import APIRouter
from starlette.requests import Request

from ... import db
from ...errors import describe, device_error, fail, invalid
from ...lights import fit, light_params
from ...logger import log
from ...poller import command_light
from ...tasks import cancel_countdown, start_countdown, switch_for_good
from ...util import dumps, name_of, parse_json, to_number
from ..common import MAX_ID, AppJSON, is_admin, ok, path_id, query_int, read_obj, text_or_none
from .devices_api import countdown_params

router = APIRouter()

#: Kinds that can be switched. A power strip or double switch is stored as kind 'hub' with can_toggle.
SWITCHABLE_KINDS = ("switch", "plug", "bulb", "fan", "strip")


def is_switchable(d: dict[str, Any]) -> bool:
    if d.get("kind") in SWITCHABLE_KINDS:
        return True
    return d.get("kind") == "hub" and bool((parse_json(d.get("capabilities"), {}) or {}).get("can_toggle"))


def is_lit(d: dict[str, Any]) -> bool:
    """On, as far as anybody can tell: the last state of an unreachable device does not count."""
    return d.get("state") == 1 and bool(d.get("online"))


def group_state(members: list[dict[str, Any]]) -> dict[str, Any]:
    ms = [m for m in members if is_switchable(m)]
    on = sum(1 for m in ms if is_lit(m))
    return {"total": len(ms), "on": on, "any_on": on > 0, "all_on": bool(ms) and on == len(ms),
            "offline": sum(1 for m in ms if not m.get("online"))}


async def load_members() -> dict[int, list[dict[str, Any]]]:
    """Members of all groups (group id → rows), in their order."""
    out: dict[int, list[dict[str, Any]]] = {}
    for m in await db.q(
        """SELECT m.group_id, m.device_id, m.position, d.custom_name, d.tapo_alias, d.kind, d.state, d.online,
                  d.guest_control, d.capabilities
             FROM app_device_group_members m JOIN app_devices d ON d.id = m.device_id
            ORDER BY m.position, m.device_id"""
    ):
        out.setdefault(m["group_id"], []).append(m)
    return out


@router.get("/api/groups")
async def groups_list():
    groups = await db.q("SELECT id, name, icon, room, enabled, config, created_at FROM app_device_groups ORDER BY name, id")
    members = await load_members()
    out = []
    for g in groups:
        ms = members.get(g["id"], [])
        out.append({**g, "config": parse_json(g.get("config"), None), **group_state(ms),
                    "members": [{k: v for k, v in m.items() if k != "capabilities"} for m in ms]})
    return AppJSON({"groups": out})


def _group_values(b: dict[str, Any], creating: bool) -> dict[str, Any]:
    values: dict[str, Any] = {}
    if creating or "name" in b:
        values["name"] = text_or_none(b.get("name"), 128)
        if not values["name"]:
            invalid("name")
    for k, limit in (("icon", 32), ("room", 64)):
        if k in b:
            values[k] = text_or_none(b[k], limit)
    if "enabled" in b:
        values["enabled"] = 1 if b["enabled"] else 0
    if "config" in b:
        values["config"] = dumps(b["config"]) if isinstance(b["config"], dict) else None
    return values


async def _set_members(c: db.TxConn, gid: int, raw: list[Any]) -> None:
    ids = list(dict.fromkeys(int(n) for n in map(to_number, raw) if n and 0 < n <= MAX_ID))
    await c.execute("DELETE FROM app_device_group_members WHERE group_id = %s", (gid,))
    for pos, dev in enumerate(ids):
        await c.execute(  # a device that was deleted meanwhile is left out
            "INSERT INTO app_device_group_members (group_id, device_id, position) SELECT %s, id, %s FROM app_devices WHERE id = %s",
            (gid, pos, dev),
        )


@router.post("/api/groups")
async def groups_create(request: Request):
    b = await read_obj(request)
    values = _group_values(b, creating=True)

    async def run(c: db.TxConn) -> int:
        _, gid = await c.execute(
            f"INSERT INTO app_device_groups ({', '.join(values)}) VALUES ({', '.join(['%s'] * len(values))})",
            tuple(values.values()))
        if isinstance(b.get("device_ids"), list):
            await _set_members(c, gid, b["device_ids"])
        return gid

    return ok({"ok": True, "id": await db.tx(run)})


@router.patch("/api/groups/{group_id}")
async def groups_update(group_id: str, request: Request):
    gid = path_id(group_id)
    b = await read_obj(request)
    values = _group_values(b, creating=False)

    async def run(c: db.TxConn) -> None:
        if not await c.q("SELECT id FROM app_device_groups WHERE id = %s FOR UPDATE", (gid,)):
            fail(404, "not_found", "Group not found.")
        if values:
            await c.execute(f"UPDATE app_device_groups SET {', '.join(f'{k} = %s' for k in values)} WHERE id = %s",
                            (*values.values(), gid))
        if isinstance(b.get("device_ids"), list):
            await _set_members(c, gid, b["device_ids"])

    await db.tx(run)
    return ok()


@router.delete("/api/groups/{group_id}")
async def groups_delete(group_id: str):
    """Deletes the group together with its tiles; a tile without a group is a dead button."""
    gid = path_id(group_id)

    async def run(c: db.TxConn) -> None:
        for w in await c.q("SELECT id, config FROM app_widgets WHERE kind = 'group'"):
            if to_number((parse_json(w.get("config"), {}) or {}).get("group_id")) == gid:
                await c.execute("DELETE FROM app_widgets WHERE id = %s", (w["id"],))
        await c.execute("DELETE FROM app_device_groups WHERE id = %s", (gid,))

    await cancel_countdown(f"group:{gid}")
    await db.tx(run)
    return ok()


# ---------------------------------------------------------------- control

async def _members(gid: int, request: Request) -> tuple[str, list[dict[str, Any]]]:
    """Name of the group and its switchable members."""
    group = await db.q1("SELECT name FROM app_device_groups WHERE id = %s", (gid,))
    if not group:
        fail(404, "not_found", "Group not found.")
    rows = [m for m in (await load_members()).get(gid, []) if is_switchable(m)]
    if not rows:
        fail(400, "group_empty", "The group has no members that can be switched.")
    # The per-device guest lock also applies through groups: with one locked member the whole group is
    # locked. Switching only the others would do something else than the button shows.
    if not is_admin(request) and any(m.get("guest_control") == 0 for m in rows):
        fail(403, "group_not_allowed", "This group contains a device only the administrator can control.")
    return group["name"], rows


async def _fan_out(name: str, what: str, members: list[dict[str, Any]],
                   send: Callable[[dict[str, Any]], Awaitable[None]]) -> dict[str, Any]:
    """Send to all members at once. An error only when nobody took it; otherwise `failed` says how many did not."""
    errors: list[tuple[str, Exception]] = []

    async def one(m: dict[str, Any]) -> None:
        try:
            await send(m)
        except Exception as e:  # noqa: BLE001
            errors.append((name_of({**m, "device_id": None, "id": m["device_id"]}), e))

    await asyncio.gather(*(one(m) for m in members))
    if errors and len(errors) == len(members):
        await device_error(errors[0][1], f"group {name}: {what}")
    if errors:
        await log("warn", "api", f"group {name}: {what} — {len(errors)} of {len(members)} devices did not take it",
                  {"errors": {n: describe(e) for n, e in errors}})
    return {"failed": len(errors), "total": len(members), "failed_names": [n for n, _ in errors]}


@router.post("/api/groups/{group_id}/toggle")
async def groups_toggle(group_id: str, request: Request):
    """{on?: bool} — without `on`: everything off if any member is on, otherwise everything on."""
    gid = path_id(group_id)
    b = await read_obj(request)
    name, members = await _members(gid, request)
    target = b["on"] if isinstance(b.get("on"), bool) else not any(is_lit(m) for m in members)
    r = await _fan_out(name, "on" if target else "off", members, lambda m: switch_for_good(m["device_id"], target))
    return ok({"ok": True, "state": target, **r})


@router.post("/api/groups/{group_id}/light")
async def groups_light(group_id: str, request: Request):
    gid = path_id(group_id)
    wanted = light_params(await read_obj(request))
    if not wanted:
        invalid("light parameters")
    name, members = await _members(gid, request)
    # Every lamp gets what it can do: no colour for a white bulb, a white temperature within its range.
    fitted = {m["device_id"]: fit(wanted, parse_json(m.get("capabilities"), {})) for m in members}
    lamps = [m for m in members if fitted[m["device_id"]]]
    if not lamps:
        fail(400, "device_unsupported", "No device of the group supports this.")
    r = await _fan_out(name, "light", lamps, lambda m: command_light(m["device_id"], **fitted[m["device_id"]]))
    return ok({"ok": True, **r})


@router.post("/api/groups/{group_id}/countdown")
async def groups_countdown(group_id: str, request: Request):
    """One task for the whole group; `toggle` switches it as one, like its button."""
    gid = path_id(group_id)
    seconds, action = countdown_params(await read_obj(request))
    name, members = await _members(gid, request)
    task_id, run_at = await start_countdown(f"group:{gid}", [m["device_id"] for m in members], seconds, action, name)
    return ok({"ok": True, "mode": "app", "task_id": task_id, "action": action, "run_at": run_at})


@router.delete("/api/groups/{group_id}/countdown")
async def groups_countdown_cancel(group_id: str, request: Request):
    gid = path_id(group_id)
    await _members(gid, request)
    return ok({"ok": True, "cancelled": await cancel_countdown(f"group:{gid}", query_int(request, "task", 0))})
