-- VM-reset retry bookkeeping (per VM_RESET_RETRY_DESIGN.md §4.1)
-- One row per attempted hypervisor hard-reset recovery, keyed by
-- (test_run_id, server_id, stage_name, cycle_number). Used to enforce
-- the 1-retry-per-scope cap.

CREATE TABLE IF NOT EXISTS test_run_stage_retries (
    id              SERIAL PRIMARY KEY,
    test_run_id     INT NOT NULL REFERENCES baseline_test_runs(id),
    server_id       INT NOT NULL REFERENCES servers(id),
    stage_name      VARCHAR(64) NOT NULL,
    cycle_number    INT NOT NULL DEFAULT 1,
    attempted_at    TIMESTAMP NOT NULL DEFAULT NOW(),
    outcome         VARCHAR(40) NOT NULL,    -- reset_ok_retry_succeeded | reset_ok_retry_failed | reset_failed
    trigger_reason  TEXT,
    log_ref         TEXT
);

CREATE INDEX IF NOT EXISTS ix_stage_retries_scope
    ON test_run_stage_retries(test_run_id, server_id, stage_name, cycle_number);
