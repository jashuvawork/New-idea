"""ORDER_REJECTED funnel rows carry the chart confidence the entry attempt was judged on
(Dec 28: NIFTY 25050 PE orders were sent with no chart score on record). CE and PE alike."""

import asyncio
import copy
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from app.engines import auto_trader
from app.models.schemas import AutoTraderState, Side
from tests.test_entry_preorder_concurrency import _archived_24200_pe_candidate, _process_patches


@pytest.mark.parametrize("side", ["CALL", "PUT"])
def test_stash_and_clear_entry_chart_confidence(side):
    c = SimpleNamespace(side=Side(side), pretrade_meta={"other": 1})
    auto_trader._stash_entry_chart_confidence(c, 82.44, "chart_trade_confidence")
    assert c.pretrade_meta == {
        "other": 1, "entryChartConfidence": 82.4, "entryChartConfidenceSource": "chart_trade_confidence",
    }
    auto_trader._stash_entry_chart_confidence(c, None)
    assert c.pretrade_meta == {"other": 1}


@pytest.mark.parametrize("side", ["CALL", "PUT"])
def test_new_attempt_clears_an_old_score(side, monkeypatch):
    """A retried candidate that fails before the chart check must not show the last attempt's score."""
    monkeypatch.setattr(
        "app.engines.capital_allocator.entry_symbol_allowed", lambda *a, **k: (False, "symbol_blocked"),
    )
    c = SimpleNamespace(symbol="NIFTY", side=Side(side), strike=25000.0, snap=None,
                        pretrade_meta={"entryChartConfidence": 91.0, "entryChartConfidenceSource": "exit_plan"})
    ok, reason = asyncio.run(auto_trader._open_from_candidate(c, SimpleNamespace()))
    assert (ok, reason) == (False, "symbol_blocked")
    assert "entryChartConfidence" not in c.pretrade_meta


def _run(stash):
    cand = copy.copy(_archived_24200_pe_candidate())
    cand.pretrade_meta = {}
    state = AutoTraderState(running=True)
    events: list[dict] = []

    async def opener(candidate, *_a, **_k):
        if stash is not None:
            auto_trader._stash_entry_chart_confidence(candidate, stash, "exit_plan")
        return False, "entry failed: Order failed: 403 static IP"

    auto_trader._entry_claims.clear()
    try:
        with _process_patches(state, cand, events, opener):
            asyncio.run(auto_trader._process_locked({"NIFTY": cand.snap}, client=MagicMock()))
    finally:
        auto_trader._entry_claims.clear()
    return [e for e in events if e.get("event") == "ORDER_REJECTED"]


def test_order_rejected_row_shows_the_chart_score_it_was_sent_with():
    rows = _run(86.2)
    assert rows and rows[0]["chartConfidence"] == 86.2 and rows[0]["chartConfidenceSource"] == "exit_plan"


def test_no_score_when_the_attempt_never_reached_the_chart_check():
    rows = _run(None)
    assert rows and "chartConfidence" not in rows[0]
