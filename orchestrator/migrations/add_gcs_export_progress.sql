-- SQL Server: live progress for background GCS exports (gcs_export_events).
-- Prerequisite: add_gcs_export_events.sql (the table must exist).
--
-- An export now runs in a background thread: its event row is written at the
-- START with status 'running' and updated per uploaded file (progress_done /
-- progress_total / progress_detail / heartbeat_at). On orchestrator startup any
-- row still 'running' is flipped to 'interrupted'. A running row whose
-- heartbeat is old is shown as "stalled" by the UI (derived, not stored).
--
-- Additive + idempotent: four nullable columns, CHECK widened. Safe to re-run.

IF NOT EXISTS (SELECT 1 FROM sys.columns
               WHERE object_id = OBJECT_ID('gcs_export_events') AND name = 'progress_done')
    ALTER TABLE gcs_export_events ADD progress_done INT NULL;

IF NOT EXISTS (SELECT 1 FROM sys.columns
               WHERE object_id = OBJECT_ID('gcs_export_events') AND name = 'progress_total')
    ALTER TABLE gcs_export_events ADD progress_total INT NULL;

IF NOT EXISTS (SELECT 1 FROM sys.columns
               WHERE object_id = OBJECT_ID('gcs_export_events') AND name = 'progress_detail')
    ALTER TABLE gcs_export_events ADD progress_detail NVARCHAR(512) NULL;

IF NOT EXISTS (SELECT 1 FROM sys.columns
               WHERE object_id = OBJECT_ID('gcs_export_events') AND name = 'heartbeat_at')
    ALTER TABLE gcs_export_events ADD heartbeat_at DATETIME NULL;

IF EXISTS (SELECT 1 FROM sys.check_constraints WHERE name = 'ck_gcs_export_status')
    ALTER TABLE gcs_export_events DROP CONSTRAINT ck_gcs_export_status;

ALTER TABLE gcs_export_events ADD CONSTRAINT ck_gcs_export_status
    CHECK (status IN ('success','partial','failed','dry_run','running','interrupted'));
