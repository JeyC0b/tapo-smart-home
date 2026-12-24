"""Numbers and times as they come from devices, APIs and people."""

import datetime as dt
import math

import pytest

from tapo import util
from tapo.layout import default_size, find_slot
from tapo.lights import fit, light_params
from tapo.util import age_seconds, local_after, number_from_text


@pytest.mark.parametrize("text,value", [
    ("21.5", 21.5), ("21,5", 21.5), (" -3,4 °C ", -3.4), ("1 234,5", 1234.5), ("55%", 55.0), (7, 7.0), ("1e3", 1000.0),
    ("16:05", None), ("2026-12-24", None), ("1;2", None), ("abc", None), ("", None), (None, None), ([1], None),
    (float("nan"), None),
])
def test_number_from_text(text, value):
    assert number_from_text(text) == value


def test_age_of_something_from_the_future_is_infinite():
    now = dt.datetime(2026, 10, 25, 2, 30)
    assert age_seconds(now - dt.timedelta(minutes=5), now) == 300
    assert age_seconds(None, now) == math.inf
    assert age_seconds(now + dt.timedelta(minutes=50), now) == math.inf  # the clock went back an hour
    assert age_seconds(now + dt.timedelta(seconds=30), now) == -30       # only imprecise clocks


def test_local_after_is_a_whole_naive_second():
    t = local_after(90)
    assert t.tzinfo is None and t.microsecond == 0


def test_local_after_in_the_hour_that_exists_twice(monkeypatch):
    """Central Europe, 2027-10-31: 03:00 CEST is followed by 02:00 CET. A stored "02:15" would be due at once."""
    before = dt.datetime(2027, 10, 31, 0, 45, 5, tzinfo=dt.UTC).timestamp()  # 02:45:05 summer time
    if not dt.datetime.fromtimestamp(before + 1800).fold:
        pytest.skip("this computer is in another time zone")

    class Clock(dt.datetime):
        @classmethod
        def now(cls, tz=None):
            return dt.datetime.fromtimestamp(before, tz)

    class Shim:
        datetime, timedelta = Clock, dt.timedelta

    monkeypatch.setattr(util, "dt", Shim)
    assert util.local_after(1800) == dt.datetime(2027, 10, 31, 3, 0)          # late rather than at once
    assert util.local_after(2 * 3600) == dt.datetime(2027, 10, 31, 3, 45, 5)  # exact again


def test_find_slot_never_overlaps():
    tiles = [(0, 0, 4, 4), (4, 0, 4, 2)]
    assert find_slot(tiles, 4, 4) == (8, 0)
    assert find_slot(tiles, 12, 1) == (0, 4)
    assert find_slot(tiles, 4, 2) == (8, 0)
    assert find_slot([(0, 0, 12, 3)], 4, 4) == (0, 3)
    assert find_slot([], 4, 4) == (0, 0)


def test_size_of_a_new_tile():
    assert default_size("chart") == (6, 6) and default_size("http", "Outside") == (4, 4)
    assert default_size("line") == (12, 1) and default_size("line", "Heating") == (12, 2)
    assert default_size("line", "Heating", {"show_title": False}) == (12, 1)


def test_light_parameters_are_limited_and_fitted():
    assert light_params({"brightness": 500, "hsv": [400, -1, 0], "effect": ""}) == {
        "brightness": 100, "hsv": [360, 0, 1], "effect": "Off"}
    assert light_params({"brightness": True, "color_temp": "x"}) == {}
    wanted = {"brightness": 40, "hsv": [10, 20, 30], "color_temp": 9000, "effect": "Party"}
    white = {"brightness": True, "color_temp": {"range": [2700, 6500]}}
    assert fit(wanted, white) == {"brightness": 40, "color_temp": 6500}
    assert fit(wanted, {"light_effect": {"list": ["Aurora"]}}) == {}
    assert fit(wanted, {"can_toggle": True}) == {}
