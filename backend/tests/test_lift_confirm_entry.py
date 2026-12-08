"""Lift-confirm entry — never buy a still-falling premium (CE + PE paired)."""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any, Optional
from unittest.mock import AsyncMock, patch

import pytest

from app.engines import lift_confirm_entry as lce
from app.models.schemas import Side


@dataclass
class _Cand:
    symbol: str
    side: Side
    strike: float
    premium: float
    mode: str = "explosion"
    score: float = 300.0
    tier: Optional[str] = "ELITE"
    snap: Any = None


def _s(enabled=True, lift=12.0, wait=1800.0, gap=20.0, cut=0.0):
    # cut=0 → always wait (isolates the lift mechanics); falling tests pass cut=10.
    return SimpleNamespace(
        lift_confirm_entry_falling_off_high_pct=cut,
        lift_confirm_entry_falling_lookback_seconds=300.0,
        lift_confirm_entry_min_history_seconds=120.0,
        lift_confirm_entry_enabled=enabled,
        lift_confirm_entry_min_lift_pct=lift,
        lift_confirm_entry_max_wait_seconds=wait,
        lift_confirm_entry_retry_min_interval_seconds=gap,
    )


@pytest.fixture(autouse=True)
def _clean():
    lce.reset_lift_confirm()
    # First _roll_day() in a worker clears history — roll before tests seed it.
    lce._roll_day()
    yield
    lce.reset_lift_confirm()


SIDES = [("SENSEX", Side.PUT, 83500.0), ("NIFTY", Side.CALL, 25650.0)]


@pytest.mark.parametrize("sym,side,strike", SIDES)
def test_first_confirmation_arms_and_blocks(sym, side, strike):
    blocked, reason, meta = lce.lift_confirm_blocked(_Cand(sym, side, strike, 175.0), settings=_s(), now=0)
    assert blocked and reason == "lift_confirm_armed"
    assert meta["needPremium"] == pytest.approx(196.0)


@pytest.mark.parametrize("sym,side,strike", SIDES)
def test_falling_premium_moves_low_then_lift_passes(sym, side, strike):
    s = _s()
    lce.lift_confirm_blocked(_Cand(sym, side, strike, 175.0), settings=s, now=0)
    # keeps sliding: low follows it, still blocked
    b, r, m = lce.lift_confirm_blocked(_Cand(sym, side, strike, 150.0), settings=s, now=60)
    assert b and r == "lift_confirm_waiting" and m["low"] == 150.0
    # +10 % off the new low — not enough (Dec 03: 6–10 % lifts still bought into the slide)
    b, r, _ = lce.lift_confirm_blocked(_Cand(sym, side, strike, 165.0), settings=s, now=90)
    assert b and r == "lift_confirm_waiting"
    # +12 % off the low (below the original arm price) — buy
    b, r, m = lce.lift_confirm_blocked(_Cand(sym, side, strike, 168.0), settings=s, now=120)
    assert not b and r == "lift_confirm_ok" and m["liftConfirm"] == "lifted"
    assert lce.lift_confirm_summary() == []


@pytest.mark.parametrize("sym,side,strike", SIDES)
def test_expired_arm_rearms(sym, side, strike):
    s = _s(wait=1800)
    lce.lift_confirm_blocked(_Cand(sym, side, strike, 100.0), settings=s, now=0)
    b, r, _ = lce.lift_confirm_blocked(_Cand(sym, side, strike, 120.0), settings=s, now=1801)
    assert b and r == "lift_confirm_armed"


def test_disabled_and_non_explosion_pass_through():
    c = _Cand("NIFTY", Side.CALL, 25650.0, 100.0)
    assert lce.lift_confirm_blocked(c, settings=_s(enabled=False), now=0) == (False, "ok", {})
    c2 = _Cand("NIFTY", Side.CALL, 25650.0, 100.0, mode="scalp")
    assert lce.lift_confirm_blocked(c2, settings=_s(), now=0) == (False, "ok", {})


def test_keys_are_independent_per_side():
    s = _s()
    lce.lift_confirm_blocked(_Cand("SENSEX", Side.PUT, 83500.0, 100.0), settings=s, now=0)
    b, r, _ = lce.lift_confirm_blocked(_Cand("SENSEX", Side.CALL, 83500.0, 110.0), settings=s, now=1)
    assert b and r == "lift_confirm_armed"


@pytest.mark.parametrize("sym,side,strike", SIDES)
def test_observer_tracks_low_and_due_after_lift(sym, side, strike):
    s = _s(gap=20)
    lce.lift_confirm_blocked(_Cand(sym, side, strike, 175.0), settings=s, now=0)
    prices = iter([160.0, 150.0, 165.0, 168.0])
    snaps = {sym: object()}
    with patch("app.engines.snapshot_fast.resolve_trade_premium", side_effect=lambda *a, **k: next(prices)):
        for t in (10, 20, 30):
            lce.observe_lift_confirm(snaps, settings=s, now=t)
            assert lce.due_lift_candidates(settings=s, now=t) == []
        lce.observe_lift_confirm(snaps, settings=s, now=40)  # 168 ≥ 150 × 1.12
    due = lce.due_lift_candidates(settings=s, now=40)
    assert len(due) == 1 and due[0].premium == 168.0 and due[0].snap is snaps[sym]
    # retry throttle
    assert lce.due_lift_candidates(settings=s, now=45) == []
    # the re-run passes the gate at the lifted price
    b, r, _ = lce.lift_confirm_blocked(due[0], settings=s, now=41)
    assert not b and r == "lift_confirm_ok"


def test_settings_defaults():
    from app.config import Settings

    st = Settings()
    assert st.lift_confirm_entry_enabled is True
    assert st.lift_confirm_entry_min_lift_pct == 12.0
    assert st.lift_confirm_entry_max_wait_seconds == 1800.0


def test_retry_runs_full_entry_path_and_records_funnel():
    from app.engines import auto_trader as at

    s = _s(gap=0)
    cand = _Cand("SENSEX", Side.PUT, 83500.0, 175.0)
    lce.lift_confirm_blocked(cand, settings=s, now=time.time())
    lce._pending["SENSEX:PUT:83500"].update(low=150.0, lastPremium=170.0)
    state = SimpleNamespace(openPaperTrades=[])
    opener = AsyncMock(return_value=(True, "opened"))
    funnel = AsyncMock()
    with patch.object(at, "get_settings", return_value=s), patch.object(
        at, "_open_from_candidate", opener
    ), patch.object(at, "_record_funnel_event_safe", funnel):
        skipped: list = []
        ok = asyncio.run(at._retry_lift_confirmed_entries(state, None, None, {}, "c1", skipped))
    assert ok is True
    assert opener.await_args.args[0].premium == 170.0
    assert funnel.await_args.args[0]["event"] == "ENTERED_LIFT_CONFIRM"


def test_retry_skipped_while_position_open():
    from app.engines import auto_trader as at
    from app.models.schemas import StrategyType

    s = _s(gap=0)
    s.selector_best_only_enabled = True
    lce.lift_confirm_blocked(_Cand("NIFTY", Side.CALL, 25650.0, 100.0), settings=s, now=time.time())
    lce._pending["NIFTY:CALL:25650"].update(low=80.0, lastPremium=100.0)
    state = SimpleNamespace(openPaperTrades=[SimpleNamespace(strategyType=StrategyType.EXPLOSIVE)])
    opener = AsyncMock(return_value=(True, "opened"))
    with patch.object(at, "get_settings", return_value=s), patch.object(at, "_open_from_candidate", opener):
        ok = asyncio.run(at._retry_lift_confirmed_entries(state, None, None, {}, "c1", []))
    assert ok is False and opener.await_count == 0


# ----------------------------------------------------------- falling-only condition


def _hist(key, prices, start=0.0, step=20.0):
    for i, p in enumerate(prices):
        lce.record_premium(key, p, start + i * step)
    return start + (len(prices) - 1) * step


@pytest.mark.parametrize("sym,side,strike", SIDES)
def test_falling_premium_waits(sym, side, strike):
    """Dec 03 shape: 224 → 175 over 5 min (−22 %) — arm and wait for the lift."""
    k = f"{sym}:{side.value}:{strike:g}"
    t = _hist(k, [224, 220, 210, 200, 192, 185, 180, 178, 176, 175, 176, 175, 175, 174, 175, 175])
    b, r, m = lce.lift_confirm_blocked(_Cand(sym, side, strike, 175.0), settings=_s(cut=10), now=t)
    assert b and r == "lift_confirm_armed" and m["offRecentHighPct"] < -10


@pytest.mark.parametrize("sym,side,strike", SIDES)
def test_rising_or_flat_premium_enters_now(sym, side, strike):
    k = f"{sym}:{side.value}:{strike:g}"
    t = _hist(k, [150, 152, 155, 158, 160, 163, 165, 168, 170, 172, 174, 175])
    b, r, m = lce.lift_confirm_blocked(_Cand(sym, side, strike, 175.0), settings=_s(cut=10), now=t)
    assert not b and r == "lift_confirm_not_falling"
    assert lce.lift_confirm_summary() == []


@pytest.mark.parametrize("sym,side,strike", SIDES)
def test_short_history_enters_now(sym, side, strike):
    k = f"{sym}:{side.value}:{strike:g}"
    t = _hist(k, [224, 175])  # 20 s of history only (e.g. just after a restart)
    b, r, _ = lce.lift_confirm_blocked(_Cand(sym, side, strike, 175.0), settings=_s(cut=10), now=t)
    assert not b and r == "lift_confirm_not_falling"


def test_observer_records_heatmap_history_for_both_sides():
    row = SimpleNamespace(strike=83500.0, callLtp=120.0, putLtp=175.0)
    snaps = {"SENSEX": SimpleNamespace(heatmap=[row])}
    lce.observe_lift_confirm(snaps, settings=_s(cut=10), now=100.0)
    assert list(lce._hist["SENSEX:CALL:83500"]) == [(100.0, 120.0)]
    assert list(lce._hist["SENSEX:PUT:83500"]) == [(100.0, 175.0)]
    lce.observe_lift_confirm(snaps, settings=_s(cut=10), now=500.0)
    assert len(lce._hist["SENSEX:PUT:83500"]) == 1  # pruned past the window


def test_falling_defaults():
    from app.config import Settings

    st = Settings()
    assert st.lift_confirm_entry_falling_off_high_pct == 10.0
    assert st.lift_confirm_entry_falling_lookback_seconds == 300.0
