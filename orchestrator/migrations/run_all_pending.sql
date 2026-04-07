-- Run all pending migrations (added since initial deploy)
-- Usage: psql -U your_user -d your_db -f orchestrator/migrations/run_all_pending.sql

-- 1. Agent detection rules
CREATE TABLE IF NOT EXISTS agent_detection_rules (
    id SERIAL PRIMARY KEY,
    agent_id INT NOT NULL REFERENCES agents(id) ON DELETE CASCADE,
    os_regex VARCHAR(255) NOT NULL,
    cmd_type VARCHAR(20) NOT NULL,
    service_regex VARCHAR(255) NOT NULL,
    version_cmd TEXT
);

-- 2. Snapshot agent metadata
ALTER TABLE snapshots ADD COLUMN IF NOT EXISTS agent_metadata JSONB;

-- 3. Test drafts
CREATE TABLE IF NOT EXISTS test_drafts (
    id SERIAL PRIMARY KEY,
    name VARCHAR(255),
    lab_id INT,
    current_step INT DEFAULT 1,
    draft_data JSONB,
    created_at TIMESTAMP DEFAULT NOW(),
    updated_at TIMESTAMP DEFAULT NOW()
);

-- 4. Dual comparison (prev_run + tested_agent on targets)
ALTER TABLE baseline_test_run_targets ADD COLUMN IF NOT EXISTS prev_run_snapshot_id INT REFERENCES snapshots(id);
ALTER TABLE baseline_test_run_targets ADD COLUMN IF NOT EXISTS tested_agent_id INT REFERENCES agents(id);

-- Update unique constraint on comparison_results to include comparison_type
-- (allows vs_baseline + vs_previous records for same cycle)
-- Drop old constraint if exists, add new one
DO $$
BEGIN
    -- Drop old constraint variants if they exist
    IF EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'uq_comparison_result') THEN
        ALTER TABLE comparison_results DROP CONSTRAINT uq_comparison_result;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'uq_baseline_comparison_cycle') THEN
        ALTER TABLE comparison_results DROP CONSTRAINT uq_baseline_comparison_cycle;
    END IF;
EXCEPTION WHEN OTHERS THEN NULL;
END $$;

-- Add constraint with comparison_type (column is "cycle", not "cycle_number")
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'uq_baseline_comparison_cycle_type') THEN
        ALTER TABLE comparison_results
            ADD CONSTRAINT uq_baseline_comparison_cycle_type
            UNIQUE (baseline_test_run_id, target_id, load_profile_id, cycle, comparison_type);
    END IF;
END $$;

-- 5. Phase split states (deploying + setup_testing)
-- These are enum values added to baseline_test_state — no DDL needed for PostgreSQL
-- if using varchar/text for state column. If using enum type, run:
-- ALTER TYPE baseline_test_state ADD VALUE IF NOT EXISTS 'deploying';
-- ALTER TYPE baseline_test_state ADD VALUE IF NOT EXISTS 'setup_testing';
-- ALTER TYPE baseline_test_state ADD VALUE IF NOT EXISTS 'deploying_testing';
