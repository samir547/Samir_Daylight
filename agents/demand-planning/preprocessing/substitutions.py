"""
Substitutions (Step S9, X-03; Q8 and Q17 ASSUMED).

Benjamin's team declares "new SKU X takes over old SKU Y" in config.SUBSTITUTIONS_PATH:
old_item_code, new_item_code, takeover_month, old_last_month (blank = unknown), notes.
One line per old-to-new link; a chain is several lines.

File lines ADD pairs to dbo.product_successor_map and never remove one. A file pair
is pooled even if the DB marks it 'Old code still selling'. The new code inherits
all of the old code's history (one pooled family series, family_pool.py). Each code
in a file family is live from its takeover_month (codes that are only old: from the
start) to its old_last_month (blank: to the end). Outside those months it gets 0 and
the live codes share the family forecast, so the family total is unchanged.
Q17: shares come from family_pool's existing rule, counted from the takeover_month:
equal until every live code has 3 own sales months, then by recent sales.

The takeover_month sets only the split's start. The DB estimated_changeover still
decides the Prophet changepoint segment, so Prophet is untouched.

Checks, in run order:
1. read_substitutions, before any data load: any problem stops the run (exit 2).
2. check_against_map, after the DB map is loaded, before training: same.
3. merge_with_map and find_issues: listed in substitution_issues.csv, not blocked.
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass, replace
from pathlib import Path

import pandas as pd

import config
from preprocessing.family_pool import EXCLUDED_OLD_ITEM_CODES, SuccessorFamilies
from preprocessing.launches import location_of

logger = logging.getLogger(__name__)

COLUMNS = ["old_item_code", "new_item_code", "takeover_month", "old_last_month", "notes"]
REQUIRED = COLUMNS[:3]
FILE_STATUS = "File substitution"
ISSUE_COLS = ["old_item_code", "new_item_code", "issue"]
LIVE_COLS = ["item_code", "live_from", "live_to"]
_MONTH = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")


@dataclass(frozen=True)
class Substitutions:
    families: SuccessorFamilies          # live old codes of file families added as current
    live: pd.DataFrame                   # item_code, live_from, live_to (NaT = open)
    split_start: dict                    # family_key -> first takeover month in the file
    codes: frozenset                     # codes that get forecast rows because of the file


def _cycle(edges) -> list[str] | None:
    """One directed cycle in old -> new edges, or None."""
    graph: dict[str, list[str]] = {}
    for a, b in edges:
        graph.setdefault(a, []).append(b)
    state: dict[str, int] = {}

    def visit(node, path):
        state[node] = 1
        for nxt in graph.get(node, ()):
            if state.get(nxt) == 1:
                return path[path.index(nxt):] + [nxt]
            if nxt not in state and (found := visit(nxt, path + [nxt])):
                return found
        state[node] = 2
        return None

    for node in sorted(graph):
        if node not in state and (found := visit(node, [node])):
            return found
    return None


def read_substitutions(path: Path) -> pd.DataFrame:
    """Read and check the file. Called first in main(), before any data load.

    Missing file: no substitutions (warning). Raises ValueError listing every problem.
    """
    path = Path(path)
    if not path.exists():
        logger.warning("Substitutions: %s not found, no substitutions applied.", path)
        return pd.DataFrame(columns=COLUMNS)
    df = pd.read_csv(path, dtype=str, keep_default_na=False)
    missing = [c for c in REQUIRED if c not in df.columns]
    if missing:
        raise ValueError(f"Substitutions file {path}: missing column(s) {missing}")
    df = df.reindex(columns=COLUMNS, fill_value="")
    for col in COLUMNS:
        df[col] = df[col].astype(str).str.strip()

    problems = []
    def flag(mask: pd.Series, text: str) -> None:
        if mask.any():
            problems.append(f"{text} on row(s) {[i + 2 for i in df.index[mask]]}")

    old, new = df["old_item_code"], df["new_item_code"]
    flag((old == "") | (new == ""), "blank old_item_code or new_item_code")
    flag(old == new, "same code on both sides")
    flag(df.duplicated(["old_item_code", "new_item_code"], keep=False),
         "old-to-new pair listed more than once")
    flag(~df["takeover_month"].str.match(_MONTH), "bad month in takeover_month (use YYYY-MM)")
    last = df["old_last_month"]
    bad_last = (last != "") & ~last.str.match(_MONTH)
    flag(bad_last, "bad month in old_last_month (use YYYY-MM, or leave blank)")
    flag((last != "") & ~bad_last & (df["takeover_month"] > last),
         "takeover_month after old_last_month")
    flag(old.map(location_of).isna() | (old.map(location_of) != new.map(location_of)),
         "old and new code in different SKU-prefix regions (Q9; same rule as the "
         "unconfirmed D35040 case)")
    excluded = old.isin(EXCLUDED_OLD_ITEM_CODES) | new.isin(EXCLUDED_OLD_ITEM_CODES)
    flag(excluded, f"family {sorted(EXCLUDED_OLD_ITEM_CODES)} is excluded from pooling by "
                   "decision (unconfirmed EU code in a UK correction)")
    loop = _cycle(zip(old, new))
    if loop:
        problems.append(f"cycle {' -> '.join(loop)}")
    if problems:
        raise ValueError(f"Substitutions file {path}: " + "; ".join(problems))
    logger.info("Substitutions: %s line(s) read from %s", len(df), path)
    return df


def check_against_map(lines: pd.DataFrame, successor_map: pd.DataFrame) -> None:
    """Raise ValueError for a line in the excluded D35040 family or a cycle with DB pairs."""
    if lines.empty:
        return
    db = successor_map[["old_item_code", "new_item_code"]].astype(str).apply(
        lambda s: s.str.strip())
    fam = set(db.loc[db["old_item_code"].isin(EXCLUDED_OLD_ITEM_CODES), "new_item_code"])
    hit = lines[lines["old_item_code"].isin(fam) | lines["new_item_code"].isin(fam)]
    problems = []
    if not hit.empty:
        problems.append(f"line(s) touch {sorted(fam & set(hit['old_item_code']) | fam & set(hit['new_item_code']))}, "
                        f"in family {sorted(EXCLUDED_OLD_ITEM_CODES)}, excluded from pooling "
                        "by decision (unconfirmed EU code in a UK correction)")
    loop = _cycle(list(zip(db["old_item_code"], db["new_item_code"]))
                  + list(zip(lines["old_item_code"], lines["new_item_code"])))
    if loop:
        problems.append(f"cycle with the DB successor map {' -> '.join(loop)}")
    if problems:
        raise ValueError("Substitutions file: " + "; ".join(problems))


def merge_with_map(successor_map: pd.DataFrame, lines: pd.DataFrame):
    """The DB map plus the file pairs. Returns (merged map, issues).

    A pair in both keeps its DB row and DB estimated_changeover (the Prophet segment);
    its status becomes FILE_STATUS so it is pooled, and the date difference is listed.
    """
    if lines.empty:
        return successor_map, pd.DataFrame(columns=ISSUE_COLS)
    merged = successor_map.copy()
    key = (merged["old_item_code"].astype(str).str.strip() + "|"
           + merged["new_item_code"].astype(str).str.strip())
    issues, extra = [], []
    for row in lines.itertuples():
        hit = key == f"{row.old_item_code}|{row.new_item_code}"
        if hit.any():
            db = merged.loc[hit].iloc[0]
            when = pd.to_datetime(db.get("estimated_changeover"), errors="coerce")
            db_month = when.strftime("%Y-%m") if pd.notna(when) else "blank"
            issues.append({"old_item_code": row.old_item_code, "new_item_code": row.new_item_code,
                           "issue": f"also in DB map (status '{db.get('status')}', "
                                    f"estimated_changeover {db_month}); file dates used: "
                                    f"takeover_month {row.takeover_month}, old_last_month "
                                    f"{row.old_last_month or 'blank'}"})
            merged.loc[hit, "status"] = FILE_STATUS
        else:
            extra.append({"old_item_code": row.old_item_code, "new_item_code": row.new_item_code,
                          "source": "substitutions file", "status": FILE_STATUS})
    if extra:
        merged = pd.concat([merged, pd.DataFrame(extra)], ignore_index=True)
    logger.info("Substitutions: %s pair(s) added to the DB map, %s already in it",
                len(extra), len(issues))
    return merged, pd.DataFrame(issues, columns=ISSUE_COLS)


def apply(families: SuccessorFamilies, lines: pd.DataFrame, forecast_start: str) -> Substitutions:
    """Live months per file code; old codes still live at forecast_start become current."""
    if lines.empty:
        return Substitutions(families, pd.DataFrame(columns=LIVE_COLS), {}, frozenset())
    month = lambda s: pd.Timestamp(s + "-01") if s else pd.NaT  # noqa: E731
    start = month(forecast_start)
    live_from = lines.groupby("new_item_code")["takeover_month"].min()
    as_old = lines.groupby("old_item_code")["old_last_month"]
    live_to = as_old.apply(lambda s: "" if (s == "").any() else s.max())

    rows = []
    for code in sorted(set(live_from.index) | set(live_to.index)):
        rows.append({"item_code": code, "live_from": month(live_from.get(code, "")),
                     "live_to": month(live_to.get(code, ""))})
    live = pd.DataFrame(rows, columns=LIVE_COLS)
    still = set(live.loc[live["item_code"].isin(live_to.index)
                         & (live["live_to"].isna() | (live["live_to"] >= start)), "item_code"])

    current, split_start, codes = dict(families.current_codes_by_family), {}, set()
    for code in sorted(set(lines["new_item_code"]) | still):
        key = families.family_key(code)
        if key not in current:
            continue
        if code in still:
            current[key] = tuple(sorted(set(current[key]) | {code}))
        if code in current[key]:
            codes.add(code)
        split_start[key] = month(lines.loc[lines["new_item_code"].isin(
            families.members_by_family[key]), "takeover_month"].min())
    codes = frozenset(codes)
    live = live[live["item_code"].isin(codes)].reset_index(drop=True)
    logger.info("Substitutions: %s famil(ies), %s code(s) with live months, %s old code(s) "
                "still live", len(split_start), len(live), len(still & codes))
    return Substitutions(replace(families, current_codes_by_family=current), live,
                         split_start, codes)


def active_with(active_products: pd.DataFrame, sub: Substitutions) -> pd.DataFrame:
    """The allow-list plus the file's live codes (a planned code is not on it yet)."""
    if not sub.codes:
        return active_products
    return pd.concat([active_products, pd.DataFrame({"item_code": sorted(sub.codes)})],
                     ignore_index=True).drop_duplicates(subset=["item_code"], keep="first")


def find_issues(lines: pd.DataFrame, sold_codes: set, launch_lines: pd.DataFrame) -> pd.DataFrame:
    """Listed only: an old code with no sales; a code also in the launches file."""
    issues = []
    launched = set(launch_lines["item_code"].astype(str))
    for row in lines.itertuples():
        if row.old_item_code not in sold_codes:
            issues.append({"old_item_code": row.old_item_code, "new_item_code": row.new_item_code,
                           "issue": "old code has no sales at all: nothing to inherit"})
        for code in sorted({row.old_item_code, row.new_item_code} & launched):
            issues.append({"old_item_code": row.old_item_code, "new_item_code": row.new_item_code,
                           "issue": f"{code} is also in the launches file"})
    out = pd.DataFrame(issues, columns=ISSUE_COLS)
    if not out.empty:
        logger.warning("Substitutions: %s line(s) listed in substitution_issues.csv", len(out))
    return out
