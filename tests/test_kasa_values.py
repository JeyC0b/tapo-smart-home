"""Device values are rounded to the scale of their DB columns before they are stored."""

from __future__ import annotations

import asyncio
import math
from types import SimpleNamespace

import pytest

from tapo.kasa_service import KasaService, _num


def test_num_rounds_to_column_scale() -> None:
    assert _num(12.3456, 2) == 12.35  # energy_w DECIMAL(8,2)
    assert _num("0.12345", 3) == 0.123  # energy_today DECIMAL(10,3)
    assert _num(21, 2) == 21.0


def test_num_rejects_missing_and_non_finite_values() -> None:
    assert _num(None, 2) is None
    assert _num("n/a", 2) is None
    assert _num(math.nan, 2) is None
    assert _num(math.inf, 2) is None


@pytest.mark.parametrize("is_on,only_lit,done", [
    (True, False, ["brightness 40"]), (False, False, ["on", "brightness 40"]), (True, True, ["brightness 40"]), (False, True, []),
])
def test_a_light_setting_switches_the_lamp_on_only_when_it_may(monkeypatch, is_on: bool, only_lit: bool, done: list[str]) -> None:
    sent: list[str] = []

    async def set_state(on: bool) -> None:
        sent.append("on" if on else "off")

    async def set_brightness(value: int) -> None:
        sent.append(f"brightness {value}")

    lamp = SimpleNamespace(is_on=is_on, set_state=set_state, modules={"Brightness": SimpleNamespace(set_brightness=set_brightness)})
    service = KasaService()

    async def command(_ip, _user, _password, _device, run):
        return await run(lamp, lamp)
    monkeypatch.setattr(service, "_command", command)
    monkeypatch.setattr(service, "simulate_writes", False)
    answer = asyncio.run(service.set_light("192.0.2.1", "u", "p", "lamp", brightness=40, only_lit=only_lit))
    assert sent == done and bool(answer.get("unlit")) == (not done)
