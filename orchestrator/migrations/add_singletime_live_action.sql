-- Add singletime_setup and live_action to agent_installers.
--
-- Two new optional JSON config blobs on each per-(agent, OS) installer:
--   singletime_setup : {"steps":[<step>...]}  — runs once between install
--                      and the load test.
--   live_action      : {"number_of_cycles":N, "wait_time_sec":S,
--                       "steps":[<step>...]}   — runs concurrently with the
--                      load test (the test is not finished until all cycles
--                      complete).
-- A <step> is a command one-liner or a pasted script; see
-- AGENT_SETUP_AND_LIVE_ACTION_DESIGN.md.
--
-- Both columns are nullable — no defaults, no impact on existing rows.

-- ===== PostgreSQL =====
ALTER TABLE agent_installers
    ADD COLUMN IF NOT EXISTS singletime_setup JSONB NULL;

ALTER TABLE agent_installers
    ADD COLUMN IF NOT EXISTS live_action JSONB NULL;

-- ===== SQL Server (uncomment when running on SQL Server) =====
-- IF NOT EXISTS (
--     SELECT 1 FROM sys.columns
--     WHERE object_id = OBJECT_ID('agent_installers')
--       AND name = 'singletime_setup'
-- )
-- BEGIN
--     ALTER TABLE agent_installers ADD singletime_setup NVARCHAR(MAX) NULL;
-- END
-- GO
--
-- IF NOT EXISTS (
--     SELECT 1 FROM sys.columns
--     WHERE object_id = OBJECT_ID('agent_installers')
--       AND name = 'live_action'
-- )
-- BEGIN
--     ALTER TABLE agent_installers ADD live_action NVARCHAR(MAX) NULL;
-- END
-- GO
