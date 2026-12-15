"""V-recovery waiver for the index lift-turn blocks (CE + PE mirror).

Dec 15 NIFTY: open 26017, high 26050.2 near the open, low 25815.25 later, back to ~25947.
The CALL block ("slid off the session high") kept firing on every 5m dip of that recovery.
"""

from __future__ import annotations

from datetime import datetime
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest

from app.engines import index_tick_helpers as ith
from app.engines.index_lift_turn_guards import index_lift_turn_blocks_side, index_v_recovery_waiver
from app.models.schemas import SpotChart, SymbolSnapshot
from tests.mock_defaults import settings_mock

IST = ZoneInfo("Asia/Kolkata")
EARLY = datetime(2026, 12, 15, 9, 16, tzinfo=IST)
LATER = datetime(2026, 12, 15, 11, 5, tzinfo=IST)

# (symbol, side, hi, lo, spot_recovered, spot_shallow, first_extreme, mom5 that arms the block)
CASES = [
    # CALL: high first (09:16), low later; recovered 56% → waived. 12:07 spot 25885 (30%) → blocked.
    pytest.param("NIFTY", "CALL", 26050.2, 25815.25, 25947.5, 25885.0, "high", -0.07, id="CE-nifty-dec15"),
    # PUT mirror: low first, high later; slid back 56% off the high → waived.
    pytest.param("SENSEX", "PUT", 84984.44, 84212.8, 84550.0, 84750.0, "low", 0.05, id="PE-sensex-mirror"),
]


@pytest.fixture(autouse=True)
def _clean_tape():
    saved = dict(ith._session_extremes)
    ith._session_extremes.clear()
    yield
    ith._session_extremes.clear()
    ith._session_extremes.update(saved)


def _tape(symbol: str, hi: float, lo: float, first: str | None) -> None:
    hi_at, lo_at = (EARLY, LATER) if first == "high" else (LATER, EARLY)
    if first is None:
        hi_at = lo_at = None
    ith._session_extremes[symbol] = {
        "date": EARLY.date(), "open": hi if first == "high" else lo, "hi": hi, "lo": lo,
        "last": hi, "fromCashOpen": True, "hiAt": hi_at, "loAt": lo_at,
    }


def _snap(symbol: str, spot: float, mom5: float) -> SymbolSnapshot:
    return SymbolSnapshot(
        symbol=symbol,
        timestamp="2026-12-15T12:36:00+05:30",
        marketPhase="LIVE_MARKET",
        dataAvailable=True,
        tradeQualityScore=90,
        spot=spot,
        spotChart=SpotChart(direction="BULLISH", spot=spot, momentum5Pct=mom5, rsi=60.0),
    )


def _metrics(hi: float, lo: float, spot: float) -> dict:
    return {
        "sessionHigh": hi, "sessionLow": lo, "spot": spot,
        "rallyPoints": round(spot - lo, 1), "slidePoints": round(hi - spot, 1),
    }


def _blocks(symbol, side, hi, lo, spot, mom5, **overrides):
    settings = settings_mock(**overrides)
    with (
        patch("app.engines.index_lift_turn_guards.get_settings", return_value=settings),
        patch("app.engines.index_lift_turn_guards.index_rally_metrics", return_value=_metrics(hi, lo, spot)),
        patch(
            "app.engines.index_lift_turn_guards.index_extreme_entry_blocked",
            return_value=(False, "ok", {}),
        ),
        patch(
            "app.engines.spot_direction.index_trough_momentum_turn",
            return_value=False,
        ),
    ):
        return index_lift_turn_blocks_side(symbol, side, _snap(symbol, spot, mom5), settings=settings)


def _reason(side):
    return "index_lift_turn_blocks_call" if side == "CALL" else "index_lift_turn_blocks_put"


@pytest.mark.parametrize("symbol,side,hi,lo,spot,_shallow,first,mom5", CASES)
def test_recovered_past_midpoint_is_waived(symbol, side, hi, lo, spot, _shallow, first, mom5):
    _tape(symbol, hi, lo, first)
    blocked, reason, meta = _blocks(symbol, side, hi, lo, spot, mom5)
    assert blocked is False
    assert reason == "ok"
    assert meta["waiver"] == f"index_v_recovery_{side.lower()}_ok"
    assert meta["vRecoveryFrac"] == pytest.approx(0.563, abs=0.002)


@pytest.mark.parametrize("symbol,side,hi,lo,_spot,shallow,first,mom5", CASES)
def test_shallow_bounce_still_blocked(symbol, side, hi, lo, _spot, shallow, first, mom5):
    _tape(symbol, hi, lo, first)
    blocked, reason, meta = _blocks(symbol, side, hi, lo, shallow, mom5)
    assert blocked is True
    assert reason == _reason(side)
    assert meta["vRecoveryFrac"] < 0.5


@pytest.mark.parametrize("symbol,side,hi,lo,spot,_shallow,first,mom5", CASES)
def test_wrong_order_still_blocked(symbol, side, hi, lo, spot, _shallow, first, mom5):
    """CALL after a fresh high (low came first) is a real slide off the top — keep the block."""
    _tape(symbol, hi, lo, "low" if first == "high" else "high")
    blocked, reason, _ = _blocks(symbol, side, hi, lo, spot, mom5)
    assert blocked is True
    assert reason == _reason(side)


@pytest.mark.parametrize("symbol,side,hi,lo,spot,_shallow,_first,mom5", CASES)
def test_unknown_order_still_blocked(symbol, side, hi, lo, spot, _shallow, _first, mom5):
    _tape(symbol, hi, lo, None)
    assert _blocks(symbol, side, hi, lo, spot, mom5)[0] is True
    ith._session_extremes.clear()
    assert _blocks(symbol, side, hi, lo, spot, mom5)[0] is True


@pytest.mark.parametrize("symbol,side,hi,lo,spot,_shallow,first,mom5", CASES)
def test_tape_range_mismatch_still_blocked(symbol, side, hi, lo, spot, _shallow, first, mom5):
    """Broker range wider than the tape saw (e.g. restart after the low) → order unknown."""
    _tape(symbol, hi, lo + (hi - lo) * 0.2, first)
    assert _blocks(symbol, side, hi, lo, spot, mom5)[0] is True


@pytest.mark.parametrize("symbol,side,hi,lo,spot,_shallow,first,mom5", CASES)
def test_disabled_keeps_block(symbol, side, hi, lo, spot, _shallow, first, mom5):
    _tape(symbol, hi, lo, first)
    blocked, _, _ = _blocks(
        symbol, side, hi, lo, spot, mom5, index_lift_turn_v_recovery_waiver_enabled=False,
    )
    assert blocked is True


@pytest.mark.parametrize("symbol,side,hi,lo,spot,_shallow,first,_mom5", CASES)
def test_waiver_needs_side_flip_min_points(symbol, side, hi, lo, spot, _shallow, first, _mom5):
    """A tiny day range recovered by half is still below the side-flip min move."""
    _tape(symbol, hi, lo, first)
    small_hi, small_lo = (lo + 40.0, lo) if symbol == "NIFTY" else (hi, hi - 120.0)
    _tape(symbol, small_hi, small_lo, first)
    mid = (small_hi + small_lo) / 2 + (5.0 if side == "CALL" else -5.0)
    ok, meta = index_v_recovery_waiver(
        symbol, side, _metrics(small_hi, small_lo, mid), settings=settings_mock(),
    )
    assert ok is False
    assert meta["vRecoveryFrac"] >= 0.5


def test_tape_records_extreme_times():
    t0 = datetime(2026, 12, 15, 9, 15, 5, tzinfo=IST)
    t1 = datetime(2026, 12, 15, 9, 16, tzinfo=IST)
    t2 = datetime(2026, 12, 15, 11, 5, tzinfo=IST)
    ith.record_index_session_extreme("NIFTY", 26017.2, now=t0)
    ith.record_index_session_extreme("NIFTY", 26050.2, now=t1)
    ith.record_index_session_extreme("NIFTY", 25815.25, now=t2)
    ith.record_index_session_extreme("NIFTY", 25947.5, now=datetime(2026, 12, 15, 12, 36, tzinfo=IST))
    ext = ith.index_session_extremes("NIFTY")
    assert ext["hiAt"] == t1 and ext["loAt"] == t2
    assert ith.index_session_extreme_order("NIFTY", 26050.2, 25815.25) == "high_first"
    assert ith.index_session_extreme_order("NIFTY", 26080.0, 25815.25) is None


def test_settings_defaults():
    from app.config import Settings

    s = Settings()
    assert s.index_lift_turn_v_recovery_waiver_enabled is True
    assert s.index_lift_turn_v_recovery_min_frac == pytest.approx(0.5)
