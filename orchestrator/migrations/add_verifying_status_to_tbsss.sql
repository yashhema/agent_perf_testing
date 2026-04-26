-- Adds 'verifying' to test_batch_server_snapshot_status.status check constraint.
-- New Phase A step: post-install agent presence check before snapshot
-- (core/test_batch_worker._verify_agents_running).
--
-- Apply on SQL Server / generic. PostgreSQL: see *_postgres.sql sibling.

ALTER TABLE test_batch_server_snapshot_status
    DROP CONSTRAINT ck_tbsss_status;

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
