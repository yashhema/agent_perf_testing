-- Allow the 'singletime_setup' (and future 'live_action') step values in the
-- test_batch_agent_step_status drill-down table.
--
-- Background: ck_tbass_step (created in add_grouped_tests*.sql) hard-coded a
-- 6-value allow-list (download_agent, extract_agent, download_script,
-- extract_script, install, status_check). The SingleTime Setup feature
-- (add_singletime_live_action.sql, 2026-06-01) made the Phase A worker write a
-- 7th step value, 'singletime_setup' (test_batch_worker.py), but never updated
-- this constraint -- so any test reaching the SingleTime stage crashed with
-- CheckViolation on ck_tbass_step. This migration widens the allow-list.
--
-- 'live_action' is added pre-emptively: it is not written to this table today
-- (live action logs to results_dir/live_action/), but including it now avoids a
-- second constraint migration if live-action drill-down rows are added later.
--
-- Idempotent on PostgreSQL via DROP CONSTRAINT IF EXISTS. CHECK swaps run inside
-- a transaction on both engines (unlike Postgres enum ALTER TYPE ADD VALUE).

-- ===== PostgreSQL =====
BEGIN;

ALTER TABLE test_batch_agent_step_status
    DROP CONSTRAINT IF EXISTS ck_tbass_step;

ALTER TABLE test_batch_agent_step_status
    ADD CONSTRAINT ck_tbass_step CHECK (
        step IN (
            'download_agent',
            'extract_agent',
            'download_script',
            'extract_script',
            'install',
            'status_check',
            'singletime_setup',
            'live_action'
        )
    );

COMMIT;

-- ===== SQL Server (uncomment when running on SQL Server) =====
-- IF EXISTS (
--     SELECT 1 FROM sys.check_constraints
--     WHERE name = 'ck_tbass_step'
--       AND parent_object_id = OBJECT_ID('test_batch_agent_step_status')
-- )
-- BEGIN
--     ALTER TABLE test_batch_agent_step_status DROP CONSTRAINT ck_tbass_step;
-- END
-- GO
--
-- ALTER TABLE test_batch_agent_step_status ADD CONSTRAINT ck_tbass_step CHECK (
--     step IN ('download_agent','extract_agent','download_script',
--              'extract_script','install','status_check',
--              'singletime_setup','live_action')
-- );
-- GO
