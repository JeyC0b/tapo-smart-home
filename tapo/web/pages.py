"""Server-rendered pages.

Every page is a Jinja template plus an Alpine.js component. The loader below
produces the page's data (the same shape the SvelteKit loaders returned); it
is embedded into the HTML as JSON and served as plain JSON for `?_data=1`,
which the page script uses to refresh itself without a full reload.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from fastapi import APIRouter
from starlette.requests import Request
from starlette.responses import Response

from .. import db
from ..settings import get_all_settings
from ..util import parse_json, to_number
from .api.auth_api import public_settings
from .api.rules_api import load_rules
from .api.timers_api import list_timers
from .common import AppJSON
from .render import render_page

router = APIRouter()

HOME_KINDS = ("sensor", "motion", "contact", "leak", "switch", "plug", "bulb", "fan", "strip", "button", "hub")


def _kinds(kinds: tuple[str, ...]) -> str:
    return ", ".join(f"'{k}'" for k in kinds)  # literals from this module only


async def home_data(_: Request) -> dict[str, Any]:
    devices = await db.q(
        f"""SELECT d.* FROM app_devices d
             WHERE d.kind IN ({_kinds(HOME_KINDS)}) AND d.excluded = 0
             ORDER BY d.home_y, d.home_x, d.sort_order, d.id"""
    )
    for d in devices:
        d["capabilities"] = parse_json(d.get("capabilities"), None)
    widgets = await db.q(
        """SELECT id, kind, title, config, on_home, home_x, home_y, home_width, home_height, enabled
             FROM app_widgets WHERE enabled = 1 ORDER BY home_y, home_x, id"""
    )
    for w in widgets:
        w["config"] = parse_json(w.get("config"), {}) or {}
    groups = await db.q("SELECT id, name, icon, room, enabled, config FROM app_device_groups WHERE enabled = 1")
    members = await db.q(
        """SELECT m.group_id, m.device_id, d.state
             FROM app_device_group_members m JOIN app_devices d ON d.id = m.device_id"""
    )
    states: dict[int, dict[str, Any]] = {}
    by_id = {}
    for g in groups:
        g["config"] = parse_json(g.get("config"), None)
        g["members"] = []
        states[g["id"]] = {"on": 0, "total": 0, "any_on": False, "all_on": False}
        by_id[g["id"]] = g
    for m in members:
        s = states.get(m["group_id"])
        if s is None:
            continue
        s["total"] += 1
        if m.get("state") == 1:
            s["on"] += 1
        by_id[m["group_id"]]["members"].append(m["device_id"])
    for s in states.values():
        s["any_on"] = s["on"] > 0
        s["all_on"] = s["total"] > 0 and s["on"] == s["total"]
    return {"devices": devices, "widgets": widgets, "groups": groups, "groupStates": states}


async def devices_data(_: Request) -> dict[str, Any]:
    devices = await db.q(
        """SELECT d.*, h.name AS hub_name FROM app_devices d LEFT JOIN app_hubs h ON h.id = d.hub_id
            ORDER BY d.kind, COALESCE(d.custom_name, d.tapo_alias, d.device_id)"""
    )
    for d in devices:
        d["capabilities"] = parse_json(d.get("capabilities"), None)
    hubs = await db.q(
        """SELECT h.id, h.name, h.ip, h.username, h.enabled, h.kind, h.poll_interval_seconds, h.last_polled_at,
                  (SELECT COUNT(*) FROM app_devices d WHERE d.hub_id = h.id) AS child_count,
                  (SELECT COUNT(*) FROM app_devices d WHERE d.hub_id = h.id AND d.online = 0) AS offline_count
             FROM app_hubs h ORDER BY h.kind DESC, h.name"""
    )
    return {"devices": devices, "hubs": hubs}


async def groups_data(_: Request) -> dict[str, Any]:
    groups = await db.q("SELECT id, name, icon, room, enabled, config FROM app_device_groups ORDER BY name")
    members = await db.q(
        """SELECT m.group_id, m.device_id, m.position, d.custom_name, d.tapo_alias, d.kind, d.state
             FROM app_device_group_members m JOIN app_devices d ON d.id = m.device_id
            ORDER BY m.position, m.device_id"""
    )
    devices = await db.q(
        """SELECT id, custom_name, tapo_alias, device_id, kind, room, excluded FROM app_devices
            WHERE excluded = 0 ORDER BY room, custom_name, tapo_alias"""
    )
    by_group: dict[int, list] = {}
    for m in members:
        by_group.setdefault(m["group_id"], []).append(m)
    for g in groups:
        g["config"] = parse_json(g.get("config"), None)
        g["members"] = by_group.get(g["id"], [])
    return {"groups": groups, "devices": devices}


LOG_LEVELS = ("debug", "info", "warn", "error")


async def logs_data(request: Request) -> dict[str, Any]:
    qp = request.query_params
    page = max(1, int(to_number(qp.get("page")) or 1))
    size = min(500, max(20, int(to_number(qp.get("size")) or 100)))
    level = qp.get("level") or ""
    source = (qp.get("source") or "").strip()
    text = (qp.get("q") or "").strip()
    where, args = [], []
    if level in LOG_LEVELS:
        where.append("level = %s")
        args.append(level)
    if source:
        where.append("source = %s")
        args.append(source)
    if text:
        where.append("(message LIKE %s OR meta LIKE %s)")
        like = "%" + "".join("\\" + ch if ch in "%_\\" else ch for ch in text) + "%"
        args += [like, like]
    where_sql = f"WHERE {' AND '.join(where)}" if where else ""
    total = int((await db.q1(f"SELECT COUNT(*) AS c FROM app_logs {where_sql}", args) or {}).get("c") or 0)
    logs = await db.q(
        f"""SELECT id, level, source, message, meta, created_at FROM app_logs {where_sql}
             ORDER BY id DESC LIMIT %s OFFSET %s""",
        [*args, size, (page - 1) * size],
    )
    sources = [r["source"] for r in await db.q("SELECT source FROM app_logs GROUP BY source ORDER BY source")
               if r.get("source")]
    return {"logs": logs, "page": page, "pageSize": size, "total": total,
            "totalPages": max(1, -(-total // size)), "filters": {"level": level, "source": source, "q": text},
            "sources": sources}


RULE_DEVICE_KINDS = ("sensor", "motion", "contact", "leak", "switch", "plug", "bulb", "fan", "strip", "button")


async def rules_data(_: Request) -> dict[str, Any]:
    devices = await db.q(
        f"""SELECT * FROM app_devices WHERE kind IN ({_kinds(RULE_DEVICE_KINDS)})
             ORDER BY kind, COALESCE(custom_name, tapo_alias, device_id)"""
    )
    for d in devices:
        d["capabilities"] = parse_json(d.get("capabilities"), None)
    return {"devices": devices, "rules": await load_rules(),
            "deps": await db.q("SELECT * FROM app_dependencies ORDER BY id")}


async def settings_data(request: Request) -> dict[str, Any]:
    return {"settings": public_settings(await get_all_settings(), True)}


TIMER_DEVICE_KINDS = ("switch", "plug", "bulb", "fan", "strip")


async def timers_data(request: Request) -> dict[str, Any]:
    qp = request.query_params
    data = await list_timers(qp.get("view") or "pending", int(to_number(qp.get("page")) or 1),
                             int(to_number(qp.get("size")) or 50))
    devices = await db.q(
        f"""SELECT id, kind, custom_name, tapo_alias, device_id, room FROM app_devices
             WHERE kind IN ({_kinds(TIMER_DEVICE_KINDS)})
             ORDER BY room, COALESCE(custom_name, tapo_alias, device_id)"""
    )
    return {**data, "devices": devices}


async def widgets_data(_: Request) -> dict[str, Any]:
    widgets = await db.q("SELECT id, kind, title, config, on_home, enabled, created_at FROM app_widgets ORDER BY id DESC")
    for w in widgets:
        w["config"] = parse_json(w.get("config"), {}) or {}
    devices = await db.q(
        """SELECT id, kind, custom_name, tapo_alias, device_id, room, state, brightness, temperature, humidity,
                  battery, energy_w, online, capabilities
             FROM app_devices WHERE excluded = 0
            ORDER BY room, COALESCE(custom_name, tapo_alias, device_id)"""
    )
    for d in devices:
        d["capabilities"] = parse_json(d.get("capabilities"), None)
    groups = await db.q("SELECT id, name, icon, room, config FROM app_device_groups WHERE enabled = 1 ORDER BY name")
    for g in groups:
        g["config"] = parse_json(g.get("config"), None)
    return {"widgets": widgets, "devices": devices, "groups": groups}


Loader = Callable[[Request], Awaitable[dict[str, Any]]]


def _page(path: str, name: str, loader: Loader) -> None:
    async def handler(request: Request) -> Response:
        data = await loader(request)
        if request.query_params.get("_data") == "1":
            return AppJSON(data, headers={"cache-control": "no-store"})
        return render_page(request, name, data)

    handler.__name__ = f"page_{name}"
    router.add_api_route(path, handler, methods=["GET"], include_in_schema=False)


_page("/", "home", home_data)
_page("/devices", "devices", devices_data)
_page("/groups", "groups", groups_data)
_page("/logs", "logs", logs_data)
_page("/rules", "rules", rules_data)
_page("/settings", "settings", settings_data)
_page("/timers", "timers", timers_data)
_page("/widgets", "widgets", widgets_data)
