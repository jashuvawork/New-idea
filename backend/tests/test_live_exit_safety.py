"""Live exit safety: never sell what we did not buy live, stops survive the rate-limit
cooldown, and reconciliation compares quantity, not just instrument names."""

from __future__ import annotations

import asyncio
from datetime import datetime
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

import pytest

from app.engines.capital_allocator import CapitalSnapshot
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
from app.services.order_executor import (
    broker_long_quantity,
    find_existing_exit_order,
    trade_bought_live,
)
from app.services.upstox import UpstoxError

IST = ZoneInfo("Asia/Kolkata")
KEYS = {Side.CALL: "NSE_FO|23150CE", Side.PUT: "NSE_FO|23150PE"}
SIDES = [Side.CALL, Side.PUT]


def _snap(ltp: float) -> SymbolSnapshot:
    return SymbolSnapshot(
        symbol="NIFTY",
        timestamp=datetime.now(IST),
        marketPhase=MarketPhase.LIVE_MARKET,
        dataAvailable=True,
        breadth=Breadth(score=50, bias="NEUTRAL", aligned=False),
        heatmap=[
            HeatmapStrike(
                strike=23150,
                callLtp=ltp,
                putLtp=ltp,
                callInstrumentKey=KEYS[Side.CALL],
                putInstrumentKey=KEYS[Side.PUT],
            ),
        ],
    )


def _trade(side: Side, ctx: dict) -> PaperTrade:
    return PaperTrade(
        id=f"t-{side.value}",
        symbol="NIFTY",
        side=side,
        strike=23150,
        entryPremium=70.0,
        currentPremium=80.0,
        lots=1,
        openedAt=datetime.now(IST),
        strategyType=StrategyType.EXPLOSIVE,
        entryContext={"instrumentKey": KEYS[side], "lotSize": 65, **ctx},
    )


PAPER_CTX = {
    "brokerOrderId": "SIM-1",
    "brokerQuantity": 65,
    "brokerSimulated": True,
    "executionMode": "PAPER",
}
LIVE_CTX = {
    "brokerOrderId": "2610160001",
    "brokerQuantity": 65,
    "brokerSimulated": False,
    "executionMode": "LIVE",
}


def _run_exit(trade: PaperTrade, positions):
    """Drive one exit cycle in LIVE mode; returns (state, place_exit mock, simulate mock)."""
    import app.engines.auto_trader as auto_trader
    from app.config import get_settings

    state = AutoTraderState(openPaperTrades=[trade])
    auto_trader._auto_trader_state = state
    auto_trader._state_loaded = True
    settings = get_settings().model_copy(
        update={
            "adaptive_exits_enabled": False,
            "edge_engine_enabled": False,
            "explosion_capture_mode": True,
            "enable_live_trading": True,
            "auto_trading_enabled": True,
            "paper_live_parity_enabled": False,
            "paper_trading": False,
        }
    )
    client = MagicMock()
    if isinstance(positions, Exception):
        client.get_positions = AsyncMock(side_effect=positions)
    else:
        client.get_positions = AsyncMock(return_value=positions)
    with (
        patch.object(auto_trader, "get_settings", return_value=settings),
        patch.object(
            auto_trader, "evaluate_explosion_exit", return_value=("stop_loss", -650.0),
        ),
        patch.object(auto_trader, "find_existing_exit_order", return_value=None),
        patch.object(
            auto_trader, "place_exit_order", return_value={"order_id": "exit-1"},
        ) as place_exit,
        patch.object(
            auto_trader,
            "live_order_fill",
            return_value={"status": "complete", "averagePrice": 60.0, "filledQuantity": 65},
        ),
        patch.object(
            auto_trader,
            "simulate_exit_order",
            new=AsyncMock(return_value={"order_id": "SIM-EXIT", "fill_premium": 60.0}),
        ) as simulate,
        patch.object(auto_trader.trade_store, "record_trade_closed"),
        patch.object(auto_trader.trade_store, "record_trade_mark"),
        patch("app.services.trade_store.record_trade_report"),
        patch("app.engines.snapshot_lag_analyzer.build_trade_close_report", return_value={}),
        patch(
            "app.engines.session_close_guard.live_session_close_force_exit_applies",
            return_value=False,
        ),
    ):
        asyncio.run(auto_trader.process_exits_only({"NIFTY": _snap(60.0)}, client=client))
    return state, place_exit, simulate


# ── trade_bought_live ────────────────────────────────────────────────────────


@pytest.mark.parametrize("side", SIDES)
def test_trade_bought_live_flags(side):
    assert trade_bought_live(_trade(side, LIVE_CTX)) is True
    assert trade_bought_live(_trade(side, PAPER_CTX)) is False
    assert trade_bought_live(_trade(side, {"executionMode": "LIVE"})) is False


# ── exit routing ─────────────────────────────────────────────────────────────


@pytest.mark.parametrize("side", SIDES)
def test_paper_trade_in_live_mode_not_sold_when_broker_flat(side):
    trade = _trade(side, PAPER_CTX)
    state, place_exit, simulate = _run_exit(trade, positions=[])
    assert place_exit.call_count == 0
    assert simulate.await_count == 1
    assert trade.status == "CLOSED"
    assert trade.entryContext["brokerExitSimulated"] is True
    assert trade.entryContext["exitBrokerCheck"]["brokerHeldQty"] == 0
    assert state.liveOrdersPlaced == 0


@pytest.mark.parametrize("side", SIDES)
def test_live_trade_is_sold_at_broker(side):
    trade = _trade(side, LIVE_CTX)
    state, place_exit, simulate = _run_exit(trade, positions=[])
    assert place_exit.call_count == 1
    assert simulate.await_count == 0
    assert trade.status == "CLOSED"
    assert trade.entryContext["brokerExitSimulated"] is False
    assert "exitBrokerCheck" not in trade.entryContext
    assert state.liveOrdersPlaced == 1


@pytest.mark.parametrize("side", SIDES)
@pytest.mark.parametrize("held,expected_sell", [(130, 65), (30, 30)])
def test_unrecorded_buy_sells_only_what_broker_holds(side, held, expected_sell):
    trade = _trade(side, PAPER_CTX)
    rows = [{"instrument_token": KEYS[side], "quantity": held}]
    state, place_exit, simulate = _run_exit(trade, positions=rows)
    assert place_exit.call_count == 1
    assert simulate.await_count == 0
    assert trade.entryContext["brokerQuantity"] == expected_sell
    assert trade.entryContext["brokerExitSimulated"] is False
    assert state.liveOrdersPlaced == 1


@pytest.mark.parametrize("side", SIDES)
def test_positions_check_failure_keeps_trade_open(side):
    trade = _trade(side, PAPER_CTX)
    state, place_exit, simulate = _run_exit(trade, positions=UpstoxError("cooldown"))
    assert place_exit.call_count == 0
    assert simulate.await_count == 0
    assert trade.status == "OPEN"
    assert state.liveOrdersPlaced == 0


# ── broker calls on the exit path skip the rate-limit cooldown ───────────────


def test_exit_lookups_bypass_cooldown():
    seen = {}

    class _Client:
        async def get_order_book(self, *, bypass_cooldown=False):
            seen["orders"] = bypass_cooldown
            return []

        async def get_positions(self, *, bypass_cooldown=False):
            seen["positions"] = bypass_cooldown
            return [{"instrument_token": "K", "quantity": 65}, {"instrument_key": "K", "quantity": -10}]

    trade = _trade(Side.CALL, LIVE_CTX)
    assert asyncio.run(find_existing_exit_order(_Client(), trade)) is None
    assert asyncio.run(broker_long_quantity(_Client(), "K")) == 55
    assert seen == {"orders": True, "positions": True}


def test_exit_lookups_work_with_clients_without_kwarg():
    class _Client:
        async def get_order_book(self):
            return []

        async def get_positions(self):
            return [{"instrument_token": "K", "quantity": -65}]

    assert asyncio.run(find_existing_exit_order(_Client(), _trade(Side.PUT, LIVE_CTX))) is None
    assert asyncio.run(broker_long_quantity(_Client(), "K")) == 0


def test_upstox_get_passes_bypass_to_throttle():
    from app.services import upstox

    calls = []

    async def _throttle(bypass_cooldown=False):
        calls.append(bypass_cooldown)
        raise UpstoxError("stop here")

    client = upstox.UpstoxClient.__new__(upstox.UpstoxClient)
    with patch.object(upstox, "_throttle", _throttle):
        for kwargs in ({}, {"bypass_cooldown": True}):
            with pytest.raises(UpstoxError):
                asyncio.run(client.get_order_book(**kwargs))
            with pytest.raises(UpstoxError):
                asyncio.run(client.get_positions(**kwargs))
    assert calls == [False, False, True, True]


# ── reconciliation compares quantity and sign ────────────────────────────────


def _overview(broker_qty: int, side: Side):
    from app.services.upstox_trade_manager import (
        build_upstox_trade_overview,
        reset_upstox_trade_manager_cache_for_tests,
    )

    class _Broker:
        async def get_funds(self):
            return {"equity": {"available_margin": 1, "used_margin": 0, "net": 1}}

        async def get_positions(self):
            return [{"instrument_token": KEYS[side], "quantity": broker_qty}]

        async def get_order_book(self):
            return []

    state = AutoTraderState(liveTradingEnabled=True, openPaperTrades=[_trade(side, LIVE_CTX)])
    reset_upstox_trade_manager_cache_for_tests()
    with (
        patch("app.services.upstox_trade_manager.get_state", return_value=state),
        patch(
            "app.services.upstox_trade_manager.get_capital_snapshot",
            return_value=CapitalSnapshot(availableMarginInr=1, totalEquityInr=1, source="x"),
        ),
        patch("app.services.upstox_trade_manager.get_lot_sizes_meta", return_value={}),
        patch("app.services.upstox_trade_manager.capital_book_summary", return_value={}),
    ):
        return asyncio.run(build_upstox_trade_overview(_Broker(), force=True))["reconciliation"]


@pytest.mark.parametrize("side", SIDES)
def test_reconciliation_matching_quantity_is_safe(side):
    rec = _overview(65, side)
    assert rec["safe"] is True
    assert rec["quantityMismatches"] == []


@pytest.mark.parametrize("side", SIDES)
@pytest.mark.parametrize("broker_qty", [130, -65])
def test_reconciliation_quantity_mismatch_is_unsafe(side, broker_qty):
    rec = _overview(broker_qty, side)
    assert rec["safe"] is False
    assert rec["quantityMismatches"] == [
        {"instrumentKey": KEYS[side], "expectedQty": 65, "brokerQty": broker_qty}
    ]
