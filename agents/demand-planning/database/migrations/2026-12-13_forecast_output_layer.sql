-- ============================================================
-- Migration: dbo.forecast_output gets layer and launch_name
-- Step S8 (N-06 launch layer, X-01, X-02; schema-v2.md sections 1, 4).
-- Run BY HAND, once, BEFORE the first --write-db of the code that
-- writes these columns.
-- ------------------------------------------------------------
-- layer       : baseline (every row so far and today's pipeline),
--               promotion (S10) or launch (can be negative). A
--               total across layers is never stored.
-- launch_name : the launch a launch row belongs to; NULL otherwise.
--               Two launches on one item and month are two rows.
--
-- ADD columns only: no drop, no UPDATE of existing rows.
-- Safe to run twice: each column is added only if missing.
-- If the code runs first, --write-db stops with "missing
-- column(s) ['layer', 'launch_name']" and writes nothing.
--
-- Launch rows are not written until Step S5c (channel batches).
--
-- Run order: 1. 2026-12-13_forecast_output_channel.sql
--            2. this file  3. vw_forecast_output_latest.sql
--            4. vw_forecast_output_detail.sql  5. deploy code
-- ============================================================

IF COL_LENGTH('dbo.forecast_output', 'layer') IS NULL
    ALTER TABLE dbo.forecast_output ADD layer NVARCHAR(20) NOT NULL
        CONSTRAINT DF_forecast_output_layer DEFAULT 'baseline';
GO

IF COL_LENGTH('dbo.forecast_output', 'launch_name') IS NULL
    ALTER TABLE dbo.forecast_output ADD launch_name NVARCHAR(100) NULL;
GO
