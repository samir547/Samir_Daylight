# Demand Planning Agent — Monthly Item Forecast

Forecasts monthly unit demand for **The Daylight Company** (UK lighting
manufacturer: lamps, magnifiers, therapy lights) at **item-code** grain, 24
months ahead (months 13-24 flagged unvalidated), split into B2B and Website, and
writes the result to Azure SQL for Power BI.

It is a hybrid forecaster: each item is classified by its demand pattern and
routed to the model that suits it (Facebook Prophet, or one of two trailing
averages). Items with too little history or no usable signal get **no forecast**
by design, and the reason is recorded.

> **Read this first if you are taking the project over:**
> [`HOW_IT_WORKS.md`](HOW_IT_WORKS.md) explains the design, why each model was
> chosen, what is good and bad about the data, and the **open issues**.
> This README covers setup, running, operating and the outputs.

---

## At a glance

| | |
|---|---|
| **Scope** | Non-Amazon sales (direct / wholesale / distributor channels). **Amazon is excluded** — see [Scope and caveats](#scope-and-caveats). |
| **Grain / horizon** | One forecast per `item_code` per month, 24 months ahead in production (months 13-24 flagged `is_unvalidated`); development runs stay at 6. BDM is *not* a modelling dimension |
| **Channels and layers** | The item forecast is split by share into B2B and Website, and EU (E-prefix) B2B into Southern / Northern / Other. Launch and promotion layers come from input files (empty by default). See [Channels, groups and layers](#3c-channels-groups-layers-and-input-files) |
| **History used** | Jan 2018 onward, monthly |
| **Models** | Prophet (Smooth / Erratic demand with ≥ 24 months history) · Naive-3mo (now a 6-month average) and Naive-12mo trailing averages (Lumpy / Intermittent demand) · *Blocked* (no forecast) |
| **Latest run** (anchor month 2026-11, S12 acceptance run) | 217 items forecast (Prophet 162 · Naive-3mo 23 · Naive-12mo 32); 55 of 272 routed items blocked (20%) |
| **Source of truth** | `dbo.forecast_training_data` (rebuilt from `dbo.INVOICES_TEMP` by this repo) |
| **Destination** | `dbo.forecast_output`, view `dbo.vw_forecast_output_latest` (first 6 months, one row per item and month) → Power BI; `dbo.vw_forecast_output_detail` (all 24 months, channel, group, layer); `dbo.forecast_delivered_accuracy` for tracking accuracy. `dbo.forecast_accuracy` is development history only |
| **Runs** | Monthly, unattended, via `run_forecast_cycle.sh` (Linux VM + cron) |
| **Stack** | Python 3.10+, Prophet, pandas, SQLAlchemy + pyodbc, Azure SQL |

### Accuracy in one paragraph

Scored by a development run on a held-out six-month window against a "same month
last year" baseline (like-for-like, 895 item-months): Prophet WAPE **50.9%** vs **62.2%** baseline
(n = 799); Naive-12mo 57.3% vs 59.9%; Naive-3mo 76.5% vs 106.3% (n = 28, low
confidence). The forecast leans about **10% low** overall, as does the baseline.
WAPE is the metric to use — MAPE explodes on low-volume items. Full results and
caveats: [`HOW_IT_WORKS.md`](HOW_IT_WORKS.md#7-evaluation).

### Scope and caveats

- **Amazon sales are excluded.** Rows in `INVOICES_TEMP` for Amazon are *sell-in*
  (bulk replenishment orders to Amazon's warehouses), not consumer demand, and
  they corrupt seasonality learning. The correct Amazon demand signal is Vendor
  Central sell-out, handled by a separate workstream (`agents/amazon-*`). The
  Power BI series from this agent should be labelled **"excl. Amazon"**.
- **The BDM benchmark is currently not like-for-like.** The BDM manual forecast
  sheet includes Amazon volume (≈ 24% of the Apr–Sep 2026 BDM plan); this
  pipeline's actuals and forecasts do not. Do not read the BDM win-rates in
  `benchmark_comparison.csv` as a verdict. The prior-year comparison *is*
  like-for-like. See [open issues](HOW_IT_WORKS.md#9-open-issues-and-challenges).
- **About 20% of routed items get no forecast** (retired, too little history, too few
  sales events, or demand that has moved to Amazon). They are listed with the
  reason, not silently dropped.

---

## Documentation map

| Document | Audience | Contents |
|---|---|---|
| `README.md` (this file) | Operators, new developers | Setup, running, monthly operation, configuration, outputs, troubleshooting |
| [`HOW_IT_WORKS.md`](HOW_IT_WORKS.md) | Engineers, analysts, reviewers | Pipeline step by step, model-selection rationale and evidence, data quality, evaluation, **open issues** |
| `database/` | DBAs | Table build SQL, schema, output view, diagnostics |
| Module docstrings | Developers | Every `preprocessing/`, `models/` and `analysis/` file documents its own reasoning and limits at the top — read them before changing behaviour |

---

## 1. Prerequisites

- **Python 3.10+**
- **ODBC Driver 18 for SQL Server** (Driver 17 also works — set `DB_DRIVER`).
  - Ubuntu/Debian: `sudo ACCEPT_EULA=Y apt-get install -y msodbcsql18 unixodbc-dev`
    (after adding Microsoft's package repository — see
    <https://learn.microsoft.com/en-us/sql/connect/odbc/linux-mac/installing-the-microsoft-odbc-driver-for-sql-server>)
  - Windows: <https://learn.microsoft.com/en-us/sql/connect/odbc/download-odbc-driver-for-sql-server>
  - macOS: `brew install microsoft/mssql-release/msodbcsql18`
- **Azure SQL access** to `DAYHANSA_SQL1` on `daylight-powerbi-db-1.database.windows.net`.
  Read access for forecasting; **write/DDL access** for `--write-db` and for the
  training-table rebuild. The machine's outbound IP must be allow-listed on the
  Azure SQL firewall.
- A C++ toolchain if `pip install prophet` has to compile (Windows: Microsoft C++
  Build Tools; macOS: `brew install gcc`; or `conda install -c conda-forge prophet`).

## 2. Setup

```bash
cd agents/demand-planning
python3 -m venv venv
source venv/bin/activate            # Windows PowerShell: .\venv\Scripts\Activate.ps1
pip install -r requirements.txt

cp .env.example .env                # Windows: copy .env.example .env
# edit .env — see "Configuration" below
```

> **Git Bash on Windows:** the activation script must be *sourced*:
> `source venv/Scripts/activate`.

## 3. Configuration

### 3a. Credentials — environment only

Credentials come from `.env` (git-ignored) or the process environment. **There
are no defaults for `DB_NAME`, `DB_USER` or `DB_PASSWORD`**: a missing value
fails fast with a clear error rather than connecting with a baked-in login.
Offline runs (`--cached`) never touch the database.

| Variable | Required | Default | Notes |
|---|---|---|---|
| `DB_SERVER` | no | `daylight-powerbi-db-1.database.windows.net` | |
| `DB_NAME` | **yes** | — | `DAYHANSA_SQL1` |
| `DB_USER` | **yes** | — | |
| `DB_PASSWORD` | **yes** | — | Never commit. Rotate if ever exposed. |
| `DB_DRIVER` | no | `ODBC Driver 18 for SQL Server` | |
| `DB_PORT` | no | `1433` | |
| `FORECAST_OUTPUT_DIR` | no | `./output` | Where CSVs are written. The cron script sets a per-run folder. |

### 3b. `config.py` — the settings that matter

| Setting | Value | Meaning |
|---|---|---|
| `TEST_END` | hand-set fallback anchor | The *fallback* window for development runs **without** `--auto-window`. All other window constants are offsets from it. `--auto-window` overrides it in memory from the data; `--production` ignores it |
| `TRAIN_END` / `TEST_START` / `FORECAST_START` / `FORECAST_END` | Development: `TEST_END` −6 / −5 / +1 / +6. Production: 0 / +1 / +1 / +24 | Derived — never edit directly. `OFFSETS_FROM_TEST_END` and `OFFSETS_PRODUCTION` hold the two layouts |
| `TRAIN_START` | `2018-01` | |
| `GROUP_COLS` | `["item_code"]` | Modelling grain |
| `MIN_TRAIN_MONTHS` | `24` | Calendar months of history Prophet needs (two yearly cycles) |
| `CROSTON_MIN_OCCURRENCES` | `10` | Minimum sales months for the naive routes. **Provisional / unvalidated** — see open issues |
| `ACTIVE_SINCE` | hand-bumped (`2025-06` at last edit) | Active = on the BDM sheet **and** traded at/after this month. **Bump by hand monthly** (keep ≈ 14 months before the anchor) or long-dead items stay in scope |
| `PROPHET_PARAMS` | `yearly_seasonality=3`, multiplicative, `changepoint_prior_scale=0.05`, `seasonality_prior_scale=10`, `interval_width=0.95` | Each deviation from Prophet defaults is justified with evidence in the file's comments |
| `CHANGEPOINT_PRIOR_KNOWN_CHANGEOVER` | `0.25` | Looser trend prior for pooled families with a confirmed changeover date |
| `SB_ADI_THRESHOLD` / `SB_CV2_THRESHOLD` | `1.32` / `0.49` | Standard Syntetos-Boylan cut-offs |
| `NAIVE_WINDOW_MONTHS` / `NAIVE_BAND_RATIOS` | 6 and 12 / empirical p10–p90 ratios | Naive routes. The route labelled `Naive-3mo` averages 6 months |
| `AMAZON_CHANNELS` | `["Amazon"]` | Channel values excluded from training |
| `CHANNEL_MISMATCH_*` | ≥ 90% Amazon share, < 60 non-Amazon units/yr, ≥ 300 total units/yr | Items whose demand has migrated to Amazon get no forecast |
| `BENCHMARK_START` / `BENCHMARK_END` | static default; rolled by `--auto-window` | Window over which the BDM comparison is scored |
| `UNVALIDATED_AFTER_HORIZON` | `12` | Rows with a higher horizon are written with `is_unvalidated = 1` (they cannot be back-tested) |

### 3c. Channels, groups, layers and input files

All of these are built and tested. Each is either a share split that only adds rows to files, or is **off / empty by default**, so the item forecast itself is unchanged until someone switches it on. Rules marked ASSUMED in the code wait for the business to confirm them.

| Setting / file | Default | What it does |
|---|---|---|
| `INTERCOMPANY_SECTORS`, `WEBSITE_TERRITORY_CHANNELS`, `B2B_TERRITORY_CHANNELS` | `INT` / `Web` / `B2B` | Tag each history row by channel: Amazon (`CUSTOMERS.CHANNEL`, unchanged), Intercompany (`CUSTOMERS.SECTOR`), else the Territory channel of the customer's current rep (the invoice rep if the customer has no `CUSTOMERS` record). Anything else is Unclear and listed |
| `WEBSITE_SHARE_MONTHS` / `WEBSITE_OWN_MIN_MONTHS` / `WEBSITE_OWN_LOOKBACK_MONTHS` | `12` / `6` / `24` | Website forecast = item forecast × Website share (own share if Website sales in 6 of the last 24 months, else product family, else overall, over the last 12 months); B2B = the rest. Always written to `channel_forecast.csv` |
| `CHANNEL_GROUP_ITEM_PREFIXES`, `CHANNEL_GROUP_OF_TERRITORY` | `("E",)` / Southern Europe, Northern Europe | EU B2B forecast split by the same share rule into Southern / Northern / Other, by the rep's Territory group |
| `EXCLUDE_INTERCOMPANY_FROM_TRAINING` | `False` | On: intercompany history is left out of what the models train on, which changes yhat for items with intercompany sales |
| `WRITE_CHANNEL_ROWS` | `False` | Off: `--write-db` writes one ALL row per item and month, as before. On: it writes B2B, Website, EU group, launch and promotion rows instead (never both); the old view adds them back up |
| `data/colour_groups.csv` | header only | Colour variants listed here are forecast once as a group and split back by share |
| `data/launches.csv` | header only | Launch layer: new-product lines (positive) and cannibalisation lines (negative) under a launch name, per channel, location and month |
| `data/promotions.csv` | header only | Promotion layer: extra units on top of the baseline, per item, channel, location and month |
| `data/substitutions.csv` | header only | Old → new code takeovers added to the successor map, with takeover month, overlap and chains |

A malformed input file stops the run with exit 2 before any data is loaded. Problems in a well-formed file are warnings, listed in the run's `*_issues.csv` files.

## 4. Running

### 4a. Monthly production cycle (what cron calls)

```bash
./run_forecast_cycle.sh
```

It does exactly three things, in order:

1. `python database/build_training_data.py` — drops and rebuilds
   `dbo.forecast_training_data` from `dbo.INVOICES_TEMP`. A failure stops the cycle.
2. `python -m evaluation.delivered_accuracy` — scores earlier delivered batches
   against the refreshed actuals. A failure logs a warning and the cycle continues.
3. `python main.py --production --write-db` — trains every model to the latest
   complete, fully elapsed month, forecasts the next 24 months and appends the
   result to `dbo.forecast_output` (one ALL row per item and month unless
   `WRITE_CHANNEL_ROWS` is on). There is no test window and no BDM benchmark.

Each run keeps its CSVs in `output/runs/<timestamp>/` and its console log in
`logs/cycle_<date>.log`.

| Exit code | Meaning | Action |
|---|---|---|
| `0` | Cycle complete | — |
| `1` | A step failed (DB error, exception) | Read the log; nothing partial is written (the DB write is one transaction) |
| `2` | Bad flag combination or bad input file | `--write-db` is refused together with `--item`, `--cached` or `--pilot` so a partial run can never be published. Also `--force` without `--write-db`, `--require-roll` with `--production`, and a malformed `data/*.csv` input file (nothing is loaded) |
| `3` | Nothing new to publish: no month is complete and fully elapsed, or the latest batch already covers this first forecast month | Normal if the source table has not been refreshed yet; nothing forecast, nothing written. To publish anyway, run `python main.py --production --write-db --force` |

Example crontab (06:30 on the 5th, after the upstream invoice refresh finishes —
that refresh is **not** owned by this repo):

```cron
MAILTO=you@example.com
30 6 5 * *  /opt/demand-planning/run_forecast_cycle.sh
```

**Monthly checklist (manual steps that remain):**

1. Confirm `INVOICES_TEMP` has been refreshed for the closed month.
2. Bump `ACTIVE_SINCE` in `config.py` (≈ 14 months before the new anchor).
3. Before the run: update `data/launches.csv`, `data/promotions.csv` and
   `data/substitutions.csv` if the business has supplied lines (header only = none).
4. After the run: check the exit code, read `launch_issues.csv`,
   `promotion_issues.csv`, `substitution_issues.csv`, `group_issues.csv` and
   `colour_group_issues.csv` in the run folder (warnings, not stops), then run
   `database/diagnostics/forecast_output_checks.sql` in SSMS.

**Quarterly:** run a development cycle without publishing, to refresh the held-out
evidence that production runs no longer produce:

```bash
python main.py --auto-window        # never add --write-db here
```

Bump `TEST_END` first if the newest complete month is not after it, otherwise the
run keeps the old window. Keep the CSVs from this run with the quarter's records.

### 4b. Ad-hoc / development runs

```bash
python main.py --production             # production windows, no DB write
python main.py                          # fallback window from config.py, loads from the DB
python main.py --auto-window            # roll the window to the latest complete month
python main.py --cached                 # reuse CSVs in output/ (no DB access)
python main.py --pilot                  # A-rated items only (fast validation)
python main.py --plots                  # also save Prophet component plots
python main.py --cached --item A25090 --plots   # one item, fast debugging (repeatable)
python main.py --production --cached    # production windows on cached CSVs (no DB access)
python -m evaluation.delivered_accuracy --dry-run   # score delivered batches, CSV only
python -m pytest tests                  # unit tests (pip install -r requirements-dev.txt)
python -m analysis.window_proposal      # show the window --auto-window would choose
```

| Flag | Effect |
|---|---|
| `--production` | Train to the anchor, forecast the next 24 months, skip the test window, benchmark and metrics. Implies `--auto-window` but has no static fallback: exit 3 if no month qualifies. Without this flag a run is a development run |
| `--auto-window` | Development: derive TRAIN/TEST/FORECAST (and benchmark window) from the newest complete month |
| `--require-roll` | Development, with `--auto-window`: exit 3 instead of re-forecasting if the window did not move |
| `--write-db` | Append to `dbo.forecast_output`, plus `dbo.forecast_accuracy` for development runs (one transaction, schema-checked first). Exits 3 first if the latest batch already starts at this run's first forecast month or later |
| `--force` | With `--write-db`: publish despite that check |
| `--cached` | Skip the database; use cached CSVs |
| `--pilot` | A-rated items only |
| `--item CODE` | Fit only these items (repeatable) |
| `--plots` | Save component plots to `output/plots/` |

### 4c. First DB publish / schema changes

`--write-db` creates the output tables if missing, then checks that existing
tables have every column the writer needs. A missing column stops the write
with the column names and nothing is written; extra columns are only logged.
Those two tables are the only ones application code creates. Everything else is
applied by hand, once, in SSMS. Existing tables get new columns from
`database/migrations/` (ADD COLUMN only, safe to run twice):

1. `database/migrations/2026-12-12_forecast_output_horizon.sql` (horizon, is_unvalidated)
2. `database/migrations/2026-12-13_forecast_output_channel.sql` (channel, location)
3. `database/migrations/2026-12-13_forecast_output_layer.sql` (layer, launch_name)
4. `database/migrations/2026-12-13_forecast_output_channel_group.sql` (channel_group)
5. `database/views/vw_forecast_output_detail.sql`, then `database/views/vw_forecast_output_latest.sql`
6. `database/tables/forecast_delivered_accuracy.sql`, then `database/views/vw_forecast_delivered_accuracy.sql`
7. `database/migrations/2026-12-11_forecast_backtest.sql`, then `database/views/vw_forecast_accuracy_by_lag.sql`

Run 1 to 4 before deploying code that writes the new columns. Each file's header
names what it needs first.

If the accuracy table is missing, the scoring step warns and the forecast still runs.

## 5. Outputs

### 5a. Files (per run folder)

`test_validation.csv`, `model_metrics.csv` and `benchmark_comparison.csv` are written
by development runs only. Several `analysis/` scripts read them, so they need a
development run folder.

| File | Contents |
|---|---|
| `forecast_<start>_<end>.csv` | The forward forecast, one row per item and month (all channels): `ds, yhat, yhat_lower, yhat_upper, item_code, model, family_key, split_method, split_ratio, ratio_basis, family, horizon, is_unvalidated`. File name derives from the window, so it cannot go stale. |
| `channel_forecast.csv` | The same forecast split into B2B and Website rows (EU B2B into Southern / Northern / Other), adding up to the item row; plus `website_share`, `share_level`, `channel`, `location`, `channel_group` |
| `channel_shares.csv`, `channel_group_shares.csv` | The Website share and EU group shares per item, and which level (own, family, overall) they came from |
| `channel_history.csv`, `channel_summary.csv` | History tagged by channel (with rep and reason), and units per year and channel |
| `launch_forecast.csv`, `promotion_forecast.csv` | Launch and promotion layer rows from the input files (empty by default) |
| `launch_issues.csv`, `promotion_issues.csv`, `substitution_issues.csv`, `group_issues.csv`, `colour_group_issues.csv` | Input lines or history rows that could not be used as given, with the reason. Warnings, not stops |
| `colour_split_ratios.csv` | How colour-group forecasts were split back to item codes (empty by default) |
| `test_validation.csv` | Same shape plus `actual` for the held-out test window |
| `model_metrics.csv` | Per-item MAE / RMSE / MAPE / WAPE / bias, `n_train_months`, `n_test_months`, `changepoint_segment`. **Prophet items only** |
| `benchmark_comparison.csv` | Model vs BDM vs prior-year per item-month, with `winner`. *BDM side includes Amazon — see caveats* |
| `model_routing.csv` | Every item's demand category, route and block reason. **Not written by `main.py`** — produce it with `python -m analysis.model_routing_report` |
| `successor_split_ratios.csv` | How pooled family forecasts were split back to item codes (test ratio and forward ratio; the two are equal in production) |
| `delivered_accuracy.csv` | Copy of what the scoring step wrote to `dbo.forecast_delivered_accuracy` |
| `excluded_channel_mismatch.csv` | Items dropped because their demand moved to Amazon, with the figures |
| `excluded_amazon_rows.csv` | Amazon rows removed from training (audit) |
| `region_ambiguity_log.csv` | (item, BDM) pairs that mapped to several regions and were collapsed (written by `database/build_training_data.py`) |
| `unmatched_family_log.csv` | In-scope items with no Product Family |
| `raw_data.csv`, `bdm_forecasts.csv`, `active_products.csv`, `master_product.csv`, `successor_map.csv`, `territory.csv`, `customer_extras.csv` | Cached inputs used by `--cached`. The last two are read-only lookups for the channel tag (customer sector and invoice rep) |

### 5b. Database objects

| Object | Notes |
|---|---|
| `dbo.INVOICES_TEMP` | Source invoice lines. **`Date` is a string** (parsed in the build) |
| `dbo.forecast_training_data` | Item × BDM × Region × Month, rebuilt by `build_training_data.py` (DROP + SELECT INTO) |
| `dbo.BDM` | Manual BDM forecasts (wide Jan–Dec → one row per month); also the active-product list and region authority |
| `dbo.CUSTOMERS`, `dbo.Territory` | BDM attribution. Amazon is `CUSTOMERS.CHANNEL`; intercompany is `CUSTOMERS.SECTOR`; B2B and Website come from the `Territory.Channel` of the customer's rep |
| `dbo.product_successor_map`, `dbo.product_successor_review` | Retired → successor code pairings and confirmed changeover dates |
| `dbo.[MASTER RODUCT TABLE]` | Product Family (**the table name has a typo in the live database; code uses it as is**) |
| `dbo.forecast_output` | **Append-only**; columns `item_code, family, year_month, yhat, yhat_lower, yhat_upper, model, run_kind, run_date, horizon, is_unvalidated, channel, channel_group, location, layer, launch_name`. A batch holds ALL rows or channel rows, never both; a total across layers is never stored |
| `dbo.forecast_accuracy` | **Append-only, development runs only**; `item_code, family, model, mae, rmse, mape_pct, n_train_months, n_test_months, run_date`. Production stops writing here, so its rows are the history of the held-out test windows |
| `dbo.forecast_delivered_accuracy` | Delivered batches scored against the latest actuals, one row per batch, item and month. Rebuilt in full each cycle |
| `dbo.vw_forecast_delivered_accuracy` | WAPE and bias per batch and month, at item and successor-family grain, complete months only |
| `dbo.vw_forecast_output_latest` | The newest `run_date`, first 6 months only, one row per item and month: channel, group and layer rows are summed back up, so its 9 columns are unchanged. **This is what Power BI reads** ("Forecast Qty (Prophet)", Global – Demand Planning page) |
| `dbo.vw_forecast_output_detail` | The newest `run_date`, all 24 months, with horizon, is_unvalidated, channel, channel_group, location (SKU prefix if not stored) and layer |
| `dbo.forecast_backtest` | Back-test forecast against actual per origin, item and month (loaded by `python -m evaluation.backtest_capture RUN_DIR --write-backtest`) |
| `dbo.vw_forecast_accuracy_by_lag` | Accuracy by how long before the sale the forecast was made: horizon 2 = "1 month before", horizon 6 = "5 months before" (the main KPI), for delivered batches and back-tests |

Because `forecast_output` is append-only and the view takes `MAX(run_date)`, **a
bad batch becomes "the current forecast" immediately.** To roll back, delete
that `run_date`'s rows from `forecast_output`, and from `forecast_accuracy` if it
was a development batch. The next scoring step drops it from
`forecast_delivered_accuracy`, and the duplicate check then allows a re-run.

## 6. Reading the results

- **WAPE** — `Σ|actual − forecast| / Σ actual`. Volume-weighted; use this.
- **MAPE** — mean percentage error; unreliable for small or intermittent
  quantities (an error against an actual of 2 can be thousands of percent).
  Quote the median, never the mean.
- **Bias** — `Σ(forecast − actual) / Σ actual`. Negative = under-forecasting.
- **`model`** column — which forecaster produced the row. Naive-3mo rows are
  low-confidence (small sample, strong under-forecast bias in testing).
- **`yhat_lower` / `yhat_upper`** — 95% interval for Prophet. For the naive
  routes it is a fixed empirical band (p10/p90 ratios), *not* a model-derived
  prediction interval.
- **`n_test_months`** — a MAPE built from 1–3 months is weak evidence.
- **`horizon`** — months from the last training month to the forecast month: 1–24
  in production batches (1–6 before the 24-month change), 7–12 in development batches.
- **`is_unvalidated`** — 1 for horizons 13–24: no back-test covers them.
- **`channel` / `channel_group` / `layer`** — ALL, or B2B / Website; Southern /
  Northern / Other on EU B2B rows; baseline, launch or promotion. Website and EU
  group numbers are shares of the item forecast, not separate models.
- **`ratio_basis`** — `forward` for pooled-family items split back to item codes
  using the freshest sales mix; `na` otherwise.

## 7. Repository layout

```
agents/demand-planning/
├── main.py                       # entry point / orchestration
├── config.py                     # all tunables, each with its justification
├── run_forecast_cycle.sh         # the monthly cron entry point
├── requirements.txt, requirements-dev.txt, .env.example, .gitignore, .gitattributes
├── tests/                        # pytest unit tests; no database or Prophet fit needed
├── data/
│   ├── queries.py                # SQL as named constants
│   ├── loader.py                 # connection, loading, schema-checked transactional write
│   └── colour_groups.csv, launches.csv, promotions.csv, substitutions.csv   # input files (header only)
├── preprocessing/
│   ├── prepare.py                # aggregation to item × month
│   ├── scope.py                  # active / forecastable / Amazon / channel-mismatch filters
│   ├── channel.py                # channel tag on history; B2B/Website and EU group shares
│   ├── family_pool.py            # successor-family pooling and split-back
│   ├── colour_pool.py            # colour-variant groups (data/colour_groups.csv)
│   ├── launches.py, promotions.py, substitutions.py   # the three input files
│   ├── family.py                 # Product Family reporting tag (unrelated to successor families)
│   ├── demand_classification.py  # Syntetos-Boylan classification
│   ├── model_routing.py          # the routing ladder (Prophet / Naive / Blocked)
│   └── feature_extraction.py
├── models/
│   ├── prophet_model.py          # per-series Prophet fit and prediction
│   └── naive_model.py            # trailing-average routes
├── evaluation/
│   ├── metrics.py                # MAE / RMSE / MAPE / WAPE / bias
│   ├── benchmark.py              # model vs BDM vs prior-year
│   ├── delivered_accuracy.py     # scores delivered batches against the latest actuals
│   ├── backtest_capture.py       # back-test rows per origin and horizon
│   └── plots.py
├── analysis/                     # window selection, completeness, diagnostics, experiments
├── database/
│   ├── forecast_training_data.sql, build_training_data.py
│   ├── schema.sql, views/, diagnostics/, migrations/, seed/, tables/
└── HOW_IT_WORKS.md
```

`analysis/` scripts are read-only diagnostics and experiments (they change no
config and write no database rows). `month_completeness.py` and
`window_proposal.py` are the exceptions in that **production calls them**.
Several experiment scripts read cached CSVs from `output/` and document their
conclusions in their own docstrings. `tests/` covers window derivation, the
calendar gate, the duplicate-batch check, delivered scoring, accuracy by lag,
back-test capture, the 24-month horizon, the naive window, the channel tag and
split, EU groups, colour groups, launches, promotions, substitutions and channel
batch writing. The Prophet and naive modelling itself is not unit-tested; it rests on the experiments, run-to-run reconciliation
checks and manual review (see open issues).

## 8. Troubleshooting

| Symptom | Fix |
|---|---|
| `DB_NAME / DB_USER / DB_PASSWORD is not set` | `.env` missing or incomplete; copy `.env.example` |
| `Can't open lib 'ODBC Driver 18…'` | Install the driver, or set `DB_DRIVER` to the version you have |
| `Login failed` / connection timeout | Wrong credentials, or this machine's IP is not on the Azure SQL firewall |
| `ModuleNotFoundError: sqlalchemy` | Wrong Python — activate the venv first (`source venv/bin/activate`) |
| Exit code 3 | Nothing new to publish. Check that `INVOICES_TEMP` was refreshed and that the build step ran. The log says whether no month qualified or the batch already exists |
| Exit code 2 | `--write-db` used with `--item/--cached/--pilot`, `--force` without `--write-db`, `--require-roll` without `--auto-window`, or `--require-roll` with `--production` |
| Schema check fails on `forecast_output` ("missing column(s)") | Run the `database/migrations/` files in order (see 4c). Nothing was written |
| `model_metrics.csv not found` warning from model routing | Diagnostic only. Occurs because each cycle writes to a fresh run folder, and production runs do not write that file; it only affects the "currently fitted" cross-check column |
| Prophet install fails | Install a C++ toolchain, or use conda-forge |
| Convergence warnings | Usually harmless; suppressed by default |
| A forecast looks near zero for an item that is clearly selling | Usually Prophet's fitted trend has gone negative and the result is clipped to 0 (see [open issue 2](HOW_IT_WORKS.md#9-open-issues-and-challenges)). Pooling is not the cause |
| `dbo.forecast_delivered_accuracy does not exist` warning | Apply `database/tables/forecast_delivered_accuracy.sql`. The forecast still ran |

## 9. Security and handover checklist

- Credentials are environment-only; `.env` is git-ignored. **Rotate the database
  password before go-live** if it has ever been in a repository, ticket or chat.
- Use a dedicated SQL login with only the rights needed (read on source tables;
  create/insert on the two output tables; delete/insert on
  `forecast_delivered_accuracy`; drop/create on `forecast_training_data`).
- The VM's outbound IP must be allow-listed on the Azure SQL firewall.
- Confirm who owns the upstream `INVOICES_TEMP` refresh — this agent depends on
  it and cannot trigger it.
- Review [open issues](HOW_IT_WORKS.md#9-open-issues-and-challenges) before
  presenting numbers to stakeholders.
