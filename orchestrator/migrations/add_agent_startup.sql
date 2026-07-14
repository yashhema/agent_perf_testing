-- Add agent_startup to agent_installers.
--
-- agent_startup (agent_installers): optional steps that run ON THE TARGET after
--   each snapshot revert, before every load-test cycle, to start/enable the
--   agent. The test snapshot is disk-only (memory=False), so an agent whose
--   service isn't set to auto-start comes back stopped after revert and yields
--   0 stats. These steps bring it up before capture. Same shape as
--   singletime_setup: {"steps": [<step>...]} where a step is a command
--   one-liner OR a pasted script (where/success_regex/on_failure). Injected
--   with the same per-agent parameter dictionary as SingleTime/Live Action.
--
-- Nullable — no default, no impact on existing rows. The orchestrator's
-- _do_execution runs these after revert, then hard-verifies agent presence and
-- fails the run if a tested agent is still not running (avoids silent 0-stats).

-- ===== PostgreSQL =====
ALTER TABLE agent_installers
    ADD COLUMN IF NOT EXISTS agent_startup JSONB NULL;

-- ===== SQL Server (uncomment when running on SQL Server) =====
-- IF NOT EXISTS (
--     SELECT 1 FROM sys.columns
--     WHERE object_id = OBJECT_ID('agent_installers')
--       AND name = 'agent_startup'
-- )
-- BEGIN
--     ALTER TABLE agent_installers ADD agent_startup NVARCHAR(MAX) NULL;
-- END
-- GO
