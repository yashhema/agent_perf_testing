-- SQL Server: "followed" flag on baselines for the GCP Data page.
--
-- baseline_test_runs.gcp_followed -- 1 = the team still follows this baseline
-- up (shown by default on /gcp-data), 0 = old baseline, hidden unless the
-- page's "All baselines" toggle is used. Only meaningful on new_baseline
-- runs; agent runs inherit their parent baseline's flag in the UI.
--
-- Additive + idempotent: one NOT NULL BIT column, default 1 (every existing
-- baseline starts as followed). Safe to re-run.

IF NOT EXISTS (SELECT 1 FROM sys.columns
               WHERE object_id = OBJECT_ID('baseline_test_runs') AND name = 'gcp_followed')
    ALTER TABLE baseline_test_runs ADD gcp_followed BIT NOT NULL
        CONSTRAINT df_baseline_test_runs_gcp_followed DEFAULT 1;
