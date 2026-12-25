# Running it on a server

[← Back to the README](../README.md)

- [Layout](#layout)
- [New installation](#new-installation)
- [Settings of the server](#settings-of-the-server)
- [Updating](#updating)
- [Command line](#command-line)
- [Upgrading from version 1.x](#upgrading-from-version-1x)

The app is one process that contains the web server and the scheduler. systemd starts it as the user `tapo`, and nginx in front of it takes care of HTTPS.

## Layout

```
/data/app/tapo/
├── app/              the files of one commit of this repository (.deployed names it)
├── venv/             virtualenv with requirements.txt
├── tapo.env          DB_* and the other settings from .env.example (root:tapo 0640)
├── tapo-update.sh    the update script (deploy/tapo-update.sh)
├── app.prev/         the previous version, for --rollback (venv.prev/ when the packages changed)
└── backups/          database dumps taken before migrations (the last 3)
```

These are the paths of the unit file and of the update script. If you prefer others, adjust the unit and set `TAPO_DIR` for the script.

## New installation

1. Create the database and its user as described in the [README](../README.md#install).
2. Unpack the repository into `app/` and create the virtualenv next to it:

   ```bash
   cd /data/app/tapo
   python3 -m venv venv && venv/bin/pip install -r app/requirements.txt
   ```

3. Write `tapo.env` with at least the `DB_*` values, and `COOKIE_SECURE=1` when the app is served over HTTPS.
4. Create the tables:

   ```bash
   cd /data/app/tapo/app
   (set -a; . ../tapo.env; ../venv/bin/python -m tapo migrate)
   ```

5. Install [`deploy/tapo.service`](../deploy/tapo.service), after adjusting its user and paths if necessary:

   ```bash
   install -m 644 deploy/tapo.service /etc/systemd/system/
   systemctl daemon-reload && systemctl enable --now tapo
   ```

6. Put a web server with HTTPS in front of it, for example nginx:

   ```nginx
   location / {
       proxy_pass http://127.0.0.1:3000;
       proxy_set_header Host $http_host;          # with the port: requests from another origin are refused
       proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
       proxy_set_header X-Forwarded-Proto $scheme;
       proxy_read_timeout 120s;                   # a network scan or reading many hubs takes a while
   }
   ```

7. For updates, copy the script to its place: `install -m 700 deploy/tapo-update.sh /data/app/tapo/`.

`GET /healthz` answers with status 200 as long as the app reaches its database, and with the running version. It suits any monitoring.

## Settings of the server

What the app needs before it can reach the database comes from environment variables, or from a file `.env` next to `pyproject.toml` (a real environment variable wins). [`.env.example`](../.env.example) lists them all: the connection to the database, `HOST` and `PORT`, `FORWARDED_ALLOW_IPS` and `COOKIE_SECURE` for a reverse proxy, `SCHEDULER_ENABLED` and `CONSOLE_LOG_LEVEL`.

Everything else is on the **Settings** page and stored in the database: language, administrator password, Tapo account, how often the devices are read, how long timers keep trying, how long readings, charts, logs and the history of timers are kept, and the log level.

The app has to run **exactly once** per database. Timers, time windows and weekdays follow the local time of the server (`timedatectl set-timezone Europe/Berlin`), and MariaDB has to use the same time zone, which its default (`time_zone = SYSTEM`) does. The Settings page warns when the browser is in another zone.

## Updating

From the repository on the development machine, to its current commit:

```bash
git archive --format=tar HEAD | ssh root@SERVER /data/app/tapo/tapo-update.sh "$(git rev-parse --short HEAD) main"
```

[`tapo-update.sh`](../deploy/tapo-update.sh)

1. unpacks the files next to the running version, and builds a new virtualenv only when `requirements.txt` has changed;
2. prints the SQL and stops when the database changes. Read it, and run the same command with `--migrate` added: the database is then saved to `backups/` and migrated;
3. starts the new version on port 3999 without the scheduler and without saving anything, to see whether it works;
4. switches `tapo.service` over. If the new version does not answer within 60 seconds, the previous one is put back.

Migrations run while the previous version is still working, so they must not break it. For its backup the script expects the database to be called `tapo` and root to have access to it without a password, which is what MariaDB does by default on Debian.

To go back to the previous version later, run this on the server:

```bash
/data/app/tapo/tapo-update.sh --rollback
```

The script updates itself from `deploy/`. A changed unit file is only reported, so that you can check and install it yourself.

## Command line

```bash
python -m tapo serve [--host H] [--port P] [--access-log]   # web server and scheduler (the default command)
python -m tapo migrate [--only v13] [--dry-run]              # create or upgrade the tables; safe to repeat
python -m tapo check-hub <id|ip>                             # read one hub or device, without switching anything
python -m tapo set-password [--clear]                        # set or remove the administrator password, for example a forgotten one
```

On the server, run them in `app/` with the settings loaded, as in step 4 above.

## Upgrading from version 1.x

Version 1 was written in SvelteKit. The database stays and is upgraded in place: rules, timers, widgets, devices, the administrator password and the logs all carry over.

1. Back up the database: `mysqldump tapo > tapo-before-2.0.sql`.
2. **Stop the old Node process first** (`systemctl stop tapo`). Two servers would both read and switch the devices.
3. Install the new app as described above, with the same `DB_*` values.
4. Review the changes with `python -m tapo migrate --dry-run`, then run `python -m tapo migrate`.
5. Start the service. The folder `python-libs/` and `scripts/kasa_bridge.py` are not needed any more.
