"""The automation as a whole: rules, timers and the scheduler on a virtual clock (engine_sim.py)."""

import os
import random

import pytest
from engine_sim import Home, clock

from tapo import rules, scheduler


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


def test_a_rule_that_is_only_due_does_not_keep_the_pump_on(home):
    """"Exercise" is due every hour, but while the pump runs anyway it has nothing to do."""
    home.device("pump")
    home.device("room", None, temperature=15.0)
    home.rule("cold", ("on", "pump"), when=("room", "temperature", "lt", 20))
    home.rule("warm", ("off", "pump"), when=("room", "temperature", "gte", 20))
    home.rule("exercise", ("on_for", "pump", 300), cooldown_minutes=60)
    home.run(2.9, (55, lambda: setattr(home.devices.all["room"], "temperature", 25.0)))
    assert home.history("pump") == "on 0, off 65, on 120, off 125"


def test_a_pause_of_the_heating_does_not_end_it(home):
    home.device("heating")
    home.device("room", None, temperature=25.0)
    home.rule("rest", ("off_for", "heating", 600), cooldown_minutes=60, priority=5)
    home.rule("cold", ("on", "heating"), when=("room", "temperature", "lt", 20))
    home.run(2.6, (25, lambda: setattr(home.devices.all["room"], "temperature", 15.0)))
    assert home.history("heating") == "on 40, off 90, on 100, off 150"


@pytest.mark.parametrize("priority,ends", [(5, 10), (0, 6)])
def test_a_window_that_has_begun_goes_on_against_weaker_rules(monkeypatch, priority, ends):
    home = Home(monkeypatch, poll=60)
    home.device("lamp")
    home.rule("motion", ("on_for", "lamp", 300), priority=priority)
    home.rule("night", ("off", "lamp"))
    home.room("motion", 25)
    home.run(0.5, (4.5, lambda: home.room("motion", 15)), (5.5, lambda: home.room("motion", 25)))
    assert home.history("lamp") == f"on 5, off {ends}"


@pytest.mark.parametrize("seconds,later", [(300, "on 0"), (900, "on 0")])
@pytest.mark.parametrize("priority", [0, 5])
def test_the_end_of_a_window_is_nobodys_wish(home, seconds, later, priority):
    """The evening rule finds the lamp on already. It stays on when the time of the motion rule is over."""
    home.device("lamp")
    home.device("sun", None, temperature=25.0)
    home.rule("motion", ("on_for", "lamp", 900), cooldown_minutes=60, priority=priority)
    home.rule("chain", ("on", "lamp"), ("wait", seconds), ("off", "lamp"), cooldown_minutes=60, priority=priority)
    home.rule("evening", ("on", "lamp"), when=("sun", "temperature", "lt", 20))
    home.run(0.9, (4, lambda: home.room("motion", 25)), (4, lambda: home.room("chain", 25)),
             (8, lambda: setattr(home.devices.all["sun"], "temperature", 15.0)))
    assert home.history("lamp") == later and home.timers() == []


@pytest.mark.parametrize("spelling", ["timer", "for", "chain"])
@pytest.mark.parametrize("pause", [0, 240])
def test_nor_does_the_end_of_a_timer_or_a_rule_count_against_a_rule_that_only_pauses(home, spelling, pause):
    home.device("lamp", lamp=True)
    home.rule("evening", ("on", "lamp"), cooldown_minutes=pause)
    if spelling == "timer":
        events = [(5, lambda: home.timer("lamp", "on_for", 30))]
    else:
        home.rule("motion", *STAYS_ON[spelling](1800), cooldown_minutes=60)
        events = [(4, lambda: home.room("motion", 25))]
    home.run(5, *events)
    assert home.history("lamp") == "on 0" and home.timers() == []


@pytest.mark.parametrize("spelling", ["timer", "for", "chain"])
@pytest.mark.parametrize("button", [False, True])
def test_the_end_of_a_window_waits_until_a_dependency_allows_it(home, spelling, button):
    """The pump has to run while the heating is on. Somebody presses the button of its relay meanwhile."""
    for name in ("pump", "heating"):
        home.device(name)
    home.depends("heating", 1, "pump", 1)
    events = [(6, lambda: home.by_hand("heating", 1)), (60, lambda: home.by_hand("heating", 0))]
    if spelling == "timer":
        events.append((0, lambda: home.timer("pump", "on_for", 10)))
    else:
        home.rule("circulation", *[(kind, *["pump" if d == "lamp" else d for d in rest]) for kind, *rest in STAYS_ON[spelling](600)], cooldown_minutes=600)
        events.append((4, lambda: home.room("circulation", 25)))
    home.run(3, *events, *([(35, lambda: home.devices.all["pump"].turn(0))] if button else ()))
    assert home.history("pump") == ("on 0, off 35, on 40, off 60" if button else "on 0, off 60") and home.timers() == []


@pytest.mark.parametrize("other", [[], [("off", "other")]])
def test_a_stronger_rule_for_some_minutes_goes_first_and_then_the_plain_one(home, other):
    """The lamp is on already: the time of the motion rule counts from now on, also when the weaker rule has several steps."""
    home.device("lamp", 1)
    home.device("other")
    home.rule("motion", ("on_for", "lamp", 1200), cooldown_minutes=120, priority=5)
    home.rule("night", ("off", "lamp"), *other)
    home.run(1.9)
    assert home.history("lamp") == "off 20"


def test_a_running_chain_counts_from_its_step_on_and_not_only_after_the_next_evaluation(home):
    for name in ("heating", "pump"):
        home.device(name)
    home.rule("hall", ("on", "heating"), ("wait", 300), ("on", "pump"), ("wait", 1200), ("off", "pump"), ("off", "heating"), cooldown_minutes=120)
    home.rule("bath", ("on", "pump"), ("wait", 360), ("off", "pump"), cooldown_minutes=120)
    home.run(0.9)
    assert home.history("pump") == home.history("heating") == "on 0, off 25"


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


SHORT, LONG = 120, 1800
STAYS_ON = {"for": lambda s: [("on_for", "lamp", s)], "chain": lambda s: [("on", "lamp"), ("wait", s), ("off", "lamp")],
            "light": lambda s: [("set_brightness", "lamp", 60), ("wait", s), ("off", "lamp")]}


@pytest.mark.parametrize("first", ["timer", *STAYS_ON])
@pytest.mark.parametrize("second", STAYS_ON)
@pytest.mark.parametrize("pause", [0, 60])
def test_a_longer_window_that_begins_during_a_shorter_one(monkeypatch, first, second, pause):
    """The door has lit the lamp for two minutes. A minute later somebody walks by: half an hour from then on."""
    home = Home(monkeypatch, poll=60)
    home.device("lamp", lamp=True)
    home.rule("motion", *STAYS_ON[second](LONG), cooldown_minutes=pause)
    home.room("motion", 25)
    events = [(5.5, lambda: home.room("motion", 15)), (6.5, lambda: home.room("motion", 25))]
    if first == "timer":
        events.append((5, lambda: home.timer("lamp", "on_for", SHORT // 60)))
    else:
        home.rule("door", *STAYS_ON[first](SHORT), cooldown_minutes=60)
        home.room("door", 25)
        events += [(4.5, lambda: home.room("door", 15)), (5.5, lambda: home.room("door", 25))]
    home.run(1, *events)
    assert home.history("lamp") == "on 5, off 36" and home.timers() == []


@pytest.mark.parametrize("state", [0, 1])
@pytest.mark.parametrize("first", ["timer", "for", "chain"])
@pytest.mark.parametrize("second", ["timer", "for", "chain"])
@pytest.mark.parametrize("minutes,expected", [(20, [0, 20, 40, 60]), (60, [0, 20])])
def test_windows_in_both_directions(monkeypatch, state, first, second, minutes, expected):
    """The heating is off for an hour, and meanwhile on for 20 minutes or for an hour. In the end it is on again, or off in the
    mirror image: as it was before."""
    home = Home(monkeypatch, poll=60)
    heating, events = home.device("heating", state), []
    away, back = ("off", "on") if state else ("on", "off")
    for owner, name, to, begin, length in ((first, "one", (away, back), 0, 60), (second, "two", (back, away), 20, minutes)):
        if owner == "timer":
            events.append((begin, lambda to=to, length=length: home.timer("heating", f"{to[0]}_for", length)))
        else:
            home.rule(name, *([(f"{to[0]}_for", "heating", length * 60)] if owner == "for" else
                              [(to[0], "heating"), ("wait", length * 60), (to[1], "heating")]), cooldown_minutes=600, priority=int(name == "two"))
            home.room(name, 25)
            events += [(begin, lambda name=name: home.room(name, 15)), (begin + 3, lambda name=name: home.room(name, 25))]
    home.run(3, *events)
    assert [round(t / 60) for t, _ in heating.changes] == expected and home.timers() == []


@pytest.mark.parametrize("pause", [0, 10])
def test_also_when_the_second_one_goes_on_for_longer(monkeypatch, pause):
    """The heating is off while the window is open. Then it freezes for three quarters of an hour, and somebody switches the fan off."""
    home = Home(monkeypatch, poll=60)
    home.device("heating", 1)
    home.device("fan")
    home.rule("airing", ("off_for", "heating", 600), cooldown_minutes=60)
    home.rule("frost", ("on_for", "heating", 900), ("on_for", "fan", 900), priority=5, cooldown_minutes=pause)
    home.room("frost", 25)
    home.run(2, (3, lambda: home.room("airing", 25)), (4.5, lambda: home.room("frost", 15)), (20, lambda: home.by_hand("fan", 0)),
             (45, lambda: home.room("frost", 25)))
    assert home.history("heating") == "off 0, on 5" and home.timers() == []


@pytest.mark.parametrize("state", [0, 1])
def test_and_when_both_end_in_the_same_second(home, state):
    """Waits are multiples of the poll interval: the heating must not go off for a moment just when it should be on for good."""
    home.device("heating", state)
    away, back = ("off", "on") if state else ("on", "off")
    home.rule("one", (away, "heating"), ("wait", 3600), (back, "heating"), cooldown_minutes=600)
    home.rule("two", (back, "heating"), ("wait", 2400), (away, "heating"), cooldown_minutes=600, priority=1)
    home.room("two", 25)
    home.run(2, (15, lambda: home.room("two", 15)))
    assert home.history("heating") == f"{away} 0, {back} 20" and home.timers() == []


@pytest.mark.parametrize("seed", range(4))
def test_nor_does_a_device_change_where_it_belongs_when_several_begin_as_another_one_ends(monkeypatch, seed):
    """The fan runs for a minute. In the second in which it stops, three rules want it to be off for a time: it was off before."""
    home = Home(monkeypatch, seed, poll=60)
    home.device("fan")
    home.rule("air", ("on", "fan"), ("wait", 60), ("off", "fan"), cooldown_minutes=600, priority=1)
    for rule, seconds, pause, priority in (("quiet", 120, 600, 5), ("night", 600, 90, 0), ("saving", 300, 5, 0)):
        home.rule(rule, ("off_for", "fan", seconds), cooldown_minutes=pause, priority=priority)
        home.room(rule, 25)
    home.run(1, *[(minute, lambda rule=rule, t=t: home.room(rule, t)) for minute, t in ((0.5, 15), (20, 25)) for rule in ("quiet", "night", "saving")])
    assert home.history("fan") == "on 0, off 1" and home.timers() == []


@pytest.mark.parametrize("pause", [0, 60])
def test_what_is_on_for_good_does_not_go_off_because_two_rules_want_something_for_a_time(monkeypatch, pause):
    home = Home(monkeypatch, poll=60)
    home.device("heating", 1)
    home.rule("frost", ("on_for", "heating", 3600), cooldown_minutes=pause and 600, priority=5)
    home.rule("window", ("off_for", "heating", 600), cooldown_minutes=pause)
    home.run(5, (30, lambda: home.room("window", 25)), (30, lambda: home.room("frost", 25)))
    assert home.history("heating") == "" and home.timers() == []


@pytest.mark.parametrize("pause", [0, 60])
@pytest.mark.parametrize("steps", [["one"], ["one", "two"], ["two", "one"], ["light", "one", "two"], ["one", "light", "two"]])
def test_a_lamp_that_is_on_for_good_is_left_alone_by_on_for(home, pause, steps):
    """Motion lights two lamps for a quarter of an hour. One of them was switched on by hand before."""
    one = home.device("one", lamp=True)
    home.device("two")
    home.rule("motion", *[("set_brightness", "one", 60) if s == "light" else ("on_for", s, 900) for s in steps], cooldown_minutes=pause)
    home.room("motion", 25)
    home.run(2, (2, lambda: home.by_hand("one", 1)), (15, lambda: home.room("motion", 15)), (25, lambda: home.room("motion", 25)))
    assert home.history("one") == "on 2" and home.history("two") == ("on 20, off 35" if "two" in steps else "")
    assert one.brightness == (60 if "light" in steps else 50) and home.timers() == []


def test_nor_by_two_rules_that_begin_in_the_same_second(home):
    lamp = home.device("lamp", 1, lamp=True)
    home.device("fan")
    home.rule("light", ("set_brightness", "lamp", 40), ("on_for", "lamp", 300), cooldown_minutes=60)
    home.rule("hall", ("on_for", "lamp", 600), ("on_for", "fan", 600), cooldown_minutes=60)
    home.run(0.9)
    assert home.history("lamp") == "" and lamp.brightness == 40 and home.history("fan") == "on 0, off 10"


@pytest.mark.parametrize("first", [0, 1])
def test_a_light_setting_after_on_for_does_not_hold_the_lamp(monkeypatch, first):
    """The fan of the rule runs for an hour. The lamp has long been off when somebody opens the door."""
    home = Home(monkeypatch, poll=60)
    home.device("lamp", lamp=True)
    home.device("fan")
    light = [("on_for", "lamp", 300), ("set_brightness", "lamp", 60)]
    home.rule("bath", light[first], light[1 - first], ("on", "fan"), ("wait", 3600), ("off", "fan"), cooldown_minutes=120)
    home.rule("door", ("on_for", "lamp", 600), cooldown_minutes=60)
    home.room("door", 25)
    home.run(1.9, (0.5, lambda: home.room("bath", 25)), (9.5, lambda: home.room("door", 15)), (11.5, lambda: home.room("door", 25)))
    assert home.history("lamp") == "on 0, off 5, on 10, off 20"


@pytest.mark.parametrize("kind", STAYS_ON)
def test_two_that_end_in_the_same_second_do_not_leave_it_to_each_other(home, kind):
    home.device("lamp", lamp=True)
    for name in ("one", "two"):
        home.rule(name, *STAYS_ON[kind](900), cooldown_minutes=60)
    home.run(0.9)
    assert home.history("lamp") == "on 0, off 15" and home.timers() == []


@pytest.mark.parametrize("kind", STAYS_ON)
def test_one_that_begins_in_the_second_in_which_the_other_ends(home, kind):
    """Waits and polls of ten minutes: the evaluation finds the lamp on while it is being switched off."""
    home.device("lamp", lamp=True)
    home.rule("one", ("on", "lamp"), ("wait", 600), ("off", "lamp"), cooldown_minutes=60)
    home.rule("two", *STAYS_ON[kind](900), cooldown_minutes=60)
    home.room("two", 25)
    home.run(0.9, (5, lambda: home.room("two", 15)))
    assert home.devices.all["lamp"].changes[-1][0] // 60 == 25 and home.devices.all["lamp"].state == 0


@pytest.mark.parametrize("state,action", [(0, "on"), (1, "off")])
@pytest.mark.parametrize("steps", [1, 3])
def test_a_plain_timer_counts_although_a_rule_was_a_few_seconds_faster(home, state, action, steps):
    """The timer for the evening is planned for 8:20:01, motion was evaluated at 8:20:03 and the timers look again at 8:20:10."""
    home.device("lamp", state)
    back = "on" if state else "off"
    home.rule("motion", *[(f"{action}_for", "lamp", 600)] if steps == 1 else [(action, "lamp"), ("wait", 600), (back, "lamp")], cooldown_minutes=60)
    home.room("motion", 25)
    home.run(2, (15, lambda: home.room("motion", 15)), (18, lambda: home.timer("lamp", action, run_at="2026-12-24 08:20:01")),
             (22, lambda: home.room("motion", 25)))
    assert home.history("lamp") == f"{action} 20" and home.timers() == []


@pytest.mark.parametrize("action,expected", [("on_for", "on 0, off 10, on 10, off 55"), ("on", "on 0, off 10, on 10")])
def test_a_timer_does_not_give_way_to_the_end_of_a_window(home, action, expected):
    """Planned for the same minute: the chain ends in the seconds between the planned time and the next look of the timers."""
    home.device("lamp")
    home.rule("bell", ("on", "lamp"), ("wait", 600), ("off", "lamp"), cooldown_minutes=60)
    home.run(0.99, (10.05, lambda: home.timer("lamp", action, 45, run_at="2026-12-24 08:10:01")))
    assert home.history("lamp") == expected


def test_a_timer_for_some_minutes_that_comes_just_after_a_rule(home):
    home.device("lamp")
    home.rule("bell", ("on_for", "lamp", 60), cooldown_minutes=60)
    home.run(0.9, (0.05, lambda: home.timer("lamp", "on_for", 45, run_at="2026-12-24 08:00:02")))
    assert home.history("lamp") == "on 0, off 45"


def test_a_window_that_was_ended_by_hand_does_not_prolong_the_next_one(home):
    home.device("heater")
    home.run(5, (0, lambda: home.timer("heater", "on_for", 240)), (30, lambda: home.by_hand("heater", 0)),
             (60, lambda: home.timer("heater", "on_for", 10)))
    assert home.history("heater") == "on 0, off 30, on 60, off 70"


def test_nor_when_it_was_one_for_several_devices(home):
    for name in ("heater", "fan"):
        home.device(name)
    home.run(5, (0, lambda: home.timer(["heater", "fan"], "on_for", 240)), (30, lambda: home.by_hand("heater", 0)),
             (60, lambda: home.timer("heater", "on_for", 10)))
    assert home.history("heater") == "on 0, off 30, on 60, off 70" and home.history("fan") == "on 0, off 240"


@pytest.mark.parametrize("minute,what,ends", [(65, lambda h: h.restart(), 71), (65, lambda h: h.enable("bath", False), 65)])
def test_nor_a_chain_that_does_not_get_to_its_end(home, minute, what, ends):
    home.device("heater")
    home.rule("bath", ("on", "heater"), ("wait", 600), ("off", "heater"), cooldown_minutes=600)
    home.room("bath", 25)
    home.run(5, (0, lambda: home.timer("heater", "on_for", 240)), (30, lambda: home.by_hand("heater", 0)),
             (55, lambda: home.room("bath", 15)), (minute, lambda: what(home)))
    assert home.history("heater") == f"on 0, off 30, on 60, off {ends}"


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


@pytest.mark.parametrize("pause", [0, 60])
@pytest.mark.parametrize("before,after", [([("set_brightness", "lamp", 60)], []), ([], [("set_brightness", "lamp", 60)]),
                                          ([("set_brightness", "lamp", 100)], [("set_brightness", "lamp", 60)]), ([("on", "lamp")], [("set_brightness", "lamp", 60)]),
                                          ([("set_brightness", "lamp", 100), ("wait", 120)], [("wait", 120), ("set_brightness", "lamp", 60)])])
def test_light_settings_and_on_for_in_one_rule(home, before, after, pause):
    lamp = home.device("lamp", lamp=True)
    home.rule("motion", *before, ("on_for", "lamp", 300), *after, cooldown_minutes=pause)
    home.run(0.9, (4, lambda: home.room("motion", 25)))
    assert home.history("lamp") == f"on 0, off {7 if len(before) > 1 else 5}" and lamp.brightness == 60 and home.timers() == []


@pytest.mark.parametrize("wait,what,expected", [
    (480, None, "on 0, off 10"), (480, lambda h: h.by_hand("lamp", 0), "on 0, off 6"), (480, lambda h: h.timer("lamp", "off"), "on 0, off 6"),
    (900, None, "on 0, off 10"), (900, lambda h: h.timer("lamp", "on_for", 30), "on 0, off 36"),
])
def test_a_light_setting_after_on_for_never_switches_the_lamp_on(home, wait, what, expected):
    """The light on the stairs warns two minutes before it goes off. Somebody has switched it off earlier."""
    lamp = home.device("lamp", lamp=True)
    home.rule("stairs", ("on_for", "lamp", 600), ("wait", wait), ("set_brightness", "lamp", 20), cooldown_minutes=60)
    home.run(0.9, *([(6, lambda: what(home))] if what else ()))
    assert home.history("lamp") == expected and home.timers() == []
    assert lamp.brightness == (20 if (wait, what) == (480, None) or expected.endswith("36") else 50)


@pytest.mark.parametrize("wait", [605, 605.5, 606, 606.5, 607])
def test_nor_when_its_time_ends_in_the_same_second(home, wait):
    """The warning comes too late: the lamp is just being switched off while its light is set."""
    home.device("lamp", lamp=True)
    home.rule("stairs", ("on_for", "lamp", 600), ("wait", wait), ("set_brightness", "lamp", 20), cooldown_minutes=60)
    home.run(0.9)
    assert home.history("lamp") == "on 0, off 10" and home.timers() == []


def test_the_light_is_set_when_the_lamp_is_back(home):
    lamp = home.device("lamp", 1, lamp=True)
    home.rule("film", ("off_for", "lamp", 300), ("wait", 600), ("set_brightness", "lamp", 20), cooldown_minutes=60)
    home.run(0.9)
    assert home.history("lamp") == "off 0, on 5" and lamp.brightness == 20


@pytest.mark.parametrize("light", [False, True])
def test_a_rule_does_not_drop_the_end_of_a_time_that_a_dependency_prolongs(home, light):
    """The lamp was on for half an hour, but the TV still needs it. Motion for ten minutes meanwhile changes nothing."""
    home.device("lamp", lamp=True)
    home.device("tv")
    home.depends("tv", 1, "lamp", 1)
    home.rule("motion", *[("set_brightness", "lamp", 60)] if light else [], ("on_for", "lamp", 600), cooldown_minutes=60)
    home.room("motion", 25)
    home.run(2, (0, lambda: home.timer("lamp", "on_for", 30)), (20, lambda: home.by_hand("tv", 1)), (55, lambda: home.room("motion", 15)),
             (65, lambda: home.room("motion", 25)), (90, lambda: home.by_hand("tv", 0)))
    assert home.history("lamp") == "on 0, off 90" and home.timers() == []


def test_the_first_hours_after_an_update(home):
    """The end of an hour was stored by the previous version: it does not know the state before."""
    home.device("lamp", lamp=True)
    home.rule("door", ("on_for", "lamp", 3600), cooldown_minutes=120)
    home.rule("motion", ("set_brightness", "lamp", 60), ("on_for", "lamp", 600), cooldown_minutes=60)
    home.room("motion", 25)
    home.run(2, (5, lambda: home.room("door", 25)), (10, lambda: home.db.run("UPDATE app_scheduled_tasks SET base_state = NULL")),
             (15, lambda: home.room("motion", 15)), (25, lambda: home.room("motion", 25)))
    assert home.history("lamp") == "on 0, off 60" and home.timers() == []


@pytest.mark.parametrize("fault", ["lost", "unconfirmed"])
def test_a_step_that_did_not_arrive_does_not_end_the_time_of_others(monkeypatch, fault):
    """The heater is on for half an hour. A rule says "off" just for a moment, and the command gets lost."""
    home = Home(monkeypatch, poll=60)
    heater = home.device("heater")
    home.device("fan", 1)
    home.rule("leave", ("off", "heater"), ("off", "fan"))
    home.room("leave", 25)
    home.run(1, (0, lambda: home.timer("heater", "on_for", 30)), (10.5, lambda: home.room("leave", 15)), (10.7, lambda: heater.faults.append(fault)),
             (11.5, lambda: home.room("leave", 25)))
    assert home.history("heater") == ("on 0, off 30" if fault == "lost" else "on 0, off 11") and home.timers() == []


def test_a_timer_that_was_not_confirmed_has_begun_all_the_same(monkeypatch):
    """The fan runs, but the hub did not confirm it. Until the timer tries again, a rule finds it on and wants it off for a while."""
    home = Home(monkeypatch, poll=60)
    home.device("fan").faults = ["unconfirmed"]
    home.rule("quiet", ("off_for", "fan", 600))
    home.run(1, (9.7, lambda: home.timer("fan", "on_for", 5)), (20, lambda: home.room("quiet", 25)))
    assert home.history("fan") == "on 10, off 10" and home.timers() == []


def test_off_is_sent_although_an_on_was_not_confirmed(home):
    """The app believes that the heater is off, but its switch-off is stored."""
    heater = home.device("heater")
    home.device("fan", 1)
    heater.faults = ["unconfirmed"]
    home.rule("frost", ("on_for", "heater", 1800), cooldown_minutes=60)
    home.rule("leave", ("off", "fan"), ("wait", 120), ("off", "heater"), cooldown_minutes=60, priority=1)
    home.run(0.9)
    assert home.history("heater") == "on 0, off 2" and home.timers() == []


@pytest.mark.parametrize("window", ["timer", "same rule", "other rule"])
def test_the_end_of_an_effect_says_nothing_about_the_time_of_the_lamp(home, window):
    """A party light for ten minutes. That the lamp shines white again afterwards must not keep it on."""
    lamp = home.device("lamp", lamp=True)
    steps = [("set_effect", "lamp", "Aurora"), ("on_for", "lamp", 1200), ("wait", 600), ("set_effect", "lamp", "Off")]
    home.rule("party", *(steps if window == "same rule" else [steps[0], *steps[2:]] if window == "other rule" else steps[2:]), cooldown_minutes=60)
    if window == "timer":
        home.timer("lamp", "on_for", 20)
        lamp.effect = "Aurora"
    elif window == "other rule":
        home.rule("motion", ("on_for", "lamp", 1200), cooldown_minutes=60)
        home.room("motion", 25)
        home.devices.all["room of party"].temperature = 25.0
    home.run(0.9, *([(4, lambda: home.room("motion", 15)), (12, lambda: home.room("party", 15))] if window == "other rule" else ()))
    assert lamp.effect == "Off"
    assert home.history("lamp") == ("on 0, off 20" if window != "other rule" else "on 10") and home.timers() == []


# ---------------------------------------------------------------- somebody decides otherwise

@pytest.mark.parametrize("spelling", STAYS_ON)
def test_a_timer_that_says_on_counts_more_than_the_end_of_a_window_that_was_running(home, spelling):
    """Somebody walks by at five to six, at six the lamp is switched on for the evening."""
    home.device("lamp", lamp=True)
    home.rule("motion", *STAYS_ON[spelling](600), cooldown_minutes=60)
    home.run(0.9, (5, lambda: home.timer("lamp", "on")))
    assert home.history("lamp") == "on 0" and home.timers() == []


@pytest.mark.parametrize("evening", [[("on", "lamp")], [("on", "lamp"), ("on", "other")], [("set_brightness", "lamp", 60), ("on", "other")]])
@pytest.mark.parametrize("window", ["timer", *STAYS_ON])
def test_so_does_a_rule_that_says_on(home, evening, window):
    home.device("lamp", lamp=True)
    home.device("other")
    if window == "timer":
        home.timer("lamp", "on_for", 15)
    else:
        home.rule("motion", *STAYS_ON[window](900), cooldown_minutes=60)
    home.device("sun", None, temperature=25.0)
    home.rule("evening", *evening, when=("sun", "temperature", "lt", 20), cooldown_minutes=0)
    home.run(0.9, (8, lambda: setattr(home.devices.all["sun"], "temperature", 15.0)))
    assert home.history("lamp") == "on 0" and home.timers() == []


@pytest.mark.parametrize("lamps", [["lamp"], ["lamp", "other"]])
@pytest.mark.parametrize("window", ["timer", *STAYS_ON])
def test_so_does_a_button_that_toggles(monkeypatch, lamps, window):
    """Motion has lit the lamp. Whoever presses the button of the door twice has switched it off, and on again."""
    home = Home(monkeypatch, poll=60)
    home.device("lamp", lamp=True)
    home.device("other")
    if window == "timer":
        home.timer("lamp", "on_for", 15)
    else:
        home.rule("motion", *STAYS_ON[window](900), cooldown_minutes=60)
    home.rule("button", *[("toggle", name) for name in lamps], priority=1)
    home.room("button", 25)
    home.run(0.9, *[(minute, lambda t=t: home.room("button", t)) for minute, t in ((4.5, 15), (5.5, 25), (7.5, 15), (8.5, 25))])
    assert home.history("lamp") == "on 0, off 5, on 8" and home.timers() == []


@pytest.mark.parametrize("spelling", STAYS_ON)
def test_an_automatic_switch_off_can_be_cancelled(home, spelling):
    home.device("lamp", lamp=True)
    home.rule("motion", *STAYS_ON[spelling](900), cooldown_minutes=60)
    home.run(0.9, (5, lambda: home.cancel_timer("lamp", "off")))
    assert home.history("lamp") == "on 0"


@pytest.mark.parametrize("cancelled,expected", [("off", "on 0, off 10, on 40"), ("on", "on 0, off 10"), (None, "on 0, off 10, on 40, off 60")])
def test_what_the_timers_page_shows_after_that_is_what_happens(home, cancelled, expected):
    """On for an hour, and meanwhile off for half an hour. The page lists "on at 8:40" and "off at 9:00", and one of them is cancelled."""
    home.device("heater")
    home.run(2, (0, lambda: home.timer("heater", "on_for", 60)), (10, lambda: home.timer("heater", "off_for", 30)),
             *([(20, lambda: home.cancel_timer("heater", cancelled))] if cancelled else ()))
    assert home.history("heater") == expected and home.timers() == []


@pytest.mark.parametrize("spelling", STAYS_ON)
@pytest.mark.parametrize("minutes", [3, 30])
def test_or_moved(home, spelling, minutes):
    home.device("lamp", lamp=True)
    home.rule("motion", *STAYS_ON[spelling](900), cooldown_minutes=60)
    home.run(0.9, (5, lambda: home.move_timer("lamp", "off", minutes)))
    assert home.history("lamp") == f"on 0, off {5 + minutes}"


@pytest.mark.parametrize("state", [0, 1])
def test_a_window_that_was_ended_by_hand_does_not_come_back(home, state):
    """The heating is off for four hours. Somebody comes home and switches it on, and off again when leaving."""
    heating = home.device("heating", state)
    home.run(5, (0, lambda: home.timer("heating", "off_for" if state else "on_for", 240)), (30, lambda: home.by_hand("heating", state)),
             (90, lambda: home.by_hand("heating", 1 - state)))
    assert [round(t / 60) for t, _ in heating.changes] == [0, 30, 90] and home.timers() == []


@pytest.mark.parametrize("spelling", STAYS_ON)
def test_nor_does_it_hold_the_device_for_others(home, spelling):
    home.device("lamp", lamp=True)
    home.rule("one", *STAYS_ON[spelling](1800), cooldown_minutes=60, priority=5)
    home.rule("two", ("on_for", "lamp", 120), cooldown_minutes=60)
    home.room("two", 25)
    home.run(0.9, (3, lambda: home.by_hand("lamp", 0)), (15, lambda: home.room("two", 15)))
    assert home.history("lamp") == "on 0, off 3, on 20, off 22"


@pytest.mark.parametrize("second", [3.1, 3.4, 4, 5, 6])
def test_a_person_and_a_rule_in_the_same_second(home, second):
    """Whoever comes home presses "on" just when the motion rule begins: the lamp stays on."""
    home.device("lamp").faults = [2]
    home.rule("motion", ("on_for", "lamp", 600), cooldown_minutes=60)
    home.run(0.9, (second / 60, lambda: home.by_hand("lamp", 1)))
    assert home.history("lamp") == "on 0" and home.timers() == []


@pytest.mark.parametrize("spelling", ["for", "chain"])
@pytest.mark.parametrize("on,off", [(3.1, 3.5), (3.1, 4), (3.5, 4), (4, 5)])
def test_on_and_off_again_while_the_command_of_a_rule_is_on_its_way(home, spelling, on, off):
    """The hub is busy. Whatever arrives last: the lamp must not stay on without an end."""
    hub = home.hub()
    home.device("slow", hub=hub).faults = [3]
    home.device("lamp", lamp=True, hub=hub)
    home.rule("one", ("on_for", "slow", 60), cooldown_minutes=60, priority=1)
    home.rule("motion", *STAYS_ON[spelling](600), cooldown_minutes=60)
    home.run(0.9, (on / 60, lambda: home.by_hand("lamp", 1)), (off / 60, lambda: home.by_hand("lamp", 0)))
    assert home.devices.all["lamp"].state == 0 and home.timers() == []


def test_a_timer_for_some_minutes_ends_although_the_lamp_was_switched_on_during_the_time_of_a_rule(home):
    """The lamp is on for good since somebody has pressed "on" in the second of the motion rule, whose end is still stored."""
    home.device("lamp").faults = [2]
    home.rule("motion", ("on_for", "lamp", 3000), cooldown_minutes=60)
    home.run(0.9, (4 / 60, lambda: home.by_hand("lamp", 1)), (10, lambda: home.timer("lamp", "on_for", 5)))
    assert home.history("lamp") == "on 0, off 15" and home.timers() == []


@pytest.mark.parametrize("window", ["timer", "for", "chain"])
def test_nor_does_a_light_setting_after_on_for_give_it_one(home, window):
    """The lamp was on for good before. The rule for the bath still waits for its fan when the night begins."""
    home.device("lamp", 1, lamp=True)
    home.device("fan")
    home.rule("bath", ("on_for", "lamp", 600), ("set_brightness", "lamp", 80), ("on", "fan"), ("wait", 7200), ("off", "fan"), cooldown_minutes=180)
    home.rule("night", ("off", "lamp"))
    home.room("night", 25)
    if window == "timer":
        home.timer("lamp", "off_for", 5)
    home.run(1.5, (5, lambda: home.room("bath", 25)), (25, lambda: home.room("night", 15)))
    assert home.history("lamp") == ("off 0, on 5, off 30" if window == "timer" else "off 30")


@pytest.mark.parametrize("window", ["timer", "for", "chain"])
def test_a_chain_has_no_part_any_more_in_what_somebody_has_switched(home, window):
    """The bath rule has left the lamp on and still waits for its fan. Somebody has switched the lamp off since."""
    for name in ("lamp", "fan"):
        home.device(name)
    home.rule("bath", ("on", "lamp"), ("on", "fan"), ("wait", 7200), ("off", "fan"), cooldown_minutes=180)
    events = [(5, lambda: home.room("bath", 25)), (20, lambda: home.by_hand("lamp", 0))]
    if window == "timer":
        events.append((40, lambda: home.timer("lamp", "on_for", 5)))
    else:
        home.rule("door", *STAYS_ON[window](300), cooldown_minutes=60)
        home.room("door", 25)
        events += [(35, lambda: home.room("door", 15)), (45, lambda: home.room("door", 25))]
    home.run(5, *events)
    assert home.history("lamp") == "on 0, off 20, on 40, off 45" and home.history("fan") == "on 0, off 120"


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


@pytest.mark.parametrize("true", [False, True])
def test_a_weaker_rule_does_not_end_the_time_of_a_chain_after_a_restart(home, true):
    home.device("pump")
    home.rule("bath", ("on", "pump"), ("wait", 3600), ("off", "pump"), cooldown_minutes=300, priority=5)
    home.rule("saving", ("off", "pump"))
    home.run(2, (5, lambda: home.room("bath", 15 if true else 25)), (10, lambda: home.restart()))
    assert home.history("pump") == "on 0, off 61"


@pytest.mark.parametrize("state", [0, 1])
@pytest.mark.parametrize("steps,expected", [
    (["on", 600, "off", 600, "on"], ["on 0, off 10, on 20", "off 10, on 20"]),
    (["off", 600, "on", 600, "off"], ["on 10, off 20", "off 0, on 10, off 20"]),
    (["on", 600, "off", 600, "on", 600, "off"], ["on 0, off 10, on 20, off 30", "off 10, on 20, off 30"]),
])
def test_every_step_of_a_sequence_is_carried_out(home, state, steps, expected):
    home.device("router", state)
    home.rule("sequence", *[("wait", s) if isinstance(s, int) else (s, "router") for s in steps], cooldown_minutes=600)
    home.run(1)
    assert home.history("router") == expected[state] and home.timers() == []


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


@pytest.mark.parametrize("what,ends", [(None, 10), (lambda h: h.restart(), 11), (lambda h: h.enable("bell", False), 5)])
def test_so_is_a_lamp_that_was_toggled(home, what, ends):
    home.device("lamp")
    home.rule("bell", ("toggle", "lamp"), ("wait", 600), ("off", "lamp"), cooldown_minutes=600)
    home.room("bell", 25)
    home.run(2, (5, lambda: home.room("bell", 15)), *([(15, lambda: what(home))] if what else ()))
    assert home.history("lamp") == f"on 10, off {10 + ends}" and home.timers() == []


def test_a_rule_with_a_toggle_keeps_its_time_against_weaker_ones(monkeypatch):
    home = Home(monkeypatch, poll=60)
    home.device("lamp")
    home.device("horn")
    home.rule("bell", ("toggle", "lamp"), ("on_for", "horn", 300), priority=1)
    home.rule("quiet", ("off", "horn"))
    home.room("bell", 25)
    home.run(0.5, (4.5, lambda: home.room("bell", 15)))
    assert home.history("horn") == "on 5, off 10"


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


@pytest.mark.parametrize("order", [("lamp", "pump", "heating"), ("lamp", "heating", "pump")])
def test_so_is_what_a_dependency_did_not_allow_because_of_it(home, order):
    for name in order:
        home.device(name)
    pump = home.devices.all["pump"]
    pump.reachable = False
    home.depends("pump", 0, "heating", 0)
    home.rule("cold", *[("on", name) for name in order], cooldown_minutes=60)
    home.run(0.9, (0.6, lambda: setattr(pump, "reachable", True)))
    assert [round(home.devices.all[name].changes[0][0] / 60, 1) for name in ("lamp", "pump", "heating")] == [0.1, 0.7, 1.2] and home.timers() == []


@pytest.mark.parametrize("first,second,state", [("off", "on", 1), ("on", "off", 0)])
@pytest.mark.parametrize("seconds,away", [(20, 25.5), (60, 12.5), (300, 9.5), (300, 40.5)])
def test_a_step_that_was_not_delivered_does_not_come_when_the_next_one_is_due_as_well(home, first, second, state, seconds, away):
    """The hub is away for the whole time: when it is back, the lamp is where it belongs already."""
    lamp = home.device("lamp", state)
    home.rule("dark", (first, "lamp"), ("wait", seconds), (second, "lamp"), cooldown_minutes=600)
    home.devices.hubs_down.add(lamp.ip)
    home.run(2, (2, lambda: home.room("dark", 25)), (away, lambda: home.devices.hubs_down.clear()))
    assert home.history("lamp") == "" and home.timers() == []


@pytest.mark.parametrize("first,second,state", [("on", "off", 0), ("off", "on", 1)])
def test_a_step_that_comes_late_keeps_its_end(home, first, second, state):
    """The pump is to run for two hours. Its "on" gets lost, and another rule that wants it for a minute comes before the next try."""
    home.device("pump", state).faults = ["lost"]
    home.device("lamp")
    home.rule("bath", (first, "pump"), ("wait", 7200), (second, "pump"), cooldown_minutes=600, priority=1)
    home.rule("test", (f"{first}_for", "pump", 60), ("wait", 5), ("on", "lamp"), cooldown_minutes=600)
    home.run(3)
    assert home.history("pump") == f"{first} 0, {second} 120" and home.timers() == []


def test_a_later_step_replaces_it_also_when_that_is_left_out(monkeypatch):
    """The heating is off for half an hour because of the window. Another rule says "off", and "on" a minute later, while the hub is away."""
    home = Home(monkeypatch, poll=60)
    heating = home.device("heating", 1)
    home.rule("window", ("off_for", "heating", 1800), cooldown_minutes=600, priority=5)
    home.rule("rest", ("wait", 600), ("off", "heating"), ("wait", 60), ("on", "heating"), cooldown_minutes=600)
    home.run(2, (2, lambda: home.room("window", 25)), (5, lambda: home.room("rest", 25)), (5, lambda: home.devices.hubs_down.add(heating.ip)),
             (20, lambda: home.devices.hubs_down.clear()))
    assert home.history("heating") == "off 0, on 30" and home.timers() == []


def test_an_off_that_comes_late_does_not_wait_for_the_end_of_a_timer(home):
    """The window was opened while the heater was on for four hours, and its hub was away for a moment."""
    heater = home.device("heater")
    home.device("fan", 1)
    home.rule("window", ("off", "heater"), ("off", "fan"), cooldown_minutes=600)
    home.room("window", 25)
    home.run(5, (0, lambda: home.timer("heater", "on_for", 240)), (5, lambda: home.room("window", 15)), (9, lambda: home.devices.hubs_down.add(heater.ip)),
             (14, lambda: home.devices.hubs_down.clear()))
    assert heater.changes[-1][1] == 0 and 14 <= heater.changes[-1][0] / 60 <= 20 and home.timers() == []


@pytest.mark.parametrize("state", [0, 1])
def test_and_it_is_as_final_as_one_in_time(home, state):
    """"Off for an hour" is running when the rule says "off" (or both the other way round). The heating must not come back after the hour."""
    heating = home.device("heating", state)
    home.device("lamp")
    action = "off" if state else "on"
    home.rule("away", (action, "heating"), ("on", "lamp"), cooldown_minutes=600)
    home.room("away", 25)
    home.run(2, (0, lambda: home.timer("heating", f"{action}_for", 60)), (5, lambda: home.room("away", 15)), (9, lambda: setattr(heating, "reachable", False)),
             (14, lambda: setattr(heating, "reachable", True)))
    assert home.history("heating") == f"{action} 0" and home.timers() == []


def test_an_off_that_a_dependency_holds_back_gives_way_to_a_newer_on(home):
    """The heating needs the pump for hours. "Off" was decided first, "on" for the garden after it."""
    for name in ("pump", "fan", "heating"):
        home.device(name)
    home.depends("heating", 1, "pump", 1)
    home.rule("leave", ("off", "pump"), ("on", "fan"), cooldown_minutes=600)
    home.rule("water", ("on", "pump"))
    home.room("leave", 25)
    home.room("water", 25)
    home.run(5, (5, lambda: home.by_hand("heating", 1)), (15, lambda: home.room("leave", 15)), (25, lambda: home.room("leave", 25)),
             (55, lambda: home.room("water", 15)), (75, lambda: home.room("water", 25)), (200, lambda: home.by_hand("heating", 0)))
    assert home.history("pump") == "on 10" and home.timers() == []


def test_also_when_the_app_knew_already_that_it_was_away(home):
    home.device("heating")
    pump = home.device("pump")
    pump.reachable = False
    home.rule("cold", ("on", "heating"), ("on", "pump"), cooldown_minutes=60)
    home.room("cold", 25)
    home.run(1.5, (35, lambda: home.room("cold", 15)), (45, lambda: setattr(pump, "reachable", True)))
    assert home.history("heating") == "on 40" and home.history("pump") == "on 50"  # its next attempt


@pytest.mark.parametrize("warm", [[("off", "heating"), ("off", "pump")], [("off", "heating"), ("wait", 60), ("off", "pump")], [("off", "pump")]])
def test_an_on_that_was_not_delivered_does_not_arrive_after_a_newer_off(home, warm):
    home.device("heating")
    pump = home.device("pump")
    pump.reachable = False
    home.rule("cold", ("on", "heating"), ("on", "pump"), cooldown_minutes=60)
    home.rule("warm", *warm, cooldown_minutes=60)
    home.room("warm", 25)
    home.run(2, (5, lambda: home.room("cold", 25)), (15, lambda: home.room("warm", 15)), (25, lambda: home.room("warm", 25)),
             (35, lambda: setattr(pump, "reachable", True)))
    assert home.history("pump") == "" and home.timers() == []


def test_nor_when_the_rules_were_switched_off_meanwhile(home):
    home.device("heating")
    pump = home.device("pump")
    pump.reachable = False
    home.rule("cold", ("on", "heating"), ("on", "pump"), cooldown_minutes=60)
    home.run(2, (5, lambda: home.db.run("UPDATE app_settings SET v = '0' WHERE k = 'rules_enabled'")), (15, lambda: setattr(pump, "reachable", True)))
    assert home.history("pump") == "" and home.timers() == []


def test_a_step_that_failed_claims_its_device_only_for_its_time(home):
    valve = home.device("valve")
    home.device("lamp")
    valve.reachable = False
    home.rule("garden", ("on_for", "valve", 300), ("wait", 10800), ("on_for", "lamp", 60), cooldown_minutes=600)
    home.rule("water", ("on", "valve"), ("wait", 600), ("off", "valve"), cooldown_minutes=600)
    home.room("water", 25)
    home.run(4, (2, lambda: setattr(valve, "reachable", True)), (15, lambda: home.room("water", 15)))
    assert home.history("valve") == "on 20, off 30"


@pytest.mark.parametrize("held_by", ["rule", "dependency"])
def test_a_lamp_with_two_levels_is_switched_off_although_something_held_it(home, held_by):
    """The end of the first round is overruled and waits; the second round must not lose it."""
    lamp, tv = home.device("lamp", lamp=True), home.device("tv")
    home.rule("evening", ("set_brightness", "lamp", 20), ("wait", 300), ("set_brightness", "lamp", 100), ("wait", 300), ("off", "lamp"))
    if held_by == "rule":
        home.rule("motion", ("on_for", "lamp", 300), when=("tv", "state", "eq", 1))
    else:
        home.depends("tv", 1, "lamp", 1)
    home.run(3, (3, lambda: tv.turn(1)), (25, lambda: home.room("evening", 25)), (45, lambda: tv.turn(0)))
    assert lamp.state == 0 and 45 <= lamp.changes[-1][0] / 60 <= 57 and home.timers() == []


@pytest.mark.parametrize("wait", [0, 60])
def test_a_lamp_goes_off_in_time_although_its_step_has_failed_and_the_chain_goes_on(home, wait):
    """The hub is away for half a minute when "on for 5 minutes" is due. The fan of the same rule runs for three hours."""
    lamp = home.device("lamp", lamp=True)
    home.device("fan")
    first = [("on", "lamp"), ("wait", wait)] if wait else [("set_brightness", "lamp", 60)]
    home.rule("bath", *first, ("on_for", "lamp", 300), ("on", "fan"), ("wait", 10800), ("off", "fan"), cooldown_minutes=600)
    home.run(4, ((4 + (wait and 56)) / 60, lambda: home.devices.hubs_down.add(lamp.ip)), (1.6, lambda: home.devices.hubs_down.clear()))
    assert home.history("lamp") == f"on 0, off {6 + wait // 60}" and home.history("fan").endswith(f"off {180 + wait // 60}")


@pytest.mark.parametrize("light", [("on", "lamp"), ("set_brightness", "lamp", 60)])
def test_and_comes_back_in_time(home, light):
    lamp = home.device("lamp", 1, lamp=True)
    home.device("tv")
    home.rule("film", ("off", "lamp"), ("on", "tv"), ("wait", 600), light, ("wait", 10800), ("off", "tv"), cooldown_minutes=600)
    home.run(4, (9.9, lambda: setattr(lamp, "reachable", False)), (10.5, lambda: setattr(lamp, "reachable", True)))
    assert home.history("lamp") == "off 0, on 11"


@pytest.mark.parametrize("light", [("on", "lamp"), ("set_brightness", "lamp", 60)])
def test_the_light_of_a_chain_waits_for_a_timer_that_ends_later(home, light):
    home.device("lamp", 1, lamp=True)
    home.rule("film", ("off", "lamp"), ("wait", 1200), light, cooldown_minutes=600)
    home.run(2, (10, lambda: home.timer("lamp", "off_for", 60)))
    assert home.history("lamp") == "off 0, on 70" and home.timers() == []


def test_a_busy_hub_does_not_shorten_a_chain(home):
    """The commands before the wait take minutes: the stored switch-off must not come before the chain itself."""
    home.device("pump")
    home.device("heating").faults = [200]
    home.rule("bath", ("on", "pump"), ("on", "heating"), ("wait", 60), ("off", "heating"), ("off", "pump"), cooldown_minutes=600)
    home.run(1)
    (on, _), (off, _) = home.devices.all["heating"].changes
    assert 60 <= off - on <= 65 and home.devices.all["pump"].changes[-1][0] > off


# ---------------------------------------------------------------- the database and the clock

@pytest.mark.parametrize("statement", ["SELECT id, hub_id", "SELECT id, state, last_command_at FROM app_devices", "SELECT device_id, device_ids, retry_targets",
                                       "UPDATE app_scheduled_tasks"])
def test_a_refused_statement_does_not_cost_the_switch_off(home, statement):
    home.device("heater")
    refused = []

    def once(sql, _params):
        if clock.now > 299 and not refused and sql.lstrip().startswith(statement):
            refused.append(sql)
            return True
    home.db.refuses = once
    home.run(1, (0, lambda: home.timer("heater", "on_for", 5)))
    assert refused and 300 <= home.devices.all["heater"].changes[1][0] < 340


def test_nor_does_a_refused_end_of_the_second_step(home):
    """"Off for a minute" twice in one rule: the end of the first one is only dropped when the second one is stored."""
    home.device("lamp", 1)
    ends = []

    def second(sql, _params):
        if sql.lstrip().startswith("INSERT INTO app_scheduled_tasks"):
            ends.append(sql)
            return len(ends) == 2
    home.db.refuses = second
    home.rule("blink", ("off_for", "lamp", 60), ("off_for", "lamp", 5), cooldown_minutes=60)
    home.run(0.9)
    assert len(ends) == 2 and home.history("lamp") == "off 0, on 1"


def test_a_toggle_whose_end_was_not_stored_does_not_toggle_again(home):
    home.device("lamp")
    refused = []

    def once(sql, _params):
        if "SET status = %s" in sql and not refused:
            refused.append(sql)
            return True
    home.db.refuses = once
    home.run(1, (5, lambda: home.timer("lamp", "toggle")))
    assert refused and home.history("lamp") == "on 5"


def test_a_refused_counter_does_not_stop_the_chain(home):
    for name in ("heating", "pump"):
        home.device(name)
    refused = []

    def once(sql, _params):
        if sql.startswith("UPDATE app_rules SET last_fired_at") and not refused:
            refused.append(sql)
            return True
    home.db.refuses = once
    home.rule("cold", ("on", "heating"), ("on", "pump"), ("wait", 300), ("off", "pump"), ("off", "heating"), cooldown_minutes=60)
    home.run(0.9)
    assert refused and home.history("heating") == home.history("pump") == "on 0, off 5"


@pytest.mark.parametrize("what", [None, lambda h: h.enable("bath", False)], ids=["undisturbed", "switched off"])
def test_the_clock_is_put_back_by_ten_minutes(home, what):
    """A command that lies in the future now says nothing about what is newer."""
    for name in ("fan", "heater"):
        home.device(name)
    home.rule("bath", ("on", "fan"), ("wait", 600), ("off", "fan"), cooldown_minutes=600)
    home.run(1, (2, lambda: home.by_hand("heater", 1)), (3, lambda: home.by_hand("heater", 0)), (4, lambda: setattr(clock, "wrong", -600.0)),
             (5, lambda: home.timer("heater", "on_for", 5)), *([(6, lambda: what(home))] if what else ()))
    assert home.history("fan") == ("on 0, off 6" if what else "on 0, off 10")
    assert home.history("heater") == "on 2, off 3, on 5, off 10"


# ---------------------------------------------------------------- vacation mode

VACATION = {"is_random": 1, "repeat_kind": "daily", "random_window_start": "08:00", "random_window_end": "13:00", "random_min_minutes": 5,
            "random_max_minutes": 30, "vacation_min_per_day": 4, "vacation_max_per_day": 4, "vacation_min_duration_min": 8,
            "vacation_max_duration_min": 35}


@pytest.mark.parametrize("seed", range(6))
def test_vacation_mode_keeps_its_number_of_runs_and_the_brightness(monkeypatch, seed):
    random.seed(seed)
    home = Home(monkeypatch, seed)
    lamp, dead = home.device("lamp", lamp=True), home.device("dead", lamp=True)
    lamp.brightness, dead.reachable = 100, False
    home.db.run("UPDATE app_devices SET brightness = 100")
    home.run(8, (0, lambda: home.timer(["lamp", "dead"], "on", vacation_dim_chance=60, **VACATION)))
    runs = [r for r in home.db.run("SELECT * FROM app_scheduled_tasks WHERE is_revert = 0") if r["attempt_count"] and str(r["run_at"]) < "2026-12-24 13"]
    assert len(runs) == 4 and lamp.state == 0 and lamp.brightness == 100


@pytest.mark.parametrize("what", [None, "rule", "by hand", "off by hand"])
def test_a_lamp_that_vacation_mode_has_dimmed_gets_its_brightness_back(home, what):
    random.seed(3)
    seen = []
    lamp = home.device("lamp", lamp=True)
    lamp.brightness = 100
    home.db.run("UPDATE app_devices SET brightness = 100")
    home.rule("evening", ("on", "lamp"), cooldown_minutes=240)
    home.room("evening", 25)
    events = {"rule": [(4, lambda: home.room("evening", 15))], "by hand": [(4, lambda: home.by_hand("lamp", 1))],
              "off by hand": [(4, lambda: home.by_hand("lamp", 0)), (50, lambda: home.by_hand("lamp", 1))]}
    once = {**VACATION, "vacation_min_per_day": 1, "vacation_max_per_day": 1, "vacation_min_duration_min": 15, "vacation_max_duration_min": 15}
    home.run(1.5, (0, lambda: home.timer("lamp", "on", vacation_dim_chance=100, **once)), (3, lambda: seen.append(lamp.brightness)), *events.get(what, ()))
    assert seen[0] < 100 and lamp.brightness == 100 and lamp.state == int(what is not None)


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


SEEDS = range(*map(int, os.environ.get("ENGINE_SEEDS", "0 30").split()))  # after a change of the engine: ENGINE_SEEDS="1000 5000"


# ---------------------------------------------------------------- exactly as long as somebody wants it
#
# Rules and timers that switch one lamp on for some time, in every spelling, with any pause and priority. It has to be on
# exactly while the time of at least one of them runs. What that means is computed here from the evaluations alone.

@pytest.mark.parametrize("seed", SEEDS)
def test_the_lamp_is_on_while_somebody_wants_it_and_not_longer(monkeypatch, seed):
    rnd = random.Random(seed)
    home = Home(monkeypatch, seed, poll=rnd.choice((60, 180, 600)))
    lamp = home.device("lamp", lamp=True)
    seconds, pause, goes_on, events, wanted = {}, {}, {}, [], []
    for rule in ("one", "two", "three", "four")[:rnd.randint(2, 4)]:
        spelling, seconds[rule] = rnd.choice(("for", "for", "chain", "light", "light for light")), rnd.choice((60, 120, 300, 600, 900, 1800))
        light = [[("set_brightness", "lamp", rnd.choice((20, 60)))][:rnd.randint(0, 1)] for _ in range(2)]
        steps = STAYS_ON[spelling](seconds[rule]) if spelling in STAYS_ON else [*light[0], ("on_for", "lamp", seconds[rule]), *light[1]]
        pause[rule] = rnd.choice((0, 5, 10, 30, 60) if "for" in spelling else (60, 90)) * 60
        goes_on[rule] = "for" in spelling and pause[rule] <= seconds[rule]
        home.rule(rule, *steps, cooldown_minutes=pause[rule] // 60, priority=rnd.choice((0, 0, 1, 5)))
        home.room(rule, 25)
        minute = rnd.uniform(0, 15)
        for _ in range(rnd.randint(1, 3)):
            for temperature, pauses in ((15, (1.5, 4, 12, 40, 90)), (25, (2, 10, 40))):
                events.append((minute, lambda rule=rule, temperature=temperature: home.room(rule, temperature)))
                minute += rnd.choice(pauses)
    for _ in range(rnd.choice((0, 0, 1, 3))):
        minute, minutes = rnd.uniform(0, 60), rnd.choice((2, 10, 45))
        events.append((minute, lambda minutes=minutes: home.timer("lamp", "on_for", minutes)))
        wanted.append((minute * 60 + 5, (minute + minutes) * 60 + 5))
    evaluate, began = rules.evaluate_rules, dict.fromkeys(seconds, float("-inf"))

    async def watched():
        for rule in seconds:
            true = home.db.run("SELECT temperature FROM app_devices WHERE device_id = %s", (f"room of {rule}",)).fetchone()[0] < 20
            if true and (goes_on[rule] or clock.now >= began[rule] + pause[rule] - rules.EARLY_SECS):
                began[rule] = clock.now
                wanted.append((clock.now, clock.now + seconds[rule]))
        await evaluate()
    monkeypatch.setattr(scheduler, "evaluate_rules", watched)
    home.run(max(minute for minute, _ in events) / 60 + 2, *events)

    edges = [t for t, _ in lamp.changes]
    for t in range(0, int(clock.now), 10):
        is_on, should = sum(e <= t for e in edges) % 2 == 1, any(a <= t <= b for a, b in wanted)
        assert is_on == should or min(abs(t - e) for window in wanted for e in window) <= 60, f"minute {t / 60:.1f}: {is_on}"
    assert home.timers() == []


# ---------------------------------------------------------------- anything at any time
#
# Every device has a state where it belongs, and every rule only takes it away from there for a time, or keeps it there for
# a time. Whatever happens in between: once the rooms are warm and everything works again, the devices are back and nothing
# is left behind.

WAITS = 5, 20, 60, 90, 300, 900
TIMES = 5, 60, 300, 600
AWAY = 5, 40, 300, 1500


def random_steps(rnd, homes, lamps):
    """Steps that bring each of their devices back: A = away, B = back, T = away for a time, L = a light setting (which switches the
    lamp on, but not after T)."""
    sequences = []
    for d in rnd.sample(sorted(homes), rnd.randint(1, min(3, len(homes)))):
        away, back = ("off", "on") if homes[d] else ("on", "off")
        patterns = ["AB", "AB", "AAB", "T", "T", "B", "ABAB", "BAB", "TB", "AT", "TT"] + (["LB", "ALB", "LLB", "LT", "TL", "LTL"] if d in lamps else [])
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
        steps[rule] = random_steps(rnd, homes, lamps) if rnd.random() < .75 else [
            ("on_for" if homes[d] else "off_for", d, rnd.choice(TIMES)) for d in rnd.sample(sorted(homes), rnd.randint(1, min(2, len(homes))))]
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
