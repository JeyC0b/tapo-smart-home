-- =====================================================================
-- The tables for SQLite. The same as db/schema.sql for MariaDB, which has the comments on the columns;
-- tests/test_schema.py compares the two.
--
-- Used for a new file, and to bring an older one up to date: tables, columns and indexes that are missing
-- are added (tapo/migrate.py). A new column needs a constant as its default, or it must allow NULL.
--
-- The declared types DATETIME ('YYYY-MM-DD HH:MM:SS', local time) and TIME tell tapo/db_sqlite.py how to
-- read a value. AUTOINCREMENT: an id is never given out twice. A running rule notices by the ids of its
-- steps that it was saved again.
-- =====================================================================

-- Connections: hubs, and devices with an address of their own.
CREATE TABLE IF NOT EXISTS app_hubs (
  id                         INTEGER PRIMARY KEY AUTOINCREMENT,
  name                       TEXT NOT NULL,
  ip                         TEXT NOT NULL UNIQUE,
  username                   TEXT NOT NULL COLLATE NOCASE,
  password                   TEXT NOT NULL,
  enabled                    INTEGER NOT NULL DEFAULT 1,
  kind                       TEXT NOT NULL DEFAULT 'hub',  -- hub, single
  poll_interval_seconds      INTEGER,
  last_polled_at             DATETIME,
  created_at                 DATETIME NOT NULL DEFAULT (datetime('now', 'localtime'))
);

-- Devices with their last known values and their tile on the dashboard.
CREATE TABLE IF NOT EXISTS app_devices (
  id                         INTEGER PRIMARY KEY AUTOINCREMENT,
  hub_id                     INTEGER,
  device_id                  TEXT NOT NULL UNIQUE,
  parent_device_id           TEXT,
  kind                       TEXT NOT NULL DEFAULT 'unknown',
  device_type                TEXT,
  tapo_alias                 TEXT,
  custom_name                TEXT,
  room                       TEXT,
  model                      TEXT,
  mac                        TEXT,
  rssi                       INTEGER,
  capabilities               TEXT,  -- JSON
  is_momentary               INTEGER NOT NULL DEFAULT 0,
  online                     INTEGER NOT NULL DEFAULT 0,
  fail_count                 INTEGER NOT NULL DEFAULT 0,
  excluded                   INTEGER NOT NULL DEFAULT 0,
  sort_order                 INTEGER NOT NULL DEFAULT 0,
  temperature                REAL,
  humidity                   REAL,
  state                      INTEGER,
  brightness                 INTEGER,
  hsv                        TEXT,
  color_temp                 INTEGER,
  fan_speed                  INTEGER,
  battery                    INTEGER,
  motion                     INTEGER,
  energy_w                   REAL,
  energy_today               REAL,
  energy_month               REAL,
  last_seen_at               DATETIME,
  last_command_at            DATETIME,  -- when the newest command was meant to happen
  home_x                     INTEGER NOT NULL DEFAULT 0,
  home_y                     INTEGER NOT NULL DEFAULT 0,
  home_width                 INTEGER NOT NULL DEFAULT 4,
  home_height                INTEGER NOT NULL DEFAULT 2,
  on_home                    INTEGER NOT NULL DEFAULT 1,
  guest_control              INTEGER NOT NULL DEFAULT 1,
  poll_interval_seconds      INTEGER,
  FOREIGN KEY (hub_id) REFERENCES app_hubs(id) ON DELETE CASCADE
);

-- Values of every reading (charts).
CREATE TABLE IF NOT EXISTS app_readings (
  id                         INTEGER PRIMARY KEY AUTOINCREMENT,
  device_id                  INTEGER NOT NULL,
  temperature                REAL,
  humidity                   REAL,
  state                      INTEGER,
  energy_w                   REAL,
  created_at                 DATETIME NOT NULL DEFAULT (datetime('now', 'localtime')),
  FOREIGN KEY (device_id) REFERENCES app_devices(id) ON DELETE CASCADE
);

-- Rules. `action` and the columns next to it mirror the first step of app_rule_actions.
CREATE TABLE IF NOT EXISTS app_rules (
  id                         INTEGER PRIMARY KEY AUTOINCREMENT,
  name                       TEXT NOT NULL,
  enabled                    INTEGER NOT NULL DEFAULT 1,
  trigger_type               TEXT NOT NULL DEFAULT 'sensor',  -- sensor, time, device_state
  target_device_id           INTEGER NOT NULL,
  action                     TEXT NOT NULL,  -- on, off, toggle, on_for, off_for, set_brightness, set_color, set_temp, set_effect
  action_value               TEXT,  -- JSON
  duration_minutes           INTEGER,
  cooldown_minutes           INTEGER NOT NULL DEFAULT 0,
  priority                   INTEGER NOT NULL DEFAULT 0,
  start_time                 TIME,
  end_time                   TIME,
  days_mask                  INTEGER NOT NULL DEFAULT 127,
  last_fired_at              DATETIME,
  fire_count                 INTEGER NOT NULL DEFAULT 0,
  created_at                 DATETIME NOT NULL DEFAULT (datetime('now', 'localtime')),
  FOREIGN KEY (target_device_id) REFERENCES app_devices(id) ON DELETE CASCADE
);

-- Conditions of the rules, joined from top to bottom.
CREATE TABLE IF NOT EXISTS app_rule_conditions (
  id                         INTEGER PRIMARY KEY AUTOINCREMENT,
  rule_id                    INTEGER NOT NULL,
  position                   INTEGER NOT NULL DEFAULT 0,
  combinator                 TEXT,  -- AND, OR
  source_type                TEXT NOT NULL DEFAULT 'device',  -- device, http
  device_id                  INTEGER,
  metric                     TEXT NOT NULL,  -- temperature, humidity, state, battery, energy_w, motion, http_value
  operator                   TEXT NOT NULL,  -- lt, lte, gt, gte, eq, neq
  threshold                  REAL NOT NULL,
  http_url                   TEXT,
  http_method                TEXT NOT NULL DEFAULT 'GET',  -- GET, POST
  http_json_path             TEXT,
  http_cache_seconds         INTEGER NOT NULL DEFAULT 60,
  FOREIGN KEY (rule_id) REFERENCES app_rules(id) ON DELETE CASCADE,
  FOREIGN KEY (device_id) REFERENCES app_devices(id) ON DELETE CASCADE
);

-- Steps of the rules.
CREATE TABLE IF NOT EXISTS app_rule_actions (
  id                         INTEGER PRIMARY KEY AUTOINCREMENT,
  rule_id                    INTEGER NOT NULL,
  position                   INTEGER NOT NULL DEFAULT 0,
  kind                       TEXT NOT NULL,  -- on, off, toggle, on_for, off_for, set_brightness, set_color, set_temp, set_effect, wait
  target_device_id           INTEGER,
  action_value               TEXT,  -- JSON
  duration_seconds           INTEGER,
  FOREIGN KEY (rule_id) REFERENCES app_rules(id) ON DELETE CASCADE,
  FOREIGN KEY (target_device_id) REFERENCES app_devices(id) ON DELETE CASCADE
);

-- Dependencies ("the pump must be off while the heating is off").
CREATE TABLE IF NOT EXISTS app_dependencies (
  id                         INTEGER PRIMARY KEY AUTOINCREMENT,
  name                       TEXT NOT NULL,
  enabled                    INTEGER NOT NULL DEFAULT 1,
  source_device_id           INTEGER NOT NULL,
  source_state               INTEGER NOT NULL,
  target_device_id           INTEGER NOT NULL,
  required_state             INTEGER NOT NULL,
  created_at                 DATETIME NOT NULL DEFAULT (datetime('now', 'localtime')),
  FOREIGN KEY (source_device_id) REFERENCES app_devices(id) ON DELETE CASCADE,
  FOREIGN KEY (target_device_id) REFERENCES app_devices(id) ON DELETE CASCADE
);

-- Timers, countdowns and automatic switch-backs.
CREATE TABLE IF NOT EXISTS app_scheduled_tasks (
  id                         INTEGER PRIMARY KEY AUTOINCREMENT,
  device_id                  INTEGER NOT NULL,
  device_ids                 TEXT,  -- JSON
  action                     TEXT NOT NULL,  -- on, off, toggle, on_for, off_for, set_brightness, set_color, set_temp
  run_at                     DATETIME NOT NULL,
  status                     TEXT NOT NULL DEFAULT 'pending',  -- pending, done, failed, cancelled
  attempt_count              INTEGER NOT NULL DEFAULT 0,
  retry_at                   DATETIME,
  retry_targets              TEXT,  -- JSON
  is_revert                  INTEGER NOT NULL DEFAULT 0,
  base_state                 INTEGER,  -- switch-backs: state before the first of the times that overlap
  next_created               INTEGER NOT NULL DEFAULT 0,
  note                       TEXT,
  repeat_kind                TEXT NOT NULL DEFAULT 'once',  -- once, minutely, hourly, daily, weekly, monthly
  repeat_interval            INTEGER NOT NULL DEFAULT 1,
  repeat_day                 INTEGER,  -- monthly timers: the wanted day (29-31 are the last day of short months)
  repeat_until               DATETIME,
  days_mask                  INTEGER NOT NULL DEFAULT 127,
  is_random                  INTEGER NOT NULL DEFAULT 0,
  random_window_start        TIME,
  random_window_end          TIME,
  random_min_minutes         INTEGER,
  random_max_minutes         INTEGER,
  vacation_min_per_day       INTEGER,
  vacation_max_per_day       INTEGER,
  vacation_min_duration_min  INTEGER,
  vacation_max_duration_min  INTEGER,
  vacation_pick_one          INTEGER NOT NULL DEFAULT 0,
  vacation_dim_chance        INTEGER,
  parent_task_id             INTEGER,
  duration_minutes           INTEGER,
  title                      TEXT,
  error_message              TEXT,
  created_at                 DATETIME NOT NULL DEFAULT (datetime('now', 'localtime')),
  executed_at                DATETIME,
  rule_id                    INTEGER,  -- switch-backs and retries of a rule
  origin                     TEXT,  -- countdown of a card: 'device:<id>', 'group:<id>'
  FOREIGN KEY (device_id) REFERENCES app_devices(id) ON DELETE CASCADE
);

-- What the timers did.
CREATE TABLE IF NOT EXISTS app_task_runs (
  id                         INTEGER PRIMARY KEY AUTOINCREMENT,
  task_id                    INTEGER NOT NULL,
  device_id                  INTEGER NOT NULL,
  action                     TEXT NOT NULL,
  result                     TEXT NOT NULL,  -- ok, error
  error_message              TEXT,
  ran_at                     DATETIME NOT NULL DEFAULT (datetime('now', 'localtime')),
  FOREIGN KEY (task_id) REFERENCES app_scheduled_tasks(id) ON DELETE CASCADE
);

-- The Logs page.
CREATE TABLE IF NOT EXISTS app_logs (
  id                         INTEGER PRIMARY KEY AUTOINCREMENT,
  level                      TEXT NOT NULL DEFAULT 'info',  -- debug, info, warn, error
  source                     TEXT NOT NULL,
  message                    TEXT NOT NULL,
  meta                       TEXT,  -- JSON
  created_at                 DATETIME NOT NULL DEFAULT (datetime('now', 'localtime'))
);

-- Settings. Those that are missing have the default from tapo/settings.py.
CREATE TABLE IF NOT EXISTS app_settings (
  k                          TEXT NOT NULL PRIMARY KEY,
  v                          TEXT NOT NULL
);

-- Widgets.
CREATE TABLE IF NOT EXISTS app_widgets (
  id                         INTEGER PRIMARY KEY AUTOINCREMENT,
  kind                       TEXT NOT NULL,  -- device, sensor, http, label, spacer, group, line, chart
  title                      TEXT,
  config                     TEXT,  -- JSON
  pos_x                      INTEGER NOT NULL DEFAULT 0,
  pos_y                      INTEGER NOT NULL DEFAULT 0,
  width                      INTEGER NOT NULL DEFAULT 3,
  height                     INTEGER NOT NULL DEFAULT 1,
  enabled                    INTEGER NOT NULL DEFAULT 1,
  on_home                    INTEGER NOT NULL DEFAULT 0,
  home_x                     INTEGER NOT NULL DEFAULT 0,
  home_y                     INTEGER NOT NULL DEFAULT 0,
  home_width                 INTEGER NOT NULL DEFAULT 4,
  home_height                INTEGER NOT NULL DEFAULT 2,
  cached_value               TEXT,  -- JSON
  cached_at                  DATETIME,
  cache_error                TEXT,
  created_at                 DATETIME NOT NULL DEFAULT (datetime('now', 'localtime'))
);

-- Values of HTTP widgets for charts (series_key 'widget:<id>').
CREATE TABLE IF NOT EXISTS app_history (
  series_key                 TEXT NOT NULL,
  recorded_at                DATETIME NOT NULL,
  value                      REAL NOT NULL,
  PRIMARY KEY (series_key, recorded_at)
);

-- Device groups.
CREATE TABLE IF NOT EXISTS app_device_groups (
  id                         INTEGER PRIMARY KEY AUTOINCREMENT,
  name                       TEXT NOT NULL,
  icon                       TEXT,
  room                       TEXT,
  enabled                    INTEGER NOT NULL DEFAULT 1,
  config                     TEXT,  -- JSON
  created_at                 DATETIME NOT NULL DEFAULT (datetime('now', 'localtime'))
);

CREATE TABLE IF NOT EXISTS app_device_group_members (
  group_id                   INTEGER NOT NULL,
  device_id                  INTEGER NOT NULL,
  position                   INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (group_id, device_id),
  FOREIGN KEY (group_id) REFERENCES app_device_groups(id) ON DELETE CASCADE,
  FOREIGN KEY (device_id) REFERENCES app_devices(id) ON DELETE CASCADE
);

-- Signed-in administrators.
CREATE TABLE IF NOT EXISTS app_admin_sessions (
  token                      TEXT NOT NULL PRIMARY KEY,
  created_at                 DATETIME NOT NULL DEFAULT (datetime('now', 'localtime')),
  expires_at                 DATETIME NOT NULL,
  last_seen_at               DATETIME,
  user_agent                 TEXT
);

CREATE INDEX IF NOT EXISTS devices_hub ON app_devices (hub_id);
CREATE INDEX IF NOT EXISTS readings_dev_time ON app_readings (device_id, created_at);
CREATE INDEX IF NOT EXISTS readings_created ON app_readings (created_at);
CREATE INDEX IF NOT EXISTS rules_target ON app_rules (target_device_id, enabled);
CREATE INDEX IF NOT EXISTS rule_conditions_rule_pos ON app_rule_conditions (rule_id, position);
CREATE INDEX IF NOT EXISTS rule_actions_rule_pos ON app_rule_actions (rule_id, position);
CREATE INDEX IF NOT EXISTS scheduled_tasks_status_run ON app_scheduled_tasks (status, run_at);
CREATE INDEX IF NOT EXISTS scheduled_tasks_status_retry ON app_scheduled_tasks (status, retry_at);
CREATE INDEX IF NOT EXISTS scheduled_tasks_device ON app_scheduled_tasks (device_id);
CREATE INDEX IF NOT EXISTS scheduled_tasks_parent ON app_scheduled_tasks (parent_task_id);
CREATE INDEX IF NOT EXISTS scheduled_tasks_rule ON app_scheduled_tasks (rule_id, status);
CREATE INDEX IF NOT EXISTS scheduled_tasks_origin ON app_scheduled_tasks (origin, status);
CREATE INDEX IF NOT EXISTS task_runs_task ON app_task_runs (task_id, ran_at);
CREATE INDEX IF NOT EXISTS task_runs_ran ON app_task_runs (ran_at);
CREATE INDEX IF NOT EXISTS logs_created ON app_logs (created_at);
CREATE INDEX IF NOT EXISTS logs_level ON app_logs (level);
CREATE INDEX IF NOT EXISTS logs_source ON app_logs (source);
CREATE INDEX IF NOT EXISTS history_recorded ON app_history (recorded_at);
CREATE INDEX IF NOT EXISTS admin_sessions_expires ON app_admin_sessions (expires_at);
