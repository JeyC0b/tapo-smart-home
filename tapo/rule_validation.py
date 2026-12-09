"""Validation and persistence of rule conditions and multi-step actions."""

from __future__ import annotations

from typing import Any
from urllib.parse import urlsplit

from .db import TxConn
from .errors import bad_request
from .util import dumps, to_number

VALID_METRICS = {"temperature", "humidity", "state", "battery", "energy_w", "motion", "http_value"}
VALID_OPS = {"lt", "lte", "gt", "gte", "eq", "neq"}
VALID_SOURCES = {"device", "http"}
VALID_HTTP_METHODS = {"GET", "POST"}
VALID_TRIGGERS = {"sensor", "time", "device_state"}
# Legacy single-action column (app_rules.action) — no 'wait'.
VALID_RULE_ACTIONS = {"on", "off", "toggle", "on_for", "off_for", "set_brightness", "set_color", "set_temp", "set_effect"}
VALID_ACTION_KINDS = VALID_RULE_ACTIONS | {"wait"}


def _str_or_none(v: Any) -> str | None:
    return None if v is None or v == "" else str(v)


def _positive(v: Any) -> bool:
    n = to_number(v)
    return n is not None and n > 0


def validate_conditions(conditions: list[Any]) -> None:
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
        if to_number(c.get("threshold")) is None:
            bad_request(f"cond #{n}: threshold required")
        if i > 0 and c.get("combinator") not in ("AND", "OR"):
            bad_request(f"cond #{n}: combinator (AND/OR) required")
        if src == "device":
            if not to_number(c.get("device_id")):
                bad_request(f"cond #{n}: device_id required for device source")
        else:
            url = c.get("http_url")
            if not url or not isinstance(url, str):
                bad_request(f"cond #{n}: http_url required")
            try:
                parts = urlsplit(url)
            except ValueError:
                parts = None
            if parts is None or not parts.scheme or not parts.netloc:
                bad_request(f"cond #{n}: http_url must be valid URL")
            if c.get("http_method") and c.get("http_method") not in VALID_HTTP_METHODS:
                bad_request(f"cond #{n}: http_method must be GET/POST")


async def insert_conditions(conn: TxConn, rule_id: int, conditions: list[dict[str, Any]]) -> None:
    for i, c in enumerate(conditions):
        src = c.get("source_type") or "device"
        http = src == "http"
        cache = to_number(c.get("http_cache_seconds"))
        await conn.execute(
            """INSERT INTO app_rule_conditions
                 (rule_id, position, combinator, source_type, device_id, metric, operator, threshold,
                  http_url, http_method, http_json_path, http_cache_seconds)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
            (
                rule_id, i,
                None if i == 0 else (c.get("combinator") or "AND"),
                src,
                None if http else int(to_number(c.get("device_id")) or 0),
                str(c["metric"]), str(c["operator"]), to_number(c.get("threshold")),
                str(c["http_url"]) if http else None,
                (c.get("http_method") or "GET") if http else "GET",
                _str_or_none(c.get("http_json_path")) if http else None,
                int(cache if cache is not None and cache >= 0 else 60) if http else 60,
            ),
        )


def validate_actions(actions: Any) -> None:
    if not isinstance(actions, list) or not actions:
        return
    for i, a in enumerate(actions):
        n = i + 1
        kind = str((a or {}).get("kind") or "") if isinstance(a, dict) else ""
        if kind not in VALID_ACTION_KINDS:
            bad_request(f"action #{n}: invalid kind")
        if kind == "wait":
            if not _positive(a.get("duration_seconds")):
                bad_request(f"action #{n}: wait needs duration_seconds > 0")
            continue
        if not to_number(a.get("target_device_id")):
            bad_request(f"action #{n}: target_device_id required")
        if kind in ("on_for", "off_for") and not _positive(a.get("duration_seconds")):
            bad_request(f"action #{n}: {kind} needs duration_seconds > 0")


async def insert_actions(conn: TxConn, rule_id: int, actions: Any) -> None:
    if not isinstance(actions, list) or not actions:
        return
    for i, a in enumerate(actions):
        kind = str(a["kind"])
        av = a.get("action_value")
        dur = to_number(a.get("duration_seconds"))
        await conn.execute(
            """INSERT INTO app_rule_actions
                 (rule_id, position, kind, target_device_id, action_value, duration_seconds)
               VALUES (%s,%s,%s,%s,%s,%s)""",
            (
                rule_id, i, kind,
                None if kind == "wait" else int(to_number(a.get("target_device_id")) or 0),
                dumps(av) if isinstance(av, (dict, list)) else None,
                None if dur is None else int(round(dur)),
            ),
        )


def first_action_mirror(actions: list[dict[str, Any]]) -> dict[str, Any] | None:
    """The first non-wait step, in the shape of the legacy app_rules action columns."""
    first = next((a for a in actions if isinstance(a, dict) and a.get("kind") and a.get("kind") != "wait"), None)
    if first is None:
        return None
    av = first.get("action_value")
    dur = to_number(first.get("duration_seconds"))
    duration_minutes = None
    if first.get("kind") in ("on_for", "off_for") and dur:
        duration_minutes = max(1, int(dur / 60 + 0.5))
    return {
        "target_device_id": int(to_number(first.get("target_device_id")) or 0),
        "action": str(first["kind"]),
        "action_value": None if av is None else (av if isinstance(av, str) else dumps(av)),
        "duration_minutes": duration_minutes,
    }
