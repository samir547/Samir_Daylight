"""
All SQL used by the pipeline, as named string constants.

The heavy lifting (cleaning, attribution, monthly aggregation) is already done
in [dbo].[forecast_training_data], so we read from that staging table directly
instead of rebuilding from raw INVOICES_TEMP on every run.
"""

# Clean, validated, pre-aggregated training data.
# Grain: Item × BDM × Region × Month (Jan 2018 onward, no upper bound — the
# newest month may be partial; analysis/month_completeness.py decides which
# month is safe to anchor on).
TRAINING_DATA = """
SELECT *
FROM [dbo].[forecast_training_data]
"""

# BDM manual forecasts, unpivoted from wide (Jan..Dec columns) to long (one row
# per month). Monthly figures are stored as NVARCHAR and coerced to DECIMAL.
#
# No year filter. [dbo].[BDM] is one row per (Item_No, BDM, Year) and currently
# holds both 2026 and 2027 rows for the same items (2027 planning has started).
# This query returns EVERY year present — the old :bdm_year filter and the
# single-year guardrail it existed for are gone, because
# evaluation.benchmark._bdm_month_col() now builds its join key from each row's
# own `forecast_year` column instead of a global constant, so multi-year rows
# can no longer collide under one month label. loader.load_bdm_forecasts() no
# longer binds a year parameter for this query.
BDM_FORECASTS = """
SELECT
    Item_No                         AS item_code,
    BDM                             AS bdm_code,
    Region                          AS region,
    Rating                          AS rating,
    [Year]                          AS forecast_year,
    month_name,
    TRY_CAST(qty AS DECIMAL(10, 2)) AS bdm_forecast_qty
FROM [dbo].[BDM]
UNPIVOT (
    qty FOR month_name IN
        (Jan, Feb, Mar, Apr, May, Jun, Jul, Aug, Sep, Oct, Nov, Dec)
) AS unpvt
WHERE Region IS NOT NULL
"""

# Active products: items present on the BDM sheet that also still have recent
# trading activity in the training data. The cut-off is config.ACTIVE_SINCE,
# bound as :active_since (loader.load_active_products) — it is NOT rolled
# automatically, bump it by hand in config.py.
ACTIVE_PRODUCTS = """
SELECT DISTINCT Item_No AS item_code
FROM [dbo].[BDM]
WHERE Region IS NOT NULL
  AND Item_No IN (
    SELECT DISTINCT item_code
    FROM [dbo].[forecast_training_data]
    WHERE year_month >= :active_since
  )
"""

# Product Family reporting tag, keyed on item_code.
# Source: [MASTER RODUCT TABLE] (sic — the table name has a typo in the DB).
# [NAME] is 99.9% unique; the lone duplicate (SN1200B) is outside the pipeline's
# item-code prefix gate, so a straight read cannot fan out the item-level join.
# DISTINCT guards against that edge case regardless.
MASTER_PRODUCT = """
SELECT DISTINCT
    TRIM([NAME])            AS item_code,
    [PRODUCT FAMILY]        AS family
FROM [dbo].[MASTER RODUCT TABLE]
WHERE [NAME] IS NOT NULL
"""

# Old → new product-code successor relation, with the review context needed to
# decide whether a family may be pooled and when its changeover happened.
# [product_successor_map] is the clean, derived relation (one row per old→new
# pairing); [product_successor_review] is the audit trail it was derived from.
# Both are maintained outside this pipeline — read-only here.
SUCCESSOR_MAP = """
SELECT
    m.map_id,
    m.review_id,
    m.old_item_code,
    m.new_item_code,
    m.source,
    m.confidence,
    r.status,
    r.estimated_changeover
FROM [dbo].[product_successor_map] m
LEFT JOIN [dbo].[product_successor_review] r
       ON r.review_id = m.review_id
"""

# ── Channel tag inputs (Step S5a, N-05), read-only ────────────────────────────
# Rep -> Territory group and Territory.Channel. CUSTOMERS.BDM (bdm_name in the
# training table) matches Territory.Department.
TERRITORY = """
SELECT BDM, Department, Territory, Company, Channel
FROM [dbo].[Territory]
"""

# Customer-level detail the training table has summed away: SECTOR (for the
# intercompany rule) and, for customers with no CUSTOMERS record, the rep on the
# invoice line. The key columns and filters copy forecast_training_data.sql
# exactly, so each line here falls inside one training row
# (item_code, bdm_name, territory, channel, year_month).
CUSTOMER_EXTRAS = """
SELECT
    TRIM(i.Item_Code)                         AS item_code,
    COALESCE(c.BDM, 'Unattributed')           AS bdm_name,
    c.TERRITORY                               AS territory,
    c.CHANNEL                                 AS channel,
    FORMAT(COALESCE(TRY_CONVERT(DATE, RIGHT(i.Date, 10), 103),
                    TRY_CAST(RIGHT(i.Date, 10) AS DATE)), 'yyyy-MM') AS year_month,
    i.Customer_No                             AS customer_no,
    c.SECTOR                                  AS sector,
    CASE WHEN c.ID IS NULL THEN 1 ELSE 0 END  AS no_record,
    CASE WHEN c.ID IS NULL THEN i.Salesman END      AS invoice_rep_code,
    CASE WHEN c.ID IS NULL THEN i.Salesman_Full END AS invoice_rep_name,
    SUM(TRY_CAST(REPLACE(i.Qty, ',', '') AS DECIMAL(10,2))) AS units
FROM [dbo].[INVOICES_TEMP] i
LEFT JOIN [dbo].[CUSTOMERS] c ON i.Customer_No = c.ID
WHERE i.Item_Code NOT IN ('DISCOUNT', 'Shipping Charge', 'SHIP')
  AND TRY_CAST(REPLACE(i.Qty, ',', '') AS DECIMAL(10,2)) > 0
  AND (LEFT(TRIM(i.Item_Code), 2) IN ('DN')
    OR LEFT(TRIM(i.Item_Code), 1) IN ('A', 'D', 'E', 'U'))
GROUP BY
    TRIM(i.Item_Code), COALESCE(c.BDM, 'Unattributed'), c.TERRITORY, c.CHANNEL,
    FORMAT(COALESCE(TRY_CONVERT(DATE, RIGHT(i.Date, 10), 103),
                    TRY_CAST(RIGHT(i.Date, 10) AS DATE)), 'yyyy-MM'),
    i.Customer_No, c.SECTOR, CASE WHEN c.ID IS NULL THEN 1 ELSE 0 END,
    CASE WHEN c.ID IS NULL THEN i.Salesman END,
    CASE WHEN c.ID IS NULL THEN i.Salesman_Full END
"""

# ── Duplicate-batch check (read-only) ─────────────────────────────────────────
# The first forecast month of the newest batch is derived rather than stored, so
# the check needs no schema change. Same MAX(run_date) rule as
# dbo.vw_forecast_output_latest, so "latest" means what Power BI shows.
FORECAST_OUTPUT_EXISTS = """
SELECT OBJECT_ID('dbo.forecast_output', 'U') AS table_id
"""

LATEST_BATCH_FIRST_MONTH = """
SELECT MIN(year_month) AS first_month
FROM dbo.forecast_output
WHERE run_date = (SELECT MAX(run_date) FROM dbo.forecast_output)
"""

# ── Delivered-forecast scoring (evaluation/delivered_accuracy.py) ─────────────
# Same model filter as dbo.vw_forecast_output_latest: what the business received.
# 'Launch' (Step S8) and 'Promotion' (S10) rows are written in channel batches (Step
# S5c-A); the scorer adds every row of an item and month up before scoring. No layer
# or channel column is read, so this runs before the forecast_output migrations.
DELIVERED_FORECASTS = """
SELECT item_code, family, year_month, yhat, yhat_lower, yhat_upper, model, run_date
FROM dbo.forecast_output
WHERE model IN ('Prophet', 'Naive-3mo', 'Naive-12mo', 'Launch', 'Promotion')
"""

# Only development runs write to forecast_accuracy, so its run_dates identify them.
DEVELOPMENT_RUN_DATES = """
SELECT DISTINCT run_date
FROM dbo.forecast_accuracy
"""

# ── Optional write-back targets ───────────────────────────────────────────────

# Grain change (2026-07): forecasts are now item-level, so bdm_name is dropped
# from both tables and `family` (Product Family reporting tag) is added.
# NOTE: these are IF-NOT-EXISTS creates — an already-existing table at the old
# (bdm_name) grain is NOT altered here. Drop dbo.forecast_output /
# dbo.forecast_accuracy once before the first item-grain --write-db run so the
# new schema takes effect.
CREATE_FORECAST_OUTPUT = """
IF OBJECT_ID('dbo.forecast_output', 'U') IS NULL
CREATE TABLE dbo.forecast_output (
    item_code   NVARCHAR(50),
    family      NVARCHAR(200),
    year_month  NVARCHAR(7),
    yhat        DECIMAL(12, 2),
    yhat_lower  DECIMAL(12, 2),
    yhat_upper  DECIMAL(12, 2),
    model       NVARCHAR(20),
    run_kind    NVARCHAR(20),
    run_date    DATETIME2,
    horizon     INT,
    is_unvalidated BIT NOT NULL DEFAULT 0,
    channel     NVARCHAR(20) NOT NULL DEFAULT 'ALL',
    channel_group NVARCHAR(50) NULL,
    location    NVARCHAR(20) NULL,
    layer       NVARCHAR(20) NOT NULL DEFAULT 'baseline',
    launch_name NVARCHAR(100) NULL
)
"""

CREATE_FORECAST_ACCURACY = """
IF OBJECT_ID('dbo.forecast_accuracy', 'U') IS NULL
CREATE TABLE dbo.forecast_accuracy (
    item_code   NVARCHAR(50),
    family      NVARCHAR(200),
    model       NVARCHAR(20),
    mae         DECIMAL(12, 2),
    rmse        DECIMAL(12, 2),
    mape_pct    DECIMAL(12, 2),
    n_train_months INT,
    n_test_months  INT,
    run_date    DATETIME2
)
"""
