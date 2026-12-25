# Running it on a server

[← Back to the README](../README.md)

- [The simple way](#the-simple-way)
- [Windows](#windows)
- [Backups](#backups)
- [SQLite or MariaDB](#sqlite-or-mariadb)
- [With HTTPS and safe updates](#with-https-and-safe-updates)
- [Settings of the server](#settings-of-the-server)
- [Command line](#command-line)
- [Upgrading from version 1.x](#upgrading-from-version-1x)

The app is one process that contains the web server and the scheduler. There are two ways to run it for good:

- **The simple way:** one folder in your home directory. This is what the [README](../README.md#install) describes, and it is enough for most homes.
- **With HTTPS and safe updates:** a user of its own, nginx in front, and a script that tries out a new version before it switches over.

Both work with SQLite and with MariaDB.

## The simple way

`python3 install.py` leaves everything in one folder:

```
tapo-smart-home/
├── .venv/         the packages
├── .env           the database and the other settings from .env.example
└── data/          tapo.db with SQLite, and backups/
```

If it reports that the virtual environment cannot be created, install that part of Python first: `sudo apt install python3-venv` on Debian, Ubuntu and Raspberry Pi OS. Do not run it with `sudo`: the files should belong to you.

**Start with the computer.** `tapo service` prints a systemd unit for this folder and your user. Stop the app in the terminal first (Ctrl+C):

```bash
.venv/bin/python -m tapo service | sudo tee /etc/systemd/system/tapo.service
sudo systemctl enable --now tapo
```

systemd also starts the app again if it should ever crash. `journalctl -u tapo` shows its output, `sudo systemctl stop tapo` stops it.

**Update.** The installer can be run again at any time, also after an upgrade of the system that brought another version of Python. It keeps your settings, installs new packages and brings the tables up to date:

```bash
git pull
python3 install.py
sudo systemctl restart tapo
```

When an update changes the tables of an SQLite database, a copy is saved to `data/backups` first (the last 3 are kept). A MariaDB database you should [back up](#backups) yourself.

## Windows

Install [Python](https://www.python.org/downloads/) 3.11 or newer, download this repository with `git clone` or as a [ZIP file](https://github.com/JeyC0b/tapo-smart-home/archive/refs/heads/main.zip), and run in its folder:

```powershell
py install.py
.venv\Scripts\python -m tapo serve
```

In all other commands of this documentation, `.venv\Scripts\python` takes the place of `.venv/bin/python`. If Windows asks whether Python may be reached from the network, allow it for private networks. Otherwise only this computer can open the page.

To start the app with the computer, create a task in the *Task Scheduler*: at startup, run whether the user is logged on or not. The program is `.venv\Scripts\pythonw.exe` with its full path (it works without a window), the arguments are `-m tapo serve`, and *Start in* is the folder of the app. In the settings of the task, turn off *Stop the task if it runs longer than*.

To update, end the task, get the new version with `git pull` or unpack a new ZIP file over the folder (your settings and data are not part of it), run `py install.py` again and start the task.

## Backups

**SQLite:** this makes a copy in `data/backups`, or wherever you want it, also while the app is running:

```bash
.venv/bin/python -m tapo backup
.venv/bin/python -m tapo backup /mnt/usb/tapo.db
```

Do not just copy `data/tapo.db` while the app is running: the latest changes may still be in the file `tapo.db-wal` next to it. To go back to a copy, stop the app, delete `tapo.db`, `tapo.db-wal` and `tapo.db-shm` in `data/`, put the copy there as `tapo.db` and start the app.

**MariaDB:** `mariadb-dump --single-transaction tapo > tapo.sql`, and `mariadb tapo < tapo.sql` to go back.

A backup contains the login of your Tapo account in readable form. Keep it to yourself.

## SQLite or MariaDB

**SQLite** is a part of Python. The app creates its file when it starts. `DB_PATH` in `.env` can put it somewhere else, but only on a disk of the same computer: on a network share it does not work reliably.

**MariaDB** makes sense if you already run a server, and want to back up the data together with your other databases or read it from other programs. Version 10.6 or newer is needed; MySQL does not work. Create a database and a user for the app, for example in `sudo mariadb`:

```sql
CREATE DATABASE tapo CHARACTER SET utf8mb4;
CREATE USER 'tapo'@'localhost' IDENTIFIED BY 'a-strong-password';
GRANT ALL PRIVILEGES ON tapo.* TO 'tapo'@'localhost';
```

Then choose MariaDB when `install.py` asks. It wants to know the address of the server, the database, the user and the password, tries them out and creates the tables.

To choose again later, stop the app and run `.venv/bin/python -m tapo setup`. The app then starts with an empty database: the data is not taken over. It stays in the old one, and choosing that again brings it back.

## With HTTPS and safe updates

systemd starts the app as the user `tapo`, and nginx in front of it takes care of HTTPS.

```
/data/app/tapo/
├── app/              the files of one commit of this repository (.deployed names it)
├── venv/             virtualenv with requirements.txt
├── tapo.env          the database and the other settings from .env.example (root:tapo 0640)
├── data/             with SQLite: tapo.db, and backups/ with copies from before updates (the last 3)
├── tapo-update.sh    the update script (deploy/tapo-update.sh)
├── app.prev/         the previous version, for --rollback (venv.prev/ when the packages changed)
└── backups/          with MariaDB: dumps from before updates (the last 3)
```

These are the paths of the unit file and of the update script. If you prefer others, adjust the unit and set `TAPO_DIR` for the script.

### Installation

All commands are for root.

1. Create the user, and with SQLite the folder for the database. With MariaDB, create the database and its user as [described above](#sqlite-or-mariadb).

   ```bash
   useradd --system --home-dir /data/app/tapo --shell /usr/sbin/nologin tapo
   install -d -m 700 -o tapo -g tapo /data/app/tapo/data
   ```

2. Unpack the repository into `app/` and create the virtualenv next to it:

   ```bash
   cd /data/app/tapo
   python3 -m venv venv && venv/bin/pip install -r app/requirements.txt
   ```

3. Write `tapo.env`, and add `COOKIE_SECURE=1` when the app is served over HTTPS. With SQLite:

   ```
   DB_ENGINE=sqlite
   DB_PATH=/data/app/tapo/data/tapo.db
   ```

   With MariaDB:

   ```
   DB_ENGINE=mariadb
   DB_HOST=localhost
   DB_NAME=tapo
   DB_USER=tapo
   DB_PASSWORD=a-strong-password
   ```

4. Create the tables:

   ```bash
   chown root:tapo tapo.env && chmod 640 tapo.env
   cd /data/app/tapo/app
   runuser -u tapo -- sh -c 'set -a; . ../tapo.env; exec ../venv/bin/python -m tapo migrate'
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

### Updates

From the repository on the development machine, to its current commit:

```bash
git archive --format=tar HEAD | ssh root@SERVER /data/app/tapo/tapo-update.sh "$(git rev-parse --short HEAD) main"
```

[`tapo-update.sh`](../deploy/tapo-update.sh)

1. unpacks the files next to the running version, and builds a new virtualenv only when `requirements.txt` has changed;
2. brings the tables up to date. A SQLite file is copied to `data/backups` first if something is missing in it. With MariaDB the script prints the SQL and stops: read it, and run the same command with `--migrate` added to back up the database and change it;
3. starts the new version on port 3999 without the scheduler and without saving anything, to see whether it works;
4. switches `tapo.service` over. If the new version does not answer within 60 seconds, the previous one is put back.

The tables change while the previous version is still working, so a new version must not break it. For its backup of MariaDB the script expects the database to be called `tapo` and root to have access to it without a password, which is what MariaDB does by default on Debian.

To go back to the previous version later, run this on the server:

```bash
/data/app/tapo/tapo-update.sh --rollback
```

The script updates itself from `deploy/`. A changed unit file is only reported, so that you can check and install it yourself.

## Settings of the server

What the app needs before it can reach the database comes from environment variables, or from a file `.env` next to `pyproject.toml` (a real environment variable wins). [`.env.example`](../.env.example) lists them all: the database, `HOST` and `PORT`, `FORWARDED_ALLOW_IPS` and `COOKIE_SECURE` for a reverse proxy, `SCHEDULER_ENABLED` and `CONSOLE_LOG_LEVEL`.

Everything else is on the **Settings** page and stored in the database: language, administrator password, Tapo account, how often the devices are read, how long timers keep trying, how long readings, charts, logs and the history of timers are kept, and the log level.

The app has to run **exactly once** per database. Timers, time windows and weekdays follow the local time of the server (`timedatectl set-timezone Europe/Berlin`), and a MariaDB server has to use the same time zone, which its default (`time_zone = SYSTEM`) does. The Settings page warns when the browser is in another zone.

## Command line

```bash
python -m tapo serve [--host H] [--port P] [--access-log]   # web server and scheduler (the default command)
python -m tapo setup [--sqlite | --mariadb]                  # choose the database and prepare it
python -m tapo migrate [--dry-run]                           # create the tables or bring them up to date; safe to repeat
python -m tapo backup [file]                                 # copy the SQLite database
python -m tapo set-password [--clear]                        # set or remove the administrator password, for example a forgotten one
python -m tapo check-hub <id|ip>                             # read one hub or device, without switching anything
python -m tapo service                                       # print a systemd unit for this folder
```

Run them in the folder of the app with its Python, `.venv/bin/python`. In the setup with HTTPS they need the settings and the user `tapo`, as in step 4 of the [installation](#installation).

## Upgrading from version 1.x

Version 1 was written in SvelteKit and always used MariaDB. That database stays and is upgraded in place: rules, timers, widgets, devices, the administrator password and the logs all carry over.

1. Back up the database: `mysqldump tapo > tapo-before-2.0.sql`.
2. **Stop the old Node process first** (`systemctl stop tapo`). Two servers would both read and switch the devices.
3. Install the new app as described above, with MariaDB and the same `DB_*` values.
4. Review the changes with `python -m tapo migrate --dry-run`, then run `python -m tapo migrate`.
5. Start the service. The folder `python-libs/` and `scripts/kasa_bridge.py` are not needed any more.
