"""
Launches (Step S8; N-06 launch layer, X-01 NPD, X-02 cannibalisation; Q8, Q9 ASSUMED).

Launches are not forecast. Benjamin's team enters them in config.LAUNCHES_PATH:
one line per launch, item, channel, location and month. Positive units are a new
product with no baseline history; negative units are what that launch takes from
an existing item. Extra units on an existing item are a promotion (S10), not a
launch. Launch rows carry their own channel, are never allocated by share and
are never floored; the baseline is not touched.

Checks, in run order:
1. read_launches, before any data load: format, channel, location, duplicates.
   Any problem stops the run.
2. check_horizon, once the forecast window is known, before training.
3. find_issues, after the baseline: lines that look wrong are listed in
   launch_issues.csv and kept as entered (not capped, not dropped).
"""
from __future__ import annotations

import logging
import re
from pathlib import Path

import pandas as pd

import config

logger = logging.getLogger(__name__)

COLUMNS = ["launch_name", "item_code", "channel", "location", "year_month", "units", "notes"]
REQUIRED = COLUMNS[:-1]
CHANNELS = ("B2B", "Website")
KEY = ["launch_name", "item_code", "channel", "location", "year_month"]
LAYER = "launch"
MODEL = "Launch"
ISSUE_COLS = KEY + ["units", "issue"]
_MONTH = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")


def location_of(item_code: str) -> str | None:
    """The item's location by its SKU prefix (Q9 ASSUMED; rule in config.py)."""
    return config.SKU_PREFIX_LOCATIONS.get(str(item_code)[:1])


def read_launches(path: Path) -> pd.DataFrame:
    """Read and check the launches file. Called first in main(), before any data load.

    Missing file: no launches (warning). Raises ValueError listing every bad line.
    """
    path = Path(path)
    if not path.exists():
        logger.warning("Launches: %s not found, no launch rows.", path)
        return pd.DataFrame(columns=COLUMNS).astype({"units": float})
    df = pd.read_csv(path, dtype=str, keep_default_na=False)
    missing = [c for c in REQUIRED if c not in df.columns]
    if missing:
        raise ValueError(f"Launches file {path}: missing column(s) {missing}")
    df = df.reindex(columns=COLUMNS, fill_value="")
    for col in COLUMNS:
        df[col] = df[col].astype(str).str.strip()

    problems = []
    def flag(mask: pd.Series, text: str) -> None:
        if mask.any():
            problems.append(f"{text} on row(s) {[i + 2 for i in df.index[mask]]}")

    flag((df[KEY[:2]] == "").any(axis=1), "blank launch_name or item_code")
    amazon = df["channel"].str.lower() == "amazon"
    flag(amazon, "channel Amazon (Amazon has its own agent; this one takes B2B or Website)")
    flag(~amazon & ~df["channel"].isin(CHANNELS), f"unknown channel (use {' or '.join(CHANNELS)})")
    flag(~df["year_month"].str.match(_MONTH), "bad month (use YYYY-MM)")
    flag(df["location"] != df["item_code"].map(location_of),
         "location not equal to the SKU-prefix region "
         f"({', '.join(f'{p}={r}' for p, r in config.SKU_PREFIX_LOCATIONS.items())})")
    units = pd.to_numeric(df["units"], errors="coerce")
    flag(units.isna() | (units == 0), "units not a number, or zero")
    flag(df.duplicated(KEY, keep=False), "duplicate line (same launch, item, channel, "
                                         "location and month)")
    if problems:
        raise ValueError(f"Launches file {path}: " + "; ".join(problems))
    df["units"] = units.astype(float)
    logger.info("Launches: %s line(s) in %s launch(es) read from %s",
                len(df), df["launch_name"].nunique(), path)
    return df


def check_horizon(lines: pd.DataFrame, first: str, last: str) -> None:
    """Raise ValueError if a line's month is outside the forecast window."""
    outside = sorted(set(lines.loc[(lines["year_month"] < first)
                                   | (lines["year_month"] > last), "year_month"]))
    if outside:
        raise ValueError(f"Launches file: month(s) {outside} outside the forecast "
                         f"horizon {first}..{last}")


def launch_rows(lines: pd.DataFrame, family_map: pd.Series) -> pd.DataFrame:
    """One output row per line, units as entered; no interval, so bounds = units."""
    out = pd.DataFrame({
        "ds": pd.to_datetime(lines["year_month"] + "-01"),
        "item_code": lines["item_code"],
        "family": lines["item_code"].map(family_map).fillna(config.FAMILY_UNKNOWN),
        "model": MODEL,
        "yhat": lines["units"], "yhat_lower": lines["units"], "yhat_upper": lines["units"],
        "channel": lines["channel"], "location": lines["location"],
        "layer": LAYER, "launch_name": lines["launch_name"],
    })
    return out.reset_index(drop=True)


def find_issues(lines: pd.DataFrame, forecast_df: pd.DataFrame,
                by_channel: pd.DataFrame) -> pd.DataFrame:
    """Lines that do not fit the launch rule or the baseline. Listed only.

    - negative line on an item with no baseline forecast (nothing to cannibalise);
    - positive line on an item with a baseline forecast (a promotion, S10);
    - baseline + all launch lines below zero on an item, channel and month.
    """
    lines = lines.copy()
    has_baseline = lines["item_code"].isin(set(forecast_df["item_code"].astype(str)))
    lines["issue"] = ""
    lines.loc[(lines["units"] < 0) & ~has_baseline, "issue"] = (
        "negative line on an item with no baseline forecast")
    lines.loc[(lines["units"] > 0) & has_baseline, "issue"] = (
        "positive line on an item with a baseline forecast: extra units on an existing "
        "item are a promotion (S10), not a launch")

    base = by_channel.assign(year_month=pd.to_datetime(by_channel["ds"]).dt.strftime("%Y-%m"))
    cell = ["item_code", "channel", "year_month"]
    base = base.groupby(cell)["yhat"].sum().rename("baseline")
    net = lines.groupby(cell)["units"].sum().rename("launch_net")
    both = pd.concat([base, net], axis=1, join="inner")
    below = both[both["baseline"] + both["launch_net"] < -1e-9]
    hit = lines.set_index(cell).index.isin(below.index) & (lines["units"] < 0)
    for i in lines.index[hit]:
        b = below.loc[tuple(lines.loc[i, cell])]
        lines.loc[i, "issue"] = (f"baseline + launch below zero: baseline "
                                 f"{b['baseline']:.2f}, launches net {b['launch_net']:.2f}")
    issues = lines.loc[lines["issue"] != "", ISSUE_COLS].reset_index(drop=True)
    if not issues.empty:
        logger.warning("Launches: %s line(s) listed in launch_issues.csv, kept as entered.",
                       len(issues))
    return issues
