"""Profit-protection exits never sell under entry; stops still do (CE + PE)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest

from app.engines import explosion_profit as ep
from app.engines.profit_lock_hold import (
    hold_profit_lock_below_entry,
    is_profit_lock_exit,
)
from app.models.schemas import PaperTrade, Side, StrategyType
from tests.mock_defaults import settings_mock


def _trade(side: Side, entry: float = 35.95, best: float = 10.0) -> PaperTrade:
    return PaperTrade(
        id=f"t-{side.value}",
        symbol="NIFTY",
        side=side,
        strike=25450,
        lots=7,
        entryPremium=entry,
        currentPremium=entry,
        openedAt=datetime.now(timezone.utc) - timedelta(minutes=15),
        strategyType=StrategyType.EXPLOSIVE,
        bestPnlPoints=best,
    )


SIDES = [Side.CALL, Side.PUT]


@pytest.mark.parametrize(
    "reason",
    [
        "explosion_peak_keep_trail",
        "explosion_profit_ladder_peak_keep",
        "explosion_trail_sl",
        "explosion_trail_lock",
        "explosion_tp_rung_floor",
        "explosion_stage_runner_red_giveback",
        "explosion_peak_fade_breakeven",
        "explosion_half_tp_profit_lock",
        "adaptive_trail_sl",
    ],
)
def test_profit_lock_reasons_detected(reason: str) -> None:
    assert is_profit_lock_exit(reason)


@pytest.mark.parametrize(
    "reason",
    [
        "explosion_stop_loss",
        "explosion_planned_stop_hit",
        "explosion_emergency_stop",
        "explosion_never_green_stop",
        "explosion_never_green_hard_stop",
        "explosion_barely_green_stop",
        "explosion_failed_launch",
        "chop_second_tier_stop_loss",
        "adaptive_stop_loss",
        "session_close_force_exit",
        None,
    ],
)
def test_stop_reasons_never_held(reason) -> None:
    assert not is_profit_lock_exit(reason)


@pytest.mark.parametrize("side", SIDES)
def test_peak_keep_below_entry_is_held(side: Side) -> None:
    tr = _trade(side)
    s = settings_mock()
    assert hold_profit_lock_below_entry(tr, "explosion_peak_keep_trail", 35.55, settings=s)
    assert tr.entryContext["profitLockHeldBelowEntry"] == 1
    assert tr.entryContext["profitLockHeldReason"] == "explosion_peak_keep_trail"


@pytest.mark.parametrize("side", SIDES)
def test_peak_keep_above_entry_still_sells(side: Side) -> None:
    tr = _trade(side)
    s = settings_mock()
    assert not hold_profit_lock_below_entry(tr, "explosion_peak_keep_trail", 43.2, settings=s)


@pytest.mark.parametrize("side", SIDES)
def test_stop_loss_below_entry_still_sells(side: Side) -> None:
    tr = _trade(side)
    s = settings_mock()
    assert not hold_profit_lock_below_entry(tr, "explosion_stop_loss", 27.0, settings=s)


@pytest.mark.parametrize("side", SIDES)
def test_disabled_restores_old_behaviour(side: Side) -> None:
    tr = _trade(side)
    s = settings_mock()
    s.profit_lock_hold_below_entry_enabled = False
    assert not hold_profit_lock_below_entry(tr, "explosion_peak_keep_trail", 35.55, settings=s)


@pytest.mark.parametrize("side", SIDES)
def test_min_pnl_points_buffer(side: Side) -> None:
    tr = _trade(side)
    s = settings_mock()
    s.profit_lock_hold_below_entry_min_pnl_points = 1.0
    # +0.5 pt is under the 1.0 buffer — held; +1.5 sells.
    assert hold_profit_lock_below_entry(tr, "explosion_trail_lock", 36.45, settings=s)
    assert not hold_profit_lock_below_entry(tr, "explosion_trail_lock", 37.45, settings=s)


@pytest.mark.parametrize("side", SIDES)
def test_evaluate_explosion_exit_holds_profit_lock_under_entry(side: Side) -> None:
    tr = _trade(side)
    with patch.object(
        ep, "_evaluate_explosion_exit_core",
        return_value=("explosion_peak_keep_trail", -182.0),
    ):
        reason, _ = ep.evaluate_explosion_exit(tr, 35.55, "ELITE", 65)
    assert reason is None


@pytest.mark.parametrize("side", SIDES)
def test_evaluate_explosion_exit_sells_profit_lock_above_entry(side: Side) -> None:
    tr = _trade(side)
    with patch.object(
        ep, "_evaluate_explosion_exit_core",
        return_value=("explosion_peak_keep_trail", 3299.0),
    ):
        reason, _ = ep.evaluate_explosion_exit(tr, 43.2, "ELITE", 65)
    assert reason == "explosion_peak_keep_trail"


@pytest.mark.parametrize("side", SIDES)
def test_evaluate_explosion_exit_stop_loss_unchanged(side: Side) -> None:
    tr = _trade(side)
    with patch.object(
        ep, "_evaluate_explosion_exit_core",
        return_value=("explosion_stop_loss", -4000.0),
    ):
        reason, _ = ep.evaluate_explosion_exit(tr, 27.0, "ELITE", 65)
    assert reason == "explosion_stop_loss"
