"""FastAPI application: lifespan (DB, scheduler, devices), access control, error handling."""

from __future__ import annotations

import logging
import os
from contextlib import asynccontextmanager
from typing import Any
from urllib.parse import urlsplit

from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.gzip import GZipMiddleware
from starlette.requests import Request
from starlette.responses import RedirectResponse, Response
from starlette.staticfiles import StaticFiles
from starlette.types import ASGIApp, Receive, Scope, Send

from .. import __version__, auth, db, net_guard
from ..config import config
from ..errors import ApiError
from ..kasa_service import service as kasa
from ..logger import log, setup_console_logging
from ..scheduler import scheduler
from ..settings import get_setting
from .api import (
    auth_api,
    devices_api,
    groups_api,
    hubs_api,
    rules_api,
    timers_api,
    widgets_api,
)
from .common import AppJSON
from .pages import router as pages_router
from .render import STATIC_DIR, asset_hash, render_error

_log = logging.getLogger("tapo.web")

ADMIN_REQUIRED = {"message": "Administrator password required.", "code": "admin_required"}


@asynccontextmanager
async def lifespan(app: FastAPI):
    setup_console_logging()
    try:
        await db.init_pool()
    except Exception as e:  # noqa: BLE001 - keep serving; every request reports the DB error
        _log.error("database is not reachable at startup: %s", e)
    if config.dry_run:
        _log.warning("TAPO_DRY_RUN=1 — nothing is saved, device commands are simulated, scheduler is off")
    elif config.simulate_devices:
        _log.warning("TAPO_SIMULATE_DEVICES=1 — device commands are simulated")
    try:
        listen = os.environ.get("TAPO_LISTEN") or f"{config.host}:{config.port}"
        await log("info", "server", f"Tapo dashboard {__version__} started on {listen}, database: {db.describe()}")
    except Exception:  # noqa: BLE001
        pass
    if config.scheduler_enabled:
        await scheduler.start()
    else:
        _log.warning("background scheduler is disabled (SCHEDULER_ENABLED=0 or dry run)")
    try:
        yield
    finally:
        await scheduler.stop()
        await kasa.close()
        await net_guard.close_session()
        await db.close_pool()


def _same_origin(origin: str, request: Request) -> bool:
    try:
        netloc = urlsplit(origin).netloc.lower()
    except ValueError:
        return False
    hosts = {h.strip().lower() for h in (request.headers.get("host", ""), request.headers.get("x-forwarded-host", ""))
             if h.strip()}
    return netloc in hosts


class VersionedStatic(StaticFiles):
    """Static files; their URLs carry a content hash (render.static_url), so browsers may keep them for good."""

    async def get_response(self, path: str, scope: Scope) -> Response:
        response = await super().get_response(path, scope)
        if response.status_code == 200:
            # Only the current hash: during an update a page of the old version may ask for its own one.
            versioned = scope.get("query_string", b"") == f"v={asset_hash(path.replace(os.sep, '/'))}".encode()
            response.headers["cache-control"] = "public, max-age=31536000, immutable" if versioned else "no-cache"
        return response


class AccessMiddleware:
    """Per request: admin state, language, RBAC, cross-site check, dry-run DB scope."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["path"].startswith("/static/") or scope["path"] == "/healthz":
            await self.app(scope, receive, send)
            return
        async with db.dry_run_scope():
            response = await self._check(scope)
            if response is not None:
                await response(scope, receive, send)
                return
            await self.app(scope, receive, send)

    async def _check(self, scope: Scope) -> Response | None:
        request = Request(scope)
        state = scope.setdefault("state", {})
        path = scope["path"]
        try:
            pw_set = await auth.is_admin_password_set()
            admin = await auth.is_valid_session(request.cookies.get(auth.COOKIE_NAME)) if pw_set else True
        except Exception as e:  # noqa: BLE001 - fail closed when the database is unavailable
            _log.error("auth check failed: %s", e)
            pw_set, admin = True, False
        state["is_admin"] = admin
        state["password_set"] = pw_set

        if not path.startswith("/api/"):
            cookie_lang = request.cookies.get("lang")
            if cookie_lang in ("en", "cs"):
                state["lang"] = cookie_lang
            else:
                try:
                    state["lang"] = "cs" if await get_setting("default_language", "en") == "cs" else "en"
                except Exception:  # noqa: BLE001
                    state["lang"] = "en"
            if not admin and auth.is_admin_only_page(path):
                return RedirectResponse("/", status_code=303)
            return None

        method = scope["method"].upper()
        if method not in ("GET", "HEAD", "OPTIONS"):
            origin = request.headers.get("origin")
            if origin and not _same_origin(origin, request):
                return AppJSON({"message": "Cross-site request blocked.", "code": "forbidden"}, status_code=403)
        elif not admin and auth.is_admin_only_read(path):
            return AppJSON(ADMIN_REQUIRED, status_code=401)
        role = auth.mutation_role(path, method)
        if role == "admin-only" and not admin:
            return AppJSON(ADMIN_REQUIRED, status_code=401)
        if role == "guest-ok" and not admin:
            m = auth.GUEST_DEVICE_PATH.match(path)
            if m:
                try:
                    row = await db.q1("SELECT guest_control FROM app_devices WHERE id = %s", (int(m.group(1)),))
                except Exception as e:  # noqa: BLE001 - fail closed, like above: it may be locked
                    _log.error("lock check failed: %s", e)
                    return AppJSON({"message": "Internal server error.", "code": "internal"}, status_code=503)
                if row and row.get("guest_control") == 0:
                    return AppJSON({"message": "This device is locked — only the administrator can control it.",
                                    "code": "device_locked"}, status_code=403)
        return None


class SecurityHeadersMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def send_with_headers(message: dict[str, Any]) -> None:
            if message["type"] == "http.response.start":
                headers = message.setdefault("headers", [])
                headers += [
                    (b"x-content-type-options", b"nosniff"),
                    (b"referrer-policy", b"same-origin"),
                    (b"x-frame-options", b"SAMEORIGIN"),
                ]
            await send(message)

        await self.app(scope, receive, send_with_headers)


def _is_api(request: Request) -> bool:
    """Called by a script, which wants JSON also when something went wrong."""
    return request.url.path.startswith("/api/") or request.query_params.get("_data") == "1"


def create_app() -> FastAPI:
    app = FastAPI(title="Tapo Smart Home", version=__version__, lifespan=lifespan,
                  docs_url=None, redoc_url=None, openapi_url=None)

    @app.exception_handler(ApiError)
    async def api_error(request: Request, exc: ApiError):
        return AppJSON(exc.body(), status_code=exc.status)

    @app.exception_handler(StarletteHTTPException)
    async def http_error(request: Request, exc: StarletteHTTPException):
        code = {401: "unauthorized", 403: "forbidden", 404: "not_found", 405: "not_found"}.get(exc.status_code,
                                                                                               "request_failed")
        if _is_api(request):
            message = "Not found." if exc.status_code in (404, 405) else str(exc.detail)
            return AppJSON({"message": message, "code": code, "status": exc.status_code}, status_code=exc.status_code)
        if not hasattr(request.state, "lang"):
            request.state.lang = "cs" if request.cookies.get("lang") == "cs" else "en"
        return render_error(request, exc.status_code, str(exc.detail))

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, exc: RequestValidationError):
        return AppJSON({"message": "Invalid request.", "code": "invalid_input"}, status_code=400)

    @app.exception_handler(Exception)
    async def unhandled(request: Request, exc: Exception):
        try:
            await log("error", "http", f"Unhandled error on {request.url.path}", {"err": repr(exc)[:500]})
        except Exception:  # noqa: BLE001
            _log.exception("unhandled error on %s", request.url.path)
        if _is_api(request):
            return AppJSON({"message": "Internal server error.", "code": "internal"}, status_code=500)
        if not hasattr(request.state, "lang"):
            request.state.lang = "cs" if request.cookies.get("lang") == "cs" else "en"
        return render_error(request, 500, "Internal server error.")

    @app.get("/healthz", include_in_schema=False)
    async def healthz():
        try:
            await db.check()
            db_ok = True
        except Exception:  # noqa: BLE001
            db_ok = False
        return AppJSON({"ok": db_ok, "version": __version__, "scheduler": scheduler.started},
                       status_code=200 if db_ok else 503)

    for module in (auth_api, hubs_api, devices_api, groups_api, rules_api, timers_api, widgets_api):
        app.include_router(module.router)
    app.include_router(pages_router)
    app.mount("/static", VersionedStatic(directory=str(STATIC_DIR)), name="static")

    app.add_middleware(AccessMiddleware)
    app.add_middleware(GZipMiddleware, minimum_size=1024)
    app.add_middleware(SecurityHeadersMiddleware)
    return app


app = create_app()
