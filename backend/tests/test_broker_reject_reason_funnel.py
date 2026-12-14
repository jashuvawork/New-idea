"""ORDER_REJECTED funnel rows carry the broker's own reject reason for live entries."""

import asyncio
import copy
from unittest.mock import MagicMock, patch

from app.engines import auto_trader
from app.models.schemas import AutoTraderState
from tests.test_entry_preorder_concurrency import (
    _archived_24200_pe_candidate,
    _process_patches,
)

ORDER = {"order_id": "OID-1", "quantity": 65}
SETTLED = {
    "outcome": "rejected",
    "status": "rejected",
    "statusMessage": "Order rejected: static IP not registered",
    "filledQuantity": 0.0,
}


def test_stash_broker_reject_on_candidate():
    c = copy.copy(_archived_24200_pe_candidate())
    c.pretrade_meta = {"other": 1}
    auto_trader._stash_broker_reject(c, ORDER, SETTLED, "live_entry_broker_rejected")
    br = c.pretrade_meta["brokerReject"]
    assert c.pretrade_meta["other"] == 1
    assert br["statusMessage"] == "Order rejected: static IP not registered"
    assert br["orderId"] == "OID-1"
    assert br["decision"] == "live_entry_broker_rejected"
    assert br["status"] == "rejected"


def _run(reason):
    cand = copy.copy(_archived_24200_pe_candidate())
    cand.pretrade_meta = {}
    state = AutoTraderState(running=True)
    events: list[dict] = []

    async def opener(candidate, *_a, **_k):
        auto_trader._stash_broker_reject(candidate, ORDER, SETTLED, "live_entry_broker_rejected")
        return False, reason

    auto_trader._entry_claims.clear()
    try:
        with _process_patches(state, cand, events, opener):
            asyncio.run(auto_trader._process_locked({"NIFTY": cand.snap}, client=MagicMock()))
    finally:
        auto_trader._entry_claims.clear()
    return [e for e in events if e.get("event") == "ORDER_REJECTED"]


def test_order_rejected_event_carries_broker_message():
    rows = _run("live_entry_broker_rejected")
    assert rows and rows[0]["reason"] == "live_entry_broker_rejected"
    assert rows[0]["brokerReject"]["statusMessage"] == "Order rejected: static IP not registered"


def test_unfilled_cancel_event_carries_broker_details():
    rows = _run("live_entry_broker_unfilled_cancelled")
    assert rows[0]["brokerReject"]["orderId"] == "OID-1"


def test_stale_broker_message_not_attached_to_other_reject():
    rows = _run("exec_mtf_premium_1m_fading")
    assert rows and "brokerReject" not in rows[0]
