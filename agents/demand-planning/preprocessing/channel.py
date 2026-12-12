"""
Channel tag on sales history (Step S5a, N-05: data side only).

Splits every history row into B2B, Website, Intercompany, Amazon or Unclear and
keeps the rep's territory group next to it (for E-01, Step S11). The forecast
does not read this: prepare() still sums channels away, so yhat is unchanged.

The rules and their order live in config.py (INTERCOMPANY_SECTORS,
WEBSITE_TERRITORY_CHANNELS, B2B_TERRITORY_CHANNELS, AMAZON_CHANNELS). This
module only applies them.

forecast_training_data has no customer number, so a row can mix customers. The
customer-level extract (queries.CUSTOMER_EXTRAS) supplies the intercompany units
and, for customers with no CUSTOMERS record, the invoice rep, per training row.
Those parts are taken out of the row and the remainder follows the row's rep.
An extract larger than the row is scaled down, so no units are ever created.
"""
from __future__ import annotations

import logging

import pandas as pd

import config

logger = logging.getLogger(__name__)

B2B, WEBSITE, INTERCOMPANY, AMAZON, UNCLEAR = (
    "B2B", "Website", "Intercompany", "Amazon", "Unclear")
LABELS = (B2B, WEBSITE, INTERCOMPANY, AMAZON, UNCLEAR)

#: bdm_name that forecast_training_data.sql gives a sale with no CUSTOMERS rep.
UNATTRIBUTED = "Unattributed"
KEY = ["item_code", "bdm_name", "territory", "channel", "year_month"]
OUT_COLS = ["item_code", "year_month", "bdm_name", "rep", "rep_source",
            "territory_group", "channel", "units", "reason"]


def _norm(s: pd.Series) -> pd.Series:
    """Trim and collapse inner spaces ('WEBUK  Sales' == 'WEBUK Sales')."""
    return s.fillna("").astype(str).str.split().str.join(" ")


def _keyed(df: pd.DataFrame, qty_col: str) -> pd.DataFrame:
    out = df.copy()
    for col in KEY:
        out[col] = _norm(out[col])
    out["units"] = pd.to_numeric(out[qty_col], errors="coerce").fillna(0.0)
    return out


def channel_for(territory_channel) -> str | None:
    """The one mapping from a rep's Territory.Channel to a channel label."""
    value = "" if pd.isna(territory_channel) else str(territory_channel).strip()
    if value in config.WEBSITE_TERRITORY_CHANNELS:
        return WEBSITE
    if value in config.B2B_TERRITORY_CHANNELS:
        return B2B
    return None


def tag_history(non_amazon: pd.DataFrame, amazon: pd.DataFrame,
                territory: pd.DataFrame, extras: pd.DataFrame) -> pd.DataFrame:
    """Tag history. `non_amazon` and `amazon` are scope.filter_amazon_channel's output."""
    reps = pd.DataFrame({"rep": _norm(territory["Department"]),
                         "code": _norm(territory["BDM"]),
                         "group": territory["Territory"],
                         "tchannel": territory["Channel"]}).drop_duplicates("rep")
    group_of = dict(zip(reps["rep"], reps["group"]))
    tchannel_of = dict(zip(reps["rep"], reps["tchannel"]))
    rep_of_code = dict(zip(reps["code"], reps["rep"]))

    def label(rep: str, source: str) -> tuple[str, str]:
        if rep not in tchannel_of:
            return UNCLEAR, f"{source} rep '{rep}' not in Territory"
        lab = channel_for(tchannel_of[rep])
        if lab is None:
            return UNCLEAR, f"{source} rep '{rep}' has Territory.Channel '{tchannel_of[rep]}'"
        return lab, ""

    rows = _keyed(non_amazon, "monthly_qty").groupby(KEY, as_index=False)["units"].sum()

    # Parts of a row that the customer extract can name.
    ex = _keyed(extras, "units")
    no_record = pd.to_numeric(ex["no_record"], errors="coerce").fillna(0).astype(int) == 1
    is_int = ~no_record & ex["sector"].fillna("").astype(str).str.strip().isin(
        config.INTERCOMPANY_SECTORS)
    inter = ex[is_int].groupby(KEY, as_index=False)["units"].sum()
    inter = inter.assign(rep=inter["bdm_name"], rep_source="customer",
                         channel_tag=INTERCOMPANY, reason="")
    fb = ex[no_record].copy()
    code = _norm(fb["invoice_rep_code"])
    fb["rep"] = code.map(rep_of_code).fillna(_norm(fb["invoice_rep_name"]))
    fb.loc[fb["rep"] == "", "rep"] = code
    fb = fb.groupby(KEY + ["rep"], as_index=False)["units"].sum()
    tags = [label(r, "invoice") for r in fb["rep"]]
    fb = fb.assign(rep_source="invoice", channel_tag=[t[0] for t in tags],
                   reason=[t[1] for t in tags])
    parts = pd.concat([inter, fb], ignore_index=True).merge(
        rows[KEY + ["units"]].rename(columns={"units": "row_units"}), on=KEY, how="inner")

    covered = parts.groupby(KEY, as_index=False)["units"].sum().rename(
        columns={"units": "covered"})
    rows = rows.merge(covered, on=KEY, how="left").fillna({"covered": 0.0})
    rows["scale"] = (rows["units"] / rows["covered"]).where(
        rows["covered"] > rows["units"], 1.0)
    if (rows["scale"] < 1).any():
        logger.warning("Channel tag: customer extract exceeds %s training row(s); "
                       "scaled down to the row.", f"{(rows['scale'] < 1).sum():,}")
    parts = parts.merge(rows[KEY + ["scale"]], on=KEY)
    parts["units"] = parts["units"] * parts["scale"]

    rest = rows.assign(units=rows["units"] - rows["covered"] * rows["scale"])
    rest = rest[rest["units"] > 1e-9].assign(rep=lambda d: d["bdm_name"],
                                             rep_source="customer")
    tags = [(UNCLEAR, "no rep and not in the customer extract") if r == UNATTRIBUTED
            else label(r, "customer") for r in rest["rep"]]
    rest = rest.assign(channel_tag=[t[0] for t in tags], reason=[t[1] for t in tags])

    tagged = pd.concat([parts, rest], ignore_index=True)
    tagged = tagged.drop(columns="channel").rename(columns={"channel_tag": "channel"})
    if not amazon.empty:
        amz = _keyed(amazon, "monthly_qty")
        amz = amz.assign(rep=amz["bdm_name"], rep_source="customer", reason="")
        tagged = pd.concat([tagged, amz.drop(columns="channel").assign(channel=AMAZON)],
                           ignore_index=True)
    tagged["territory_group"] = tagged["rep"].map(group_of)

    unclear = tagged[tagged["channel"] == UNCLEAR]
    if not unclear.empty:
        logger.warning("Channel tag: %s units Unclear (%s rows), by reason: %s",
                       f"{unclear['units'].sum():,.0f}", f"{len(unclear):,}",
                       unclear.groupby("reason")["units"].sum().round(0).to_dict())
    return tagged[OUT_COLS].reset_index(drop=True)


def summarise(tagged: pd.DataFrame) -> pd.DataFrame:
    """Units by calendar year and channel; share of the year's non-Amazon units."""
    year = tagged["year_month"].str[:4].replace("", "unknown")
    out = tagged.assign(year=year).groupby(["year", "channel"], as_index=False)["units"].sum()
    non_amazon = out[out["channel"] != AMAZON].groupby("year")["units"].sum()
    out["share_non_amazon"] = (out["units"] / out["year"].map(non_amazon)).where(
        out["channel"] != AMAZON)
    return out
