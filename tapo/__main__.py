"""Command line: `python -m tapo [serve|setup|migrate|backup|check-hub|set-password|service]`."""

from __future__ import annotations

import argparse
import asyncio
import getpass
import json
import os
import sys


def _database_problem(need: str) -> str | None:
    """Why a command cannot go on. It needs that a database was chosen ("choice"), that there is one ("existing"),
    or it is the server, which creates a SQLite file and brings it up to date ("server")."""
    from .config import NO_DATABASE, config

    if not config.db_engine:
        return NO_DATABASE
    if config.db_engine == "mariadb" or need == "choice":
        return None
    if need == "existing" or config.dry_run:  # a dry run may not change anything
        return None if config.db_path.exists() else f"There is no database yet ({config.db_path}). The app creates it when it starts."
    from .sqlite_file import PROBLEMS, prepare_file

    try:
        if done := prepare_file(config.db_path):
            print(done, flush=True)
        return None
    except PROBLEMS as e:
        return f"The database {config.db_path} cannot be used: {e}"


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


def _setup(args: argparse.Namespace) -> int:
    from .setup import run

    return run(args.database, args.keep)


def _service(_: argparse.Namespace) -> int:
    from .setup import service

    return service()


def _backup(args: argparse.Namespace) -> int:
    from pathlib import Path

    from .config import config

    if config.db_engine != "sqlite":
        print(f"This is for SQLite. The app uses MariaDB: mariadb-dump --single-transaction {config.db_name} > tapo.sql", file=sys.stderr)
        return 2
    from .sqlite_file import PROBLEMS, back_up

    target = Path(args.file).resolve() if args.file else None
    if target and target.exists():
        print(f"{target} exists already. Choose another name.", file=sys.stderr)
        return 1
    try:
        print(back_up(config.db_path, target))
        return 0
    except PROBLEMS as e:
        print(f"The database could not be copied: {e}", file=sys.stderr)
        return 1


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
                print(f"Administrator password removed: the dashboard is open until a new one is set. ({db.describe()})")
                return 0
            pw = getpass.getpass("New administrator password: ")
            if pw != getpass.getpass("Repeat: "):
                print("Passwords do not match.", file=sys.stderr)
                return 1
            await auth.set_admin_password(pw)
            print(f"Password set. All existing admin sessions were signed out. ({db.describe()})")
            return 0
        except ValueError as e:
            print(str(e), file=sys.stderr)
            return 1
        finally:
            await db.close_pool()

    return asyncio.run(main())


def main(argv: list[str] | None = None) -> int:
    # pythonw.exe starts the app on Windows without a window. It has no output at all, and uvicorn cannot do without.
    if sys.stdout is None or sys.stderr is None:
        sys.stdout = sys.stderr = open(os.devnull, "w", encoding="utf-8")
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
    p.set_defaults(fn=_serve, need="server")

    p = sub.add_parser("setup", help="choose the database (SQLite or MariaDB) and prepare it")
    which = p.add_mutually_exclusive_group()
    which.add_argument("--sqlite", dest="database", action="store_const", const="sqlite", help="one file, nothing else to install")
    which.add_argument("--mariadb", dest="database", action="store_const", const="mariadb", help="a server that is already running")
    p.add_argument("--keep", action="store_true", help="ask only when nothing has been chosen yet")
    p.set_defaults(fn=_setup)

    p = sub.add_parser("migrate", help="create / upgrade the database tables")
    p.add_argument("--only", help="MariaDB: apply only the migration whose file name starts with this (e.g. v12)")
    p.add_argument("--dry-run", action="store_true", help="print the statements instead of executing them")
    p.set_defaults(fn=_migrate, need="choice")

    p = sub.add_parser("backup", help="copy the SQLite database, also while the app is running")
    p.add_argument("file", nargs="?", help="where to (default: the folder backups next to the database)")
    p.set_defaults(fn=_backup, need="existing")

    p = sub.add_parser("service", help="print a systemd unit that starts the app from this folder with the computer")
    p.set_defaults(fn=_service)

    p = sub.add_parser("check-hub", help="read-only connection test of a hub (id or IP from app_hubs)")
    p.add_argument("target")
    p.set_defaults(fn=_check_hub, need="existing")

    p = sub.add_parser("set-password", help="set or remove the administrator password")
    p.add_argument("--clear", action="store_true", help="remove the password (open setup mode)")
    p.set_defaults(fn=_set_password, need="existing")

    args = parser.parse_args(argv)
    if not getattr(args, "fn", None):
        args = parser.parse_args(["serve", *(argv or sys.argv[1:])])
    if (need := getattr(args, "need", None)) and (problem := _database_problem(need)):
        print(problem, file=sys.stderr)
        return 1
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
