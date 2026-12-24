"""Rule engine: N conditions (device metrics or HTTP sources), AND/OR left to right.

* A condition that cannot be evaluated (offline device, failed HTTP fetch) is
  SKIPPED; the remaining ones decide. No evaluable condition → the rule is not true.
* What a true rule wants from a device is a *claim*. Claims on one device are resolved in this
  order: enabled dependencies, then the higher priority, then ON over OFF. A rule in its
  cooldown, or one whose chain is still running, keeps its claim and only does not act, so
  two rules that contradict each other never take turns at the relay.
* Of several true rules that set the same property of a lamp (brightness; colour, white or
  effect) the one with the higher priority does, then the older one.
* A rule with a single on/off step acts through this vote. All others (several steps, waits,
  light settings) run as a chain in the background; a step that loses the vote is left out.
* Waits are in memory. What a later step reverses ("pump on, wait, pump off") is therefore
  stored as a timer before the first of the two commands: the device is switched back also
  when the chain does not get that far.
* "On/off for N minutes" queues one counter-action per rule and device, and moves it for as
  long as the rule stays true. Not when the rule pauses for longer than that between two runs:
  "on for 5 minutes, pause 60" means five minutes of every hour.
* `toggle` acts once, when the conditions become true.
* A rule counts as fired (cooldown, counter) only when it really sent a command.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from typing import Any

from . import db
from .logger import log, log_throttled, reset_throttle
from .net_guard import pick_json, safe_fetch
from .poller import command_light, command_set_state, may_have_switched
from .settings import get_setting
from .tasks import (
    cancel_rule_tasks,
    drop_undelivered,
    drop_windows,
    end_rule_chain,
    ended_windows,
    make_due,
    pending_of_rule,
    restart_window,
    schedule_in,
    under_way,
)
from .util import age_seconds, local_after, name_of, now, number_from_text, parse_json, to_number

OPS: dict[str, Callable[[float, float], bool]] = {
    "lt": lambda a, b: a < b,
    "lte": lambda a, b: a <= b,
    "gt": lambda a, b: a > b,
    "gte": lambda a, b: a >= b,
    "eq": lambda a, b: a == b,
    "neq": lambda a, b: a != b,
}

TIMED_KINDS = ("on_for", "off_for")
SWITCH_KINDS = {"on": 1, "off": 0, "on_for": 1, "off_for": 0}  # step kind → wanted state
# Light step → what it sets: a colour includes a brightness; colour, white and effect exclude each other.
LIGHT_KINDS = {"set_brightness": {"brightness"}, "set_color": {"brightness", "mode"}, "set_temp": {"mode"},
               "set_effect": {"mode"}}

QUIET_SECS = 6 * 3600        # the same problem is logged at most this often
HTTP_RETRY_SECS = 60         # a failed HTTP source is tried again after this time, whatever its cache time
HTTP_GRACE_SECS = 15 * 60    # and its last good value stays usable this long after it expired
CHAIN_RETRY_SECS = 30
WAIT_SLICE_SECS = 30         # how soon a waiting chain notices that its rule was changed
GUARD_SECS = 60              # a stored counter-action gives the chain this long to carry it out itself
EARLY_SECS = 15              # a pause may end this much sooner. It starts when the command was carried out: without this,
                             # "pause 60 minutes" with a poll every 10 minutes would last until the seventh poll, not the sixth.
DB_RETRY_SECS = 5


# ---------------------------------------------------------------- when

def _to_minutes(t: Any) -> int | None:
    if not t:
        return None
    parts = str(t).split(":")
    try:
        return int(parts[0]) * 60 + (int(parts[1]) if len(parts) > 1 and parts[1] else 0)
    except ValueError:
        return None


def in_time_window(current: dt.datetime, r: dict[str, Any]) -> bool:
    """Weekday mask and time window; a window across midnight belongs to the day it starts on."""
    mask = 127 if r.get("days_mask") is None else int(r["days_mask"]) & 127
    minutes = current.hour * 60 + current.minute
    s, e = _to_minutes(r.get("start_time")), _to_minutes(r.get("end_time"))
    day = current.weekday()  # Monday = bit 0
    if s is not None and e is not None and s != e:
        if s < e:
            inside = s <= minutes < e
        else:
            inside = minutes >= s or minutes < e
            if minutes < e:
                day = (day - 1) % 7
    elif s is not None and e is None:
        inside = minutes >= s
    elif e is not None and s is None:
        inside = minutes < e
    else:
        inside = True
    return inside and bool(mask & (1 << day))


def _within_cooldown(r: dict[str, Any], current: dt.datetime) -> bool:
    cooldown = (r.get("cooldown_minutes") or 0) * 60
    return cooldown > 0 and age_seconds(r.get("last_fired_at"), current) < cooldown - EARLY_SECS


# ---------------------------------------------------------------- conditions

def _metric_value(d: dict[str, Any], metric: str) -> float | None:
    if metric not in ("temperature", "humidity", "state", "battery", "energy_w", "motion"):
        return None
    return to_number(d.get(metric))


@dataclass
class _HttpValue:
    """Cached number of an HTTP source."""
    value: float | None = None      # the last good one …
    good_at: float = float("-inf")  # … and when it was read
    tried_at: float = float("-inf")
    failed: bool = False

    def usable(self, ttl: float, t: float) -> float | None:
        return self.value if t - self.good_at <= ttl + HTTP_GRACE_SECS else None


_http_cache: dict[str, _HttpValue] = {}


async def _fetch_http_value(c: dict[str, Any]) -> float | None:
    url = c.get("http_url")
    if not url:
        return None
    method, path = c.get("http_method") or "GET", c.get("http_json_path")
    ttl = max(0, int(c.get("http_cache_seconds") if c.get("http_cache_seconds") is not None else 60))
    key = f"{method} {url} :: {path or ''}"
    t = time.monotonic()
    hit = _http_cache.setdefault(key, _HttpValue())
    if t - hit.tried_at < (min(ttl, HTTP_RETRY_SECS) if hit.failed else ttl):
        return hit.usable(ttl, t)

    hit.tried_at = t
    problem = ""
    try:
        r = await safe_fetch(url, method=method)
        if not r.ok:
            problem = f"HTTP {r.status}"
        else:
            raw = pick_json(r.json(), path) if path or "json" in r.content_type else r.text()
            value = number_from_text(raw)
            if value is None:
                problem = f"no number at {path!r}" if path else "the answer is not a number"
            else:
                hit.value, hit.good_at = value, t
    except Exception as e:  # noqa: BLE001
        problem = str(e) or type(e).__name__

    throttle_key = f"http-cond:{key}"
    if problem:
        hit.failed = True
        await log_throttled(throttle_key, QUIET_SECS, "warn", "rules",
                            f"HTTP condition of rule #{c.get('rule_id')} has no value: {problem}", {"url": url})
    elif hit.failed:
        hit.failed = False
        reset_throttle(throttle_key)
        await log("info", "rules", f"HTTP condition of rule #{c.get('rule_id')} works again")
    if len(_http_cache) > 500:
        for k in sorted(_http_cache, key=lambda k: _http_cache[k].tried_at)[:250]:
            _http_cache.pop(k, None)
    return hit.usable(ttl, t)


async def _cond_value(by_id: dict[int, dict[str, Any]], c: dict[str, Any]) -> float | None:
    if c.get("source_type") == "http":
        return await _fetch_http_value(c)
    dev = by_id.get(c.get("device_id") or 0)
    if not dev or not dev.get("online"):
        return None  # offline → skip
    return _metric_value(dev, c.get("metric") or "")


async def eval_conditions(by_id: dict[int, dict[str, Any]], conds: list[dict[str, Any]]) -> bool | None:
    """None = nothing evaluable; otherwise the left-to-right AND/OR result of the evaluable ones."""
    acc: bool | None = None
    for c in sorted(conds, key=lambda x: x.get("position") or 0):
        is_and = (c.get("combinator") or "AND") == "AND"
        if acc is not None and acc is not is_and:
            continue  # false AND … / true OR …: the value cannot change anything, spare the request
        op, threshold = OPS.get(c.get("operator") or ""), to_number(c.get("threshold"))
        v = await _cond_value(by_id, c) if op is not None and threshold is not None else None
        if v is None:
            continue
        # The first evaluable condition is the seed (its combinator is ignored).
        acc = op(v, threshold)
    return acc


# ---------------------------------------------------------------- claims

@dataclass
class _Chain:
    """A running chain."""
    states: dict[int, int] = field(default_factory=dict)              # device → state it wants from it …
    until: dict[int, float] = field(default_factory=dict)             # … and until when ("for N minutes", monotonic)
    guards: dict[int, tuple[int, str]] = field(default_factory=dict)  # device → stored counter-action (row, "on"/"off")
    left: dict[int, int] = field(default_factory=dict)                # device → step that a dependency did not allow

    def want(self, device_id: int, state: int, seconds: float | None = None) -> None:
        self.states[device_id] = state
        self.until[device_id] = float("inf") if seconds is None else time.monotonic() + seconds

    def wants(self, device_id: int) -> int | None:
        return self.states.get(device_id) if self.until.get(device_id, float("inf")) > time.monotonic() else None


@dataclass(frozen=True)
class Claim:
    """What one true rule wants from one device."""
    rule_id: int
    priority: int
    desired: int
    reason: str
    step: dict[str, Any] | None = None  # the single on/off step the vote carries out; None: a chain does it itself
    may_act: bool = False               # not in its cooldown
    chain: _Chain | None = None         # a running chain: what it wants changes with every step

    def wants(self, device_id: int) -> int | None:
        """The state it asks for at this moment; None once "for N minutes" is over."""
        return self.desired if self.chain is None else self.chain.wants(device_id)


@dataclass(frozen=True)
class LightClaim:
    """What one true rule sets on one lamp."""
    rule_id: int
    priority: int
    sets: set[str]
    reason: str


Forced = dict[int, tuple[int, list[str]]]  # device → (state, reasons) that dependencies ask for

# Result of the latest evaluation; running chains check their next step against it.
_claims: dict[int, list[Claim]] = {}
_lights: dict[int, list[LightClaim]] = {}
_forced: Forced = {}
# Conditions of a rule at the previous evaluation (for steps that act on the change).
_was_true: dict[int, bool] = {}
_running: dict[int, _Chain] = {}  # rule → its chain


def running_chains() -> list[int]:
    return sorted(_running)


def forced_states(by_id: dict[int, dict[str, Any]], deps: list[dict[str, Any]]) -> Forced:
    """Target → (state, reasons) of the dependencies whose source is in the given state.

    When they contradict each other: an interlock ("while A is off, B must be off", and nothing that
    lets A switch B on) always wins. A pair that makes B follow A in both directions gives way to
    any ON: a pump that serves two heating zones runs while one of them heats.
    """
    follows = {(d["source_device_id"], d["target_device_id"]) for d in deps if d["required_state"] == 1}
    matching: dict[int, list[dict[str, Any]]] = {}
    for d in deps:
        src = by_id.get(d["source_device_id"])
        if src and src.get("online") and src.get("state") == d["source_state"]:
            matching.setdefault(d["target_device_id"], []).append(d)
    out: Forced = {}
    for tid, ds in matching.items():
        locked = [d for d in ds if d["required_state"] == 0 and (d["source_device_id"], tid) not in follows]
        state = 0 if locked else max(d["required_state"] for d in ds)
        out[tid] = (state, [f"dep #{d['id']} {d['name']}".strip() for d in ds if d["required_state"] == state])
    return out


def _outvoted(rule: dict[str, Any], device_id: int, desired: int, forced_now: Forced | None = None) -> str | None:
    """Why a chain step must not set this state now (a dependency or a stronger rule), or None."""
    forced = (_forced if forced_now is None else forced_now).get(device_id)
    if forced:
        return None if forced[0] == desired else " | ".join(forced[1])
    c = _stronger(rule, device_id, desired)
    return c.reason if c else None


def _stronger(rule: dict[str, Any], device_id: int, desired: int) -> Claim | None:
    """The claim that overrules this state: a plain "on" / "off" first, that one is lasting."""
    rank = (rule.get("priority") or 0, desired)
    found = [c for c in _claims.get(device_id, ()) if c.rule_id != rule["id"]
             and c.wants(device_id) == 1 - desired and (c.priority, 1 - desired) > rank]
    return next((c for c in found if _lasting(c)), found[0] if found else None)


def _lasting(c: Claim | None) -> bool:
    """A plain "on" / "off" decides about the device from now on. A dependency, a chain and "for N minutes" only do for a time."""
    return bool(c and c.step and c.step.get("kind") in ("on", "off"))


async def _forced_now() -> Forced:
    """The dependencies as they apply at this moment: the chain itself may just have switched the source of one."""
    by_id = {d["id"]: d for d in await db.q("SELECT id, state, online FROM app_devices")}
    return forced_states(by_id, await db.q("SELECT * FROM app_dependencies WHERE enabled = 1 ORDER BY id"))


async def objection(t: dict[str, Any]) -> tuple[str, bool] | None:
    """(who, lasting) when a dependency or a stronger rule wants the opposite of a stored counter-action (tasks)."""
    if (await get_setting("rules_enabled", "1")) != "1":
        return None
    rule = await db.q1("SELECT id, priority FROM app_rules WHERE id = %s", (t["rule_id"],)) or {"id": t["rule_id"]}
    desired, forced = SWITCH_KINDS[t["action"]], await _forced_now()
    why = _outvoted(rule, t["device_id"], desired, forced)
    return (why, t["device_id"] not in forced and _lasting(_stronger(rule, t["device_id"], desired))) if why else None


def _outshone(rule: dict[str, Any], step: dict[str, Any]) -> str | None:
    """Why a light step must leave its lamp alone (a stronger rule sets the same property), or None."""
    rank = (rule.get("priority") or 0, -rule["id"])
    for c in _lights.get(_target(step), ()):
        if c.rule_id != rule["id"] and c.sets & LIGHT_KINDS[step["kind"]] and (c.priority, -c.rule_id) > rank:
            return c.reason
    return None


def rule_steps(rule: dict[str, Any], actions: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    """Steps in order; the legacy single action (columns on app_rules) becomes a one-step list."""
    if actions:
        return sorted(actions, key=lambda s: s.get("position") or 0)
    return [{"id": None, "kind": rule.get("action"), "target_device_id": rule.get("target_device_id"),
             "action_value": rule.get("action_value"), "duration_seconds": (rule.get("duration_minutes") or 0) * 60}]


def _target(step: dict[str, Any]) -> int:
    return int(to_number(step.get("target_device_id")) or 0)


def _seconds(step: dict[str, Any]) -> float:
    return max(0.0, float(to_number(step.get("duration_seconds")) or 0))


def chain_claims(steps: list[dict[str, Any]], final: bool, age: float = 0.0) -> dict[int, int]:
    """Device → state a chain wants: from its steps before the first wait, or (final) after all of them.

    `age`: seconds since a finished chain started. A step "for N minutes" claims nothing once its time is up.
    """
    out: dict[int, int] = {}
    over: set[int] = set()
    offset = 0.0
    for s in steps:
        kind, tid = s.get("kind"), _target(s)
        if kind == "wait":
            if not final:
                break
            offset += _seconds(s)
        elif final and kind in TIMED_KINDS and age >= offset + _seconds(s):
            out.pop(tid, None)
            over.add(tid)
        elif kind in SWITCH_KINDS:
            out[tid] = SWITCH_KINDS[kind]
        elif kind in LIGHT_KINDS and tid not in over and not _ends_effect(s):
            out[tid] = 1  # light settings switch the lamp on
    return out


def _keeps_running(rule: dict[str, Any], steps: list[dict[str, Any]], step: dict[str, Any]) -> bool:
    """Does "for N minutes" start again for as long as the rule stays true?

    Not when the rule pauses for longer than that (it runs from time to time), and not in a chain with
    waits (each of its steps has its own time).
    """
    return not any(s.get("kind") == "wait" for s in steps) and (rule.get("cooldown_minutes") or 0) * 60 <= _seconds(step)


def _reversal(steps: list[dict[str, Any]], i: int) -> tuple[str, float] | None:
    """(action, seconds until then) when a later step switches the device of step `i` back, and the chain leaves it that way.

    (Between two rounds of "on, off, on, off" nothing is stored: stopping the chain there must not start the next round.)
    """
    kind, tid = steps[i].get("kind"), _target(steps[i])
    if (kind not in ("on", "off") and kind not in LIGHT_KINDS) or _ends_effect(steps[i]):
        return None
    state, seconds = SWITCH_KINDS.get(kind, 1), 0.0
    final, first = state, None
    for s in steps[i + 1:]:
        if s.get("kind") == "wait":
            seconds += _seconds(s)
        elif _target(s) == tid and not _ends_effect(s):
            if s.get("kind") == "toggle":
                return None  # unknown
            final, at = SWITCH_KINDS.get(s.get("kind"), 1), seconds
            if s.get("kind") in TIMED_KINDS:  # ends in the opposite of what it switches to
                final, at = 1 - final, seconds + _seconds(s)
            if final != state and first is None:
                first = at
    return None if final == state or first is None else ("off" if state else "on", first)


def _usable(dev: dict[str, Any] | None) -> bool:
    """Can be switched now. A device hidden from the dashboard is still controlled by rules."""
    return bool(dev and dev.get("online"))


# ---------------------------------------------------------------- light steps

def _action_value(av: Any) -> dict[str, Any]:
    parsed = parse_json(av, {})
    return parsed if isinstance(parsed, dict) else {}


def light_params(step: dict[str, Any]) -> dict[str, Any] | None:
    """Arguments of command_light for a set_* step, or None when its stored value is unusable."""
    kind, av = step.get("kind"), _action_value(step.get("action_value"))
    if kind == "set_brightness":
        b = to_number(av.get("brightness"))
        return None if b is None else {"brightness": int(max(1, min(100, b)))}
    if kind == "set_color":
        hsv = av.get("hsv")
        if not (isinstance(hsv, list) and len(hsv) == 3 and all(to_number(x) is not None for x in hsv)):
            return None
        return {"hsv": [int(to_number(x)) for x in hsv]}
    if kind == "set_temp":
        k = to_number(av.get("color_temp"))
        return None if k is None else {"color_temp": int(k)}
    if kind == "set_effect":
        return {"effect": str(av["effect"])} if av.get("effect") else None
    return None


def _ends_effect(step: dict[str, Any]) -> bool:
    """Effect "Off": says nothing about on / off, and there is nothing to end on a lamp that is not lit."""
    return step.get("kind") == "set_effect" and str((light_params(step) or {}).get("effect") or "").strip().lower() == "off"


def _light_is_set(dev: dict[str, Any], step: dict[str, Any]) -> bool:
    """The lamp already shines the way a set_* step wants it."""
    p = light_params(step) or {}
    if "brightness" in p:
        return dev.get("brightness") == p["brightness"]
    if "hsv" in p:
        return dev.get("hsv") == ",".join(str(x) for x in p["hsv"]) and not dev.get("color_temp")
    if "color_temp" in p:
        return dev.get("color_temp") == p["color_temp"]
    effect = (parse_json(dev.get("capabilities"), {}) or {}).get("light_effect") or {}
    return effect.get("current") == p.get("effect")


# ---------------------------------------------------------------- chains

def chain_has_work(rule: dict[str, Any], steps: list[dict[str, Any]], by_id: dict[int, dict[str, Any]]) -> bool:
    """Would the chain change anything? If not, it is not started: no waits, no log lines, no cooldown."""
    state: dict[int, Any] = {}
    for s in steps:
        kind, tid = s.get("kind"), _target(s)
        dev = by_id.get(tid)
        if kind == "wait" or not _usable(dev):
            continue
        if kind == "toggle":
            return True
        if _ends_effect(s):
            if state.get(tid, dev.get("state")) == 1 and not _light_is_set(dev, s) and not _outshone(rule, s):
                return True
            continue
        desired = SWITCH_KINDS.get(kind, 1)
        if _outvoted(rule, tid, desired) or (kind in LIGHT_KINDS and _outshone(rule, s)):
            continue
        current = state.get(tid, dev.get("state"))
        if current != desired or dev.get("is_momentary"):
            return True
        if kind in LIGHT_KINDS and light_params(s) and not _light_is_set(dev, s):
            return True
        state[tid] = desired
    return False


async def _db(fn: Callable[[], Awaitable[Any]], insist: bool = True) -> Any:
    """A database operation of a chain. What must not be lost is repeated until the database is back."""
    while True:
        try:
            return await fn()
        except Exception as e:  # noqa: BLE001
            if not insist or not db.is_connection_error(e):
                raise
            await asyncio.sleep(DB_RETRY_SECS)


async def _switch_for(rule_id: int, device_id: int, on: bool, seconds: float) -> None:
    """Switch a device for a limited time.

    The counter-action is stored first: whatever happens after the command (no confirmation, a
    timeout, a lost database connection), a device that was switched on is also switched off.
    """
    revert, started, back = 0, now(), "off" if on else "on"
    with under_way([device_id]):
        ended = await ended_windows(device_id, back)
        if seconds > 0:
            revert = await schedule_in(device_id, seconds, back, is_revert=True, rule_id=rule_id)
        try:
            # `at`: a command that takes longer than the time itself must not count as newer than its counter-action.
            await command_set_state(device_id, on, at=started)
        except Exception as e:
            if revert and not may_have_switched(e):
                await db.execute("DELETE FROM app_scheduled_tasks WHERE id = %s", (revert,))
                revert = 0
            raise
        finally:
            if revert:  # stored, so the older ones are not needed any more
                await cancel_rule_tasks(rule_id, device_id, keep=revert)
                await drop_windows(ended)
        if revert:
            await restart_window(revert, seconds)


async def _still_valid(rule: dict[str, Any], step: dict[str, Any]) -> bool:
    """After a wait: is the rule still there, enabled and unchanged? (Saving a rule re-creates its steps.)"""
    if (await get_setting("rules_enabled", "1")) != "1":
        return False
    return bool(await db.q1(
        """SELECT a.id FROM app_rule_actions a JOIN app_rules r ON r.id = a.rule_id
            WHERE a.id = %s AND r.id = %s AND r.enabled = 1""", (step.get("id"), rule["id"])))


async def _wait(rule: dict[str, Any], step: dict[str, Any]) -> bool:
    """Pause a chain. False as soon as its rule is no longer valid: a corrected one must not wait for the old end."""
    end = time.monotonic() + _seconds(step)
    while (left := end - time.monotonic()) > 0:
        await asyncio.sleep(min(left, WAIT_SLICE_SECS))
        if not await _db(lambda: _still_valid(rule, step)):
            return False
    return True


class _Offline(ConnectionError):
    sent = False  # see poller.may_have_switched


async def _run_step(rule: dict[str, Any], steps: list[dict[str, Any]], i: int, label: str, chain: _Chain,
                    after_wait: bool) -> bool:
    """Carry out step `i`. True when a command was sent; raises when the device did not take it."""
    s = steps[i]
    rid, kind, tid = rule["id"], s.get("kind"), _target(s)
    # Re-read on every step so toggles and skips use the freshest state.
    dev = await _db(lambda: db.q1("SELECT * FROM app_devices WHERE id = %s", (tid,)), after_wait) if tid else None
    if not dev:
        await log("warn", "rules", f"{label}: device {tid or '?'} not found")
        return False
    name, momentary = name_of(dev), bool(dev.get("is_momentary"))
    desired = SWITCH_KINDS.get(kind, 1) if kind != "toggle" else int(dev.get("state") != 1)
    limit = _seconds(s) if kind in TIMED_KINDS else None
    chain.left.pop(tid, None)
    guard = chain.guards.get(tid, (0, ""))[0]
    # What this rule still has queued for the device: from earlier steps, or from a run that a restart has ended.
    takes_over = kind in ("on", "off") or (kind in LIGHT_KINDS and not _ends_effect(s))
    queued = await _db(lambda: pending_of_rule(rid, tid), after_wait) if takes_over else []
    reverses = any(SWITCH_KINDS[q["action"]] == desired for q in queued)  # this step does what is stored

    forced = await _db(_forced_now, after_wait)
    blocked = _outvoted(rule, tid, desired, forced) or (kind in LIGHT_KINDS and _outshone(rule, s)) or None
    if blocked:
        await log("debug", "rules", f"{label}: {name} left out, overruled by {blocked}")
        if not _ends_effect(s):
            chain.want(tid, desired, limit)
        if tid in forced:
            chain.left[tid] = i  # _run_chain tries it again
        elif kind in ("on", "off") and _lasting(_stronger(rule, tid, desired)):  # that rule decides about the device now
            await _db(lambda: cancel_rule_tasks(rid, tid))
            chain.guards.pop(tid, None)
            return False
        if reverses:  # the timers do it as soon as nobody objects any more
            await _db(lambda: make_due(rid, tid, "on" if desired else "off"))
            chain.guards.pop(tid, None)
        return False
    if not _usable(dev) and not (after_wait and kind in ("on", "off")):
        await log_throttled(f"chain-offline:{rid}:{tid}", QUIET_SECS, "warn", "rules", f"{label}: {name} is offline — skipped")
        return False
    reset_throttle(f"chain-offline:{rid}:{tid}")
    params: dict[str, Any] | None = None
    if kind in LIGHT_KINDS:
        params = light_params(s)
        if params is None:
            await log_throttled(f"chain-value:{s.get('id')}", QUIET_SECS, "warn", "rules",
                                f"{label}: {kind} has no usable value — skipped")
            return False
        if dev.get("state") != 1 and _ends_effect(s):
            return False
        if dev.get("state") == 1 and _light_is_set(dev, s):
            if not _ends_effect(s):
                chain.want(tid, desired)
            return False
    elif kind in ("on", "off") and dev.get("state") == desired and not momentary and not reverses:
        # (After an ON that was not confirmed, "already off" may be wrong.) "For N minutes" is always sent: it stores its end.
        chain.want(tid, desired)
        back = _reversal(steps, i) if queued and not guard else None  # an earlier run of this rule has switched it: take over
        if back:
            guard = await _db(lambda: schedule_in(tid, back[1] + GUARD_SECS, back[0], is_revert=True, rule_id=rid))
            chain.guards[tid] = (guard, back[0])
        await _db(lambda: cancel_rule_tasks(rid, tid, keep=guard))
        return False

    with under_way([] if kind in TIMED_KINDS else [tid]):  # for those, _switch_for says so
        await _send(rule, steps, i, chain, after_wait, dev, desired, params, reverses)
    await log("info", "rules", f"{label}: {name} {kind}", {"rule": rid})
    return True


async def _send(rule: dict[str, Any], steps: list[dict[str, Any]], i: int, chain: _Chain, after_wait: bool, dev: dict[str, Any],
                desired: int, params: dict[str, Any] | None, reverses: bool) -> None:
    """The command of step `i`. What a later step reverses is stored first, and what is stored already is brought in line."""
    s, rid, tid = steps[i], rule["id"], dev["id"]
    timed, lasting = s["kind"] in TIMED_KINDS, not _ends_effect(s)
    back = None if dev.get("is_momentary") or dev.get("state") == desired else _reversal(steps, i)
    started, guard = now(), 0
    if back:
        guard = await _db(lambda: schedule_in(tid, back[1] + GUARD_SECS, back[0], is_revert=True, rule_id=rid), after_wait)
    opposite = "off" if desired else "on"
    try:
        if not _usable(dev):
            raise _Offline(f"{name_of(dev)} is offline")
        if params is not None:
            await command_light(tid, **params)
        elif timed:
            await _switch_for(rid, tid, desired == 1, _seconds(s))
        else:
            await command_set_state(tid, desired == 1, at=started)
    except Exception as e:
        maybe = may_have_switched(e)
        if guard and (maybe or after_wait):  # after a wait the timers go on trying (_run_chain)
            chain.guards[tid] = (guard, back[0])
        elif guard:
            await _db(lambda: db.execute("DELETE FROM app_scheduled_tasks WHERE id = %s", (guard,)))
        if maybe and lasting:
            await _db(lambda: drop_undelivered(rid, tid, opposite, started))
        raise
    if lasting:
        chain.want(tid, desired, _seconds(s) if timed else None)
        await _db(lambda: drop_undelivered(rid, tid, opposite, started))
    if guard or reverses or params is None:
        chain.guards.pop(tid, None)
        if guard:
            chain.guards[tid] = (guard, back[0])
        if not timed:
            await _db(lambda: cancel_rule_tasks(rid, tid, keep=guard))


async def _hand_over(rule: dict[str, Any], steps: list[dict[str, Any]], i: int, chain: _Chain) -> None:
    """Let the timers deliver a step that failed: the chain waits or the rule pauses now, so no evaluation would
    repeat it in time. They try an OFF for a whole day; an ON for a shorter time and only while the rule is enabled."""
    rid, tid, action = rule["id"], _target(steps[i]), steps[i]["kind"]
    if action == "off":  # an "on" that was not delivered either would only start the device for a moment
        await _db(lambda: drop_undelivered(rid, tid, "on", now()))
    guard, stored = chain.guards.get(tid, (0, ""))
    if stored == action:
        return  # it is queued already
    if not guard and (back := _reversal(steps, i)):  # what the timers switch must be switched back as well
        row = await _db(lambda: schedule_in(tid, back[1] + GUARD_SECS, back[0], is_revert=True, rule_id=rid))
        chain.guards[tid] = (row, back[0])
    # Dated now, when the step was meant to happen: a later step of the chain must stay the newer command.
    await _db(lambda: schedule_in(tid, 0, action, rule_id=rid, is_revert=action == "off", retry_at=local_after(CHAIN_RETRY_SECS)))


async def _run_chain(rule: dict[str, Any], steps: list[dict[str, Any]], chain: _Chain) -> None:
    rid, total = rule["id"], len(steps)
    fired = waited = False
    failed: dict[int, int] = {}  # device → on/off step that it did not take

    def label(i: int) -> str:
        return f"#{rid} {rule['name']} step {i + 1}/{total}"

    async def hand_over_failed() -> None:
        for j in list(failed.values()):
            await _hand_over(rule, steps, j, chain)
        failed.clear()

    async def carry_out(i: int) -> bool:
        nonlocal fired
        kind, tid = steps[i].get("kind"), _target(steps[i])
        failed.pop(tid, None)
        try:
            sent = await _run_step(rule, steps, i, label(i), chain, waited)
        except Exception as e:  # noqa: BLE001 - one failed step does not abort the chain
            await log("error", "rules", f"{label(i)} failed", {"err": str(e) or type(e).__name__, "kind": kind})
            if kind in ("on", "off"):
                failed[tid] = i
            sent = False
        if sent and not fired:
            fired = True
            await _db(lambda: _mark_fired(rid))  # the cooldown applies while the chain runs
        if waited or (fired and rule.get("cooldown_minutes")):
            await hand_over_failed()
        return sent

    for i, s in enumerate(steps):
        if s.get("kind") == "wait":
            await log("info", "rules", f"{label(i)}: wait {_seconds(s):g}s")
            waited = True
            await hand_over_failed()
            if not await _wait(rule, s):
                await log("info", "rules", f"{label(i)}: the rule was changed or switched off meanwhile — stopped")
                await _db(lambda: end_rule_chain(rid, [g for g, _ in chain.guards.values()]))
                return
            continue
        if await carry_out(i):
            # Heating and pump: what a dependency did not allow a moment ago may be allowed after this step.
            for tid, j in list(chain.left.items()):
                if tid != _target(s):
                    await carry_out(j)


async def _chain_runner(rule: dict[str, Any], steps: list[dict[str, Any]], chain: _Chain) -> None:
    try:
        await _run_chain(rule, steps, chain)
    except Exception as e:  # noqa: BLE001
        await log("error", "rules", f"chain crashed #{rule['id']}", {"err": str(e) or type(e).__name__})
    finally:
        if _running.get(rule["id"]) is chain:
            del _running[rule["id"]]


# ---------------------------------------------------------------- evaluation

async def _mark_fired(rule_id: int) -> None:
    await db.execute("UPDATE app_rules SET last_fired_at = NOW(), fire_count = fire_count + 1 WHERE id = %s",
                     (rule_id,))


async def _extend_reverts(timed: list[tuple[dict[str, Any], dict[str, Any]]], by_id: dict[int, dict[str, Any]]) -> None:
    """While a rule stays true, its "for N minutes" starts again: move the pending counter-actions."""
    if not timed:
        return
    pending = {(r["rule_id"], r["device_id"], r["action"]): r for r in await db.q(
        """SELECT id, rule_id, device_id, action, run_at FROM app_scheduled_tasks
            WHERE status = 'pending' AND is_revert = 1 AND rule_id IS NOT NULL AND attempt_count = 0""")}
    for rule, s in timed:
        tid, desired = _target(s), SWITCH_KINDS[s["kind"]]
        row = pending.get((rule["id"], tid, "off" if desired else "on"))
        if not row or (by_id.get(tid) or {}).get("state") != desired or _outvoted(rule, tid, desired):
            continue
        until = local_after(_seconds(s))
        if until > row["run_at"]:
            await db.execute("UPDATE app_scheduled_tasks SET run_at = %s, retry_at = NULL WHERE id = %s AND status = 'pending'",
                             (until, row["id"]))


def _group(rows: list[dict[str, Any]], key: str) -> dict[int, list[dict[str, Any]]]:
    out: dict[int, list[dict[str, Any]]] = {}
    for r in rows:
        out.setdefault(r[key], []).append(r)
    return out


async def needs_clock() -> bool:
    """Is there a rule that depends on the time of day? Those are evaluated every minute, not only after polls."""
    return bool(await db.q1(
        """SELECT id FROM app_rules WHERE enabled = 1
              AND (trigger_type = 'time' OR start_time IS NOT NULL OR end_time IS NOT NULL) LIMIT 1"""))


async def evaluate_rules() -> None:
    global _claims, _forced, _lights
    if (await get_setting("rules_enabled", "1")) != "1":
        _was_true.clear()
        _claims, _forced, _lights = {}, {}, {}
        return
    t0, current = time.monotonic(), now()
    by_id = {d["id"]: d for d in await db.q("SELECT * FROM app_devices")}
    rules = await db.q("SELECT * FROM app_rules WHERE enabled = 1 ORDER BY priority DESC, id")
    await log("debug", "rules", f"eval start ({len(rules)} active rules)")
    conds_by_rule = _group(await db.q("SELECT * FROM app_rule_conditions"), "rule_id")
    acts_by_rule = _group(await db.q("SELECT * FROM app_rule_actions"), "rule_id")
    deps = await db.q("SELECT * FROM app_dependencies WHERE enabled = 1 ORDER BY id")

    claims: dict[int, list[Claim]] = {}
    lights: dict[int, list[LightClaim]] = {}
    chains: list[tuple[dict[str, Any], list[dict[str, Any]]]] = []
    timed: list[tuple[dict[str, Any], dict[str, Any]]] = []

    def claim(rule: dict[str, Any], device_id: int, desired: int, **kw: Any) -> None:
        claims.setdefault(device_id, []).append(
            Claim(rule["id"], rule.get("priority") or 0, desired, f"#{rule['id']} {rule['name']}", **kw))

    def claim_lights(rule: dict[str, Any], steps: list[dict[str, Any]]) -> None:
        for s in steps:
            if s.get("kind") in LIGHT_KINDS:
                lights.setdefault(_target(s), []).append(LightClaim(
                    rule["id"], rule.get("priority") or 0, LIGHT_KINDS[s["kind"]], f"#{rule['id']} {rule['name']}"))

    for r in rules:
        steps = rule_steps(r, acts_by_rule.get(r["id"]))
        if r["id"] in _running:
            for tid, desired in _running[r["id"]].states.items():
                claim(r, tid, desired, chain=_running[r["id"]])
            claim_lights(r, steps)
            continue
        if not in_time_window(current, r):
            cond: bool | None = False
        elif r.get("trigger_type") == "time":
            cond = True
        else:
            cond = await eval_conditions(by_id, conds_by_rule.get(r["id"], []))
        await log("debug", "rules", f"#{r['id']} {r['name']}: cond={'null' if cond is None else str(cond).lower()}")
        before = _was_true.get(r["id"])  # None: seen for the first time
        if cond is not None:
            _was_true[r["id"]] = cond
        if cond is not True:
            continue

        cooling = _within_cooldown(r, current)
        if any(s.get("kind") == "toggle" for s in steps) and (before is not False or cooling):
            continue  # only the change from false to true counts
        if len(steps) == 1 and (steps[0].get("kind") in SWITCH_KINDS or steps[0].get("kind") == "toggle"):
            s, tid = steps[0], _target(steps[0])
            state = (by_id.get(tid) or {}).get("state")
            if not cooling or chain_claims(steps, True, age_seconds(r.get("last_fired_at"), current)):
                claim(r, tid, SWITCH_KINDS.get(s["kind"], int(state != 1)), step=s, may_act=not cooling)
        else:
            for tid, desired in chain_claims(steps, cooling, age_seconds(r.get("last_fired_at"), current)).items():
                claim(r, tid, desired)
            claim_lights(r, steps)
            if not cooling:
                chains.append((r, steps))
        timed += [(r, s) for s in steps if s.get("kind") in TIMED_KINDS and _keeps_running(r, steps, s)]

    for gone in set(_was_true) - {r["id"] for r in rules}:
        del _was_true[gone]
    _claims, _forced, _lights = claims, forced_states(by_id, deps), lights

    for _ in range(3):  # what is switched here may be the source of a dependency
        for tid in {**_forced, **claims}:
            await _apply_vote(tid, by_id.get(tid))
        if (forced := forced_states(by_id, deps)) == _forced:
            break
        _forced = forced
    await _extend_reverts(timed, by_id)
    for r, steps in chains:
        if chain_has_work(r, steps, by_id):
            chain = _running[r["id"]] = _Chain(states=chain_claims(steps, False))
            for tid, cs in claims.items():  # from now on its claims follow its steps
                claims[tid] = [replace(c, chain=chain) if c.rule_id == r["id"] else c for c in cs]
            db.spawn(lambda r=r, steps=steps, chain=chain: _chain_runner(r, steps, chain), name=f"rule-chain-{r['id']}")
    await log("debug", "rules", f"eval done in {int((time.monotonic() - t0) * 1000)} ms")


async def _apply_vote(tid: int, dev: dict[str, Any] | None) -> None:
    """Bring one device into the state that won: forced by a dependency, or claimed by the strongest rule."""
    if not _usable(dev):
        return  # nothing to send to; logged by the poller when it went offline
    actor: Claim | None = None
    if tid in _forced:
        desired, reasons = _forced[tid]
    else:
        valid = [c for c in _claims.get(tid, ()) if c.wants(tid) is not None]
        if not valid:
            return
        desired = max((c.priority, c.wants(tid)) for c in valid)[1]
        winners = [c for c in valid if c.wants(tid) == desired]
        actor = next((c for c in winners if c.may_act and c.step is not None), None)
        if actor is None:
            return  # every rule behind this state is in its cooldown, or a chain takes care of it
        reasons = [c.reason for c in winners]
    if dev.get("state") == desired:
        return
    meta = {"reason": " | ".join(reasons)}
    try:
        if actor and actor.step["kind"] in TIMED_KINDS:
            await _switch_for(actor.rule_id, tid, desired == 1, _seconds(actor.step))
        else:
            await command_set_state(tid, desired == 1)
        dev["state"] = desired
        await log("info", "rules", f"{name_of(dev)} → {'ON' if desired else 'OFF'}", meta)
        if actor:
            await _mark_fired(actor.rule_id)
    except Exception as e:  # noqa: BLE001 - not marked as fired: the next evaluation tries again
        await log("error", "rules", f"switching {name_of(dev)} failed", {"err": str(e) or type(e).__name__, **meta})
