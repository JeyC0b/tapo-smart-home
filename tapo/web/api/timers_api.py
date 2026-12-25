"""/api/timers — scheduled tasks."""

from __future__ import annotations

import datetime as dt
import re
from typing import Any, NoReturn

from fastapi import APIRouter
from starlette.requests import Request

from ... import db
from ...errors import fail, invalid
from ...rules import end_replanned
from ...tasks import (
    REPEAT_KINDS,
    TIMER_ACTIONS,
    end_dropped,
    give_up_retries,
    is_executing,
    is_vacation,
    leads_nowhere,
    plan_first_run,
    skip_next_run,
)
from ...util import clamp, dumps, local_after, now, parse_client_datetime, parse_json, to_number
from ..common import AppJSON, ok, path_id, query_int, read_obj, text_or_none

router = APIRouter()

VIEWS = {
    # view: (WHERE, ORDER BY); history is sorted by when a timer ran, not by when it was created
    "pending": ("WHERE t.status = 'pending'", "COALESCE(t.retry_at, t.run_at), t.id"),
    "history": ("WHERE t.status <> 'pending'", "COALESCE(t.executed_at, t.run_at) DESC, t.id DESC"),
    "all": ("", "t.run_at DESC, t.id DESC"),
}


async def list_timers(view: str, page: int, size: int) -> dict[str, Any]:
    view = view if view in VIEWS else "pending"
    where, order = VIEWS[view]
    size = min(200, max(10, size))
    total = int((await db.q1(f"SELECT COUNT(*) AS c FROM app_scheduled_tasks t {where}") or {}).get("c") or 0)
    pages = max(1, -(-total // size))
    page = min(max(1, page), pages)
    rows = await db.q(
        f"""SELECT t.*, d.custom_name, d.tapo_alias, d.device_id AS device_uid
              FROM app_scheduled_tasks t LEFT JOIN app_devices d ON d.id = t.device_id
              {where} ORDER BY {order} LIMIT %s OFFSET %s""",
        (size, (page - 1) * size),
    )
    for r in rows:  # "on for an hour" and "off for an hour" overlap: one of the switch-backs will have nothing to do
        r["stays"] = r["status"] == "pending" and bool(r["is_revert"]) and await leads_nowhere(r, r["run_at"])
    return {"timers": rows, "total": total, "page": page, "pageSize": size, "totalPages": pages, "view": view}


@router.get("/api/timers")
async def timers_list(request: Request):
    return AppJSON(await list_timers(request.query_params.get("view") or "pending",
                                     query_int(request, "page", 1), query_int(request, "size", 50)))


# ---------------------------------------------------------------- values

_HHMM = re.compile(r"^([01]?\d|2[0-3]):[0-5]\d(:[0-5]\d)?$")
MAX_DELAY = 10 * 366 * 86_400  # seconds
_NUMBERS = {  # column: (minimum, maximum, default when it is empty)
    "repeat_interval": (1, 10_000, 1),
    "duration_minutes": (1, 43_200, None),
    "random_min_minutes": (1, 1440, None),
    "random_max_minutes": (1, 1440, None),
    "vacation_min_per_day": (1, 50, None),
    "vacation_max_per_day": (1, 50, None),
    "vacation_min_duration_min": (1, 1440, None),
    "vacation_max_duration_min": (1, 1440, None),
    "vacation_dim_chance": (0, 100, None),
}
# A change of any of these plans the next run anew.
_SCHEDULE = ("run_at", "repeat_kind", "repeat_interval", "days_mask", "is_random", "random_window_start",
             "random_window_end", "vacation_min_per_day", "vacation_max_per_day")


async def _values(b: dict[str, Any]) -> dict[str, Any]:
    """Validated column values of the keys present in a request body (create and edit alike)."""
    v: dict[str, Any] = {}
    if "action" in b:
        if b["action"] not in TIMER_ACTIONS:
            invalid("action")
        v["action"] = b["action"]
    if "repeat_kind" in b:
        if b["repeat_kind"] not in REPEAT_KINDS:
            invalid("repeat_kind")
        v["repeat_kind"] = b["repeat_kind"]
    for k, limit in (("title", 128), ("note", 255)):
        if k in b:
            v[k] = text_or_none(b[k], limit)
    for k, (lo, hi, empty) in _NUMBERS.items():
        if k in b:
            n = to_number(b[k])
            if n is None and b[k] not in (None, ""):
                invalid(k)
            if k == "duration_minutes" and n is not None and n < 1:
                fail(400, "timer_duration", "Enter a duration of at least 1 minute.")
            v[k] = empty if n is None else int(clamp(n, lo, hi))
    if "days_mask" in b:
        n = to_number(b["days_mask"])
        v["days_mask"] = (127 if n is None else int(n) & 127) or 127
    for k in ("is_random", "vacation_pick_one"):
        if k in b:
            v[k] = 1 if b[k] else 0
    for k in ("random_window_start", "random_window_end"):
        if k in b:
            if b[k] and not _HHMM.match(str(b[k])):
                fail(400, "timer_bad_time", "Invalid time.")
            v[k] = "{:0>2}:{}:00".format(*str(b[k]).split(":")[:2]) if b[k] else None
    for k in ("run_at", "repeat_until"):
        if k in b:
            v[k] = parse_client_datetime(b[k])
            if v[k] is None and b[k]:
                fail(400, "timer_bad_time", "Invalid date/time.")
    if "device_ids" in b or "device_id" in b:
        raw = b["device_ids"] if isinstance(b.get("device_ids"), list) else [b.get("device_id")]
        ids = list(dict.fromkeys(int(n) for n in map(to_number, raw) if n and n > 0))
        if not ids:
            fail(400, "timer_no_device", "Select at least one device.")
        found = await db.q(f"SELECT id FROM app_devices WHERE id IN ({','.join(['%s'] * len(ids))})", ids)
        if len(found) != len(ids):
            fail(400, "device_not_found", "One of the devices no longer exists.")
        v["device_id"], v["device_ids"] = ids[0], dumps(ids) if len(ids) > 1 else None
    return v


def _repeats(t: dict[str, Any]) -> bool:
    return (t.get("repeat_kind") or "once") != "once" or bool(t.get("is_random"))


def _check(t: dict[str, Any]) -> None:
    """Rules that concern several values of the resulting timer."""
    vacation = t.get("is_random") and t["action"] == "on"
    if (t["action"] in ("on_for", "off_for") and not t.get("duration_minutes")) or (vacation and not (
            0 < (t.get("vacation_min_duration_min") or 0) <= (t.get("vacation_max_duration_min") or 0))):
        fail(400, "timer_duration", "Enter a duration of at least 1 minute.")
    if t.get("is_random"):
        if not is_vacation(t):
            fail(400, "timer_bad_time", "Enter the time window.")
    elif not t.get("run_at"):
        fail(400, "timer_bad_time", "Missing run time.")


async def _plan(t: dict[str, Any], exclude_id: int = 0) -> dt.datetime:
    if not _repeats(t) and t["run_at"] < now() - dt.timedelta(seconds=60):
        fail(400, "timer_in_past", "This time has already passed.")
    run_at = await plan_first_run(t, exclude_id=exclude_id)
    if run_at is None or (t.get("repeat_until") and run_at > t["repeat_until"]):
        fail(400, "timer_never", "With these settings the timer would never run.")
    return run_at


def _too_late() -> NoReturn:
    # The page was open while it ran. Its next occurrence is another row; changing this one does nothing.
    fail(409, "timer_finished", "This timer has already run. The list was refreshed.")


def _rows(t: dict[str, Any], whole: bool) -> tuple[str, tuple[int, ...]]:
    """WHERE for a row, or (`whole`) for a repeating timer: with the next run, which is queued as another
    row as soon as this one starts. Automatic switch-offs that are still due stay."""
    if not whole:
        return "id = %s", (t["id"],)
    root = t.get("parent_task_id") or t["id"]
    return "(id = %s OR (status = 'pending' AND is_revert = 0 AND (id = %s OR parent_task_id = %s)))", (t["id"], root, root)


# ---------------------------------------------------------------- create / edit / delete

@router.post("/api/timers")
async def timers_create(request: Request):
    b = await read_obj(request)
    if not b.get("run_at") and (seconds := to_number(b.get("in_seconds")) or 0) > 0:
        if seconds > MAX_DELAY:
            fail(400, "timer_bad_time", "Invalid date/time.")
        b["run_at"] = local_after(seconds)
    t = {"action": None, "repeat_kind": "once", "repeat_interval": 1, "days_mask": 127, "is_random": 0,
         **await _values(b)}
    if t["action"] is None:
        invalid("action")
    if "device_id" not in t:
        fail(400, "timer_no_device", "Select at least one device.")
    if t["is_random"] and t["repeat_kind"] == "once":
        t["repeat_kind"] = "daily"
    _check(t)
    if not _repeats(t):
        t["repeat_until"] = None  # the form hides it
    if t["repeat_kind"] == "monthly" and t.get("run_at"):
        t["repeat_day"] = t["run_at"].day
    t["run_at"] = await _plan(t)
    _, timer_id = await db.execute(
        f"INSERT INTO app_scheduled_tasks ({', '.join(t)}) VALUES ({', '.join(['%s'] * len(t))})", tuple(t.values()))
    return ok({"ok": True, "id": timer_id, "run_at": t["run_at"]})


@router.patch("/api/timers/{timer_id}")
async def timers_update(timer_id: str, request: Request):
    """Edit a pending timer, or cancel it with {status: 'cancelled'}; {whole: true} ends its repetition."""
    tid = path_id(timer_id)
    b = await read_obj(request)
    values = await _values(b)
    cancel = b.get("status") == "cancelled"
    if "status" in b and not cancel:
        invalid("status")
    if not values and not cancel:
        fail(400, "no_changes", "No changes provided.")

    old = await db.q1("SELECT * FROM app_scheduled_tasks WHERE id = %s", (tid,))
    if not old:
        fail(404, "not_found", "Timer not found.")
    if cancel:
        where, args = _rows(old, bool(b.get("whole")))
        await give_up_retries(where, args)
        n, _ = await db.execute(
            f"""UPDATE app_scheduled_tasks SET status = 'cancelled', executed_at = NOW(), retry_at = NULL, retry_targets = NULL
                 WHERE status = 'pending' AND {where}""", args)
        if not n:
            _too_late()
        if old["is_revert"]:
            await end_dropped(old)
        return ok()
    if old["status"] != "pending":
        _too_late()

    t = {**old, **values}
    if t["is_random"] and t["repeat_kind"] == "once":
        t["repeat_kind"] = values["repeat_kind"] = "daily"
    _check(t)
    if not _repeats(t):
        t["repeat_until"] = values["repeat_until"] = None
    # The form shows minutes only: the same minute is not a change.
    if "run_at" in values and values["run_at"] and values["run_at"] == old["run_at"].replace(second=0):
        t["run_at"] = values["run_at"] = old["run_at"]
    if values.get("run_at", 1) is None:
        del values["run_at"]
        t["run_at"] = old["run_at"]
    replan = any(values.get(k, old[k]) != old[k] for k in _SCHEDULE)
    moved = values.get("device_id", old["device_id"]) != old["device_id"] or (
        "device_ids" in values and parse_json(values["device_ids"]) != parse_json(old["device_ids"]))
    retarget = moved or t["action"] != old["action"]
    if moved or _repeats(t) or t["action"] not in ("on", "off", "toggle"):
        values["origin"] = None  # no longer what the card can show and cancel: an ordinary timer from now on
    if replan:
        # The form always sends the planned date; in February that is the 28th of a timer for the 31st.
        if t["repeat_kind"] == "monthly" and (old["repeat_kind"] != "monthly" or t["run_at"].date() != old["run_at"].date()):
            t["repeat_day"] = values["repeat_day"] = t["run_at"].day
        values["run_at"] = await _plan(t, exclude_id=tid)
    elif t.get("repeat_until") and t["run_at"] > t["repeat_until"]:
        fail(400, "timer_never", "With these settings the timer would never run.")
    if replan or retarget:
        # A new schedule or other devices: the attempts so far concern the previous run.
        values.update(attempt_count=0, retry_at=None, retry_targets=None, error_message=None)
    changed = old["is_revert"] and (retarget or _repeats(t))
    if changed:  # an automatic switch-back with another action or device is an ordinary timer from now on
        values.update(is_revert=0, base_state=None, rule_id=None, parent_task_id=None)
    elif old["base_state"] is not None and replan:  # and one with another time is carried out in any case
        values["base_state"] = int(t["action"] == "on")
    values["next_created"] = 0

    async def run(c: db.TxConn) -> int:
        locked = await c.q("SELECT status, next_created FROM app_scheduled_tasks WHERE id = %s FOR UPDATE", (tid,))
        if not locked or locked[0]["status"] != "pending" or is_executing(tid):
            return 0
        if locked[0]["next_created"]:
            # It is being retried and the following run is already queued: that one still has the old
            # settings. Drop it, this row continues the timer.
            queued = await c.q("""SELECT id FROM app_scheduled_tasks
                                   WHERE parent_task_id = %s AND status = 'pending' AND is_revert = 0 AND id <> %s FOR UPDATE""",
                               (old.get("parent_task_id") or tid, tid))
            if any(is_executing(q["id"]) for q in queued):
                return 0  # the next run has started and is about to take over
            for q in queued:
                await c.execute("DELETE FROM app_scheduled_tasks WHERE id = %s", (q["id"],))
        await c.execute(f"UPDATE app_scheduled_tasks SET {', '.join(f'{k} = %s' for k in values)} WHERE id = %s",
                        (*values.values(), tid))
        return 1

    stays = {"on_for": "on", "off_for": "off"}.get(old["action"]) == t["action"]  # "for N minutes" became "for good"
    if (replan or retarget) and not stays and not is_executing(tid):
        await give_up_retries("id = %s", (tid,))
    if not await db.tx(run):
        _too_late()
    if changed:
        await end_dropped(old)
    elif old["is_revert"] and old["rule_id"]:
        end_replanned(old["rule_id"], old["device_id"])
    return ok({"ok": True, "run_at": values.get("run_at", old["run_at"])})


@router.post("/api/timers/{timer_id}/skip")
async def timers_skip(timer_id: str):
    """Leave out the next run of a repeating timer."""
    t = await db.q1("SELECT * FROM app_scheduled_tasks WHERE id = %s", (path_id(timer_id),))
    if not t:
        fail(404, "not_found", "Timer not found.")
    if t["status"] != "pending" or t["next_created"]:
        _too_late()
    run_at = await skip_next_run(t)
    if run_at is None:
        fail(400, "timer_never", "There is no further run.")
    if run_at is False:
        _too_late()
    return ok({"ok": True, "run_at": run_at})


@router.delete("/api/timers/{timer_id}")
async def timers_delete(timer_id: str, request: Request):
    """Delete a row; ?whole=1 deletes a repeating timer including the run that is queued after it."""
    tid = path_id(timer_id)
    t = await db.q1("SELECT id, parent_task_id, status, is_revert, action, rule_id, device_id FROM app_scheduled_tasks WHERE id = %s", (tid,))
    if t:
        where, args = _rows(t, request.query_params.get("whole") == "1")
        await give_up_retries(where, args)
        await db.execute(f"DELETE FROM app_scheduled_tasks WHERE {where}", args)
        if t["status"] == "pending" and t["is_revert"]:
            await end_dropped(t)
    return ok()


@router.get("/api/timers/{timer_id}/runs")
async def timers_runs(timer_id: str):
    """Run log of the whole timer: every occurrence is a row of its own, and so is an automatic switch-off."""
    t = await db.q1("SELECT COALESCE(parent_task_id, id) AS root FROM app_scheduled_tasks WHERE id = %s",
                    (path_id(timer_id),))
    if not t:
        fail(404, "not_found", "Timer not found.")
    runs = await db.q(
        """SELECT r.id, r.device_id, r.result, r.error_message, r.ran_at, t.action, t.is_revert,
                  d.custom_name, d.tapo_alias, d.device_id AS device_uid
             FROM app_task_runs r
             JOIN app_scheduled_tasks t ON t.id = r.task_id
             LEFT JOIN app_devices d ON d.id = r.device_id
            WHERE t.id = %s OR t.parent_task_id = %s
            ORDER BY r.ran_at DESC, r.id DESC LIMIT 200""",
        (t["root"], t["root"]),
    )
    return AppJSON({"runs": runs})
