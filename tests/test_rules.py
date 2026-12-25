"""Rule engine: time windows, conditions and who wins when rules contradict each other."""

import asyncio
import datetime as dt
from math import inf

import pytest

from tapo import rules
from tapo.rules import (
    LATE_SECS,
    Claim,
    LightClaim,
    _keeps_running,
    _outshone,
    _reversal,
    _takes_back,
    chain_claims,
    chain_has_work,
    eval_conditions,
    forced_states,
    in_time_window,
)

D = dt.datetime
MON = 0b0000001


def cond(device_id, metric, operator, threshold, combinator="AND", position=0):
    return {"device_id": device_id, "metric": metric, "operator": operator, "threshold": threshold,
            "combinator": combinator, "position": position}


def dep(did, source, source_state, target, required):
    return {"id": did, "name": "", "source_device_id": source, "source_state": source_state,
            "target_device_id": target, "required_state": required}


def on(state=1, **kw):
    return {"online": 1, "state": state, **kw}


@pytest.mark.parametrize("when,inside", [
    (D(2026, 12, 7, 22, 0), True),    # Monday evening
    (D(2026, 12, 8, 5, 59), True),    # the night still belongs to Monday
    (D(2026, 12, 8, 6, 0), False),
    (D(2026, 12, 8, 22, 30), False),  # Tuesday is not selected
    (D(2026, 12, 7, 5, 0), False),    # the end of Sunday's window
])
def test_window_across_midnight_belongs_to_the_day_it_starts(when, inside):
    assert in_time_window(when, {"days_mask": MON, "start_time": "22:00:00", "end_time": "06:00:00"}) is inside


def test_open_ended_windows_and_days():
    noon = D(2026, 12, 7, 12, 0)
    assert in_time_window(noon, {"days_mask": 127, "start_time": "12:00", "end_time": None})
    assert not in_time_window(noon, {"days_mask": 127, "start_time": None, "end_time": "12:00"})
    assert in_time_window(noon, {"days_mask": None, "start_time": None, "end_time": None})
    assert not in_time_window(noon, {"days_mask": 0, "start_time": None, "end_time": None})  # no day selected


def test_conditions_skip_what_cannot_be_read():
    devices = {1: on(temperature=20.0), 2: {"online": 0, "temperature": 5.0}}
    cold, broken = cond(1, "temperature", "lt", "21.5"), cond(2, "temperature", "lt", 21, position=1)
    assert asyncio.run(eval_conditions(devices, [cold, broken])) is True     # the offline one does not decide
    assert asyncio.run(eval_conditions(devices, [broken])) is None           # nothing to decide by
    assert asyncio.run(eval_conditions(devices, [])) is None
    either = [cond(1, "temperature", "gt", 21), cond(1, "temperature", "lt", 21, "OR", 1)]
    assert asyncio.run(eval_conditions(devices, either)) is True
    assert asyncio.run(eval_conditions(devices, [either[0], {**either[1], "combinator": "AND"}])) is False


def test_dependency_interlock_beats_a_follower():
    heating, pump, zone = 1, 2, 3
    interlock = dep(1, heating, 0, pump, 0)          # heating off → pump must be off
    follower = dep(2, zone, 1, pump, 1)              # zone on → pump on
    by_id = {heating: on(0), pump: on(1), zone: on(1)}
    state, reasons = forced_states(by_id, [interlock, follower])[pump]
    assert state == 0 and reasons == ["dep #1"]


def test_a_pump_of_two_zones_runs_while_one_of_them_heats():
    a, b, pump = 1, 2, 3
    deps = [dep(1, a, 1, pump, 1), dep(2, a, 0, pump, 0), dep(3, b, 1, pump, 1), dep(4, b, 0, pump, 0)]
    assert forced_states({a: on(1), b: on(0), pump: on(0)}, deps)[pump][0] == 1
    assert forced_states({a: on(0), b: on(0), pump: on(1)}, deps)[pump][0] == 0


def test_an_offline_source_forces_nothing():
    assert forced_states({1: {"online": 0, "state": 0}, 2: on(1)}, [dep(1, 1, 0, 2, 0)]) == {}


def test_chain_step_gives_way_to_a_dependency_and_to_a_stronger_rule(monkeypatch):
    rule = {"id": 1, "priority": 0}
    monkeypatch.setattr(rules, "_forced", {7: (0, ["dep #1"])})
    monkeypatch.setattr(rules, "_claims", {8: [Claim(2, 1, 0, "#2 stronger")]})
    assert rules._outvoted(rule, 7, 1) == "dep #1"
    assert rules._outvoted(rule, 7, 0) is None
    assert rules._outvoted(rule, 8, 1) == "#2 stronger"
    assert rules._outvoted({"id": 1, "priority": 2}, 8, 1) is None


def test_chain_claims_and_idle_chains(monkeypatch):
    monkeypatch.setattr(rules, "_forced", {})
    monkeypatch.setattr(rules, "_claims", {})
    steps = [{"kind": "on", "target_device_id": 1}, {"kind": "wait", "duration_seconds": 60},
             {"kind": "off", "target_device_id": 1}, {"kind": "on", "target_device_id": 2}]
    rule = {"id": 1, "priority": 0}
    assert chain_claims(rule, steps, final=False) == {1: (1, inf)}
    assert chain_claims(rule, steps, final=True) == {2: (1, inf)}       # 1 was only switched on for a minute
    assert chain_has_work(rule, steps, {1: on(1), 2: on(1)})            # it will switch 1 off after the wait
    only_on = [steps[0], steps[3]]
    assert not chain_has_work(rule, only_on, {1: on(1), 2: on(1)})      # everything is as wanted
    assert not chain_has_work(rule, only_on, {1: {"online": 0, "state": 0}})


def step(kind, target=None, seconds=None):
    return {"kind": kind, "target_device_id": target, "duration_seconds": seconds}


def test_a_later_step_that_switches_back_is_known_in_advance():
    pump = [step("on", 1), step("wait", None, 60), step("on", 2), step("wait", None, 30), step("off", 1)]
    assert _reversal(pump, 0) == ("off", 90, 4)
    assert _reversal(pump, 2) is None and _reversal(pump, 4) is None
    assert _reversal([step("off", 1), step("wait", None, 5), step("set_brightness", 1)], 0) == ("on", 5, 2)
    assert _reversal([step("set_brightness", 1), step("on", 1), step("off", 1)], 0) == ("off", 0, 2)
    # not a lasting state: the timer of "on for" takes care of itself
    assert _reversal([step("off", 1), step("wait", None, 5), step("on_for", 1, 60)], 0) is None
    assert _reversal([step("on_for", 1, 60), step("off", 1)], 0) is None


def test_on_for_n_minutes_and_the_pause_between_runs():
    on_5_min = [step("on_for", 1, 300)]
    assert _keeps_running({"cooldown_minutes": 0}, on_5_min, on_5_min[0])
    assert _keeps_running({"cooldown_minutes": 5}, on_5_min, on_5_min[0])
    assert not _keeps_running({"cooldown_minutes": 60}, on_5_min, on_5_min[0])          # five minutes of every hour
    watering = [step("on_for", 1, 300), step("wait", None, 300), step("on_for", 2, 300)]
    assert not _keeps_running({"cooldown_minutes": 0}, watering, watering[0])            # one valve after the other


def test_a_step_claims_nothing_once_its_time_is_up():
    steps = [step("on_for", 1, 300), step("wait", None, 300), step("on_for", 2, 300), step("on", 3)]
    assert chain_claims({}, steps, True, 100) == {1: (1, 200), 2: (1, 500), 3: (1, inf)}
    assert chain_claims({}, steps, True, 400) == {2: (1, 200), 3: (1, inf)}
    assert chain_claims({}, steps, True, 700) == {3: (1, inf)}


def test_an_idle_rule_claims_what_it_leaves_behind():
    lamp = [step("set_brightness", 1), step("on_for", 1, 300)]
    assert chain_claims({"cooldown_minutes": 60}, lamp, True, inf) == {}       # five minutes of every hour: nothing
    assert chain_claims({"cooldown_minutes": 0}, lamp, True, inf) == {1: (1, 300 + LATE_SECS)}  # it starts again at every evaluation


def test_a_light_setting_after_on_for_belongs_to_its_time():
    light, minutes = step("set_brightness", 1), step("on_for", 1, 300)
    assert _reversal([light, minutes, light], 0) == ("off", 300, 1) and _reversal([light, minutes, light], 2) is None
    assert chain_claims({}, [minutes, step("wait", None, 600), light], True, 700) == {}
    assert chain_claims({}, [step("off", 1), step("wait", None, 600), light], True, 700) == {}             # as it was before
    assert chain_claims({}, [minutes, step("off", 1), light, step("on", 2)], True, inf) == {1: (1, inf), 2: (1, inf)}  # that one switches it on


def test_a_step_that_takes_back_an_earlier_one_is_only_its_end():
    pump = [step("on", 1), step("wait", None, 60), step("off", 1), step("wait", None, 60), step("on", 1)]
    assert [_takes_back(pump, i) for i in (0, 2, 4)] == [False, True, False]
    assert chain_claims({}, pump, final=True) == {1: (1, inf)}
    assert _takes_back([step("set_brightness", 1), step("off", 1)], 1)
    assert not _takes_back([step("off", 1), step("on", 2)], 1)
    assert not _takes_back([step("toggle", 1), step("off", 1)], 1)  # nobody knows what it takes back
    assert not _takes_back([step("off", 1), step("on_for", 1, 60)], 1)  # that one has a time of its own
    no_effect = {**step("set_effect", 1), "action_value": '{"effect": "Off"}'}
    assert _takes_back([no_effect, step("on", 1), step("off", 1)], 2)


def test_two_rules_never_take_turns_at_one_lamp(monkeypatch):
    night = LightClaim(2, 5, {"brightness"}, "#2 night")
    monkeypatch.setattr(rules, "_lights", {7: [night, LightClaim(1, 0, {"brightness"}, "#1 evening")]})
    monkeypatch.setattr(rules, "_claims", {7: [Claim(2, 5, 1, "#2 night"), Claim(1, 0, 1, "#1 evening")]})
    evening, dim = {"id": 1, "priority": 0}, step("set_brightness", 7)
    assert _outshone(evening, dim) == "#2 night"
    assert _outshone({"id": 2, "priority": 5}, dim) is None
    assert _outshone(evening, step("set_temp", 7)) is None                               # another property
    assert _outshone({"id": 3, "priority": 5}, step("set_color", 7)) == "#2 night"       # same priority: the older rule
    monkeypatch.setattr(rules, "_claims", {7: [Claim(2, 5, 0, "#2 night")]})
    assert _outshone(evening, dim) is None                                               # it does not want the lamp on now
