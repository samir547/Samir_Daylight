"""
Load one development run's test window into dbo.forecast_backtest.

A development run trains to its origin and forecasts the six months after it, all
of which have since sold. test_validation.csv holds that forecast per item and
month, Prophet and naive items alike. This adds the origin and the horizon
(1-6, counted as in evaluation/delivered_accuracy.py) and keeps closed months only.

Actuals come from the run's raw_data.csv, as in the delivered scorer: an item with
no sale in a month scores 0. test_validation.csv leaves that month blank or, for a
pooled successor code, holds a share of the family's sales, so it is not used.

Back-tests use today's product list, so they look slightly better than a real
delivery from the same month would have.

Run:  python -m evaluation.backtest_capture RUN_DIR                     # CSV only
      python -m evaluation.backtest_capture RUN_DIR --write-backtest    # and the table
"""
from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

import pandas as pd
from sqlalchemy import text

import config
from analysis.month_completeness import current_month, month_completeness
from data import loader
from evaluation.delivered_accuracy import item_actuals

logger = logging.getLogger(__name__)

COLUMNS = ["origin", "item_code", "model", "year_month", "horizon", "yhat", "actual",
           "loaded_at"]


def build_rows(test: pd.DataFrame, raw: pd.DataFrame, loaded_at: pd.Timestamp,
               today: pd.Timestamp | None = None) -> pd.DataFrame:
    """One row per item and closed month of a development run's test window.

    `test` is test_validation.csv and `raw` the extract the same run used.
    """
    rows = test.rename(columns={"ds": "year_month"})
    rows["item_code"] = rows["item_code"].astype(str).str.strip()
    rows["origin"] = config.shift_month(rows["year_month"].min(), -1)
    rows["horizon"] = rows["year_month"].map(
        {config.shift_month(rows["origin"].iloc[0], k): k for k in range(1, 7)})
    if rows["horizon"].isna().any():
        raise ValueError("The test window is longer than six months.")

    verdicts = month_completeness(raw).set_index("month")["is_complete"]
    closed = verdicts[verdicts & (verdicts.index < current_month(today))].index
    rows = rows[rows["year_month"].isin(closed)].copy()

    rows = rows.rename(columns={"actual": "run_actual"}).merge(
        item_actuals(raw), on=["item_code", "year_month"], how="left")
    wrong = int(((rows["run_actual"].astype(float) - rows["actual"]).abs() > 0.005).sum())
    if wrong:
        raise ValueError(f"{wrong} actual(s) differ from raw_data.csv: not the same run's files?")

    rows["actual"] = rows["actual"].fillna(0.0)
    rows["loaded_at"] = loaded_at
    return rows[COLUMNS].sort_values(["year_month", "item_code"]).reset_index(drop=True)


def replace_origin(rows: pd.DataFrame) -> None:
    """Replace one origin's rows in dbo.forecast_backtest, in one transaction."""
    origin = rows["origin"].iloc[0]
    with loader._get_engine().begin() as conn:
        if conn.execute(text("SELECT OBJECT_ID('dbo.forecast_backtest', 'U')")).scalar() is None:
            raise RuntimeError("dbo.forecast_backtest does not exist. Apply "
                               "database/migrations/2026-12-11_forecast_backtest.sql first.")
        conn.execute(text("DELETE FROM dbo.forecast_backtest WHERE origin = :o"), {"o": origin})
        rows.to_sql("forecast_backtest", conn, schema="dbo", if_exists="append", index=False)
    logger.info("Loaded origin %s: %s rows", origin, f"{len(rows):,}")


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)-7s %(message)s")
    ap = argparse.ArgumentParser(description="Capture one development run as a back-test")
    ap.add_argument("run_dir", type=Path,
                    help="Folder with the run's test_validation.csv and raw_data.csv")
    ap.add_argument("--write-backtest", action="store_true",
                    help="Also replace this origin's rows in dbo.forecast_backtest")
    args = ap.parse_args(argv)

    rows = build_rows(
        pd.read_csv(args.run_dir / "test_validation.csv", dtype={"item_code": str}),
        pd.read_csv(args.run_dir / "raw_data.csv", dtype=str),
        loaded_at=pd.Timestamp.now(tz="UTC").tz_localize(None),
    )
    path = args.run_dir / "backtest_rows.csv"
    rows.to_csv(path, index=False)
    logger.info("Back-test rows → %s  (%s rows)", path, f"{len(rows):,}")
    if args.write_backtest:
        replace_origin(rows)
    return 0


if __name__ == "__main__":
    sys.exit(main())
