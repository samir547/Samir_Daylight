-- ============================================================
-- Migration: dbo.forecast_output gets channel and location
-- Step S5b (N-05, forecast per channel; schema-v2.md sections 1, 4).
-- Run BY HAND, once, BEFORE the first --write-db of the code that
-- writes these columns.
-- ------------------------------------------------------------
-- channel  : ALL (one row per item and month, as before), or B2B /
--            Website. A batch holds ALL rows or channel rows, never
--            both; the writer rejects anything else. Existing rows
--            get ALL.
-- location : NULL until a location rule exists (Q9 ASSUMED); the
--            views show the SKU prefix instead.
--
-- ADD columns only: no drop, no UPDATE of existing rows.
-- Safe to run twice: each column is added only if missing.
-- If the code runs first, --write-db stops with "missing
-- column(s) ['channel', 'location']" and writes nothing.
--
-- Channel batches are not written until Step S5c (accuracy key).
--
-- Run order: 1. this file  2. vw_forecast_output_latest.sql
--            3. vw_forecast_output_detail.sql  4. deploy code
-- ============================================================

IF COL_LENGTH('dbo.forecast_output', 'channel') IS NULL
    ALTER TABLE dbo.forecast_output ADD channel NVARCHAR(20) NOT NULL
        CONSTRAINT DF_forecast_output_channel DEFAULT 'ALL';
GO

IF COL_LENGTH('dbo.forecast_output', 'location') IS NULL
    ALTER TABLE dbo.forecast_output ADD location NVARCHAR(20) NULL;
GO
