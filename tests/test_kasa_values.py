"""Device values are rounded to the scale of their DB columns before they are stored."""

from __future__ import annotations

import math

from tapo.kasa_service import _num


def test_num_rounds_to_column_scale() -> None:
    assert _num(12.3456, 2) == 12.35  # energy_w DECIMAL(8,2)
    assert _num("0.12345", 3) == 0.123  # energy_today DECIMAL(10,3)
    assert _num(21, 2) == 21.0


def test_num_rejects_missing_and_non_finite_values() -> None:
    assert _num(None, 2) is None
    assert _num("n/a", 2) is None
    assert _num(math.nan, 2) is None
    assert _num(math.inf, 2) is None
