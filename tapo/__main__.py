"""Command line: `python -m tapo [serve|migrate|check-hub|set-password]`."""

from __future__ import annotations

import argparse
import asyncio
import getpass
import json
import os
import sys


def _serve(args: argparse.Namespace) -> int:
    import uvicorn

    from .config import config

    host, port = args.host or config.host, args.port or config.port
    os.environ["TAPO_LISTEN"] = f"{host}:{port}"  # the address the start-up log reports
    uvicorn.run(
        "tapo.web.app:app",
        host=host,
        port=port,
        workers=1,  # the scheduler must run exactly once
        proxy_headers=True,
        forwarded_allow_ips=config.forwarded_allow_ips,
        log_level="info" if args.access_log else "warning",  # uvicorn writes the access log at INFO
        access_log=args.access_log,
        server_header=False,
    )
    return 0


def _migrate(args: argparse.Namespace) -> int:
    from .migrate import run

    return run(args.only, dry_run=args.dry_run)


def _check_hub(args: argparse.Namespace) -> int:
    """Read-only: connect to one hub/device and print what it reports (no commands)."""
    from . import db
    from .kasa_service import KasaService
    from .logger import setup_console_logging

    setup_console_logging()

    async def main() -> int:
        svc = KasaService(simulate_writes=True)
        try:
            if args.target.isdigit():
                hub = await db.q1("SELECT ip, username, password FROM app_hubs WHERE id = %s", (int(args.target),))
            else:
                hub = await db.q1("SELECT ip, username, password FROM app_hubs WHERE ip = %s", (args.target,))
            if not hub:
                print(f"No hub with id/IP {args.target} in app_hubs.", file=sys.stderr)
                return 2
            import time

            t0 = time.monotonic()
            snaps = await svc.status(hub["ip"], hub["username"], hub["password"])
            print(f"{hub['ip']}: {len(snaps)} device(s) in {time.monotonic() - t0:.1f} s")
            for s in snaps:
                print(json.dumps({k: s.get(k) for k in ("kind", "tapo_alias", "model", "state", "temperature",
                                                        "humidity", "battery", "available")}, ensure_ascii=False))
            return 0
        except Exception as e:  # noqa: BLE001
            print(f"FAILED: {type(e).__name__}: {e}", file=sys.stderr)
            return 1
        finally:
            await svc.close()
            await db.close_pool()

    return asyncio.run(main())


def _set_password(args: argparse.Namespace) -> int:
    """Set (or with --clear remove) the administrator password — e.g. when it was forgotten."""
    from . import auth, db

    async def main() -> int:
        try:
            if args.clear:
                await auth.clear_admin_password()
                print("Administrator password removed: the dashboard is open until a new one is set.")
                return 0
            pw = getpass.getpass("New administrator password: ")
            if pw != getpass.getpass("Repeat: "):
                print("Passwords do not match.", file=sys.stderr)
                return 1
            await auth.set_admin_password(pw)
            print("Password set. All existing admin sessions were signed out.")
            return 0
        except ValueError as e:
            print(str(e), file=sys.stderr)
            return 1
        finally:
            await db.close_pool()

    return asyncio.run(main())


def main(argv: list[str] | None = None) -> int:
    # Redirected output has the encoding of the system, which is cp1250 on a Czech Windows. A character that it does
    # not know, for example in the name of a device, is escaped (\u2713) like on stderr instead of ending the command.
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="backslashreplace")
    parser = argparse.ArgumentParser(prog="python -m tapo", description="Tapo smart-home dashboard")
    sub = parser.add_subparsers(dest="cmd")

    p = sub.add_parser("serve", help="run the web server and the background scheduler (default)")
    p.add_argument("--host")
    p.add_argument("--port", type=int)
    p.add_argument("--access-log", action="store_true", help="log every HTTP request")
    p.set_defaults(fn=_serve)

    p = sub.add_parser("migrate", help="create / upgrade the database tables")
    p.add_argument("--only", help="apply only the migration whose file name starts with this (e.g. v12)")
    p.add_argument("--dry-run", action="store_true", help="print the statements instead of executing them")
    p.set_defaults(fn=_migrate)

    p = sub.add_parser("check-hub", help="read-only connection test of a hub (id or IP from app_hubs)")
    p.add_argument("target")
    p.set_defaults(fn=_check_hub)

    p = sub.add_parser("set-password", help="set or remove the administrator password")
    p.add_argument("--clear", action="store_true", help="remove the password (open setup mode)")
    p.set_defaults(fn=_set_password)

    args = parser.parse_args(argv)
    if not getattr(args, "fn", None):
        args = parser.parse_args(["serve", *(argv or sys.argv[1:])])
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
