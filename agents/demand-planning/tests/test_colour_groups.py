"""Acceptance tests for Step S6 (N-04): colour variants forecast once as a group.

Groups come from one mapping CSV (Q5, ASSUMED). A group is fitted on the summed
history of its members and split back by each member's average monthly sales over
the last 12 months to TRAIN_END (counted from first sale if later). Nothing that is
not in the file is ever grouped; successor pooling is unchanged.
"""
from pathlib import Path

import pandas as pd
import pytest

import config
import main
from preprocessing import channel, colour_pool, family_pool

TRAIN_END = "2026-11"
HEADER = "group_id,item_code,colour,basis,confidence\n"


def series(item, first, last, y):
    return [{"item_code": item, "ds": pd.Timestamp(m + "-01"), "y": float(y)}
            for m in pd.period_range(first, last, freq="M").strftime("%Y-%m")]


def write(tmp_path: Path, body: str) -> Path:
    path = tmp_path / "colour_groups.csv"
    path.write_text(HEADER + body)
    return path


def no_successors():
    return family_pool.build_successor_families(pd.DataFrame())


def successor_families():
    """OLD1 retired into NEW1 and NEW2 (one successor family keyed OLD1)."""
    return family_pool.build_successor_families(pd.DataFrame({
        "old_item_code": ["OLD1", "OLD1"], "new_item_code": ["NEW1", "NEW2"],
        "status": ["Old code retired"] * 2, "estimated_changeover": ["2025-01-01"] * 2}))


def three_colours():
    """Group of three colours plus a look-alike L1 that is not in the file.

    Last 12 months: WHITE 50/month, BLACK 25/month, GREEN 25/month -> 0.5/0.25/0.25.
    """
    rows = (series("WHITE", "2022-01", TRAIN_END, 50) + series("BLACK", "2022-01", TRAIN_END, 25)
            + series("GREEN", "2022-01", TRAIN_END, 25) + series("L1", "2022-01", TRAIN_END, 40))
    return pd.DataFrame(rows)


def active(*codes):
    return pd.DataFrame({"item_code": list(codes)})


GROUP_BODY = "CG1,WHITE,White,desc,high\nCG1,BLACK,Black,desc,high\nCG1,GREEN,Green,desc,high\n"


def build(tmp_path, body, prepared, act, families=None, mismatch=None):
    groups = colour_pool.read_groups(write(tmp_path, body))
    known = set(prepared["item_code"]) | set(act["item_code"])
    return colour_pool.add_groups(families or no_successors(), groups, act, known,
                                  mismatch or set())


def group_forecast(key, yhats):
    months = pd.period_range("2026-12", periods=len(yhats), freq="M").strftime("%Y-%m")
    return pd.DataFrame({"ds": months, "item_code": key, "model": "Prophet", "yhat": yhats,
                         "yhat_lower": [v * 0.5 for v in yhats],
                         "yhat_upper": [v * 1.5 for v in yhats]})


# (a) Empty or missing mapping file: nothing changes.
@pytest.mark.parametrize("make", ["missing", "header_only"])
def test_empty_or_missing_mapping_changes_nothing(tmp_path, make):
    path = tmp_path / "none.csv" if make == "missing" else write(tmp_path, "")
    groups = colour_pool.read_groups(path)
    assert groups.empty
    fams = successor_families()
    prepared = three_colours()
    out = colour_pool.add_groups(fams, groups, active("WHITE", "NEW1"), {"WHITE", "NEW1"}, set())
    assert out.families is fams
    assert out.keys == frozenset() and out.issues.empty
    assert colour_pool.share_ratios(out, frozenset(), prepared, TRAIN_END).empty


def test_committed_mapping_file_is_empty():
    """Production default: the committed file has a header and no groups."""
    assert colour_pool.read_groups(config.COLOUR_GROUPS_PATH).empty


# (b) Group of three: group forecast = sum of members, members get the stated shares.
def test_group_of_three_pools_history_and_splits_by_stated_shares(tmp_path):
    prepared = three_colours()
    act = active("WHITE", "BLACK", "GREEN", "L1")
    cg = build(tmp_path, GROUP_BODY, prepared, act)
    assert cg.keys == frozenset({"CG1"})

    pooled = family_pool.pool_for_training(prepared, cg.families, act, pd.DataFrame())
    assert "CG1" in pooled.eligible
    g = pooled.data[pooled.data["item_code"] == "CG1"]
    assert set(g["y"]) == {100.0} and len(g) == len(series("X", "2022-01", TRAIN_END, 0))
    assert not pooled.data["item_code"].isin(["WHITE", "BLACK", "GREEN"]).any()

    ratios = colour_pool.share_ratios(cg, pooled.eligible, prepared, TRAIN_END)
    shares = ratios.set_index("item_code")["forward_ratio"]
    assert shares.to_dict() == pytest.approx({"WHITE": 0.5, "BLACK": 0.25, "GREEN": 0.25})
    assert (ratios["test_ratio"] == ratios["forward_ratio"]).all()

    fc = group_forecast("CG1", [101.0, 99.99, 0.03])
    split = family_pool.split_forecast(fc, cg.families, ratios, basis=family_pool.BASIS_FORWARD)
    assert sorted(split["item_code"].unique()) == ["BLACK", "GREEN", "WHITE"]
    total = split.groupby("ds")["yhat"].sum()
    assert (total - fc.set_index("ds")["yhat"]).abs().max() <= 0.005 * 3
    white = split[split["item_code"] == "WHITE"].set_index("ds")["yhat"]
    assert white.tolist() == pytest.approx([50.5, 49.995, 0.015], abs=0.006)
    assert (split["family_key"] == "CG1").all()
    assert (split["split_method"] == colour_pool.METHOD_SHARE).all()


# (c) A look-alike not in the file is never grouped.
def test_lookalike_not_in_file_is_never_grouped(tmp_path):
    prepared = three_colours()
    act = active("WHITE", "BLACK", "GREEN", "L1")
    cg = build(tmp_path, GROUP_BODY, prepared, act)
    assert cg.families.family_key("L1") == "L1"
    pooled = family_pool.pool_for_training(prepared, cg.families, act, pd.DataFrame())
    l1 = pooled.data[pooled.data["item_code"] == "L1"]
    assert set(l1["y"]) == {40.0}
    split = family_pool.split_forecast(group_forecast("L1", [40.0]), cg.families,
                                       colour_pool.share_ratios(cg, pooled.eligible,
                                                                prepared, TRAIN_END))
    assert split["item_code"].tolist() == ["L1"] and split["yhat"].tolist() == [40.0]
    assert split["split_method"].tolist() == [family_pool.SPLIT_NA]


# (d) Bad input fails loudly or is listed, never silently ignored.
@pytest.mark.parametrize("body, needle", [
    ("CG1,WHITE,,,\nCG2,WHITE,,,\nCG2,BLACK,,,\n", "WHITE"),   # item in two groups
    ("CG1,WHITE,,,\nCG1,WHITE,,,\nCG1,BLACK,,,\n", "WHITE"),   # item twice in one group
    ("CG1,,,,\nCG1,BLACK,,,\n", "blank"),                      # blank item code
])
def test_bad_rows_are_rejected_with_a_clear_error(tmp_path, body, needle):
    with pytest.raises(ValueError, match=needle):
        colour_pool.read_groups(write(tmp_path, body))


def test_missing_required_column_is_rejected(tmp_path):
    path = tmp_path / "bad.csv"
    path.write_text("group,item\nCG1,WHITE\n")
    with pytest.raises(ValueError, match="group_id"):
        colour_pool.read_groups(path)


def test_group_id_equal_to_an_item_code_is_rejected(tmp_path):
    prepared = three_colours()
    with pytest.raises(ValueError, match="L1"):
        build(tmp_path, "L1,WHITE,,,\nL1,BLACK,,,\n", prepared, active("WHITE", "BLACK", "L1"))


def test_unknown_item_is_listed_and_dropped(tmp_path):
    prepared = three_colours()
    act = active("WHITE", "BLACK", "GREEN")
    cg = build(tmp_path, GROUP_BODY + "CG1,NOSUCH,Red,desc,low\n", prepared, act)
    assert cg.keys == frozenset({"CG1"})
    assert "NOSUCH" not in cg.families.members_by_family["CG1"]
    issue = cg.issues.set_index("item_code").loc["NOSUCH", "issue"]
    assert "unknown item code" in issue


def test_group_of_one_is_listed_and_not_pooled(tmp_path):
    prepared = three_colours()
    act = active("WHITE", "BLACK", "GREEN")
    cg = build(tmp_path, "CG1,WHITE,,,\nCG1,NOSUCH,,,\n", prepared, act)
    assert cg.keys == frozenset()
    assert cg.families.family_key("WHITE") == "WHITE"
    assert cg.issues["issue"].str.contains("group of one").any()


def test_group_inside_one_successor_family_is_listed_as_already_pooled(tmp_path):
    prepared = pd.DataFrame(series("NEW1", "2025-01", TRAIN_END, 5)
                            + series("NEW2", "2025-01", TRAIN_END, 5))
    cg = build(tmp_path, "CG1,NEW1,,,\nCG1,NEW2,,,\n", prepared, active("NEW1", "NEW2"),
               families=successor_families())
    assert cg.keys == frozenset()
    assert cg.families.family_key("NEW1") == "OLD1"
    assert cg.issues["issue"].str.contains("already one successor family OLD1").any()


def test_group_overlapping_a_successor_family_is_listed_and_not_pooled(tmp_path):
    prepared = pd.DataFrame(series("NEW1", "2025-01", TRAIN_END, 5)
                            + series("WHITE", "2022-01", TRAIN_END, 5))
    cg = build(tmp_path, "CG1,NEW1,,,\nCG1,WHITE,,,\n", prepared, active("NEW1", "WHITE"),
               families=successor_families())
    assert cg.keys == frozenset()
    assert cg.families.family_key("WHITE") == "WHITE"
    assert cg.issues["issue"].str.contains("successor family OLD1").any()


def test_group_with_no_active_member_is_listed(tmp_path):
    prepared = three_colours()
    cg = build(tmp_path, GROUP_BODY, prepared, active("L1"))
    assert cg.keys == frozenset()
    assert cg.issues["issue"].str.contains("no active member").any()


def test_bad_mapping_fails_before_any_data_is_loaded(tmp_path, monkeypatch):
    """Addition 3: a bad file stops the run before loading or training."""
    bad = write(tmp_path, "CG1,WHITE,,,\nCG2,WHITE,,,\n")
    monkeypatch.setattr(config, "COLOUR_GROUPS_PATH", bad)
    monkeypatch.setattr(config, "OUTPUT_DIR", tmp_path / "out")

    def boom(*_a, **_k):
        raise AssertionError("data was loaded before the mapping was validated")

    monkeypatch.setattr(main, "load_all", boom)
    monkeypatch.setattr("sys.argv", ["main.py", "--cached"])
    assert main.main() == 2


# (e) Share rules: no recent sales -> 0; a new colour -> rate since first sale.
def test_member_without_sales_in_last_12_months_gets_share_zero(tmp_path):
    prepared = pd.DataFrame(series("WHITE", "2022-01", TRAIN_END, 30)
                            + series("BLACK", "2022-01", "2025-10", 30))
    cg = build(tmp_path, "CG1,WHITE,,,\nCG1,BLACK,,,\n", prepared, active("WHITE", "BLACK"))
    pooled = family_pool.pool_for_training(prepared, cg.families,
                                           active("WHITE", "BLACK"), pd.DataFrame())
    shares = colour_pool.share_ratios(cg, pooled.eligible, prepared, TRAIN_END) \
        .set_index("item_code")["forward_ratio"]
    assert shares["BLACK"] == 0.0 and shares["WHITE"] == pytest.approx(1.0)


def test_new_colour_share_uses_its_rate_since_first_sale(tmp_path):
    """WHITE 60/month for years; PINK launched 2026-08 at 30/month (4 months).

    12-month totals would give PINK 120/(720+120) = 14%; the rate since first sale
    gives 30/(60+30) = 1/3.
    """
    prepared = pd.DataFrame(series("WHITE", "2022-01", TRAIN_END, 60)
                            + series("PINK", "2026-08", TRAIN_END, 30))
    cg = build(tmp_path, "CG1,WHITE,,,\nCG1,PINK,,,\n", prepared, active("WHITE", "PINK"))
    pooled = family_pool.pool_for_training(prepared, cg.families,
                                           active("WHITE", "PINK"), pd.DataFrame())
    ratios = colour_pool.share_ratios(cg, pooled.eligible, prepared, TRAIN_END) \
        .set_index("item_code")
    assert ratios.loc["PINK", "forward_ratio"] == pytest.approx(1 / 3)
    assert ratios.loc["WHITE", "forward_ratio"] == pytest.approx(2 / 3)
    assert ratios.loc["PINK", "first_sale"] == "2026-08"
    assert ratios.loc["PINK", "months_of_history"] == 4
    assert ratios.loc["WHITE", "months_of_history"] == 59


def test_inactive_member_history_is_pooled_but_gets_no_rows(tmp_path):
    prepared = pd.DataFrame(series("WHITE", "2022-01", TRAIN_END, 10)
                            + series("GREY", "2019-01", "2022-04", 5))
    act = active("WHITE")
    cg = build(tmp_path, "CG1,WHITE,,,\nCG1,GREY,,,\n", prepared, act)
    assert cg.families.current_codes_by_family["CG1"] == ("WHITE",)
    pooled = family_pool.pool_for_training(prepared, cg.families, act, pd.DataFrame())
    g = pooled.data[pooled.data["item_code"] == "CG1"].set_index("ds")["y"]
    assert g[pd.Timestamp("2020-01-01")] == 5.0          # GREY only
    assert g[pd.Timestamp("2022-01-01")] == 15.0         # both
    ratios = colour_pool.share_ratios(cg, pooled.eligible, prepared, TRAIN_END)
    assert ratios["item_code"].tolist() == ["WHITE"]
    assert cg.issues["issue"].str.contains("not active").any()


def test_group_with_no_recent_sales_splits_equally_and_is_flagged(tmp_path):
    prepared = pd.DataFrame(series("WHITE", "2022-01", "2024-12", 10)
                            + series("BLACK", "2022-01", "2024-12", 10))
    cg = build(tmp_path, "CG1,WHITE,,,\nCG1,BLACK,,,\n", prepared, active("WHITE", "BLACK"))
    pooled = family_pool.pool_for_training(prepared, cg.families,
                                           active("WHITE", "BLACK"), pd.DataFrame())
    ratios = colour_pool.share_ratios(cg, pooled.eligible, prepared, TRAIN_END)
    assert ratios["forward_ratio"].tolist() == [0.5, 0.5]
    assert (ratios["forward_split_method"] == colour_pool.METHOD_EQUAL).all()


# (f) After the group split, B2B + Website still add up to each member's total.
def test_channel_split_adds_up_after_the_group_split(tmp_path):
    prepared = three_colours()
    act = active("WHITE", "BLACK", "GREEN")
    cg = build(tmp_path, GROUP_BODY, prepared, act)
    pooled = family_pool.pool_for_training(prepared, cg.families, act, pd.DataFrame())
    ratios = colour_pool.share_ratios(cg, pooled.eligible, prepared, TRAIN_END)
    split = family_pool.split_forecast(group_forecast("CG1", [101.0, 33.33, 7.77]),
                                       cg.families, ratios)
    shares = pd.DataFrame({"item_code": ["WHITE", "BLACK", "GREEN"],
                           "website_share": [0.1234, 0.0, 0.5], "share_level": "own"})
    by_channel = channel.split_by_channel(split, shares)
    total = by_channel.groupby(["item_code", "ds"])["yhat"].sum()
    member = split.set_index(["item_code", "ds"])["yhat"]
    assert (total - member.reindex(total.index)).abs().max() < 1e-9
    assert (by_channel["yhat"] >= 0).all()
