"""Validation and persistence of rule conditions and multi-step actions."""

from __future__ import annotations

from typing import Any

from .db import TxConn
from .errors import bad_request, fail
from .net_guard import UnsafeUrlError, assert_public_url
from .util import dumps, to_number

# Tuples: a list or an object sent instead of a word is then simply not among them (a set cannot be asked for it).
VALID_METRICS = ("temperature", "humidity", "state", "battery", "energy_w", "motion", "http_value")
VALID_OPS = ("lt", "lte", "gt", "gte", "eq", "neq")
VALID_SOURCES = ("device", "http")
VALID_HTTP_METHODS = ("GET", "POST")
VALID_TRIGGERS = ("sensor", "time", "device_state")
# Legacy single-action column (app_rules.action) — no 'wait'.
VALID_RULE_ACTIONS = ("on", "off", "toggle", "on_for", "off_for", "set_brightness", "set_color", "set_temp", "set_effect")
VALID_ACTION_KINDS = (*VALID_RULE_ACTIONS, "wait")
MAX_STEPS = 20
MAX_SECONDS = 30 * 86400
MAX_THRESHOLD = 1e9  # DECIMAL(14,4)
URL_LEN, PATH_LEN = 512, 255


def _positive(v: Any) -> bool:
    n = to_number(v)
    return n is not None and 1 <= n <= MAX_SECONDS  # stored in whole seconds


async def validate_conditions(conditions: list[Any]) -> None:
    if len(conditions) > MAX_STEPS:
        fail(400, "rule_too_many_conditions", f"A rule can have at most {MAX_STEPS} conditions.")
    for i, c in enumerate(conditions):
        n = i + 1
        if not isinstance(c, dict):
            bad_request(f"cond #{n}: invalid condition")
        src = c.get("source_type") or "device"
        if src not in VALID_SOURCES:
            bad_request(f"cond #{n}: invalid source_type")
        if c.get("metric") not in VALID_METRICS:
            bad_request(f"cond #{n}: invalid metric")
        if c.get("operator") not in VALID_OPS:
            bad_request(f"cond #{n}: invalid operator")
        threshold = to_number(c.get("threshold"))
        if threshold is None or abs(threshold) > MAX_THRESHOLD:
            fail(400, "rule_cond_value", f"Condition #{n}: enter a value.", n=n)
        if i > 0 and c.get("combinator") not in ("AND", "OR"):
            bad_request(f"cond #{n}: combinator (AND/OR) required")
        if src == "device":
            if not to_number(c.get("device_id")):
                bad_request(f"cond #{n}: device_id required for device source")
            continue
        url = c.get("http_url")
        if not isinstance(url, str) or not url.strip():
            bad_request(f"cond #{n}: http_url required")
        if len(url) > URL_LEN or len(str(c.get("http_json_path") or "")) > PATH_LEN:
            fail(400, "rule_cond_url_long", f"Condition #{n}: the URL or JSON path is too long.", n=n)
        if c.get("http_method") and c.get("http_method") not in VALID_HTTP_METHODS:
            bad_request(f"cond #{n}: http_method must be GET/POST")
        try:
            await assert_public_url(url.strip())
        except UnsafeUrlError as e:
            # A source that is refused at run time would be skipped for ever and leave the decision to the
            # other conditions. A name that does not resolve right now may only be a passing problem.
            if e.code != "dns":
                fail(400, "rule_cond_url_refused", f"Condition #{n}: {e}", n=n)


async def insert_conditions(conn: TxConn, rule_id: int, conditions: list[dict[str, Any]]) -> None:
    for i, c in enumerate(conditions):
        http = (c.get("source_type") or "device") == "http"
        cache = to_number(c.get("http_cache_seconds"))
        await conn.execute(
            """INSERT INTO app_rule_conditions
                 (rule_id, position, combinator, source_type, device_id, metric, operator, threshold,
                  http_url, http_method, http_json_path, http_cache_seconds)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
            (
                rule_id, i,
                None if i == 0 else (c.get("combinator") or "AND"),
                "http" if http else "device",
                None if http else int(to_number(c.get("device_id")) or 0),
                str(c["metric"]), str(c["operator"]), round(to_number(c.get("threshold")) or 0.0, 4),
                str(c["http_url"]).strip() if http else None,
                (c.get("http_method") or "GET") if http else "GET",
                (str(c.get("http_json_path") or "").strip() or None) if http else None,
                int(min(86_400, cache) if cache is not None and cache >= 0 else 60) if http else 60,
            ),
        )


def validate_actions(actions: list[Any]) -> None:
    if len(actions) > MAX_STEPS:
        bad_request(f"at most {MAX_STEPS} actions")
    for i, a in enumerate(actions):
        n = i + 1
        kind = str(a.get("kind") or "") if isinstance(a, dict) else ""
        if kind not in VALID_ACTION_KINDS:
            bad_request(f"action #{n}: invalid kind")
        if kind == "wait":
            if not _positive(a.get("duration_seconds")):
                fail(400, "rule_action_duration", f"Action #{n}: enter a duration greater than 0, at most 30 days.", n=n)
            continue
        if not to_number(a.get("target_device_id")):
            bad_request(f"action #{n}: target_device_id required")
        if kind in ("on_for", "off_for") and not _positive(a.get("duration_seconds")):
            fail(400, "rule_action_duration", f"Action #{n}: enter a duration greater than 0.", n=n)
        av = a.get("action_value") if isinstance(a.get("action_value"), dict) else {}
        usable = {
            "set_brightness": to_number(av.get("brightness")) is not None,
            "set_color": isinstance(av.get("hsv"), list) and len(av["hsv"]) == 3,
            "set_temp": to_number(av.get("color_temp")) is not None,
            "set_effect": bool(av.get("effect")),
        }.get(kind, True)
        if not usable:
            fail(400, "rule_action_value", f"Action #{n}: choose a value.", n=n)
    if actions and all(a.get("kind") == "wait" for a in actions):
        bad_request("rule must contain at least one non-wait action")


async def insert_actions(conn: TxConn, rule_id: int, actions: list[dict[str, Any]]) -> None:
    for i, a in enumerate(actions):
        kind = str(a["kind"])
        av = a.get("action_value")
        await conn.execute(
            """INSERT INTO app_rule_actions
                 (rule_id, position, kind, target_device_id, action_value, duration_seconds)
               VALUES (%s,%s,%s,%s,%s,%s)""",
            (
                rule_id, i, kind,
                None if kind == "wait" else int(to_number(a.get("target_device_id")) or 0),
                dumps(av) if isinstance(av, (dict, list)) else None,
                # A step without a duration may still carry one from the form. Nobody has checked that.
                int(round(to_number(a["duration_seconds"]) or 0)) if _positive(a.get("duration_seconds")) else None,
            ),
        )


def first_action_mirror(actions: list[dict[str, Any]]) -> dict[str, Any]:
    """The first non-wait step, in the shape of the legacy app_rules action columns."""
    first = next(a for a in actions if a.get("kind") != "wait")
    av = first.get("action_value")
    dur = to_number(first.get("duration_seconds"))
    return {
        "target_device_id": int(to_number(first.get("target_device_id")) or 0),
        "action": str(first["kind"]),
        "action_value": dumps(av) if isinstance(av, (dict, list)) else None,
        "duration_minutes": max(1, int(dur / 60 + 0.5)) if first.get("kind") in ("on_for", "off_for") and dur else None,
    }
