"""
Promotions (Step S10; N-06 promotion/push layer; Q4, Q9, Q18 ASSUMED).

Promotions are not forecast. Benjamin's team enters them in config.PROMOTIONS_PATH:
one line per item, channel, location and month (two promotions in one month are
added together by whoever fills in the file). Units are EXTRA on top of the
baseline (positive = push, negative = dip or pull-forward); the baseline still
holds past promotions and the Oct-Dec peak (Q18), so only the part beyond the
usual should be entered. Rows are layer 'promotion', model 'Promotion', no
launch_name; the baseline is not touched and nothing is capped.

Checks, in run order (the reader, horizon check and row builder are S8's):
1. read_promotions, before any data load. Any problem stops the run.
2. check_horizon, once the forecast window is known, before training.
3. find_issues, after the baseline: listed in promotion_issues.csv, kept as entered.
"""
from __future__ import annotations

import logging
from pathlib import Path

import pandas as pd

from preprocessing import launches

logger = logging.getLogger(__name__)

COLUMNS = ["item_code", "channel", "location", "year_month", "units", "notes"]
KEY = ["item_code", "channel", "location", "year_month"]
LAYER = "promotion"
MODEL = "Promotion"
LABEL = "Promotions file"
ISSUE_COLS = KEY + ["units", "issue"]


def read_promotions(path: Path) -> pd.DataFrame:
    """Read and check the promotions file. Raises ValueError listing every bad line."""
    return launches.read_lines(path, COLUMNS, KEY, LABEL)


def check_horizon(lines: pd.DataFrame, first: str, last: str) -> None:
    """Raise ValueError if a line's month is outside the forecast window."""
    launches.check_horizon(lines, first, last, LABEL)


def promotion_rows(lines: pd.DataFrame, family_map: pd.Series) -> pd.DataFrame:
    """One output row per line, units as entered; bounds = units."""
    return launches.layer_rows(lines, family_map, LAYER, MODEL)


def find_issues(lines: pd.DataFrame, by_channel: pd.DataFrame,
                launch_lines: pd.DataFrame) -> pd.DataFrame:
    """Lines that do not fit the baseline. Listed only.

    - an item and channel with no baseline forecast;
    - a negative line where baseline + launch lines + promotion lines is below
      zero on its item, channel and month.
    """
    lines = lines.copy()
    based = set(zip(by_channel["item_code"].astype(str), by_channel["channel"].astype(str)))
    lines["issue"] = ""
    no_base = [(i, c) not in based for i, c in zip(lines["item_code"], lines["channel"])]
    lines.loc[no_base, "issue"] = "no baseline forecast for this item and channel"

    below = launches.below_zero(by_channel, {"promotion": lines, "launch_net": launch_lines})
    cell = launches.CELL
    hit = lines.set_index(cell).index.isin(below.index) & (lines["units"] < 0)
    for i in lines.index[hit]:
        b = below.loc[tuple(lines.loc[i, cell])]
        lines.loc[i, "issue"] = (f"baseline + launch + promotion below zero: baseline "
                                 f"{b['baseline']:.2f}, launches net {b['launch_net']:.2f}, "
                                 f"promotion {b['promotion']:.2f}")
    issues = lines.loc[lines["issue"] != "", ISSUE_COLS].reset_index(drop=True)
    if not issues.empty:
        logger.warning("Promotions: %s line(s) listed in promotion_issues.csv, kept as entered.",
                       len(issues))
    return issues
