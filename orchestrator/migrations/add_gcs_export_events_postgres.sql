-- PostgreSQL: create gcs_export_events -- append-only audit + error log for the
-- Data Export page (server-side GCS exporter). One row per export attempt; both
-- success and failure recorded. See models/orm.py GcsExportEventORM.
-- Run on the prod box after pulling the matching code; restart orchestrator.
--
-- Additive: brand-new table, no backfill, no change to existing data.
-- CHECK constraints (not native enums) so target_kind/status stay portable and
-- widenable inside a transaction (no ALTER TYPE ADD VALUE hazard). Idempotent.

BEGIN;

CREATE TABLE IF NOT EXISTS gcs_export_events (
    id                   SERIAL PRIMARY KEY,
    target_kind          VARCHAR(16)  NOT NULL,
    baseline_test_run_id INTEGER      NULL REFERENCES baseline_test_runs(id),
    batch_id             INTEGER      NULL REFERENCES test_batches(id),
    status               VARCHAR(16)  NOT NULL,
    bucket               VARCHAR(255) NULL,
    prefix               VARCHAR(255) NULL,
    object_roots         JSON         NULL,
    files_uploaded       INTEGER      NOT NULL DEFAULT 0,
    bytes                INTEGER      NOT NULL DEFAULT 0,
    dry_run              BOOLEAN      NOT NULL DEFAULT FALSE,
    forced               BOOLEAN      NOT NULL DEFAULT FALSE,
    error_message        TEXT         NULL,
    error_detail         JSON         NULL,
    covered_run_ids      JSON         NULL,
    triggered_by         VARCHAR(100) NULL,
    started_at           TIMESTAMP    NULL,
    completed_at         TIMESTAMP    NOT NULL DEFAULT (NOW() AT TIME ZONE 'utc'),
    CONSTRAINT ck_gcs_export_kind   CHECK (target_kind IN ('baseline','individual','batch')),
    CONSTRAINT ck_gcs_export_status CHECK (status      IN ('success','partial','failed','dry_run'))
);

CREATE INDEX IF NOT EXISTS ix_gcs_export_run
    ON gcs_export_events (baseline_test_run_id, completed_at DESC);
CREATE INDEX IF NOT EXISTS ix_gcs_export_batch
    ON gcs_export_events (batch_id, completed_at DESC);

COMMIT;
