"""A live buy tracked before its fill was confirmed must never be sold blind (#1058 follow-up).

#1058 tracks an entry whose cancel could not be confirmed. Two holes in that path:
  1. the order later ends cancelled/rejected with nothing bought → the trade stayed
     open and its exit sold an option we never held;
  2. the order ends cancelled after a partial fill → the exit sold the full ordered
     quantity, more than we hold.
Exits stay blocked until the broker reports how much was bought. CE + PE paired.
"""

from __future__ import annotations

import asyncio
from datetime import datetime
from typing import Any
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest

from app.config import Settings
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
from app.services.order_executor import pending_entry_resolution
from app.services.upstox import UpstoxError
from tests.mock_defaults import settings_mock

IST = ZoneInfo("Asia/Kolkata")

# (symbol, side, strike, lot size, ordered qty, instrument key)
LEGS = [
    ("SENSEX", Side.CALL, 84700.0, 20, 40, "BSE_FO|825247"),
    ("NIFTY", Side.PUT, 25800.0, 65, 130, "NSE_FO|40001"),
]
IDS = ["CE", "PE"]


class _Broker:
    """Order book with one scripted entry order; records every sell and cancel."""

    def __init__(self, status: str, avg: float = 0.0, filled: float = 0.0, error: bool = False):
        self.status, self.avg, self.filled, self.error = status, avg, filled, error
        self.sells: list[dict[str, Any]] = []
        self.cancels = 0

    async def get_order_book(self) -> list[dict[str, Any]]:
        if self.error:
            raise UpstoxError("order book 500")
        rows = [{"order_id": "BUY1", "status": self.status,
                 "average_price": self.avg, "filled_quantity": self.filled}]
        for i, s in enumerate(self.sells):
            rows.append({"order_id": f"SELL{i}", "status": "complete",
                         "average_price": 100.0, "filled_quantity": s["quantity"]})
        return rows

    async def cancel_order(self, order_id: str) -> dict:
        self.cancels += 1
        return {"order_id": order_id}

    async def place_order(self, payload: dict[str, Any]) -> dict[str, Any]:
        self.sells.append(payload)
        return {"order_id": f"SELL{len(self.sells) - 1}"}

    async def get_positions(self) -> list:
        return []


def _trade(sym, side, strike, lot, qty, key) -> PaperTrade:
    return PaperTrade(
        id=f"pend-{sym}-{side.value}",
        symbol=sym,
        side=side,
        strike=strike,
        entryPremium=200.0,
        currentPremium=200.0,
        lots=qty // lot,
        openedAt=datetime.now(IST),
        strategyType=StrategyType.EXPLOSIVE,
        entryContext={
            "brokerOrderId": "BUY1",
            "brokerQuantity": qty,
            "lotSize": lot,
            "instrumentKey": key,
            "brokerSimulated": False,
            "brokerEntryFillPending": True,
            "executionMode": "LIVE",
        },
    )


def _resolve(broker, trade, settings=None):
    from app.engines import auto_trader as at

    state = AutoTraderState()
    state.openPaperTrades = [trade]
    s = settings or settings_mock(enable_live_trading=True, auto_trading_enabled=True)
    with patch("app.services.trade_store.record_trade_closed", lambda *a, **k: True), patch(
        "app.services.trade_store.record_trade_mark", lambda *a, **k: None
    ):
        ok = asyncio.run(at._resolve_pending_live_entry(state, trade, dict(trade.entryContext), broker, s))
    return ok, state


# ------------------------------------------------------------------ resolution table


@pytest.mark.parametrize("status,avg,filled,want", [
    ("complete", 460.25, 20, "filled"),
    ("cancelled", 480.0, 20, "filled"),     # partial fill, rest cancelled
    ("rejected", 0.0, 0, "never_filled"),
    ("cancelled", 0.0, 0, "never_filled"),
    ("open", 0.0, 0, "wait"),
    ("open", 470.0, 20, "wait"),            # partly bought, rest may still fill
    ("", 0.0, 0, "wait"),                   # unreadable / not in the order book
])
def test_pending_entry_resolution(status, avg, filled, want):
    fill = {"status": status, "averagePrice": avg, "filledQuantity": filled}
    assert pending_entry_resolution(fill) == want


# ------------------------------------------------------------------ flag 1: never bought


@pytest.mark.parametrize("leg", LEGS, ids=IDS)
@pytest.mark.parametrize("status", ["cancelled", "rejected"])
def test_never_filled_order_drops_trade_without_a_sell(leg, status):
    broker = _Broker(status)
    trade = _trade(*leg)
    ok, state = _resolve(broker, trade)
    assert ok is False
    assert state.openPaperTrades == []
    assert trade.status == "CLOSED" and trade.exitReason == "live_entry_never_filled"
    assert trade.pnlInr == 0.0
    assert broker.sells == []


@pytest.mark.parametrize("leg", LEGS, ids=IDS)
def test_still_open_order_blocks_exit_and_retries_cancel(leg):
    broker = _Broker("open")
    trade = _trade(*leg)
    ok, state = _resolve(broker, trade)
    assert ok is False and state.openPaperTrades == [trade] and trade.status == "OPEN"
    assert broker.cancels == 1 and broker.sells == []
    # throttled: an immediate second pass does not re-cancel
    ok, _ = _resolve(broker, trade)
    assert ok is False and broker.cancels == 1


@pytest.mark.parametrize("leg", LEGS, ids=IDS)
def test_unreadable_order_book_blocks_exit(leg):
    broker = _Broker("open", error=True)
    trade = _trade(*leg)
    ok, state = _resolve(broker, trade)
    assert ok is False and state.openPaperTrades == [trade] and broker.sells == []


# ------------------------------------------------------------------ flag 2: partial fill


@pytest.mark.parametrize("leg", LEGS, ids=IDS)
def test_partial_fill_then_cancel_shrinks_quantity(leg):
    sym, side, strike, lot, qty, key = leg
    broker = _Broker("cancelled", avg=480.0, filled=lot)  # one lot of two
    trade = _trade(*leg)
    ok, _ = _resolve(broker, trade)
    assert ok is True
    assert trade.entryContext["brokerQuantity"] == lot
    assert trade.entryContext["brokerPartialFill"] is True
    assert trade.lots == 1 and trade.entryPremium == 480.0
    assert "brokerEntryFillPending" not in trade.entryContext


@pytest.mark.parametrize("leg", LEGS, ids=IDS)
def test_full_fill_keeps_quantity(leg):
    sym, side, strike, lot, qty, key = leg
    broker = _Broker("complete", avg=461.0, filled=qty)
    trade = _trade(*leg)
    ok, _ = _resolve(broker, trade)
    assert ok is True
    assert trade.entryContext["brokerQuantity"] == qty and trade.lots == qty // lot
    assert "brokerPartialFill" not in trade.entryContext


@pytest.mark.parametrize("leg", LEGS, ids=IDS)
def test_exit_after_partial_fill_sells_only_what_was_bought(leg):
    from app.services.order_executor import place_exit_order

    sym, side, strike, lot, qty, key = leg
    broker = _Broker("cancelled", avg=480.0, filled=lot)
    trade = _trade(*leg)
    _resolve(broker, trade)
    asyncio.run(place_exit_order(broker, trade))
    assert broker.sells[-1]["quantity"] == lot


# ------------------------------------------------------------------ open-trade loop


def _snap(sym, strike, key) -> SymbolSnapshot:
    return SymbolSnapshot(
        symbol=sym,
        timestamp=datetime.now(IST),
        marketPhase=MarketPhase.LIVE_MARKET,
        dataAvailable=True,
        breadth=Breadth(score=50, bias="NEUTRAL", aligned=False),
        spot=strike,
        heatmap=[HeatmapStrike(strike=strike, callLtp=150.0, putLtp=150.0,
                               callInstrumentKey=key, putInstrumentKey=key)],
    )


def _loop(broker, trade):
    from app.engines import auto_trader as at

    state = AutoTraderState()
    state.openPaperTrades = [trade]
    s = settings_mock(enable_live_trading=True, auto_trading_enabled=True)
    snaps = {trade.symbol: _snap(trade.symbol, trade.strike, trade.entryContext["instrumentKey"])}
    # Force an exit decision on any trade that reaches exit evaluation.
    with patch.object(at, "get_settings", return_value=s), patch(
        "app.engines.session_close_guard.live_session_close_force_exit",
        lambda *a, **k: ("live_session_close_force_exit", -50.0),
    ), patch("app.services.trade_store.record_trade_closed", lambda *a, **k: True), patch(
        "app.services.trade_store.record_trade_mark", lambda *a, **k: None
    ), patch("app.services.trade_store.record_trade_report", lambda *a, **k: None):
        try:
            asyncio.run(at._process_open_trades(state, snaps, broker))
        except Exception:
            pass  # downstream close bookkeeping is not under test; the sell is
    return state


@pytest.mark.parametrize("leg", LEGS, ids=IDS)
@pytest.mark.parametrize("status", ["open", "cancelled", "rejected"])
def test_loop_never_sells_an_unbought_entry(leg, status):
    broker = _Broker(status)
    _loop(broker, _trade(*leg))
    assert broker.sells == []


@pytest.mark.parametrize("leg", LEGS, ids=IDS)
def test_loop_sells_filled_quantity_after_partial_cancel(leg):
    sym, side, strike, lot, qty, key = leg
    broker = _Broker("cancelled", avg=180.0, filled=lot)
    _loop(broker, _trade(*leg))
    assert [s["quantity"] for s in broker.sells] == [lot]


def test_default_retry_interval():
    assert Settings().live_entry_pending_cancel_retry_seconds == 15.0
