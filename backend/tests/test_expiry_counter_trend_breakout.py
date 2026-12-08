"""Expiry day + index trend against the trade → breakout or EMA21 reclaim only (CE + PE).

Dec 08 NIFTY 25800 CE (0 DTE): bought a bounce at 14:41 with NIFTY 5m EMA9 25,966 <
EMA21 25,999, MACD hist −6.9, spot 25,976 below EMA21, premium 4 % under its 5-min high.
"""

from __future__ import annotations

from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest

from app.config import Settings
from app.engines import lift_confirm_entry as lce
from app.models.schemas import Side


@dataclass
class _Cand:
    symbol: str
    side: Side
    strike: float
    premium: float
    snap: Any = None
    mode: str = "explosion"


def _s(**kw):
    base = dict(
        expiry_counter_trend_breakout_enabled=True,
        expiry_counter_trend_breakout_lookback_seconds=300.0,
        expiry_counter_trend_breakout_min_history_seconds=240.0,
        expiry_counter_trend_breakout_tolerance_pct=0.5,
    )
    base.update(kw)
    return SimpleNamespace(**base)


# (side, ema9, ema21, macd_hist, spot) — trend AGAINST the side, spot not reclaimed.
AGAINST = {
    Side.CALL: (25966.19, 25999.72, -6.92, 25976.0),   # Dec 08 numbers
    Side.PUT: (26033.0, 25999.72, 6.92, 26023.0),      # mirror
}
# Spot reclaimed EMA21 in the trade's direction (trend still against on EMA/MACD).
RECLAIMED_SPOT = {Side.CALL: 26005.0, Side.PUT: 25994.0}
SIDES = [("NIFTY", Side.CALL, 25800.0), ("NIFTY", Side.PUT, 26150.0)]


def _snap(ema9, ema21, hist, spot):
    return SimpleNamespace(
        spotChart=SimpleNamespace(ema9=ema9, ema21=ema21, macdHistogram=hist, spot=spot),
        spot=spot,
    )


@pytest.fixture(autouse=True)
def _clean():
    lce.reset_lift_confirm()
    lce._roll_day()
    yield
    lce.reset_lift_confirm()


def _seed(sym, side, strike, prices, step=20.0):
    key = f"{sym}:{side.value}:{strike:g}"
    for i, p in enumerate(prices):
        lce.record_premium(key, p, i * step)
    return (len(prices) - 1) * step


def _run(cand, settings=None, now=0.0, expiry=True):
    with patch("app.engines.expiry_day_guards.is_symbol_expiry_day", return_value=expiry):
        return lce.expiry_counter_trend_blocked(cand, settings=settings or _s(), now=now)


# 5 min of history: high 199.6, now 191.7 (−4 %) — the Dec 08 bounce below the high.
BOUNCE = [195, 197, 199.6, 198, 194, 190, 186, 184.05, 185, 186, 188, 189, 190, 190.5, 191.7, 191.7]
NEW_HIGH = [180, 182, 184, 185, 186, 187, 188, 189, 190, 191, 192, 193, 194, 195, 196, 197.5]


@pytest.mark.parametrize("sym,side,strike", SIDES)
def test_counter_trend_bounce_below_high_is_blocked(sym, side, strike):
    now = _seed(sym, side, strike, BOUNCE)
    cand = _Cand(sym, side, strike, 191.7, snap=_snap(*AGAINST[side]))
    blocked, reason, meta = _run(cand, now=now)
    assert blocked and reason == "expiry_counter_trend_no_breakout"
    assert meta["indexReclaimedEma21"] is False and meta["premiumBreakout"] is False
    assert meta["offRecentHighPct"] < -3


@pytest.mark.parametrize("sym,side,strike", SIDES)
def test_index_reclaiming_ema21_confirms(sym, side, strike):
    now = _seed(sym, side, strike, BOUNCE)
    e9, e21, hist, _ = AGAINST[side]
    cand = _Cand(sym, side, strike, 191.7, snap=_snap(e9, e21, hist, RECLAIMED_SPOT[side]))
    blocked, _, meta = _run(cand, now=now)
    assert not blocked and meta["expiryCounterTrend"] == "confirmed"


@pytest.mark.parametrize("sym,side,strike", SIDES)
def test_premium_new_5min_high_is_a_breakout(sym, side, strike):
    now = _seed(sym, side, strike, NEW_HIGH)
    cand = _Cand(sym, side, strike, 197.5, snap=_snap(*AGAINST[side]))
    blocked, _, meta = _run(cand, now=now)
    assert not blocked and meta["expiryCounterTrend"] == "breakout"


@pytest.mark.parametrize("sym,side,strike", SIDES)
def test_short_history_after_restart_is_not_a_breakout(sym, side, strike):
    """Dec 08: a mid-session restart left 170 s of history — not enough to call a new high."""
    now = _seed(sym, side, strike, [190.0, 191.0, 192.0, 193.0, 194.0, 195.0, 196.0, 197.5], step=20.0)
    cand = _Cand(sym, side, strike, 197.5, snap=_snap(*AGAINST[side]))
    blocked, _, meta = _run(cand, now=now)
    assert blocked and meta["historySeconds"] < 240


@pytest.mark.parametrize("sym,side,strike", SIDES)
def test_with_trend_entry_untouched(sym, side, strike):
    now = _seed(sym, side, strike, BOUNCE)
    e9, e21, hist, spot = AGAINST[side]
    # flip the trend to WITH the side
    cand = _Cand(sym, side, strike, 191.7, snap=_snap(e21, e9, -hist, spot))
    assert _run(cand, now=now) == (False, "ok", {})


@pytest.mark.parametrize("sym,side,strike", SIDES)
def test_mixed_ema_macd_is_not_counter_trend(sym, side, strike):
    now = _seed(sym, side, strike, BOUNCE)
    e9, e21, hist, spot = AGAINST[side]
    cand = _Cand(sym, side, strike, 191.7, snap=_snap(e9, e21, -hist, spot))  # MACD with the side
    assert _run(cand, now=now)[0] is False


@pytest.mark.parametrize("sym,side,strike", SIDES)
def test_not_expiry_day_untouched(sym, side, strike):
    now = _seed(sym, side, strike, BOUNCE)
    cand = _Cand(sym, side, strike, 191.7, snap=_snap(*AGAINST[side]))
    assert _run(cand, now=now, expiry=False) == (False, "ok", {})


def test_no_index_ema_fails_open():
    cand = _Cand("NIFTY", Side.CALL, 25800.0, 191.7, snap=_snap(0, 0, 0, 0))
    assert _run(cand)[0] is False


def test_disabled_untouched():
    now = _seed("NIFTY", Side.CALL, 25800.0, BOUNCE)
    cand = _Cand("NIFTY", Side.CALL, 25800.0, 191.7, snap=_snap(*AGAINST[Side.CALL]))
    assert _run(cand, settings=_s(expiry_counter_trend_breakout_enabled=False), now=now) == (False, "ok", {})


def test_defaults():
    s = Settings()
    assert s.expiry_counter_trend_breakout_enabled is True
    assert s.expiry_counter_trend_breakout_lookback_seconds == 300.0
    assert s.expiry_counter_trend_breakout_min_history_seconds == 240.0
    assert s.expiry_counter_trend_breakout_tolerance_pct == 0.5
