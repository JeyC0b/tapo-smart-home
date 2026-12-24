"""What else uses a device: rules, timers, groups. Asked and tidied up before a device is deleted.

The foreign keys delete everything that points at a device. That is too much (a timer for eight
lamps disappears with the first one) and at the same time dangerous (a rule loses one of its
conditions and fires on the remaining ones), so the references are taken apart here first.
"""

from __future__ import annotations

from typing import Any

from . import db
from .rules import rule_steps
from .util import dumps, parse_json, to_int


def _marks(ids: list[int]) -> str:
    return ",".join(["%s"] * len(ids))


def _timer_devices(t: dict[str, Any]) -> list[int]:
    raw = parse_json(t.get("device_ids"), [])
    ids = [i for i in map(to_int, raw if isinstance(raw, list) else []) if i]
    return ids or [int(t["device_id"])]


async def usage(ids: list[int]) -> dict[str, Any]:
    """Names of the rules and groups and the number of pending timers that use any of the devices."""
    if not ids:
        return {"rules": [], "timers": 0, "groups": []}
    m = _marks(ids)
    rules = await db.q(
        f"""SELECT DISTINCT r.name FROM app_rules r
              LEFT JOIN app_rule_conditions c ON c.rule_id = r.id
              LEFT JOIN app_rule_actions a ON a.rule_id = r.id
             WHERE r.target_device_id IN ({m}) OR c.device_id IN ({m}) OR a.target_device_id IN ({m})
             ORDER BY r.name""", (*ids, *ids, *ids))
    deps = await db.q(f"SELECT name FROM app_dependencies WHERE source_device_id IN ({m}) OR target_device_id IN ({m})",
                      (*ids, *ids))
    groups = await db.q(
        f"""SELECT DISTINCT g.name FROM app_device_groups g JOIN app_device_group_members gm ON gm.group_id = g.id
             WHERE gm.device_id IN ({m}) ORDER BY g.name""", ids)
    timers = await db.q("SELECT device_id, device_ids FROM app_scheduled_tasks WHERE status = 'pending' AND is_revert = 0")
    return {"rules": [r["name"] for r in [*rules, *deps]], "groups": [g["name"] for g in groups],
            "timers": sum(1 for t in timers if set(_timer_devices(t)) & set(ids))}


async def release(c: db.TxConn, ids: list[int]) -> dict[str, list[str]]:
    """Prepare the deletion of devices. Returns the names of the rules that had to be switched off
    (`disabled_rules`) and of those that go with the devices, having nothing else to control (`deleted_rules`)."""
    if not ids:
        return {"disabled_rules": [], "deleted_rules": []}
    gone, m = set(ids), _marks(ids)

    # A rule without one of its conditions would be true more often than intended, and one without a
    # step does something else (the boiler without its pump).
    broken = await c.q(
        f"""SELECT id, name, enabled FROM app_rules r
             WHERE r.target_device_id IN ({m})
                OR EXISTS (SELECT 1 FROM app_rule_conditions c WHERE c.rule_id = r.id AND c.device_id IN ({m}))
                OR EXISTS (SELECT 1 FROM app_rule_actions a WHERE a.rule_id = r.id AND a.target_device_id IN ({m}))""",
        (*ids, *ids, *ids))
    if broken:
        await c.execute(f"UPDATE app_rules SET enabled = 0 WHERE id IN ({_marks([r['id'] for r in broken])})",
                        [r["id"] for r in broken])

    # The rule row mirrors its first step: point it at a step that stays. Without one the whole rule is deleted.
    lost: set[int] = set()
    for r in await c.q(f"SELECT * FROM app_rules WHERE target_device_id IN ({m})", ids):
        steps = rule_steps(r, await c.q("SELECT * FROM app_rule_actions WHERE rule_id = %s", (r["id"],)))
        left = next((s for s in steps if s.get("kind") != "wait" and s.get("target_device_id") not in gone), None)
        if left:
            await c.execute("UPDATE app_rules SET target_device_id = %s, action = %s, action_value = %s WHERE id = %s",
                            (left["target_device_id"], left["kind"], left.get("action_value"), r["id"]))
        else:
            lost.add(r["id"])

    # Timers go on for the remaining devices. (Older versions left ids of deleted devices in the lists.)
    alive = {d["id"] for d in await c.q("SELECT id FROM app_devices")} - gone
    for t in await c.q("SELECT id, device_id, device_ids FROM app_scheduled_tasks WHERE device_ids IS NOT NULL"):
        devices = _timer_devices(t)
        left_ids = [i for i in devices if i in alive]
        if left_ids and len(left_ids) < len(devices):
            await c.execute("UPDATE app_scheduled_tasks SET device_id = %s, device_ids = %s WHERE id = %s",
                            (left_ids[0], dumps(left_ids) if len(left_ids) > 1 else None, t["id"]))
    return {"disabled_rules": [r["name"] for r in broken if r["enabled"] and r["id"] not in lost],
            "deleted_rules": [r["name"] for r in broken if r["id"] in lost]}
