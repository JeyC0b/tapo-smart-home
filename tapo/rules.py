"""Rule engine: N conditions (device metrics or HTTP sources), AND/OR left to right.

* A condition that cannot be evaluated (offline device, failed HTTP fetch) is
  SKIPPED; the remaining ones decide. No evaluable condition → no fire.
* A rule with rows in `app_rule_actions` runs that multi-step chain (detached,
  so `wait` steps do not block the tick; waits are in memory only). Otherwise
  the legacy single action applies.
* Toggle votes: ON wins over OFF. Enabled dependencies force a target state
  and override rule votes.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import time
from collections.abc import Callable
from typing import Any

from . import db
from .logger import log
from .net_guard import pick_json, safe_fetch
from .poller import command_light, command_set_state
from .settings import get_setting
from .tasks import schedule_in
from .util import name_of, now, parse_json, to_number

OPS: dict[str, Callable[[float, float], bool]] = {
    "lt": lambda a, b: a < b,
    "lte": lambda a, b: a <= b,
    "gt": lambda a, b: a > b,
    "gte": lambda a, b: a >= b,
    "eq": lambda a, b: a == b,
    "neq": lambda a, b: a != b,
}

TOGGLE_KINDS = {"on", "off", "toggle", "on_for", "off_for"}


def _to_minutes(t: Any) -> int | None:
    if not t:
        return None
    parts = str(t).split(":")
    try:
        return int(parts[0]) * 60 + (int(parts[1]) if len(parts) > 1 and parts[1] else 0)
    except ValueError:
        return None


def in_time_window(current: dt.datetime, r: dict[str, Any]) -> bool:
    mask = 127 if r.get("days_mask") is None else int(r["days_mask"])
    if not mask & (1 << current.weekday()):  # Monday = bit 0
        return False
    if not r.get("start_time") and not r.get("end_time"):
        return True
    minutes = current.hour * 60 + current.minute
    s, e = _to_minutes(r.get("start_time")), _to_minutes(r.get("end_time"))
    if s is not None and e is not None:
        if s == e:
            return True
        if s < e:
            return s <= minutes < e
        return minutes >= s or minutes < e  # window across midnight
    if s is not None:
        return minutes >= s
    if e is not None:
        return minutes < e
    return True


def _within_cooldown(r: dict[str, Any], current: dt.datetime) -> bool:
    cooldown = r.get("cooldown_minutes") or 0
    last = r.get("last_fired_at")
    if not cooldown or not last:
        return False
    return (current - last).total_seconds() < cooldown * 60


def _metric_value(d: dict[str, Any], metric: str) -> float | None:
    if metric not in ("temperature", "humidity", "state", "battery", "energy_w", "motion"):
        return None
    return to_number(d.get(metric))


# ---------------------------------------------------------------- HTTP source (TTL cache)

_http_cache: dict[str, tuple[float | None, float]] = {}


def _number_from(raw: Any) -> float | None:
    if isinstance(raw, str):
        raw = raw.strip()
    return to_number(raw)


async def _fetch_http_value(c: dict[str, Any]) -> float | None:
    url = c.get("http_url")
    if not url:
        return None
    method = c.get("http_method") or "GET"
    ttl = max(0, int(c.get("http_cache_seconds") if c.get("http_cache_seconds") is not None else 60))
    key = f"{method} {url} :: {c.get('http_json_path') or ''}"
    t = time.monotonic()
    hit = _http_cache.get(key)
    if hit and t - hit[1] < ttl:
        await log("debug", "rules", f"HTTP cond #{c['id']} cache HIT (age {round(t - hit[1])}s) → {hit[0]}")
        return hit[0]
    await log("debug", "rules", f"HTTP cond #{c['id']} fetch {method} {url}")

    value: float | None = None
    try:
        r = await safe_fetch(url, method=method)
        if not r.ok:
            await log("warn", "rules", f"HTTP cond #{c['id']}: {r.status} {url}")
        elif "application/json" in r.content_type:
            value = _number_from(pick_json(r.json(), c.get("http_json_path")))
        else:
            value = _number_from(r.text())
    except Exception as e:  # noqa: BLE001
        await log("warn", "rules", f"HTTP cond #{c['id']} fetch failed", {"err": str(e) or type(e).__name__, "url": url})
    _http_cache[key] = (value, t)
    if len(_http_cache) > 500:
        for k in sorted(_http_cache, key=lambda k: _http_cache[k][1])[:250]:
            _http_cache.pop(k, None)
    return value


async def _cond_value(by_id: dict[int, dict[str, Any]], c: dict[str, Any]) -> float | None:
    if c.get("source_type") == "http":
        return await _fetch_http_value(c)
    dev = by_id.get(c.get("device_id") or 0)
    if not dev or not dev.get("online"):
        return None  # offline → skip
    return _metric_value(dev, c.get("metric") or "")


async def eval_conditions(by_id: dict[int, dict[str, Any]], conds: list[dict[str, Any]]) -> bool | None:
    """None = nothing evaluable; otherwise the left-to-right AND/OR result of the evaluable ones."""
    if not conds:
        return None
    valid: list[tuple[dict[str, Any], bool]] = []
    for c in sorted(conds, key=lambda x: x.get("position") or 0):
        v = await _cond_value(by_id, c)
        if v is None:
            continue
        op = OPS.get(c.get("operator") or "")
        threshold = to_number(c.get("threshold"))
        if op is None or threshold is None:
            continue
        valid.append((c, op(v, threshold)))
    if not valid:
        return None
    acc = valid[0][1]  # the first valid condition is the seed (its combinator is ignored)
    for c, v in valid[1:]:
        acc = (acc and v) if (c.get("combinator") or "AND") == "AND" else (acc or v)
    return acc


def _action_value(av: Any) -> dict[str, Any]:
    parsed = parse_json(av, {})
    return parsed if isinstance(parsed, dict) else {}


async def _apply_light(device_id: int, kind: str, av: dict[str, Any]) -> bool:
    """Run a set_* action. Returns False when the stored value is unusable."""
    if kind == "set_brightness":
        b = to_number(av.get("brightness"))
        if b is None:
            return False
        await command_light(device_id, brightness=int(max(1, min(100, b))))
    elif kind == "set_color":
        hsv = av.get("hsv")
        if not (isinstance(hsv, list) and len(hsv) == 3 and all(to_number(x) is not None for x in hsv)):
            return False
        await command_light(device_id, hsv=[int(to_number(x)) for x in hsv])
    elif kind == "set_temp":
        k = to_number(av.get("color_temp"))
        if k is None:
            return False
        await command_light(device_id, color_temp=int(k))
    elif kind == "set_effect":
        if not av.get("effect"):
            return False
        await command_light(device_id, effect=str(av["effect"]))
    else:
        return False
    return True


# ---------------------------------------------------------------- chains

_running_chains: set[int] = set()


async def _run_action_sequence(rule: dict[str, Any], steps: list[dict[str, Any]]) -> None:
    ordered = sorted(steps, key=lambda s: s.get("position") or 0)
    total = len(ordered)
    rid = rule["id"]
    for i, s in enumerate(ordered, start=1):
        kind = s.get("kind")
        try:
            if kind == "wait":
                sec = max(0.0, float(to_number(s.get("duration_seconds")) or 0))
                await log("info", "rules", f"#{rid} {rule['name']}: wait {sec:g}s (step {i}/{total})")
                await asyncio.sleep(sec)
                continue
            tid = int(to_number(s.get("target_device_id")) or 0)
            if not tid:
                await log("warn", "rules", f"#{rid} step {i}: missing target")
                continue
            # Re-read on every step so toggles use the freshest state.
            dev = await db.q1("SELECT * FROM app_devices WHERE id = %s LIMIT 1", (tid,))
            if not dev:
                await log("warn", "rules", f"#{rid} step {i}: device {tid} not found")
                continue
            if dev.get("excluded") or not dev.get("online"):
                await log("warn", "rules", f"#{rid} step {i}: {name_of(dev)} offline/excluded — skip")
                continue
            av = _action_value(s.get("action_value"))
            if kind in ("on", "off"):
                want = 1 if kind == "on" else 0
                if dev.get("state") == want and not dev.get("is_momentary"):
                    await log("debug", "rules", f"#{rid} step {i}/{total}: {name_of(dev)} already {kind.upper()} — skip")
                    continue
                await command_set_state(tid, kind == "on")
            elif kind == "toggle":
                await command_set_state(tid, dev.get("state") != 1)
            elif kind in ("on_for", "off_for"):
                await command_set_state(tid, kind == "on_for")
                sec = max(1.0, float(to_number(s.get("duration_seconds")) or 0))
                # is_revert → the counter-action gets the long retry window.
                await schedule_in(tid, sec, "off" if kind == "on_for" else "on",
                                  f"auto-revert (rule #{rid} step {i})", is_revert=True)
            elif kind in ("set_brightness", "set_color", "set_temp", "set_effect"):
                if not await _apply_light(tid, kind, av):
                    await log("warn", "rules", f"#{rid} step {i}: {kind} has no usable value — skip")
                    continue
            else:
                continue
            await log("info", "rules", f"#{rid} step {i}/{total}: {name_of(dev)} {kind}", {"rule": rid})
        except Exception as e:  # noqa: BLE001 - one failed step does not abort the chain
            await log("error", "rules", f"#{rid} step {i} failed", {"err": str(e) or type(e).__name__, "kind": kind})


async def _chain_runner(rule: dict[str, Any], steps: list[dict[str, Any]]) -> None:
    try:
        await _run_action_sequence(rule, steps)
    except Exception as e:  # noqa: BLE001
        await log("error", "rules", f"chain crashed #{rule['id']}", {"err": str(e)})
    finally:
        _running_chains.discard(rule["id"])


def running_chains() -> list[int]:
    return sorted(_running_chains)


# ---------------------------------------------------------------- evaluation

async def _mark_fired(rule_id: int) -> None:
    await db.execute("UPDATE app_rules SET last_fired_at = NOW(), fire_count = fire_count + 1 WHERE id = %s",
                     (rule_id,))


def _group(rows: list[dict[str, Any]], key: str) -> dict[int, list[dict[str, Any]]]:
    out: dict[int, list[dict[str, Any]]] = {}
    for r in rows:
        out.setdefault(r[key], []).append(r)
    return out


async def evaluate_rules() -> None:
    if (await get_setting("rules_enabled", "1")) != "1":
        return
    t0 = time.monotonic()
    current = now()
    devices = await db.q("SELECT * FROM app_devices")
    by_id = {d["id"]: d for d in devices}
    rules = await db.q("SELECT * FROM app_rules WHERE enabled = 1 ORDER BY priority DESC, id")
    await log("debug", "rules", f"eval start ({len(rules)} active rules)")
    conds_by_rule = _group(await db.q("SELECT * FROM app_rule_conditions"), "rule_id")
    acts_by_rule = _group(await db.q("SELECT * FROM app_rule_actions"), "rule_id")
    deps = await db.q("SELECT * FROM app_dependencies WHERE enabled = 1 ORDER BY id")

    votes: dict[int, dict[str, Any]] = {}
    direct: list[tuple[dict[str, Any], dict[str, Any]]] = []

    for r in rules:
        if not in_time_window(current, r) or _within_cooldown(r, current):
            continue
        cond = True if r.get("trigger_type") == "time" else await eval_conditions(by_id, conds_by_rule.get(r["id"], []))
        await log("debug", "rules", f"#{r['id']} {r['name']}: cond={'null' if cond is None else str(cond).lower()}")
        if cond is not True:
            continue

        chain = acts_by_rule.get(r["id"])
        if chain:
            if r["id"] in _running_chains:  # single-flight per rule
                continue
            _running_chains.add(r["id"])
            try:
                await _mark_fired(r["id"])  # cooldown applies while the chain runs
            except Exception as e:  # noqa: BLE001
                await log("error", "rules", f"mark fired failed #{r['id']}", {"err": str(e)})
            db.spawn(lambda r=r, chain=chain: _chain_runner(r, chain), name=f"rule-chain-{r['id']}")
            continue

        tgt = by_id.get(r.get("target_device_id") or 0)
        if not tgt or not tgt.get("online") or tgt.get("excluded"):
            continue
        action = r.get("action")
        if action in TOGGLE_KINDS:
            if action in ("on", "on_for"):
                desired = 1
            elif action in ("off", "off_for"):
                desired = 0
            else:
                desired = 0 if tgt.get("state") == 1 else 1
            duration = r.get("duration_minutes") if action in ("on_for", "off_for") else None
            reason = f"#{r['id']} {r['name']}"
            cur = votes.get(r["target_device_id"])
            if cur is None:
                votes[r["target_device_id"]] = {"desired": desired, "rule": r, "reasons": [reason], "duration": duration}
            else:
                if desired == 1 and cur["desired"] == 0:  # ON wins over OFF
                    cur.update(desired=1, rule=r, duration=duration)
                cur["reasons"].append(reason)
        else:
            direct.append((r, tgt))

    for d in deps:
        src = by_id.get(d["source_device_id"])
        if not src or not src.get("online") or src.get("state") is None:
            continue
        if src["state"] != d["source_state"]:
            continue
        reason = f"dep #{d['id']} {d['name']}"
        cur = votes.get(d["target_device_id"])
        if cur is not None:
            cur["desired"] = d["required_state"]
            cur["duration"] = None  # a forced dependency has no auto-revert window
            cur["reasons"].append(reason)
        else:
            votes[d["target_device_id"]] = {"desired": d["required_state"], "rule": None, "reasons": [reason],
                                            "duration": None}

    for tid, v in votes.items():
        dev = by_id.get(tid)
        if not dev or dev.get("state") == v["desired"]:
            continue
        reasons = " | ".join(v["reasons"])
        try:
            await command_set_state(tid, v["desired"] == 1)
            await log("info", "rules", f"{name_of(dev)} → {'ON' if v['desired'] else 'OFF'}", {"reason": reasons})
            duration = v.get("duration")
            if duration and duration > 0:
                await schedule_in(tid, duration * 60, "off" if v["desired"] == 1 else "on",
                                  f"auto-revert from rule ({duration} min)", is_revert=True)
            if v.get("rule"):
                await _mark_fired(v["rule"]["id"])
        except Exception as e:  # noqa: BLE001
            await log("error", "rules", f"toggle failed {name_of(dev)}", {"err": str(e) or type(e).__name__, "reason": reasons})

    for rule, target in direct:
        try:
            av = _action_value(rule.get("action_value"))
            if not await _apply_light(target["id"], rule["action"], av):
                await log("warn", "rules", f"#{rule['id']} {rule['action']} has no usable value — skip")
                continue
            await _mark_fired(rule["id"])
            await log("info", "rules", f"{name_of(target)} {rule['action']}", {"rule": rule["id"], "value": av})
        except Exception as e:  # noqa: BLE001
            await log("error", "rules", f"{rule['action']} failed {name_of(target)}",
                      {"err": str(e) or type(e).__name__, "rule": rule["id"]})

    await log("debug", "rules", f"eval done in {int((time.monotonic() - t0) * 1000)} ms")
