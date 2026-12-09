"""/api/rules and /api/dependencies."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter
from starlette.requests import Request

from ... import db
from ...errors import bad_request, fail
from ...rule_validation import (
    VALID_RULE_ACTIONS,
    VALID_TRIGGERS,
    first_action_mirror,
    insert_actions,
    insert_conditions,
    validate_actions,
    validate_conditions,
)
from ...util import dumps, parse_json, to_number
from ..common import AppJSON, ok, path_id, read_obj

router = APIRouter()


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


def _str_or_none(v: Any) -> str | None:
    return None if v is None or v == "" else str(v)


def _num_or_none(v: Any) -> float | None:
    return None if v is None or v == "" else to_number(v)


def _av(v: Any) -> str | None:
    if v is None:
        return None
    return v if isinstance(v, str) else dumps(v)


@router.post("/api/rules")
async def rules_create(request: Request):
    b = await read_obj(request)
    if not b.get("name"):
        bad_request("name required")
    trigger = b.get("trigger_type") or "sensor"
    if trigger not in VALID_TRIGGERS:
        bad_request("invalid trigger_type")
    conditions = b["conditions"] if isinstance(b.get("conditions"), list) else []
    actions = b["actions"] if isinstance(b.get("actions"), list) else []
    if trigger in ("sensor", "device_state") and not conditions:
        bad_request(f"at least one condition required for trigger {trigger}")
    validate_conditions(conditions)
    validate_actions(actions)

    if actions:
        mirror = first_action_mirror(actions)
        if mirror is None:
            bad_request("rule must contain at least one non-wait action")
    else:
        if not b.get("target_device_id"):
            bad_request("target_device_id (or actions[]) required")
        if not b.get("action"):
            bad_request("action (or actions[]) required")
        if b["action"] not in VALID_RULE_ACTIONS:
            bad_request("invalid action")
        dur = _num_or_none(b.get("duration_minutes"))
        mirror = {"target_device_id": int(to_number(b["target_device_id"]) or 0), "action": str(b["action"]),
                  "action_value": _av(b.get("action_value")), "duration_minutes": None if dur is None else int(dur)}

    async def run(c: db.TxConn) -> int:
        _, rule_id = await c.execute(
            """INSERT INTO app_rules
                 (name, enabled, trigger_type, target_device_id, action, action_value, duration_minutes,
                  cooldown_minutes, priority, start_time, end_time, days_mask)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
            (
                str(b["name"])[:128], 0 if b.get("enabled") in (False, 0) else 1, trigger,
                mirror["target_device_id"], mirror["action"], mirror["action_value"], mirror["duration_minutes"],
                int(to_number(b.get("cooldown_minutes")) or 0), int(to_number(b.get("priority")) or 0),
                _str_or_none(b.get("start_time")), _str_or_none(b.get("end_time")),
                int(to_number(b.get("days_mask")) if to_number(b.get("days_mask")) is not None else 127) & 127,
            ),
        )
        await insert_conditions(c, rule_id, conditions)
        await insert_actions(c, rule_id, actions)
        return rule_id

    return AppJSON({"id": await db.tx(run)})


RULE_FIELDS = ("name", "enabled", "trigger_type", "target_device_id", "action", "action_value", "duration_minutes",
               "cooldown_minutes", "priority", "start_time", "end_time", "days_mask")


@router.patch("/api/rules/{rule_id}")
async def rules_update(rule_id: str, request: Request):
    rid = path_id(rule_id)
    if not await db.q1("SELECT id FROM app_rules WHERE id = %s", (rid,)):
        fail(404, "not_found", "Rule not found.")
    b = await read_obj(request)
    values: dict[str, Any] = {}
    for k, v in b.items():
        if k not in RULE_FIELDS:
            continue
        if k == "action_value":
            values[k] = _av(v)
        elif k == "enabled":
            values[k] = 1 if v else 0
        else:
            values[k] = None if v == "" else v
    if "trigger_type" in values and values["trigger_type"] not in VALID_TRIGGERS:
        bad_request("invalid trigger_type")
    if "action" in values and values["action"] not in VALID_RULE_ACTIONS:
        bad_request("invalid action")
    if "days_mask" in values:
        n = to_number(values["days_mask"])
        values["days_mask"] = 127 if n is None else int(n) & 127

    conditions = b.get("conditions") if isinstance(b.get("conditions"), list) else None
    actions = b.get("actions") if isinstance(b.get("actions"), list) else None
    # Validate everything before writing anything.
    if conditions is not None:
        validate_conditions(conditions)
    if actions is not None:
        validate_actions(actions)
        mirror = first_action_mirror(actions) if actions else None
        if mirror:
            for k, v in mirror.items():
                if k not in b:  # the caller's explicit legacy fields win
                    values[k] = v
    if not values and conditions is None and actions is None:
        bad_request("no fields")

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
    name = str(b.get("name") or "").strip()
    src, tgt = to_number(b.get("source_device_id")), to_number(b.get("target_device_id"))
    if not name:
        bad_request("name required")
    if src is None or tgt is None:
        bad_request("source/target device id required")
    _, dep_id = await db.execute(
        """INSERT INTO app_dependencies (name, enabled, source_device_id, source_state, target_device_id, required_state)
           VALUES (%s,1,%s,%s,%s,%s)""",
        (name[:128], int(src), 1 if b.get("source_state") else 0, int(tgt), 1 if b.get("required_state") else 0),
    )
    return AppJSON({"id": dep_id})


@router.delete("/api/dependencies/{dep_id}")
async def deps_delete(dep_id: str):
    await db.execute("DELETE FROM app_dependencies WHERE id = %s", (path_id(dep_id),))
    return ok()
