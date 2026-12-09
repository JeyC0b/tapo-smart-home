"""UI dictionaries (`tapo/i18n/{en,cs}.json`) for the templates and the browser."""

from __future__ import annotations

import copy
import json
import re
from collections.abc import Callable
from functools import cache
from typing import Any

from .config import PACKAGE_DIR

SUPPORTED = ("en", "cs")
_VAR = re.compile(r"\{(\w+)\}")


@cache
def dictionary(lang: str) -> dict[str, Any]:
    path = PACKAGE_DIR / "i18n" / f"{lang if lang in SUPPORTED else 'en'}.json"
    return json.loads(path.read_text(encoding="utf-8"))


def _merge(base: dict[str, Any], over: dict[str, Any]) -> dict[str, Any]:
    out = copy.deepcopy(base)
    for k, v in over.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        else:
            out[k] = v
    return out


@cache
def client_dictionary_json(lang: str) -> str:
    """The active language over English (missing keys fall back), as JSON for the page."""
    merged = dictionary("en") if lang == "en" else _merge(dictionary("en"), dictionary(lang))
    return json.dumps(merged, ensure_ascii=False, separators=(",", ":"))


def _lookup(d: dict[str, Any], key: str) -> str | None:
    cur: Any = d
    for part in key.split("."):
        if not isinstance(cur, dict):
            return None
        cur = cur.get(part)
    return cur if isinstance(cur, str) else None


def interpolate(s: str, variables: dict[str, Any] | None) -> str:
    if not variables:
        return s
    return _VAR.sub(lambda m: "" if variables.get(m.group(1)) is None else str(variables[m.group(1)]), s)


def translator(lang: str) -> Callable[..., str]:
    primary = dictionary(lang)
    fallback = dictionary("en")

    def t(key: str, variables: dict[str, Any] | None = None, **kw: Any) -> str:
        text = _lookup(primary, key)
        if text is None:
            text = _lookup(fallback, key)
        if text is None:
            text = key
        return interpolate(text, {**(variables or {}), **kw})

    return t
