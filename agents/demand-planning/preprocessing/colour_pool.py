"""
Colour-variant groups (Step S6, N-04; Q5 ASSUMED: groups come from one mapping file).

Benjamin: different products are never forecast as a family, except colour
variants. Items listed as colours of one product in config.COLOUR_GROUPS_PATH are
fitted once on their summed history and the forecast is split back to them.
Nothing that is not in the file is grouped.

A valid group is added to the successor-family structure as one more family
(key = group_id, members = every listed code, current codes = the active ones),
so pooling, classification, routing, scope and the split run unchanged.
Successor pooling is untouched: a group that overlaps a successor family is
listed and not pooled.

Split rule: each active member's average monthly units over the 12 months to
TRAIN_END, counted from its first sale if that is later (a new colour is not
diluted by months before it existed). No sale in the window gives 0. The same
ratio is used for scored and forward rows, so the split never sees the test window.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, replace
from pathlib import Path

import pandas as pd

from preprocessing.family_pool import SuccessorFamilies

logger = logging.getLogger(__name__)

COLUMNS = ["group_id", "item_code", "colour", "basis", "confidence"]
SHARE_MONTHS = 12
METHOD_SHARE = "colour_share"
METHOD_EQUAL = "colour_equal"     # no member sold in the window
RATIO_COLS = ["family_key", "item_code", "test_ratio", "test_split_method",
              "forward_ratio", "forward_split_method", "ratio_delta", "split_ratio"]
DETAIL_COLS = ["first_sale", "months_of_history", "months_in_window", "units_12m",
               "monthly_rate"]
ISSUE_COLS = ["group_id", "item_code", "issue"]


@dataclass(frozen=True)
class ColourGroups:
    families: SuccessorFamilies     # successor families plus the valid colour groups
    keys: frozenset[str]            # group_ids that were added
    issues: pd.DataFrame            # group_id, item_code, issue: everything not applied


def read_groups(path: Path) -> pd.DataFrame:
    """Read and check the mapping file. Called first in main(), before any data load.

    Missing file: no groups (warning). Raises ValueError on a missing column, a
    blank group_id or item_code, or an item code listed more than once.
    """
    path = Path(path)
    if not path.exists():
        logger.warning("Colour groups: %s not found, no colour groups applied.", path)
        return pd.DataFrame(columns=COLUMNS)
    df = pd.read_csv(path, dtype=str, keep_default_na=False)
    missing = [c for c in ("group_id", "item_code") if c not in df.columns]
    if missing:
        raise ValueError(f"Colour groups file {path}: missing column(s) {missing}")
    df = df.reindex(columns=COLUMNS, fill_value="")
    for col in COLUMNS:
        df[col] = df[col].astype(str).str.strip()
    blank = df[(df["group_id"] == "") | (df["item_code"] == "")]
    if not blank.empty:
        raise ValueError(f"Colour groups file {path}: blank group_id or item_code on "
                         f"row(s) {[i + 2 for i in blank.index]}")
    dup = df[df["item_code"].duplicated(keep=False)]
    if not dup.empty:
        listed = dup.groupby("item_code")["group_id"].apply(list).to_dict()
        raise ValueError(f"Colour groups file {path}: item code(s) listed more than once "
                         f"(an item may be in one group only): {listed}")
    logger.info("Colour groups: %s item(s) in %s group(s) read from %s",
                len(df), df["group_id"].nunique(), path)
    return df


def add_groups(families: SuccessorFamilies, groups: pd.DataFrame,
               active_products: pd.DataFrame, known_codes: set[str],
               channel_mismatch: set[str]) -> ColourGroups:
    """Add every valid group to `families`; list the rest in `issues`.

    Raises ValueError if a group_id equals a known item code (it would collide with
    that item in the fit). Listed and not pooled: a group with no active member,
    fewer than two members, or any member in a successor family. Listed and kept
    out of the group: unknown item codes. Listed, history pooled, no forecast rows:
    inactive or channel-mismatch members.
    """
    if groups.empty:
        return ColourGroups(families, frozenset(), pd.DataFrame(columns=ISSUE_COLS))
    clash = sorted(set(groups["group_id"]) & set(known_codes))
    if clash:
        raise ValueError(f"Colour groups: group_id equals an item code: {clash}")

    active = set(active_products["item_code"].astype(str).str.strip())
    key_by_item = dict(families.family_key_by_item)
    members_by, current_by = dict(families.members_by_family), dict(families.current_codes_by_family)
    changeover_by = dict(families.changeover_by_family)
    issues: list[dict] = []
    added: set[str] = set()

    def note(gid, code, text):
        issues.append({"group_id": gid, "item_code": code, "issue": text})

    for gid, grp in groups.groupby("group_id", sort=True):
        members = []
        for code in grp["item_code"]:
            if code in known_codes:
                members.append(code)
            else:
                note(gid, code, "unknown item code: not in history, active list or master; left out")
        succ = {families.family_key_by_item[c] for c in members if c in families.family_key_by_item}
        current = [c for c in members if c in active and c not in channel_mismatch]
        if succ and set(members) <= set(families.family_key_by_item) and len(succ) == 1:
            note(gid, "", f"already one successor family {succ.pop()}; group not applied")
        elif succ:
            note(gid, "", f"member(s) in successor family {', '.join(sorted(succ))}; "
                          "group not applied")
        elif len(members) < 2:
            note(gid, "", "group of one; not applied")
        elif not current:
            note(gid, "", "no active member; not applied")
        else:
            for code in sorted(set(members) - set(current)):
                note(gid, code, "not active or channel-mismatch: history pooled, no forecast rows")
            members_by[gid] = tuple(sorted(members))
            current_by[gid] = tuple(sorted(current))
            changeover_by[gid] = pd.NaT
            key_by_item.update({c: gid for c in members})
            added.add(gid)

    out = pd.DataFrame(issues, columns=ISSUE_COLS)
    for row in out.itertuples():
        logger.warning("Colour group %s %s: %s", row.group_id, row.item_code, row.issue)
    logger.info("Colour groups: %s applied (%s items), %s issue(s) listed",
                len(added), sum(len(members_by[k]) for k in added), len(out))
    fams = replace(families, family_key_by_item=key_by_item, members_by_family=members_by,
                   current_codes_by_family=current_by, changeover_by_family=changeover_by)
    return ColourGroups(fams, frozenset(added), out)


def share_ratios(groups: ColourGroups, eligible: frozenset[str],
                 item_actuals: pd.DataFrame, train_end: str) -> pd.DataFrame:
    """One row per (group, active member): the split ratio and how it was derived.

    Carries family_pool.compute_split_ratios' columns, so family_pool.split_forecast
    and split_metrics take it as is, plus first_sale, months_of_history,
    months_in_window, units_12m and monthly_rate for review.
    """
    keys = sorted(groups.keys & eligible)
    if not keys:
        return pd.DataFrame(columns=RATIO_COLS + DETAIL_COLS)
    end = pd.Period(train_end, freq="M")
    start = end - (SHARE_MONTHS - 1)
    act = item_actuals[["item_code", "ds", "y"]].copy()
    act["item_code"] = act["item_code"].astype(str).str.strip()
    act["month"] = pd.to_datetime(act["ds"]).dt.to_period("M")
    act = act[(act["month"] <= end) & (act["y"] > 0)]
    first = act.groupby("item_code")["month"].min()
    recent = act[act["month"] >= start].groupby("item_code")["y"].sum()

    rows = []
    for key in keys:
        part = []
        for code in groups.families.current_codes_by_family[key]:
            f = first.get(code)
            hist = (end - f).n + 1 if f is not None else 0
            in_win = min(SHARE_MONTHS, hist)
            units = float(recent.get(code, 0.0))
            part.append({"family_key": key, "item_code": code,
                         "first_sale": f.strftime("%Y-%m") if f is not None else "",
                         "months_of_history": hist, "months_in_window": in_win,
                         "units_12m": units, "monthly_rate": units / in_win if units else 0.0})
        total = sum(p["monthly_rate"] for p in part)
        method = METHOD_SHARE if total > 0 else METHOD_EQUAL
        if total <= 0:
            logger.warning("Colour group %s: no member sold in the 12 months to %s; equal split",
                           key, train_end)
        for p in part:
            p["split_ratio"] = p["monthly_rate"] / total if total > 0 else 1.0 / len(part)
            rows.append(p | {"test_ratio": p["split_ratio"], "forward_ratio": p["split_ratio"],
                             "test_split_method": method, "forward_split_method": method,
                             "ratio_delta": 0.0})
    return pd.DataFrame(rows)[RATIO_COLS + DETAIL_COLS]
