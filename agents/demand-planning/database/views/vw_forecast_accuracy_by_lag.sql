-- ============================================================
-- View: dbo.vw_forecast_accuracy_by_lag
-- ------------------------------------------------------------
-- Purpose:
--   Accuracy of delivered batches by how long before the sale
--   the forecast was made. One row per batch and horizon, at
--   item level, complete months only.
--
--     lag_label '5 months before' = horizon 6, the main KPI
--     lag_label '1 month before'  = horizon 2
--     NULL for every other horizon
--
--   Horizon counts from the last training month. A cycle runs
--   the month after that one closes, so the label is one lower
--   than the horizon. This assumes the cycle runs on time: a
--   late run was made closer to the sale than its label says.
--
--   A month that cannot be scored yet has no row. Development
--   batches are horizon 7-12, so they are never labelled.
--
-- WAPE and bias come from dbo.vw_forecast_delivered_accuracy,
-- which must exist first. To combine batches, sum the unit
-- columns and divide after. Percentages cannot be averaged.
--
-- Re-runnable: CREATE OR ALTER, read-only.
-- ============================================================

CREATE OR ALTER VIEW dbo.vw_forecast_accuracy_by_lag AS
SELECT
    run_date,
    training_basis,
    first_forecast_month,
    year_month,
    horizon,
    CASE horizon
        WHEN 2 THEN '1 month before'
        WHEN 6 THEN '5 months before'
    END              AS lag_label,
    series_count     AS item_count,
    forecast_units,
    actual_units,
    abs_error_units,
    wape_pct,
    bias_pct
FROM dbo.vw_forecast_delivered_accuracy
WHERE grain = 'item';
GO
