-- Migration: EUC Lab tables (project_euc_lab.md)
-- Adds 2 new tables. Isolated from Server-lab schema (no FKs to existing tables).
--   euc_uploads  — one row per (test_case, agent, version) upload
--   euc_cycles   — one row per cycle within an upload (Procyon + PerfMon results)

-- PostgreSQL version (default).

CREATE TABLE IF NOT EXISTS euc_uploads (
    id              SERIAL PRIMARY KEY,
    test_case_id    VARCHAR(255) NOT NULL,
    agent_name      VARCHAR(255) NOT NULL,
    agent_version   VARCHAR(128) NOT NULL,
    host_name       VARCHAR(255) NOT NULL,
    cycle_count     INT NOT NULL,
    folder_path     VARCHAR(1024) NOT NULL,
    status          VARCHAR(32) NOT NULL DEFAULT 'ok',
    uploaded_at     TIMESTAMP NOT NULL DEFAULT NOW(),
    notes           TEXT NULL,
    CONSTRAINT uq_euc_uploads_tc_agent_version UNIQUE (test_case_id, agent_name, agent_version)
);

CREATE TABLE IF NOT EXISTS euc_cycles (
    id                       SERIAL PRIMARY KEY,
    upload_id                INT NOT NULL REFERENCES euc_uploads(id) ON DELETE CASCADE,
    cycle_number             INT NOT NULL,
    procyon_run_id           VARCHAR(64) NULL,
    procyon_overall_score    DOUBLE PRECISION NULL,
    procyon_word_score       DOUBLE PRECISION NULL,
    procyon_excel_score      DOUBLE PRECISION NULL,
    procyon_ppt_score        DOUBLE PRECISION NULL,
    procyon_outlook_score    DOUBLE PRECISION NULL,
    procyon_per_task_json    TEXT NULL,
    stats_aggregated_json    TEXT NULL,
    sample_count             INT NULL,
    duration_seconds         DOUBLE PRECISION NULL
);

CREATE INDEX IF NOT EXISTS ix_euc_cycles_upload_id ON euc_cycles(upload_id);
