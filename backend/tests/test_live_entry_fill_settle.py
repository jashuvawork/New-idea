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
    ("live_entry_require_broker_fill_enabled", True),
])
def test_defaults(field, value):
    assert getattr(Settings(), field) == value
