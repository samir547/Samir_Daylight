"""Acceptance tests for dbo.vw_forecast_accuracy_by_lag.

The view files are run in SQLite on made-up scorer output. SQLite is not SQL
Server: this checks the logic, not the T-SQL itself. CAST AS DECIMAL does not
round there, so percentages are compared with a tolerance.
"""
import re
import sqlite3
from pathlib import Path

import pandas as pd
import pytest

from evaluation import delivered_accuracy as da
from tests.conftest import make_raw

VIEWS = Path(__file__).resolve().parent.parent / "database" / "views"
SUCCESSORS = pd.DataFrame({"old_item_code": ["D0"], "new_item_code": ["D1"],
                           "status": ["Replaced"], "estimated_changeover": ["2025-01-01"]})
DEV, NOV, DEC = (pd.Timestamp(d) for d in ("2026-10-08", "2026-11-06", "2026-12-05"))


def view_body(name: str) -> str:
    """The SELECT inside CREATE OR ALTER VIEW dbo.<name>, without the trailing GO."""
    sql = (VIEWS / f"{name}.sql").read_text(encoding="utf-8")
    found = re.search(rf"^CREATE OR ALTER VIEW dbo\.{name} AS\n(.*?);\s*^GO\s*$",
                      sql, re.DOTALL | re.MULTILINE)
    return found.group(1)


def batch(run_date, first):
    months = pd.period_range(first, periods=6, freq="M").strftime("%Y-%m")
    return pd.DataFrame([
        {"item_code": item, "family": "F", "year_month": month, "yhat": yhat + 2 * n,
         "yhat_lower": 1.0, "yhat_upper": 99.0, "model": "Prophet", "run_date": run_date}
        for item, yhat in (("D1", 4.0), ("E1", 13.0)) for n, month in enumerate(months)
    ])


@pytest.fixture(scope="module")
def scored():
    """One development and two production batches; 2027-05 has started but not closed."""
    raw = make_raw("2027-05", overrides={"2027-05": 20})
    retired = raw[raw.item_code == "D1"].assign(item_code="D0", monthly_qty="3")
    return da.score_batches(
        pd.concat([batch(DEV, "2026-10"), batch(NOV, "2026-11"), batch(DEC, "2026-12")]),
        pd.concat([raw, retired]), SUCCESSORS, pd.Series([DEV]),
        as_of=pd.Timestamp("2027-05-05"), today=pd.Timestamp("2027-05-05"),
    )


@pytest.fixture(scope="module")
def by_lag(scored):
    con = sqlite3.connect(":memory:")
    con.execute("ATTACH ':memory:' AS dbo")
    scored.to_sql("staged", con, index=False)
    con.execute("CREATE TABLE dbo.forecast_delivered_accuracy AS SELECT * FROM staged")
    con.execute("CREATE TABLE dbo.forecast_backtest (origin, year_month, horizon, yhat, actual)")
    con.execute("CREATE VIEW dbo.vw_forecast_delivered_accuracy AS "
                + view_body("vw_forecast_delivered_accuracy"))
    out = pd.read_sql(view_body("vw_forecast_accuracy_by_lag"), con, parse_dates=["run_date"])
    con.close()
    return out


def test_one_row_per_batch_and_horizon(by_lag):
    assert not by_lag.duplicated(["run_date", "horizon"]).any()
    got = by_lag.groupby("run_date")["horizon"].apply(sorted).to_dict()
    assert got == {DEV: [7, 8, 9, 10, 11, 12], NOV: [1, 2, 3, 4, 5, 6], DEC: [1, 2, 3, 4, 5]}


def test_only_horizons_2_and_6_are_labelled(by_lag):
    labels = by_lag.dropna(subset=["lag_label"])
    assert set(zip(labels["horizon"], labels["lag_label"])) == {
        (2, "1 month before"), (6, "5 months before")}
    assert by_lag.loc[by_lag["horizon"].isin([2, 6]), "lag_label"].notna().all()
    assert labels["training_basis"].eq("production").all()


def test_label_matches_months_from_run_to_sale(by_lag):
    labels = by_lag.dropna(subset=["lag_label"])
    sold = pd.PeriodIndex(labels["year_month"], freq="M")
    made = labels["run_date"].dt.to_period("M")
    gap = [s.ordinal - m.ordinal for s, m in zip(sold, made)]
    assert gap == [int(text.split()[0]) for text in labels["lag_label"]]


def test_unfinished_month_has_no_row(scored, by_lag):
    assert (scored["year_month"] == "2027-05").any()
    assert not (by_lag["year_month"] == "2027-05").any()


def test_figures_match_the_scorer_for_every_batch_and_horizon(scored, by_lag):
    for row in by_lag.itertuples():
        part = scored[(scored["run_date"] == row.run_date) & (scored["horizon"] == row.horizon)]
        expected = da.summarise(part).iloc[0]          # leaves retired codes out
        assert row.item_count == 2
        assert row.forecast_units == pytest.approx(expected["forecast"])
        assert row.actual_units == pytest.approx(expected["actual"])
        assert row.wape_pct == pytest.approx(expected["wape_pct"], abs=0.051)
        assert row.bias_pct == pytest.approx(expected["bias_pct"], abs=0.051)
