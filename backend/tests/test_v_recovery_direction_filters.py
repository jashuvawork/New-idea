"""Index-already-turned exception for the live chart and counter-trend filters (CE + PE).

Dec 7 NIFTY 25850 CE (13:17, 14:22) was rejected as exec_chart_live_bearish_no_calls and
SENSEX 83900 CE as counter_trend_blocked after the index had made its high, then its low,
and recovered past the middle of the day's range. Dec 8 PM PUTs were the mirror.
"""

from __future__ import annotations

from datetime import datetime
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest

from app.engines import index_tick_helpers as ith
from app.engines.execution_chart_monitor import validate_execution_charts
from app.engines.index_lift_turn_guards import index_v_recovery_for_side
from app.engines.morning_premium_capture import counter_trend_entry_allowed
from app.engines.spot_direction import chart_blocks_side
from app.models.schemas import Side, SpotChart, SymbolSnapshot
from tests.mock_defaults import settings_mock

IST = ZoneInfo("Asia/Kolkata")
EARLY = datetime(2026, 12, 7, 9, 20, tzinfo=IST)
LATER = datetime(2026, 12, 7, 11, 40, tzinfo=IST)

# side, symbol, hi, lo, turned spot, first extreme, chart direction against the side
CASES = [
    pytest.param("CALL", "NIFTY", 26000.0, 25800.0, 25910.0, "high", "BEARISH", id="CE"),
    pytest.param("PUT", "NIFTY", 26000.0, 25800.0, 25890.0, "low", "BULLISH", id="PE"),
]


@pytest.fixture(autouse=True)
def _clean_tape():
    saved = dict(ith._session_extremes)
    ith._session_extremes.clear()
    yield
    ith._session_extremes.clear()
    ith._session_extremes.update(saved)


def _tape(symbol, hi, lo, first):
    hi_at, lo_at = (EARLY, LATER) if first == "high" else (LATER, EARLY)
    ith._session_extremes[symbol] = {
        "date": EARLY.date(), "open": hi, "hi": hi, "lo": lo, "last": lo,
        "fromCashOpen": True, "hiAt": hi_at, "loAt": lo_at,
    }


def _chart(spot, direction):
    return SpotChart(
        direction=direction, spot=spot, trendStrength=80.0,
        momentum5Pct=0.0, momentum10Pct=0.0, momentum15Pct=0.01 if direction == "BEARISH" else -0.01,
        rsi=50.0,
    )


def _snap(symbol, spot, direction):
    return SymbolSnapshot(
        symbol=symbol, timestamp="2026-12-07T13:17:00+05:30", marketPhase="LIVE_MARKET",
        dataAvailable=True, tradeQualityScore=90, spot=spot, spotChart=_chart(spot, direction),
    )


def _metrics(hi, lo, spot):
    return {"sessionHigh": hi, "sessionLow": lo, "spot": spot,
            "rallyPoints": spot - lo, "slidePoints": hi - spot}


# ---------------- shared helper


@pytest.mark.parametrize("side,symbol,hi,lo,spot,first,_dir", CASES)
def test_helper_true_when_index_turned(side, symbol, hi, lo, spot, first, _dir):
    _tape(symbol, hi, lo, first)
    with patch("app.engines.index_lift_turn_guards.index_rally_metrics", return_value=_metrics(hi, lo, spot)):
        ok, meta = index_v_recovery_for_side(
            symbol, side, _snap(symbol, spot, _dir), enabled_key="chart_live_v_recovery_bypass_enabled",
            settings=settings_mock(),
        )
    assert ok is True
    assert meta["waiver"] == f"index_v_recovery_{side.lower()}_ok"


@pytest.mark.parametrize("side,symbol,hi,lo,spot,first,_dir", CASES)
def test_helper_false_on_wrong_order_or_switch_off(side, symbol, hi, lo, spot, first, _dir):
    snap = _snap(symbol, spot, _dir)
    with patch("app.engines.index_lift_turn_guards.index_rally_metrics", return_value=_metrics(hi, lo, spot)):
        _tape(symbol, hi, lo, "low" if first == "high" else "high")
        assert index_v_recovery_for_side(
            symbol, side, snap, enabled_key="chart_live_v_recovery_bypass_enabled", settings=settings_mock(),
        )[0] is False
        _tape(symbol, hi, lo, first)
        for key in ("chart_live_v_recovery_bypass_enabled", "counter_trend_v_recovery_bypass_enabled"):
            assert index_v_recovery_for_side(
                symbol, side, snap, enabled_key=key, settings=settings_mock(**{key: False}),
            )[0] is False
        ith._session_extremes.clear()
        assert index_v_recovery_for_side(
            symbol, side, snap, enabled_key="chart_live_v_recovery_bypass_enabled", settings=settings_mock(),
        )[0] is False


def test_helper_ignores_lift_turn_switch():
    """Each filter has its own switch — turning off the lift-turn waiver leaves this one on."""
    _tape("NIFTY", 26000.0, 25800.0, "high")
    with patch("app.engines.index_lift_turn_guards.index_rally_metrics",
               return_value=_metrics(26000.0, 25800.0, 25910.0)):
        ok, _ = index_v_recovery_for_side(
            "NIFTY", "CALL", _snap("NIFTY", 25910.0, "BEARISH"),
            enabled_key="chart_live_v_recovery_bypass_enabled",
            settings=settings_mock(index_lift_turn_v_recovery_waiver_enabled=False),
        )
    assert ok is True


# ---------------- live chart filter


@pytest.mark.parametrize("side,symbol,hi,lo,spot,first,direction", CASES)
def test_exec_live_chart_lifted_only_with_bypass(side, symbol, hi, lo, spot, first, direction):
    chart = _chart(spot, direction)
    passed, reason, _ = validate_execution_charts(Side(side), chart)
    assert passed is False
    assert reason == ("exec_chart_live_bearish_no_calls" if side == "CALL" else "exec_chart_live_bullish_no_puts")
    passed, reason, _ = validate_execution_charts(Side(side), chart, index_v_recovery_bypass=True)
    assert "chart_live" not in reason and "chart_bearish" not in reason and "chart_bullish" not in reason


@pytest.mark.parametrize("side,symbol,hi,lo,spot,first,direction", CASES)
def test_pretrade_chart_direction_lifted_by_turn(side, symbol, hi, lo, spot, first, direction):
    chart = _chart(spot, direction)
    assert chart_blocks_side(side, chart)[0] is True
    assert chart_blocks_side(side, chart, index_turn_bypass=True) == (False, "ok")


# ---------------- counter-trend filter


def _ct(side, snap, *, turned, hard=False):
    with (
        patch("app.engines.index_confirmed_local_base.index_confirmed_local_base", return_value=False),
        patch("app.engines.local_base_chart_bypass.local_base_ichimoku_bypass_for_snap", return_value=False),
        patch("app.engines.local_base_chart_bypass.local_base_overrides_side_bias", return_value=False),
        patch("app.engines.aligned_side_guard.breadth_hard_blocks_side", return_value=(hard, "hard")),
        patch("app.engines.morning_premium_capture._market_opposes_side", return_value=True),
        patch(
            "app.engines.index_lift_turn_guards.index_v_recovery_for_side",
            return_value=(turned, {}),
        ) as helper,
    ):
        out = counter_trend_entry_allowed(side, snap)
    return out, helper


@pytest.mark.parametrize("side,symbol,hi,lo,spot,first,direction", CASES)
def test_counter_trend_allows_turned_side(side, symbol, hi, lo, spot, first, direction):
    snap = _snap(symbol, spot, direction)
    assert _ct(side, snap, turned=False)[0] is False
    allowed, helper = _ct(side, snap, turned=True)
    assert allowed is True
    assert helper.call_args.kwargs["enabled_key"] == "counter_trend_v_recovery_bypass_enabled"


@pytest.mark.parametrize("side,symbol,hi,lo,spot,first,direction", CASES)
def test_counter_trend_hard_breadth_block_still_wins(side, symbol, hi, lo, spot, first, direction):
    allowed, helper = _ct(side, _snap(symbol, spot, direction), turned=True, hard=True)
    assert allowed is False
    helper.assert_not_called()


def test_settings_defaults():
    from app.config import Settings

    s = Settings()
    assert s.chart_live_v_recovery_bypass_enabled is True
    assert s.counter_trend_v_recovery_bypass_enabled is True
