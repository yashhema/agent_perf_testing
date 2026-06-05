-- Migration: Grouped Test feature (GROUPED_TEST_DESIGN.md)
-- Adds 5 new tables. No existing tables altered.
--   agent_installers                   — non-managed installer definitions per (agent, OS)
--   test_batches                       — operational batch entity
--   test_batch_server_snapshot_status  — per-(batch, server, agent_set) snapshot state
--   test_batch_child_runs              — junction: batch → child baseline_test_runs
--   test_batch_agent_step_status       — per-(batch, server, agent_set, agent, step) drill-down

-- PostgreSQL version (default)

CREATE TABLE IF NOT EXISTS agent_installers (
    id                                  SERIAL PRIMARY KEY,
    agent_id                            INT NOT NULL REFERENCES agents(id) ON DELETE CASCADE,
    os_match_regex                      VARCHAR(255) NOT NULL,
    agent_package_url                   VARCHAR(2048) NOT NULL,
    agent_package_download_command      TEXT NOT NULL,
    agent_package_extraction_path       VARCHAR(1024) NOT NULL,
    agent_package_extraction_command    TEXT NULL,
    script_package_url                  VARCHAR(2048) NULL,
    script_package_download_command     TEXT NULL,
    script_package_extraction_path      VARCHAR(1024) NULL,
    script_package_extraction_command   TEXT NULL,
    install_command                     JSONB NOT NULL,
    uninstall_command                   JSONB NULL,
    status_command                      TEXT NOT NULL,
    command_timeout_sec                 INT NULL,
    created_at                          TIMESTAMP NOT NULL DEFAULT NOW(),
    CONSTRAINT uq_agent_installers_agent_os UNIQUE (agent_id, os_match_regex),
    CONSTRAINT ck_agent_installers_script_bundle CHECK (
        (script_package_url IS NULL AND script_package_download_command IS NULL AND script_package_extraction_path IS NULL AND script_package_extraction_command IS NULL)
     OR (script_package_url IS NOT NULL AND script_package_download_command IS NOT NULL AND script_package_extraction_path IS NOT NULL AND script_package_extraction_command IS NOT NULL)
    )
);

CREATE TABLE IF NOT EXISTS test_batches (
    id                           SERIAL PRIMARY KEY,
    name                         VARCHAR(255) NULL,
    description                  TEXT NULL,
    lab_id                       INT NOT NULL REFERENCES labs(id),
    os_parent_test_id            INT NOT NULL REFERENCES baseline_test_runs(id),
    os_baseline_snapshot_name    VARCHAR(255) NOT NULL,
    server_ids                   JSONB NOT NULL,
    agent_set_ids                JSONB NOT NULL,
    status                       VARCHAR(32) NOT NULL DEFAULT 'pending',
    failure_reason               TEXT NULL,
    created_at                   TIMESTAMP NOT NULL DEFAULT NOW(),
    started_at                   TIMESTAMP NULL,
    completed_at                 TIMESTAMP NULL,
    CONSTRAINT ck_test_batches_status CHECK (
        status IN ('pending','generating_snapshots','creating_tests','ready','running','completed','failed','cancelled')
    )
);

CREATE TABLE IF NOT EXISTS test_batch_server_snapshot_status (
    id                 SERIAL PRIMARY KEY,
    batch_id           INT NOT NULL REFERENCES test_batches(id) ON DELETE CASCADE,
    server_id          INT NOT NULL REFERENCES servers(id),
    agent_set_id       INT NOT NULL REFERENCES subgroup_definitions(id),
    status             VARCHAR(32) NOT NULL DEFAULT 'pending',
    snapshot_id        INT NULL REFERENCES snapshots(id),
    current_agent_id   INT NULL REFERENCES agents(id),
    started_at         TIMESTAMP NULL,
    completed_at       TIMESTAMP NULL,
    failure_reason     TEXT NULL,
    CONSTRAINT uq_tbsss_batch_server_set UNIQUE (batch_id, server_id, agent_set_id),
    CONSTRAINT ck_tbsss_status CHECK (
        status IN ('pending','reverting','installing','snapshotting','completed','failed')
    )
);

CREATE INDEX IF NOT EXISTS ix_tbsss_batch ON test_batch_server_snapshot_status(batch_id);

CREATE TABLE IF NOT EXISTS test_batch_child_runs (
    id                    SERIAL PRIMARY KEY,
    batch_id              INT NOT NULL REFERENCES test_batches(id) ON DELETE CASCADE,
    agent_set_id          INT NOT NULL REFERENCES subgroup_definitions(id),
    agent_set_name        VARCHAR(255) NOT NULL,
    baseline_test_run_id  INT NOT NULL REFERENCES baseline_test_runs(id),
    execution_order       INT NOT NULL,
    CONSTRAINT uq_tbcr_batch_agent_set UNIQUE (batch_id, agent_set_id),
    CONSTRAINT uq_tbcr_batch_run       UNIQUE (batch_id, baseline_test_run_id)
);

CREATE TABLE IF NOT EXISTS test_batch_agent_step_status (
    id              SERIAL PRIMARY KEY,
    batch_id        INT NOT NULL REFERENCES test_batches(id) ON DELETE CASCADE,
    server_id       INT NOT NULL REFERENCES servers(id),
    agent_set_id    INT NOT NULL REFERENCES subgroup_definitions(id),
    agent_id        INT NOT NULL REFERENCES agents(id),
    step            VARCHAR(32) NOT NULL,
    attempt         INT NOT NULL DEFAULT 1,
    status          VARCHAR(16) NOT NULL DEFAULT 'pending',
    started_at      TIMESTAMP NULL,
    completed_at    TIMESTAMP NULL,
    error_message   TEXT NULL,
    CONSTRAINT uq_tbass_row UNIQUE (batch_id, server_id, agent_set_id, agent_id, step, attempt),
    CONSTRAINT ck_tbass_step CHECK (
        step IN ('download_agent','extract_agent','download_script','extract_script','install','status_check','singletime_setup','live_action')
    ),
    CONSTRAINT ck_tbass_status CHECK (
        status IN ('pending','running','succeeded','failed','skipped')
    )
);

CREATE INDEX IF NOT EXISTS ix_tbass_batch ON test_batch_agent_step_status(batch_id);
CREATE INDEX IF NOT EXISTS ix_tbass_lookup ON test_batch_agent_step_status(batch_id, server_id, agent_set_id, agent_id);

-- SQL Server version (comment out above, uncomment below):
-- CREATE TABLE agent_installers (
--     id                                  INT IDENTITY(1,1) PRIMARY KEY,
--     agent_id                            INT NOT NULL FOREIGN KEY REFERENCES agents(id) ON DELETE CASCADE,
--     os_match_regex                      VARCHAR(255) NOT NULL,
--     agent_package_url                   VARCHAR(2048) NOT NULL,
--     agent_package_download_command      NVARCHAR(MAX) NOT NULL,
--     agent_package_extraction_path       VARCHAR(1024) NOT NULL,
--     agent_package_extraction_command    NVARCHAR(MAX) NULL,
--     script_package_url                  VARCHAR(2048) NULL,
--     script_package_download_command     NVARCHAR(MAX) NULL,
--     script_package_extraction_path      VARCHAR(1024) NULL,
--     script_package_extraction_command   NVARCHAR(MAX) NULL,
--     install_command                     NVARCHAR(MAX) NOT NULL,
--     uninstall_command                   NVARCHAR(MAX) NULL,
--     status_command                      NVARCHAR(MAX) NOT NULL,
--     command_timeout_sec                 INT NULL,
--     created_at                          DATETIME NOT NULL DEFAULT GETDATE(),
--     CONSTRAINT uq_agent_installers_agent_os UNIQUE (agent_id, os_match_regex),
--     CONSTRAINT ck_agent_installers_script_bundle CHECK (
--         (script_package_url IS NULL AND script_package_download_command IS NULL AND script_package_extraction_path IS NULL AND script_package_extraction_command IS NULL)
--      OR (script_package_url IS NOT NULL AND script_package_download_command IS NOT NULL AND script_package_extraction_path IS NOT NULL AND script_package_extraction_command IS NOT NULL)
--     )
-- );
-- CREATE TABLE test_batches (
--     id                         INT IDENTITY(1,1) PRIMARY KEY,
--     name                       VARCHAR(255) NULL,
--     description                NVARCHAR(MAX) NULL,
--     lab_id                     INT NOT NULL FOREIGN KEY REFERENCES labs(id),
--     os_parent_test_id          INT NOT NULL FOREIGN KEY REFERENCES baseline_test_runs(id),
--     os_baseline_snapshot_name  VARCHAR(255) NOT NULL,
--     server_ids                 NVARCHAR(MAX) NOT NULL,
--     agent_set_ids              NVARCHAR(MAX) NOT NULL,
--     status                     VARCHAR(32) NOT NULL DEFAULT 'pending',
--     failure_reason             NVARCHAR(MAX) NULL,
--     created_at                 DATETIME NOT NULL DEFAULT GETDATE(),
--     started_at                 DATETIME NULL,
--     completed_at               DATETIME NULL,
--     CONSTRAINT ck_test_batches_status CHECK (
--         status IN ('pending','generating_snapshots','creating_tests','ready','running','completed','failed','cancelled')
--     )
-- );
-- CREATE TABLE test_batch_server_snapshot_status (
--     id                 INT IDENTITY(1,1) PRIMARY KEY,
--     batch_id           INT NOT NULL FOREIGN KEY REFERENCES test_batches(id) ON DELETE CASCADE,
--     server_id          INT NOT NULL FOREIGN KEY REFERENCES servers(id),
--     agent_set_id       INT NOT NULL FOREIGN KEY REFERENCES subgroup_definitions(id),
--     status             VARCHAR(32) NOT NULL DEFAULT 'pending',
--     snapshot_id        INT NULL FOREIGN KEY REFERENCES snapshots(id),
--     current_agent_id   INT NULL FOREIGN KEY REFERENCES agents(id),
--     started_at         DATETIME NULL,
--     completed_at       DATETIME NULL,
--     failure_reason     NVARCHAR(MAX) NULL,
--     CONSTRAINT uq_tbsss_batch_server_set UNIQUE (batch_id, server_id, agent_set_id),
--     CONSTRAINT ck_tbsss_status CHECK (
--         status IN ('pending','reverting','installing','snapshotting','completed','failed')
--     )
-- );
-- CREATE INDEX ix_tbsss_batch ON test_batch_server_snapshot_status(batch_id);
-- CREATE TABLE test_batch_child_runs (
--     id                    INT IDENTITY(1,1) PRIMARY KEY,
--     batch_id              INT NOT NULL FOREIGN KEY REFERENCES test_batches(id) ON DELETE CASCADE,
--     agent_set_id          INT NOT NULL FOREIGN KEY REFERENCES subgroup_definitions(id),
--     agent_set_name        VARCHAR(255) NOT NULL,
--     baseline_test_run_id  INT NOT NULL FOREIGN KEY REFERENCES baseline_test_runs(id),
--     execution_order       INT NOT NULL,
--     CONSTRAINT uq_tbcr_batch_agent_set UNIQUE (batch_id, agent_set_id),
--     CONSTRAINT uq_tbcr_batch_run       UNIQUE (batch_id, baseline_test_run_id)
-- );
-- CREATE TABLE test_batch_agent_step_status (
--     id              INT IDENTITY(1,1) PRIMARY KEY,
--     batch_id        INT NOT NULL FOREIGN KEY REFERENCES test_batches(id) ON DELETE CASCADE,
--     server_id       INT NOT NULL FOREIGN KEY REFERENCES servers(id),
--     agent_set_id    INT NOT NULL FOREIGN KEY REFERENCES subgroup_definitions(id),
--     agent_id        INT NOT NULL FOREIGN KEY REFERENCES agents(id),
--     step            VARCHAR(32) NOT NULL,
--     attempt         INT NOT NULL DEFAULT 1,
--     status          VARCHAR(16) NOT NULL DEFAULT 'pending',
--     started_at      DATETIME NULL,
--     completed_at    DATETIME NULL,
--     error_message   NVARCHAR(MAX) NULL,
--     CONSTRAINT uq_tbass_row UNIQUE (batch_id, server_id, agent_set_id, agent_id, step, attempt),
--     CONSTRAINT ck_tbass_step CHECK (
--         step IN ('download_agent','extract_agent','download_script','extract_script','install','status_check','singletime_setup','live_action')
--     ),
--     CONSTRAINT ck_tbass_status CHECK (
--         status IN ('pending','running','succeeded','failed','skipped')
--     )
-- );
-- CREATE INDEX ix_tbass_batch ON test_batch_agent_step_status(batch_id);
-- CREATE INDEX ix_tbass_lookup ON test_batch_agent_step_status(batch_id, server_id, agent_set_id, agent_id);
