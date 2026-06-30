-- Migration: add main_agent_id to test_batches (grouped tests).
--
-- The PRIMARY agent a grouped test is run FOR — the "agent of interest" join
-- key for version-to-version / cross-test comparison. Phase B propagates it to
-- each child baseline_test_runs.main_agent_id, plugging grouped-test children
-- into the existing comparison feature.
--
-- NULLABLE: existing test_batches rows have no value (a NOT NULL column without
-- a default would fail the ALTER on a non-empty table on BOTH SQL Server and
-- PostgreSQL). Existing batches (and their child runs) are backfilled to any
-- agent in the batch's agent sets by setup/backfill_grouped_test_main_agent.py.
-- The create API auto-fills it for new batches (explicit selection or any agent
-- in the chosen sets), so new rows are never NULL.

-- ===== PostgreSQL (default — prod) =====
ALTER TABLE test_batches
    ADD COLUMN IF NOT EXISTS main_agent_id INT NULL;

ALTER TABLE test_batches
    ADD CONSTRAINT fk_test_batches_main_agent
    FOREIGN KEY (main_agent_id) REFERENCES agents(id);

-- ===== SQL Server (local dev — uncomment, comment the PG block above) =====
-- IF NOT EXISTS (SELECT 1 FROM sys.columns
--     WHERE object_id = OBJECT_ID('test_batches') AND name = 'main_agent_id')
-- BEGIN
--     ALTER TABLE test_batches ADD main_agent_id INT NULL;
-- END
-- GO
-- IF NOT EXISTS (SELECT 1 FROM sys.foreign_keys
--     WHERE name = 'fk_test_batches_main_agent')
-- BEGIN
--     ALTER TABLE test_batches
--         ADD CONSTRAINT fk_test_batches_main_agent
--         FOREIGN KEY (main_agent_id) REFERENCES agents(id);
-- END
-- GO
