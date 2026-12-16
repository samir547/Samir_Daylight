"""
Channel tag on sales history (Step S5a, N-05: data side only).

Splits every history row into B2B, Website, Intercompany, Amazon or Unclear and
keeps the rep's territory group next to it. Step S11 (E-01) splits the EU
B2B forecast by that group. The forecast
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

import numpy as np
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


def drop_intercompany(prepared: pd.DataFrame, tagged: pd.DataFrame) -> pd.DataFrame:
    """Take intercompany units out of prepare()'s item x month history (Q15).

    A month left with nothing is dropped, as if it had no sale.
    """
    ic = tagged[tagged["channel"] == INTERCOMPANY].assign(
        ds=lambda d: pd.to_datetime(d["year_month"] + "-01", errors="coerce"))
    ic = ic.groupby(["item_code", "ds"], as_index=False)["units"].sum()
    out = prepared.merge(ic, on=["item_code", "ds"], how="left")
    out["y"] = out["y"] - out["units"].fillna(0.0)
    logger.info("Intercompany left out of training: %s units across %s item(s)",
                f"{out['units'].sum():,.0f}", out.loc[out["units"] > 0, "item_code"].nunique())
    return out[out["y"] > 1e-9][list(prepared.columns)].reset_index(drop=True)


def _months_back(train_end: str, n: int) -> str:
    return (pd.Period(train_end, freq="M") - (n - 1)).strftime("%Y-%m")


def _level_shares(hist: pd.DataFrame, parts, counted: str, item_codes,
                  family_map: pd.Series, train_end: str) -> pd.DataFrame:
    """Share of each part per item and the level it came from (Q14 rule, config.py).

    `hist` has item_code, year_month, units and a column per part holding that
    part's units (0 elsewhere). `counted` names the column that decides whether
    an item or family "sold": the 6-of-24 months rule and the last-12-months test.
    """
    hist = hist[hist["year_month"] <= train_end].copy()
    hist["item_code"] = hist["item_code"].astype(str).str.strip()
    hist["family"] = hist["item_code"].map(family_map).fillna(config.FAMILY_UNKNOWN)
    recent = hist[hist["year_month"] >= _months_back(train_end, config.WEBSITE_SHARE_MONTHS)]
    cols = list(dict.fromkeys([*parts, counted, "units"]))

    def share(frame: pd.DataFrame, by: str) -> pd.DataFrame:
        sums = frame.groupby(by)[cols].sum()
        return sums[list(parts)].div(sums["units"], axis=0)[sums[counted] > 0]

    own_share, family_share = share(recent, "item_code"), share(recent, "family")
    family_share = family_share.drop(config.FAMILY_UNKNOWN, errors="ignore")
    overall = {p: recent[p].sum() / recent["units"].sum() for p in parts}
    lookback = hist[(hist["year_month"] >= _months_back(
        train_end, config.WEBSITE_OWN_LOOKBACK_MONTHS)) & (hist[counted] > 0)]
    sold_months = lookback.groupby("item_code")["year_month"].nunique()

    out = pd.DataFrame({"item_code": sorted({str(c).strip() for c in item_codes})})
    out["family"] = out["item_code"].map(family_map).fillna(config.FAMILY_UNKNOWN)
    out["months_24"] = out["item_code"].map(sold_months).fillna(0).astype(int)
    has_own = (out["item_code"].isin(own_share.index)
               & (out["months_24"] >= config.WEBSITE_OWN_MIN_MONTHS))
    has_fam = out["family"].isin(family_share.index)
    out["share_level"] = "overall"
    out.loc[has_fam, "share_level"] = "family"
    out.loc[has_own, "share_level"] = "own"
    for p in parts:
        own = out["item_code"].map(own_share[p]).where(has_own)
        out[f"share_{p}"] = own.fillna(out["family"].map(family_share[p]).where(has_fam)
                                       ).fillna(overall[p])
    return out


def website_shares(tagged: pd.DataFrame, item_codes, family_map: pd.Series,
                   train_end: str) -> pd.DataFrame:
    """Website share per item and the level it came from (Q14; rules in config.py)."""
    hist = tagged[tagged["channel"].isin([B2B, WEBSITE])].copy()
    hist[WEBSITE] = hist["units"].where(hist["channel"] == WEBSITE, 0.0)
    out = _level_shares(hist, [WEBSITE], WEBSITE, item_codes, family_map, train_end)
    out = out.rename(columns={"months_24": "website_months_24",
                              f"share_{WEBSITE}": "website_share"})
    return out[["item_code", "family", "website_months_24", "share_level", "website_share"]]


# ── EU B2B Southern/Northern split (Step S11, E-01; Q11, Q12, Q19 ASSUMED) ──────

SOUTHERN, NORTHERN, OTHER = "Southern", "Northern", "Other"
GROUPS = (SOUTHERN, NORTHERN, OTHER)
GROUP_SHARE_COLS = [f"share_{g}" for g in GROUPS]


def channel_group_of(territory_group) -> str:
    """The one mapping from a rep's Territory group to Southern, Northern or Other."""
    value = "" if pd.isna(territory_group) else str(territory_group).strip()
    return config.CHANNEL_GROUP_OF_TERRITORY.get(value, OTHER)


def _is_group_item(codes: pd.Series) -> pd.Series:
    return codes.astype(str).str.strip().str.startswith(config.CHANNEL_GROUP_ITEM_PREFIXES)


def group_shares(tagged: pd.DataFrame, item_codes, family_map: pd.Series,
                 train_end: str) -> pd.DataFrame:
    """Southern, Northern and Other share of each EU item's B2B units (Q19)."""
    hist = tagged[(tagged["channel"] == B2B) & _is_group_item(tagged["item_code"])].copy()
    group = hist["territory_group"].map(channel_group_of)
    for g in GROUPS:
        hist[g] = hist["units"].where(group == g, 0.0)
    items = [c for c in item_codes if str(c).strip().startswith(
        config.CHANNEL_GROUP_ITEM_PREFIXES)]
    out = _level_shares(hist, GROUPS, "units", items, family_map, train_end)
    blank = out[GROUP_SHARE_COLS].isna().any(axis=1)
    if blank.any():          # no EU B2B sales at all in the last 12 months
        logger.warning("EU group split: no EU B2B history for %s item(s); all sent to Other.",
                       int(blank.sum()))
        out.loc[blank, GROUP_SHARE_COLS] = [0.0, 0.0, 1.0]
        out.loc[blank, "share_level"] = "none"
    return out.rename(columns={"months_24": "eu_b2b_months_24"})


def split_by_group(by_channel: pd.DataFrame, shares: pd.DataFrame) -> pd.DataFrame:
    """Each EU B2B row becomes a Southern, a Northern and an Other row that add up to it.

    Every other row keeps channel_group NULL ("not split"). For yhat and both
    bounds, the two smaller groups are the value x share rounded down to the cent
    and the largest group takes the rest, so no group goes negative and the
    three add up to the row. Bounds are scaled by the same share (approximate).
    """
    out = by_channel.assign(channel_group=None)
    eu = (out["channel"] == B2B) & _is_group_item(out["item_code"])
    base = out[eu].drop(columns="channel_group").merge(
        shares[["item_code", *GROUP_SHARE_COLS]], on="item_code", how="left")
    if base[GROUP_SHARE_COLS].isna().to_numpy().any():
        missing = base.loc[base[GROUP_SHARE_COLS].isna().any(axis=1), "item_code"]
        raise ValueError(f"EU group split: no group share for {sorted(missing.unique())}")
    share = base[GROUP_SHARE_COLS].to_numpy()
    largest = share.argmax(axis=1)
    rows = np.arange(len(base))
    pieces = {g: base.drop(columns=GROUP_SHARE_COLS).assign(channel_group=g) for g in GROUPS}
    for col in ("yhat", "yhat_lower", "yhat_upper"):
        value = base[col].to_numpy(dtype=float)
        parts = np.trunc(value[:, None] * share * 100) / 100
        parts[rows, largest] = 0.0
        parts[rows, largest] = np.round(value - parts.sum(axis=1), 2)
        for i, g in enumerate(GROUPS):
            pieces[g][col] = parts[:, i]
    return pd.concat([out[~eu], *pieces.values()], ignore_index=True)


def group_issues(tagged: pd.DataFrame) -> pd.DataFrame:
    """EU units whose group is not known: an unknown Territory group (sent to Other)
    or Unclear rows (no channel, so in no group). Warns about unknown groups."""
    eu = tagged[_is_group_item(tagged["item_code"])]
    tg = eu["territory_group"].fillna("").astype(str).str.strip()
    known = set(config.CHANNEL_GROUP_OF_TERRITORY) | set(
        config.CHANNEL_GROUP_KNOWN_OTHER_TERRITORIES)
    unknown = (eu["channel"] == B2B) & ~tg.isin(known)
    issues = eu[unknown | (eu["channel"] == UNCLEAR)].assign(
        issue=lambda d: (d["channel"] == B2B).map(
            {True: "unknown Territory group: sent to Other", False: "Unclear channel: no group"}))
    cols = ["issue", "channel", "territory_group", "rep", "rep_source", "reason"]
    out = issues.groupby(cols, dropna=False, as_index=False).agg(
        units=("units", "sum"), items=("item_code", "nunique"),
        first_month=("year_month", "min"), last_month=("year_month", "max"))
    bad = out[out["channel"] == B2B]
    if not bad.empty:
        logger.warning("EU group split: %s EU B2B units have a Territory group that is neither "
                       "Southern/Northern nor a known Other group; sent to Other: %s",
                       f"{bad['units'].sum():,.0f}",
                       bad.groupby("territory_group", dropna=False)["units"].sum().to_dict())
    return out


def split_by_channel(forecast_df: pd.DataFrame, shares: pd.DataFrame) -> pd.DataFrame:
    """One B2B and one Website row per forecast row; together they equal the row.

    Website = round(value x share, 2), B2B = the rest, for yhat and both bounds.
    The bounds are scaled by the same share, so they are approximate per channel.
    """
    base = forecast_df.drop(columns=["channel", "location"], errors="ignore").merge(
        shares[["item_code", "website_share", "share_level"]], on="item_code", how="left")
    if base["website_share"].isna().any():
        raise ValueError("Channel split: no Website share for "
                         f"{sorted(base.loc[base['website_share'].isna(), 'item_code'].unique())}")
    web, b2b = base.assign(channel=WEBSITE), base.assign(channel=B2B)
    for col in ("yhat", "yhat_lower", "yhat_upper"):
        web[col] = (base[col] * base["website_share"]).round(2)
        b2b[col] = (base[col] - web[col]).round(2)
    return pd.concat([b2b, web], ignore_index=True).assign(location=None)


def summarise(tagged: pd.DataFrame) -> pd.DataFrame:
    """Units by calendar year and channel; share of the year's non-Amazon units."""
    year = tagged["year_month"].str[:4].replace("", "unknown")
    out = tagged.assign(year=year).groupby(["year", "channel"], as_index=False)["units"].sum()
    non_amazon = out[out["channel"] != AMAZON].groupby("year")["units"].sum()
    out["share_non_amazon"] = (out["units"] / out["year"].map(non_amazon)).where(
        out["channel"] != AMAZON)
    return out
