-- v13: value history for the new 'chart' widget.
--
-- * app_history keeps recorded values of HTTP/API widgets (series_key
--   'widget:<id>'); device readings stay in app_readings. Pruned by the
--   history_retention_days setting (default 365).
-- * 'chart' widget kind.
-- * Repairs separator widgets created before v10 added the 'line' kind: the
--   server runs in non-strict SQL mode, so they were stored with kind ''.
--
-- Safe to re-run.

CREATE TABLE IF NOT EXISTS app_history (
  series_key  VARCHAR(64) NOT NULL,
  recorded_at DATETIME    NOT NULL,
  value       DOUBLE      NOT NULL,
  PRIMARY KEY (series_key, recorded_at),
  INDEX idx_recorded (recorded_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

ALTER TABLE app_widgets
  MODIFY COLUMN kind ENUM('device','sensor','http','label','spacer','group','line','chart') NOT NULL;

UPDATE app_widgets SET kind = 'line' WHERE kind = '' AND config LIKE '%"line_thickness"%';
