-- Migration: add load_profile_ids to test_batches (grouped tests).
--
-- OPTIONAL per-batch subset of the parent OS baseline's load profiles. When a
-- grouped test should exercise only SOME of the base's profiles (e.g. only
-- 'high' when the base has low/medium/high), the operator picks a subset at
-- create time; Phase B copies ONLY these load profiles into each child run,
-- and Phase C therefore runs only these.
--
-- NULLABLE: NULL / empty means "all of the parent's load profiles" (the prior
-- behaviour), so every existing test_batches row is unaffected. Stored as a
-- JSON array of load_profile ids, mirroring server_ids / agent_set_ids.
--
-- The create API validates that every id is actually a load profile of the
-- parent OS baseline (children compare against stored base data, so only
-- profiles the base has are valid).

-- ===== PostgreSQL (default -- prod) =====
ALTER TABLE test_batches
    ADD COLUMN IF NOT EXISTS load_profile_ids JSONB NULL;

-- ===== SQL Server (local dev -- uncomment, comment the PG block above) =====
-- IF NOT EXISTS (SELECT 1 FROM sys.columns
--     WHERE object_id = OBJECT_ID('test_batches') AND name = 'load_profile_ids')
-- BEGIN
--     ALTER TABLE test_batches ADD load_profile_ids NVARCHAR(MAX) NULL;
-- END
-- GO
