"""Acceptance tests for Step S8 (N-06 launch layer, X-01 NPD, X-02 cannibalisation).

A launch is a named group of lines from a file Benjamin's team fills in (Q8,
ASSUMED): positive units for a new product with no baseline history, negative
units for the existing items it eats into. Extra units on an existing item are a
promotion (S10), not a launch, so they are listed, not blocked. Launch rows are
never forecast, allocated by share or floored. The old view is run in SQLite,
which only approximates SQL Server.
"""
import re
import sqlite3
from pathlib import Path

import pandas as pd
import pytest

import config
from data import loader, queries
from preprocessing import launches

ROOT = Path(__file__).resolve().parent.parent
VIEWS = ROOT / "database" / "views"
HEADER = "launch_name,item_code,channel,location,year_month,units,notes\n"


def write(tmp_path, body: str, name="launches.csv") -> Path:
    path = tmp_path / name
    path.write_text(HEADER + body, encoding="utf-8")
    return path


def baseline(items=("D10", "D20"), months=("2026-12", "2027-01", "2027-02"), yhat=10.0):
    """The all-channel forecast (forecast_df) and its B2B/Website split."""
    rows = [{"ds": pd.Timestamp(m + "-01"), "item_code": i, "family": "F", "model": "Prophet",
             "yhat": yhat, "yhat_lower": yhat / 2, "yhat_upper": yhat * 2}
            for i in items for m in months]
    fc = pd.DataFrame(rows)
    b2b = fc.assign(channel="B2B", yhat=fc["yhat"] * 0.8)
    web = fc.assign(channel="Website", yhat=fc["yhat"] * 0.2)
    return fc, pd.concat([b2b, web], ignore_index=True)


FAMILY_MAP = pd.Series({"D10": "Lamps", "D20": "Lamps"})


# ── (a) empty or missing file: no launch rows ───────────────────────────────────

def test_missing_file_gives_no_launch_lines(tmp_path):
    lines = launches.read_launches(tmp_path / "absent.csv")
    assert lines.empty
    assert launches.launch_rows(lines, FAMILY_MAP).empty


def test_header_only_file_gives_no_launch_rows_and_no_issues(tmp_path):
    lines = launches.read_launches(write(tmp_path, ""))
    fc, by_channel = baseline()
    assert launches.launch_rows(lines, FAMILY_MAP).empty
    assert launches.find_issues(lines, fc, by_channel).empty


def test_production_file_is_header_only():
    assert config.LAUNCHES_PATH == ROOT / "data" / "launches.csv"
    assert config.LAUNCHES_PATH.read_text(encoding="utf-8") == HEADER
    assert launches.read_launches(config.LAUNCHES_PATH).empty


# ── (b) NPD item gets exactly the file's numbers ────────────────────────────────

def test_npd_item_gets_the_files_monthly_numbers(tmp_path):
    lines = launches.read_launches(write(tmp_path,
        "Launch New Table Lamp,D99,Website,UK,2026-12,40,\n"
        "Launch New Table Lamp,D99,Website,UK,2027-01,25.5,\n"))
    rows = launches.launch_rows(lines, FAMILY_MAP)
    assert rows["yhat"].tolist() == [40.0, 25.5]
    assert (rows["yhat_lower"] == rows["yhat"]).all() and (rows["yhat_upper"] == rows["yhat"]).all()
    assert rows["ds"].dt.strftime("%Y-%m").tolist() == ["2026-12", "2027-01"]
    assert set(rows["channel"]) == {"Website"} and set(rows["location"]) == {"UK"}
    assert set(rows["layer"]) == {"launch"} and set(rows["model"]) == {"Launch"}
    assert set(rows["launch_name"]) == {"Launch New Table Lamp"}
    assert set(rows["family"]) == {config.FAMILY_UNKNOWN}       # not in the master table


# ── (c) one NPD line, two cannibalisation lines ─────────────────────────────────

def test_launch_nets_to_its_total_and_leaves_the_baseline_alone(tmp_path):
    lines = launches.read_launches(write(tmp_path,
        "Launch X,D99,B2B,UK,2027-01,30,new lamp\n"
        "Launch X,D10,B2B,UK,2027-01,-5,eats D10\n"
        "Launch X,D20,B2B,UK,2027-01,-7,eats D20\n"))
    fc, by_channel = baseline()
    fc_before, ch_before = fc.copy(), by_channel.copy()
    rows = launches.launch_rows(lines, FAMILY_MAP)
    issues = launches.find_issues(lines, fc, by_channel)
    assert set(rows["launch_name"]) == {"Launch X"} and len(rows) == 3
    assert rows["yhat"].sum() == pytest.approx(18.0)
    assert rows.set_index("item_code")["family"].to_dict() == {
        "D99": config.FAMILY_UNKNOWN, "D10": "Lamps", "D20": "Lamps"}
    pd.testing.assert_frame_equal(fc, fc_before)
    pd.testing.assert_frame_equal(by_channel, ch_before)
    assert issues.empty


# ── (d) bad input fails fast with a clear message ───────────────────────────────

@pytest.mark.parametrize("body, message", [
    ("L,D99,Amazon,UK,2027-01,5,\n", "Amazon has its own agent"),
    ("L,D99,Retail,UK,2027-01,5,\n", "unknown channel"),
    ("L,D99,B2B,UK,2027-13,5,\n", "bad month"),
    ("L,D99,B2B,UK,Jan-27,5,\n", "bad month"),
    ("L,D99,B2B,UK,2027-01,5,\nL,D99,B2B,UK,2027-01,6,\n", "duplicate line"),
    ("L,D99,B2B,EU,2027-01,5,\n", "location"),
    ("L,D99,B2B,UK,2027-01,five,\n", "units"),
    ("L,D99,B2B,UK,2027-01,0,\n", "units"),
    (",D99,B2B,UK,2027-01,5,\n", "blank"),
])
def test_bad_lines_are_rejected(tmp_path, body, message):
    with pytest.raises(ValueError, match=message):
        launches.read_launches(write(tmp_path, body))


def test_missing_column_is_rejected(tmp_path):
    path = tmp_path / "launches.csv"
    path.write_text("launch_name,item_code,channel,year_month,units\nL,D99,B2B,2027-01,5\n",
                    encoding="utf-8")
    with pytest.raises(ValueError, match="missing column"):
        launches.read_launches(path)


def test_month_outside_the_horizon_is_rejected(tmp_path):
    lines = launches.read_launches(write(tmp_path,
        "L,D99,B2B,UK,2026-11,5,\nL,D99,B2B,UK,2028-12,5,\nL,D99,B2B,UK,2027-01,5,\n"))
    with pytest.raises(ValueError, match=r"2026-11.*2028-12.*outside the forecast horizon"):
        launches.check_horizon(lines, "2026-12", "2028-11")
    launches.check_horizon(lines.iloc[[2]], "2026-12", "2028-11")      # inside: passes


def test_bad_file_stops_main_before_any_data_load(tmp_path, monkeypatch):
    main = pytest.importorskip("main")
    monkeypatch.setattr(config, "LAUNCHES_PATH",
                        write(tmp_path, "L,D99,Amazon,UK,2027-01,5,\n"))

    def no_load(*_a, **_k):
        raise AssertionError("data was loaded")
    monkeypatch.setattr(main, "load_all", no_load)
    monkeypatch.setattr("sys.argv", ["main.py", "--production", "--cached"])
    assert main.main() == 2


# ── (e) below zero is listed, not capped ────────────────────────────────────────

def test_cannibalisation_below_zero_is_listed_and_not_capped(tmp_path):
    lines = launches.read_launches(write(tmp_path,
        "Launch X,D99,Website,UK,2027-01,30,\n"
        "Launch X,D10,Website,UK,2027-01,-3,\n"))        # Website baseline is 2.0
    fc, by_channel = baseline()
    issues = launches.find_issues(lines, fc, by_channel)
    assert len(issues) == 1
    hit = issues.iloc[0]
    assert (hit["item_code"], hit["channel"], hit["year_month"]) == ("D10", "Website", "2027-01")
    assert "below zero" in hit["issue"]
    rows = launches.launch_rows(lines, FAMILY_MAP)
    assert rows.loc[rows["item_code"] == "D10", "yhat"].tolist() == [-3.0]


def test_negative_line_on_an_item_with_no_baseline_is_listed(tmp_path):
    lines = launches.read_launches(write(tmp_path, "Launch X,D77,B2B,UK,2027-01,-4,\n"))
    fc, by_channel = baseline()
    issues = launches.find_issues(lines, fc, by_channel)
    assert issues["item_code"].tolist() == ["D77"]
    assert "no baseline forecast" in issues.iloc[0]["issue"]
    assert launches.launch_rows(lines, FAMILY_MAP)["yhat"].tolist() == [-4.0]


# ── positive line on an item with a baseline: a promotion, listed not blocked ──

def test_positive_line_on_an_item_with_a_baseline_is_listed_not_capped(tmp_path):
    lines = launches.read_launches(write(tmp_path,
        "Launch X,D99,B2B,UK,2027-01,30,\n"
        "Launch X,D10,B2B,UK,2027-02,12,uplift\n"))
    fc, by_channel = baseline()
    issues = launches.find_issues(lines, fc, by_channel)
    assert issues["item_code"].tolist() == ["D10"]
    assert "promotion" in issues.iloc[0]["issue"]
    rows = launches.launch_rows(lines, FAMILY_MAP)
    assert rows.loc[rows["item_code"] == "D10", "yhat"].tolist() == [12.0]
    assert len(rows) == 2


# ── (f) two launches on one item and month are two rows ─────────────────────────

def test_two_launches_on_one_item_and_month_are_two_rows(tmp_path):
    lines = launches.read_launches(write(tmp_path,
        "Launch A,D10,B2B,UK,2027-01,-2,\n"
        "Launch B,D10,B2B,UK,2027-01,-3,\n"))
    rows = launches.launch_rows(lines, FAMILY_MAP)
    assert sorted(rows["launch_name"]) == ["Launch A", "Launch B"]
    assert sorted(rows["yhat"]) == [-3.0, -2.0]


# ── (g) old view: baseline + launch rows read as one row per item and month ─────

def view_body(name):
    sql = (VIEWS / f"{name}.sql").read_text(encoding="utf-8")
    found = re.search(rf"^CREATE OR ALTER VIEW dbo\.{name} AS\n(.*?);\s*^GO\s*$",
                      sql, re.DOTALL | re.MULTILINE)
    return found.group(1)


def run_view(name, batch):
    con = sqlite3.connect(":memory:")
    con.execute("ATTACH ':memory:' AS dbo")
    batch = batch if "channel_group" in batch.columns else batch.assign(channel_group=None)
    batch.to_sql("staged", con, index=False)
    con.execute("CREATE TABLE dbo.forecast_output AS SELECT * FROM staged")
    out = pd.read_sql(view_body(name), con)
    con.close()
    return out


def stored(item, channel, month, yhat, model="Prophet", layer="baseline", name=None,
           family="Lamps"):
    return {"item_code": item, "family": family, "year_month": month, "yhat": yhat,
            "yhat_lower": yhat, "yhat_upper": yhat, "model": model, "run_kind": "forecast",
            "run_date": "2026-12-13 10:00:00", "horizon": 2, "is_unvalidated": 0,
            "channel": channel, "location": None, "layer": layer, "launch_name": name}


@pytest.fixture
def launch_batch():
    return pd.DataFrame([
        stored("D10", "B2B", "2027-01", 8.0),
        stored("D10", "Website", "2027-01", 2.0),
        stored("D10", "B2B", "2027-01", 30.0, "Launch", "launch", "Launch X"),   # largest row
        stored("D10", "B2B", "2027-01", -5.0, "Launch", "launch", "Launch Y"),
        stored("D99", "Website", "2027-01", 40.0, "Launch", "launch", "Launch X", "Unknown"),
    ])


OLD_VIEW_COLUMNS = ["item_code", "family", "year_month", "yhat", "yhat_lower",
                    "yhat_upper", "model", "run_kind", "run_date"]


def test_old_view_sums_baseline_and_launch_rows(launch_batch):
    out = run_view("vw_forecast_output_latest", launch_batch).set_index("item_code")
    assert list(out.reset_index().columns) == OLD_VIEW_COLUMNS
    assert len(out) == 2
    assert out.loc["D10", "yhat"] == pytest.approx(35.0)
    assert out.loc["D99", "yhat"] == pytest.approx(40.0)


def test_old_view_says_launch_only_when_there_is_no_baseline_row(launch_batch):
    out = run_view("vw_forecast_output_latest", launch_batch).set_index("item_code")
    assert out.loc["D10", "model"] == "Prophet"       # baseline exists, launch row larger
    assert out.loc["D10", "family"] == "Lamps"
    assert out.loc["D99", "model"] == "Launch"        # launch rows only
    assert out.loc["D99", "family"] == "Unknown"


def test_detail_view_shows_layer_and_launch_name(launch_batch):
    out = run_view("vw_forecast_output_detail", launch_batch)
    assert {"layer", "launch_name"} <= set(out.columns)
    assert len(out) == 5
    assert sorted(out["launch_name"].dropna()) == ["Launch X", "Launch X", "Launch Y"]


def test_launch_is_in_the_model_filter_of_the_old_view_and_the_scoring_query():
    for sql in (view_body("vw_forecast_output_latest"), queries.DELIVERED_FORECASTS):
        found = re.search(r"model IN \(([^)]*)\)", sql)
        assert "'Launch'" in found.group(1)


# ── (h) a default production write has baseline rows only ───────────────────────

def test_default_write_is_baseline_only():
    fc, _ = baseline()
    rows = loader.forecast_rows(fc.assign(run_kind="forecast"), pd.Timestamp("2026-12-13"))
    assert (rows["layer"] == "baseline").all()
    assert rows["launch_name"].isna().all()
    loader.check_channel_batch(rows)


def test_writer_columns_include_layer_and_launch_name():
    assert {"layer", "launch_name"} <= set(loader._EXPECTED_OUTPUT_COLUMNS["forecast_output"])
    assert {"layer", "launch_name"} <= set(loader._FORECAST_OUTPUT_COLS)


def test_writer_accepts_launch_rows_in_a_channel_batch(tmp_path):
    # Step S5c-A: launch rows are channel rows; a new product needs no baseline row.
    lines = launches.read_launches(write(tmp_path, "Launch X,D99,B2B,UK,2027-01,30,\n"))
    rows = loader.forecast_rows(launches.launch_rows(lines, FAMILY_MAP).assign(
        run_kind="forecast"), pd.Timestamp("2026-12-13"))
    loader.check_channel_batch(rows)
    with pytest.raises(ValueError, match="baseline rows only"):
        loader.check_channel_batch(rows.assign(channel="ALL"))


@pytest.mark.parametrize("change, message", [
    ({"layer": "uplift"}, "unknown layer"),
    ({"launch_name": "Launch X"}, "launch_name"),
])
def test_writer_rejects_bad_layer_rows(change, message):
    fc, _ = baseline()
    rows = loader.forecast_rows(fc.assign(run_kind="forecast"), pd.Timestamp("2026-12-13"))
    with pytest.raises(ValueError, match=message):
        loader.check_channel_batch(rows.assign(**change))
