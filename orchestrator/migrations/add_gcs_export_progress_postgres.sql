-- PostgreSQL: live progress for background GCS exports (gcs_export_events).
-- Prerequisite: add_gcs_export_events_postgres.sql (the table must exist).
-- Run on the prod box after pulling the matching code; restart orchestrator.
--
-- An export now runs in a background thread: its event row is written at the
-- START with status 'running' and updated per uploaded file (progress_done /
-- progress_total / progress_detail / heartbeat_at). On orchestrator startup any
-- row still 'running' is flipped to 'interrupted'. A running row whose
-- heartbeat is old is shown as "stalled" by the UI (derived, not stored).
--
-- Additive + idempotent: four nullable columns, CHECK widened (status is
-- VARCHAR + CHECK, not a native enum, so this is safe inside a transaction).

BEGIN;

ALTER TABLE gcs_export_events ADD COLUMN IF NOT EXISTS progress_done   INTEGER      NULL;
ALTER TABLE gcs_export_events ADD COLUMN IF NOT EXISTS progress_total  INTEGER      NULL;
ALTER TABLE gcs_export_events ADD COLUMN IF NOT EXISTS progress_detail VARCHAR(512) NULL;
ALTER TABLE gcs_export_events ADD COLUMN IF NOT EXISTS heartbeat_at    TIMESTAMP    NULL;

ALTER TABLE gcs_export_events DROP CONSTRAINT IF EXISTS ck_gcs_export_status;
ALTER TABLE gcs_export_events ADD CONSTRAINT ck_gcs_export_status
    CHECK (status IN ('success','partial','failed','dry_run','running','interrupted'));

COMMIT;
