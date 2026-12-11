"""Acceptance tests for N-02: the 3-month naive route averages the last 6 closed months."""
import pandas as pd
import pytest

import config
from analysis.window_proposal import propose
from preprocessing import demand_classification as dc
from preprocessing import model_routing

pytest.importorskip("prophet")
from models import naive_model  # noqa: E402

ANCHOR = pd.Timestamp("2026-09-01")
MONTHS = pd.date_range(end=ANCHOR, periods=48, freq="MS")
LAST_SIX = [0.0, 30.0, 0.0, 2.0, 0.0, 4.0]


@pytest.fixture(autouse=True)
def production_window():
    for name, value in propose("2026-09", production=True).items():
        setattr(config, name, value)


def lumpy_series(item: str, *, older: float, recent: float) -> pd.DataFrame:
    """Sells every other month in uneven sizes; ends with LAST_SIX, then an open month."""
    level = [older] * 24 + [recent] * 24
    y = [0.0 if i % 2 == 0 else level[i] * (5 if i % 4 == 1 else 1) for i in range(48)]
    y[-6:] = LAST_SIX
    return pd.DataFrame({"item_code": item, "ds": [*MONTHS, ANCHOR + pd.DateOffset(months=1)],
                         "y": [*y, 999.0]})


DECLINING = lumpy_series("DOWN", older=40.0, recent=4.0)
GROWING = lumpy_series("UP", older=4.0, recent=40.0)


def route(series: pd.DataFrame) -> str:
    facts = dc.classify_series(series, ANCHOR)
    assert facts["category"] == dc.LUMPY
    return model_routing.route_one(
        pd.Series(facts), is_retired=False, is_active=True, is_channel_mismatch=False,
        n_train_months=48, decline_ratio=facts["decline_ratio"])[0]


def forecast(*pairs: tuple[pd.DataFrame, str]) -> pd.DataFrame:
    routing = pd.DataFrame([{"family_key": s["item_code"].iloc[0], "route": r} for s, r in pairs])
    return naive_model.run_naive_forecasts(pd.concat([s for s, _ in pairs]), routing)[1]


def test_declining_lumpy_item_gets_the_mean_of_its_last_six_closed_months():
    """Months without a sale count as zero; the open month (999) is left out."""
    rows = forecast((DECLINING, route(DECLINING)))
    assert len(rows) == 24
    assert rows["yhat"].eq(6.0).all()          # 36 / 6. Three months would give 2.0


def test_routing_is_unchanged():
    assert route(DECLINING) == "Naive-3mo"
    assert route(GROWING) == "Naive-12mo"
    assert model_routing.ROUTES == ("Prophet", "Naive-3mo", "Naive-12mo", "Blocked")


def test_twelve_month_route_still_averages_twelve_months():
    rows = forecast((GROWING, "Naive-12mo"))
    closed = GROWING[GROWING["ds"] <= ANCHOR]["y"]
    assert rows["yhat"].eq(round(closed.tail(12).sum() / 12, 2)).all()
    assert closed.tail(12).sum() / 12 != closed.tail(6).sum() / 6


def test_prophet_and_blocked_items_get_no_naive_rows():
    other = [DECLINING.assign(item_code=code) for code in ("P1", "B1")]
    rows = forecast((DECLINING, "Naive-3mo"), (other[0], "Prophet"), (other[1], "Blocked"))
    assert set(rows["item_code"]) == {"DOWN"}
