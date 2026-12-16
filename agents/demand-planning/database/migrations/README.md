# migrations/

Genuine one-time, non-re-runnable changes (e.g. the `model`/`run_date` column additions to `forecast_output`/`forecast_accuracy`, or a future `DROP TABLE` before a schema change — see `queries.py`'s comment: *"Drop dbo.forecast_output / dbo.forecast_accuracy once before the first item-grain --write-db run so the new schema takes effect."*). Dated filenames, applied by hand in SSMS. Application code never runs them. Each file checks before it changes anything (`IF OBJECT_ID ... IS NULL` / `IF COL_LENGTH ... IS NULL`), so running one twice does nothing. Each header says what it needs first and gives the run order.

| File | Step | What it does | Needs first |
|---|---|---|---|
| `2026-12-11_forecast_backtest.sql` | S2b (accuracy by lag) | Creates `dbo.forecast_backtest` (back-test forecast against actual per origin, item and month) | nothing; run before `views/vw_forecast_accuracy_by_lag.sql` |
| `2026-12-12_forecast_output_horizon.sql` | S4 (24-month horizon) | Adds `horizon` and `is_unvalidated` to `dbo.forecast_output` | `dbo.forecast_output` exists |
| `2026-12-13_forecast_output_channel.sql` | S5b (B2B and Website) | Adds `channel` (default 'ALL') and `location` | the horizon migration (order only) |
| `2026-12-13_forecast_output_layer.sql` | S8 (launch layer) | Adds `layer` (default 'baseline') and `launch_name` | the channel migration |
| `2026-12-13_forecast_output_channel_group.sql` | S11 (EU Southern / Northern) | Adds `channel_group` | the channel and layer migrations |

Run the four `forecast_output` migrations, in the order above, before deploying code that writes these columns. If the code goes first, `--write-db` stops with "missing column(s)" and writes nothing. Then run `views/vw_forecast_output_detail.sql` and `views/vw_forecast_output_latest.sql`. They only add columns: no row is updated and nothing is dropped.
