-- ============================================================
-- Migration: dbo.forecast_output gets horizon and is_unvalidated
-- Step S4 (N-03, 24-month horizon). Run BY HAND, once, BEFORE the
-- first --write-db of the code that writes 24 months.
-- ------------------------------------------------------------
-- horizon        : months after the batch's last training month
--                  (production 1-24, development 7-12). NULL on
--                  rows written before this migration.
-- is_unvalidated : 1 when horizon > 12 (Q7, ASSUMED). 0 on rows
--                  written before this migration.
--
-- ADD columns only: no drop, no UPDATE of existing rows.
-- Safe to run twice: each column is added only if missing.
-- If the code runs first, --write-db stops with "missing
-- column(s)" and writes nothing.
--
-- Run order: 1. this file  2. vw_forecast_output_latest.sql
--            3. vw_forecast_output_detail.sql  4. deploy code
-- ============================================================

IF COL_LENGTH('dbo.forecast_output', 'horizon') IS NULL
    ALTER TABLE dbo.forecast_output ADD horizon INT NULL;
GO

IF COL_LENGTH('dbo.forecast_output', 'is_unvalidated') IS NULL
    ALTER TABLE dbo.forecast_output ADD is_unvalidated BIT NOT NULL
        CONSTRAINT DF_forecast_output_is_unvalidated DEFAULT 0;
GO
