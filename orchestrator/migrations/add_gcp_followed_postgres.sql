-- PostgreSQL: "followed" flag on baselines for the GCP Data page.
-- Run on the prod box after pulling the matching code; restart orchestrator.
--
-- baseline_test_runs.gcp_followed -- TRUE = the team still follows this
-- baseline up (shown by default on /gcp-data), FALSE = old baseline, hidden
-- unless the page's "All baselines" toggle is used. Only meaningful on
-- new_baseline runs; agent runs inherit their parent baseline's flag in the UI.
--
-- Additive + idempotent: one NOT NULL BOOLEAN column, default TRUE (every
-- existing baseline starts as followed). Safe to re-run.

BEGIN;

ALTER TABLE baseline_test_runs
    ADD COLUMN IF NOT EXISTS gcp_followed BOOLEAN NOT NULL DEFAULT TRUE;

COMMIT;
