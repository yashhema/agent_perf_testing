-- SQL Server: create gcs_export_events -- append-only audit + error log for
-- the Data Export page (server-side GCS exporter). One row per export attempt;
-- both success and failure recorded. See models/orm.py GcsExportEventORM.
--
-- Additive: brand-new table, no backfill, no change to existing data.
-- CHECK constraints (not native enums) keep target_kind/status portable and
-- widenable inside a transaction on both engines.

IF NOT EXISTS (SELECT * FROM sys.tables WHERE name = 'gcs_export_events')
BEGIN
    CREATE TABLE gcs_export_events (
        id                   INT IDENTITY(1,1) PRIMARY KEY,
        target_kind          VARCHAR(16)  NOT NULL,
        baseline_test_run_id INT          NULL,
        batch_id             INT          NULL,
        status               VARCHAR(16)  NOT NULL,
        bucket               VARCHAR(255) NULL,
        prefix               VARCHAR(255) NULL,
        object_roots         NVARCHAR(MAX) NULL,
        files_uploaded       INT          NOT NULL DEFAULT 0,
        bytes                INT          NOT NULL DEFAULT 0,
        dry_run              BIT          NOT NULL DEFAULT 0,
        forced               BIT          NOT NULL DEFAULT 0,
        error_message        NVARCHAR(MAX) NULL,
        error_detail         NVARCHAR(MAX) NULL,
        covered_run_ids      NVARCHAR(MAX) NULL,
        triggered_by         VARCHAR(100) NULL,
        started_at           DATETIME     NULL,
        completed_at         DATETIME     NOT NULL DEFAULT GETUTCDATE(),
        CONSTRAINT ck_gcs_export_kind   CHECK (target_kind IN ('baseline','individual','batch')),
        CONSTRAINT ck_gcs_export_status CHECK (status      IN ('success','partial','failed','dry_run')),
        CONSTRAINT fk_gcs_export_run   FOREIGN KEY (baseline_test_run_id) REFERENCES baseline_test_runs(id),
        CONSTRAINT fk_gcs_export_batch FOREIGN KEY (batch_id)             REFERENCES test_batches(id)
    );

    -- latest-event-per-node lookups drive the overview page
    CREATE INDEX ix_gcs_export_run   ON gcs_export_events (baseline_test_run_id, completed_at DESC);
    CREATE INDEX ix_gcs_export_batch ON gcs_export_events (batch_id, completed_at DESC);
END;
