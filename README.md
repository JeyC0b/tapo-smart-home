# Tapo Smart-Home Dashboard

> A self-hosted web dashboard and automation server for **TP-Link Tapo / Kasa** smart-home devices.
> Control plugs, switches, bulbs, LED strips, fans and hubs, watch temperature / humidity sensors,
> motion detectors and door contacts, chart their history, and automate everything with rules and timers.

Built with **Python 3.11+**, **FastAPI**, **Jinja2 + Alpine.js**, **Tailwind CSS 4**, **MariaDB**
and **[python-kasa](https://github.com/python-kasa/python-kasa)**: one process, no build step at runtime.

| Home dashboard | Devices | Rules editor |
|---|---|---|
| ![Home](docs/home.png) | ![Devices](docs/devices.png) | ![Rules](docs/rules.png) |

## Features

| Area | Details |
|---|---|
| **Home dashboard** | Drag-and-drop grid on wide screens, rows of tiles on phones and tablets; devices, groups and widgets as tiles |
| **Devices** | Hub / network discovery, import, rename, rooms, hiding, online/offline tracking with the time last seen, energy monitoring |
| **Groups** | One button for many devices, shared brightness / colour / countdown controls |
| **Rules** | Device-metric and HTTP-API conditions combined with AND/OR, multi-step action chains with waits, time windows, priorities, dependencies ([who wins](#who-wins)) |
| **Timers** | One-shot and repeating, "on for N minutes", multi-device, skip one run, vacation / presence simulation, retries for devices that are briefly offline |
| **Widgets** | Device state, sensor, group toggle, HTTP/JSON value, label, spacer, divider, and **charts** |
| **Charts** | History of HTTP widget values (e.g. the outdoor temperature from a weather API) and of device metrics (temperature, humidity, power, share of time switched on); 6 h to 1 year, step back in time, night shading, min / max with their times |
| **Logs** | Filterable log viewer with auto-refresh |
| **Access** | One admin password; guests see the dashboard and may control only the devices (and groups of devices) you allow |
| **UI** | Light / dark theme, English and Czech |

## Architecture

```
Browser ── server-rendered pages (Jinja2) + Alpine.js, JSON REST API under /api/*
   │
   ▼
python -m tapo serve   (uvicorn + FastAPI, ONE long-running process)
   ├── aiomysql pool ── MariaDB (all tables prefixed app_)
   ├── python-kasa (in-process) ── Tapo / Kasa devices on the LAN
   └── background scheduler (asyncio tasks in the same process)
         • polls the hubs (interval from Settings, min 30 s) → app_devices + app_readings
         • evaluates the rules after every poll, rules with a time window also every minute
         • runs due timers                     (every 10 s)
         • refreshes HTTP widgets → app_history (every 15 s, per widget interval)
         • prunes old logs, readings, timer history and chart history (hourly)
```

The scheduler lives inside the web server process, so **exactly one instance** of the app may run
against a database. Two instances would poll and switch the devices twice.

## Requirements

| Dependency | Version |
|---|---|
| Python | 3.11 or newer |
| MariaDB | 10.6 or newer (MySQL does not know the `ADD COLUMN IF NOT EXISTS` of the migrations) |
| Node.js | only to rebuild the CSS after changing templates (not needed to run the app) |

Python packages are pinned in [`requirements.txt`](requirements.txt).

Timers, time windows and weekdays use the **local time of the server**, so set its time zone
(`timedatectl set-timezone Europe/Prague`). MariaDB must use the same one, which its default
(`time_zone = SYSTEM`) does. The Settings page warns when the browser is in another zone.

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
`SCHEDULER_ENABLED` and `CONSOLE_LOG_LEVEL`.

Everything else is edited on the **Settings** page and stored in the database: poll interval,
offline threshold, rule engine on/off, timer retry windows, how long readings, chart history, logs
and the timer history are kept, log level and default language.

### Development safety switches

`TAPO_DRY_RUN=1` runs every request in a database transaction that is rolled back, simulates all
device commands and does not start the scheduler. Use it to try the UI against a real database.
`TAPO_SIMULATE_DEVICES=1` only simulates the device commands. **Never enable either in production.**

## Who wins

When several things want a device to be in different states:

1. **Dependencies** ("while the heating is off, the pump must be off") overrule all rules.
2. Then the rule with the **higher priority**, and with the same priority **ON wins over OFF**. A rule
   that pauses between two runs (cooldown), or whose steps are still running, keeps its claim.
3. The **newest command wins** over timers: a timer that is still retrying an older command gives up
   when somebody, a rule or another timer has switched the device since. A plain "on" or "off", by hand,
   by a timer or by a rule, also ends whatever was only on or off for some minutes at that moment.

A condition whose device is offline, or whose HTTP source fails for more than 15 minutes past its cache
time, is left out and the others decide. Two rules that set the brightness (or the colour) of the same
lamp do not take turns: the one with the higher priority does it, then the older one.

"On for N minutes" starts again for as long as the rule stays true, unless its pause is longer than N
or the rule contains a wait: "on for 5 minutes, pause 60" runs for five minutes of every hour. "Toggle"
acts once, when the conditions become true.

"On, wait N minutes, off" is much the same as "on for N minutes". When several of them overlap, from rules
or timers, the device goes off when the last one ends, and it stays on when another rule wants it on. When
"on for an hour" and "off for an hour" overlap, it is in the end where it was before the first of them. A rule
that is not true any more still has its time, but only against rules with a lower priority. (A device that
is on already, and not only for some minutes, is left alone by "on for N minutes" of a rule. A light setting
after "on for N minutes" of the same lamp changes it while it is on, but never switches it on.)

Steps with waits ("pump on, wait 10 minutes, pump off") run in the memory of the app, but what a later
step reverses is stored as a timer first. The pump is switched off also when the app restarts, the
rule is changed or the device does not answer at that moment. (If a dependency or a stronger rule wants
it on just then, as soon as they no longer do.)

A **hidden device** has no tile and is not offered for selection. Groups, widgets, rules and timers that
already use it go on working. A device that the administrator has locked for guests also locks the
groups it belongs to.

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
averaged away. How long the data is kept is set under **Settings → Data retention**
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
`(set -a; . ../tapo.env; ../venv/bin/python -m tapo migrate)` in `app/`, install the unit (adjust user and paths), then put a
reverse proxy with HTTPS in front of it and set `COOKIE_SECURE=1`:

```nginx
location / {
    proxy_pass http://127.0.0.1:3000;
    proxy_set_header Host $http_host;          # with the port: requests from another origin are refused
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto $scheme;
    proxy_read_timeout 120s;                   # a network scan or reading many hubs takes a while
}
```

**Updating** to the current commit, from the repository root on the development machine:

```bash
git archive --format=tar HEAD | ssh root@SERVER /data/app/tapo/tapo-update.sh "$(git rev-parse --short HEAD) main"
```

[`tapo-update.sh`](deploy/tapo-update.sh) unpacks the tree next to the running version, builds a
new virtualenv only when `requirements.txt` changed, starts the new version in a dry-run sandbox
without the scheduler on port 3999 and then switches `tapo.service` over. If the new version does not answer within
60 s, the previous one is put back. When `db/` changed, it prints the migration SQL and stops:
review it and run the same command with `--migrate` added (the database is dumped to `backups/`
first). The script of version 2.0 needs a label of one word for that. Migrations run before the switch, so they must keep the running version working.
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
.venv/bin/python -m pytest                         # tests (no database, no devices needed)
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
├── rules.py            rule engine (rule_validation.py: what may be saved)
├── tasks.py            timers and countdowns
├── lights.py           light parameters fitted to what a lamp can do
├── device_refs.py      what uses a device, and what happens to it when the device is deleted
├── layout.py           free places on the home page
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
tests/                  pytest; test_engine.py runs rules and timers together on a virtual clock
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
