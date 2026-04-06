-- Migration: Add 'deploying' and 'setup_testing' states to baseline test runs
-- These states split the old 'setting_up' phase for better retry granularity.
--
-- Run this BEFORE deploying the updated orchestrator code.

-- ============================================================================
-- SQL Server (MSSQL) — CHECK constraints on state columns
-- ============================================================================

-- 1. baseline_test_runs.state
ALTER TABLE baseline_test_runs DROP CONSTRAINT IF EXISTS CK_baseline_test_runs_state;
ALTER TABLE baseline_test_runs ADD CONSTRAINT CK_baseline_test_runs_state
    CHECK (state IN (
        'created', 'validating', 'setting_up', 'deploying',
        'calibrating', 'generating', 'setup_testing',
        'executing', 'storing', 'comparing',
        'completed', 'failed', 'cancelled'
    ));

-- 2. baseline_test_run_targets.state
ALTER TABLE baseline_test_run_targets DROP CONSTRAINT IF EXISTS CK_baseline_test_run_targets_state;
ALTER TABLE baseline_test_run_targets ADD CONSTRAINT CK_baseline_test_run_targets_state
    CHECK (state IN (
        'pending', 'setting_up', 'deploying',
        'calibrating', 'generating', 'setup_testing',
        'executing', 'storing', 'comparing',
        'completed', 'failed', 'skipped'
    ));

-- ============================================================================
-- PostgreSQL — No CHECK constraints needed (SQLAlchemy handles enum validation)
-- If you added CHECK constraints manually, update them similarly:
--
-- ALTER TABLE baseline_test_runs DROP CONSTRAINT IF EXISTS ck_baseline_test_runs_state;
-- ALTER TABLE baseline_test_runs ADD CONSTRAINT ck_baseline_test_runs_state
--     CHECK (state IN (
--         'created', 'validating', 'setting_up', 'deploying',
--         'calibrating', 'generating', 'setup_testing',
--         'executing', 'storing', 'comparing',
--         'completed', 'failed', 'cancelled'
--     ));
--
-- ALTER TABLE baseline_test_run_targets DROP CONSTRAINT IF EXISTS ck_baseline_test_run_targets_state;
-- ALTER TABLE baseline_test_run_targets ADD CONSTRAINT ck_baseline_test_run_targets_state
--     CHECK (state IN (
--         'pending', 'setting_up', 'deploying',
--         'calibrating', 'generating', 'setup_testing',
--         'executing', 'storing', 'comparing',
--         'completed', 'failed', 'skipped'
--     ));
-- ============================================================================
