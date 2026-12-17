"""Wide trailing exit — post-open explosion trades hold profit exits until −25% from a +30% peak.

Paired CALL + PUT cases: the rule is premium based, so both sides must behave identically.
"""

import asyncio
from datetime import datetime
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest

from app.config import Settings
from app.engines import wide_trail_exit as wte
from app.engines.replay_clock import install_replay_minutes, restore_replay_minutes
from app.models.schemas import (
    AutoTraderState,
    Breadth,
    HeatmapStrike,
    MarketPhase,
    PaperTrade,
    Side,
    StrategyType,
    SymbolSnapshot,
)
from tests.mock_defaults import settings_mock

IST = ZoneInfo("Asia/Kolkata")
NOW = datetime(2026, 12, 16, 12, 0, tzinfo=IST)
SIDES = [Side.CALL, Side.PUT]


# Captured at import (collection), before conftest's per-test pass-through patch.
_REAL_APPLY = wte.apply_wide_trail_exit


@pytest.fixture(autouse=True)
def _real_hook(monkeypatch):
    # conftest makes the hook a pass-through for the rest of the suite.
    monkeypatch.setattr(wte, "apply_wide_trail_exit", _REAL_APPLY)


def _trade(side, *, entry=100.0, peak=None, opened=(11, 0), strategy=StrategyType.EXPLOSIVE, ctx=None):
    return PaperTrade(
        id=f"wt-{side.value}",
        symbol="NIFTY",
        side=side,
        strike=24000,
        entryPremium=entry,
        lots=2,
        openedAt=datetime(2026, 12, 16, opened[0], opened[1], tzinfo=IST),
        strategyType=strategy,
        maxLtp=peak,
        entryContext=dict(ctx or {"explosionTier": "ELITE"}),
    )


ON = dict(wide_trail_exit_enabled=True)


def _apply(trade, ltp, reason, pnl=0.0, settings=None, evp=None):
    return wte.apply_wide_trail_exit(
        trade,
        market_ltp=ltp,
        eval_premium=ltp if evp is None else evp,
        exit_reason=reason,
        pnl=pnl,
        lot_mult=65,
        settings=settings or Settings(**ON),
        now=NOW,
    )


def test_defaults():
    s = Settings()
    # OFF by default since Dec 17 (owner's call); the logic tests below switch it on.
    assert s.wide_trail_exit_enabled is False
    assert (s.wide_trail_exit_arm_pct, s.wide_trail_exit_giveback_pct) == (30.0, 25.0)
    assert s.wide_trail_exit_start_hm == "09:45"


# --- before the +30% arm: profit-taking exits are held while in profit -----------------------

@pytest.mark.parametrize("side", SIDES)
@pytest.mark.parametrize("reason", [
    "explosion_tp_rung_floor",
    "explosion_profit_ladder_peak_keep",
    "explosion_runner_profit_guard",
    "explosion_stage_runner_hole_take",
    "explosion_trail_sl",
    "adaptive_trail_sl",
    "explosion_micro_profit_lock",
    "edge_momentum_exhaustion",
])
def test_profit_exit_held_before_arm(side, reason):
    t = _trade(side, peak=115.0)  # +15% peak, not armed
    out = _apply(t, 104.0, reason, pnl=520.0)
    assert out == (None, 0.0)
    wt = t.entryContext["wideTrail"]
    assert wt["armed"] is False and wt["heldBack"] == 1
    assert wt["lastHeldBack"]["reason"] == reason


@pytest.mark.parametrize("side", SIDES)
@pytest.mark.parametrize("reason", [
    "explosion_planned_stop_hit",
    "adaptive_stop_loss",
    "explosion_stop_loss",
    "explosion_never_green_hard_stop",
    "explosion_failed_launch",
    "explosion_emergency_stop",
    "live_session_market_close",
    "broker_reconcile_flat",
    "user_stop_ghost_open",
])
def test_risk_exits_never_held(side, reason):
    # Even in profit / armed, risk and session exits go through untouched.
    t = _trade(side, peak=150.0)
    assert _apply(t, 140.0, reason, pnl=1.0) == (reason, 1.0)


@pytest.mark.parametrize("side", SIDES)
def test_profit_exit_at_or_below_entry_not_held(side):
    # Only in-profit exits are held: at/below entry every existing exit still fires.
    t = _trade(side, peak=112.0)
    assert _apply(t, 99.0, "explosion_peak_fade_breakeven", pnl=-130.0) == (
        "explosion_peak_fade_breakeven", -130.0,
    )
    assert _apply(t, 100.0, "explosion_tp_rung_floor", pnl=0.0) == ("explosion_tp_rung_floor", 0.0)


@pytest.mark.parametrize("side", SIDES)
def test_no_exit_stays_no_exit_before_arm(side):
    t = _trade(side, peak=125.0)
    assert _apply(t, 110.0, None) == (None, 0.0)


# --- armed: hold above the floor, exit at −25% from the peak ---------------------------------

@pytest.mark.parametrize("side", SIDES)
def test_armed_holds_profit_exit_above_floor(side):
    t = _trade(side, peak=200.0)  # armed; floor 150
    assert _apply(t, 160.0, "explosion_profit_ladder_peak_keep", pnl=7800.0) == (None, 0.0)
    wt = t.entryContext["wideTrail"]
    assert wt["armed"] is True and wt["floor"] == 150.0 and wt["peak"] == 200.0


@pytest.mark.parametrize("side", SIDES)
def test_armed_exits_at_floor_even_without_other_exit(side):
    t = _trade(side, peak=200.0)
    reason, pnl = _apply(t, 150.0, None)
    assert reason == wte.WIDE_TRAIL_REASON
    assert pnl == (150.0 - 100.0) * 2 * 65
    assert t.entryContext["wideTrail"]["exit"] == wte.WIDE_TRAIL_REASON


@pytest.mark.parametrize("side", SIDES)
def test_armed_floor_replaces_profit_exit_reason(side):
    t = _trade(side, peak=200.0)
    reason, _ = _apply(t, 140.0, "explosion_tp_rung_floor", pnl=1.0)
    assert reason == wte.WIDE_TRAIL_REASON


@pytest.mark.parametrize("side", SIDES)
def test_arms_exactly_at_plus_30(side):
    t = _trade(side, peak=130.0)
    assert _apply(t, 120.0, "explosion_tp_rung_floor") == (None, 0.0)  # floor 97.5
    assert t.entryContext["wideTrail"]["armed"] is True
    t2 = _trade(side, peak=129.9)
    _apply(t2, 120.0, "explosion_tp_rung_floor")
    assert t2.entryContext["wideTrail"]["armed"] is False


@pytest.mark.parametrize("side", SIDES)
def test_live_ltp_above_stored_peak_counts(side):
    t = _trade(side, peak=120.0)
    _apply(t, 135.0, None)
    assert t.entryContext["wideTrail"]["armed"] is True
    assert t.entryContext["wideTrail"]["peak"] == 135.0


@pytest.mark.parametrize("side", SIDES)
def test_configurable_arm_and_giveback(side):
    s = Settings(wide_trail_exit_arm_pct=20.0, wide_trail_exit_giveback_pct=10.0, **ON)
    t = _trade(side, peak=125.0)
    reason, _ = _apply(t, 112.0, None, settings=s)  # armed at +20%, floor 112.5
    assert reason == wte.WIDE_TRAIL_REASON


# --- scope ------------------------------------------------------------------------------------

@pytest.mark.parametrize("side", SIDES)
def test_open_book_trades_untouched(side):
    t = _trade(side, peak=115.0, opened=(9, 44))
    assert _apply(t, 104.0, "explosion_tp_rung_floor", pnl=520.0) == ("explosion_tp_rung_floor", 520.0)
    assert "wideTrail" not in t.entryContext


@pytest.mark.parametrize("side", SIDES)
def test_applies_from_0945(side):
    t = _trade(side, peak=115.0, opened=(9, 45))
    assert _apply(t, 104.0, "explosion_tp_rung_floor", pnl=520.0) == (None, 0.0)


@pytest.mark.parametrize("side", SIDES)
def test_non_explosion_trades_untouched(side):
    t = _trade(side, peak=115.0, strategy=StrategyType.SCALP)
    assert _apply(t, 104.0, "explosion_tp_rung_floor", pnl=5.0) == ("explosion_tp_rung_floor", 5.0)


@pytest.mark.parametrize("side", SIDES)
def test_kill_switch(side):
    t = _trade(side, peak=200.0)
    s = Settings(wide_trail_exit_enabled=False)
    assert _apply(t, 104.0, "explosion_tp_rung_floor", pnl=5.0, settings=s) == ("explosion_tp_rung_floor", 5.0)
    assert _apply(t, 140.0, None, settings=s) == (None, 0.0)


def test_reason_classifier():
    assert wte.is_profit_taking_reason("explosion_tp_rung_between_fade")
    assert wte.is_profit_taking_reason("explosion_profit_ladder_multiple_fast_fade")
    assert not wte.is_profit_taking_reason("explosion_barely_green_stop")
    assert not wte.is_profit_taking_reason("explosion_no_progress")
    assert not wte.is_profit_taking_reason("")
    assert not wte.is_profit_taking_reason(None)


def test_summary_for_status_page():
    s = wte.wide_trail_exit_summary(Settings())
    assert s == {
        "enabled": False, "armPct": 30.0, "givebackPct": 25.0, "appliesFrom": "09:45",
        "strategy": "EXPLOSIVE", "reasons": [wte.WIDE_TRAIL_REASON],
    }


def test_suite_default_is_pass_through():
    # Outside this file conftest replaces the hook; here the fixture restored the real one.
    assert wte.apply_wide_trail_exit is _REAL_APPLY


# --- wired into the open-trade exit loop -------------------------------------------------------

def _snap(call_ltp, put_ltp):
    return SymbolSnapshot(
        symbol="NIFTY",
        timestamp=datetime.now(IST),
        marketPhase=MarketPhase.LIVE_MARKET,
        dataAvailable=True,
        breadth=Breadth(score=50, bias="NEUTRAL", aligned=False),
        heatmap=[HeatmapStrike(
            strike=24000, callLtp=call_ltp, putLtp=put_ltp,
            callInstrumentKey="NSE_FO|12345", putInstrumentKey="NSE_FO|67890",
        )],
    )


def _loop_settings(**kw):
    return settings_mock(
        adaptive_exits_enabled=False,
        explosion_capture_mode=True,
        swing_trading_enabled=False,
        enable_live_trading=False,
        paper_live_parity_enabled=False,
        paper_trading=True,
        auto_trading_enabled=True,
        edge_engine_enabled=False,
        live_session_close_force_exit_enabled=False,
        **kw,
    )


def _run_loop(trade, ltp, settings):
    from app.engines.auto_trader import _process_open_trades

    state = AutoTraderState(openPaperTrades=[trade])
    snap = _snap(ltp, ltp)
    key = "NSE_FO|12345" if trade.side == Side.CALL else "NSE_FO|67890"
    trade.entryContext["instrumentKey"] = key
    token = install_replay_minutes(lambda: 12 * 60)
    try:
        with patch("app.engines.auto_trader.get_settings", return_value=settings), \
             patch("app.engines.auto_trader._risk_engine"), \
             patch("app.engines.auto_trader.evaluate_explosion_exit",
                   return_value=("explosion_tp_rung_floor", 650.0)), \
             patch("app.engines.auto_trader.trade_store"), \
             patch("app.engines.auto_trader._checkpoint_open_trade_if_due"), \
             patch("app.engines.auto_trader.should_simulate_slippage", return_value=False), \
             patch("app.engines.auto_trader.exit_premium_for_trade", side_effect=lambda _t, p: p), \
             patch("app.engines.auto_trader._mark_open_trade_ltp", side_effect=lambda t, p, **_k: p), \
             patch("app.engines.snapshot_fast.get_ltp", return_value=None, create=True):
            asyncio.run(_process_open_trades(state, {"NIFTY": snap}, None))
    finally:
        restore_replay_minutes(token)
    return trade


@pytest.mark.parametrize("side", SIDES)
def test_loop_holds_profit_exit_when_on(side):
    t = _run_loop(_trade(side, peak=115.0), 105.0, _loop_settings(**ON))
    assert t.status == "OPEN"
    assert t.entryContext["wideTrail"]["heldBack"] == 1


@pytest.mark.parametrize("side", SIDES)
def test_loop_unchanged_when_off(side):
    t = _run_loop(_trade(side, peak=115.0), 105.0, _loop_settings(wide_trail_exit_enabled=False))
    assert t.status == "CLOSED"
    assert t.exitReason == "explosion_tp_rung_floor"


@pytest.mark.parametrize("side", SIDES)
def test_default_settings_pass_profit_exits_through(side):
    # Wide trail off by default: a profit exit before +30 % is acted on, not held (CE + PE).
    t = _trade(side, peak=115.0)
    reason, _ = _apply(t, 105.0, "explosion_tp_rung_floor", 650.0, settings=Settings())
    assert reason == "explosion_tp_rung_floor"
    assert "heldBack" not in (t.entryContext.get("wideTrail") or {})
