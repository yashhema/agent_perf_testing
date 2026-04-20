-- =============================================================================
-- Migration: make agent_installers.agent_package_extraction_command nullable
-- =============================================================================
-- Reason: RPM/DEB/MSI packages install directly from the downloaded file
-- (e.g. `sudo dnf install -y {agent_package}`) and have nothing to extract.
-- The install_command list handles installation; the extract step is a no-op.
-- Keeping the column NOT NULL forces admins to type dummy filler for these
-- agents (CrowdStrike, Tanium, etc).
--
-- agent_package_extraction_path stays NOT NULL: it still seeds the
-- `{agent_package}` placeholder (= extraction_path + basename(url)) so the
-- download command knows where to put the file.
--
-- script_package_extraction_command is already nullable; no change.
--
-- Apply:
--     psql "$DATABASE_URL" -v ON_ERROR_STOP=1 \
--          -f orchestrator/migrations/alter_agent_installers_extraction_nullable_postgres.sql
--
-- Idempotent: re-running when column is already nullable is a no-op.
-- =============================================================================

BEGIN;

ALTER TABLE agent_installers
    ALTER COLUMN agent_package_extraction_command DROP NOT NULL;

COMMIT;

-- Verification
--   SELECT column_name, is_nullable
--     FROM information_schema.columns
--    WHERE table_name = 'agent_installers'
--      AND column_name = 'agent_package_extraction_command';
--   Expected: is_nullable = YES
