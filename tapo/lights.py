"""Light parameters from a request, fitted to what a lamp can do."""

from __future__ import annotations

from typing import Any

from .util import clamp


def _is_number(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def light_params(b: dict[str, Any]) -> dict[str, Any]:
    """brightness 1–100, hsv [0–360, 0–100, 1–100], color_temp in K, effect ('' or 'Off' ends it)."""
    p: dict[str, Any] = {}
    if _is_number(b.get("brightness")):
        p["brightness"] = int(clamp(b["brightness"], 1, 100))
    hsv = b.get("hsv")
    if isinstance(hsv, list) and len(hsv) == 3 and all(_is_number(x) for x in hsv):
        p["hsv"] = [int(clamp(hsv[0], 0, 360)), int(clamp(hsv[1], 0, 100)), int(clamp(hsv[2], 1, 100))]
    if _is_number(b.get("color_temp")):
        p["color_temp"] = int(clamp(b["color_temp"], 1000, 10000))
    if isinstance(b.get("effect"), str):
        p["effect"] = b["effect"].strip()[:64] or "Off"
    return p


def fit(p: dict[str, Any], caps: dict[str, Any] | None) -> dict[str, Any]:
    """The part of `p` this lamp supports (nothing, when it is not a lamp)."""
    caps = caps or {}
    out: dict[str, Any] = {}
    if "brightness" in p and caps.get("brightness"):
        out["brightness"] = p["brightness"]
    if "hsv" in p and caps.get("color"):
        out["hsv"] = p["hsv"]
    if "color_temp" in p and caps.get("color_temp"):
        rng = caps["color_temp"].get("range") if isinstance(caps["color_temp"], dict) else None
        out["color_temp"] = int(clamp(p["color_temp"], rng[0], rng[1])) if rng and len(rng) == 2 else p["color_temp"]
    if "effect" in p and caps.get("light_effect"):
        known = caps["light_effect"].get("list") or [] if isinstance(caps["light_effect"], dict) else []
        if p["effect"] == "Off" or not known or p["effect"] in known:
            out["effect"] = p["effect"]
    return out
