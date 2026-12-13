"""Acceptance tests for Step S4: the production run forecasts 24 months (N-03).

(a) 24 rows per Prophet or naive item, none for Blocked.
(b) Months 1-6 do not change when the forecast is extended to 24 months.
(c) Months 13-24 are flagged unvalidated (Q7), months 1-12 are not.
(d) The old view still returns one row per item and month, first 6 months only.
(e) A production run trains to the last closed month.
(f) The horizon written to forecast_output equals the one the delivered scorer computes.

The view tests run the .sql files in SQLite. SQLite is not SQL Server: this checks
the logic, not the T-SQL itself.
"""
import re
import sqlite3
from pathlib import Path

import pandas as pd
import pytest

import config
from analysis.window_proposal import propose
from tests.conftest import make_raw

VIEWS = Path(__file__).resolve().parent.parent / "database" / "views"
ANCHOR = "2026-09"


def set_window(anchor: str = ANCHOR, production: bool = True) -> None:
    for name, value in propose(anchor, production=production).items():
        setattr(config, name, value)
    from models import prophet_model
    prophet_model.refresh_window_constants()


def steady_series(last_month: str = ANCHOR, months: int = 48) -> pd.DataFrame:
    ds = pd.date_range(end=pd.Timestamp(last_month + "-01"), periods=months, freq="MS")
    seasonal = [10.0 + (d.month % 4) + 0.1 * i for i, d in enumerate(ds)]
    return pd.DataFrame({"ds": ds, "y": seasonal})


# ── (a) 24 rows per active item, none for Blocked ────────────────────────────

def test_production_window_is_24_months():
    window = propose(ANCHOR, production=True)
    months = pd.period_range(window["FORECAST_START"], window["FORECAST_END"], freq="M")
    assert len(months) == 24
    assert window["FORECAST_START"] == "2026-10"


def test_prophet_item_gets_24_forward_rows():
    pytest.importorskip("prophet")
    from models import prophet_model

    set_window()
    _test, forward, _metrics, _model = prophet_model.forecast_series(steady_series())
    assert len(forward) == 24
    assert forward["ds"].min() == pd.Timestamp("2026-10-01")
    assert forward["ds"].max() == pd.Timestamp("2028-09-01")


def test_naive_items_get_24_rows_and_blocked_items_none():
    pytest.importorskip("prophet")
    from models import naive_model

    set_window()
    months = pd.date_range("2025-10-01", "2026-09-01", freq="MS")
    pooled = pd.concat([pd.DataFrame({"item_code": key, "ds": months, "y": 6.0})
                        for key in ("N3", "N12", "BL")])
    routing = pd.DataFrame({"family_key": ["N3", "N12", "BL"],
                            "route": ["Naive-3mo", "Naive-12mo", "Blocked"]})

    _test, forecast = naive_model.run_naive_forecasts(pooled, routing)

    assert forecast.groupby("item_code").size().to_dict() == {"N12": 24, "N3": 24}


# ── (b) months 1-6 unchanged ─────────────────────────────────────────────────

def test_first_six_months_are_identical_at_6_and_24_months():
    pytest.importorskip("prophet")
    from models import prophet_model

    series = steady_series()
    set_window()
    config.FORECAST_END = config.shift_month(ANCHOR, 6)
    prophet_model.refresh_window_constants()
    _t, six, _m, _mod = prophet_model.forecast_series(series)

    set_window()
    _t, long, _m, _mod = prophet_model.forecast_series(series)

    assert len(six) == 6
    assert long["yhat"].head(6).tolist() == six["yhat"].tolist()


# ── (c) unvalidated flag ─────────────────────────────────────────────────────

def forecast_frame(first: str, months: int, items=("D1", "E1")) -> pd.DataFrame:
    ds = pd.date_range(first + "-01", periods=months, freq="MS")
    return pd.DataFrame([{"ds": d, "item_code": item, "family": "F", "yhat": 5.0,
                          "yhat_lower": 1.0, "yhat_upper": 9.0, "model": "Prophet"}
                         for item in items for d in ds])


def test_months_13_to_24_are_unvalidated():
    main = pytest.importorskip("main")
    set_window()
    out = main.add_horizon(forecast_frame("2026-10", 24))

    first = out[out["item_code"] == "D1"]
    assert first["horizon"].tolist() == list(range(1, 25))
    assert first.loc[first["horizon"] <= 12, "is_unvalidated"].eq(False).all()
    assert first.loc[first["horizon"] >= 13, "is_unvalidated"].eq(True).all()


# ── (d) old view: first 6 months, one row per item and month ─────────────────

OLD_VIEW = """
SELECT item_code, family, year_month, yhat, yhat_lower, yhat_upper, model, run_kind, run_date
FROM dbo.forecast_output
WHERE run_date = (SELECT MAX(run_date) FROM dbo.forecast_output)
  AND model IN ('Prophet', 'Naive-3mo', 'Naive-12mo')
"""
KEY = ["item_code", "year_month"]


def view_body(name: str) -> str:
    sql = (VIEWS / f"{name}.sql").read_text(encoding="utf-8")
    found = re.search(rf"^CREATE OR ALTER VIEW dbo\.{name} AS\n(.*?);\s*^GO\s*$",
                      sql, re.DOTALL | re.MULTILINE)
    return found.group(1)


def output_rows(run_date: str, first: str, months: int, with_horizon: bool) -> pd.DataFrame:
    df = forecast_frame(first, months, items=("D1", "E1", "U1", "Z1"))
    df.loc[df["item_code"] == "U1", "model"] = "Naive-3mo"
    df.loc[df["item_code"] == "Z1", "model"] = "retired"   # not a delivered model
    df["yhat"] = range(len(df))
    df["year_month"] = df["ds"].dt.strftime("%Y-%m")
    df["run_kind"] = "forecast"
    df["run_date"] = run_date
    pos = df.groupby("item_code").cumcount() + 1
    df["horizon"] = pos if with_horizon else None
    df["is_unvalidated"] = (pos > 12) if with_horizon else False
    return df.drop(columns="ds")


def query(rows: pd.DataFrame, sql: str) -> pd.DataFrame:
    con = sqlite3.connect(":memory:")
    con.execute("ATTACH ':memory:' AS dbo")
    if "channel" not in rows.columns:
        rows = rows.assign(channel="ALL", location=None)
    if "layer" not in rows.columns:                       # Step S8 columns
        rows = rows.assign(layer="baseline", launch_name=None)
    rows = rows if "channel_group" in rows.columns else rows.assign(channel_group=None)
    rows.to_sql("staged", con, index=False)
    con.execute("CREATE TABLE dbo.forecast_output AS SELECT * FROM staged")
    out = pd.read_sql(sql, con)
    con.close()
    return out.sort_values(KEY).reset_index(drop=True)


def test_old_view_unchanged_on_a_six_month_batch():
    rows = pd.concat([output_rows("2026-11-06", "2026-11", 6, with_horizon=False),
                      output_rows("2026-12-05", "2026-12", 6, with_horizon=False)])
    new = query(rows, view_body("vw_forecast_output_latest"))
    assert len(new) == 18
    pd.testing.assert_frame_equal(new, query(rows, OLD_VIEW))


def test_old_view_shows_first_six_months_of_a_24_month_batch():
    rows = pd.concat([output_rows("2026-12-05", "2026-12", 6, with_horizon=False),
                      output_rows("2027-01-06", "2027-01", 24, with_horizon=True)])
    new = query(rows, view_body("vw_forecast_output_latest"))

    assert not new.duplicated(KEY).any()
    assert new.groupby("item_code").size().to_dict() == {"D1": 6, "E1": 6, "U1": 6}
    assert sorted(new["year_month"].unique()) == [
        "2027-01", "2027-02", "2027-03", "2027-04", "2027-05", "2027-06"]
    old = query(rows, OLD_VIEW)
    pd.testing.assert_frame_equal(new, old[old["year_month"] <= "2027-06"].reset_index(drop=True))


def test_detail_view_shows_all_24_months_with_flag_and_location():
    rows = pd.concat([output_rows("2026-12-05", "2026-12", 6, with_horizon=False),
                      output_rows("2027-01-06", "2027-01", 24, with_horizon=True)])
    detail = query(rows, view_body("vw_forecast_output_detail"))

    assert detail.groupby("item_code").size().to_dict() == {"D1": 24, "E1": 24, "U1": 24}
    assert detail.groupby("item_code")["location"].first().to_dict() == {
        "D1": "UK", "E1": "EU", "U1": "US"}
    assert detail.loc[detail["horizon"] > 12, "is_unvalidated"].eq(1).all()
    assert detail.loc[detail["horizon"] <= 12, "is_unvalidated"].eq(0).all()


# ── (e) production trains to the last closed month ───────────────────────────

def test_production_run_trains_to_the_last_closed_month():
    pytest.importorskip("prophet")
    main = pytest.importorskip("main")
    from models import prophet_model

    assert main.apply_production_window(make_raw(ANCHOR)) is True
    assert config.TRAIN_END == ANCHOR
    longer = pd.concat([steady_series(), steady_series("2027-03", 6)])  # rows after the anchor
    _t, _fwd, _m, model = prophet_model.forecast_series(longer)
    assert model.history["ds"].max() == pd.Timestamp(ANCHOR + "-01")


# ── (f) writer horizon == scorer horizon ─────────────────────────────────────

@pytest.mark.parametrize("production", [True, False])
def test_written_horizon_matches_the_scorer(production):
    main = pytest.importorskip("main")
    from evaluation import delivered_accuracy as da

    set_window(production=production)
    months = 24 if production else 6
    written = main.add_horizon(forecast_frame(config.FORECAST_START, months))
    written["year_month"] = written["ds"].dt.strftime("%Y-%m")
    written["run_date"] = pd.Timestamp("2026-10-06")

    successors = pd.DataFrame(columns=["old_item_code", "new_item_code", "status",
                                       "estimated_changeover"])
    dev_dates = pd.Series([written["run_date"].iloc[0]] if not production else [],
                          dtype="datetime64[ns]")
    scored = da.score_batches(written.drop(columns=["horizon", "is_unvalidated", "ds"]),
                              make_raw("2028-12"), successors, dev_dates,
                              as_of=pd.Timestamp("2029-01-05"),
                              today=pd.Timestamp("2029-01-05"))

    both = written.merge(scored, on=["item_code", "year_month"], suffixes=("_w", "_s"))
    assert len(both) == len(written)
    assert both["horizon_w"].tolist() == both["horizon_s"].tolist()
