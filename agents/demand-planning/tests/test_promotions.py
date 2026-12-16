"""Acceptance tests for Step S10 (N-06 promotion/push layer; Q4, Q9, Q18 ASSUMED).

A promotion is extra (or fewer) units on an item that already has a baseline
forecast, entered by Benjamin's team in a file: one line per item, channel,
location and month, no name. Promotions are not forecast. Rows carry layer
'promotion', model 'Promotion' and no launch_name; the baseline is not touched,
nothing is capped, and the writer blocks them until S5c. The views are run in
SQLite, which only approximates SQL Server.
"""
import re

import pandas as pd
import pytest

import config
from data import loader, queries
from preprocessing import launches, promotions
from tests.test_launches import (FAMILY_MAP, OLD_VIEW_COLUMNS, ROOT, baseline, run_view,
                                 stored, view_body)
from tests.test_launches import write as write_launches

HEADER = "item_code,channel,location,year_month,units,notes\n"


def write(tmp_path, body: str, name="promotions.csv"):
    path = tmp_path / name
    path.write_text(HEADER + body, encoding="utf-8")
    return path


NO_LAUNCHES = pd.DataFrame(columns=launches.COLUMNS).astype({"units": float})


# ── (a) empty or missing file: no promotion rows, no issues ─────────────────────

def test_missing_file_gives_no_promotion_lines(tmp_path):
    lines = promotions.read_promotions(tmp_path / "absent.csv")
    assert lines.empty
    assert promotions.promotion_rows(lines, FAMILY_MAP).empty


def test_header_only_file_gives_no_rows_and_no_issues(tmp_path):
    lines = promotions.read_promotions(write(tmp_path, ""))
    _, by_channel = baseline()
    assert promotions.promotion_rows(lines, FAMILY_MAP).empty
    assert promotions.find_issues(lines, by_channel, NO_LAUNCHES).empty


def test_production_file_is_header_only():
    assert config.PROMOTIONS_PATH == ROOT / "data" / "promotions.csv"
    assert config.PROMOTIONS_PATH.read_text(encoding="utf-8") == HEADER
    assert promotions.read_promotions(config.PROMOTIONS_PATH).empty


# ── (b) a promotion on an item with a baseline: exactly the file's units ────────

def test_promotion_gets_the_files_units_and_leaves_the_baseline_alone(tmp_path):
    lines = promotions.read_promotions(write(tmp_path,
        "D10,B2B,UK,2027-01,15,spring push\n"
        "D20,Website,UK,2027-02,-1.5,pull-forward\n"))
    fc, by_channel = baseline()
    fc_before, ch_before = fc.copy(), by_channel.copy()
    rows = promotions.promotion_rows(lines, FAMILY_MAP)
    issues = promotions.find_issues(lines, by_channel, NO_LAUNCHES)
    assert rows["yhat"].tolist() == [15.0, -1.5]
    assert (rows["yhat_lower"] == rows["yhat"]).all() and (rows["yhat_upper"] == rows["yhat"]).all()
    assert rows["channel"].tolist() == ["B2B", "Website"]
    assert set(rows["location"]) == {"UK"}
    assert rows["ds"].dt.strftime("%Y-%m").tolist() == ["2027-01", "2027-02"]
    assert set(rows["layer"]) == {"promotion"} and set(rows["model"]) == {"Promotion"}
    assert rows["launch_name"].isna().all()
    assert set(rows["family"]) == {"Lamps"}
    pd.testing.assert_frame_equal(fc, fc_before)
    pd.testing.assert_frame_equal(by_channel, ch_before)
    assert issues.empty                                  # Website D20 2027-02: 2.0 - 1.5 >= 0


# ── (c) promotion and launches in the same run ──────────────────────────────────

def test_promotion_and_launch_rows_are_distinct_layers(tmp_path):
    promo = promotions.read_promotions(write(tmp_path, "D10,B2B,UK,2027-01,12,\n"))
    launch = launches.read_launches(write_launches(tmp_path,
        "Launch X,D99,B2B,UK,2027-01,30,\nLaunch X,D10,B2B,UK,2027-01,-5,\n"))
    rows = pd.concat([promotions.promotion_rows(promo, FAMILY_MAP),
                      launches.launch_rows(launch, FAMILY_MAP)], ignore_index=True)
    assert sorted(rows["layer"]) == ["launch", "launch", "promotion"]
    assert not rows.duplicated(["item_code", "channel", "ds", "layer", "launch_name"]).any()
    d10 = rows[rows["item_code"] == "D10"].set_index("layer")["yhat"].to_dict()
    assert d10 == {"promotion": 12.0, "launch": -5.0}


def test_below_zero_only_when_launch_and_promotion_are_both_negative(tmp_path):
    # Website baseline is 2.0 a month: launch -1.5 alone and promotion -1.0 alone stay >= 0.
    promo = promotions.read_promotions(write(tmp_path, "D10,Website,UK,2027-01,-1,\n"))
    launch = launches.read_launches(write_launches(tmp_path,
        "Launch X,D99,Website,UK,2027-01,30,\nLaunch X,D10,Website,UK,2027-01,-1.5,\n"))
    _, by_channel = baseline()
    assert promotions.find_issues(promo, by_channel, NO_LAUNCHES).empty
    assert launches.find_issues(launch, baseline()[0], by_channel).empty
    issues = promotions.find_issues(promo, by_channel, launch)
    assert len(issues) == 1
    hit = issues.iloc[0]
    assert (hit["item_code"], hit["channel"], hit["year_month"]) == ("D10", "Website", "2027-01")
    assert "below zero" in hit["issue"] and "-1.50" in hit["issue"]
    assert promotions.promotion_rows(promo, FAMILY_MAP)["yhat"].tolist() == [-1.0]  # not capped


@pytest.fixture
def layered_batch():
    return pd.DataFrame([
        stored("D10", "B2B", "2027-01", 8.0),
        stored("D10", "Website", "2027-01", 2.0),
        stored("D10", "B2B", "2027-01", 50.0, "Promotion", "promotion"),          # largest row
        stored("D10", "B2B", "2027-01", -5.0, "Launch", "launch", "Launch X"),
        stored("D99", "Website", "2027-01", 40.0, "Launch", "launch", "Launch X", "Unknown"),
    ])


def test_old_view_sums_baseline_launch_and_promotion_rows(layered_batch):
    out = run_view("vw_forecast_output_latest", layered_batch).set_index("item_code")
    assert len(out) == 2
    assert out.loc["D10", "yhat"] == pytest.approx(55.0)
    assert out.loc["D99", "yhat"] == pytest.approx(40.0)


def test_detail_view_shows_the_promotion_row(layered_batch):
    out = run_view("vw_forecast_output_detail", layered_batch)
    assert len(out) == 5
    assert out["layer"].value_counts().to_dict() == {"baseline": 2, "launch": 2, "promotion": 1}


def test_promotion_is_in_the_model_filter_of_both_views_and_the_scoring_query():
    for sql in (view_body("vw_forecast_output_latest"), view_body("vw_forecast_output_detail"),
                queries.DELIVERED_FORECASTS):
        found = re.search(r"model IN \(([^)]*)\)", sql)
        assert "'Promotion'" in found.group(1) and "'Launch'" in found.group(1)


# ── (d) bad input fails fast with a clear message ───────────────────────────────

@pytest.mark.parametrize("body, message", [
    ("D10,Amazon,UK,2027-01,5,\n", "Amazon has its own agent"),
    ("D10,Retail,UK,2027-01,5,\n", "unknown channel"),
    ("D10,B2B,UK,2027-13,5,\n", "bad month"),
    ("D10,B2B,UK,Jan-27,5,\n", "bad month"),
    ("D10,B2B,UK,2027-01,5,\nD10,B2B,UK,2027-01,6,\n", "duplicate line"),
    ("D10,B2B,EU,2027-01,5,\n", "location"),
    ("D10,B2B,UK,2027-01,five,\n", "units"),
    ("D10,B2B,UK,2027-01,0,\n", "units"),
    (",B2B,UK,2027-01,5,\n", "blank"),
])
def test_bad_lines_are_rejected(tmp_path, body, message):
    with pytest.raises(ValueError, match=f"Promotions file.*{message}"):
        promotions.read_promotions(write(tmp_path, body))


def test_missing_column_is_rejected(tmp_path):
    path = tmp_path / "promotions.csv"
    path.write_text("item_code,channel,year_month,units\nD10,B2B,2027-01,5\n", encoding="utf-8")
    with pytest.raises(ValueError, match="missing column"):
        promotions.read_promotions(path)


def test_same_item_on_two_channels_is_not_a_duplicate(tmp_path):
    lines = promotions.read_promotions(write(tmp_path,
        "D10,B2B,UK,2027-01,5,\nD10,Website,UK,2027-01,5,\n"))
    assert len(lines) == 2


def test_month_outside_the_horizon_is_rejected(tmp_path):
    lines = promotions.read_promotions(write(tmp_path,
        "D10,B2B,UK,2026-11,5,\nD10,B2B,UK,2028-12,5,\nD10,B2B,UK,2027-01,5,\n"))
    with pytest.raises(ValueError, match=r"Promotions file.*2026-11.*2028-12.*outside"):
        promotions.check_horizon(lines, "2026-12", "2028-11")
    promotions.check_horizon(lines.iloc[[2]], "2026-12", "2028-11")    # inside: passes


def test_bad_file_stops_main_before_any_data_load(tmp_path, monkeypatch):
    main = pytest.importorskip("main")
    monkeypatch.setattr(config, "PROMOTIONS_PATH", write(tmp_path, "D10,Amazon,UK,2027-01,5,\n"))

    def no_load(*_a, **_k):
        raise AssertionError("data was loaded")
    monkeypatch.setattr(main, "load_all", no_load)
    monkeypatch.setattr("sys.argv", ["main.py", "--production", "--cached"])
    assert main.main() == 2


# ── (e) listed in promotion_issues.csv, never capped ────────────────────────────

def test_item_and_channel_with_no_baseline_is_listed(tmp_path):
    lines = promotions.read_promotions(write(tmp_path, "D77,B2B,UK,2027-01,9,\n"))
    _, by_channel = baseline()
    issues = promotions.find_issues(lines, by_channel, NO_LAUNCHES)
    assert issues["item_code"].tolist() == ["D77"]
    assert "no baseline" in issues.iloc[0]["issue"]
    assert promotions.promotion_rows(lines, FAMILY_MAP)["yhat"].tolist() == [9.0]


def test_negative_promotion_below_zero_is_listed_and_not_capped(tmp_path):
    lines = promotions.read_promotions(write(tmp_path,
        "D10,Website,UK,2027-01,-3,\nD20,B2B,UK,2027-01,-3,\n"))      # Website 2.0, B2B 8.0
    _, by_channel = baseline()
    issues = promotions.find_issues(lines, by_channel, NO_LAUNCHES)
    assert len(issues) == 1
    hit = issues.iloc[0]
    assert (hit["item_code"], hit["channel"], hit["year_month"]) == ("D10", "Website", "2027-01")
    assert "below zero" in hit["issue"]
    assert list(issues.columns) == promotions.ISSUE_COLS
    assert promotions.promotion_rows(lines, FAMILY_MAP)["yhat"].tolist() == [-3.0, -3.0]


# ── (f) writer: promotion rows blocked; launch_name only on launch rows ─────────

def promotion_batch(tmp_path):
    lines = promotions.read_promotions(write(tmp_path, "D10,B2B,UK,2027-01,12,\n"))
    return loader.forecast_rows(promotions.promotion_rows(lines, FAMILY_MAP).assign(
        run_kind="forecast"), pd.Timestamp("2026-12-13"))


def test_writer_accepts_promotion_rows_in_a_channel_batch(tmp_path):
    # Step S5c-A: promotion rows are channel rows, never part of an ALL batch.
    rows = promotion_batch(tmp_path)
    assert rows["launch_name"].isna().all()
    loader.check_channel_batch(rows)
    with pytest.raises(ValueError, match="baseline rows only"):
        loader.check_channel_batch(rows.assign(channel="ALL"))


def test_writer_rejects_a_promotion_row_with_a_launch_name(tmp_path):
    rows = promotion_batch(tmp_path).assign(launch_name="Launch X")
    with pytest.raises(ValueError, match="launch_name"):
        loader.check_channel_batch(rows)


def test_writer_rejects_a_launch_row_without_a_launch_name(tmp_path):
    lines = launches.read_launches(write_launches(tmp_path, "Launch X,D99,B2B,UK,2027-01,30,\n"))
    rows = loader.forecast_rows(launches.launch_rows(lines, FAMILY_MAP).assign(
        run_kind="forecast", launch_name=None), pd.Timestamp("2026-12-13"))
    with pytest.raises(ValueError, match="launch_name"):
        loader.check_channel_batch(rows)


# ── (g) old view: 9 columns, types and the baseline's label kept ────────────────

def test_old_view_columns_types_and_label_unchanged(layered_batch):
    out = run_view("vw_forecast_output_latest", layered_batch).set_index("item_code")
    assert list(out.reset_index().columns) == OLD_VIEW_COLUMNS
    assert out.loc["D10", "model"] == "Prophet"       # promotion row is larger, label stays
    assert out.loc["D10", "family"] == "Lamps"
    body = view_body("vw_forecast_output_latest")
    for col in ("yhat", "yhat_lower", "yhat_upper"):
        assert f"CAST(SUM({col})" in body and "AS DECIMAL(12, 2))" in body


# ── (h) a default production write has baseline rows only ───────────────────────

def test_default_production_write_has_no_promotion_rows():
    fc, _ = baseline()
    rows = loader.forecast_rows(fc.assign(run_kind="forecast"), pd.Timestamp("2026-12-13"))
    assert set(rows["layer"]) == {"baseline"}
    loader.check_channel_batch(rows)
    assert promotions.read_promotions(config.PROMOTIONS_PATH).empty
