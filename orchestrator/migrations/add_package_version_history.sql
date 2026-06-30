-- Migration: package version history for agent installers + record the
-- installed version on each batch snapshot row.
--
-- WHY: agent versions change constantly. Today updating an installer's
-- agent_package_url / download / extraction fields OVERWRITES the previous
-- build, so an old version can never be re-tested. We now keep the whole
-- group of package fields as a versioned entry in package_version_history;
-- the top-level agent_package_* columns remain the ACTIVE version (so every
-- consumer is unchanged). package_version is the active label and
-- package_version_moved_at is its auto date_of_move.
--
-- test_batch_server_snapshot_status.installed_package_versions records, per
-- agent, which package version was installed during Phase A snapshot creation,
-- so test results trace back to the exact build even after the active version
-- is later switched.
--
-- All columns are NULLABLE — no defaults, no impact on existing rows.
-- agent_installers history entry shape (JSON):
--   {version, agent_package_url, agent_package_download_command,
--    agent_package_extraction_path, agent_package_extraction_command,
--    date_of_move}
-- installed_package_versions shape (JSON): {"<agent_id>": {version, url}}

-- ===== PostgreSQL (default — prod) =====
ALTER TABLE agent_installers
    ADD COLUMN IF NOT EXISTS package_version VARCHAR(100) NULL;
ALTER TABLE agent_installers
    ADD COLUMN IF NOT EXISTS package_version_moved_at TIMESTAMP NULL;
ALTER TABLE agent_installers
    ADD COLUMN IF NOT EXISTS package_version_history JSONB NULL;

ALTER TABLE test_batch_server_snapshot_status
    ADD COLUMN IF NOT EXISTS installed_package_versions JSONB NULL;

-- ===== SQL Server (local dev — uncomment this block, comment the PG block) =====
-- IF NOT EXISTS (SELECT 1 FROM sys.columns
--     WHERE object_id = OBJECT_ID('agent_installers') AND name = 'package_version')
-- BEGIN
--     ALTER TABLE agent_installers ADD package_version NVARCHAR(100) NULL;
-- END
-- GO
-- IF NOT EXISTS (SELECT 1 FROM sys.columns
--     WHERE object_id = OBJECT_ID('agent_installers') AND name = 'package_version_moved_at')
-- BEGIN
--     ALTER TABLE agent_installers ADD package_version_moved_at DATETIME NULL;
-- END
-- GO
-- IF NOT EXISTS (SELECT 1 FROM sys.columns
--     WHERE object_id = OBJECT_ID('agent_installers') AND name = 'package_version_history')
-- BEGIN
--     ALTER TABLE agent_installers ADD package_version_history NVARCHAR(MAX) NULL;
-- END
-- GO
-- IF NOT EXISTS (SELECT 1 FROM sys.columns
--     WHERE object_id = OBJECT_ID('test_batch_server_snapshot_status')
--       AND name = 'installed_package_versions')
-- BEGIN
--     ALTER TABLE test_batch_server_snapshot_status
--         ADD installed_package_versions NVARCHAR(MAX) NULL;
-- END
-- GO
