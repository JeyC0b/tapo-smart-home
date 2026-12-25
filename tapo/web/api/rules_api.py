"""/api/rules and /api/dependencies."""

from __future__ import annotations

import re
from typing import Any

from fastapi import APIRouter
from starlette.requests import Request

from ... import db
from ...errors import bad_request, fail, invalid
from ...rule_validation import (
    VALID_RULE_ACTIONS,
    VALID_TRIGGERS,
    first_action_mirror,
    insert_actions,
    insert_conditions,
    validate_actions,
    validate_conditions,
)
from ...util import clamp, dumps, parse_json, to_number
from ..common import AppJSON, ok, path_id, read_obj, text_or_none

router = APIRouter()

_HHMM = re.compile(r"^([01]?\d|2[0-3]):[0-5]\d(:[0-5]\d)?$")


async def load_rules() -> list[dict[str, Any]]:
    rules = await db.q("SELECT * FROM app_rules ORDER BY priority DESC, id")
    conds = await db.q("SELECT * FROM app_rule_conditions ORDER BY rule_id, position")
    acts = await db.q("SELECT * FROM app_rule_actions ORDER BY rule_id, position")
    cond_by: dict[int, list] = {}
    act_by: dict[int, list] = {}
    for c in conds:
        cond_by.setdefault(c["rule_id"], []).append(c)
    for a in acts:
        a["action_value"] = parse_json(a.get("action_value"), None)
        act_by.setdefault(a["rule_id"], []).append(a)
    return [{**r, "conditions": cond_by.get(r["id"], []), "actions": act_by.get(r["id"], [])} for r in rules]


@router.get("/api/rules")
async def rules_list():
    return AppJSON(await load_rules())


def _rule_values(b: dict[str, Any]) -> dict[str, Any]:
    """Validated columns of app_rules for the keys present in a request body."""
    v: dict[str, Any] = {}
    if "name" in b:
        v["name"] = text_or_none(b["name"], 128)
        if not v["name"]:
            invalid("name")
    if "enabled" in b:
        v["enabled"] = 1 if b["enabled"] else 0
    if "trigger_type" in b:
        if b["trigger_type"] not in VALID_TRIGGERS:
            invalid("trigger_type")
        v["trigger_type"] = b["trigger_type"]
    for k, lo, hi in (("cooldown_minutes", 0, 43_200), ("priority", -1000, 1000)):
        if k in b:
            v[k] = int(clamp(to_number(b[k]) or 0, lo, hi))
    for k in ("start_time", "end_time"):
        if k in b:
            if b[k] and not _HHMM.match(str(b[k])):
                invalid(k)
            v[k] = str(b[k]) if b[k] else None
    if "days_mask" in b:
        n = to_number(b["days_mask"])
        v["days_mask"] = 127 if n is None else int(n) & 127
    # The legacy single action. The UI always sends actions[].
    if "target_device_id" in b:
        v["target_device_id"] = int(to_number(b["target_device_id"]) or 0)
    if "action" in b:
        if b["action"] not in VALID_RULE_ACTIONS:
            invalid("action")
        v["action"] = b["action"]
    if "action_value" in b:
        av = parse_json(b["action_value"])
        v["action_value"] = dumps(av) if isinstance(av, (dict, list)) else None
    if "duration_minutes" in b:
        n = to_number(b["duration_minutes"])
        v["duration_minutes"] = None if n is None else int(clamp(n, 1, 43_200))
    return v


def _check(r: dict[str, Any]) -> None:
    """A rule that watches only the clock needs a time or a day, or it would simply always be true."""
    if r.get("trigger_type") == "time" and not (r.get("start_time") or r.get("end_time")) \
            and (r.get("days_mask") or 127) == 127:
        fail(400, "rule_needs_window", "A rule that is triggered by time only needs a time window or selected days.")
    if r.get("days_mask") == 0:
        fail(400, "rule_no_day", "Select at least one day.")


async def _check_devices(conditions: list[Any] | None, actions: list[Any] | None, *more: Any) -> None:
    ids = {int(to_number(x) or 0) for x in more}
    ids |= {int(to_number(c.get("device_id")) or 0) for c in conditions or [] if (c.get("source_type") or "device") == "device"}
    ids |= {int(to_number(a.get("target_device_id")) or 0) for a in actions or [] if a.get("kind") != "wait"}
    if ids:
        found = await db.q(f"SELECT id FROM app_devices WHERE id IN ({','.join(['%s'] * len(ids))})", list(ids))
        if len(found) != len(ids):
            fail(400, "device_not_found", "One of the devices no longer exists.")


@router.post("/api/rules")
async def rules_create(request: Request):
    b = await read_obj(request)
    values = {"trigger_type": "sensor", "days_mask": 127, **_rule_values({"name": None, **b})}
    conditions = b["conditions"] if isinstance(b.get("conditions"), list) else []
    actions = b["actions"] if isinstance(b.get("actions"), list) else []
    if values["trigger_type"] != "time" and not conditions:
        bad_request("at least one condition required")
    _check(values)
    await validate_conditions(conditions)
    validate_actions(actions)
    if actions:
        values.update(first_action_mirror(actions))
    elif not values.get("target_device_id") or not values.get("action"):
        bad_request("actions[] required")
    await _check_devices(conditions, actions, values["target_device_id"])

    async def run(c: db.TxConn) -> int:
        _, rule_id = await c.execute(
            f"INSERT INTO app_rules ({', '.join(values)}) VALUES ({', '.join(['%s'] * len(values))})",
            tuple(values.values()))
        await insert_conditions(c, rule_id, conditions)
        await insert_actions(c, rule_id, actions)
        return rule_id

    return AppJSON({"id": await db.tx(run)})


@router.patch("/api/rules/{rule_id}")
async def rules_update(rule_id: str, request: Request):
    rid = path_id(rule_id)
    old = await db.q1("SELECT * FROM app_rules WHERE id = %s", (rid,))
    if not old:
        fail(404, "not_found", "Rule not found.")
    b = await read_obj(request)
    values = _rule_values(b)
    conditions = b.get("conditions") if isinstance(b.get("conditions"), list) else None
    actions = b.get("actions") if isinstance(b.get("actions"), list) else None
    if not values and conditions is None and actions is None:
        fail(400, "no_changes", "No changes provided.")
    # Validate everything before writing anything. A plain on/off of an old rule is always allowed.
    if values.keys() - {"enabled"}:
        _check({**old, **values})
    if conditions is not None:
        await validate_conditions(conditions)
    if (conditions is not None or values.get("enabled")) and {**old, **values}["trigger_type"] != "time":
        # Also when it is switched on again: a deleted device may have taken its last condition with it.
        left = len(conditions) if conditions is not None else (await db.q1(
            "SELECT COUNT(*) AS c FROM app_rule_conditions WHERE rule_id = %s", (rid,)))["c"]
        if not left:
            fail(400, "rule_no_condition", "The rule has no condition.")
    if actions:
        validate_actions(actions)
        values.update(first_action_mirror(actions))
    elif actions is not None and not (values.get("target_device_id") and values.get("action")):
        bad_request("actions[] required")
    await _check_devices(conditions, actions, *([values["target_device_id"]] if "target_device_id" in values else []))

    async def run(c: db.TxConn) -> None:
        if values:
            cols = ", ".join(f"{k} = %s" for k in values)
            await c.execute(f"UPDATE app_rules SET {cols} WHERE id = %s", (*values.values(), rid))
        if conditions is not None:
            await c.execute("DELETE FROM app_rule_conditions WHERE rule_id = %s", (rid,))
            await insert_conditions(c, rid, conditions)
        if actions is not None:
            await c.execute("DELETE FROM app_rule_actions WHERE rule_id = %s", (rid,))
            await insert_actions(c, rid, actions)

    await db.tx(run)
    return ok()


@router.delete("/api/rules/{rule_id}")
async def rules_delete(rule_id: str):
    await db.execute("DELETE FROM app_rules WHERE id = %s", (path_id(rule_id),))
    return ok()


@router.get("/api/dependencies")
async def deps_list():
    return AppJSON(await db.q("SELECT * FROM app_dependencies ORDER BY id"))


@router.post("/api/dependencies")
async def deps_create(request: Request):
    b = await read_obj(request)
    src, tgt = to_number(b.get("source_device_id")), to_number(b.get("target_device_id"))
    if not src or not tgt:
        fail(400, "dep_devices", "Pick the source and the target device.")
    if int(src) == int(tgt):
        fail(400, "dep_same_device", "The source and the target must be different devices.")
    await _check_devices(None, None, src, tgt)
    _, dep_id = await db.execute(
        """INSERT INTO app_dependencies (name, enabled, source_device_id, source_state, target_device_id, required_state)
           VALUES (%s,1,%s,%s,%s,%s)""",
        (text_or_none(b.get("name"), 128) or "", int(src), 1 if b.get("source_state") else 0, int(tgt),
         1 if b.get("required_state") else 0),
    )
    return AppJSON({"id": dep_id})


@router.patch("/api/dependencies/{dep_id}")
async def deps_update(dep_id: str, request: Request):
    b = await read_obj(request)
    if "enabled" not in b:
        fail(400, "no_changes", "No changes provided.")
    await db.execute("UPDATE app_dependencies SET enabled = %s WHERE id = %s", (1 if b["enabled"] else 0, path_id(dep_id)))
    return ok()


@router.delete("/api/dependencies/{dep_id}")
async def deps_delete(dep_id: str):
    await db.execute("DELETE FROM app_dependencies WHERE id = %s", (path_id(dep_id),))
    return ok()
