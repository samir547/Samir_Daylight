"""Acceptance tests for Step S9 (X-03): substitutions, overlap and chains.

Benjamin's team declares "new SKU X takes over old SKU Y" in a CSV (Q8, ASSUMED):
old_item_code, new_item_code, takeover_month, old_last_month, notes. File lines add
pairs to the DB successor map and never remove one. The new code inherits all of the
old code's history (one pooled family series). From takeover_month the new code gets
a share; the old code keeps one until old_last_month (blank = keeps it), then 0.
Until a code has 3 own sales months the family is shared equally between live
members (Q17, ASSUMED), then by recent sales. The family total is never changed.
"""
from pathlib import Path

import pandas as pd
import pytest

import config
from preprocessing import family_pool, substitutions

HEADER = "old_item_code,new_item_code,takeover_month,old_last_month,notes\n"
START, END = "2026-12", "2027-05"
MONTHS = pd.period_range(START, END, freq="M").strftime("%Y-%m").tolist()


def write(tmp_path: Path, body: str) -> Path:
    path = tmp_path / "substitutions.csv"
    path.write_text(HEADER + body, encoding="utf-8")
    return path


def lines_of(tmp_path, body):
    return substitutions.read_substitutions(write(tmp_path, body))


def series(item, first, last, y):
    return [{"item_code": item, "ds": pd.Timestamp(m + "-01"), "y": float(y)}
            for m in pd.period_range(first, last, freq="M").strftime("%Y-%m")]


def db_map(rows=()):
    cols = ["map_id", "review_id", "old_item_code", "new_item_code", "source",
            "confidence", "status", "estimated_changeover"]
    return pd.DataFrame([dict(zip(cols, r)) for r in rows], columns=cols)


def family_forecast(key, yhat=100.0):
    """A pooled family's forward forecast: the family_key rides in item_code."""
    return pd.DataFrame({"ds": pd.to_datetime([m + "-01" for m in MONTHS]),
                         "item_code": key, "yhat": yhat,
                         "yhat_lower": yhat / 2, "yhat_upper": yhat * 2})


def run_split(lines, prepared, successor=None, active=("D1",), key=None):
    """Merge, resolve, apply, pool and split, as main.py does. Returns (split, pooled, sub)."""
    merged, _ = substitutions.merge_with_map(db_map() if successor is None else successor, lines)
    families = family_pool.build_successor_families(merged)
    sub = substitutions.apply(families, lines, START)
    act = substitutions.active_with(pd.DataFrame({"item_code": list(active)}), sub)
    pooled = family_pool.pool_for_training(prepared, sub.families, act,
                                           pd.DataFrame(columns=["item_code"]))
    ratios = family_pool.compute_split_ratios(sub.families, pooled.eligible, prepared,
                                              split_start=sub.split_start)
    key = key or sorted(pooled.eligible)[0]
    out = family_pool.split_forecast(family_forecast(key), sub.families, ratios,
                                     basis=family_pool.BASIS_FORWARD, live=sub.live)
    return out, pooled, sub


def by_month(out):
    out = out.assign(m=out["ds"].dt.strftime("%Y-%m"))
    return out.pivot(index="m", columns="item_code", values="yhat").fillna(0.0)


@pytest.fixture(autouse=True)
def train_end():
    saved = config.TRAIN_END
    config.TRAIN_END = "2026-11"
    yield
    config.TRAIN_END = saved


# (a), (i) Empty or missing file: nothing changes, no new columns.
def test_empty_and_missing_file_change_nothing(tmp_path):
    assert substitutions.read_substitutions(tmp_path / "absent.csv").empty
    lines = lines_of(tmp_path, "")
    assert lines.empty
    assert substitutions.read_substitutions(config.SUBSTITUTIONS_PATH).empty

    successor = db_map([(1, 1, "D1", "D2", "algorithmic", "High", "Old code retired", "2026-01-01"),
                        (2, 2, "D3", "D4", "algorithmic", "High", "Old code still selling", "")])
    merged, issues = substitutions.merge_with_map(successor, lines)
    pd.testing.assert_frame_equal(merged, successor)
    assert issues.empty

    families = family_pool.build_successor_families(successor)
    sub = substitutions.apply(families, lines, START)
    assert sub.families == families and sub.live.empty and not sub.split_start

    prepared = pd.DataFrame(series("D1", "2023-01", "2025-12", 10) + series("D2", "2026-01", "2026-11", 10))
    ratios = family_pool.compute_split_ratios(families, frozenset({"D1"}), prepared)
    ratios_sub = family_pool.compute_split_ratios(families, frozenset({"D1"}), prepared,
                                                  split_start=sub.split_start)
    pd.testing.assert_frame_equal(ratios, ratios_sub)
    plain = family_pool.split_forecast(family_forecast("D1"), families, ratios)
    with_live = family_pool.split_forecast(family_forecast("D1"), families, ratios, live=sub.live)
    pd.testing.assert_frame_equal(plain, with_live)
    assert list(with_live.columns) == list(plain.columns)


# (b) A made-up new code with no sales takes over an old code.
def test_new_code_with_no_sales_inherits_history(tmp_path):
    lines = lines_of(tmp_path, "D1,D9,2027-02,,made-up new code\n")
    prepared = pd.DataFrame(series("D1", "2023-01", "2026-11", 40))
    out, pooled, _ = run_split(lines, prepared, active=("D1",))

    # History pooled: the family series is the old code's whole past.
    fam = pooled.data[pooled.data["item_code"] == "D1"]
    assert len(fam) == 47 and fam["y"].sum() == pytest.approx(40 * 47)
    assert "D1" in pooled.eligible

    t = by_month(out)
    for m in ("2026-12", "2027-01"):          # before takeover: old carries all
        assert t.loc[m, "D9"] == 0 and t.loc[m, "D1"] == pytest.approx(100.0)
    for m in ("2027-02", "2027-03", "2027-04", "2027-05"):
        assert t.loc[m, "D9"] > 0             # forecast from takeover_month
        assert t.loc[m, "D9"] == pytest.approx(50.0)   # Q17: equal between live members
    assert t.sum(axis=1).tolist() == pytest.approx([100.0] * len(MONTHS))
    assert out.loc[(out["item_code"] == "D9") & (out["yhat"] == 0), "split_method"].eq(
        family_pool.SPLIT_NOT_LIVE).all()


# (c) Overlap, then the old code ends.
def test_overlap_then_old_code_ends(tmp_path):
    lines = lines_of(tmp_path, "D1,D9,2027-02,2027-03,\n")
    prepared = pd.DataFrame(series("D1", "2023-01", "2026-11", 40))
    out, _, _ = run_split(lines, prepared)
    t = by_month(out)
    for m in ("2026-12", "2027-01"):          # before takeover: old carries all
        assert t.loc[m, "D9"] == 0 and t.loc[m, "D1"] == pytest.approx(100.0)
    for m in ("2027-02", "2027-03"):          # overlap: both have a forecast
        assert t.loc[m, "D1"] > 0 and t.loc[m, "D9"] > 0
    for m in ("2027-04", "2027-05"):          # after old_last_month
        assert t.loc[m, "D1"] == 0 and t.loc[m, "D9"] == pytest.approx(100.0)
    assert t.sum(axis=1).tolist() == pytest.approx([100.0] * len(MONTHS))
    for col in ("yhat_lower", "yhat_upper"):
        assert out.groupby("ds")[col].sum().tolist() == pytest.approx(
            [family_forecast("D1")[col].iloc[0]] * len(MONTHS))


# (d) A chain of three lines.
def test_chain_of_three(tmp_path):
    lines = lines_of(tmp_path, "D1,D2,2026-06,2026-08,\n"
                               "D2,D3,2027-01,2027-02,\n"
                               "D3,D4,2027-03,2027-04,\n")
    prepared = pd.DataFrame(series("D1", "2022-01", "2026-08", 30)
                            + series("D2", "2026-06", "2026-11", 30))
    out, pooled, sub = run_split(lines, prepared, active=("D2",))

    assert set(sub.families.members_by_family["D1"]) == {"D1", "D2", "D3", "D4"}
    assert pooled.eligible == frozenset({"D1"})
    fam = pooled.data[pooled.data["item_code"] == "D1"]
    assert fam["y"].sum() == pytest.approx(prepared["y"].sum())   # all history pooled

    assert not out.duplicated(["item_code", "ds"]).any()           # grain unchanged
    assert set(out["item_code"]) == {"D2", "D3", "D4"}              # D1 ended before the window
    assert out.groupby("item_code").size().eq(len(MONTHS)).all()    # once per month
    t = by_month(out)
    assert (t.loc["2027-03":, "D2"] == 0).all()                    # ended members are 0
    assert (t.loc["2027-05":, "D3"] == 0).all()
    assert (t.loc[:"2027-02", "D4"] == 0).all()
    assert t.loc["2026-12", "D2"] == pytest.approx(100.0)
    assert t.sum(axis=1).tolist() == pytest.approx([100.0] * len(MONTHS))


# (e) Bad input fails fast with a clear message.
@pytest.mark.parametrize("body, message", [
    ("D1,D2,2027-01,,\nD2,D1,2027-03,,\n", "cycle"),
    ("D1,D1,2027-01,,\n", "same code on both sides"),
    ("D1,D2,2027-01,,\nD1,D2,2027-02,,\n", "listed more than once"),
    ("D1,D2,2027-13,,\n", "bad month"),
    ("D1,D2,27-01,,\n", "bad month"),
    ("D1,D2,2027-01,2027-1,\n", "bad month"),
    ("D1,D2,2027-04,2027-03,\n", "takeover_month after old_last_month"),
    ("D1,E2,2027-01,,\n", "different SKU-prefix regions"),
    ("D35040,D35121,2027-01,,\n", "D35040"),
    (",D2,2027-01,,\n", "blank"),
])
def test_bad_input_fails_fast(tmp_path, body, message):
    with pytest.raises(ValueError, match=message):
        lines_of(tmp_path, body)


def test_missing_column_fails(tmp_path):
    path = tmp_path / "substitutions.csv"
    path.write_text("old_item_code,new_item_code\nD1,D2\n", encoding="utf-8")
    with pytest.raises(ValueError, match="missing column"):
        substitutions.read_substitutions(path)


def test_d35040_message_says_excluded_by_decision(tmp_path):
    with pytest.raises(ValueError, match="excluded"):
        lines_of(tmp_path, "D35040,D35121,2027-01,,\n")


def test_checks_against_the_db_map(tmp_path):
    successor = db_map([(1, 1, "D35040", "D35151", "review", "High", "Old code retired", ""),
                        (2, 2, "D35040", "E35121", "review", "High", "Old code retired", ""),
                        (3, 3, "D5", "D6", "algorithmic", "High", "Old code retired", "")])
    with pytest.raises(ValueError, match="D35040"):
        substitutions.check_against_map(lines_of(tmp_path, "D35151,D35999,2027-01,,\n"), successor)
    with pytest.raises(ValueError, match="cycle"):
        substitutions.check_against_map(lines_of(tmp_path, "D6,D5,2027-01,,\n"), successor)
    substitutions.check_against_map(lines_of(tmp_path, "D6,D7,2027-01,,\n"), successor)


# (f) A file pair that is also in the DB map: file dates win, difference listed.
def test_file_pair_also_in_db_map(tmp_path):
    successor = db_map([(1, 1, "D1", "D2", "algorithmic", "Medium", "Old code still selling", "2026-05-01"),
                        (2, 2, "D5", "D6", "algorithmic", "High", "Old code retired", "2025-01-01")])
    lines = lines_of(tmp_path, "D1,D2,2026-03,,\n")
    merged, issues = substitutions.merge_with_map(successor, lines)
    assert len(merged) == 2                                      # no DB pair removed, none doubled
    assert set(zip(merged["old_item_code"], merged["new_item_code"])) == {("D1", "D2"), ("D5", "D6")}
    families = family_pool.build_successor_families(merged)
    assert families.family_key("D2") == "D1"                     # pooled despite DB status
    sub = substitutions.apply(families, lines, START)
    assert sub.split_start["D1"] == pd.Timestamp("2026-03-01")   # file date used for the split
    assert families.changeover_by_family["D1"] == pd.Timestamp("2026-05-01")  # prior unchanged
    row = issues[(issues["old_item_code"] == "D1") & (issues["new_item_code"] == "D2")]
    assert len(row) == 1
    assert "2026-03" in row["issue"].iloc[0] and "2026-05" in row["issue"].iloc[0]


# (g) A code in both the launches and substitutions files is listed, not blocked.
def test_code_in_launches_file_is_listed(tmp_path):
    lines = lines_of(tmp_path, "D1,D9,2027-02,,\n")
    launch_lines = pd.DataFrame({"launch_name": ["L"], "item_code": ["D9"], "channel": ["B2B"],
                                 "location": ["UK"], "year_month": ["2027-02"], "units": [5.0],
                                 "notes": [""]})
    issues = substitutions.find_issues(lines, {"D1"}, launch_lines)
    assert issues["issue"].str.contains("launches file").any()
    assert (issues["new_item_code"] == "D9").any()


def test_old_code_with_no_sales_is_listed(tmp_path):
    lines = lines_of(tmp_path, "D1,D9,2027-02,,\n")
    issues = substitutions.find_issues(lines, set(), pd.DataFrame(columns=["item_code"]))
    assert issues["issue"].str.contains("no sales").any()


# (h) Q17: equal split below 3 own sales months, observed mix from 3.
@pytest.mark.parametrize("new_months, method", [(2, family_pool.SPLIT_EQUAL),
                                                (3, family_pool.SPLIT_OBSERVED)])
def test_q17_equal_until_three_months(tmp_path, new_months, method):
    lines = lines_of(tmp_path, "D1,D9,2026-06,,\n")
    last = pd.Period("2026-06", freq="M") + (new_months - 1)
    prepared = pd.DataFrame(series("D1", "2023-01", "2026-11", 30)
                            + series("D9", "2026-06", str(last), 10))
    out, _, _ = run_split(lines, prepared, active=("D1", "D9"))
    assert out["split_method"].eq(method).all()
    t = by_month(out)
    if method == family_pool.SPLIT_EQUAL:
        assert t["D9"].tolist() == pytest.approx([50.0] * len(MONTHS))
    else:
        assert t["D1"].iloc[0] > t["D9"].iloc[0] > 0
    assert t.sum(axis=1).tolist() == pytest.approx([100.0] * len(MONTHS))
