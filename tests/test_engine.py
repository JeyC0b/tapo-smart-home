"""The automation as a whole: rules, timers and the scheduler on a virtual clock (engine_sim.py)."""

import os
import random

import pytest
from engine_sim import Home, clock

from tapo import rules


@pytest.fixture
def home(monkeypatch):
    return Home(monkeypatch)


# ---------------------------------------------------------------- who wins

def test_priority_then_on_over_off_and_nobody_takes_turns(home):
    for name in ("heating", "lamp"):
        home.device(name)
    home.rule("frost", ("on", "heating"), priority=5)
    home.rule("saving", ("off", "heating"))
    home.rule("evening", ("on", "lamp"))
    home.rule("away", ("off", "lamp"))
    home.run(3)
    assert home.history("heating") == home.history("lamp") == "on 0"
    assert home.devices.sent == 2


def test_heating_and_its_pump_start_together(home):
    """The pump may still be off when the rule fires: the interlock must not cost the whole pause of an hour."""
    home.device("heating")
    home.device("pump")
    home.depends("pump", 0, "heating", 0)
    home.rule("cold", ("on", "heating"), ("on", "pump"), cooldown_minutes=60)
    home.run(3)
    assert home.history("heating") == home.history("pump") == "on 0"


def test_two_zones_share_a_pump(home):
    home.device("pump")
    home.rule("bath", ("on", "pump"), ("wait", 600), ("off", "pump"), cooldown_minutes=60)
    home.rule("hall", ("on", "pump"), ("wait", 1200), ("off", "pump"), cooldown_minutes=60)
    home.run(0.9)
    assert home.history("pump") == "on 0, off 20"
    assert home.timers() == []


# ---------------------------------------------------------------- "for N minutes"

def test_on_for_goes_on_while_the_rule_is_true(home):
    home.device("fan")
    home.rule("damp", ("on_for", "fan", 900))
    home.run(3, (62, lambda: home.room("damp", 25)))
    assert home.history("fan") == "on 0, off 75"  # evaluated for the last time after 60 minutes


def test_five_minutes_of_every_hour(home):
    home.device("fan")
    home.rule("air", ("on_for", "fan", 300), cooldown_minutes=60)
    home.run(2.5)
    assert home.history("fan") == "on 0, off 5, on 60, off 65, on 120, off 125"


def test_a_window_that_was_ended_by_hand_does_not_prolong_the_next_one(home):
    home.device("heater")
    home.run(5, (0, lambda: home.timer("heater", "on_for", 240)), (30, lambda: home.by_hand("heater", 0)),
             (60, lambda: home.timer("heater", "on_for", 10)))
    assert home.history("heater") == "on 0, off 30, on 60, off 70"


def test_the_same_when_the_next_one_is_not_confirmed_and_then_cancelled(home):
    """The relay may be on: its switch-off after ten minutes must not wait for the window of four hours that was ended."""
    heater = home.device("heater")

    def once_more():
        heater.faults = ["unconfirmed"]
        home.timer("heater", "on_for", 10)

    home.run(5, (0, lambda: home.timer("heater", "on_for", 240)), (30, lambda: home.by_hand("heater", 0)),
             (60, once_more), (60.25, lambda: home.cancel_timer("heater", "on_for")))
    assert home.history("heater") == "on 0, off 30, on 60, off 70"


def test_overlapping_windows_end_with_the_last_one(home):
    home.device("heater")
    home.run(5, (0, lambda: home.timer("heater", "on_for", 240)), (60, lambda: home.timer("heater", "on_for", 10)))
    assert home.history("heater") == "on 0, off 240"


def test_a_command_that_takes_longer_than_its_time(home):
    fan = home.device("fan")
    home.device("lamp")
    fan.faults = [4.5]  # done when its switch-off is due already, but before the timers look again
    home.rule("bell", ("on_for", "fan", 5), ("on", "lamp"), cooldown_minutes=600)
    home.run(1)
    assert [state for _, state in fan.changes] == [1, 0]


def test_light_settings_and_on_for_in_one_rule(home):
    lamp = home.device("lamp", lamp=True)
    home.rule("motion", ("set_brightness", "lamp", 60), ("on_for", "lamp", 300), cooldown_minutes=60)
    home.run(0.9)
    assert home.history("lamp") == "on 0, off 5" and lamp.brightness == 60


# ---------------------------------------------------------------- chains with waits

FLASH = ("on", "valve"), ("wait", 600), ("off", "valve"), ("wait", 1800), ("on", "valve"), ("wait", 600), ("off", "valve")


@pytest.mark.parametrize("what,expected", [
    (None, "on 0, off 10, on 40, off 50"),
    (lambda h: h.enable("water", False), "on 0, off 10"),
    (lambda h: h.save_steps("water", *FLASH[:3]), "on 0, off 10"),
    (lambda h: h.restart(), "on 0, off 10"),
], ids=["undisturbed", "switched off", "saved", "restart"])
def test_a_chain_that_ends_in_its_pause_does_not_start_the_next_round(home, what, expected):
    home.device("valve")
    home.rule("water", *FLASH, cooldown_minutes=600)
    home.run(4, *[(20, lambda: what(home))] if what else ())
    assert home.history("valve") == expected
    assert home.timers() == []


@pytest.mark.parametrize("what", [
    lambda h: h.restart(),
    lambda h: h.enable("circulation", False),
    lambda h: setattr(h.db, "down", True),
], ids=["restart", "switched off", "no database"])
def test_the_pump_is_switched_off_whatever_happens_during_the_wait(home, what):
    pump = home.device("pump")
    home.rule("circulation", ("on", "pump"), ("wait", 600), ("off", "pump"), cooldown_minutes=600)
    home.run(2, (5, lambda: what(home)), (30, lambda: setattr(home.db, "down", False)))
    assert pump.state == 0 and len(pump.changes) == 2
    assert home.timers() == []


def test_a_step_without_confirmation_is_still_reversed(home):
    home.device("pump").faults = ["unconfirmed"]
    home.rule("circulation", ("on", "pump"), ("wait", 600), ("off", "pump"), cooldown_minutes=600)
    home.run(1)
    assert home.history("pump") == "on 0, off 10"


def test_a_device_that_is_away_for_the_whole_time_is_left_alone(home):
    """An "on" whose time is over when the device comes back would start the pump for nothing."""
    home.device("lamp")
    pump = home.device("pump")
    pump.reachable = False
    home.rule("flush", ("on", "lamp"), ("on", "pump"), ("wait", 20), ("off", "pump"), cooldown_minutes=600)
    home.run(2, (8, lambda: setattr(pump, "reachable", True)))
    assert home.history("pump") == "" and home.timers() == []


def test_a_device_that_is_away_for_a_moment_is_switched_later(home):
    home.device("heating")
    pump = home.device("pump")
    pump.reachable = False
    home.rule("cold", ("on", "heating"), ("on", "pump"), cooldown_minutes=60)
    home.run(0.9, (0.3, lambda: setattr(pump, "reachable", True)))
    assert home.history("heating") == "on 0" and home.history("pump") == "on 1"


# ---------------------------------------------------------------- polling

def test_a_value_that_the_database_refuses_concerns_one_device_only(home):
    hub = home.hub()
    home.device("broken", None, temperature=20.0, hub=hub)
    good = home.device("good", None, temperature=20.0, hub=hub)
    home.db.refuses = lambda sql, params: sql.lstrip().startswith("UPDATE app_devices") and "broken" in params
    home.run(1, (5, lambda: setattr(good, "temperature", 21.5)))
    stored = {r["device_id"]: r["temperature"] for r in home.db.run("SELECT * FROM app_devices")}
    assert stored == {"broken": 20.0, "good": 21.5}
    assert [r["message"] for r in home.db.run("SELECT * FROM app_logs WHERE level = 'error'")] == ["broken: values not stored"]


# ---------------------------------------------------------------- anything at any time
#
# Every device has a state where it belongs, and every rule only takes it away from there for a time. Whatever happens in
# between: once the rooms are warm and everything works again, the devices are back and nothing is left behind.

SEEDS = range(*map(int, os.environ.get("ENGINE_SEEDS", "0 30").split()))  # after a change of the engine: ENGINE_SEEDS="1000 5000"
WAITS = 5, 20, 60, 90, 300, 900
TIMES = 5, 60, 300, 600
AWAY = 5, 40, 300, 1500


def random_steps(rnd, homes, lamps):
    """Steps that bring each of their devices back: A = away, B = back, T = away for a time, L = a light setting."""
    sequences = []
    for d in rnd.sample(sorted(homes), rnd.randint(1, min(3, len(homes)))):
        away, back = ("off", "on") if homes[d] else ("on", "off")
        patterns = ["AB", "AB", "AAB", "T", "T", "B", "ABAB", "BAB", "TB", "AT", "TT"] + (["LB", "ALB", "LLB", "LT"] if d in lamps else [])
        sequences.append([{"A": (away, d), "B": (back, d), "T": (f"{away}_for", d, rnd.choice(TIMES)),
                           "L": ("set_brightness", d, rnd.choice((20, 60, 100)))}[c] for c in rnd.choice(patterns)])
    steps = [("wait", rnd.choice(WAITS))] if rnd.random() < .15 else []
    while any(sequences):
        steps.append(rnd.choice([s for s in sequences if s]).pop(0))
        if rnd.random() < .45 and any(sequences):
            steps.append(("wait", rnd.choice(WAITS)))
    return steps


def random_event(rnd, home, homes, steps):
    d, rule = rnd.choice(sorted(homes)), rnd.choice(sorted(steps))
    device, hub = home.devices.all[d], home.devices.all[d].ip

    def for_a_time(begin, end, seconds):
        def do():
            begin()
            home.later(seconds, end)
        return do

    return rnd.choice([
        for_a_time(lambda: setattr(device, "reachable", False), lambda: setattr(device, "reachable", True), rnd.choice(AWAY)),
        for_a_time(lambda: home.devices.hubs_down.add(hub), lambda: home.devices.hubs_down.discard(hub), rnd.choice(AWAY)),
        for_a_time(lambda: setattr(home.db, "down", True), lambda: setattr(home.db, "down", False), rnd.choice((1, 8, 45, 200))),
        for_a_time(lambda: home.enable(rule, False), lambda: home.enable(rule), rnd.choice((20, 200, 9999))),
        lambda: device.faults.append(rnd.choice(("unconfirmed", "lost"))),
        lambda: device.faults.append(rnd.choice((6, 15, 40, 100))),
        lambda: home.save_steps(rule, *steps[rule]),
        lambda: home.restart(rnd.choice((2, 10, 120))),
        lambda: home.by_hand(d, homes[d]),
        lambda: home.timer(d, "off_for" if homes[d] else "on_for", rnd.choice((1, 5))),
        lambda: device.turn(homes[d]),
    ])


@pytest.mark.parametrize("seed", SEEDS)
def test_everything_returns_to_where_it_belongs(monkeypatch, seed):
    rnd = random.Random(seed)
    home = Home(monkeypatch, seed, poll=rnd.choice((60, 600)))
    homes, lamps, hubs = {}, set(), [home.hub(), home.hub()]
    for d in [f"device {i}" for i in range(rnd.randint(1, 4))]:
        lamp = rnd.random() < .4
        homes[d] = int(not lamp and rnd.random() < .25)
        home.device(d, homes[d], lamp=lamp, hub=rnd.choice(hubs))
        if lamp:
            lamps.add(d)
    steps, events = {}, []
    for rule in ("one", "two", "three")[:rnd.randint(1, 3)]:
        steps[rule] = random_steps(rnd, homes, lamps)
        home.rule(rule, *steps[rule], cooldown_minutes=rnd.choice((0, 0, 1, 10, 60)), priority=rnd.choice((0, 0, 1, 5)))
        minute = rnd.uniform(0, .5)
        for _ in range(rnd.randint(1, 3)):
            for temperature, pauses in ((15, (.5, 2, 12, 25)), (25, (.5, 7, 25))):
                events.append((minute, lambda rule=rule, temperature=temperature: home.room(rule, temperature)))
                minute += rnd.choice(pauses)
    if len(homes) > 1 and rnd.random() < .3:
        source, target = rnd.sample(sorted(homes), 2)
        home.depends(source, rnd.randint(0, 1), target, homes[target])
    span = rnd.choice((15, 40, 90))
    events += [(rnd.uniform(0, span), random_event(rnd, home, homes, steps)) for _ in range(rnd.randint(0, 6))]
    calm = max(minute for minute, _ in events) + .1

    def all_well():
        for d in home.devices.all.values():
            d.reachable = True
            d.faults.clear()
        for rule in steps:
            home.room(rule, 25)
        home.devices.hubs_down.clear()
        home.db.down = False

    def settled():
        return clock.now > calm * 60 + 2400 and not rules.running_chains() and not home.timers()

    home.run(calm / 60 + 30, *events, (calm, all_well), until=settled)
    assert {d: home.devices.all[d].state for d in homes} == homes
    assert {r["device_id"]: r["state"] for r in home.db.run("SELECT * FROM app_devices WHERE device_id LIKE 'device %'")} == homes
    assert home.timers() == []
