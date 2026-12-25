#!/bin/bash
# Update the tapo app on the server to a new version of this repository.
#
# From the repository root on the development machine:
#   git archive --format=tar HEAD | ssh root@SERVER /data/app/tapo/tapo-update.sh "$(git rev-parse --short HEAD) main"
#   ... tapo-update.sh "<label>" --migrate    when the version changes db/ (see below)
# (ssh passes the command as one line, so the words of the label arrive one by one: that is fine.)
# On the server:
#   /data/app/tapo/tapo-update.sh --rollback  switch back to the previous version (app.prev/)
#
# Steps: unpack the tar into app.new/; build a new virtualenv only when requirements.txt changed;
# when db/ changed, print the migration SQL and stop, or with --migrate back up the database and
# migrate (a SQLite file is copied and brought up to date without asking; both happen before the
# switch, so they must keep the running version working); start
# the new version in a dry-run sandbox on port 3999; then stop tapo.service, keep the running
# version as app.prev/ (venv.prev/), switch and start. When the new version does not answer within
# 60 s, the previous one is put back automatically.
set -euo pipefail

T=${TAPO_DIR:-/data/app/tapo}
UNIT=tapo.service
setting() { sed -nE "s/^[[:space:]]*$1[[:space:]]*=[[:space:]\"']*([^[:space:]\"']+).*/\1/p" "$T/tapo.env" 2> /dev/null | tail -n 1 || true; }
PORT=$(setting PORT)
ADDR=$(setting HOST) # the app listens on this address only
case ${ADDR:-0.0.0.0} in 0.0.0.0) ADDR=127.0.0.1 ;; ::) ADDR=[::1] ;; *:*) ADDR=[$ADDR] ;; esac
URL=http://$ADDR:${PORT:-3000}/healthz # 200 only when the app reaches its database
ENGINE=$(setting DB_ENGINE)
ENGINE=${ENGINE,,} # sqlite; MariaDB otherwise
TEST_PORT=3999

say() { printf '%s %s\n' "$(date +%T)" "$*" || true; }
trap 'say "tapo-update.sh failed at line $LINENO: check $T and systemctl status $UNIT (--rollback switches back)"' ERR

answers() { # answers <url> <seconds>
	local i
	for ((i = 0; i < $2; i++)); do
		curl -fs -o /dev/null --max-time 5 "$1" && return 0
		sleep 1
	done
	return 1
}

switch_back() { # put app.prev/ (and venv.prev/) back and start the unit
	trap '' PIPE HUP
	systemctl stop "$UNIT" || true
	rm -rf "$T/app.failed" "$T/venv.failed"
	mv "$T/app" "$T/app.failed"
	mv "$T/app.prev" "$T/app"
	if [ -d "$T/venv.prev" ]; then
		mv "$T/venv" "$T/venv.failed"
		mv "$T/venv.prev" "$T/venv"
	fi
	systemctl start "$UNIT"
}

exec 9> /run/tapo-update.lock
flock -n 9 || { echo "Another tapo-update.sh is running."; exit 1; }

if [ "${1:-}" = --rollback ]; then
	[ -d "$T/app.prev" ] || { echo "There is no previous version ($T/app.prev)."; exit 1; }
	say "switching back to: $(cat "$T/app.prev/.deployed" 2> /dev/null || echo app.prev)"
	switch_back
	if answers "$URL" 60; then say "the previous version runs"; exit 0; fi
	say "the previous version does not answer either: journalctl -u $UNIT"
	exit 1
fi

LABEL=
MIGRATE=
for arg in "$@"; do
	if [ "$arg" = --migrate ]; then MIGRATE=--migrate; else LABEL="${LABEL:+$LABEL }$arg"; fi
done
if [ -z "$LABEL" ] || [ -t 0 ]; then
	echo "usage: git archive --format=tar HEAD | $0 <label> [--migrate]"
	echo "       $0 --rollback"
	exit 2
fi

umask 022
rm -rf "$T/app.new" "$T/venv.new"
mkdir "$T/app.new"
tar -x --no-same-owner --no-same-permissions -C "$T/app.new"
if [ ! -f "$T/app.new/tapo/__main__.py" ] || [ ! -f "$T/app.new/requirements.txt" ]; then
	rm -rf "$T/app.new"
	echo "The tar does not contain the tapo app."
	exit 1
fi
printf '%s deployed %s\n' "$LABEL" "$(date -Iseconds)" > "$T/app.new/.deployed"
say "unpacked $LABEL"

PY=$T/venv/bin/python
if ! cmp -s "$T/app/requirements.txt" "$T/app.new/requirements.txt"; then
	say "requirements.txt changed: building a new virtualenv"
	python3 -m venv "$T/venv.new"
	"$T/venv.new/bin/python" -m pip install -q --disable-pip-version-check -r "$T/app.new/requirements.txt"
	PY=$T/venv.new/bin/python
fi
"$PY" -m compileall -q "$T/app.new/tapo"

# the same sandbox as tapo.service
SANDBOX=(--uid=tapo --gid=tapo -p EnvironmentFile="$T/tapo.env" -p WorkingDirectory="$T/app.new"
	-p PrivateTmp=yes -p ProtectSystem=strict -p ReadWritePaths="-$T/data" -p ProtectHome=yes -p NoNewPrivileges=yes
	-E PYTHONDONTWRITEBYTECODE=1)

if [ "$ENGINE" = sqlite ]; then
	# Adds what is missing in the file, if anything, after making a copy: nothing to confirm.
	systemd-run --quiet --wait --pipe --collect "${SANDBOX[@]}" "$PY" -m tapo migrate
elif ! diff -rq -x "*.md" -x sqlite "$T/app/db" "$T/app.new/db" > /dev/null 2>&1; then
	if [ "$MIGRATE" != --migrate ]; then
		systemd-run --quiet --wait --pipe --collect "${SANDBOX[@]}" "$PY" -m tapo migrate --dry-run | tail -n 60
		rm -rf "$T/app.new" "$T/venv.new"
		say "This version changes the database (db/). Check the SQL above, then run again with --migrate."
		exit 3
	fi
	mkdir -p -m 700 "$T/backups"
	dump=$T/backups/db-before-$(date +%Y-%m-%d-%H%M%S).sql.gz
	mariadb-dump --single-transaction --routines --triggers tapo | gzip > "$dump"
	chmod 600 "$dump"
	find "$T/backups" -name 'db-before-*.sql.gz' -printf '%T@ %p\n' | sort -rn | tail -n +4 | cut -d' ' -f2- | xargs -r rm -f
	say "database backed up to $dump, migrating"
	systemd-run --quiet --wait --pipe --collect "${SANDBOX[@]}" "$PY" -m tapo migrate
fi

if curl -fs -o /dev/null --max-time 2 "http://127.0.0.1:$TEST_PORT/"; then
	rm -rf "$T/app.new" "$T/venv.new"
	say "Port $TEST_PORT is already in use: nothing was switched."
	exit 1
fi
say "test start of the new version (dry run, port $TEST_PORT)"
systemctl reset-failed tapo-update-test.service 2> /dev/null || true
# `env`, not -E: a value in tapo.env would win over -E, and a second scheduler would switch the devices too.
systemd-run --quiet --collect --unit=tapo-update-test "${SANDBOX[@]}" \
	/usr/bin/env TAPO_DRY_RUN=1 SCHEDULER_ENABLED=0 "$PY" -m tapo serve --host 127.0.0.1 --port "$TEST_PORT"
started=0
if answers "http://127.0.0.1:$TEST_PORT/healthz" 30 && answers "http://127.0.0.1:$TEST_PORT/" 5; then
	case $(curl -fs --max-time 5 "http://127.0.0.1:$TEST_PORT/healthz") in
		*'"scheduler":false'*) started=1 ;;
		*) say "the test instance runs a scheduler: stopping it" ;;
	esac
fi
systemctl stop tapo-update-test.service 2> /dev/null || true
if [ "$started" != 1 ]; then
	journalctl -u tapo-update-test.service -n 30 --no-pager -o cat || true
	rm -rf "$T/app.new" "$T/venv.new"
	say "The new version did not start: nothing was switched."
	exit 1
fi

say "switching $UNIT to $LABEL"
trap '' PIPE HUP # from here on the script goes on when the ssh connection ends: switching back must not depend on a listener
systemctl stop "$UNIT"
rm -rf "$T/app.prev" "$T/venv.prev"
mv "$T/app" "$T/app.prev"
mv "$T/app.new" "$T/app"
if [ -d "$T/venv.new" ]; then
	mv "$T/venv" "$T/venv.prev"
	mv "$T/venv.new" "$T/venv"
fi
systemctl start "$UNIT" || true # if that fails, the app does not answer either
if ! answers "$URL" 60; then
	journalctl -u "$UNIT" -n 30 --no-pager -o cat || true
	say "The new version does not answer: switching back."
	switch_back
	if answers "$URL" 60; then say "The previous version runs again."; else say "The previous version does not answer either."; fi
	exit 1
fi
say "done: $(cat "$T/app/.deployed")"

if ! cmp -s "$T/app/deploy/tapo-update.sh" "$T/tapo-update.sh"; then
	install -m 700 "$T/app/deploy/tapo-update.sh" "$T/tapo-update.sh"
	say "tapo-update.sh updated from this version"
fi
if ! cmp -s "$T/app/deploy/tapo.service" "/etc/systemd/system/$UNIT"; then
	say "Note: deploy/tapo.service differs from the installed unit. After checking it:"
	echo "  install -m 644 $T/app/deploy/tapo.service /etc/systemd/system/ && systemctl daemon-reload && systemctl restart $UNIT"
fi
