-- ============================================================
-- Migration: dbo.forecast_output gets channel_group
-- Step S11 (E-01, EU B2B Southern/Northern split; schema-v2.md
-- sections 1, 4). Run BY HAND, once, BEFORE the first --write-db
-- of the code that writes this column.
-- ------------------------------------------------------------
-- channel_group : NULL = not split (every ALL row, Website rows,
--                 non-EU B2B rows). Southern, Northern or Other on
--                 EU B2B rows of a channel batch (Q19, Q12 ASSUMED).
--                 Existing rows stay NULL.
--
-- ADD column only: no drop, no UPDATE of existing rows.
-- Safe to run twice: the column is added only if missing.
-- If the code runs first, --write-db stops with "missing
-- column(s) ['channel_group']" and writes nothing.
--
-- Group rows are not written until Step S5c (the writer refuses
-- them); until then every written row has channel_group NULL.
--
-- Run order: 1. 2026-12-13_forecast_output_channel.sql and
--               2026-12-13_forecast_output_layer.sql
--            2. this file  3. vw_forecast_output_latest.sql
--            4. vw_forecast_output_detail.sql  5. deploy code
-- ============================================================

IF COL_LENGTH('dbo.forecast_output', 'channel_group') IS NULL
    ALTER TABLE dbo.forecast_output ADD channel_group NVARCHAR(50) NULL;
GO
