-- ============================================================
-- View: dbo.vw_forecast_output_latest
-- ------------------------------------------------------------
-- Purpose:
--   dbo.forecast_output is append-only — every --write-db run
--   adds a new run_date batch rather than replacing the last
--   one (see loader.py's write_outputs() docstring). This view
--   always resolves to "the current forecast": the most recent
--   run_date, restricted to the models that actually deliver a
--   forecast row (Prophet, Naive-3mo, Naive-12mo). Blocked
--   items have no row in forecast_output at all — that's the
--   routing working as intended, not something this view needs
--   to handle.
--
--   First 6 months only (Step S4): production batches now hold
--   24 months, but this view keeps today's meaning so Power BI
--   totals do not jump. The month position is ranked within the
--   batch, so batches written before the horizon column existed
--   (6 months, horizon NULL) pass through unchanged. All 24
--   months are in dbo.vw_forecast_output_detail.
--
--   One row per item and month (Step S5b): a batch of B2B and
--   Website rows is summed back to the all-channel number, so
--   the 9 columns and their types stay as Power BI reads them
--   (E27). The sums are cast back to DECIMAL(12, 2). A summed
--   row shows the family and model of its largest row and the
--   sum of the bounds (schema-v2.md section 5, decision 2). An
--   ALL batch has one row per item and month and passes through
--   unchanged.
--
--   Layers (Step S8): launch rows (model 'Launch', can be negative)
--   are summed in, so the total includes launches. Family and model
--   come from the largest BASELINE row; only an item and month with
--   launch rows and no baseline row (a new product) shows 'Launch'.
--   Promotion rows (Step S10, model 'Promotion', can be negative) are
--   summed in the same way and never change the baseline's label.
--
-- Needs: database/migrations/2026-12-13_forecast_output_channel.sql
--   and 2026-12-13_forecast_output_layer.sql run first.
--
-- Consumers:
--   - Power BI (Daylight Dashboards 3.7.pbix), table
--     "Forecast Qty (Prophet)", shown alongside the BDM
--     forecast in the Global - Demand Planning page.
--   - Ad-hoc review in SSMS.
--
-- Re-runnable:
--   CREATE OR ALTER — safe to run this script again any time
--   the definition changes. No data is touched; this is a
--   read-only view over forecast_output.
-- ============================================================

CREATE OR ALTER VIEW dbo.vw_forecast_output_latest AS
WITH latest AS (
    SELECT
        item_code,
        family,
        year_month,
        yhat,
        yhat_lower,
        yhat_upper,
        model,
        run_kind,
        run_date,
        DENSE_RANK() OVER (ORDER BY year_month) AS month_position,
        ROW_NUMBER() OVER (PARTITION BY item_code, year_month
                           ORDER BY CASE WHEN layer = 'baseline' THEN 0 ELSE 1 END,
                                    yhat DESC, channel) AS size_rank
    FROM dbo.forecast_output
    WHERE run_date = (SELECT MAX(run_date) FROM dbo.forecast_output)
      AND model IN ('Prophet', 'Naive-3mo', 'Naive-12mo', 'Launch', 'Promotion')
)
SELECT
    item_code,
    MAX(CASE WHEN size_rank = 1 THEN family END)  AS family,
    year_month,
    CAST(SUM(yhat)       AS DECIMAL(12, 2))       AS yhat,
    CAST(SUM(yhat_lower) AS DECIMAL(12, 2))       AS yhat_lower,
    CAST(SUM(yhat_upper) AS DECIMAL(12, 2))       AS yhat_upper,
    MAX(CASE WHEN size_rank = 1 THEN model END)   AS model,
    MAX(run_kind)                                 AS run_kind,
    MAX(run_date)                                 AS run_date
FROM latest
WHERE month_position <= 6
GROUP BY item_code, year_month;
GO
