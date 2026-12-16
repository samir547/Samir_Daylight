"""Acceptance tests for Step S11 (E-01): EU B2B split into Southern, Northern and Other.

The B2B forecast of each EU (E-prefix, Q11) item is split by share (Q19, ASSUMED),
with the same share rule as the Website share (Q14). The group is the Territory
group of the customer's current rep, or of the invoice rep for customers with no
CUSTOMERS record (Q12, E32). Views run in SQLite, which only approximates SQL Server.
"""
import logging
from pathlib import Path

import pandas as pd
import pytest

import config
from data import loader, queries
from preprocessing import channel, scope
from tests.test_channel_forecast import OLD_VIEW_COLUMNS, months, run_view

TRAIN_END = "2026-11"
LAST12 = months("2025-12", "2026-11")
GROUP_COLS = ["share_Southern", "share_Northern", "share_Other"]
MIGRATION = (Path(__file__).resolve().parent.parent / "database" / "migrations"
             / "2026-12-13_forecast_output_channel_group.sql")


def hist(item, chan, group, month_list, units):
    return [{"item_code": item, "year_month": m, "channel": chan, "territory_group": group,
             "rep": "r", "rep_source": "customer", "reason": "", "units": units}
            for m in month_list]


def forecast_frame(items=("E100", "D200")):
    rows = []
    for item in items:
        for n, m in enumerate(months("2026-12", "2027-02")):
            yhat = round(41.37 + 7.01 * n, 2)
            rows.append({"ds": m, "item_code": item, "family": "F", "model": "Prophet",
                         "yhat": yhat, "yhat_lower": round(yhat * 0.5, 2),
                         "yhat_upper": round(yhat * 1.7, 2), "horizon": n + 1,
                         "is_unvalidated": False})
    return pd.DataFrame(rows)


WEB = pd.DataFrame({"item_code": ["E100", "D200"], "website_share": [0.137, 0.2],
                    "share_level": ["own", "own"]})


def group_shares_frame(item="E100", s=0.35, n=0.63, o=0.02):
    return pd.DataFrame({"item_code": [item], "share_Southern": [s], "share_Northern": [n],
                         "share_Other": [o], "share_level": ["own"]})


# ── (a) empty or unmapped: ALL rows untouched, B2B + Website = ALL, NULL groups ─

def test_unmapped_history_sends_all_eu_b2b_to_other_and_leaves_the_rest_alone():
    tagged = pd.DataFrame(hist("E100", "B2B", "UK& IE", LAST12, 10.0)
                          + hist("D200", "B2B", "UK& IE", LAST12, 10.0))
    fc = forecast_frame()
    before = fc.copy()
    shares = channel.group_shares(tagged, fc["item_code"].unique(), pd.Series(dtype=str),
                                  TRAIN_END)
    assert list(shares["item_code"]) == ["E100"]                  # only EU items
    assert shares[GROUP_COLS].iloc[0].tolist() == [0.0, 0.0, 1.0]
    by_channel = channel.split_by_channel(fc, WEB)
    out = channel.split_by_group(by_channel, shares)
    pd.testing.assert_frame_equal(fc, before)                     # the ALL rows are not changed
    for col in ("yhat", "yhat_lower", "yhat_upper"):
        summed = out.groupby(["item_code", "ds"])[col].sum()
        total = fc.set_index(["item_code", "ds"])[col].reindex(summed.index)
        assert (summed - total).abs().max() < 1e-9
    eu_b2b = (out.channel == "B2B") & out.item_code.str.startswith("E")
    assert set(out.loc[eu_b2b, "channel_group"]) == {"Southern", "Northern", "Other"}
    assert (out.loc[eu_b2b & (out.channel_group != "Other"), "yhat"] == 0).all()
    assert out.loc[~eu_b2b, "channel_group"].isna().all()         # Website, UK B2B
    assert len(out) == len(by_channel) + 2 * 3                    # one EU B2B row -> three


def test_no_eu_history_at_all_still_gives_every_eu_item_a_share():
    tagged = pd.DataFrame(hist("D200", "B2B", "UK& IE", LAST12, 10.0))
    shares = channel.group_shares(tagged, ["E100"], pd.Series(dtype=str), TRAIN_END)
    assert shares[GROUP_COLS].iloc[0].tolist() == [0.0, 0.0, 1.0]


# ── (b) Southern + Northern + Other = the B2B row; no negatives; bounds alike ───

def test_groups_add_up_to_the_b2b_row():
    by_channel = channel.split_by_channel(forecast_frame(), WEB)
    out = channel.split_by_group(by_channel, group_shares_frame())
    b2b = by_channel[(by_channel.channel == "B2B") & (by_channel.item_code == "E100")]
    groups = out[out.channel_group.notna()]
    assert set(groups.channel_group) == {"Southern", "Northern", "Other"}
    for col in ("yhat", "yhat_lower", "yhat_upper"):
        summed = groups.groupby("ds")[col].sum()
        assert (summed - b2b.set_index("ds")[col].reindex(summed.index)).abs().max() < 2e-13
        assert (groups[col] >= 0).all()
    south = groups[groups.channel_group == "Southern"].set_index("ds")
    assert ((south["yhat"] - b2b.set_index("ds")["yhat"] * 0.35).abs() <= 0.01).all()
    for _, row in groups.iterrows():                              # bounds scaled alike
        assert row.yhat_lower - 0.02 <= row.yhat <= row.yhat_upper + 0.02


def test_tiny_values_never_go_negative():
    fc = forecast_frame(("E100",)).assign(yhat=0.01, yhat_lower=0.0, yhat_upper=0.02)
    by_channel = channel.split_by_channel(fc, WEB.assign(website_share=0.0))
    out = channel.split_by_group(by_channel, group_shares_frame(s=0.5, n=0.5, o=0.0))
    groups = out[out.channel_group.notna()]
    for col in ("yhat", "yhat_lower", "yhat_upper"):
        assert (groups[col] >= 0).all()
        assert (groups.groupby("ds")[col].sum() - fc.set_index("ds")[col]).abs().max() < 2e-13


def test_an_eu_item_without_a_share_stops_the_split():
    by_channel = channel.split_by_channel(forecast_frame(), WEB)
    with pytest.raises(ValueError, match="E100"):
        channel.split_by_group(by_channel, group_shares_frame(item="E999"))


# ── (c) share levels ─────────────────────────────────────────────────────────────

@pytest.fixture
def tagged():
    rows = (
        # OWN: EU B2B sales in 12 months; Southern 30, Northern 60, no Other -> own.
        hist("E1", "B2B", "Southern Europe", LAST12, 30.0)
        + hist("E1", "B2B", "Northern Europe", LAST12, 60.0)
        # FEW: 5 months only -> family F.
        + hist("E2", "B2B", "Southern Europe", LAST12[:5], 10.0)
        # OLD: 8 months, all 13-24 months back, none in the last 12 -> family F.
        + hist("E3", "B2B", "Northern Europe", months("2025-01", "2025-08"), 50.0)
        # RETIRED code of family F: counts for the family only.
        + hist("E9", "B2B", "UK& IE", LAST12, 2.0)
        # LONE: family G sold only in 2023 -> the overall share.
        + hist("E4", "B2B", "Southern Europe", months("2023-01", "2023-12"), 40.0)
        # NOFAM: no family in the master table -> the overall share.
        + hist("E5", "B2B", "Northern Europe", LAST12[:3], 5.0)
        # Not counted: UK items, Website and Intercompany rows, months after TRAIN_END.
        + hist("D1", "B2B", "Southern Europe", LAST12, 999.0)
        + hist("E1", "Website", "Daylight Website EU", LAST12, 999.0)
        + hist("E1", "Intercompany", "House Account", LAST12, 999.0)
        + hist("E2", "B2B", "Northern Europe", months("2026-12", "2027-06"), 999.0)
    )
    return pd.DataFrame(rows)


FAMILY_MAP = pd.Series({"E1": "F", "E2": "F", "E3": "F", "E9": "F", "E4": "G", "D1": "F"})


def test_share_levels(tagged):
    shares = channel.group_shares(tagged, ["E1", "E2", "E3", "E4", "E5", "D1"],
                                  FAMILY_MAP, TRAIN_END).set_index("item_code")
    assert list(shares.index) == ["E1", "E2", "E3", "E4", "E5"]   # D1 is not EU
    assert shares["share_level"].to_dict() == {
        "E1": "own", "E2": "family", "E3": "family", "E4": "overall", "E5": "overall"}
    assert shares.loc["E1", GROUP_COLS].tolist() == pytest.approx([1 / 3, 2 / 3, 0.0])
    fam_s, fam_n, fam_o = 360 + 50, 720, 24          # E1, E2, E9 in the last 12 months
    fam = fam_s + fam_n + fam_o
    assert shares.loc["E2", GROUP_COLS].tolist() == pytest.approx(
        [fam_s / fam, fam_n / fam, fam_o / fam])
    assert shares.loc["E3", GROUP_COLS].tolist() == shares.loc["E2", GROUP_COLS].tolist()
    all_n = fam_n + 15
    total = fam + 15
    assert shares.loc["E4", GROUP_COLS].tolist() == pytest.approx(
        [fam_s / total, all_n / total, fam_o / total])
    assert shares.loc["E5", GROUP_COLS].tolist() == shares.loc["E4", GROUP_COLS].tolist()
    assert shares.loc["E1", "eu_b2b_months_24"] == 12
    assert shares.loc["E3", "eu_b2b_months_24"] == 8
    assert (shares[GROUP_COLS].sum(axis=1) - 1).abs().max() < 1e-12


def test_website_shares_are_unchanged_by_the_shared_helper():
    rows = (hist("D1", "B2B", "g", LAST12, 90.0) + hist("D1", "Website", "g", LAST12[:6], 10.0)
            + hist("D2", "B2B", "g", LAST12, 50.0))
    out = channel.website_shares(pd.DataFrame(rows), ["D1", "D2"], pd.Series({"D1": "F"}),
                                 TRAIN_END)
    assert list(out.columns) == ["item_code", "family", "website_months_24", "share_level",
                                 "website_share"]
    assert out.set_index("item_code")["share_level"].to_dict() == {"D1": "own", "D2": "overall"}
    assert out.set_index("item_code").loc["D1", "website_share"] == 60 / (60 + 1080)


# ── (d) tagging: current rep, invoice rep fallback, no rep at all ───────────────

TERRITORY = pd.DataFrame([
    ("AC", "Agnes Cousin", "Southern Europe", "UK&EU", "B2B"),
    ("RK2", "Robert Kaurin", "Northern Europe", "UK&EU", "B2B"),
    ("CEU", "Carl Europa", "Central Europe", "UK&EU", "B2B"),       # unknown group name
], columns=["BDM", "Department", "Territory", "Company", "Channel"])


def _row(item, rep, qty, month="2026-01"):
    known = rep != "Unattributed"                  # no CUSTOMERS record: no territory, channel
    return {"item_code": item, "bdm_name": rep, "bdm_code": "x", "region": "2 EU",
            "territory": "UK&EU" if known else None, "channel": "B2B" if known else None,
            "year_month": month,
            "monthly_qty": str(qty), "transaction_count": "1"}


def _extra(item, qty, customer, inv_code=None, inv_name=None, month="2026-01"):
    return {"item_code": item, "bdm_name": "Unattributed", "territory": None,
            "channel": None, "year_month": month, "customer_no": customer, "sector": None,
            "no_record": "1", "invoice_rep_code": inv_code, "invoice_rep_name": inv_name,
            "units": str(qty)}


@pytest.fixture
def tagged_eu():
    raw = pd.DataFrame([_row("E1", "Agnes Cousin", 100), _row("E1", "Unattributed", 30),
                        _row("E2", "Carl Europa", 12)])
    extras = pd.DataFrame([_extra("E1", 20, "N1", inv_code="RK2"),
                           _extra("E1", 10, "N2")])            # no record, no invoice rep
    kept, amazon = scope.filter_amazon_channel(raw)
    return channel.tag_history(kept, amazon, TERRITORY, extras)


def test_tagging_by_current_rep_and_invoice_rep(tagged_eu):
    b2b = tagged_eu[tagged_eu.channel == "B2B"]
    by_group = b2b.groupby(b2b.territory_group.map(channel.channel_group_of))["units"].sum()
    assert by_group["Southern"] == 100                 # customer's current rep
    assert by_group["Northern"] == 20                  # no record: the invoice rep
    assert by_group["Other"] == 12                     # unknown group name


def test_no_record_and_no_invoice_rep_is_listed(tagged_eu):
    issues = channel.group_issues(tagged_eu)
    unclear = issues[issues.channel == "Unclear"]
    assert unclear["units"].sum() == 10
    shares = channel.group_shares(tagged_eu, ["E1"], pd.Series(dtype=str), TRAIN_END)
    # overall share (E1 has 1 month, no family): the 10 Unclear units count in no group
    assert shares[GROUP_COLS].iloc[0].tolist() == pytest.approx([100 / 132, 20 / 132, 12 / 132])


# ── (e) an unknown Territory group goes to Other, is warned about and listed ───

def test_unknown_group_is_warned_about_and_listed(tagged_eu, caplog):
    with caplog.at_level(logging.WARNING):
        issues = channel.group_issues(tagged_eu)
    unknown = issues[issues.territory_group == "Central Europe"]
    assert unknown["units"].sum() == 12
    assert "Central Europe" in caplog.text
    shares = channel.group_shares(tagged_eu, ["E2"], pd.Series({"E2": "G"}), TRAIN_END)
    assert shares[GROUP_COLS].iloc[0].tolist() == [0.0, 0.0, 1.0]


def test_known_other_groups_are_not_listed():
    tagged = pd.DataFrame(hist("E1", "B2B", "UK& IE", LAST12, 10.0)
                          + hist("E1", "B2B", "Southern Europe", LAST12, 10.0)
                          + hist("D1", "B2B", "Central Europe", LAST12, 10.0))   # not EU
    assert channel.group_issues(tagged).empty


# ── (f) views: the old view sums groups, the detail view shows them ─────────────

@pytest.fixture
def seven_months():
    rows = []
    for n, m in enumerate(months("2026-12", "2027-06")):
        rows.append({"item_code": "E100", "family": "F", "year_month": m, "model": "Prophet",
                     "yhat": 10.37 + n, "yhat_lower": 5.11, "yhat_upper": 20.0 + n,
                     "horizon": n + 1, "is_unvalidated": 0})
    return pd.DataFrame(rows).assign(run_kind="forecast", run_date="2026-12-13 10:00:00",
                                     location=None)


def _group_batch(seven_months):
    fc = seven_months.rename(columns={"year_month": "ds"})
    by_channel = channel.split_by_channel(fc, WEB.iloc[:1])
    out = channel.split_by_group(by_channel, group_shares_frame())
    return out.drop(columns=["website_share", "share_level"]).rename(columns={"ds": "year_month"})


def test_old_view_sums_groups_to_the_same_totals(seven_months):
    from_all = run_view("vw_forecast_output_latest",
                        seven_months.assign(channel="ALL", channel_group=None))
    from_groups = run_view("vw_forecast_output_latest", _group_batch(seven_months))
    assert list(from_groups.columns) == OLD_VIEW_COLUMNS
    key = ["item_code", "year_month"]
    a = from_all.sort_values(key).reset_index(drop=True)
    g = from_groups.sort_values(key).reset_index(drop=True)
    assert len(g) == 6
    for col in ("yhat", "yhat_lower", "yhat_upper"):
        assert (a[col] - g[col]).abs().max() < 1e-6
    pd.testing.assert_frame_equal(a.drop(columns=["yhat", "yhat_lower", "yhat_upper"]),
                                  g.drop(columns=["yhat", "yhat_lower", "yhat_upper"]))


def test_detail_view_carries_channel_group(seven_months):
    out = run_view("vw_forecast_output_detail", _group_batch(seven_months))
    assert "channel_group" in out.columns
    assert set(out.loc[out.channel == "B2B", "channel_group"]) == {"Southern", "Northern", "Other"}
    assert out.loc[out.channel == "Website", "channel_group"].isna().all()


# ── (g) a default production write is ALL rows with a NULL group ────────────────

def test_default_write_has_a_null_group():
    rows = loader.forecast_rows(forecast_frame().assign(run_kind="forecast"),
                                pd.Timestamp("2026-12-13"))
    assert (rows["channel"] == "ALL").all()
    assert "channel_group" in rows.columns
    assert rows["channel_group"].isna().all()
    loader.check_channel_batch(rows)


def test_writer_accepts_group_rows_on_eu_b2b_only():
    # Step S5c-A: group rows are written in a channel batch, on EU B2B baseline rows.
    by_channel = channel.split_by_channel(forecast_frame(), WEB)
    out = channel.split_by_group(by_channel, group_shares_frame())
    rows = loader.forecast_rows(out.assign(run_kind="forecast"), pd.Timestamp("2026-12-13"))
    loader.check_channel_batch(rows, stated_total=forecast_frame().rename(
        columns={"ds": "year_month"}).assign(channel="ALL"))
    website = rows.index[rows["channel"] == "Website"][0]
    with pytest.raises(ValueError, match="EU B2B baseline"):
        loader.check_channel_batch(rows.assign(channel_group=rows["channel_group"].where(
            rows.index != website, "Southern")))


def test_schema_knows_channel_group():
    assert "channel_group" in loader._EXPECTED_OUTPUT_COLUMNS["forecast_output"]
    assert "channel_group NVARCHAR(50) NULL" in queries.CREATE_FORECAST_OUTPUT


def test_migration_adds_the_column_only_and_is_safe_to_run_twice():
    sql = MIGRATION.read_text(encoding="utf-8")
    body = "\n".join(l for l in sql.splitlines() if not l.lstrip().startswith("--")).upper()
    assert "IF COL_LENGTH('DBO.FORECAST_OUTPUT', 'CHANNEL_GROUP') IS NULL" in body
    assert "ADD CHANNEL_GROUP NVARCHAR(50) NULL" in body
    for word in ("DROP", "UPDATE", "DELETE", "INSERT"):
        assert word not in body


def test_config_mapping_lives_in_one_place():
    assert config.CHANNEL_GROUP_OF_TERRITORY == {"Southern Europe": "Southern",
                                                 "Northern Europe": "Northern"}
    assert channel.channel_group_of("Southern Europe") == "Southern"
    assert channel.channel_group_of(None) == "Other"
