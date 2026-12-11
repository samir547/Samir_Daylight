"""Acceptance tests for the back-test loader and its rows in vw_forecast_accuracy_by_lag.

As in test_accuracy_by_lag.py, the views run in SQLite: this checks the logic,
not the T-SQL itself.
"""
import re
import sqlite3
from pathlib import Path

import pandas as pd
import pytest

from evaluation import backtest_capture as bc
from evaluation import delivered_accuracy as da
from tests.conftest import make_raw
from tests.test_accuracy_by_lag import DEC, DEV, NOV, SUCCESSORS, batch, view_body

DDL = (Path(__file__).resolve().parent.parent / "database" / "migrations"
       / "2026-12-11_forecast_backtest.sql")
ORIGIN = "2026-05"
TEST_MONTHS = pd.period_range("2026-06", periods=6, freq="M").strftime("%Y-%m").tolist()


def development_test_file() -> pd.DataFrame:
    """test_validation.csv for one origin; N1 is naive and sold nothing in August."""
    return pd.DataFrame([
        {"ds": month, "item_code": item, "yhat": yhat + 2 * n, "yhat_lower": 1.0,
         "yhat_upper": 99.0, "actual": None if (item, month) == ("N1", "2026-08") else 10.0,
         "model": model, "family": "F"}
        for item, yhat, model in (("D1", 4.0, "Prophet"), ("E1", 13.0, "Prophet"),
                                  ("N1", 7.0, "Naive-3mo"))
        for n, month in enumerate(TEST_MONTHS)
    ])


def extract(last_month="2026-12") -> pd.DataFrame:
    """Raw history in which N1 sells 10 a month, except August 2026."""
    raw = make_raw(last_month, overrides={"2026-12": 20})
    n1 = raw[(raw.item_code == "D1") & (raw.year_month != "2026-08")]
    return pd.concat([raw, n1.assign(item_code="N1")], ignore_index=True)


def capture(test=None, raw=None, today="2026-12-11") -> pd.DataFrame:
    return bc.build_rows(development_test_file() if test is None else test,
                         extract() if raw is None else raw,
                         loaded_at=pd.Timestamp("2026-12-11"), today=pd.Timestamp(today))


def by_lag(backtest: pd.DataFrame) -> pd.DataFrame:
    raw = make_raw("2027-05", overrides={"2027-05": 20})
    delivered = da.score_batches(
        pd.concat([batch(DEV, "2026-10"), batch(NOV, "2026-11"), batch(DEC, "2026-12")]),
        raw, SUCCESSORS, pd.Series([DEV]),
        as_of=pd.Timestamp("2027-05-05"), today=pd.Timestamp("2027-05-05"),
    )
    con = sqlite3.connect(":memory:")
    con.execute("ATTACH ':memory:' AS dbo")
    for name, frame in (("forecast_delivered_accuracy", delivered), ("forecast_backtest", backtest)):
        frame.to_sql("staged", con, index=False, if_exists="replace")
        con.execute(f"CREATE TABLE dbo.{name} AS SELECT * FROM staged")
    con.execute("CREATE VIEW dbo.vw_forecast_delivered_accuracy AS "
                + view_body("vw_forecast_delivered_accuracy"))
    out = pd.read_sql(view_body("vw_forecast_accuracy_by_lag"), con)
    con.close()
    return out


def test_origin_and_horizon_come_from_the_test_months():
    rows = capture()
    assert rows["origin"].unique().tolist() == [ORIGIN]
    assert dict(zip(rows["year_month"], rows["horizon"])) == dict(zip(TEST_MONTHS, range(1, 7)))
    assert len(rows) == 18 and not rows.duplicated(["origin", "item_code", "year_month"]).any()
    assert set(rows["model"]) == {"Prophet", "Naive-3mo"}


def test_month_without_a_sale_scores_zero():
    rows = capture()
    empty = rows[(rows["item_code"] == "N1") & (rows["year_month"] == "2026-08")]
    assert empty["actual"].tolist() == [0.0]


def test_family_share_is_not_taken_as_an_items_own_sale():
    """A development run fills a pooled code's blank month with a share of the family."""
    test = development_test_file()
    test.loc[(test.item_code == "N1") & (test.ds == "2026-08"), "actual"] = 4.5
    rows = capture(test)
    empty = rows[(rows["item_code"] == "N1") & (rows["year_month"] == "2026-08")]
    assert empty["actual"].tolist() == [0.0]


def test_actuals_that_disagree_with_the_extract_are_refused():
    test = development_test_file()
    test.loc[0, "actual"] = 11.0
    with pytest.raises(ValueError, match="actual"):
        capture(test)


def test_months_that_have_not_closed_are_left_out():
    late = development_test_file()
    late["ds"] = (pd.PeriodIndex(late["ds"], freq="M") + 1).strftime("%Y-%m")
    late["actual"] = 10.0
    raw = make_raw("2026-12", overrides={"2026-12": 20})
    raw = pd.concat([raw, raw[raw.item_code == "D1"].assign(item_code="N1")])
    rows = capture(late, raw)
    assert rows["origin"].unique().tolist() == ["2026-06"]
    assert sorted(rows["horizon"].unique()) == [1, 2, 3, 4, 5]


def test_view_matches_the_existing_scorer_by_horizon():
    """Same rows through da.summarise() and through the view give the same WAPE and bias."""
    rows = capture()
    view = by_lag(rows)
    view = view[view["training_basis"] == "backtest"].set_index("horizon")
    assert sorted(view.index) == [1, 2, 3, 4, 5, 6]
    for horizon, part in rows.groupby("horizon"):
        expected = da.summarise(part.assign(
            month_complete=True, is_retired_code=False, training_basis="backtest",
            first_forecast_month="2026-06")).iloc[0]
        got = view.loc[horizon]
        assert got["item_count"] == 3
        assert got["first_forecast_month"] == "2026-06"
        assert got["forecast_units"] == pytest.approx(expected["forecast"])
        assert got["actual_units"] == pytest.approx(expected["actual"])
        assert got["wape_pct"] == pytest.approx(expected["wape_pct"], abs=0.051)
        assert got["bias_pct"] == pytest.approx(expected["bias_pct"], abs=0.051)
    assert view.loc[6, "lag_label"] == "5 months before"
    assert view.loc[2, "lag_label"] == "1 month before"


def test_each_origin_keeps_its_own_rows():
    first = capture()
    earlier = (pd.PeriodIndex(first["year_month"], freq="M") - 1).strftime("%Y-%m")
    view = by_lag(pd.concat([first, first.assign(origin="2026-04", year_month=earlier)]))
    view = view[view["training_basis"] == "backtest"]
    assert len(view) == 12
    assert sorted(view["first_forecast_month"].unique()) == ["2026-05", "2026-06"]


def test_delivered_rows_do_not_change():
    with_backtest = by_lag(capture())
    without = by_lag(capture().iloc[0:0])
    delivered = with_backtest[with_backtest["training_basis"] != "backtest"]
    assert len(without) == 17
    pd.testing.assert_frame_equal(
        delivered.sort_values(["run_date", "horizon"]).reset_index(drop=True),
        without.sort_values(["run_date", "horizon"]).reset_index(drop=True), check_dtype=False)


def test_table_script_has_exactly_the_loader_columns():
    sql = DDL.read_text(encoding="utf-8")
    body = re.search(r"CREATE TABLE dbo\.forecast_backtest \((.*?)CONSTRAINT", sql, re.DOTALL)
    assert re.findall(r"^\s+(\w+)\s+[A-Z]", body.group(1), re.MULTILINE) == bc.COLUMNS


def test_nothing_is_written_without_the_flag(tmp_path, monkeypatch):
    development_test_file().to_csv(tmp_path / "test_validation.csv", index=False)
    extract().to_csv(tmp_path / "raw_data.csv", index=False)
    calls = []
    monkeypatch.setattr(bc, "replace_origin", lambda rows: calls.append(rows))
    assert bc.main([str(tmp_path)]) == 0
    assert calls == [] and (tmp_path / "backtest_rows.csv").exists()
    assert bc.main([str(tmp_path), "--write-backtest"]) == 0
    assert len(calls) == 1 and calls[0]["origin"].unique().tolist() == [ORIGIN]
