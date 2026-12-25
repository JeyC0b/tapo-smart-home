"""Rule engine: N conditions (device metrics or HTTP sources), AND/OR left to right.

* A condition that cannot be evaluated (offline device, failed HTTP fetch) is
  SKIPPED; the remaining ones decide. No evaluable condition → the rule is not true.
* What a true rule wants from a device is a *claim*. Claims on one device are resolved in this
  order: enabled dependencies, then the higher priority, then ON over OFF. A rule in its
  cooldown, or one whose chain is still running, keeps its claim and only does not act, so
  two rules that contradict each other never take turns at the relay. A rule that is true but
  has nothing to do must not claim what it would do, only what it leaves behind: a claim that
  nothing ends would keep all others from switching the device back.
* Of several true rules that set the same property of a lamp (brightness; colour, white or
  effect) the one with the higher priority does, then the older one. The others only switch it on.
* A rule with a single on/off step acts through this vote. All others (several steps, waits,
  light settings) run as a chain in the background; a step that loses the vote is left out.
* Waits are in memory. What a later step reverses ("pump on, wait, pump off") is therefore
  stored as a timer before the first of the two commands: the device is switched back also
  when the chain does not get that far.
* "On/off for N minutes" queues one counter-action per rule and device, and moves it for as
  long as the rule stays true. Not when the rule pauses for longer than that between two runs:
  "on for 5 minutes, pause 60" means five minutes of every hour. When the device already is in
  that state for the time of another window, the later end counts. A window that has begun goes on
  when its rule is not true any more, but only weaker rules have to wait for its end. That end
  itself is nobody's wish: the device stays as it is when any other rule wants that. "On, wait
  5 minutes, off" is the same thing: a step that takes back an earlier one is only such an end.
  After windows in both directions the device is where it was before the first (tasks.leads_nowhere).
* `toggle` acts once, when the conditions become true.
* A rule counts as fired (cooldown, counter) only when it had an effect: it sent a command, or
  stored an end of its own for a device that was in the wanted state already.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import math
import time
from collections import defaultdict
from collections.abc import Awaitable, Callable
from contextlib import nullcontext
from dataclasses import dataclass, field, replace
from typing import Any

from . import db
from .logger import log, log_throttled, reset_throttle
from .net_guard import pick_json, safe_fetch
from .poller import command_light, command_set_state, may_have_switched
from .settings import get_setting
from .tasks import (
    STAYS,
    cancel_ends,
    cancel_rows,
    cancel_rule_tasks,
    decided,
    drop_steps,
    end_rule_chain,
    ended_windows,
    is_end,
    is_under_way,
    leads_nowhere,
    make_due,
    on_its_way,
    pending_of_device,
    restart_window,
    same_group,
    schedule_in,
    store_end,
    switch_for_good,
    task_devices,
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
LATE_SECS = 20               # the evaluation at which "for N minutes" starts again may come this much later than N minutes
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
    """The steps of a rule that are running, or have come to their end since the last evaluation."""
    rule_id: int
    priority: int
    reason: str
    position: int = 0                                                 # the step that is carried out, or comes next
    states: dict[int, int] = field(default_factory=dict)              # device → state it wants from it …
    until: dict[int, float] = field(default_factory=dict)             # … and until when ("for N minutes", monotonic)
    guards: dict[int, tuple[int, int]] = field(default_factory=dict)  # device → stored counter-action (row, step it stands for)
    left: dict[int, int] = field(default_factory=dict)                # device → step that a dependency did not allow
    lasting: dict[int, int] = field(default_factory=dict)             # device → state in which it is left for good
    released: set[int] = field(default_factory=set)                   # devices whose end somebody has planned anew on the Timers page

    def want(self, device_id: int, state: int, seconds: float | None = None) -> None:
        self.states[device_id] = state
        self.until[device_id] = math.inf if seconds is None else time.monotonic() + seconds

    def wants(self, device_id: int) -> int | None:
        return self.states.get(device_id) if self.until.get(device_id, 0) > time.monotonic() else None


@dataclass(frozen=True)
class Claim:
    """What one rule wants from one device."""
    rule_id: int
    priority: float
    desired: int
    reason: str
    step: dict[str, Any] | None = None  # the single on/off step the vote carries out; None: a chain does it itself
    may_act: bool = False               # not in its cooldown
    lasting: bool = False               # it decides from now on, and not only for a time
    due: bool = False                   # "for N minutes" that has not begun yet
    until: float = math.inf             # its end (monotonic)


@dataclass(frozen=True)
class LightClaim:
    """What one rule sets on one lamp. It counts for as long as the rule wants the lamp to be on."""
    rule_id: int
    priority: float
    sets: set[str]
    reason: str


Forced = dict[int, tuple[int, list[str]]]  # device → (state, reasons) that dependencies ask for

# Result of the latest evaluation; running chains check their next step against it.
_claims: dict[int, list[Claim]] = {}
_chains: dict[int, _Chain] = {}   # rule → its chain, when it was running then or has been started since
_lights: dict[int, list[LightClaim]] = {}
_forced: Forced = {}
# Conditions of a rule at the previous evaluation (for steps that act on the change).
_was_true: dict[int, bool] = {}
_running: dict[int, _Chain] = {}  # rule → its chain
_turns: defaultdict[int, asyncio.Lock] = defaultdict(asyncio.Lock)  # device → the step that decides about it now


def running_chains() -> list[int]:
    return sorted(_running)


def _claims_on(device_id: int) -> list[Claim]:
    """What the rules want from a device at this moment (a chain wants something else with every step)."""
    t = time.monotonic()
    return [c for c in _claims.get(device_id, ()) if c.until > t] + [
        Claim(ch.rule_id, ch.priority, state, ch.reason, may_act=True, lasting=ch.lasting.get(device_id) == state)
        for ch in _chains.values() if (state := ch.wants(device_id)) is not None]


def end_cancelled(rule_id: int, device_id: int) -> None:
    """Somebody has cancelled the end that a rule had stored for a device, or has decided about the device since. The rule
    has no part in it any more: what it wanted for a time must not keep others from switching the device."""
    if (chain := _chains.get(rule_id)) and chain.lasting.get(device_id) != chain.states.get(device_id):
        chain.states.pop(device_id, None)
    if device_id in _claims:
        _claims[device_id] = [c for c in _claims[device_id] if c.lasting or c.rule_id != rule_id]


def forget(device_id: int, state: int) -> None:
    """Somebody has switched the device for good. A chain that had left it in the other state has no part in it any more."""
    for chain in _chains.values():
        if chain.states.get(device_id) == state:
            del chain.states[device_id]


def end_replanned(rule_id: int, device_id: int) -> None:
    """Somebody has changed the end that a rule had stored for a device: from now on it is up to the timers."""
    if chain := _running.get(rule_id):
        chain.guards.pop(device_id, None)
        chain.released.add(device_id)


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


def _as_end(rule: dict[str, Any]) -> dict[str, Any]:
    """The rule, when it does not want something but only takes back what it has done: any other rule is stronger."""
    return {**rule, "priority": -math.inf}


def _stronger(rule: dict[str, Any], device_id: int, desired: int) -> Claim | None:
    """The claim that overrules this state: a lasting one first."""
    rank = (rule.get("priority") or 0, desired)
    found = [c for c in _claims_on(device_id) if c.rule_id != rule["id"] and c.desired != desired and (c.priority, c.desired) > rank]
    return next((c for c in found if c.lasting), found[0] if found else None)


def _ends_of_others(rule_id: int, device_id: int, desired: int, stored: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The pending counter-actions (of `stored`: all there are) that will take a device out of this state."""
    rows = [r for r in stored if device_id in task_devices(r) and is_end(r)]
    interrupted = any(SWITCH_KINDS[r["action"]] == desired for r in rows)  # else those of a device that is so for good have no effect
    return [r for r in rows if r["rule_id"] != rule_id and SWITCH_KINDS[r["action"]] != desired and (interrupted or r.get("base_state") != desired)]


def _base(rule_id: int, device_id: int, desired: int, stored: list[dict[str, Any]]) -> int | None:
    """The state before the windows for whose time a device is in this state now."""
    return next((r["base_state"] for r in _ends_of_others(rule_id, device_id, desired, stored) if r.get("base_state") is not None), None)


def _needs_end(rule_id: int, device_id: int, desired: int, stored: list[dict[str, Any]]) -> bool:
    """Would a device that is in this state leave it without this rule? Because it is so only for the time of another
    window, or because another rule wants the opposite right now, and not only for a time."""
    return device_id not in _forced and (
        bool(_ends_of_others(rule_id, device_id, desired, stored))
        or any(c.rule_id != rule_id and c.may_act and c.lasting and c.desired != desired for c in _claims_on(device_id)))


def _lasting(c: Claim | None) -> bool:
    return bool(c and c.lasting)


async def _forced_now() -> Forced:
    """The dependencies as they apply at this moment: the chain itself may just have switched the source of one."""
    by_id = {d["id"]: d for d in await db.q("SELECT id, state, online FROM app_devices")}
    return forced_states(by_id, await db.q("SELECT * FROM app_dependencies WHERE enabled = 1 ORDER BY id"))


def belongs_to_running_chain(t: dict[str, Any]) -> bool:
    """The chain that has stored this counter-action does it itself when its time has come (its commands may take minutes).
    Not when it has tried in vain already."""
    chain = _running.get(t.get("rule_id") or 0)
    return bool(chain and any(row == t["id"] and step >= chain.position for row, step in chain.guards.values()))


async def objection(t: dict[str, Any]) -> tuple[str, str] | None:
    """(who, how) when something wants the opposite of what a rule has left to the timers.

    How: "dependency", "rule" (both for a time) or "lasting rule" (from now on).
    """
    if (await get_setting("rules_enabled", "1")) != "1":
        return None
    rid, tid, desired = t["rule_id"], t["device_id"], SWITCH_KINDS[t["action"]]
    forced = await _forced_now()
    if tid in forced:
        return None if forced[tid][0] == desired else (" | ".join(forced[tid][1]), "dependency")
    rule = await db.q1("SELECT * FROM app_rules WHERE id = %s", (rid,)) or {"id": rid}
    c = _stronger(_as_end(rule) if is_end(t) else rule, tid, desired)
    return (c.reason, "lasting rule" if _lasting(c) else "rule") if c else None


def _outshone(rule: dict[str, Any], step: dict[str, Any]) -> str | None:
    """Who sets the light instead of this step (a stronger rule sets the same property), or None."""
    rank = (rule.get("priority") or 0, -rule["id"])
    lit_by = {c.rule_id for c in _claims_on(_target(step)) if c.desired == 1}
    for c in _lights.get(_target(step), ()):
        if c.rule_id != rule["id"] and c.rule_id in lit_by and c.sets & LIGHT_KINDS[step["kind"]] and (c.priority, -c.rule_id) > rank:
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


def _only_light(steps: list[dict[str, Any]], i: int) -> bool:
    """Is step `i` a light setting that changes a lamp which is on, but never switches one on? The end of an effect, and what
    follows "on for N minutes": it belongs to that time and does not prolong it."""
    if steps[i].get("kind") not in LIGHT_KINDS:
        return False
    switched = next((s for s in reversed(steps[:i]) if _target(s) == _target(steps[i]) and s.get("kind") not in LIGHT_KINDS), {})
    return switched.get("kind") == "on_for" or _ends_effect(steps[i])


def _wanted_state(steps: list[dict[str, Any]], i: int) -> int | None:
    """On (1) or off (0), or None: nobody knows what a toggle will do. Light settings switch the lamp on, as a rule (_only_light)."""
    kind = steps[i].get("kind")
    return SWITCH_KINDS.get(kind) if kind not in LIGHT_KINDS else None if _only_light(steps, i) else 1


def _takes_back(steps: list[dict[str, Any]], i: int) -> bool:
    """Is step `i` the end of what the rule has begun with this device ("pump on, wait, pump off")?"""
    tid, state = _target(steps[i]), _wanted_state(steps, i)
    first = _wanted_state(steps, next(j for j, s in enumerate(steps) if j == i or (
        _target(s) == tid and (s.get("kind") == "toggle" or _wanted_state(steps, j) is not None))))
    return steps[i].get("kind") not in TIMED_KINDS and None not in (state, first) and state != first


def chain_claims(rule: dict[str, Any], steps: list[dict[str, Any]], final: bool, age: float = 0.0) -> dict[int, tuple[int, float]]:
    """Device → (state a chain wants, for how many seconds): from its steps before the first wait, or (final) after all of them.

    `age`: seconds since a finished chain started. A step "for N minutes" claims nothing once its time is up, and
    neither does a chain that has taken back what it had done.
    """
    out: dict[int, tuple[int, float]] = {}
    offset = 0.0
    for i, s in enumerate(steps):
        kind, tid, state = s.get("kind"), _target(s), _wanted_state(steps, i)
        if kind == "wait":
            if not final:
                break
            offset += _seconds(s)
        elif state is not None:
            left = math.inf
            if kind in TIMED_KINDS:
                left = _seconds(s) + LATE_SECS if _keeps_running(rule, steps, s) else offset + _seconds(s) - age
            if left > 0 and not _takes_back(steps, i):
                out[tid] = (state, left)
            else:
                out.pop(tid, None)
    return out


def _lasting_states(rule: dict[str, Any], steps: list[dict[str, Any]]) -> dict[int, int]:
    """Device → state in which a chain leaves it for good."""
    return {tid: state for tid, (state, seconds) in chain_claims(rule, steps, True, math.inf).items() if seconds == math.inf}


def _keeps_running(rule: dict[str, Any], steps: list[dict[str, Any]], step: dict[str, Any]) -> bool:
    """Does "for N minutes" start again for as long as the rule stays true?

    Not when the rule pauses for longer than that (it runs from time to time), and not in a chain with
    waits (each of its steps has its own time).
    """
    return not any(s.get("kind") == "wait" for s in steps) and (rule.get("cooldown_minutes") or 0) * 60 <= _seconds(step)


def _going_on(rule: dict[str, Any], steps: list[dict[str, Any]]) -> set[int]:
    """The devices for which this is so."""
    return {_target(s) for s in steps if s.get("kind") in TIMED_KINDS and _keeps_running(rule, steps, s)}


def _reversal(steps: list[dict[str, Any]], i: int) -> tuple[str, float, int] | None:
    """(action, seconds until then, step) when a later step switches the device of step `i` back, and the chain leaves it that way.

    (Between two rounds of "on, off, on, off" nothing is stored: stopping the chain there must not start the next round.)
    """
    state, tid = _wanted_state(steps, i), _target(steps[i])
    if state is None or steps[i].get("kind") in TIMED_KINDS:
        return None
    final, first, seconds = state, None, 0.0
    for j, s in enumerate(steps[i + 1:], i + 1):
        if s.get("kind") == "wait":
            seconds += _seconds(s)
        elif _target(s) == tid and not _only_light(steps, j):
            if s.get("kind") == "toggle":
                return None  # unknown
            final, at = _wanted_state(steps, j), seconds
            if s.get("kind") in TIMED_KINDS:  # ends in the opposite of what it switches to
                final, at = 1 - final, seconds + _seconds(s)
            if final != state and first is None:
                first = at, j
    return None if final == state or first is None else ("off" if state else "on", *first)


def _end_is_stored(steps: list[dict[str, Any]], i: int) -> bool:
    """Was step `i`, which takes something back, stored with the step it takes back? (Not in the middle of "on, off, on".)"""
    before = next(j for j in reversed(range(i)) if _target(steps[j]) == _target(steps[i]) and _wanted_state(steps, j) == 1 - _wanted_state(steps, i))
    return steps[before].get("kind") in TIMED_KINDS or _reversal(steps, before) is not None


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

def chain_has_work(rule: dict[str, Any], steps: list[dict[str, Any]], by_id: dict[int, dict[str, Any]],
                   stored: list[dict[str, Any]] | None = None) -> bool:
    """Would the chain change anything? If not, it is not started: no waits, no log lines, no cooldown."""
    state: dict[int, Any] = {}
    goes_on = _going_on(rule, steps)  # see _keep_windows
    for i, s in enumerate(steps):
        kind, tid = s.get("kind"), _target(s)
        dev = by_id.get(tid)
        if kind == "wait" or not _usable(dev):
            continue
        if kind == "toggle":
            return True
        sets_light = kind in LIGHT_KINDS and bool(light_params(s)) and not _light_is_set(dev, s) and not _outshone(rule, s)
        if _only_light(steps, i):
            if sets_light and state.get(tid, dev.get("state")) == 1:
                return True
            continue
        desired = SWITCH_KINDS.get(kind, 1)
        if _takes_back(steps, i):  # (its end waits when somebody wants the opposite only for a time)
            left_out = tid in _forced and _forced[tid][0] != desired or _lasting(_stronger(_as_end(rule), tid, desired))
        else:
            left_out = _outvoted(rule, tid, desired)
        if left_out:
            continue
        current = state.get(tid, dev.get("state"))
        if current != desired or dev.get("is_momentary") or sets_light or is_under_way(tid):
            return True
        # It is so already, but only for a time. The later end counts, and none at all when this rule says so for good.
        if tid not in goes_on and (_needs_end(rule["id"], tid, desired, stored or []) if kind in TIMED_KINDS or _reversal(steps, i)
                                   else any(not r["device_ids"] for r in _ends_of_others(rule["id"], tid, desired, stored or []))):
            return True
        state[tid] = desired
    return False


async def _db(fn: Callable[[], Awaitable[Any]], insist: bool = True) -> Any:
    """A database operation of a chain. What must not be lost is repeated until the database is back; what it refuses, twice."""
    refused = 0
    while True:
        try:
            return await fn()
        except Exception as e:  # noqa: BLE001
            if not db.is_connection_error(e):
                refused += 1
                if db.error_code(e) is None or refused > 2:
                    raise
            if not insist:
                raise
            await asyncio.sleep(DB_RETRY_SECS)


async def _switch_for(rule_id: int, device_id: int, on: bool, seconds: float, base: int | None = None) -> None:
    """Switch a device for a limited time (`base`: see store_end).

    The counter-action is stored first: whatever happens after the command (no confirmation, a
    timeout, a lost database connection), a device that was switched on is also switched off.
    """
    revert, started, back = 0, now(), "off" if on else "on"
    with under_way([device_id]), on_its_way(rule_id, device_id):
        ended = await ended_windows(device_id, back)
        if seconds > 0:
            revert = await store_end(device_id, back, local_after(seconds), rule_id=rule_id, base_state=base)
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
                await cancel_ends([r for r in ended if r["rule_id"] != rule_id])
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
    """Carry out step `i`. True when it has an effect; raises when the device did not take the command."""
    # Waits are often multiples of the poll interval, so an evaluation, a timer or another chain may decide about the
    # device in the same second. Chains do it one after another, the others know from here on. ("For N minutes" says so
    # itself: _switch_for.)
    tid = _target(steps[i])
    async with _turns[tid]:
        with under_way([] if steps[i].get("kind") in TIMED_KINDS else [tid]):
            return await _decide_step(rule, steps, i, label, chain, after_wait)


async def _decide_step(rule: dict[str, Any], steps: list[dict[str, Any]], i: int, label: str, chain: _Chain,
                       after_wait: bool) -> bool:
    s = steps[i]
    rid, kind, tid = rule["id"], s.get("kind"), _target(s)
    # Re-read on every step so toggles and skips use the freshest state.
    dev = await _db(lambda: db.q1("SELECT * FROM app_devices WHERE id = %s", (tid,)), after_wait) if tid else None
    if not dev:
        await log("warn", "rules", f"{label}: device {tid or '?'} not found")
        return False
    name, momentary = name_of(dev), bool(dev.get("is_momentary"))
    desired = SWITCH_KINDS.get(kind, 1) if kind != "toggle" else int(dev.get("state") != 1)
    lights = kind in LIGHT_KINDS and not _only_light(steps, i)  # it switches the lamp on
    chain.left.pop(tid, None)
    ends = _takes_back(steps, i)
    if kind == "toggle":
        steps[i] = {**s, "kind": "on" if desired else "off"}  # now it is known what a later step takes back
    if ends or kind == "toggle":
        chain.states.pop(tid, None)
    elif kind in SWITCH_KINDS or lights:  # also when it is left out or fails: from now on the rule wants nothing else
        chain.want(tid, desired, _seconds(s) if kind in TIMED_KINDS else None)
    # What the timers have for the device. `mine`: from earlier steps of this rule, or from a run that a restart has ended.
    stored = await _db(lambda: pending_of_device(tid), after_wait) if kind in SWITCH_KINDS or lights else []
    late = [q["id"] for q in stored if q["rule_id"] == rid and not is_end(q)]  # replaced by this step, whatever becomes of it
    await _db(lambda: cancel_rows(late, "replaced by the same rule"))
    stored = [q for q in stored if q["id"] not in late]
    mine = [q for q in stored if q["rule_id"] == rid]
    same = [q["id"] for q in mine if SWITCH_KINDS[q["action"]] == desired]  # this step does what is stored
    guard = _guard(chain, tid, mine)
    if ends and not momentary and (tid in chain.released or not same and _end_is_stored(steps, i)):
        # Nothing is left to take back: the first step was left out, or somebody has changed this end or decided about the device since.
        chain.guards.pop(tid, None)
        if not lights or dev.get("state") != 1:
            return False
        lights = ends = False  # the lamp is on again already: only its light is set

    forced = await _db(_forced_now, after_wait)
    outshone = _outshone(rule, s) if kind in LIGHT_KINDS else None  # then this step only switches the lamp on
    voter = _as_end(rule) if ends else rule
    blocked = _outvoted(voter, tid, desired, forced) or (outshone if not lights else None)
    if blocked:
        await log("debug", "rules", f"{label}: {name} left out, overruled by {blocked}")
        if tid in forced:
            chain.left[tid] = i  # _run_chain tries it again
        if tid not in forced and kind in ("on", "off") and _lasting(_stronger(voter, tid, desired)):
            await _db(lambda: cancel_rows(same, "overruled by another rule"))  # that one decides about the device from now on
        elif same:  # the timers do it when nobody objects any more
            await _db(lambda: make_due(rid, tid, "on" if desired else "off"))
        if guard in same:
            chain.guards.pop(tid)
        return False
    if desired == 0 and kind in SWITCH_KINDS and not ends:
        # An "on" that another rule could not deliver yet: the newest decision counts, also when there is nothing to send.
        await _db(lambda: drop_steps(tid))
    end = next((q for q in mine if ends and q["id"] in same), None)
    stays = bool(end and await _db(lambda: leads_nowhere(end)))
    if stays or ends and any(q["rule_id"] != rid and SWITCH_KINDS[q["action"]] == desired and is_later(q) and same_group(q, end) for q in stored):
        # Overlapping windows end when the last one does, whoever has begun it (see tasks._still_wanted).
        await _db(lambda: cancel_rows(same, STAYS if stays else "superseded by a newer command"))
        if guard in same:
            chain.guards.pop(tid)
        return False
    if not _usable(dev):
        await log_throttled(f"chain-offline:{rid}:{tid}", QUIET_SECS, "warn", "rules", f"{label}: {name} is offline")
        if kind == "on" or (kind == "off" and after_wait):
            raise _Offline(f"{name} is offline")  # the timers go on trying (_hand_over)
        return False
    reset_throttle(f"chain-offline:{rid}:{tid}")
    params: dict[str, Any] | None = None
    if outshone:
        await log("debug", "rules", f"{label}: the light of {name} is set by {outshone}")
    elif kind in LIGHT_KINDS:
        params = light_params(s)
        if params is None:
            await log_throttled(f"chain-value:{s.get('id')}", QUIET_SECS, "warn", "rules",
                                f"{label}: {kind} has no usable value — skipped")
            return False
        if dev.get("state") != 1 and _only_light(steps, i):
            return False

    busy = is_under_way(tid, own=int(kind not in TIMED_KINDS))  # somebody else is switching it: its state may be about to change
    later = _reversal(steps, i)
    if (kind in TIMED_KINDS or lights and later and steps[later[2]].get("kind") in TIMED_KINDS) and dev.get("state") == desired and not (
            momentary or busy or mine or _needs_end(rid, tid, desired, stored)):
        # The device is in this state for good, or a dependency holds it: "for N minutes" leaves it alone, and only the light is set.
        later, lights = None, False
        if kind in TIMED_KINDS:
            if tid not in _going_on(rule, steps):
                chain.states.pop(tid, None)
            return False

    # The other way round: ends of the present state that this rule has stored already and that this step makes obsolete.
    # ("For N minutes" replaces them itself, as soon as its new end is stored: _switch_for.)
    obsolete = [q["id"] for q in mine if SWITCH_KINDS[q["action"]] != desired and q["id"] != guard and kind not in TIMED_KINDS]
    for_good = not (later or ends) and (kind in ("on", "off", "toggle") or lights)  # then the time of others ends as well
    # What a later step reverses is stored now, also when the device was in this state before: only then does it count
    # when somebody switches it by hand meanwhile.
    back = later if not momentary and (dev.get("state") != desired or not guard) else None

    # ("Already off" may be wrong after an ON that was not confirmed, whose OFF is stored.) "For N minutes" is always sent: it stores its end.
    if dev.get("state") == desired and not busy and (_light_is_set(dev, s) if params is not None else not (
            kind in TIMED_KINDS or momentary or any(SWITCH_KINDS[q["action"]] == desired for q in stored))):
        if back:
            await _db(lambda: _store_guard(rid, tid, back, chain))
            await log("info", "rules", f"{label}: {name} is {'ON' if desired else 'OFF'} already", {"rule": rid})
        await _db(lambda: cancel_rows(obsolete, "replaced by the same rule"))
        if for_good:
            await _db(lambda: decided(tid, desired == 1))
        return bool(back)  # the rule has a part in it from now on, so its pause begins
    if params is not None and not lights:
        params["only_lit"] = True  # perhaps its time ends in this very second
    base = _base(rid, tid, desired, stored) if dev.get("state") == desired else None
    with on_its_way(rid, tid) if back else nullcontext():
        await _send(rule, s, chain, after_wait, dev, desired, ends, for_good, params, back, base, obsolete, same)
    await log("info", "rules", f"{label}: {name} {kind}", {"rule": rid})
    return True


def is_later(q: dict[str, Any], than: dt.datetime | None = None) -> bool:
    """Is this stored counter-action still to come (after `than`)? The one of a running chain is dated GUARD_SECS after the
    step it stands for: of two chains that end at the same moment one has to do it."""
    guards = {row for ch in _running.values() for row, _ in ch.guards.values()}
    return bool(q["is_revert"]) and q["run_at"] - dt.timedelta(seconds=GUARD_SECS if q["id"] in guards else 0) > (than or now())


def _guard(chain: _Chain, device_id: int, stored: list[dict[str, Any]]) -> int:
    """The counter-action that this chain has stored for a device (row), unless something has cancelled it meanwhile."""
    row = chain.guards.get(device_id, (0, 0))[0]
    return row if any(q["id"] == row for q in stored) else 0


async def _store_guard(rule_id: int, device_id: int, back: tuple[str, float, int], chain: _Chain | None = None) -> int:
    """Store what a later step reverses (see _reversal). It is for the case that the chain does not get that far."""
    row = await store_end(device_id, back[0], local_after(back[1] + GUARD_SECS), rule_id=rule_id)
    if chain:
        chain.guards[device_id] = (row, back[2])
    return row


async def _send(rule: dict[str, Any], s: dict[str, Any], chain: _Chain, after_wait: bool, dev: dict[str, Any], desired: int, ends: bool,
                for_good: bool, params: dict[str, Any] | None, back: tuple[str, float, int] | None, base: int | None,
                obsolete: list[int], same: list[int]) -> None:
    """The command of a step. What a later step reverses (`back`) is stored first; the rows of this rule that the step makes
    obsolete are dropped as soon as the device may have been switched, those that it carries out (`same`) when it was, and
    what others have stored as well then, when it decides `for_good`."""
    rid, tid, started, row, ended = rule["id"], dev["id"], now(), 0, []
    if back:
        ended = await _db(lambda: ended_windows(tid, back[0]), after_wait)
        row = await _db(lambda: _store_guard(rid, tid, back), after_wait)
        obsolete = [*obsolete, chain.guards.get(tid, (0, 0))[0]]

    async def switched() -> None:
        if row:
            chain.guards[tid] = (row, back[2])
        await _db(lambda: cancel_rows(obsolete, "replaced by the same rule"))
        await _db(lambda: cancel_ends([r for r in ended if r["rule_id"] != rid], restore=params is None))

    try:
        if params is not None:
            await command_light(tid, **params)
        elif s["kind"] in TIMED_KINDS:
            await _switch_for(rid, tid, desired == 1, _seconds(s), base)
        else:
            await command_set_state(tid, desired == 1, at=started, is_end=ends)
    except Exception as e:
        if may_have_switched(e):
            await switched()
        elif row:
            await _db(lambda: db.execute("DELETE FROM app_scheduled_tasks WHERE id = %s", (row,)))
        raise
    await switched()
    if for_good:
        await _db(lambda: decided(tid, desired == 1, restore=params is None))
    if s["kind"] in TIMED_KINDS and tid in chain.states:
        chain.want(tid, desired, _seconds(s))  # it begins when the command has arrived
    if s["kind"] in TIMED_KINDS or chain.guards.get(tid, (0, 0))[0] in same:
        chain.guards.pop(tid, None)
    if s["kind"] == "toggle":
        await _db(lambda: cancel_rule_tasks(rid, tid, keep=row))
    await _db(lambda: cancel_rows(same, "replaced by the same rule"))


async def _hand_over(rule: dict[str, Any], steps: list[dict[str, Any]], i: int, chain: _Chain) -> None:
    """Let the timers deliver a step that failed: the chain waits or the rule pauses now, so no evaluation would
    repeat it in time. They try an OFF for a whole day; an ON for a shorter time and only while the rule is enabled."""
    rid, tid, action = rule["id"], _target(steps[i]), steps[i]["kind"]
    mine = [q for q in await _db(lambda: pending_of_device(tid)) if q["rule_id"] == rid]
    # Earlier steps that were not delivered either are replaced by this one: they would only switch the device for a moment.
    old = [q["id"] for q in mine if not is_end(q) or q["action"] != action and q["run_at"] <= now()]
    await _db(lambda: cancel_rows(old, "replaced by the same rule"))
    mine = [q for q in mine if q["id"] not in old]
    stored = [q["id"] for q in mine if q["action"] == action]
    if chain.guards.get(tid, (0, 0))[0] in stored:
        del chain.guards[tid]  # from now on it is up to the timers
    back = _reversal(steps, i)
    if back and not _guard(chain, tid, mine):
        await _db(lambda: _store_guard(rid, tid, back, chain))  # what the timers switch must be switched back as well
    if not back and not _takes_back(steps, i):  # said for good: nothing brings the device back into the other state
        others = [q for q in await _db(lambda: pending_of_device(tid)) if q["is_revert"] and q["rule_id"] != rid and q["action"] != action]
        await _db(lambda: cancel_ends(others))
    if stored:
        await _db(lambda: make_due(rid, tid, action))
        return
    # Dated now, when the step was meant to happen: a later step of the chain must stay the newer command.
    await _db(lambda: schedule_in(tid, 0, action, rule_id=rid, is_revert=action == "off", base_state=int(action == "on") if _takes_back(steps, i) else None,
                                  retry_at=local_after(CHAIN_RETRY_SECS)))


async def _run_chain(rule: dict[str, Any], steps: list[dict[str, Any]], chain: _Chain) -> None:
    rid, total = rule["id"], len(steps)
    fired = waited = False
    failed: dict[int, int] = {}  # device → on/off step that it did not take

    def label(i: int) -> str:
        return f"#{rid} {rule['name']} step {i + 1}/{total}"

    async def hand_over(missing: dict[int, int]) -> None:
        """Nothing repeats these steps in time when the chain waits or the rule pauses now."""
        if waited or (fired and rule.get("cooldown_minutes")):
            for j in list(missing.values()):
                if steps[j].get("kind") in ("on", "off") and not (missing is chain.left and _takes_back(steps, j)):  # (see make_due)
                    await _hand_over(rule, steps, j, chain)
            missing.clear()

    async def carry_out(i: int) -> bool:
        nonlocal fired
        kind, tid = steps[i].get("kind"), _target(steps[i])
        failed.pop(tid, None)
        try:
            sent = await _run_step(rule, steps, i, label(i), chain, waited)
        except Exception as e:  # noqa: BLE001 - one failed step does not abort the chain
            if not isinstance(e, _Offline):  # that one is logged already
                await log("error", "rules", f"{label(i)} failed", {"err": str(e) or type(e).__name__, "kind": kind})
            if kind in ("on", "off"):
                failed[tid] = i
            sent = False
        if sent and not fired:
            fired = True
            await _db(lambda: _mark_fired(rid))  # the cooldown applies while the chain runs
        await hand_over(failed)
        return sent

    for i, s in enumerate(steps):
        chain.position = i
        if s.get("kind") == "wait":
            await log("info", "rules", f"{label(i)}: wait {_seconds(s):g}s")
            waited = True
            await hand_over(failed)
            await hand_over(chain.left)
            if not await _wait(rule, s):
                await log("info", "rules", f"{label(i)}: the rule was changed or switched off meanwhile — stopped")
                chain.states.clear()
                await _db(lambda: end_rule_chain(rid, [g for g, _ in chain.guards.values()]))
                return
            continue
        sent = await carry_out(i)
        chain.position = i + 1
        if sent:
            # Heating and pump: what a dependency did not allow a moment ago may be allowed after this step.
            for tid, j in list(chain.left.items()):
                if tid != _target(s):
                    await carry_out(j)
    await hand_over(chain.left)


async def _chain_runner(rule: dict[str, Any], steps: list[dict[str, Any]], chain: _Chain) -> None:
    try:
        await _run_chain(rule, steps, chain)
    except Exception as e:  # noqa: BLE001
        chain.states.clear()
        await log("error", "rules", f"chain crashed #{rule['id']}", {"err": str(e) or type(e).__name__})
    finally:
        if _running.get(rule["id"]) is chain:
            del _running[rule["id"]]


# ---------------------------------------------------------------- evaluation

async def _mark_fired(rule_id: int) -> None:
    await db.execute("UPDATE app_rules SET last_fired_at = NOW(), fire_count = fire_count + 1 WHERE id = %s",
                     (rule_id,))


def _begun(device_id: int, rule_id: int, seconds: float) -> None:
    """"For N minutes" that was due has begun: now it is known when its claim ends."""
    _claims[device_id] = [replace(c, due=False, until=time.monotonic() + seconds) if c.due and c.rule_id == rule_id else c
                          for c in _claims[device_id]]


async def _keep_windows(timed: list[tuple[dict[str, Any], dict[str, Any], bool]], by_id: dict[int, dict[str, Any]],
                        stored: list[dict[str, Any]]) -> None:
    """"For N minutes" of the rules that are true (rule, step, is it due) and whose device is in the wanted state.

    One that starts again for as long as its rule stays true: move its end. One whose device was in that state already
    has no end yet: it gets one when the device would not stay that way by itself (_needs_end). A lamp that somebody has
    switched on for good is left alone.
    """
    for rule, s, due in timed:
        tid, desired, seconds = _target(s), SWITCH_KINDS[s["kind"]], _seconds(s)
        dev, back = by_id.get(tid) or {}, "off" if desired else "on"
        if dev.get("state") != desired or _outvoted(rule, tid, desired):
            continue
        mine = [r for r in stored if (r["rule_id"], r["device_id"], r["action"]) == (rule["id"], tid, back)]
        if mine and (due or max(r["run_at"] for r in mine) >= local_after(seconds)):
            continue
        if not mine and not (_usable(dev) and _needs_end(rule["id"], tid, desired, stored)):
            continue
        reason = {"reason": f"#{rule['id']} {rule['name']}"}
        try:
            base = _base(rule["id"], tid, desired, stored)
            if is_under_way(tid):  # perhaps it is being switched back in this very second
                await _switch_for(rule["id"], tid, desired == 1, seconds, base)
            elif mine:
                await restart_window(max(mine, key=lambda r: r["run_at"])["id"], seconds)
            else:
                await store_end(tid, back, local_after(seconds), rule_id=rule["id"], base_state=base)
        except Exception as e:  # noqa: BLE001 - the next evaluation tries again
            await log("error", "rules", f"switching {name_of(dev)} failed", {"err": str(e) or type(e).__name__, **reason})
            continue
        if due:
            _begun(tid, rule["id"], seconds)
        if not mine:
            await _mark_fired(rule["id"])  # it has a part in it from now on, so its pause begins
            await log("info", "rules", f"{name_of(dev)} stays {'ON' if desired else 'OFF'} for {seconds / 60:g} min", reason)


async def _drop_ends(by_id: dict[int, dict[str, Any]], stored: list[dict[str, Any]]) -> None:
    """A rule says "on" for good and finds the device on already, but only for the time of a window: that end does not count any more,
    neither does an older plain "off" that waits until a dependency allows it."""
    for tid, cs in _claims.items():
        dev = by_id.get(tid) or {}
        if dev.get("state") is None or not any(
                c.lasting and c.may_act and c.desired == dev["state"] and not _outvoted({"id": c.rule_id, "priority": c.priority}, tid, c.desired) for c in cs):
            continue
        ends = [r for r in stored if r["device_id"] == tid and not r["device_ids"] and SWITCH_KINDS[r["action"]] != dev["state"]]
        if ends:
            await decided(tid, dev["state"] == 1)
            stored[:] = [r for r in stored if r["device_id"] != tid or r["device_ids"]]


async def _drop_late_steps() -> None:
    """A step "on" that the timers still try to deliver, while the rules that are true now want the device off. It is off
    already, or out of reach: nobody sends a command that would make the late one give way."""
    for t in await db.q("SELECT DISTINCT device_id FROM app_scheduled_tasks WHERE status = 'pending' AND is_revert = 0 AND rule_id IS NOT NULL"):
        tid = t["device_id"]
        if tid not in _forced and max(((c.priority, c.desired) for c in _claims_on(tid)), default=(0, 1))[1] == 0:
            await drop_steps(tid)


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
    global _claims, _chains, _forced, _lights
    if (await get_setting("rules_enabled", "1")) != "1":
        _was_true.clear()
        _claims, _chains, _forced, _lights = {}, {}, {}, {}
        return
    t0, current = time.monotonic(), now()
    by_id = {d["id"]: d for d in await db.q("SELECT * FROM app_devices")}
    rules = await db.q("SELECT * FROM app_rules WHERE enabled = 1 ORDER BY priority DESC, id")
    await log("debug", "rules", f"eval start ({len(rules)} active rules)")
    conds_by_rule = _group(await db.q("SELECT * FROM app_rule_conditions"), "rule_id")
    acts_by_rule = _group(await db.q("SELECT * FROM app_rule_actions"), "rule_id")
    deps = await db.q("SELECT * FROM app_dependencies WHERE enabled = 1 ORDER BY id")
    windows = _group(await db.q("""SELECT rule_id, device_id, action, run_at FROM app_scheduled_tasks
                                    WHERE status = 'pending' AND is_revert = 1 AND action IN ('on', 'off') AND rule_id IS NOT NULL
                                      AND run_at > NOW()"""), "rule_id")

    claims: dict[int, list[Claim]] = {}
    lights: dict[int, list[LightClaim]] = {}
    running: dict[int, _Chain] = {}
    chains: list[tuple[dict[str, Any], list[dict[str, Any]]]] = []
    timed: list[tuple[dict[str, Any], dict[str, Any], bool]] = []

    def claim(rule: dict[str, Any], device_id: int, desired: int, seconds: float = math.inf, **kw: Any) -> None:
        claims.setdefault(device_id, []).append(Claim(**{
            "rule_id": rule["id"], "priority": rule.get("priority") or 0, "desired": desired,
            "reason": f"#{rule['id']} {rule['name']}", "until": time.monotonic() + seconds, **kw}))

    def unclaim(rule: dict[str, Any]) -> None:
        for tid, cs in claims.items():
            claims[tid] = [c for c in cs if c.rule_id != rule["id"]]

    def has_begun(rule: dict[str, Any], device_id: int, desired: int) -> bool:
        """Is the end of its time still to come? (Somebody may have ended it by hand.)"""
        return any(w["device_id"] == device_id and SWITCH_KINDS[w["action"]] != desired for w in windows.get(rule["id"], ()))

    def claim_lights(rule: dict[str, Any], steps: list[dict[str, Any]], less: float = 0) -> None:
        for s in steps:
            if s.get("kind") in LIGHT_KINDS:
                lights.setdefault(_target(s), []).append(LightClaim(
                    rule["id"], (rule.get("priority") or 0) - less, LIGHT_KINDS[s["kind"]], f"#{rule['id']} {rule['name']}"))

    def claim_windows(rule: dict[str, Any], less: float = 0) -> list[int]:
        """The time that has begun, by what is stored: of a rule that is not true any more, or whose steps say nothing about it now."""
        out = []
        for w in windows.get(rule["id"], ()):
            tid, state = w["device_id"], 1 - SWITCH_KINDS[w["action"]]
            if (by_id.get(tid) or {}).get("state") == state and not any(c.rule_id == rule["id"] for c in claims.get(tid, ())):
                claim(rule, tid, state, (w["run_at"] - current).total_seconds(), priority=(rule.get("priority") or 0) - less)
                out.append(tid)
        return out

    for r in rules:
        steps = rule_steps(r, acts_by_rule.get(r["id"]))
        if r["id"] in _running:
            running[r["id"]] = _running[r["id"]]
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
            # "For N minutes" that has begun goes on. Only weaker rules have to wait for its end.
            begun = claim_windows(r, 0.5)
            claim_lights(r, [s for s in steps if _target(s) in begun], 0.5)
            continue

        cooling, age = _within_cooldown(r, current), age_seconds(r.get("last_fired_at"), current)
        if any(s.get("kind") == "toggle" for s in steps) and (before is not False or cooling):
            claim_windows(r)
            continue  # only the change from false to true counts
        timed += [(r, s, False) for s in steps if s.get("kind") in TIMED_KINDS and _keeps_running(r, steps, s)]
        if len(steps) == 1 and (steps[0].get("kind") in SWITCH_KINDS or steps[0].get("kind") == "toggle"):
            s, tid = steps[0], _target(steps[0])
            state = (by_id.get(tid) or {}).get("state")
            desired = SWITCH_KINDS.get(s["kind"], int(state != 1))
            if s["kind"] not in TIMED_KINDS:
                claim(r, tid, desired, step=s, may_act=not cooling, lasting=s["kind"] != "toggle")
            elif _keeps_running(r, steps, s):
                claim(r, tid, desired, _seconds(s) + LATE_SECS, step=s, may_act=not cooling)
            elif not cooling:
                claim(r, tid, desired, _seconds(s), step=s, may_act=True, due=True)
                timed.append((r, s, True))
            elif has_begun(r, tid, desired):
                claim(r, tid, desired, _seconds(s) - age, step=s)
        else:
            final, goes_on = _lasting_states(r, steps), _going_on(r, steps)
            for tid, (desired, seconds) in chain_claims(r, steps, cooling, age).items():
                if not cooling or seconds == math.inf or tid in goes_on or has_begun(r, tid, desired):
                    claim(r, tid, desired, seconds, lasting=final.get(tid) == desired, may_act=not cooling)
            claim_lights(r, steps)
            if cooling:
                claim_windows(r)
            else:
                chains.append((r, steps))

    for gone in set(_was_true) - {r["id"] for r in rules}:
        del _was_true[gone]
    _claims, _chains, _forced, _lights = claims, running, forced_states(by_id, deps), lights

    for _ in range(3):  # what is switched here may be the source of a dependency
        for tid in {**_forced, **claims}:
            await _apply_vote(tid, by_id.get(tid))
        if (forced := forced_states(by_id, deps)) == _forced:
            break
        _forced = forced
    await _drop_late_steps()
    stored = await db.q("""SELECT id, rule_id, device_id, device_ids, retry_targets, action, is_revert, base_state, run_at FROM app_scheduled_tasks
                            WHERE status = 'pending' AND is_revert = 1 AND action IN ('on', 'off')""")
    await _drop_ends(by_id, stored)
    await _keep_windows(timed, by_id, stored)
    for tid, cs in claims.items():  # "for N minutes" that is due, but has no reason to begin now
        claims[tid] = [c for c in cs if not c.due]
    for r, steps in chains:
        works = chain_has_work(r, steps, by_id, stored)
        unclaim(r)
        if works:  # from now on its claims follow its steps
            chain = _running[r["id"]] = _chains[r["id"]] = _Chain(
                r["id"], r.get("priority") or 0, f"#{r['id']} {r['name']}", lasting=_lasting_states(r, steps))
            for tid, (desired, seconds) in chain_claims(r, steps, False).items():
                chain.want(tid, desired, seconds)
            db.spawn(lambda r=r, steps=steps, chain=chain: _chain_runner(r, steps, chain), name=f"rule-chain-{r['id']}")
        else:  # like in its pause: what it leaves behind
            for tid, (desired, seconds) in chain_claims(r, steps, True, math.inf).items():
                claim(r, tid, desired, seconds, lasting=seconds == math.inf, may_act=True)
    await log("debug", "rules", f"eval done in {int((time.monotonic() - t0) * 1000)} ms")


async def _apply_vote(tid: int, dev: dict[str, Any] | None) -> None:
    """Bring one device into the state that won: forced by a dependency, or claimed by the strongest rule."""
    if not _usable(dev):
        return  # nothing to send to; logged by the poller when it went offline
    actor: Claim | None = None
    if tid in _forced:
        desired, reasons = _forced[tid]
    else:
        valid = _claims_on(tid)
        if not valid:
            return
        desired = max((c.priority, c.desired) for c in valid)[1]
        winners = [c for c in valid if c.desired == desired]
        actor = next((c for c in winners if c.may_act and c.step is not None), None)
        if actor is None:
            return  # every rule behind this state is in its cooldown, or a chain takes care of it
        reasons = [c.reason for c in winners]
    if dev.get("state") == desired and not is_under_way(tid):
        return  # (see _keep_windows)
    meta = {"reason": " | ".join(reasons)}
    try:
        if actor and actor.step["kind"] in TIMED_KINDS:
            seconds = _seconds(actor.step)
            await _switch_for(actor.rule_id, tid, desired == 1, seconds)
            _begun(tid, actor.rule_id, seconds)
        elif actor:
            await switch_for_good(tid, desired == 1)
        else:  # a dependency, which only decides for a time
            with under_way([tid]):
                await command_set_state(tid, desired == 1, at=now(), is_end=True)
        dev["state"] = desired
        await log("info", "rules", f"{name_of(dev)} → {'ON' if desired else 'OFF'}", meta)
        if actor:
            await _mark_fired(actor.rule_id)
    except Exception as e:  # noqa: BLE001 - not marked as fired: the next evaluation tries again
        await log("error", "rules", f"switching {name_of(dev)} failed", {"err": str(e) or type(e).__name__, **meta})
