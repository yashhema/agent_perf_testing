-- Migration: add_dual_comparison
-- Date: 2026-04-03
-- Description: Add prev_run_snapshot_id + tested_agent_id to baseline_test_run_targets,
--              update unique constraint on comparison_results to include comparison_type

-- Add new columns to baseline_test_run_targets
ALTER TABLE baseline_test_run_targets ADD COLUMN prev_run_snapshot_id INTEGER REFERENCES snapshots(id);
ALTER TABLE baseline_test_run_targets ADD COLUMN tested_agent_id INTEGER REFERENCES agents(id);

-- Drop old unique constraint and add new one with comparison_type
ALTER TABLE comparison_results DROP CONSTRAINT IF EXISTS uq_baseline_comparison_cycle;
ALTER TABLE comparison_results ADD CONSTRAINT uq_baseline_comparison_cycle_type
    UNIQUE (baseline_test_run_id, target_id, load_profile_id, cycle, comparison_type);

-- SQL Server variant:
-- ALTER TABLE baseline_test_run_targets ADD prev_run_snapshot_id INT NULL REFERENCES snapshots(id);
-- ALTER TABLE baseline_test_run_targets ADD tested_agent_id INT NULL REFERENCES agents(id);
--
-- ALTER TABLE comparison_results DROP CONSTRAINT uq_baseline_comparison_cycle;
-- ALTER TABLE comparison_results ADD CONSTRAINT uq_baseline_comparison_cycle_type
--     UNIQUE (baseline_test_run_id, target_id, load_profile_id, cycle, comparison_type);
