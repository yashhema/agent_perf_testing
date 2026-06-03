-- Add post_run_step to agent_installers and post_run_report to
-- baseline_execution_results.
--
-- post_run_step (agent_installers): one optional step (a command one-liner OR
--   a pasted script) that runs ON THE ORCHESTRATOR after the load test
--   completes (end of Phase D). It receives the same injected dictionary as
--   the SingleTime/Live Action steps (per-agent params + AGENT_PARAMS_JSON,
--   the reserved target cred keys, MONITORED_DIRS_JSON) and is expected to
--   print a JSON object on stdout. Shape: a single <step> dict with
--   where forced to 'orchestrator'. See AGENT_SETUP_AND_LIVE_ACTION_DESIGN.md.
--
-- post_run_report (baseline_execution_results): the captured JSON, keyed by
--   agent id -> {agent_name, report, error}. Rendered as a key/value table on
--   the run dashboard. Produced per (run, server, load_profile, cycle).
--
-- Both columns are nullable — no defaults, no impact on existing rows.

-- ===== PostgreSQL =====
ALTER TABLE agent_installers
    ADD COLUMN IF NOT EXISTS post_run_step JSONB NULL;

ALTER TABLE baseline_execution_results
    ADD COLUMN IF NOT EXISTS post_run_report JSONB NULL;

-- ===== SQL Server (uncomment when running on SQL Server) =====
-- IF NOT EXISTS (
--     SELECT 1 FROM sys.columns
--     WHERE object_id = OBJECT_ID('agent_installers')
--       AND name = 'post_run_step'
-- )
-- BEGIN
--     ALTER TABLE agent_installers ADD post_run_step NVARCHAR(MAX) NULL;
-- END
-- GO
--
-- IF NOT EXISTS (
--     SELECT 1 FROM sys.columns
--     WHERE object_id = OBJECT_ID('baseline_execution_results')
--       AND name = 'post_run_report'
-- )
-- BEGIN
--     ALTER TABLE baseline_execution_results ADD post_run_report NVARCHAR(MAX) NULL;
-- END
-- GO
