"""Live entry fill settle — never leave a BUY dangling (Dec 08 untracked SENSEX 84700 CE).

On Dec 08 a MARKET buy read as pending on the single order-book check, the bot
dropped it as "fill incomplete", and the broker filled it a moment later. The
position sat untracked: no stop, no 15:15 force-close, margin tied up.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from app.config import Settings
from app.services.order_executor import settle_entry_fill
from app.services.upstox import UpstoxError


class _FakeClock:
    def __init__(self) -> None:
        self.t = 0.0

    def __call__(self) -> float:
        return self.t

    async def sleep(self, seconds: float) -> None:
        self.t += seconds


class _FakeBroker:
    """Order book that walks through scripted states; cancel flips to post-cancel states."""

    def __init__(self, before: list[dict], after_cancel: list[dict] | None = None, cancel_error: bool = False):
        self.before = list(before)
        self.after_cancel = list(after_cancel or [])
        self.cancelled = False
        self.cancel_calls = 0
        self.cancel_error = cancel_error

    async def get_order_book(self) -> list[dict[str, Any]]:
        seq = self.after_cancel if self.cancelled else self.before
        row = seq.pop(0) if len(seq) > 1 else seq[0]
        return [{"order_id": "OID", **row}]

    async def cancel_order(self, order_id: str) -> dict:
        self.cancel_calls += 1
        if self.cancel_error:
            raise UpstoxError("Cancel failed: 400")
        self.cancelled = True
        return {"order_id": order_id}


def _row(status: str, avg: float = 0.0, filled: float = 0.0) -> dict:
    return {"status": status, "average_price": avg, "filled_quantity": filled}


def _run(broker: _FakeBroker, **kw) -> dict:
    clock = _FakeClock()
    return asyncio.run(
        settle_entry_fill(broker, "OID", sleep=clock.sleep, clock=clock, **kw)
    )


def test_pending_then_complete_is_adopted_not_dropped():
    """The Dec 08 shape: first check is pending, the fill lands a moment later."""
    broker = _FakeBroker([_row("open"), _row("open"), _row("complete", 460.25, 20)])
    out = _run(broker)
    assert out["outcome"] == "filled"
    assert out["averagePrice"] == 460.25 and out["filledQuantity"] == 20
    assert broker.cancel_calls == 0


def test_immediate_reject_returns_rejected_without_cancel():
    broker = _FakeBroker([_row("rejected")])
    out = _run(broker)
    assert out["outcome"] == "rejected"
    assert broker.cancel_calls == 0


def test_still_open_after_wait_is_cancelled():
    broker = _FakeBroker([_row("open")], after_cancel=[_row("cancelled")])
    out = _run(broker, wait_seconds=2.0, poll_seconds=0.5)
    assert out["outcome"] == "unfilled"
    assert broker.cancel_calls == 1 and out["cancelRequested"] is True


def test_fill_racing_the_cancel_is_adopted():
    broker = _FakeBroker([_row("open")], after_cancel=[_row("complete", 501.0, 20)])
    out = _run(broker, wait_seconds=1.0)
    assert out["outcome"] == "filled" and out["averagePrice"] == 501.0


def test_partial_fill_then_cancel_adopts_filled_quantity():
    broker = _FakeBroker([_row("open", 0.0, 0.0)], after_cancel=[_row("cancelled", 480.0, 20)])
    out = _run(broker, wait_seconds=1.0)
    assert out["outcome"] == "filled"
    assert out["filledQuantity"] == 20 and out["averagePrice"] == 480.0


def test_cancel_failure_and_still_open_is_unknown():
    broker = _FakeBroker([_row("open")], cancel_error=True)
    out = _run(broker, wait_seconds=1.0)
    assert out["outcome"] == "unknown" and out["cancelError"]


def test_cancel_disabled_returns_unknown_without_cancel():
    broker = _FakeBroker([_row("open")])
    out = _run(broker, wait_seconds=1.0, cancel_unfilled=False)
    assert out["outcome"] == "unknown" and broker.cancel_calls == 0


def test_wait_is_bounded():
    clock = _FakeClock()
    broker = _FakeBroker([_row("open")], after_cancel=[_row("open")])
    asyncio.run(
        settle_entry_fill(broker, "OID", wait_seconds=4.0, poll_seconds=0.5, sleep=clock.sleep, clock=clock)
    )
    assert clock.t <= 4.0 + 0.5 + 6 * 0.5


@pytest.mark.parametrize("field,value", [
    ("live_entry_fill_wait_seconds", 4.0),
    ("live_entry_fill_poll_seconds", 0.5),
    ("live_entry_cancel_unfilled_enabled", True),
])
def test_defaults(field, value):
    assert getattr(Settings(), field) == value


# ------------------------------------------------------------------ broker leg adoption


class _PosClient:
    def __init__(self, positions: list[dict], orders: list[dict] | None = None):
        self.positions = positions
        self.orders = orders or []

    async def get_positions(self):
        return self.positions

    async def get_order_book(self):
        return self.orders


def _pos_row(symbol: str, key: str, **extra) -> dict:
    # Dec 08 shape: average_price 0 and buy_quantity 0 on an open intraday leg.
    return {
        "instrument_token": key,
        "trading_symbol": symbol,
        "quantity": 20 if symbol.startswith("SENSEX") else 65,
        "buy_quantity": 0,
        "average_price": 0,
        "last_price": 522.6,
        **extra,
    }


LEGS = [
    ("SENSEX26D1084700CE", "BSE_FO|825247", "SENSEX", 84700.0, "CALL"),
    ("NIFTY26D0826000PE", "NSE_FO|40001", "NIFTY", 26000.0, "PUT"),
]


def _adopt(client) -> tuple[list, Any]:
    from unittest.mock import patch

    from app.engines import chop_live_guards as clg
    from app.models.schemas import AutoTraderState
    from tests.mock_defaults import settings_mock

    clg.reset_chop_live_adoption_cache()
    state = AutoTraderState()
    s = settings_mock(enable_live_trading=True, live_broker_reconciliation_enabled=True)
    with patch.object(clg, "get_settings", return_value=s), patch.object(
        clg, "chop_live_guard_day_active", return_value=False
    ), patch("app.services.trade_store.record_trade_opened", lambda *a, **k: None):
        adopted = asyncio.run(clg.adopt_untracked_broker_legs(state, client, {}))
    return adopted, state


@pytest.mark.parametrize("tsym,key,sym,strike,side", LEGS)
def test_adopts_leg_when_upstox_average_is_zero_but_day_buy_price_set(tsym, key, sym, strike, side):
    adopted, state = _adopt(_PosClient([_pos_row(tsym, key, day_buy_price=460.25)]))
    assert len(adopted) == 1
    t = state.openPaperTrades[0]
    assert (t.symbol, t.strike, t.side.value) == (sym, strike, side)
    assert t.entryPremium == 460.25


@pytest.mark.parametrize("tsym,key,sym,strike,side", LEGS)
def test_adopts_leg_from_order_book_average_when_position_has_no_price(tsym, key, sym, strike, side):
    orders = [
        {"transaction_type": "BUY", "instrument_token": key, "filled_quantity": 20, "average_price": 460.0, "status": "complete"},
        {"transaction_type": "BUY", "instrument_token": key, "filled_quantity": 0, "average_price": 0, "status": "rejected"},
        {"transaction_type": "BUY", "instrument_token": "OTHER|1", "filled_quantity": 20, "average_price": 999.0},
    ]
    adopted, state = _adopt(_PosClient([_pos_row(tsym, key)], orders))
    assert len(adopted) == 1 and state.openPaperTrades[0].entryPremium == 460.0


@pytest.mark.parametrize("tsym,key,sym,strike,side", LEGS)
def test_adopted_leg_is_not_phantom_so_exits_run(tsym, key, sym, strike, side):
    from app.engines.session_trade_integrity import is_phantom_session_trade

    _, state = _adopt(_PosClient([_pos_row(tsym, key, day_buy_price=460.25)]))
    t = state.openPaperTrades[0]
    assert t.entryContext["brokerEntryFillPremium"] == 460.25
    assert is_phantom_session_trade(t) is False


def test_no_price_anywhere_still_skips():
    adopted, state = _adopt(_PosClient([_pos_row("SENSEX26D1084700CE", "BSE_FO|825247")]))
    assert adopted == [] and state.openPaperTrades == []


def test_position_average_fallbacks():
    from app.services.order_executor import broker_position_average_price as f

    assert f({"average_price": 0, "buy_price": 461.0}) == 461.0
    assert f({"average_price": 0, "day_buy_value": 9205.0, "day_buy_quantity": 20}) == pytest.approx(460.25)
    assert f({"average_price": 0}) == 0.0


@pytest.mark.parametrize("tsym,expected", [
    ("SENSEX26D1084700CE", ("SENSEX", 84700.0, "CALL")),   # Dec weekly (letter month)
    ("NIFTY26D0826000PE", ("NIFTY", 26000.0, "PUT")),
    ("NIFTY26N2725850CE", ("NIFTY", 25850.0, "CALL")),     # Nov weekly
    ("SENSEX26O0583500PE", ("SENSEX", 83500.0, "PUT")),    # Oct weekly
    ("NIFTY2690124050PE", ("NIFTY", 24050.0, "PUT")),      # numeric month (Jan–Sep)
    ("NIFTY26DEC26000CE", ("NIFTY", 26000.0, "CALL")),     # monthly
    ("NIFTY 24050 PE", ("NIFTY", 24050.0, "PUT")),
])
def test_parse_upstox_option_symbols(tsym, expected):
    from app.engines.chop_live_guards import parse_broker_option_symbol

    sym, strike, side = parse_broker_option_symbol(tsym)
    assert (sym, strike, side.value) == expected


# --- broker reject reason is kept (Dec 08: 412 live_entry_broker_rejected, no reason) ----

def test_reject_keeps_broker_status_message():
    row = {**_row("rejected"), "status_message": "Insufficient funds. Required: 20,100 Available: 5,000"}
    out = _run(_FakeBroker([row]))
    assert out["outcome"] == "rejected"
    assert out["statusMessage"] == "Insufficient funds. Required: 20,100 Available: 5,000"


def test_reject_falls_back_to_raw_status_message():
    row = {**_row("rejected"), "status_message_raw": "RMS:Blocked: order from unregistered IP"}
    out = _run(_FakeBroker([row]))
    assert out["statusMessage"] == "RMS:Blocked: order from unregistered IP"


def test_status_message_is_trimmed():
    row = {**_row("rejected"), "status_message": "x" * 1000}
    assert len(_run(_FakeBroker([row]))["statusMessage"]) == 300


def test_filled_has_empty_status_message():
    out = _run(_FakeBroker([_row("complete", 100.0, 65)]))
    assert out["outcome"] == "filled"
    assert out["statusMessage"] == ""


def test_unfilled_cancel_keeps_message():
    after = [{**_row("cancelled"), "status_message": "Cancelled by user"}]
    out = _run(_FakeBroker([_row("open")], after_cancel=after), wait_seconds=1.0)
    assert out["outcome"] == "unfilled"
    assert out["statusMessage"] == "Cancelled by user"
