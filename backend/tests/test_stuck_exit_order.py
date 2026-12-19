"""A live SELL that stays unfilled is cancelled and re-sent for what Upstox still holds;
an unreadable order book never aborts the exit pass for the other trades (CE + PE)."""

from __future__ import annotations

import asyncio
import time
from datetime import datetime
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

import pytest

from app.models.schemas import (
    AutoTraderState, Breadth, HeatmapStrike, MarketPhase, PaperTrade, Side, StrategyType, SymbolSnapshot,
)
from app.services.upstox import UpstoxError

IST = ZoneInfo("Asia/Kolkata")
KEYS = {Side.CALL: "NSE_FO|23150CE", Side.PUT: "NSE_FO|23150PE"}
SIDES = [Side.CALL, Side.PUT]


def _snap(ltp):
    return SymbolSnapshot(
        symbol="NIFTY", timestamp=datetime.now(IST), marketPhase=MarketPhase.LIVE_MARKET,
        dataAvailable=True, breadth=Breadth(score=50, bias="NEUTRAL", aligned=False),
        heatmap=[HeatmapStrike(strike=23150, callLtp=ltp, putLtp=ltp,
                               callInstrumentKey=KEYS[Side.CALL], putInstrumentKey=KEYS[Side.PUT])],
    )


def _trade(side, tid="t1", **ctx):
    return PaperTrade(
        id=tid, symbol="NIFTY", side=side, strike=23150, entryPremium=70.0, currentPremium=60.0,
        lots=1, openedAt=datetime.now(IST), strategyType=StrategyType.EXPLOSIVE,
        entryContext={"instrumentKey": KEYS[side], "lotSize": 65, "brokerOrderId": "B1",
                      "brokerQuantity": 65, "brokerSimulated": False, "executionMode": "LIVE",
                      "brokerEntryFillPremium": 70.0, **ctx},
    )


def _run(trades, *, fill, positions=None, cycles=1):
    import app.engines.auto_trader as at
    from app.config import get_settings

    state = AutoTraderState(openPaperTrades=list(trades))
    at._auto_trader_state = state
    at._state_loaded = True
    settings = get_settings().model_copy(update={
        "adaptive_exits_enabled": False, "edge_engine_enabled": False, "explosion_capture_mode": True,
        "enable_live_trading": True, "auto_trading_enabled": True,
        "paper_live_parity_enabled": False, "paper_trading": False,
    })
    client = MagicMock()
    client.cancel_order = AsyncMock(return_value={})
    client.get_positions = AsyncMock(return_value=positions or [])
    with (
        patch.object(at, "get_settings", return_value=settings),
        patch.object(at, "evaluate_explosion_exit", return_value=("stop_loss", -650.0)),
        patch.object(at, "find_existing_exit_order", return_value=None),
        patch.object(at, "place_exit_order", return_value={"order_id": "exit-2"}) as place,
        patch.object(at, "live_order_fill", side_effect=fill),
        patch.object(at, "simulate_exit_order",
                     new=AsyncMock(return_value={"order_id": "SIM", "fill_premium": 60.0})) as sim,
        patch.object(at.trade_store, "record_trade_closed"),
        patch.object(at.trade_store, "record_trade_mark"),
        patch("app.services.trade_store.record_trade_report"),
        patch("app.engines.snapshot_lag_analyzer.build_trade_close_report", return_value={}),
        patch("app.engines.session_close_guard.live_session_close_force_exit_applies", return_value=False),
    ):
        for _ in range(cycles):
            asyncio.run(at.process_exits_only({"NIFTY": _snap(60.0)}, client=client))
    return state, client, place, sim


OPEN = {"status": "open", "averagePrice": 0.0, "filledQuantity": 0.0}
DONE = {"status": "complete", "averagePrice": 60.0, "filledQuantity": 65.0}


@pytest.mark.parametrize("side", SIDES)
def test_unreadable_order_book_does_not_block_other_trades(side):
    stuck = _trade(side, "stuck", brokerExitOrderId="X1", brokerExitReason="stop_loss")
    other = _trade(side, "other")

    async def fill(_client, oid):
        if oid == "X1":
            raise UpstoxError("rate limited")
        return DONE

    state, _c, place, _s = _run([stuck, other], fill=fill)
    assert stuck.status == "OPEN"
    assert other.status == "CLOSED"
    assert place.call_count == 1


@pytest.mark.parametrize("side", SIDES)
def test_recent_pending_exit_waits(side):
    t = _trade(side, brokerExitOrderId="X1", exitOrderPendingSince=time.time() - 5)
    _state, client, place, _s = _run([t], fill=lambda *_a: OPEN)
    assert t.status == "OPEN"
    assert client.cancel_order.await_count == 0
    assert t.entryContext["brokerExitOrderId"] == "X1"


@pytest.mark.parametrize("side", SIDES)
@pytest.mark.parametrize("status", ["open", ""])
def test_stuck_exit_cancelled_then_resent_for_held_qty(side, status):
    t = _trade(side, brokerExitOrderId="X1", exitOrderPendingSince=time.time() - 40)
    rows = [{"instrument_token": KEYS[side], "quantity": 65}]
    by_id = {"X1": {**OPEN, "status": status}, "exit-2": DONE}
    _state, client, place, sim = _run([t], fill=lambda _c, oid: by_id[oid], positions=rows, cycles=2)
    client.cancel_order.assert_awaited_once_with("X1")
    assert t.entryContext["exitResendCount"] == 1
    assert place.call_count == 1
    assert t.entryContext["brokerQuantity"] == 65
    assert t.entryContext["exitBrokerCheck"]["reason"] == "exit_resend_after_stuck_order"
    assert t.status == "CLOSED"
    assert sim.await_count == 0


@pytest.mark.parametrize("side", SIDES)
def test_stuck_exit_already_flat_never_sells_again(side):
    t = _trade(side, brokerExitOrderId="X1", exitOrderPendingSince=time.time() - 40)
    _state, client, place, sim = _run([t], fill=lambda *_a: OPEN, positions=[], cycles=2)
    assert client.cancel_order.await_count == 1
    assert place.call_count == 0
    assert sim.await_count == 1
    assert t.status == "CLOSED"
    assert t.entryContext["brokerExitSimulated"] is True


@pytest.mark.parametrize("side", SIDES)
def test_rejected_exit_resend_checks_held_qty(side):
    t = _trade(side, brokerExitOrderId="X1")
    rows = [{"instrument_token": KEYS[side], "quantity": 65}]
    by_id = {"X1": {"status": "rejected", "averagePrice": 0.0, "filledQuantity": 0.0}, "exit-2": DONE}
    _state, _client, place, _s = _run([t], fill=lambda _c, oid: by_id[oid], positions=rows, cycles=2)
    assert place.call_count == 1
    assert t.entryContext["exitBrokerCheck"]["brokerHeldQty"] == 65
    assert t.status == "CLOSED"
