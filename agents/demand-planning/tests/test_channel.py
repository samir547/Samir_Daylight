"""Acceptance tests for Step S5a: channel tag on history (N-05, data side only).

Rules under test (ASSUMED Q2, PROVISIONAL E1), applied in this order:
Amazon (today's CUSTOMERS.CHANNEL test) -> intercompany (customer SECTOR) ->
Website (rep's Territory.Channel) -> B2B (rep's Territory.Channel) -> Unclear.
"""
import pandas as pd
import pytest

import config
from preprocessing import channel, scope

TERRITORY = pd.DataFrame([
    # BDM code, Department (the rep), Territory (group), Company, Channel
    ("RK2", "Robert Kaurin", "Northern Europe", "UK&EU", "B2B"),
    ("HA", "House Accounts", "House Account", "UK&EU", "B2B"),
    ("WEB", "WEBUK  Sales", "Daylight Website UK", "UK&EU", "Web"),
    ("HU", "House USA", "Daylight Website USA", "US", "Web"),
    ("AMUK", "Ankush Barot UK", "Amazon UK", "UK&EU", "Amazon"),
    ("ODD", "Odd Rep", "Somewhere", "UK&EU", "Partner"),
], columns=["BDM", "Department", "Territory", "Company", "Channel"])


def _row(item, rep, channel_value, qty, month="2026-01", territory="UK&EU"):
    return {"item_code": item, "bdm_name": rep, "bdm_code": "x", "region": "1 UK",
            "territory": territory, "channel": channel_value, "year_month": month,
            "monthly_qty": str(qty), "transaction_count": "1"}


def _extra(item, rep, channel_value, qty, *, sector=None, no_record=0, inv_code=None,
           inv_name=None, customer="C1", month="2026-01", territory="UK&EU"):
    return {"item_code": item, "bdm_name": rep, "territory": territory,
            "channel": channel_value, "year_month": month, "customer_no": customer,
            "sector": sector, "no_record": str(no_record), "invoice_rep_code": inv_code,
            "invoice_rep_name": inv_name, "units": str(qty)}


@pytest.fixture
def raw():
    return pd.DataFrame([
        _row("D1", "Robert Kaurin", "B2B", 100),          # plain B2B, 30 of it intercompany
        _row("D2", "WEBUK  Sales", "Web", 40),            # Website
        _row("D3", "WEBUK Sales", "B2B", 2),              # single space: same rep after normalising
        _row("D4", "Robert Kaurin", "Exhibition", 7),     # Exhibition -> B2B
        _row("D5", "House Accounts", "B2C", 3),           # B2C -> B2B
        _row("D6", "Ankush Barot UK", "Amazon", 500),     # Amazon
        _row("D7", "House USA", "Amazon", 90, territory="US"),  # E1 would say Web; stays Amazon
        _row("D8", "Odd Rep", "B2B", 11),                 # unknown Territory.Channel -> Unclear
        _row("D9", "Nobody Known", "B2B", 13),            # rep not in Territory -> Unclear
        _row("E1", "Unattributed", None, 60, territory=None),  # no CUSTOMERS record
    ])


@pytest.fixture
def extras():
    return pd.DataFrame([
        _extra("D1", "Robert Kaurin", "B2B", 30, sector="INT", customer="DAYLTD"),
        _extra("D1", "Robert Kaurin", "B2B", 70, sector="SEW", customer="C2"),
        # no-record customers on the Unattributed row: fallback to the invoice rep
        _extra("E1", "Unattributed", None, 20, no_record=1, inv_code="RK2", territory=None, customer="N1"),
        _extra("E1", "Unattributed", None, 15, no_record=1, inv_name="WEBUK Sales", territory=None, customer="N2"),
        _extra("E1", "Unattributed", None, 2, no_record=1, inv_code="AMUK", territory=None, customer="N3"),
        _extra("E1", "Unattributed", None, 5, no_record=1, inv_code="CH2", territory=None, customer="N4"),
        # 18 units of E1 have no line in the extract at all
    ])


def _tag(raw, extras):
    kept, amazon = scope.filter_amazon_channel(raw)
    return channel.tag_history(kept, amazon, TERRITORY, extras)


def _units(tagged, **match):
    sel = tagged
    for col, val in match.items():
        sel = sel[sel[col] == val]
    return round(float(sel["units"].sum()), 2)


def test_a_units_reconcile_to_the_unit(raw, extras):
    tagged = _tag(raw, extras)
    assert _units(tagged) == pytest.approx(pd.to_numeric(raw["monthly_qty"]).sum(), abs=0.005)
    assert set(tagged["channel"]) <= set(channel.LABELS)
    by_channel = tagged.groupby("channel")["units"].sum()
    assert by_channel[channel.B2B] == pytest.approx(70 + 7 + 3 + 20)
    assert by_channel[channel.WEBSITE] == pytest.approx(40 + 2 + 15)
    assert by_channel[channel.INTERCOMPANY] == pytest.approx(30)
    assert by_channel[channel.AMAZON] == pytest.approx(590)
    assert by_channel[channel.UNCLEAR] == pytest.approx(11 + 13 + 2 + 5 + 18)


def test_b_amazon_exclusion_is_unchanged(raw, extras):
    kept, amazon = scope.filter_amazon_channel(raw)
    tagged = channel.tag_history(kept, amazon, TERRITORY, extras)
    tagged_amazon = tagged[tagged["channel"] == channel.AMAZON]
    key = ["item_code", "bdm_name", "year_month"]
    assert sorted(map(tuple, tagged_amazon[key].values)) == sorted(map(tuple, amazon[key].values))
    assert _units(tagged_amazon) == pytest.approx(pd.to_numeric(amazon["monthly_qty"]).sum())
    # The rep in a Website territory with CUSTOMERS.CHANNEL 'Amazon' stays Amazon,
    # and an Amazon invoice rep on a no-record customer does not make it Amazon.
    assert _units(tagged, item_code="D7", channel=channel.AMAZON) == 90
    assert _units(tagged, item_code="E1", channel=channel.AMAZON) == 0


def test_c_rules_on_made_up_customers(raw, extras):
    tagged = _tag(raw, extras)
    assert _units(tagged, item_code="D2", channel=channel.WEBSITE) == 40
    assert _units(tagged, item_code="D3", channel=channel.WEBSITE) == 2
    assert _units(tagged, item_code="D1", channel=channel.B2B) == 70
    assert _units(tagged, item_code="D1", channel=channel.INTERCOMPANY) == 30
    assert _units(tagged, item_code="D4", channel=channel.B2B) == 7       # Exhibition
    assert _units(tagged, item_code="D5", channel=channel.B2B) == 3       # B2C
    assert _units(tagged, item_code="E1", channel=channel.B2B) == 20      # invoice rep fallback
    assert _units(tagged, item_code="E1", channel=channel.WEBSITE) == 15
    # The territory group rides next to the channel, for E-01 (S11).
    d1 = tagged[(tagged["item_code"] == "D1") & (tagged["channel"] == channel.B2B)]
    assert d1["territory_group"].tolist() == ["Northern Europe"]


def test_d_unknown_values_are_unclear_and_explained(raw, extras):
    tagged = _tag(raw, extras)
    unclear = tagged[tagged["channel"] == channel.UNCLEAR]
    assert set(unclear["item_code"]) == {"D8", "D9", "E1"}
    assert unclear["reason"].fillna("").str.len().gt(0).all()
    assert _units(unclear, item_code="E1") == 25        # Amazon invoice rep 2, CH2 5, uncovered 18
    assert tagged.loc[tagged["channel"] != channel.UNCLEAR, "reason"].fillna("").eq("").all()


def test_d_extract_larger_than_row_never_creates_units(raw, extras):
    bigger = extras.copy()
    bigger.loc[bigger["sector"] == "INT", "units"] = "130"     # more than the 100-unit row
    tagged = _tag(raw, bigger)
    assert _units(tagged, item_code="D1") == 100
    assert _units(tagged) == pytest.approx(pd.to_numeric(raw["monthly_qty"]).sum(), abs=0.005)


def test_e_each_rule_is_one_config_edit(raw, extras, monkeypatch):
    monkeypatch.setattr(config, "WEBSITE_TERRITORY_CHANNELS", [])
    assert _units(_tag(raw, extras), item_code="D2", channel=channel.UNCLEAR) == 40
    monkeypatch.setattr(config, "B2B_TERRITORY_CHANNELS", ["B2B", "Web"])
    assert _units(_tag(raw, extras), item_code="D2", channel=channel.B2B) == 40
    monkeypatch.setattr(config, "INTERCOMPANY_SECTORS", [])
    assert _units(_tag(raw, extras), item_code="D1", channel=channel.INTERCOMPANY) == 0


def test_summary_by_year_reconciles(raw, extras):
    tagged = _tag(raw, extras)
    summary = channel.summarise(tagged)
    assert summary["units"].sum() == pytest.approx(_units(tagged))
    assert set(summary.columns) >= {"year", "channel", "units", "share_non_amazon"}
