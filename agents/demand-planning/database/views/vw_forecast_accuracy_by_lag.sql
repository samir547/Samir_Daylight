-- ============================================================
-- View: dbo.vw_forecast_accuracy_by_lag
-- ------------------------------------------------------------
-- Purpose:
--   Accuracy by how long before the sale the forecast was
--   made, for delivered batches and for back-tests. One row
--   per batch (or back-test origin) and horizon, at item
--   level, complete months only.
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
--   training_basis 'backtest' = dbo.forecast_backtest. These
--   were never delivered, so run_date is NULL, and they use
--   today's product list, so they look slightly better than a
--   real delivery. Origins overlap: they score many of the
--   same months. Filter on training_basis to keep them apart.
--
-- Delivered WAPE and bias come from dbo.vw_forecast_delivered_accuracy,
-- which must exist first, as must dbo.forecast_backtest. The
-- back-test part repeats its formulas. To combine batches, sum the unit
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
WHERE grain = 'item'

UNION ALL

SELECT
    CAST(NULL AS DATETIME2)  AS run_date,
    'backtest'               AS training_basis,
    first_forecast_month,
    year_month,
    horizon,
    CASE horizon
        WHEN 2 THEN '1 month before'
        WHEN 6 THEN '5 months before'
    END                      AS lag_label,
    COUNT(*)                 AS item_count,
    SUM(yhat)                AS forecast_units,
    SUM(actual)              AS actual_units,
    SUM(ABS(yhat - actual))  AS abs_error_units,
    CAST(100.0 * SUM(ABS(yhat - actual))
         / NULLIF(SUM(actual), 0) AS DECIMAL(12, 2)) AS wape_pct,
    CAST(100.0 * (SUM(yhat) - SUM(actual))
         / NULLIF(SUM(actual), 0) AS DECIMAL(12, 2)) AS bias_pct
FROM (
    SELECT origin, year_month, horizon, yhat, actual,
           MIN(year_month) OVER (PARTITION BY origin) AS first_forecast_month
    FROM dbo.forecast_backtest
) AS b
GROUP BY first_forecast_month, year_month, horizon;
GO
