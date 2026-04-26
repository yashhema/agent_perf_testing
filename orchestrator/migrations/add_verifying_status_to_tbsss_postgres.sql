-- PostgreSQL: adds 'verifying' to test_batch_server_snapshot_status.status
-- check constraint. Run on the prod box after pulling the matching code.
-- Idempotent (uses IF EXISTS). Restart orchestrator after.

ALTER TABLE test_batch_server_snapshot_status
    DROP CONSTRAINT IF EXISTS ck_tbsss_status;

ALTER TABLE test_batch_server_snapshot_status
    ADD CONSTRAINT ck_tbsss_status CHECK (
        status IN (
            'pending',
            'reverting',
            'installing',
            'verifying',
            'snapshotting',
            'completed',
            'failed'
        )
    );
