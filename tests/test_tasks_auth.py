"""Timer scheduling maths and compatibility with values written by the former Node app."""

import datetime as dt
import hashlib

from tapo import auth
from tapo.tasks import _add_months, compute_next_run, day_target_hash, is_allowed_day

D = dt.datetime


def test_monthly_clamps_to_the_end_of_the_month():
    assert _add_months(D(2026, 1, 31, 7, 0), 1) == D(2026, 2, 28, 7, 0)
    assert _add_months(D(2028, 1, 31, 7, 0), 1) == D(2028, 2, 29, 7, 0)
    assert _add_months(D(2026, 11, 30, 7, 0), 2) == D(2027, 1, 30, 7, 0)
    assert _add_months(D(2026, 12, 15), 1) == D(2027, 1, 15)


def test_days_mask_monday_is_bit_zero():
    monday = D(2026, 12, 7)
    assert is_allowed_day(monday, 0b0000001)
    assert not is_allowed_day(monday + dt.timedelta(days=1), 0b0000001)
    assert is_allowed_day(monday, None) and is_allowed_day(monday, 0) and is_allowed_day(monday, 127)


def test_once_has_no_next_run():
    assert compute_next_run({"repeat_kind": "once", "run_at": D(2026, 1, 1)}, D(2026, 12, 9)) is None


def test_daily_skips_missed_slots():
    task = {"repeat_kind": "daily", "run_at": D(2026, 12, 1, 6, 30), "repeat_interval": 1}
    assert compute_next_run(task, D(2026, 12, 9, 12, 0)) == D(2026, 12, 10, 6, 30)


def test_daily_respects_allowed_weekdays():
    # Weekdays only (Mon-Fri = bits 0-4); Friday 2026-12-11 → next is Monday 2026-12-14.
    task = {"repeat_kind": "daily", "run_at": D(2026, 12, 11, 6, 30), "repeat_interval": 1, "days_mask": 0b0011111}
    assert compute_next_run(task, D(2026, 12, 11, 7, 0)) == D(2026, 12, 14, 6, 30)


def test_hourly_and_minutely_jump_to_the_next_future_slot():
    hourly = {"repeat_kind": "hourly", "run_at": D(2026, 12, 9, 8, 15), "repeat_interval": 2}
    assert compute_next_run(hourly, D(2026, 12, 9, 13, 0)) == D(2026, 12, 9, 14, 15)
    minutely = {"repeat_kind": "minutely", "run_at": D(2026, 12, 9, 8, 0), "repeat_interval": 15}
    assert compute_next_run(minutely, D(2026, 12, 9, 8, 0)) == D(2026, 12, 9, 8, 15)


def test_weekly_with_selected_days():
    # Mondays and Thursdays from Monday 2026-12-07 07:00.
    task = {"repeat_kind": "weekly", "run_at": D(2026, 12, 7, 7, 0), "repeat_interval": 1, "days_mask": 0b0001001}
    assert compute_next_run(task, D(2026, 12, 7, 8, 0)) == D(2026, 12, 10, 7, 0)
    assert compute_next_run(task, D(2026, 12, 10, 8, 0)) == D(2026, 12, 14, 7, 0)


def test_day_target_hash_matches_the_javascript_version():
    # Reference values computed with the former tasks.ts dayTargetHash() in Node.
    assert day_target_hash(1, dt.date(2026, 12, 9)) == 3829224178
    assert day_target_hash(42, dt.date(2026, 1, 31)) == 4146916120
    assert day_target_hash(123456, dt.date(2027, 2, 28)) == 2066880184


def test_password_hashes_match_the_node_app():
    # crypto.scryptSync('heslo-123', 'abcdef0123456789', 64) in Node (the format the old app stored).
    assert auth._scrypt_hash("heslo-123", "abcdef0123456789") == (
        "scrypt$f18915c4c70c247b08a6b05bef9c3386947097e2e8741fca4dcc6889ec8259816a8a313a04007b689a2189da60816ef24a93f902a8bca91303c0bbfb92baae3b"
    )
    legacy = hashlib.sha256(b"abcdef0123456789:heslo-123").hexdigest()
    assert legacy == "7423a5b503e7250662c3acd58b71ae486a7e71f71ae321c1ed989e7fb4c3ca4b"
