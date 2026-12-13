"""Acceptance tests for Step S5c-A (N-05, N-06, E-01, A-01): writing channel, group,
launch and promotion rows, and scoring them as one total per item and month.

WRITE_CHANNEL_ROWS off (default) writes the ALL rows as before. On, a batch holds
channel rows only (E13). The scorer adds every row of an item and month up before
comparing with actuals, so the accuracy key (run_date, item_code, year_month) holds.
The database is SQLite here, which only approximates SQL Server.
"""
import logging

import pandas as pd
import pytest
from sqlalchemy import create_engine, event, text
from sqlalchemy.pool import StaticPool

import config
import main
from data import loader, queries
from evaluation import delivered_accuracy as da
from preprocessing import channel
from tests.conftest import make_raw
from tests.test_channel_forecast import OLD_VIEW_COLUMNS, run_view
from tests.test_channel_group import WEB, forecast_frame, group_shares_frame

RUN_DATE = pd.Timestamp("2026-12-13 10:00:00")
KEY = ["item_code", "year_month"]


def layer(item, chan, month, units, kind, name=None):
    """A launch or promotion row as launches.layer_rows builds it."""
    return {"ds": month, "item_code": item, "family": "F",
            "model": "Launch" if kind == "launch" else "Promotion",
            "yhat": units, "yhat_lower": units, "yhat_upper": units, "horizon": 1,
            "is_unvalidated": False, "channel": chan, "location": "UK", "layer": kind,
            "launch_name": name}


LAUNCH = pd.DataFrame([layer("D200", "B2B", "2027-01", -5.0, "launch", "Launch X"),
                       layer("D999", "Website", "2027-01", 30.0, "launch", "Launch X")])
PROMO = pd.DataFrame([layer("D200", "Website", "2027-02", 12.0, "promotion")])


def baseline_rows():
    """B2B, Website and EU group rows of forecast_frame(), with layer, as main.py builds them."""
    by_channel = channel.split_by_channel(forecast_frame(), WEB)
    by_group = channel.split_by_group(by_channel, group_shares_frame())
    return by_group.assign(layer="baseline", launch_name=None)


def batch_for(switch, monkeypatch, launch=None, promo=None):
    monkeypatch.setattr(config, "WRITE_CHANNEL_ROWS", switch)
    parts = [baseline_rows()] + [f for f in (launch, promo) if f is not None]
    return main.db_batch(forecast_frame(), parts)


# ── a SQLite stand-in for the database ──────────────────────────────────────────

ALL_COLUMNS = loader._EXPECTED_OUTPUT_COLUMNS


@pytest.fixture
def db(monkeypatch):
    """SQLite engine that write_outputs uses; INFORMATION_SCHEMA lists `columns`."""
    engine = create_engine("sqlite://", poolclass=StaticPool)
    event.listen(engine, "connect", lambda con, _: con.execute(
        "ATTACH ':memory:' AS INFORMATION_SCHEMA"))

    def columns(output_cols):
        with engine.begin() as conn:
            conn.execute(text("DROP TABLE IF EXISTS INFORMATION_SCHEMA.COLUMNS"))
            conn.execute(text("CREATE TABLE INFORMATION_SCHEMA.COLUMNS "
                              "(TABLE_SCHEMA TEXT, TABLE_NAME TEXT, COLUMN_NAME TEXT)"))
            for table, cols in (("forecast_output", output_cols),
                                ("forecast_accuracy", ALL_COLUMNS["forecast_accuracy"])):
                for c in cols:
                    conn.execute(text("INSERT INTO INFORMATION_SCHEMA.COLUMNS "
                                      "VALUES ('dbo', :t, :c)"), {"t": table, "c": c})

    columns(ALL_COLUMNS["forecast_output"])
    monkeypatch.setattr(loader, "_get_engine", lambda: engine)
    monkeypatch.setattr(queries, "CREATE_FORECAST_OUTPUT", "SELECT 1")
    monkeypatch.setattr(queries, "CREATE_FORECAST_ACCURACY", "SELECT 1")
    engine.columns = columns
    return engine


def written(engine) -> pd.DataFrame:
    with engine.connect() as conn:
        exists = conn.execute(text("SELECT name FROM sqlite_master WHERE type = 'table' "
                                   "AND name = 'forecast_output'")).fetchall()
        if not exists:
            return pd.DataFrame()
        return pd.read_sql("SELECT * FROM forecast_output", conn)


def write(engine, rows, total):
    loader.write_outputs(rows, pd.DataFrame(), stated_total=total)
    return written(engine)


# ── (a) switch off: the ALL batch, as before ────────────────────────────────────

def test_switch_is_off_by_default():
    assert config.WRITE_CHANNEL_ROWS is False


def test_switch_off_writes_the_all_rows_unchanged(db, monkeypatch):
    rows, total = batch_for(False, monkeypatch, LAUNCH, PROMO)
    assert total is None
    pd.testing.assert_frame_equal(rows, forecast_frame().assign(run_kind="forecast"))
    out = write(db, rows, total)
    assert len(out) == len(forecast_frame())
    assert (out["channel"] == "ALL").all() and (out["layer"] == "baseline").all()
    assert out["channel_group"].isna().all() and out["launch_name"].isna().all()
    assert out["yhat"].tolist() == forecast_frame()["yhat"].tolist()


# ── (b) switch on: channel rows only, the old view adds them up ─────────────────

def old_view_totals(batch):
    return run_view("vw_forecast_output_latest", batch).set_index(KEY)


def test_switch_on_writes_channel_rows_only(db, monkeypatch):
    out = write(db, *batch_for(True, monkeypatch))
    assert "ALL" not in set(out["channel"])
    assert set(out["channel"]) == {"B2B", "Website"}
    assert set(out["channel_group"].dropna()) == {"Southern", "Northern", "Other"}
    assert set(out["layer"]) == {"baseline"}


def test_old_view_of_a_channel_batch_equals_the_all_batch(db, monkeypatch):
    all_out = old_view_totals(write(db, *batch_for(False, monkeypatch)))
    with db.begin() as conn:
        conn.execute(text("DELETE FROM forecast_output"))
    ch_out = old_view_totals(write(db, *batch_for(True, monkeypatch)))
    assert sorted(ch_out.reset_index().columns) == sorted(OLD_VIEW_COLUMNS)
    assert ch_out.index.equals(all_out.index)
    for col in ("yhat", "yhat_lower", "yhat_upper"):
        assert (ch_out[col] - all_out[col]).abs().max() <= 2e-13
    assert (ch_out["model"] == all_out["model"]).all()
    assert (ch_out["family"] == all_out["family"]).all()


def test_old_view_with_launch_and_promotion_rows_adds_them(db, monkeypatch):
    rows, total = batch_for(True, monkeypatch, LAUNCH, PROMO)
    out = old_view_totals(write(db, rows, total))
    all_total = forecast_frame().rename(columns={"ds": "year_month"}).set_index(KEY)["yhat"]
    assert out.loc[("D200", "2027-01"), "yhat"] == pytest.approx(
        all_total[("D200", "2027-01")] - 5.0, abs=1e-9)
    assert out.loc[("D200", "2027-02"), "yhat"] == pytest.approx(
        all_total[("D200", "2027-02")] + 12.0, abs=1e-9)
    assert out.loc[("D999", "2027-01"), "yhat"] == pytest.approx(30.0)
    assert out.loc[("D999", "2027-01"), "model"] == "Launch"
    assert out.loc[("D200", "2027-01"), "model"] == "Prophet"
    rest = out.drop(index=[("D200", "2027-01"), ("D200", "2027-02"), ("D999", "2027-01")])
    assert (rest["yhat"] - all_total.reindex(rest.index)).abs().max() <= 2e-13


def test_write_logs_the_batch_type_and_rows_per_layer_and_channel(db, monkeypatch, caplog):
    with caplog.at_level(logging.INFO, logger="data.loader"):
        write(db, *batch_for(True, monkeypatch, LAUNCH, PROMO))
    line = [r.getMessage() for r in caplog.records if "batch" in r.getMessage()
            and "per layer and channel" in r.getMessage()]
    assert len(line) == 1
    assert "channel batch" in line[0]
    assert "baseline/B2B 12" in line[0]         # 2 items x 3 months, E100 in 3 groups
    assert "baseline/Website 6" in line[0]
    assert "launch/B2B 1" in line[0] and "launch/Website 1" in line[0]
    assert "promotion/Website 1" in line[0]


# ── (c) bad batches are rejected and nothing is written ─────────────────────────

def _set(rows, mask, **values):
    rows = rows.copy()
    for col, value in values.items():
        rows.loc[mask(rows), col] = value
    return rows


BAD_BATCHES = [
    ("mixed", lambda r: pd.concat([r, forecast_frame().assign(
        run_kind="forecast", channel="ALL", layer="baseline")],
                                  ignore_index=True), "mixes ALL rows and channel rows"),
    ("launch without name", lambda r: _set(r, lambda d: d["layer"] == "launch",
                                           launch_name=None), "launch_name"),
    ("promotion with name", lambda r: _set(r, lambda d: d["layer"] == "promotion",
                                           launch_name="Launch X"), "launch_name"),
    ("group on a non-EU row", lambda r: _set(r, lambda d: (d["item_code"] == "D200")
                                             & (d["channel"] == "Website"),
                                             channel_group="Southern"), "EU B2B baseline"),
    ("unknown layer", lambda r: _set(r, lambda d: d["layer"] == "promotion",
                                     layer="uplift"), "unknown layer"),
    ("unknown channel", lambda r: _set(r, lambda d: d["layer"] == "promotion",
                                       channel="Amazon"), "unknown channel"),
]


@pytest.mark.parametrize("label, spoil, message", BAD_BATCHES, ids=[b[0] for b in BAD_BATCHES])
def test_bad_batch_is_rejected_and_nothing_is_written(db, monkeypatch, label, spoil, message):
    rows, total = batch_for(True, monkeypatch, LAUNCH, PROMO)
    with pytest.raises(ValueError, match=message):
        write(db, spoil(rows), total)
    assert written(db).empty


def test_all_batch_with_launch_rows_is_rejected():
    rows = loader.forecast_rows(pd.concat([forecast_frame().assign(channel="ALL",
                                                                   layer="baseline"),
                                           LAUNCH.assign(channel="ALL")], ignore_index=True)
                                .assign(run_kind="forecast"), RUN_DATE)
    with pytest.raises(ValueError, match="baseline rows only"):
        loader.check_channel_batch(rows)


def test_eu_item_with_groups_and_an_ungrouped_b2b_row_is_rejected(monkeypatch):
    rows, _ = batch_for(True, monkeypatch)
    rows = loader.forecast_rows(rows, RUN_DATE)
    extra = rows[(rows["item_code"] == "E100") & (rows["channel"] == "B2B")].head(1)
    with pytest.raises(ValueError, match="missing or repeated"):
        loader.check_channel_batch(pd.concat([rows, extra.assign(channel_group=None)]))


# ── (d) scoring: a channel batch scores exactly like the ALL batch ──────────────

def stored_batch(rows, total):
    """forecast_output rows as DELIVERED_FORECASTS returns them."""
    out = loader.forecast_rows(rows, pd.Timestamp("2026-10-05"))
    return out[["item_code", "family", "year_month", "yhat", "yhat_lower", "yhat_upper",
                "model", "run_date"]]


def score(batch):
    raw = make_raw("2027-02").replace({"E1": "E100", "D1": "D200", "U1": "D999"})
    none = pd.DataFrame(columns=["old_item_code", "new_item_code", "status",
                                 "estimated_changeover"])
    return da.score_batches(batch, raw, none, pd.Series([], dtype="datetime64[ns]"),
                            pd.Timestamp("2027-03-05"), today=pd.Timestamp("2027-03-05"))


def by_horizon(scored):
    done = scored[scored["month_complete"] & ~scored["is_retired_code"]].assign(
        err=lambda d: (d["yhat"] - d["actual"]).abs())
    g = done.groupby("horizon")[["err", "yhat", "actual"]].sum()
    return pd.DataFrame({"wape": g["err"] / g["actual"],
                         "bias": (g["yhat"] - g["actual"]) / g["actual"]})


def test_channel_batch_scores_like_the_all_batch(monkeypatch):
    all_scored = score(stored_batch(*batch_for(False, monkeypatch)))
    ch_scored = score(stored_batch(*batch_for(True, monkeypatch)))
    assert not ch_scored.duplicated(["run_date", "item_code", "year_month"]).any()
    assert len(ch_scored) == len(all_scored)
    pd.testing.assert_frame_equal(ch_scored.drop(columns=["yhat", "yhat_lower", "yhat_upper"]),
                                  all_scored.drop(columns=["yhat", "yhat_lower", "yhat_upper"]))
    for col in ("yhat", "yhat_lower", "yhat_upper"):
        assert (ch_scored[col] - all_scored[col]).abs().max() <= 2e-13
    a, c = by_horizon(all_scored), by_horizon(ch_scored)
    assert (a - c).abs().max().max() <= 1e-12


def test_launch_and_promotion_rows_are_added_before_scoring(monkeypatch):
    scored = score(stored_batch(*batch_for(True, monkeypatch, LAUNCH, PROMO)))
    assert not scored.duplicated(["run_date", "item_code", "year_month"]).any()
    one = scored.set_index(KEY)
    base = forecast_frame().rename(columns={"ds": "year_month"}).set_index(KEY)["yhat"]
    assert one.loc[("D200", "2027-01"), "yhat"] == pytest.approx(base[("D200", "2027-01")] - 5)
    assert one.loc[("D200", "2027-01"), "model"] == "Prophet"
    assert one.loc[("D999", "2027-01"), "model"] == "Launch"
    assert one.loc[("D200", "2027-01"), "actual"] == 10      # counted once


def test_an_all_batch_scores_exactly_as_before(monkeypatch):
    batch = stored_batch(*batch_for(False, monkeypatch))
    scored = score(batch)
    merged = scored.merge(batch, on=KEY, suffixes=("", "_in"))
    assert len(merged) == len(batch)
    for col in ("yhat", "yhat_lower", "yhat_upper", "model", "family"):
        assert (merged[col] == merged[f"{col}_in"]).all()


# ── (e) the old view's 9 columns and types are unchanged ────────────────────────

def test_old_view_columns_and_types_match_the_all_batch(db, monkeypatch):
    all_out = run_view("vw_forecast_output_latest", write(db, *batch_for(False, monkeypatch)))
    with db.begin() as conn:
        conn.execute(text("DELETE FROM forecast_output"))
    ch_out = run_view("vw_forecast_output_latest", write(db, *batch_for(True, monkeypatch)))
    assert list(all_out.columns) == list(ch_out.columns) == OLD_VIEW_COLUMNS
    assert (all_out.dtypes == ch_out.dtypes).all()


# ── (f) before the migrations: "missing column(s)", nothing written ─────────────

OLD_NINE = ["item_code", "family", "year_month", "yhat", "yhat_lower", "yhat_upper",
            "model", "run_kind", "run_date"]


@pytest.mark.parametrize("switch", [False, True])
def test_write_before_the_migrations_stops_and_writes_nothing(db, monkeypatch, switch):
    db.columns(OLD_NINE)
    with pytest.raises(RuntimeError, match=r"missing column\(s\)"):
        write(db, *batch_for(switch, monkeypatch, LAUNCH, PROMO))
    assert written(db).empty


# ── (g) a second write of the same batch is still caught ────────────────────────

@pytest.mark.parametrize("switch", [False, True])
def test_duplicate_batch_check_sees_the_batch_first_month(db, monkeypatch, switch):
    out = write(db, *batch_for(switch, monkeypatch, LAUNCH, PROMO))
    with db.connect() as conn:
        first = conn.execute(text(queries.LATEST_BATCH_FIRST_MONTH.replace("dbo.", ""))
                             ).scalar()
    assert first == "2026-12" == out["year_month"].min()
    assert loader.batch_already_delivered("2026-12", first) is True
