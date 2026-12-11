"""Best-only cycle: an unaffordable pick does not use up the attempt — try the next one."""

import asyncio
import copy
from unittest.mock import MagicMock, patch

from app.config import Settings
from app.engines import auto_trader
from app.models.schemas import AutoTraderState
from tests.test_entry_preorder_concurrency import (
    _archived_24200_pe_candidate,
    _process_patches,
)


def _cands(n):
    base = _archived_24200_pe_candidate()
    out = []
    for i in range(n):
        c = copy.copy(base)
        c.strike = 24200.0 + 50 * i
        out.append(c)
    return out


def _run(cands, outcomes, **settings_overrides):
    """outcomes: strike -> (opened, reason). Returns the strikes the opener saw."""
    state = AutoTraderState(running=True)
    seen: list[float] = []
    events: list[dict] = []

    def select(*_a, **kwargs):
        excluded = kwargs.get("excluded_keys") or set()
        for c in cands:
            if f"{c.symbol}:{c.side.value}:{float(c.strike):g}" not in excluded:
                return c
        return None

    async def opener(candidate, *_a, **_k):
        seen.append(candidate.strike)
        return outcomes.get(candidate.strike, (False, "exec_mtf_premium_1m_fading"))

    auto_trader._entry_claims.clear()
    try:
        with _process_patches(state, cands[0], events, opener) as stack:
            stack.enter_context(patch.object(auto_trader, "find_best_entry", select))
            if settings_overrides:
                settings = Settings(
                    auto_trading_enabled=True,
                    ftv_ranked_allocation_enabled=True,
                    ftv_allocation_max_positions=1,
                    **settings_overrides,
                )
                stack.enter_context(
                    patch.object(auto_trader, "get_settings", lambda: settings)
                )
            asyncio.run(auto_trader._process_locked({"NIFTY": cands[0].snap}, client=MagicMock()))
    finally:
        auto_trader._entry_claims.clear()
    return seen, events


def test_default_setting():
    assert Settings().selector_skip_unaffordable_max_per_cycle == 3


def test_unaffordable_pick_skipped_and_next_best_opens():
    cands = _cands(3)
    seen, events = _run(cands, {
        24200.0: (False, "ftv_capital_insufficient_for_one_lot"),
        24250.0: (True, "opened"),
    })
    assert seen == [24200.0, 24250.0]
    rejected = [e for e in events if e.get("event") == "ORDER_REJECTED"]
    assert [e["reason"] for e in rejected] == ["ftv_capital_insufficient_for_one_lot"]


def test_allocation_below_one_lot_also_skips():
    cands = _cands(2)
    seen, _ = _run(cands, {
        24200.0: (False, "ftv_allocation_below_one_lot"),
        24250.0: (True, "opened"),
    })
    assert seen == [24200.0, 24250.0]


def test_other_rejects_still_use_the_single_attempt():
    cands = _cands(3)
    seen, _ = _run(cands, {24200.0: (False, "exec_mtf_premium_1m_fading")})
    assert seen == [24200.0]


def test_at_most_three_unaffordable_skips_per_cycle():
    cands = _cands(6)
    unaffordable = {c.strike: (False, "ftv_capital_insufficient_for_one_lot") for c in cands}
    seen, _ = _run(cands, unaffordable)
    assert seen == [24200.0, 24250.0, 24300.0, 24350.0]  # 1 attempt + 3 skips


def test_skip_then_ordinary_reject_ends_cycle():
    cands = _cands(4)
    seen, _ = _run(cands, {
        24200.0: (False, "ftv_capital_insufficient_for_one_lot"),
        24250.0: (False, "exec_premium_fading_at_execution"),
    })
    assert seen == [24200.0, 24250.0]


def test_skips_disabled_by_setting():
    cands = _cands(3)
    seen, _ = _run(
        cands,
        {24200.0: (False, "ftv_capital_insufficient_for_one_lot")},
        selector_skip_unaffordable_max_per_cycle=0,
    )
    assert seen == [24200.0]
