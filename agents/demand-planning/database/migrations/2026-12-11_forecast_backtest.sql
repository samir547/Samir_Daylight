-- ============================================================
-- Table: dbo.forecast_backtest
-- ------------------------------------------------------------
-- Purpose:
--   Forecast against actual from development runs, for the six
--   months after each run's last training month. One row per
--   origin, item and month. These forecasts were never
--   delivered: they use today's product list on past history.
--
-- Deployment:
--   Run by hand once, BEFORE re-running
--   database/views/vw_forecast_accuracy_by_lag.sql, which
--   reads this table. Application code never creates it.
--   Filled by: python -m evaluation.backtest_capture
--
-- Columns worth a note:
--   origin     Last training month (YYYY-MM).
--   horizon    Months from origin to year_month, 1-6. Counted
--              as in dbo.forecast_delivered_accuracy.
--   actual     Non-Amazon units; 0 if no sale that month.
--              Only closed months are loaded.
--   loaded_at  When the origin was loaded (UTC).
--
-- Creates the table only if it does not exist.
-- ============================================================

IF OBJECT_ID('dbo.forecast_backtest', 'U') IS NULL
CREATE TABLE dbo.forecast_backtest (
    origin      NVARCHAR(7)    NOT NULL,
    item_code   NVARCHAR(50)   NOT NULL,
    model       NVARCHAR(20)   NOT NULL,
    year_month  NVARCHAR(7)    NOT NULL,
    horizon     INT            NOT NULL,
    yhat        DECIMAL(12, 2) NOT NULL,
    actual      DECIMAL(12, 2) NOT NULL,
    loaded_at   DATETIME2      NOT NULL,
    CONSTRAINT PK_forecast_backtest
        PRIMARY KEY (origin, item_code, year_month)
);
