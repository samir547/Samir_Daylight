-- ============================================================
-- View: dbo.vw_forecast_output_detail
-- ------------------------------------------------------------
-- Purpose:
--   The newest forecast batch at full length (Step S4, N-03):
--   all 24 months of a production batch, with horizon and the
--   is_unvalidated flag (1 for months 13-24, Q7 ASSUMED).
--   dbo.vw_forecast_output_latest keeps showing only the first
--   6 months; this view is where the rest is read.
--
--   channel is ALL, or B2B / Website in a channel batch (Step
--   S5b). location is the stored value, else the SKU prefix (Q9
--   ASSUMED): D UK, E EU, U US, A AU, anything else UNKNOWN.
--   channel_group is Southern, Northern or Other on EU B2B rows of
--   a channel batch (Step S11, E-01), else NULL (not split).
--
--   layer is baseline, or launch with its launch_name (Step S8), or
--   promotion with no launch_name (Step S10).
--
-- Needs: database/migrations/2026-12-12_forecast_output_horizon.sql,
--   2026-12-13_forecast_output_channel.sql and
--   2026-12-13_forecast_output_layer.sql and
--   2026-12-13_forecast_output_channel_group.sql run first.
--
-- Re-runnable: CREATE OR ALTER, read-only over forecast_output.
-- ============================================================

CREATE OR ALTER VIEW dbo.vw_forecast_output_detail AS
SELECT
    item_code,
    family,
    channel,
    channel_group,
    COALESCE(location, CASE SUBSTRING(item_code, 1, 1)
        WHEN 'D' THEN 'UK'
        WHEN 'E' THEN 'EU'
        WHEN 'U' THEN 'US'
        WHEN 'A' THEN 'AU'
        ELSE 'UNKNOWN'
    END)            AS location,
    layer,
    launch_name,
    year_month,
    horizon,
    is_unvalidated,
    yhat,
    yhat_lower,
    yhat_upper,
    model,
    run_kind,
    run_date
FROM dbo.forecast_output
WHERE run_date = (SELECT MAX(run_date) FROM dbo.forecast_output)
  AND model IN ('Prophet', 'Naive-3mo', 'Naive-12mo', 'Launch', 'Promotion');
GO
