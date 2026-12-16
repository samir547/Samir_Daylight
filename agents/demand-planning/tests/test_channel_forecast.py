"""Acceptance tests for Step S5b (N-05): a B2B and a Website forecast per item.

The all-channel forecast is split by a Website share (Q14, ASSUMED); intercompany
history can be left out of training by one switch (Q15, ASSUMED). The old view
is run in SQLite, which only approximates SQL Server.
"""
import re
import sqlite3
from pathlib import Path

import pandas as pd
import pytest

import config
from data import loader
from preprocessing import channel

VIEWS = Path(__file__).resolve().parent.parent / "database" / "views"
TRAIN_END = "2026-11"


def months(first, last):
    return list(pd.period_range(first, last, freq="M").strftime("%Y-%m"))


def history(item, chan, month_list, units):
    return [{"item_code": item, "year_month": m, "channel": chan, "units": units}
            for m in month_list]


def forecast_frame():
    """Two items x three months, the columns main.py's forecast_df carries."""
    rows = []
    for item, base in (("OWN", 33.33), ("ZERO", 0.0)):
        for n, m in enumerate(months("2026-12", "2027-02")):
            yhat = round(base + 7.01 * n, 2) if base else 0.0
            rows.append({"ds": m, "item_code": item, "family": "F", "model": "Prophet",
                         "yhat": yhat, "yhat_lower": round(yhat * 0.5, 2),
                         "yhat_upper": round(yhat * 1.7, 2), "horizon": n + 1,
                         "is_unvalidated": False})
    return pd.DataFrame(rows)


SHARES = pd.DataFrame({"item_code": ["OWN", "ZERO"], "website_share": [0.137, 0.5],
                       "share_level": ["own", "family"]})


# ── (a) B2B + Website = all-channel yhat, never negative ────────────────────────

def test_channels_add_up_to_the_all_channel_forecast():
    fc = forecast_frame()
    split = channel.split_by_channel(fc, SHARES)
    assert set(split["channel"]) == {"B2B", "Website"}
    assert len(split) == 2 * len(fc)
    for col in ("yhat", "yhat_lower", "yhat_upper"):
        summed = split.groupby(["item_code", "ds"])[col].sum()
        total = fc.set_index(["item_code", "ds"])[col].reindex(summed.index)
        assert (summed - total).abs().max() < 1e-6
        assert (split[col] >= 0).all()
    assert split["location"].isna().all()
    web = split[(split.channel == "Website") & (split.item_code == "OWN")]
    assert web["yhat"].iloc[0] == round(33.33 * 0.137, 2)
    assert (web["share_level"] == "own").all()


# ── (d) the share rule ──────────────────────────────────────────────────────────

@pytest.fixture
def tagged():
    last12 = months("2025-12", "2026-11")
    rows = (
        # OWN: Website in 6 of the last 24 months -> its own share.
        history("OWN", "B2B", last12, 90.0) + history("OWN", "Website", last12[:6], 10.0)
        # FAM: Website in 5 months only -> the share of family F.
        + history("FAM", "B2B", last12, 50.0) + history("FAM", "Website", last12[:5], 4.0)
        # OLD: Website in 8 months, but all more than 24 months ago -> family F.
        + history("OLD", "B2B", last12, 20.0)
        + history("OLD", "Website", months("2023-01", "2023-08"), 30.0)
        # RETIRED predecessor of FAM with Website sales: counts for family F only.
        + history("RETIRED", "Website", last12, 1.0)
        # LONE: family G has no Website sales -> the overall share.
        + history("LONE", "B2B", last12, 40.0)
        # NOFAM: no family in the master table -> the overall share.
        + history("NOFAM", "B2B", last12, 10.0) + history("NOFAM", "Website", last12[:2], 5.0)
        # Intercompany, Unclear and Amazon count in neither channel.
        + history("OWN", "Intercompany", last12, 500.0)
        + history("OWN", "Unclear", last12, 500.0)
        + history("LONE", "Amazon", last12, 500.0)
    )
    return pd.DataFrame(rows)


FAMILY_MAP = pd.Series({"OWN": "F", "FAM": "F", "OLD": "F", "RETIRED": "F", "LONE": "G"})


def test_share_levels(tagged):
    shares = channel.website_shares(tagged, ["OWN", "FAM", "OLD", "LONE", "NOFAM"],
                                    FAMILY_MAP, TRAIN_END).set_index("item_code")
    assert shares["share_level"].to_dict() == {
        "OWN": "own", "FAM": "family", "OLD": "family", "LONE": "overall", "NOFAM": "overall"}
    assert shares.loc["OWN", "website_share"] == pytest.approx(60 / (60 + 1080))
    fam_w = 60 + 20 + 12          # OWN, FAM, RETIRED Website units in the last 12 months
    fam_b = 1080 + 600 + 240      # OWN, FAM, OLD B2B units in the last 12 months
    assert shares.loc["FAM", "website_share"] == pytest.approx(fam_w / (fam_w + fam_b))
    assert shares.loc["OLD", "website_share"] == shares.loc["FAM", "website_share"]
    all_w, all_b = fam_w + 10, fam_b + 480 + 120
    assert shares.loc["LONE", "website_share"] == pytest.approx(all_w / (all_w + all_b))
    assert shares.loc["NOFAM", "website_share"] == shares.loc["LONE", "website_share"]
    assert shares.loc["OWN", "website_months_24"] == 6


def test_months_after_training_end_are_not_used(tagged):
    late = pd.DataFrame(history("FAM", "Website", months("2026-12", "2027-03"), 99.0))
    shares = channel.website_shares(pd.concat([tagged, late]), ["FAM"], FAMILY_MAP, TRAIN_END)
    assert shares["share_level"].iloc[0] == "family"


# ── (c) intercompany switch, on made-up data ────────────────────────────────────

def test_drop_intercompany_changes_only_items_with_intercompany_history():
    prepared = pd.DataFrame({
        "item_code": ["A", "A", "B", "C"],
        "ds": pd.to_datetime(["2026-01-01", "2026-02-01", "2026-01-01", "2026-01-01"]),
        "y": [10.0, 4.0, 7.0, 3.0]})
    tagged = pd.DataFrame(
        history("A", "Intercompany", ["2026-01"], 2.0)
        + history("A", "Intercompany", ["2026-02"], 4.0)       # the whole month
        + history("A", "B2B", ["2026-01"], 8.0)
        + history("B", "Website", ["2026-01"], 7.0)
        + history("C", "Intercompany", ["2025-01"], 9.0))      # outside the frame
    out = channel.drop_intercompany(prepared, tagged)
    assert list(out.columns) == ["item_code", "ds", "y"]
    got = {(r.item_code, r.ds.strftime("%Y-%m")): r.y for r in out.itertuples()}
    assert got == {("A", "2026-01"): 8.0, ("B", "2026-01"): 7.0, ("C", "2026-01"): 3.0}


def test_intercompany_switch_is_off_by_default():
    assert config.EXCLUDE_INTERCOMPANY_FROM_TRAINING is False


# ── (e) pre-write check ─────────────────────────────────────────────────────────

def channel_batch():
    split = channel.split_by_channel(forecast_frame(), SHARES)
    return split.rename(columns={"ds": "year_month"})


def all_batch():
    return forecast_frame().rename(columns={"ds": "year_month"}).assign(channel="ALL")


def test_check_accepts_a_clean_all_batch_and_a_clean_channel_batch():
    loader.check_channel_batch(all_batch())
    loader.check_channel_batch(channel_batch(), stated_total=all_batch())


def test_check_rejects_a_mixed_batch():
    mixed = pd.concat([all_batch(), channel_batch()], ignore_index=True)
    with pytest.raises(ValueError, match="ALL rows and channel rows"):
        loader.check_channel_batch(mixed)


def test_check_rejects_a_missing_channel():
    batch = channel_batch()
    drop = batch.index[(batch.item_code == "OWN") & (batch.channel == "Website")][0]
    with pytest.raises(ValueError, match="missing"):
        loader.check_channel_batch(batch.drop(index=drop))


def test_check_rejects_channels_that_do_not_add_up_to_the_stated_total():
    batch = channel_batch()
    batch.loc[batch.index[0], "yhat"] += 0.5
    with pytest.raises(ValueError, match="stated total"):
        loader.check_channel_batch(batch, stated_total=all_batch())


def test_check_rejects_an_unknown_channel():
    with pytest.raises(ValueError, match="unknown channel"):
        loader.check_channel_batch(all_batch().assign(channel="Amazon"))


# ── (g) a default production write is an ALL batch ──────────────────────────────

def test_default_write_is_an_all_batch():
    fc = forecast_frame().assign(run_kind="forecast")      # what main.py passes
    rows = loader.forecast_rows(fc, pd.Timestamp("2026-12-13"))
    assert (rows["channel"] == "ALL").all()
    assert rows["location"].isna().all()
    assert {"channel", "location"} <= set(rows.columns)
    assert rows["year_month"].tolist() == fc["ds"].tolist()


def test_writer_columns_include_channel_and_location():
    assert {"channel", "location"} <= set(loader._EXPECTED_OUTPUT_COLUMNS["forecast_output"])


# ── (f) old view: a channel batch reads as one row per item and month ───────────

def view_body(name):
    sql = (VIEWS / f"{name}.sql").read_text(encoding="utf-8")
    found = re.search(rf"^CREATE OR ALTER VIEW dbo\.{name} AS\n(.*?);\s*^GO\s*$",
                      sql, re.DOTALL | re.MULTILINE)
    return found.group(1)


def run_view(name, batch):
    con = sqlite3.connect(":memory:")
    con.execute("ATTACH ':memory:' AS dbo")
    if "layer" not in batch.columns:                      # Step S8 columns
        batch = batch.assign(layer="baseline", launch_name=None)
    if "channel_group" not in batch.columns:              # Step S11 column
        batch = batch.assign(channel_group=None)
    batch.to_sql("staged", con, index=False)
    con.execute("CREATE TABLE dbo.forecast_output AS SELECT * FROM staged")
    out = pd.read_sql(view_body(name), con)
    con.close()
    return out


@pytest.fixture
def seven_months():
    """Months 2026-12..2027-06 for one item; the view keeps the first six."""
    rows = []
    for n, m in enumerate(months("2026-12", "2027-06")):
        rows.append({"item_code": "OWN", "family": "F", "year_month": m, "model": "Prophet",
                     "yhat": 10.0 + n, "yhat_lower": 5.0, "yhat_upper": 20.0 + n,
                     "horizon": n + 1, "is_unvalidated": 0})
    return pd.DataFrame(rows).assign(run_kind="forecast", run_date="2026-12-13 10:00:00",
                                     location=None)


OLD_VIEW_COLUMNS = ["item_code", "family", "year_month", "yhat", "yhat_lower",
                    "yhat_upper", "model", "run_kind", "run_date"]


def test_old_view_keeps_its_nine_columns(seven_months):
    out = run_view("vw_forecast_output_latest", seven_months.assign(channel="ALL"))
    assert list(out.columns) == OLD_VIEW_COLUMNS


def test_old_view_passes_an_all_batch_through(seven_months):
    out = run_view("vw_forecast_output_latest", seven_months.assign(channel="ALL"))
    expected = seven_months.iloc[:6][OLD_VIEW_COLUMNS].reset_index(drop=True)
    pd.testing.assert_frame_equal(out.sort_values("year_month").reset_index(drop=True),
                                  expected, check_dtype=False)


def test_old_view_sums_a_channel_batch_to_the_all_batch(seven_months):
    fc = seven_months.rename(columns={"year_month": "ds"})
    shares = pd.DataFrame({"item_code": ["OWN"], "website_share": [0.3],
                           "share_level": ["own"]})
    split = channel.split_by_channel(fc, shares).rename(columns={"ds": "year_month"})
    split = split.drop(columns=["website_share", "share_level"])
    from_all = run_view("vw_forecast_output_latest", seven_months.assign(channel="ALL"))
    from_channels = run_view("vw_forecast_output_latest", split)
    assert len(from_channels) == 6
    key = ["item_code", "year_month"]
    a = from_all.sort_values(key).reset_index(drop=True)
    c = from_channels.sort_values(key).reset_index(drop=True)
    for col in ("yhat", "yhat_lower", "yhat_upper"):
        assert (a[col] - c[col]).abs().max() < 1e-6
    pd.testing.assert_frame_equal(
        a.drop(columns=["yhat", "yhat_lower", "yhat_upper"]),
        c.drop(columns=["yhat", "yhat_lower", "yhat_upper"]))


def test_detail_view_shows_channel_and_location(seven_months):
    batch = seven_months.assign(channel="ALL")
    batch.loc[0, "location"] = "EU"
    out = run_view("vw_forecast_output_detail", batch).set_index("year_month")
    assert (out["channel"] == "ALL").all()
    assert out.loc["2026-12", "location"] == "EU"
    assert out.loc["2027-01", "location"] == "UNKNOWN"      # 'OWN' has no known prefix
    assert len(out) == 7
