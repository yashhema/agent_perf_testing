-- Migration: EUC Lab tables — SQL Server variant.

IF NOT EXISTS (SELECT 1 FROM sys.tables WHERE name = 'euc_uploads')
BEGIN
    CREATE TABLE euc_uploads (
        id              INT IDENTITY(1,1) PRIMARY KEY,
        test_case_id    NVARCHAR(255) NOT NULL,
        agent_name      NVARCHAR(255) NOT NULL,
        agent_version   NVARCHAR(128) NOT NULL,
        host_name       NVARCHAR(255) NOT NULL,
        cycle_count     INT NOT NULL,
        folder_path     NVARCHAR(1024) NOT NULL,
        status          NVARCHAR(32) NOT NULL CONSTRAINT df_euc_uploads_status DEFAULT 'ok',
        uploaded_at     DATETIME2 NOT NULL CONSTRAINT df_euc_uploads_uploaded_at DEFAULT SYSUTCDATETIME(),
        notes           NVARCHAR(MAX) NULL,
        CONSTRAINT uq_euc_uploads_tc_agent_version UNIQUE (test_case_id, agent_name, agent_version)
    );
END;

IF NOT EXISTS (SELECT 1 FROM sys.tables WHERE name = 'euc_cycles')
BEGIN
    CREATE TABLE euc_cycles (
        id                       INT IDENTITY(1,1) PRIMARY KEY,
        upload_id                INT NOT NULL,
        cycle_number             INT NOT NULL,
        procyon_run_id           NVARCHAR(64) NULL,
        procyon_overall_score    FLOAT NULL,
        procyon_word_score       FLOAT NULL,
        procyon_excel_score      FLOAT NULL,
        procyon_ppt_score        FLOAT NULL,
        procyon_outlook_score    FLOAT NULL,
        procyon_per_task_json    NVARCHAR(MAX) NULL,
        stats_aggregated_json    NVARCHAR(MAX) NULL,
        sample_count             INT NULL,
        duration_seconds         FLOAT NULL,
        CONSTRAINT fk_euc_cycles_upload FOREIGN KEY (upload_id) REFERENCES euc_uploads(id) ON DELETE CASCADE
    );
    CREATE INDEX ix_euc_cycles_upload_id ON euc_cycles(upload_id);
END;
