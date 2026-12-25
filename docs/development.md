# Development

[← Back to the README](../README.md)

- [How it works](#how-it-works)
- [Trying it safely](#trying-it-safely)
- [Tests](#tests)
- [Database](#database)
- [Building the CSS](#building-the-css)
- [Project layout](#project-layout)
- [A new kind of chart data](#a-new-kind-of-chart-data)
- [Security in the code](#security-in-the-code)

Python 3.11+, FastAPI, Jinja2 and Alpine.js, Tailwind CSS 4, SQLite or MariaDB, and [python-kasa](https://github.com/python-kasa/python-kasa). There is no build step at runtime: the CSS and Alpine.js are part of the repository.

## How it works

```
Browser ── pages rendered on the server (Jinja2) + Alpine.js, JSON API under /api/*
   │
   ▼
python -m tapo serve   (uvicorn + FastAPI, ONE long-running process)
   ├── db.py         ── a SQLite file or a MariaDB server (all tables start with app_)
   ├── python-kasa   ── Tapo and Kasa devices in the local network
   └── scheduler (asyncio tasks in the same process)
         • reads the hubs and devices that are due → app_devices, app_readings
         • evaluates the rules after every reading, those with a time window also every minute
         • runs due timers                         (every 10 s)
         • refreshes HTTP widgets → app_history    (every 15 s, as often as each widget wants)
         • deletes old logs, readings, timers and chart values (every hour)
```

The scheduler lives inside the web server, so **exactly one instance** may run against a database. Two would read and switch the devices twice.

## Trying it safely

```bash
.venv/bin/pip install -r requirements-dev.txt
TAPO_DRY_RUN=1 .venv/bin/python -m tapo serve
```

- `TAPO_DRY_RUN=1` runs every request in a database transaction that is rolled back, only pretends to send commands to the devices and does not start the scheduler. With it you can try the pages on a real database.
- `TAPO_SIMULATE_DEVICES=1` only pretends to send commands. Everything else is real, including the scheduler.

**Never use either of them in production.**

## Tests

```bash
.venv/bin/python -m pytest                       # needs neither a database server nor devices
.venv/bin/python -m ruff check tapo tests install.py
```

`tests/test_engine.py` runs rules, timers and the scheduler together in a simulated home. Its clock is virtual, so a day takes about a second. `tests/test_app_sqlite.py` sets up a home through the API and opens every page. Both use SQLite, in memory or in a temporary folder, never the database of the app.

`tests/test_chart.py` runs the chart script in Node.js and is skipped where that is not installed.

## Database

The app talks to the database only through the few functions of [`tapo/db.py`](../tapo/db.py). Behind them is [`db_sqlite.py`](../tapo/db_sqlite.py) or [`db_mariadb.py`](../tapo/db_mariadb.py), as `DB_ENGINE` says.

- **Statements are written for MariaDB.** `db_sqlite.translate()` puts what SQLite spells differently into its words: `%s`, `INSERT IGNORE`, `ON DUPLICATE KEY UPDATE`, `FOR UPDATE`, `UNIX_TIMESTAMP()` and a few more. The tests run on SQLite, so a statement that it does not understand fails there. Try a new one on MariaDB as well.
- **Values are the same with both:** `DATETIME` as local time without a zone, `TIME` as `HH:MM:SS`, `DECIMAL` as a float, JSON as text. Lists of names are sorted, and logs are searched, without regard to case and accents.
- **SQLite checks less.** It stores any text in a column that is an `ENUM` or a `VARCHAR(64)` in MariaDB. The app has to refuse or shorten values itself, and does.

A change of the tables goes to three places, and `tests/test_schema.py` compares the first two:

1. `db/schema.sql`, for new installations with MariaDB;
2. `db/sqlite/schema.sql`. A SQLite file gets the tables, columns and indexes that it lacks when the app starts;
3. a new file in `db/migrations/`, for existing installations with MariaDB (see the [README](../db/migrations/README.md) there).

## Building the CSS

`tapo/static/css/app.css` is built with Tailwind CSS from [`frontend/app.css`](../frontend/app.css). You need Node.js only when a template or script uses a new utility class:

```bash
cd frontend && npm ci && npm run build      # or: npm run watch:css
```

`npm run build` also copies Alpine.js to `tapo/static/vendor/`.

## Project layout

```
tapo/
├── __main__.py         command line (serve, setup, migrate, backup, set-password, check-hub, service)
├── setup.py            choosing the database
├── config.py           environment / .env (settings.py: what is stored in the database)
├── db.py               the functions for the database (db_sqlite.py, db_mariadb.py: what is behind them)
├── kasa_service.py     python-kasa: finding, reading and switching devices
├── poller.py           readings into app_devices / app_readings, commands
├── scheduler.py        background loops
├── rules.py            rule engine (rule_validation.py: what may be saved)
├── tasks.py            timers and countdowns
├── lights.py           light settings fitted to what a lamp can do
├── device_refs.py      what uses a device, and what happens to it when the device is deleted
├── layout.py           free places on the dashboard
├── history.py          chart data
├── widget_cache.py     values of HTTP widgets
├── net_guard.py        fetching addresses that users have entered
├── auth.py             administrator password, sessions, what guests may do
├── migrate.py          creates and upgrades the tables of MariaDB
├── sqlite_file.py      creates the SQLite file, brings it up to date and copies it
├── logger.py           log in the console and on the Logs page
├── i18n/               en.json, cs.json
├── web/                FastAPI app, pages, JSON API (web/api/*)
├── templates/          Jinja2 pages and partials (Alpine.js components)
└── static/             js/, css/app.css (built), vendor/alpine.min.js
install.py              installs the packages and calls `tapo setup`
db/schema.sql           tables for MariaDB
db/migrations/          upgrades for MariaDB, safe to repeat (see the README there)
db/sqlite/schema.sql    tables for SQLite
frontend/               source of the CSS and its build
tests/                  pytest; engine_sim.py is the simulated home
deploy/                 systemd unit, update script for the server
docs/                   this documentation and its pictures
```

## A new kind of chart data

Chart data comes from the sources in `SOURCES` of [`tapo/history.py`](../tapo/history.py). A source describes a series (name, unit, decimals) and returns its points, already grouped into at most about 400 of them.

## Security in the code

- All values reach the database as parameters, never as part of the SQL.
- Addresses of HTTP widgets and rules may only use http(s). They are refused when they lead to a private, loopback or link-local address. That is checked for every redirect and again when the connection is made.
- Requests that change something are refused when they come from a page of another origin.
- The administrator password is stored as a salted scrypt hash, and after 10 wrong attempts an address has to wait for 15 minutes.
- `auth.py` decides what guests may do: every request that changes something needs the administrator unless it is listed there.
