"""A live BUY whose status stays unresolved must not leave a held position without stops:
after 20 s the bot checks Upstox positions and adopts what is held (CE + PE)."""

from __future__ import annotations

import time

import pytest

from tests.test_pending_entry_exit_guard import IDS, LEGS, _Broker, _resolve, _trade


class _HeldBroker(_Broker):
    def __init__(self, status, held=0, avg=0.0, error=False, pos_error=False):
        super().__init__(status, error=error)
        self.held, self.pos_avg, self.pos_error = held, avg, pos_error
        self.key = ""

    async def get_positions(self):
        if self.pos_error:
            from app.services.upstox import UpstoxError
            raise UpstoxError("positions 500")
        return [{"instrument_token": self.key, "quantity": self.held, "buy_price": self.pos_avg}]


def _aged(trade, seconds):
    trade.entryContext["brokerEntryUnresolvedSince"] = time.time() - seconds
    return trade


@pytest.mark.parametrize("leg", LEGS, ids=IDS)
@pytest.mark.parametrize("status,book_error", [("", False), ("open", False), ("open", True)])
def test_unresolved_entry_adopts_held_position_after_20s(leg, status, book_error):
    sym, side, strike, lot, qty, key = leg
    broker = _HeldBroker(status, held=qty, avg=455.5, error=book_error)
    broker.key = key
    trade = _aged(_trade(*leg), 25)
    ok, state = _resolve(broker, trade)
    assert ok is True                                   # stops run again
    assert trade.entryPremium == 455.5
    assert trade.entryContext["brokerQuantity"] == qty
    assert trade.entryContext["brokerEntryAdoptedFromPositions"]["heldQty"] == qty
    assert broker.sells == []


@pytest.mark.parametrize("leg", LEGS, ids=IDS)
def test_adopt_caps_at_ordered_quantity(leg):
    sym, side, strike, lot, qty, key = leg
    broker = _HeldBroker("", held=qty * 3, avg=450.0)
    broker.key = key
    trade = _aged(_trade(*leg), 25)
    ok, _ = _resolve(broker, trade)
    assert ok is True and trade.entryContext["brokerQuantity"] == qty


@pytest.mark.parametrize("leg", LEGS, ids=IDS)
def test_before_20s_keeps_waiting(leg):
    sym, side, strike, lot, qty, key = leg
    broker = _HeldBroker("", held=qty, avg=450.0)
    broker.key = key
    trade = _aged(_trade(*leg), 5)
    ok, state = _resolve(broker, trade)
    assert ok is False and trade.status == "OPEN"
    assert "brokerEntryAdoptedFromPositions" not in trade.entryContext


@pytest.mark.parametrize("leg", LEGS, ids=IDS)
@pytest.mark.parametrize("pos_error", [False, True])
def test_nothing_held_keeps_waiting_never_sells(leg, pos_error):
    sym, side, strike, lot, qty, key = leg
    broker = _HeldBroker("", held=0, pos_error=pos_error)
    broker.key = key
    trade = _aged(_trade(*leg), 60)
    ok, state = _resolve(broker, trade)
    assert ok is False and trade.status == "OPEN" and broker.sells == []


@pytest.mark.parametrize("leg", LEGS, ids=IDS)
def test_first_wait_stamps_start_time(leg):
    broker = _HeldBroker("open")
    trade = _trade(*leg)
    _resolve(broker, trade)
    assert trade.entryContext["brokerEntryUnresolvedSince"] > 0
