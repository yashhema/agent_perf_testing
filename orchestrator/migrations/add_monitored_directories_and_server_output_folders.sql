-- Migration: add monitored_directories to agent_detection_rules and
-- output_folders to servers.
--
-- Purpose: enable deriving the emulator's output_folders from agents
-- configured in a test batch's agent_sets (same chain that yields
-- service_monitor_patterns), with an override on servers for per-server
-- tweaks. File-watching agents (CTE, PKWare) populate
-- monitored_directories on their AgentDetectionRule per OS; non-file
-- agents leave it NULL.
--
-- Both additions are nullable — no defaults, no impact on existing rows.

-- ===== PostgreSQL =====
ALTER TABLE agent_detection_rules
    ADD COLUMN IF NOT EXISTS monitored_directories JSONB NULL;

ALTER TABLE servers
    ADD COLUMN IF NOT EXISTS output_folders VARCHAR(2000) NULL;

-- ===== SQL Server (uncomment when running on SQL Server) =====
-- IF NOT EXISTS (
--     SELECT 1 FROM sys.columns
--     WHERE object_id = OBJECT_ID('agent_detection_rules')
--       AND name = 'monitored_directories'
-- )
-- BEGIN
--     ALTER TABLE agent_detection_rules
--         ADD monitored_directories NVARCHAR(MAX) NULL;
-- END
-- GO
--
-- IF NOT EXISTS (
--     SELECT 1 FROM sys.columns
--     WHERE object_id = OBJECT_ID('servers')
--       AND name = 'output_folders'
-- )
-- BEGIN
--     ALTER TABLE servers
--         ADD output_folders NVARCHAR(2000) NULL;
-- END
-- GO
