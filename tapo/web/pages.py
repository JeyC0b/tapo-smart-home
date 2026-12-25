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
from ..rules import running_chains
from ..settings import get_all_settings
from ..tasks import pending_countdowns
from ..util import now, parse_json, to_int
from ..widget_cache import SOURCE_KEYS, stored_value
from .api.auth_api import public_settings
from .api.groups_api import group_state, is_switchable, load_members
from .api.rules_api import load_rules
from .api.timers_api import list_timers
from .common import AppJSON, is_admin, query_int
from .render import render_page

router = APIRouter()

HOME_KINDS = ("sensor", "motion", "contact", "leak", "switch", "plug", "bulb", "fan", "strip", "button", "hub")
# What the cards need to know about a device; the lists of library modules stay on the Devices page.
# All a tile needs to know about an HTTP widget. Where the value comes from stays on the Widgets page:
# the URL or the request body may contain an API key.
HTTP_DISPLAY_KEYS = {
    "show_title", "title_size", "title_align", "title_weight", "title_color", "align", "vertical_align",
    "value_size", "value_weight", "value_color", "refresh_seconds", "decimals", "show_refresh_time", "layout",
    "prefix", "prefix_size", "prefix_weight", "prefix_color", "suffix", "suffix_size", "suffix_weight", "suffix_color",
}
CARD_CAPS = ("brightness", "color", "color_temp", "light_effect", "fan", "energy", "can_toggle", "is_momentary",
             "countdown_native")


def _kinds(kinds: tuple[str, ...]) -> str:
    return ", ".join(f"'{k}'" for k in kinds)  # literals from this module only


def _card(d: dict[str, Any]) -> dict[str, Any]:
    """Trim the capabilities and make sure that the device has a name people can read."""
    caps = parse_json(d.get("capabilities"), {}) or {}
    d["capabilities"] = {k: caps[k] for k in CARD_CAPS if caps.get(k)}
    model = d.pop("model", None)
    if not d.get("custom_name") and not d.get("tapo_alias"):
        d["tapo_alias"] = f"{model or d.get('kind')} #{d['id']}"
    return d


def _http_values(rows: list[dict[str, Any]]) -> dict[int, dict[str, Any]]:
    """Take the stored values out of widget rows, so the tiles need not wait for their first request."""
    out = {}
    for w in rows:
        stored = stored_value(w)
        for k in ("cached_value", "cached_at", "cache_error"):
            w.pop(k, None)
        if w["kind"] == "http" and (stored["cached_at"] or stored["error"]):
            out[w["id"]] = stored
    return out


async def home_data(request: Request) -> dict[str, Any]:
    """Data of the dashboard. This is the one page guests can open: they get only what it draws for them."""
    admin = is_admin(request)
    devices = [_card(d) for d in await db.q(
        f"""SELECT id, kind, custom_name, tapo_alias, model, room, capabilities, is_momentary, online, last_seen_at,
                   temperature, humidity, state, brightness, hsv, color_temp, fan_speed, battery, motion, energy_w,
                   guest_control, excluded, on_home, home_x, home_y, home_width, home_height
              FROM app_devices WHERE kind IN ({_kinds(HOME_KINDS)})
             ORDER BY home_y, home_x, sort_order, id"""
    )]
    # The administrator also gets hidden group tiles: adding the group again must reuse them.
    widgets = await db.q(
        f"""SELECT id, kind, title, config, on_home, home_x, home_y, home_width, home_height, enabled,
                   cached_value, cached_at, cache_error
              FROM app_widgets WHERE {"enabled = 1 OR kind = 'group'" if admin else "enabled = 1 AND on_home = 1"}
             ORDER BY home_y, home_x, id"""
    )
    http_values = _http_values(widgets)
    for w in widgets:
        w["config"] = parse_json(w.get("config"), {}) or {}
        if w["kind"] == "http":
            w["config"] = {k: v for k, v in w["config"].items() if k in HTTP_DISPLAY_KEYS}
        else:  # left over when the kind was changed in the editor
            w["config"] = {k: v for k, v in w["config"].items() if k not in SOURCE_KEYS}
    countdowns = await pending_countdowns()
    members = await load_members()
    groups = await db.q("SELECT id, name, icon, room, enabled, config FROM app_device_groups WHERE enabled = 1 ORDER BY name, id")

    if not admin:
        shown_groups = {to_int(w["config"].get("group_id")) for w in widgets if w["kind"] == "group"}
        groups = [g for g in groups if g["id"] in shown_groups]
    used = {to_int(w["config"].get("device_id")) for w in widgets if w["kind"] in ("device", "sensor")}
    used |= {m["device_id"] for g in groups for m in members.get(g["id"], [])}
    # A hidden device has no tile and is not offered; groups and widgets that use it go on working.
    for d in devices:
        d["on_home"] = 0 if d["excluded"] else d["on_home"]
    devices = [d for d in devices if d["id"] in used or (not d["excluded"] if admin else d["on_home"])]

    for d in devices:
        d["countdowns"] = countdowns.get(f"device:{d['id']}", [])
    for g in groups:
        ms = members.get(g["id"], [])
        g.update(config=parse_json(g.get("config"), None), countdowns=countdowns.get(f"group:{g['id']}", []),
                 members=[m["device_id"] for m in ms if is_switchable(m)])
    return {"devices": devices, "widgets": widgets, "groups": groups, "httpValues": http_values, "isAdmin": admin,
            "groupStates": {g["id"]: group_state(members.get(g["id"], [])) for g in groups}}


async def devices_data(_: Request) -> dict[str, Any]:
    devices = await db.q(
        """SELECT d.*, h.name AS hub_name FROM app_devices d LEFT JOIN app_hubs h ON h.id = d.hub_id
            ORDER BY d.kind, COALESCE(d.custom_name, d.tapo_alias, d.device_id), d.id"""
    )
    for d in devices:
        caps = parse_json(d.get("capabilities"), None)
        d["capabilities"] = {"modules": (caps or {}).get("modules") or []}
    hubs = await db.q(
        """SELECT h.id, h.name, h.ip, h.username, h.enabled, h.kind, h.poll_interval_seconds, h.last_polled_at,
                  COUNT(d.id) AS child_count, COALESCE(SUM(d.online = 0), 0) AS offline_count
             FROM app_hubs h LEFT JOIN app_devices d ON d.hub_id = h.id
            GROUP BY h.id ORDER BY h.kind DESC, h.name, h.id"""
    )
    return {"devices": devices, "hubs": hubs}


async def groups_data(_: Request) -> dict[str, Any]:
    groups = await db.q("SELECT id, name, icon, room, enabled, config FROM app_device_groups ORDER BY name, id")
    members = await load_members()
    in_use = {m["device_id"] for ms in members.values() for m in ms}
    devices = await db.q(
        """SELECT id, custom_name, tapo_alias, device_id, kind, room, capabilities, excluded FROM app_devices
            ORDER BY room, custom_name, tapo_alias, id"""
    )
    # Sensors and buttons cannot be switched; those that already are members stay visible to be removed.
    devices = [d for d in devices if d["id"] in in_use or (is_switchable(d) and not d["excluded"])]
    for d in devices:
        d["switchable"] = is_switchable(d)
        del d["capabilities"]
    for g in groups:
        ms = members.get(g["id"], [])
        g.update(config=parse_json(g.get("config"), None), counts=group_state(ms),
                 members=[{k: v for k, v in m.items() if k != "capabilities"} for m in ms])
    return {"groups": groups, "devices": devices}


LOG_LEVELS = ("debug", "info", "warn", "error")


async def logs_data(request: Request) -> dict[str, Any]:
    qp = request.query_params
    size = min(500, max(20, query_int(request, "size", 100)))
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
        where.append("(message LIKE %s ESCAPE '!' OR meta LIKE %s ESCAPE '!')")
        like = "%" + "".join("!" + ch if ch in "%_!" else ch for ch in text) + "%"
        args += [like, like]
    where_sql = f"WHERE {' AND '.join(where)}" if where else ""
    total = int((await db.q1(f"SELECT COUNT(*) AS c FROM app_logs {where_sql}", args) or {}).get("c") or 0)
    pages = max(1, -(-total // size))
    page = min(max(1, query_int(request, "page", 1)), pages)
    logs = await db.q(
        f"""SELECT id, level, source, message, meta, created_at FROM app_logs {where_sql}
             ORDER BY id DESC LIMIT %s OFFSET %s""",
        [*args, size, (page - 1) * size],
    )
    sources = [r["source"] for r in await db.q("SELECT source FROM app_logs GROUP BY source ORDER BY source")
               if r.get("source")]
    return {"logs": logs, "page": page, "pageSize": size, "total": total, "totalPages": pages,
            "filters": {"level": level, "source": source, "q": text}, "sources": sources}


RULE_DEVICE_KINDS = ("sensor", "motion", "contact", "leak", "switch", "plug", "bulb", "fan", "strip")


async def rules_data(_: Request) -> dict[str, Any]:
    devices = [_card(d) for d in await db.q(
        f"""SELECT id, kind, custom_name, tapo_alias, model, room, capabilities, online, excluded
              FROM app_devices WHERE kind IN ({_kinds(RULE_DEVICE_KINDS)})
             ORDER BY kind, COALESCE(custom_name, tapo_alias, device_id), id"""
    )]
    return {"devices": devices, "rules": await load_rules(), "running": running_chains(),
            "rulesEnabled": (await get_all_settings())["rules_enabled"],
            "deps": await db.q("SELECT * FROM app_dependencies ORDER BY id")}


async def settings_data(request: Request) -> dict[str, Any]:
    local = now().astimezone()
    return {"settings": public_settings(await get_all_settings(), True),
            # Time windows and weekdays are evaluated in this zone; the page warns when the browser has another one.
            "server": {"time": local, "zone": local.tzname(), "offset_minutes": int(local.utcoffset().total_seconds() // 60)}}


async def timers_data(request: Request) -> dict[str, Any]:
    qp = request.query_params
    data = await list_timers(qp.get("view") or "pending", query_int(request, "page", 1), query_int(request, "size", 50))
    devices = [d for d in await db.q(
        """SELECT id, kind, custom_name, tapo_alias, device_id, room, excluded, capabilities FROM app_devices
            ORDER BY room, COALESCE(custom_name, tapo_alias, device_id), id"""
    ) if is_switchable(d)]  # by its abilities: a power strip is stored as kind "hub"
    for d in devices:
        del d["capabilities"]
    return {**data, "devices": devices}


async def widgets_data(_: Request) -> dict[str, Any]:
    widgets = await db.q(
        """SELECT id, kind, title, config, on_home, enabled, created_at, cached_value, cached_at, cache_error
             FROM app_widgets ORDER BY id DESC""")
    http_values = _http_values(widgets)
    for w in widgets:
        w["config"] = parse_json(w.get("config"), {}) or {}
    devices = [_card(d) for d in await db.q(
        """SELECT id, kind, custom_name, tapo_alias, model, room, state, brightness, temperature, humidity,
                  battery, energy_w, motion, online, last_seen_at, capabilities, excluded
             FROM app_devices
            ORDER BY room, COALESCE(custom_name, tapo_alias, device_id), id"""
    )]
    members = await load_members()
    groups = await db.q("SELECT id, name, icon, room, config FROM app_device_groups WHERE enabled = 1 ORDER BY name, id")
    for g in groups:
        g["config"] = parse_json(g.get("config"), None)
    return {"widgets": widgets, "devices": devices, "groups": groups, "httpValues": http_values,
            "groupStates": {g["id"]: group_state(members.get(g["id"], [])) for g in groups}}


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
