"""Jinja environment and the page renderer."""

from __future__ import annotations

import hashlib
import json
from functools import cache
from typing import Any

from jinja2 import Environment, FileSystemLoader, select_autoescape
from markupsafe import Markup
from starlette.requests import Request
from starlette.responses import HTMLResponse

from .. import __version__
from ..config import PACKAGE_DIR, config
from ..i18n import client_dictionary_json, translator
from ..icons import ICONS, icon
from ..util import dumps

STATIC_DIR = PACKAGE_DIR / "static"

env = Environment(
    loader=FileSystemLoader(str(PACKAGE_DIR / "templates")),
    autoescape=select_autoescape(["html"]),
    trim_blocks=True,
    lstrip_blocks=True,
)


@cache
def _file_hash(path: str, mtime_ns: int) -> str:
    return hashlib.sha256((STATIC_DIR / path).read_bytes()).hexdigest()[:10]


def asset_hash(path: str) -> str:
    """Content hash of a static file; a file changed under a running server gets a new one, as templates do."""
    try:
        return _file_hash(path, (STATIC_DIR / path).stat().st_mtime_ns)
    except OSError:
        return __version__


def static_url(path: str) -> str:
    """URL of a static asset with a content hash, so browsers never run stale JS/CSS."""
    return f"/static/{path}?v={asset_hash(path)}"


def script_json(value: Any) -> Markup:
    """JSON that is safe inside <script type="application/json">."""
    text = value if isinstance(value, str) else dumps(value)
    return Markup(text.replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026"))


_ICONS_JSON = json.dumps(ICONS, ensure_ascii=False, separators=(",", ":"))

env.globals.update(icon=icon, static_url=static_url, script_json=script_json, version=__version__)


def layout_context(request: Request) -> dict[str, Any]:
    theme = "light" if request.cookies.get("theme") == "light" else "dark"
    lang = getattr(request.state, "lang", "en")
    return {
        "theme": theme,
        "lang": lang,
        "is_admin": bool(getattr(request.state, "is_admin", False)),
        "password_set": bool(getattr(request.state, "password_set", False)),
        "dry_run": config.dry_run,
        "path": request.url.path,
        "t": translator(lang),
    }


def render_page(request: Request, name: str, data: dict[str, Any], status: int = 200) -> HTMLResponse:
    ctx = layout_context(request)
    app_state = {"page": name, "lang": ctx["lang"], "theme": ctx["theme"], "isAdmin": ctx["is_admin"],
                 "passwordSet": ctx["password_set"], "dryRun": ctx["dry_run"]}
    html = env.get_template(f"pages/{name}.html").render(
        **ctx, page=name, data=data,
        page_data_json=script_json(data),
        app_json=script_json(app_state),
        i18n_json=script_json(client_dictionary_json(ctx["lang"])),
        icons_json=script_json(_ICONS_JSON),
    )
    return HTMLResponse(html, status_code=status, headers={"cache-control": "no-store"})


def render_error(request: Request, status: int, message: str) -> HTMLResponse:
    ctx = layout_context(request)
    app_state = {"page": "error", "lang": ctx["lang"], "theme": ctx["theme"], "isAdmin": ctx["is_admin"],
                 "passwordSet": ctx["password_set"], "dryRun": ctx["dry_run"]}
    html = env.get_template("pages/error.html").render(
        **ctx, page="error", data={}, status=status, message=message,
        page_data_json=script_json({}), app_json=script_json(app_state),
        i18n_json=script_json(client_dictionary_json(ctx["lang"])), icons_json=script_json(_ICONS_JSON),
    )
    return HTMLResponse(html, status_code=status)
