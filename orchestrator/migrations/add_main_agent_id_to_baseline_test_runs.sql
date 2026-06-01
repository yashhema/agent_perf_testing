-- Add main_agent_id to baseline_test_runs.
--
-- The "agent of interest" a baseline test is run for — the join key for
-- cross-test / cross-version comparison (find prior tests with the same
-- main_agent_id, partition by agent set).
--
-- MUST be added as a NULLABLE column: existing baseline_test_runs rows have
-- no value, so a NOT NULL column without a default would fail the ALTER on a
-- non-empty table on BOTH SQL Server and PostgreSQL. Existing rows are
-- backfilled by setup/backfill_main_agent_id.py; the create API will require
-- the value for new runs once the comparison feature lands.
--
-- Works on both SQL Server and PostgreSQL (Postgres accepts ADD without the
-- COLUMN keyword; SQL Server requires its absence — same portable form used
-- by add_clean_snapshot_id.sql).

ALTER TABLE baseline_test_runs ADD main_agent_id INT NULL;

-- Foreign key to agents table
ALTER TABLE baseline_test_runs
    ADD CONSTRAINT fk_baseline_test_runs_main_agent
    FOREIGN KEY (main_agent_id) REFERENCES agents(id);
