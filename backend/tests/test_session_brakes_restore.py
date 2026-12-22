"""Mid-session restart: safety brakes re-armed from today's persisted trades (CE + PE).

Before: every brake below lived only in memory, so a restart silently LOOSENED them — the
bot could re-buy the strike that just stopped out, forget a loss streak, or re-anchor the
profit lock on the current (given-back) PnL. Replay uses the real close times, so a
cooldown resumes with its remaining time only and an expired one stays expired.
"""

from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest

from app.config import get_settings
from app.engines import capital_allocator, explosion_profit
from app.engines.chop_day_guards import reset_session_guards
from app.engines.confidence_hold import reset_confidence_hold_state
from app.engines.directional_lock import _session_locked_side, reset_directional_lock
from app.engines.explosion_profit import explosion_in_cooldown
from app.engines.instrument_cooldown import (
    instrument_entries_today,
    instrument_in_cooldown,
    record_instrument_close,
)
from app.engines.session_brakes_restore import restore_session_brakes
from app.engines.symbol_cooldown import (
    entry_score_penalty,
    requires_breadth_alignment,
    reset_symbol_cooldowns,
    symbol_in_cooldown,
)
from app.engines.whipsaw_guards import _last_close_by_symbol, reset_whipsaw_guards
from app.models.schemas import AutoTraderState, PaperTrade, Side, StrategyType
from app.process_info import process_status, record_startup_restore

IST = ZoneInfo("Asia/Kolkata")
SIDES = [Side.CALL, Side.PUT]


def _reset_all():
    reset_symbol_cooldowns()  # also clears instrument cooldowns
    reset_whipsaw_guards()
    reset_confidence_hold_state()
    reset_session_guards()
    reset_directional_lock()
    explosion_profit._explosion_stop_at.clear()
    explosion_profit._explosion_stop_cooldown_sec.clear()
    capital_allocator.reset_session_profit_gate()


@pytest.fixture(autouse=True)
def _clean():
    now = datetime.now(IST)
    if now.hour == 0 and now.minute < 45:
        pytest.skip("replay windows would straddle IST midnight")
    _reset_all()
    yield
    _reset_all()


def _trade(
    tid: str,
    side: Side,
    *,
    opened_min_ago: float,
    closed_min_ago: float | None,
    pnl: float = 0.0,
    exit_reason: str = "",
    strike: float = 25950.0,
    symbol: str = "NIFTY",
    strategy: StrategyType = StrategyType.SCALP,
) -> PaperTrade:
    now = datetime.now(IST)
    closed = closed_min_ago is not None
    return PaperTrade(
        id=tid,
        symbol=symbol,
        side=side,
        strike=strike,
        entryPremium=100.0,
        lots=1,
        pnlInr=pnl,
        openedAt=now - timedelta(minutes=opened_min_ago),
        status="CLOSED" if closed else "OPEN",
        exitReason=exit_reason or None,
        strategyType=strategy,
        closedAt=(now - timedelta(minutes=closed_min_ago)) if closed else None,
        sessionDate=now.strftime("%Y-%m-%d"),
    )


def _state(closed=(), open_=()) -> AutoTraderState:
    state = AutoTraderState()
    state.closedPaperTrades = list(closed)
    state.openPaperTrades = list(open_)
    return state


def _remaining(reason: str) -> int:
    return int(reason.rsplit("_", 1)[1].rstrip("s"))


@pytest.mark.parametrize("side", SIDES)
def test_strike_loss_cooldown_resumes_with_remaining_time_ce_pe(side):
    """Scalp stop-out 2 min before the restart: same strike stays blocked, ~13 min left."""
    loss = _trade("t1", side, opened_min_ago=10, closed_min_ago=2, pnl=-4000,
                  exit_reason="simple_stop_loss")
    assert instrument_in_cooldown("NIFTY", side, 25950.0)[0] is False  # amnesia

    restore_session_brakes(_state(closed=[loss]))

    blocked, reason = instrument_in_cooldown("NIFTY", side, 25950.0)
    scalp_cd = int(get_settings().scalp_instrument_loss_cooldown_seconds)
    assert blocked is True
    assert scalp_cd - 125 <= _remaining(reason) <= scalp_cd - 115


@pytest.mark.parametrize("side", SIDES)
def test_expired_cooldown_stays_expired_after_replay_ce_pe(side):
    """Replay must not hand out a FRESH cooldown for an old loss."""
    old = _trade("t1", side, opened_min_ago=40, closed_min_ago=30, pnl=-4000,
                 exit_reason="simple_stop_loss")

    legacy = get_settings().model_copy(update={"symbol_loss_gates_require_daily_loss_stop": False})
    with patch("app.engines.symbol_cooldown.get_settings", return_value=legacy):
        restore_session_brakes(_state(closed=[old]))

        assert instrument_in_cooldown("NIFTY", side, 25950.0)[0] is False
        assert symbol_in_cooldown("NIFTY")[0] is False
        # ...but the loss streak (re-entry quality brake) is remembered (any-loss mode;
        # by default it only arms past the 25 % daily loss stop).
        assert requires_breadth_alignment("NIFTY") is True
        assert entry_score_penalty("NIFTY") == get_settings().reentry_score_penalty_per_loss


@pytest.mark.parametrize("side", SIDES)
def test_explosion_loss_blocks_strike_and_explosion_reentry_ce_pe(side):
    stop = _trade("t1", side, opened_min_ago=6, closed_min_ago=1, pnl=-9000,
                  exit_reason="explosion_stop_loss", strategy=StrategyType.EXPLOSIVE)

    summary = restore_session_brakes(_state(closed=[stop]))

    assert summary["explosionStops"] == 1
    assert explosion_in_cooldown("NIFTY") is True
    assert instrument_in_cooldown("NIFTY", side, 25950.0)[0] is True  # 4h explosion lock


@pytest.mark.parametrize("side", SIDES)
def test_per_strike_daily_entry_cap_counts_open_and_closed_ce_pe(side):
    trades = [
        _trade("a", side, opened_min_ago=30, closed_min_ago=25, pnl=500,
               exit_reason="simple_trail_profit_lock"),
        _trade("b", side, opened_min_ago=20, closed_min_ago=18, pnl=700,
               exit_reason="simple_trail_profit_lock"),
    ]
    still_open = _trade("c", side, opened_min_ago=3, closed_min_ago=None)
    other_side = Side.PUT if side == Side.CALL else Side.CALL

    restore_session_brakes(_state(closed=trades, open_=[still_open]))

    assert instrument_entries_today("NIFTY", side, 25950.0) == 3
    assert instrument_entries_today("NIFTY", other_side, 25950.0) == 0


@pytest.mark.parametrize("side", SIDES)
def test_opposite_side_memory_uses_real_close_time_ce_pe(side):
    close = _trade("t1", side, opened_min_ago=9, closed_min_ago=4, pnl=-1500,
                   exit_reason="simple_stop_loss")

    restore_session_brakes(_state(closed=[close]))

    last = _last_close_by_symbol["NIFTY"]
    assert last["side"] == side.value
    assert last["at"] == close.closedAt


@pytest.mark.parametrize("side", SIDES)
def test_last_traded_side_restored_when_lock_enabled_ce_pe(side):
    first = Side.PUT if side == Side.CALL else Side.CALL
    trades = [
        _trade("a", first, opened_min_ago=20, closed_min_ago=15, pnl=100,
               exit_reason="simple_trail_profit_lock"),
        _trade("b", side, opened_min_ago=10, closed_min_ago=5, pnl=100,
               exit_reason="simple_trail_profit_lock"),
    ]
    on = SimpleNamespace(directional_side_lock_enabled=True)
    with patch("app.engines.directional_lock.get_settings", return_value=on):
        restore_session_brakes(_state(closed=trades))
    assert _session_locked_side["NIFTY"] == side.value


@pytest.mark.parametrize("side", SIDES)
def test_replay_never_shortens_a_longer_live_cooldown_ce_pe(side):
    record_instrument_close("NIFTY", side, 25950.0, -9000, "explosion_stop_loss",
                            strategy_type="EXPLOSIVE")  # 4h lock, live
    before = _remaining(instrument_in_cooldown("NIFTY", side, 25950.0)[1])
    small = _trade("t1", side, opened_min_ago=5, closed_min_ago=1, pnl=200,
                   exit_reason="simple_trail_profit_lock")

    restore_session_brakes(_state(closed=[small]))

    after = _remaining(instrument_in_cooldown("NIFTY", side, 25950.0)[1])
    assert after >= before - 2


def test_profit_peak_restored_not_reanchored_on_given_back_pnl():
    """+30k, +20k (peak 50k) then -15k -> 35k: lock must still remember the 50k peak."""
    trades = [
        _trade("a", Side.CALL, opened_min_ago=60, closed_min_ago=55, pnl=30000),
        _trade("b", Side.PUT, opened_min_ago=50, closed_min_ago=45, pnl=20000),
        _trade("c", Side.CALL, opened_min_ago=30, closed_min_ago=20, pnl=-15000),
    ]
    summary = restore_session_brakes(_state(closed=trades))

    assert summary["profitPeak"]["bestPnlInr"] == 50000
    assert capital_allocator._best_pnl == 50000


def test_profit_peak_applies_live_flat_reanchor_rule():
    """Same live rule: flat and gave back > 1/3 of the peak -> re-anchor (50k -> 30k)."""
    trades = [
        _trade("a", Side.PUT, opened_min_ago=60, closed_min_ago=55, pnl=50000),
        _trade("b", Side.CALL, opened_min_ago=30, closed_min_ago=20, pnl=-20000),
    ]
    summary = restore_session_brakes(_state(closed=trades))
    assert summary["profitPeak"]["bestPnlInr"] == 30000


def test_profit_peak_never_lowers_live_peak():
    capital_allocator._session_date = datetime.now(IST).strftime("%Y-%m-%d")
    capital_allocator._best_pnl = 80000.0
    trades = [_trade("a", Side.CALL, opened_min_ago=30, closed_min_ago=20, pnl=10000)]
    restore_session_brakes(_state(closed=trades))
    assert capital_allocator._best_pnl == 80000.0


def test_yesterdays_trades_and_empty_state_are_noops():
    old = _trade("y", Side.CALL, opened_min_ago=60 * 26, closed_min_ago=60 * 25.5,
                 pnl=-9000, exit_reason="simple_stop_loss")
    summary = restore_session_brakes(_state(closed=[old]))
    assert summary["closesReplayed"] == 0
    assert summary["entriesReplayed"] == 0
    assert requires_breadth_alignment("NIFTY") is False
    assert restore_session_brakes(_state())["closesReplayed"] == 0


def test_process_status_reports_start_time_and_restores():
    record_startup_restore("sessionBrakes", {"closesReplayed": 2})
    status = process_status()
    assert status["startedAt"]
    assert status["uptimeSeconds"] >= 0
    assert status["startupRestores"]["sessionBrakes"]["closesReplayed"] == 2


@pytest.mark.parametrize("side", SIDES)
def test_startup_state_load_rearms_brakes_from_trade_store_ce_pe(tmp_path, monkeypatch, side):
    """End-to-end: trade persisted by the store -> fresh process loads state -> brake armed."""
    from app.engines import auto_trader
    from app.services import trade_store

    monkeypatch.setattr(trade_store, "_store_dir", tmp_path)
    trade_store.reset_trade_store_cache()
    loss = _trade("persisted-1", side, opened_min_ago=8, closed_min_ago=2, pnl=-4000,
                  exit_reason="simple_stop_loss")
    trade_store.record_trade_opened(loss.model_copy(update={"status": "OPEN", "closedAt": None}))
    trade_store.record_trade_closed(loss)

    monkeypatch.setattr(auto_trader, "_auto_trader_state", AutoTraderState())
    monkeypatch.setattr(auto_trader, "_state_loaded", False)
    auto_trader._ensure_state_loaded()
    trade_store.reset_trade_store_cache()

    assert any(t.id == "persisted-1" for t in auto_trader._auto_trader_state.closedPaperTrades)
    assert instrument_in_cooldown("NIFTY", side, 25950.0)[0] is True
    assert instrument_entries_today("NIFTY", side, 25950.0) == 1
    assert process_status()["startupRestores"]["sessionBrakes"]["closesReplayed"] == 1


def test_call_steady_climb_entry_count_restored_after_restart():
    from app.engines import call_steady_climb as steady

    steady.reset_call_steady_climb_state()
    tagged = _trade("s1", Side.CALL, opened_min_ago=40, closed_min_ago=30, pnl=900,
                    exit_reason="simple_trail_profit_lock")
    tagged.entryContext = {"callSteadyClimbWaiver": {"active": True, "waivedGuards": ["x"]}}
    plain_put = _trade("p1", Side.PUT, opened_min_ago=20, closed_min_ago=None)

    summary = restore_session_brakes(_state(closed=[tagged], open_=[plain_put]))

    assert summary["callSteadyClimbEntries"] == 1
    assert steady.call_steady_climb_summary()["entriesToday"] == 1
    steady.reset_call_steady_climb_state()


def test_put_higher_low_rearm_entry_count_restored_after_restart():
    from app.engines import put_higher_low_rearm as rearm

    rearm.reset_put_higher_low_rearm()
    tagged = _trade("r1", Side.PUT, opened_min_ago=40, closed_min_ago=30, pnl=900,
                    exit_reason="simple_trail_profit_lock")
    tagged.entryContext = {"putHigherLowRearm": {"active": True, "low": 164.05}}
    plain_call = _trade("c1", Side.CALL, opened_min_ago=20, closed_min_ago=None)

    summary = restore_session_brakes(_state(closed=[tagged], open_=[plain_call]))

    assert summary["putHigherLowRearmEntries"] == 1
    assert rearm.put_higher_low_rearm_summary(get_settings())["entriesToday"] == 1
    rearm.reset_put_higher_low_rearm()
