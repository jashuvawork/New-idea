"""Live broker safety: unreadable reads, product mix, partial fills, manual routes.

Each side-specific case runs for CALL and PUT.
"""

from __future__ import annotations

import asyncio
import time
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

import pytest

from app.models.schemas import Side
from app.services.upstox import UpstoxError
from tests.test_pending_entry_exit_guard import IDS, LEGS, _Broker, _resolve, _trade

IST = ZoneInfo("Asia/Kolkata")
KEYS = {Side.CALL: "NSE_FO|23150CE", Side.PUT: "NSE_FO|23150PE"}
SIDES = [Side.CALL, Side.PUT]


def _client(positions=None, book=None, pos_exc=None):
    c = MagicMock()

    async def get_positions(*, bypass_cooldown=False, strict=False):
        if pos_exc:
            raise pos_exc
        return positions

    async def get_order_book(*, bypass_cooldown=False, strict=False):
        return book if book is not None else []

    c.get_positions = get_positions
    c.get_order_book = get_order_book
    return c


# --- 1. Unreadable positions never read as flat ---------------------------------------


@pytest.mark.parametrize("side", SIDES)
@pytest.mark.parametrize(
    "positions",
    [
        {"error": "bad gateway"},                     # error body instead of a list
        "garbage",
        [["not", "a", "row"]],                        # non-dict row
        [{"instrument_token": "K", "quantity": "n/a"}],  # matching row, bad quantity
    ],
)
def test_unreadable_positions_raise_not_flat(side, positions):
    from app.services.order_executor import broker_long_quantity

    key = KEYS[side]
    if isinstance(positions, list) and positions and isinstance(positions[0], dict):
        positions = [{**positions[0], "instrument_token": key}]
    with pytest.raises(UpstoxError):
        asyncio.run(broker_long_quantity(_client(positions), key))


@pytest.mark.parametrize("side", SIDES)
def test_null_positions_is_flat_and_colon_key_matches(side):
    from app.services.order_executor import broker_long_quantity

    key = KEYS[side]
    assert asyncio.run(broker_long_quantity(_client(None), key)) == 0
    rows = [{"instrument_token": key.replace("|", ":"), "quantity": 65}]
    assert asyncio.run(broker_long_quantity(_client(rows), key)) == 65


def test_upstox_client_strict_lists():
    from app.services.upstox import _list_or_raise

    assert _list_or_raise(None, "positions", True) == []
    assert _list_or_raise({"x": 1}, "positions", False) == []
    with pytest.raises(UpstoxError):
        _list_or_raise({"x": 1}, "positions", True)


# --- 2. Only intraday units count as sellable -----------------------------------------


@pytest.mark.parametrize("side", SIDES)
def test_delivery_units_not_counted_for_intraday_exit(side):
    from app.services.order_executor import broker_long_position

    key = KEYS[side]
    rows = [
        {"instrument_token": key, "product": "I", "quantity": 0},
        {"instrument_token": key, "product": "D", "quantity": 65, "buy_price": 90.0},
    ]
    assert asyncio.run(broker_long_position(_client(rows), key)) == (0, 0.0)
    rows.append({"instrument_token": key, "product": "I", "quantity": 65, "buy_price": 70.0})
    assert asyncio.run(broker_long_position(_client(rows), key)) == (65, 70.0)


# --- 5. Adopting a part-filled BUY cancels the rest first ------------------------------


class _PartialBroker(_Broker):
    def __init__(self, held_before, held_after):
        super().__init__("open")
        self.seq = [held_before, held_after]
        self.key = ""

    async def get_positions(self, **_k):
        held = self.seq.pop(0) if len(self.seq) > 1 else self.seq[0]
        return [{"instrument_token": self.key, "quantity": held, "buy_price": 450.0}]


@pytest.mark.parametrize("leg", LEGS, ids=IDS)
def test_partial_adopt_cancels_remaining_buy(leg):
    sym, side, strike, lot, qty, key = leg
    half = qty // 2
    broker = _PartialBroker(half, half)
    broker.key = key
    trade = _trade(*leg)
    trade.entryContext["brokerEntryUnresolvedSince"] = time.time() - 25
    ok, _ = _resolve(broker, trade)
    assert ok is True
    assert broker.cancels == 1
    assert trade.entryContext["brokerQuantity"] == half
    assert trade.entryContext["brokerEntryAdoptCancel"]["heldBeforeCancel"] == half


@pytest.mark.parametrize("leg", LEGS, ids=IDS)
def test_full_adopt_needs_no_cancel(leg):
    sym, side, strike, lot, qty, key = leg
    broker = _PartialBroker(qty, qty)
    broker.key = key
    trade = _trade(*leg)
    trade.entryContext["brokerEntryUnresolvedSince"] = time.time() - 25
    ok, _ = _resolve(broker, trade)
    assert ok is True and broker.cancels == 0
    assert trade.entryContext["brokerQuantity"] == qty


# --- 6. Two-order exit books the blended average ---------------------------------------


@pytest.mark.parametrize("side", SIDES)
def test_blended_exit_premium_uses_all_sell_fills(side):
    from app.engines import auto_trader as at

    book = [
        {"order_id": "X1", "status": "cancelled", "filled_quantity": 65, "average_price": 96.0},
        {"order_id": "X2", "status": "complete", "filled_quantity": 65, "average_price": 102.0},
        {"order_id": "OTHER", "status": "complete", "filled_quantity": 65, "average_price": 500.0},
    ]
    ctx = {}
    at._remember_prior_exit_order(ctx, "X1")
    prem = asyncio.run(at._blended_exit_premium(_client(book=book), ctx, "X2", 102.0))
    assert prem == 99.0
    _pts, pnl = at.mark_to_market(100.0, prem, 2, 65)
    assert pnl == pytest.approx(-130.0)
    assert ctx["brokerExitBlended"]["filledQty"] == 130


@pytest.mark.parametrize("side", SIDES)
def test_single_exit_order_unchanged_and_read_errors_fall_back(side):
    from app.engines import auto_trader as at

    assert asyncio.run(at._blended_exit_premium(_client(), {}, "X2", 102.0)) == 102.0
    bad = MagicMock()
    bad.get_order_book = AsyncMock(side_effect=UpstoxError("500"))
    ctx = {"brokerExitPriorOrderIds": ["X1"]}
    assert asyncio.run(at._blended_exit_premium(bad, ctx, "X2", 102.0)) == 102.0
    assert "brokerExitBlendError" in ctx


# --- 7. Manual scalp order is off by default -------------------------------------------


def test_manual_scalp_order_refused_by_default():
    from fastapi.testclient import TestClient

    from app.main import app
    from tests.mock_defaults import settings_mock

    s = settings_mock(enable_live_trading=True, manual_scalp_orders_enabled=False)
    with patch("app.routers.execution.get_settings", return_value=s), patch(
        "app.routers.execution.place_entry_order", new=AsyncMock()
    ) as place:
        res = TestClient(app).post(
            "/api/execution/scalp-order",
            json={"symbol": "NIFTY", "side": "CALL", "strike": 23150, "lots": 5},
        )
    assert res.status_code == 403
    assert place.await_count == 0


# --- 8. Flatten refuses while Upstox still holds the leg -------------------------------


def _live_leg(side, tid):
    from app.models.schemas import PaperTrade, StrategyType

    return PaperTrade(
        id=tid, symbol="NIFTY", side=side, strike=23150, entryPremium=70.0, currentPremium=70.0,
        lots=1, openedAt=datetime.now(IST), strategyType=StrategyType.EXPLOSIVE,
        entryContext={"instrumentKey": KEYS[side], "brokerOrderId": "B1", "executionMode": "LIVE"},
    )


@pytest.mark.parametrize("side", SIDES)
@pytest.mark.parametrize(
    "positions,book,exc,blocked",
    [
        ([{"q": 0}], [], None, False),                                   # flat, no orders
        ([{"quantity": 65}], [], None, True),                            # still held
        ([], [{"order_id": "S1", "status": "open", "transaction_type": "SELL"}], None, True),
        (None, [], UpstoxError("500"), True),                            # unreadable
    ],
)
def test_flatten_checks_broker_first(side, positions, book, exc, blocked):
    from fastapi.testclient import TestClient

    from app.engines.auto_trader import get_state
    from app.main import app

    key = KEYS[side]
    if positions and "quantity" in positions[0]:
        positions = [{"instrument_token": key, "quantity": 65}]
    elif positions:
        positions = []
    book = [{**o, "instrument_token": key} for o in book]
    state = get_state()
    saved = list(state.openPaperTrades)
    state.openPaperTrades = [_live_leg(side, f"flat-{side.value}")]
    client = _client(positions, book, pos_exc=exc)
    try:
        with patch("app.services.upstox.UpstoxClient", return_value=client), patch(
            "app.services.trade_store.close_open_trades_on_reset", return_value=["x"]
        ) as close, patch("app.routers.auto_trader.reset_session"):
            res = TestClient(app).post("/api/auto-trader/flatten-strategy")
        if blocked:
            assert res.status_code == 409
            assert close.call_count == 0
        else:
            assert res.status_code == 200
            assert close.call_count == 1
    finally:
        state.openPaperTrades = saved
