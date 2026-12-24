-- =====================================================================
-- v14 — Newest command wins, monthly timers keep their day, countdowns
--       can be found again, faster cleanup.
-- Idempotent; the previous version of the app keeps working with it.
-- =====================================================================

-- When the newest command for a device was MEANT to happen: now for a click or
-- a rule, the planned time for a timer. A timer that is still retrying an older
-- command is dropped instead of undoing the newer one.
ALTER TABLE app_devices
  ADD COLUMN IF NOT EXISTS last_command_at DATETIME NULL AFTER last_seen_at;

ALTER TABLE app_scheduled_tasks
  -- Day of the month of a monthly timer. Every occurrence is a new row, so
  -- "the 31st" used to become the 28th after February and to stay there.
  ADD COLUMN IF NOT EXISTS repeat_day TINYINT NULL AFTER repeat_interval,
  -- Countdowns started on a card: 'device:<id>' or 'group:<id>'. A new one
  -- replaces the pending one, and the card can show and cancel it.
  ADD COLUMN IF NOT EXISTS origin VARCHAR(32) NULL AFTER rule_id;

ALTER TABLE app_scheduled_tasks
  ADD INDEX IF NOT EXISTS idx_rule (rule_id, status),
  ADD INDEX IF NOT EXISTS idx_origin (origin, status);

UPDATE app_scheduled_tasks SET repeat_day = DAY(run_at)
 WHERE repeat_kind = 'monthly' AND status = 'pending' AND repeat_day IS NULL;

-- The hourly retention deletes by time only: without these it reads whole tables.
ALTER TABLE app_readings
  ADD INDEX IF NOT EXISTS idx_created (created_at);
ALTER TABLE app_task_runs
  ADD INDEX IF NOT EXISTS idx_ran (ran_at);
-- List of sources on the Logs page.
ALTER TABLE app_logs
  ADD INDEX IF NOT EXISTS idx_source (source);

-- Devices of a disabled connection are not read: they are not "online", and rules must not go by their
-- last values. (The app takes care of it when a connection is disabled from now on.)
UPDATE app_devices d JOIN app_hubs h ON h.id = d.hub_id SET d.online = 0 WHERE h.enabled = 0 AND d.online = 1;

-- Chart widgets blanked by re-running v10: its ENUM does not know 'chart', and a
-- bare "--" comment line in that file kept the runner from protecting the value.
UPDATE app_widgets SET kind = 'chart' WHERE kind = '' AND config LIKE '%"series"%';
