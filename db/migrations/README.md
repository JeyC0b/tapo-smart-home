# Database migrations

These are for MariaDB. A SQLite file is brought up to date from `db/sqlite/schema.sql` whenever the app starts.

`python -m tapo migrate` applies `db/schema.sql` (fresh installs) and then every
`v*.sql` file here in version order, **every time it runs**. There is no bookkeeping
table, so each file must be safe to re-run:

- `CREATE TABLE IF NOT EXISTS`, `ADD COLUMN IF NOT EXISTS`, `CREATE INDEX IF NOT EXISTS`;
- `INSERT IGNORE` / `ON DUPLICATE KEY UPDATE v = v` for default settings;
- one-off data changes guarded by a flag in `app_settings` (see v8) or by a `WHERE` that
  matches only rows still needing the change (see v13).

Migrations run before the new version of the app starts, so they must also keep the running
one working: add columns with defaults, do not rename or drop what it still reads.

ENUM columns: an `ALTER TABLE … MODIFY … ENUM(…)` from an old file lists fewer values
than the column has today. The runner rewrites such a statement to keep every current
value (`tapo/migrate.py: never_narrow_enum`), because MariaDB outside strict SQL mode
would otherwise blank every row holding a dropped value. Still: when adding a value,
list **all** values in the new migration and also update `db/schema.sql`. (`tests/test_migrate.py`
checks that no file here can drop a value of the current schema.)

```bash
python -m tapo migrate --dry-run   # print the statements, execute nothing
python -m tapo migrate             # apply
python -m tapo migrate --only v13  # a single file
```
