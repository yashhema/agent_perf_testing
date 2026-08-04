-- Adds the 'server_steady_transactional' template type.
--
-- New TemplateType enum member (models/enums.py) for the transaction-oriented
-- variant of server-steady: op mix work 55 / file 25 / networkclient 10 /
-- disk 8 / cpu_spike 1 / suspicious 1, run at -Jintensity=0.5.
--
-- NOTE: SQLAlchemy's Enum() persists the enum MEMBER NAME, not its value, so
-- the stored string is 'server_steady_transactional' (underscores), NOT
-- 'server-steady-transactional'.
--
-- Apply on SQL Server / generic. PostgreSQL: see *_postgres.sql sibling.
-- Restart the orchestrator afterwards.

-- The CHECK constraint that SQLAlchemy emitted for scenarios.template_type is
-- auto-named (e.g. ck_scenarios_templatetype / CK__scenarios__templ__XXXXXXXX),
-- so resolve it instead of hardcoding a name.
DECLARE @constraint_name SYSNAME;
DECLARE @sql NVARCHAR(MAX);

SELECT TOP 1 @constraint_name = cc.name
FROM sys.check_constraints cc
JOIN sys.columns c
  ON c.object_id = cc.parent_object_id
 AND c.column_id = cc.parent_column_id
WHERE cc.parent_object_id = OBJECT_ID('scenarios')
  AND c.name = 'template_type';

IF @constraint_name IS NOT NULL
BEGIN
    SET @sql = N'ALTER TABLE scenarios DROP CONSTRAINT ' + QUOTENAME(@constraint_name);
    EXEC sp_executesql @sql;
END

ALTER TABLE scenarios
    ADD CONSTRAINT ck_scenarios_template_type CHECK (
        template_type IN (
            'server_normal',
            'server_file_heavy',
            'db_load',
            'server_steady',
            'server_steady_transactional'
        )
    );
