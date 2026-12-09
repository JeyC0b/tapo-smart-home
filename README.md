# Tapo Smart-Home Dashboard

> A self-hosted web dashboard and automation server for **TP-Link Tapo / Kasa** smart-home devices.
> Control plugs, switches, bulbs, LED strips, fans and hubs, watch temperature / humidity sensors,
> motion detectors and door contacts, chart their history, and automate everything with rules and timers.

Built with **Python 3.11+**, **FastAPI**, **Jinja2 + Alpine.js**, **Tailwind CSS 4**, **MySQL / MariaDB**
and **[python-kasa](https://github.com/python-kasa/python-kasa)**: one process, no build step at runtime.

| Home dashboard | Devices | Rules editor |
|---|---|---|
| ![Home](docs/home.png) | ![Devices](docs/devices.png) | ![Rules](docs/rules.png) |

## Features

| Area | Details |
|---|---|
| **Home dashboard** | Drag-and-drop grid on desktop, stacked list on mobile; devices, groups and widgets as tiles |
| **Devices** | Hub / network discovery, import, rename, rooms, sticky online/offline tracking, energy monitoring |
| **Groups** | One button for many devices, shared brightness / colour / countdown controls |
| **Rules** | Device-metric and HTTP-API conditions combined with AND/OR, multi-step action chains with waits, priorities, dependencies; ON wins over OFF |
| **Timers** | One-shot and repeating, "on for N minutes", multi-device, vacation / presence simulation, retries for devices that are briefly offline |
| **Widgets** | Device state, sensor, group toggle, HTTP/JSON value, label, spacer, divider, and **charts** |
| **Charts** | History of HTTP widget values (e.g. the outdoor temperature from a weather API) and of device metrics (temperature, humidity, power, share of time switched on); 6 h to 1 year, step back in time, night shading, min / max with their times |
| **Logs** | Filterable log viewer with auto-refresh |
| **Access** | One admin password; guests see the dashboard and may control only the devices you allow |
| **UI** | Light / dark theme, English and Czech |

## Architecture

```
Browser ── server-rendered pages (Jinja2) + Alpine.js, JSON REST API under /api/*
   │
   ▼
python -m tapo serve   (uvicorn + FastAPI, ONE long-running process)
   ├── aiomysql pool ── MySQL / MariaDB (all tables prefixed app_)
   ├── python-kasa (in-process) ── Tapo / Kasa devices on the LAN
   └── background scheduler (asyncio tasks in the same process)
         • polls the hubs (interval from Settings, min 30 s) → app_devices + app_readings
         • evaluates the rules after every poll
         • runs due timers                     (every 10 s)
         • refreshes HTTP widgets → app_history (every 15 s, per widget interval)
         • prunes old logs, readings and chart history (hourly)
```

The scheduler lives inside the web server process, so **exactly one instance** of the app may run
against a database. Two instances would poll and switch the devices twice.

## Requirements

| Dependency | Version |
|---|---|
| Python | 3.11 or newer |
| MySQL / MariaDB | 8.0 / 10.6 or newer |
| Node.js | only to rebuild the CSS after changing templates (not needed to run the app) |

Python packages are pinned in [`requirements.txt`](requirements.txt).

## Installation

```bash
git clone https://github.com/YOUR_USERNAME/tapo-smart-home.git
cd tapo-smart-home
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
cp .env.example .env        # then edit the DB_* values
```

Create the database and a user for the app:

```sql
CREATE DATABASE tapo CHARACTER SET utf8mb4;
CREATE USER 'tapo'@'localhost' IDENTIFIED BY 'a-strong-password';
GRANT ALL PRIVILEGES ON tapo.* TO 'tapo'@'localhost';
```

Create or upgrade the tables, then start the server:

```bash
.venv/bin/python -m tapo migrate          # safe to re-run; --dry-run only prints the SQL
.venv/bin/python -m tapo serve            # http://localhost:3000
```

First run in the browser:

1. A setup dialog asks for an **admin password**.
2. **Settings**: enter the Tapo account e-mail and password once (used for discovery and new hubs).
3. **Devices**: scan the network and add the hubs and devices it finds (or add one by its IP address),
   then rename them and assign rooms.
4. Optionally create **Groups**, **Rules**, **Timers** and **Widgets**, then arrange the **Home** tiles.

## Command line

```bash
python -m tapo serve [--host H] [--port P] [--access-log]   # web server + scheduler (default command)
python -m tapo migrate [--only v13] [--dry-run]              # schema + migrations
python -m tapo check-hub <id|ip>                             # read-only connection test of a hub
python -m tapo set-password [--clear]                        # set or remove the admin password
```

## Configuration

All settings are environment variables, optionally read from `.env` next to `pyproject.toml`
(a real environment variable wins). See [`.env.example`](.env.example) for the full list:
the database connection, `HOST` / `PORT`, `FORWARDED_ALLOW_IPS` and `COOKIE_SECURE` for a reverse proxy,
`SCHEDULER_ENABLED`, `POLL_INTERVAL_SECONDS` (a fallback; the value saved in **Settings** wins) and
`CONSOLE_LOG_LEVEL`.

Everything else is edited on the **Settings** page and stored in the database: poll interval,
offline threshold, rule engine on/off, timer retry windows, how long readings and chart history
are kept, log level and default language.

### Development safety switches

`TAPO_DRY_RUN=1` runs every request in a database transaction that is rolled back, simulates all
device commands and does not start the scheduler. Use it to try the UI against a real database.
`TAPO_SIMULATE_DEVICES=1` only simulates the device commands. **Never enable either in production.**

## Charts

Create a widget of type **Chart (history)** on the **Widgets** page, or click the chart button
of an HTTP widget, and add up to six series:

- **HTTP widget**: every refresh of the widget stores its numeric value (at most once a minute)
  in `app_history`. This happens on the server, also when nobody has the page open. Untick
  *Record values for charts* in the HTTP widget to opt out. The history of a widget starts with
  its first refresh by this version of the app.
- **Device metric**: temperature, humidity, power or the share of time switched on, taken from
  the regular device polling (`app_readings`).

The chart aggregates in SQL into at most about 400 buckets (5 minutes for 24 h, 30 minutes for
7 days, and so on). It keeps the minimum and maximum of every bucket, so night lows are never
averaged away. How long the data is kept is set under **Settings → History & charts**
(defaults: 30 days of device readings, 365 days of HTTP widget values; `0` keeps everything).

New kinds of data plug into `tapo/history.py` (`SOURCES`): a source describes a series
(name, unit, decimals) and returns its bucketed points.

## Production deployment

The app runs as the systemd unit [`deploy/tapo.service`](deploy/tapo.service) (user `tapo`, one
process, behind nginx with HTTPS) in this layout:

```
/data/app/tapo/
├── app/              an export of one commit of this repository (.deployed names it)
├── venv/             virtualenv with requirements.txt
├── tapo.env          DB_* and the other settings from .env.example (root:tapo 0640)
├── tapo-update.sh    the update script (deploy/tapo-update.sh)
├── app.prev/         the previous version, for --rollback (venv.prev/ when the packages changed)
└── backups/          database dumps taken before migrations (the last 3)
```

**New installation:** unpack the repository into `app/`, create the virtualenv
(`python3 -m venv venv && venv/bin/pip install -r app/requirements.txt`), write `tapo.env`, run
`venv/bin/python -m tapo migrate` from `app/`, install the unit (adjust user and paths), then put a
reverse proxy with HTTPS in front of it and set `COOKIE_SECURE=1`:

```nginx
location / {
    proxy_pass http://127.0.0.1:3000;
    proxy_set_header Host $host;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto $scheme;
}
```

**Updating** to the current commit, from the repository root on the development machine:

```bash
git archive --format=tar HEAD | ssh root@SERVER /data/app/tapo/tapo-update.sh "$(git rev-parse --short HEAD) main"
```

[`tapo-update.sh`](deploy/tapo-update.sh) unpacks the tree next to the running version, builds a
new virtualenv only when `requirements.txt` changed, starts the new version in a dry-run sandbox
on port 3999 and then switches `tapo.service` over. If the new version does not answer within
60 s, the previous one is put back. When `db/` changed, it prints the migration SQL and stops:
review it and run the same command with `--migrate` added (the database is dumped to `backups/`
first). Migrations run before the switch, so they must keep the running version working.
`tapo-update.sh --rollback` on the server switches back to the previous version. The script
updates itself from `deploy/`; a changed unit file is only reported, install it by hand.

### Upgrading from the SvelteKit version (1.x)

The database is shared and upgraded in place. Rules, timers, widgets, devices, the admin
password (same scrypt format) and the logs all carry over.

1. Back up the database (`mysqldump tapo > tapo-before-2.0.sql`).
2. **Stop the old Node process first** (`systemctl stop tapo`). Two servers would both poll and
   switch the devices.
3. Install the Python app as above, with the same `DB_*` values in `.env`.
4. Run `python -m tapo migrate --dry-run` to review the SQL, then `python -m tapo migrate`.
   This adds the `chart` widget type and the `app_history` table, and repairs divider widgets
   whose type was blanked by an earlier re-run of an old migration.
5. Start the service. The app no longer needs the vendored `python-libs/` folder or `scripts/kasa_bridge.py`.

## Development

```bash
.venv/bin/pip install -r requirements-dev.txt
TAPO_DRY_RUN=1 .venv/bin/python -m tapo serve      # safe UI testing
.venv/bin/python -m pytest                         # unit tests (no database needed)
.venv/bin/python -m ruff check tapo tests          # lint
```

The CSS is built with Tailwind CSS 4 from [`frontend/app.css`](frontend/app.css). The result
(`tapo/static/css/app.css`) is committed, so Node.js is only needed when templates or scripts
start using new utility classes:

```bash
cd frontend && npm ci && npm run build      # or: npm run watch:css
```

The same `npm run build` also copies Alpine.js to `tapo/static/vendor/`.

### Project layout

```
tapo/
├── __main__.py         command line (serve, migrate, check-hub, set-password)
├── config.py           environment / .env
├── db.py               aiomysql pool, transactions, dry-run scope
├── kasa_service.py     python-kasa: discovery, status snapshots, commands
├── poller.py           polling into app_devices / app_readings, command paths
├── scheduler.py        background loops (poll, rules, timers, widgets, retention)
├── rules.py            rule engine
├── tasks.py            timers
├── history.py          chart series
├── widget_cache.py     HTTP widget values
├── net_guard.py        SSRF-safe fetching of user-supplied URLs
├── auth.py             admin password, sessions, which requests guests may make
├── migrate.py          schema + migrations runner
├── i18n/               en.json, cs.json
├── web/                FastAPI app, page routes, REST API (web/api/*)
├── templates/          Jinja2 pages and partials (Alpine.js components)
└── static/             js/, css/app.css (built), vendor/alpine.min.js
db/schema.sql           fresh install
db/migrations/          upgrades (idempotent)
frontend/               Tailwind source and build scripts
tests/                  pytest unit tests
deploy/                 systemd unit, server update script
```

## Security notes

- Tapo credentials are stored per hub in the database, never in source code or `.env`.
- All database queries are parameterised.
- URLs of HTTP widgets and rule HTTP sources may only use http(s). They are refused when they
  resolve to private, loopback or link-local addresses (SSRF protection, checked again on every redirect).
- Before an admin password is set everything is open (first-run state). Afterwards guests see
  only the dashboard and may control the devices that allow guest control; hubs, the Tapo account,
  rules, timers and widget definitions are admin-only.
- Serve the app behind HTTPS and keep `.env` readable by the service user only.

## License

[MIT](LICENSE)
