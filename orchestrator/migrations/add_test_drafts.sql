-- Migration: add_test_drafts
-- Date: 2026-04-03
-- Description: Add test_drafts table for wizard auto-save/resume

CREATE TABLE test_drafts (
    id              SERIAL PRIMARY KEY,
    name            VARCHAR(255),
    lab_id          INTEGER REFERENCES labs(id),
    current_step    INTEGER NOT NULL DEFAULT 1,
    draft_data      JSONB NOT NULL DEFAULT '{}',
    created_at      TIMESTAMP NOT NULL DEFAULT NOW(),
    updated_at      TIMESTAMP NOT NULL DEFAULT NOW()
);

-- SQL Server variant:
-- CREATE TABLE test_drafts (
--     id              INT IDENTITY(1,1) PRIMARY KEY,
--     name            NVARCHAR(255),
--     lab_id          INT REFERENCES labs(id),
--     current_step    INT NOT NULL DEFAULT 1,
--     draft_data      NVARCHAR(MAX) NOT NULL DEFAULT '{}',
--     created_at      DATETIME2 NOT NULL DEFAULT GETUTCDATE(),
--     updated_at      DATETIME2 NOT NULL DEFAULT GETUTCDATE()
-- );
