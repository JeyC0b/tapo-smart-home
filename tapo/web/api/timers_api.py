"""/api/timers and /api/scheduled-tasks."""

from __future__ import annotations

import datetime as dt
from typing import Any

from fastapi import APIRouter
from starlette.requests import Request

from ... import db
from ...errors import fail
from ...tasks import REPEAT_KINDS, TIMER_ACTIONS
from ...util import dumps, now, parse_client_datetime, to_number
from ..common import AppJSON, ok, path_id, query_int, read_obj

router = APIRouter()

TIMER_STATUSES = ("pending", "done", "failed", "cancelled")


async def list_timers(view: str, page: int, size: int) -> dict[str, Any]:
    page = max(1, page)
    size = min(200, max(10, size))
    where = ""
    if view == "pending":
        where = "WHERE t.status = 'pending'"
    elif view == "history":
        where = "WHERE t.status IN ('done','failed','cancelled')"
    total = int((await db.q1(f"SELECT COUNT(*) AS c FROM app_scheduled_tasks t {where}") or {}).get("c") or 0)
    rows = await db.q(
        f"""SELECT t.*, d.custom_name, d.tapo_alias, d.device_id AS device_uid
              FROM app_scheduled_tasks t
              LEFT JOIN app_devices d ON d.id = t.device_id
              {where}
             ORDER BY {'t.run_at ASC' if view == 'pending' else 't.id DESC'}
             LIMIT %s OFFSET %s""",
        (size, (page - 1) * size),
    )
    return {"timers": rows, "total": total, "page": page, "pageSize": size,
            "totalPages": max(1, -(-total // size)), "view": view}


@router.get("/api/timers")
async def timers_list(request: Request):
    view = request.query_params.get("view") or "pending"
    return AppJSON(await list_timers(view, query_int(request, "page", 1), query_int(request, "size", 50)))


def _opt_num(v: Any) -> float | None:
    return None if v is None else to_number(v)


def _ids(raw: Any) -> list[int]:
    out = []
    for x in raw if isinstance(raw, list) else []:
        n = to_number(x)
        if n is not None and n > 0:
            out.append(int(n))
    return out


@router.post("/api/timers")
async def timers_create(request: Request):
    b = await read_obj(request)
    action = str(b.get("action") or "")
    if action not in TIMER_ACTIONS:
        fail(400, "invalid_input", "Invalid action.")
    if isinstance(b.get("device_ids"), list):
        ids = _ids(b["device_ids"])
    else:
        n = to_number(b.get("device_id"))
        ids = [int(n)] if n else []
    if not ids:
        fail(400, "timer_no_device", "Select at least one device.")

    repeat_kind = b.get("repeat_kind") if b.get("repeat_kind") in REPEAT_KINDS else "once"
    repeat_interval = max(1, int(to_number(b.get("repeat_interval")) or 1))
    days_mask = int(to_number(b.get("days_mask")) if to_number(b.get("days_mask")) is not None else 127) & 127
    is_random = 1 if b.get("is_random") else 0
    dur_n = _opt_num(b.get("duration_minutes"))
    duration = max(1, int(dur_n)) if dur_n is not None else None

    run_at: dt.datetime | None
    if b.get("run_at"):
        run_at = parse_client_datetime(b["run_at"])
        if run_at is None:
            fail(400, "timer_bad_time", "Invalid date/time.")
    elif (to_number(b.get("in_seconds")) or 0) > 0:
        run_at = now() + dt.timedelta(seconds=to_number(b["in_seconds"]))
    elif is_random and b.get("random_window_start") and b.get("random_window_end"):
        parts = str(b["random_window_start"]).split(":")
        try:
            sh, sm = int(parts[0]), int(parts[1]) if len(parts) > 1 else 0
        except ValueError:
            sh, sm = 18, 0
        current = now()
        run_at = current.replace(hour=sh % 24, minute=sm % 60, second=0)
        if run_at <= current:
            run_at += dt.timedelta(days=1)
    else:
        fail(400, "timer_bad_time", "Missing run time.")

    repeat_until = parse_client_datetime(b.get("repeat_until")) if b.get("repeat_until") else None
    title = str(b["title"])[:128] if b.get("title") else None
    note = str(b["note"])[:255] if b.get("note") else None

    def num(k: str) -> int | None:
        n = _opt_num(b.get(k))
        return None if n is None else int(n)

    _, timer_id = await db.execute(
        """INSERT INTO app_scheduled_tasks
             (device_id, device_ids, action, run_at, status, note, title,
              repeat_kind, repeat_interval, repeat_until, days_mask,
              is_random, random_window_start, random_window_end,
              random_min_minutes, random_max_minutes, duration_minutes,
              vacation_min_per_day, vacation_max_per_day,
              vacation_min_duration_min, vacation_max_duration_min,
              vacation_pick_one, vacation_dim_chance)
           VALUES (%s,%s,%s,%s,'pending',%s,%s, %s,%s,%s,%s, %s,%s,%s, %s,%s,%s, %s,%s, %s,%s, %s,%s)""",
        (
            ids[0], dumps(ids) if len(ids) > 1 else None, action, run_at, note, title,
            repeat_kind, repeat_interval, repeat_until, days_mask,
            is_random, b.get("random_window_start") or None, b.get("random_window_end") or None,
            num("random_min_minutes"), num("random_max_minutes"), duration,
            num("vacation_min_per_day"), num("vacation_max_per_day"),
            num("vacation_min_duration_min"), num("vacation_max_duration_min"),
            1 if b.get("vacation_pick_one") else 0, num("vacation_dim_chance"),
        ),
    )
    return ok({"ok": True, "id": timer_id})


PATCHABLE = (
    "status", "run_at", "note", "title", "action", "device_id",
    "repeat_kind", "repeat_interval", "repeat_until", "days_mask",
    "duration_minutes", "is_random", "random_window_start", "random_window_end",
    "random_min_minutes", "random_max_minutes",
    "vacation_min_per_day", "vacation_max_per_day",
    "vacation_min_duration_min", "vacation_max_duration_min",
    "vacation_pick_one", "vacation_dim_chance",
)


@router.patch("/api/timers/{timer_id}")
async def timers_update(timer_id: str, request: Request):
    tid = path_id(timer_id)
    b = await read_obj(request)
    sets: list[str] = []
    args: list[Any] = []
    for k in PATCHABLE:
        if k not in b:
            continue
        v = b[k]
        if k == "action" and v not in TIMER_ACTIONS:
            fail(400, "invalid_input", "Invalid action.")
        if k == "repeat_kind" and v not in REPEAT_KINDS:
            fail(400, "invalid_input", "Invalid repeat_kind.")
        if k == "status" and v not in TIMER_STATUSES:
            fail(400, "invalid_input", "Invalid status.")
        if v == "":
            v = None
        if k in ("run_at", "repeat_until") and v:
            v = parse_client_datetime(v)
            if v is None:
                fail(400, "timer_bad_time", "Invalid date/time.")
        elif k in ("is_random", "vacation_pick_one"):
            v = 1 if v else 0
        elif k == "days_mask" and v is not None:
            n = to_number(v)
            v = 127 if n is None else int(n) & 127
        sets.append(f"{k} = %s")
        args.append(v)
    if "device_ids" in b:
        ids = _ids(b["device_ids"])
        sets.append("device_ids = %s")
        args.append(dumps(ids) if len(ids) > 1 else None)
        if ids:
            sets.append("device_id = %s")
            args.append(ids[0])
    if not sets:
        fail(400, "no_changes", "No changes provided.")
    # Editing the schedule (or re-activating) clears the retry bookkeeping of the previous run.
    if any(k in b for k in ("run_at", "status", "device_ids", "action")):
        sets += ["attempt_count = 0", "retry_at = NULL", "retry_targets = NULL", "next_created = 0",
                 "error_message = NULL"]
    args.append(tid)
    await db.execute(f"UPDATE app_scheduled_tasks SET {', '.join(sets)} WHERE id = %s", args)
    return ok()


@router.delete("/api/timers/{timer_id}")
async def timers_delete(timer_id: str):
    await db.execute("DELETE FROM app_scheduled_tasks WHERE id = %s", (path_id(timer_id),))
    return ok()


@router.post("/api/timers/{timer_id}")
async def timers_replay(timer_id: str, request: Request):
    """Re-run a finished timer once ({in_seconds?} default 60 s, or {run_at})."""
    tid = path_id(timer_id)
    b = await read_obj(request)
    t = await db.q1("SELECT * FROM app_scheduled_tasks WHERE id = %s", (tid,))
    if not t:
        fail(404, "not_found", "Timer not found.")
    if b.get("run_at"):
        run_at = parse_client_datetime(b["run_at"])
        if run_at is None:
            fail(400, "timer_bad_time", "Invalid date/time.")
    else:
        run_at = now() + dt.timedelta(seconds=to_number(b.get("in_seconds")) or 60)
    await db.execute(
        """INSERT INTO app_scheduled_tasks
             (device_id, device_ids, action, run_at, status, note, title,
              repeat_kind, repeat_interval, repeat_until, days_mask,
              is_random, random_window_start, random_window_end,
              random_min_minutes, random_max_minutes, duration_minutes, parent_task_id)
           VALUES (%s,%s,%s,%s,'pending',%s,%s,'once',1,NULL,127,0,NULL,NULL,NULL,NULL,%s,%s)""",
        (t["device_id"], t.get("device_ids"), t["action"], run_at, f"replay #{t['id']}", t.get("title"),
         t.get("duration_minutes"), t.get("parent_task_id") or t["id"]),
    )
    return ok()


@router.get("/api/timers/{timer_id}/runs")
async def timers_runs(timer_id: str):
    runs = await db.q(
        """SELECT r.*, d.custom_name, d.tapo_alias, d.device_id AS device_uid
             FROM app_task_runs r LEFT JOIN app_devices d ON d.id = r.device_id
            WHERE r.task_id = %s
            ORDER BY r.ran_at DESC, r.id DESC
            LIMIT 200""",
        (path_id(timer_id),),
    )
    return AppJSON({"runs": runs})


@router.get("/api/scheduled-tasks")
async def scheduled_tasks_list():
    return AppJSON(await db.q(
        """SELECT t.*, d.custom_name, d.tapo_alias
             FROM app_scheduled_tasks t LEFT JOIN app_devices d ON d.id = t.device_id
            ORDER BY (t.status = 'pending') DESC, t.run_at DESC LIMIT 100"""
    ))


@router.delete("/api/scheduled-tasks")
async def scheduled_tasks_delete(request: Request):
    raw = request.query_params.get("id")
    if raw:
        await db.execute("DELETE FROM app_scheduled_tasks WHERE id = %s", (path_id(raw),))
    else:
        await db.execute("DELETE FROM app_scheduled_tasks WHERE status IN ('done','failed','cancelled')")
    return ok()
