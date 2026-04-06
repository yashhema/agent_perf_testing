-- Migration: add_snapshot_agent_metadata
-- Date: 2026-04-03
-- Description: Add agent_metadata JSON column to snapshots table

ALTER TABLE snapshots ADD COLUMN agent_metadata JSONB;

-- SQL Server variant:
-- ALTER TABLE snapshots ADD agent_metadata NVARCHAR(MAX);
