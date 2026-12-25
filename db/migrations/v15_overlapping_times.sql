-- =====================================================================
-- v15 — Times that overlap in both directions.
-- Idempotent; the previous version of the app keeps working with it.
-- =====================================================================

-- Automatic switch-backs: the state that the device had before the first of the
-- times that overlap. A heater that was on for an hour must not go on for good
-- because somebody has switched it off for an hour meanwhile. NULL: no such
-- switch-back (an ordinary timer, or a step of a rule that waits for its device).
ALTER TABLE app_scheduled_tasks
  ADD COLUMN IF NOT EXISTS base_state TINYINT NULL AFTER is_revert;

-- Those that the previous version has stored are carried out in any case. (One whose
-- time has come may also be a step that a rule could not deliver: it stays as it is.)
UPDATE app_scheduled_tasks SET base_state = (action = 'on')
 WHERE status = 'pending' AND is_revert = 1 AND base_state IS NULL
   AND action IN ('on', 'off') AND run_at > NOW();
