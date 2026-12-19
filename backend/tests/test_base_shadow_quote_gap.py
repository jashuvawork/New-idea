"""Base lifecycle shadow: a late quote is never the price at the 5 / 15 min marks (CE + PE)."""

from __future__ import annotations

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from app.models.schemas import Side

IST = ZoneInfo("Asia/Kolkata")
SIDES = [Side.CALL, Side.PUT]


def _pending(at, premium=100.0):
    from app.engines.base_lifecycle_shadow import _Pending

    launch = {k: "x" for k in ("baseId", "key", "symbol", "side", "strike", "instrumentKey", "type")}
    return _Pending(launch=launch, at=at, premium=premium, low=premium * 0.97, hi=premium, lo=premium)


def _settings():
    from app.config import Settings

    return Settings()


@pytest.mark.parametrize("side", SIDES)
def test_quote_after_30_min_gap_not_counted_as_5_and_15_min(side):
    from app.engines.base_lifecycle_shadow import _Contract, _step_pending

    t0 = datetime(2026, 12, 21, 11, 0, tzinfo=IST)
    st = _Contract()
    st.pending = [_pending(t0)]
    out = _step_pending(st, t0 + timedelta(minutes=30), 120.0, _settings())
    assert len(out) == 1
    row = out[0]
    assert row["chg5mPct"] == 0.0 and row["chg15mPct"] == 0.0
    assert row["maxUpPct"] == 0.0
    assert row["first"] == "neither"
    assert row["staleQuoteGap"] is True


@pytest.mark.parametrize("side", SIDES)
def test_regular_quotes_give_normal_result(side):
    from app.engines.base_lifecycle_shadow import _Contract, _step_pending

    t0 = datetime(2026, 12, 21, 11, 0, tzinfo=IST)
    st = _Contract()
    st.pending = [_pending(t0)]
    out = []
    for i in range(1, 15 * 6 + 1):  # a quote every 10 s for 15 min
        px = 100.0 + i * 0.2
        out += _step_pending(st, t0 + timedelta(seconds=10 * i), px, _settings())
    assert len(out) == 1
    row = out[0]
    assert row["chg5mPct"] == pytest.approx(6.0)
    assert row["chg15mPct"] == pytest.approx(18.0)
    assert row["first"] == "up_10pct"
    assert "staleQuoteGap" not in row


