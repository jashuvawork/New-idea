"""Planned stop is a hard price stop — no 300s / 600s hold clock (CE/PE, NIFTY + SENSEX)."""

from datetime import datetime
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest

from app.config import Settings
from app.engines.explosion_profit import (
    ExplosionExitParams,
    evaluate_explosion_exit,
    planned_stop_price_exit_reason,
)
from app.models.schemas import PaperTrade, Side, StrategyType

IST = ZoneInfo("Asia/Kolkata")

# Real trades on Nov25–Nov27 (moved to a far expiry; on their 0–1 DTE days
# near_expiry_price_stop owns the identical rule).
CASES = [
    # symbol, side, entry, stop, premium at breach, seconds after entry
    ("SENSEX", Side.PUT, 429.4, 40.0, 387.8, 103.0),   # Nov25 83600 PE: actual −115
    ("SENSEX", Side.CALL, 232.2, 40.0, 192.1, 147.0),  # Nov26 84400 CE: actual −72
    ("NIFTY", Side.CALL, 200.5, 33.2, 162.4, 416.0),   # Nov26 25850 CE: actual −44.6
    ("NIFTY", Side.PUT, 200.5, 33.2, 162.4, 416.0),    # PE mirror
]


def _trade(symbol, side, entry, stop, *, expiry="2026-12-31", tier="ELITE") -> PaperTrade:
    return PaperTrade(
        id=f"psp-{symbol}-{side.value}",
        symbol=symbol,
        side=side,
        strike=83600.0 if symbol == "SENSEX" else 25850.0,
        entryPremium=entry,
        currentPremium=entry,
        lots=4,
        openedAt=datetime(2026, 11, 26, 13, 46, 39, tzinfo=IST),
        strategyType=StrategyType.EXPLOSIVE,
        bestPnlPoints=3.0,
        sessionDate="2026-11-26",
        entryContext={
            "selectionMode": "explosion",
            "explosionTier": tier,
            "optionExpiry": expiry,
            "sessionDate": "2026-11-26",
            "exitPlan": {"stopPoints": stop, "entryStopPoints": stop, "adaptiveStop": True},
        },
    )


def _evaluate(trade, premium, hold, settings=None):
    params = ExplosionExitParams(
        stop_points=40.0,
        target_points=80.0,
        trail_arm_points=8.0,
        trail_keep_ratio=0.75,
        adaptive_stop=True,
    )
    with patch("app.engines.explosion_profit._hold_seconds", return_value=hold):
        with patch(
            "app.engines.explosion_profit.get_settings", return_value=settings or Settings(),
        ):
            return evaluate_explosion_exit(
                trade, premium, "ELITE", lot_multiplier=20, params=params, live_velocity_3s=-0.5,
            )


@pytest.mark.parametrize("symbol,side,entry,stop,premium,hold", CASES)
def test_planned_stop_fires_inside_hold_clocks(symbol, side, entry, stop, premium, hold):
    """Fires before the 300s executed-entry hold and the 600s ELITE hold."""
    reason, pnl = _evaluate(_trade(symbol, side, entry, stop), premium, hold)
    assert reason == "explosion_planned_stop_hit"
    assert pnl < 0


@pytest.mark.parametrize("side", [Side.CALL, Side.PUT])
def test_planned_stop_fires_after_hold_clocks_too(side):
    """No upper window — a deferred adaptive stop can no longer run past plan."""
    reason, _ = _evaluate(_trade("SENSEX", side, 442.5, 40.0), 392.0, 900.0)
    assert reason == "explosion_planned_stop_hit"


@pytest.mark.parametrize("symbol", ["NIFTY", "SENSEX"])
@pytest.mark.parametrize("side", [Side.CALL, Side.PUT])
def test_dip_inside_plan_is_left_alone(symbol, side):
    reason, _ = _evaluate(_trade(symbol, side, 200.0, 33.0), 180.0, 120.0)
    assert reason != "explosion_planned_stop_hit"


def test_no_planned_stop_means_no_hard_stop():
    """Tier defaults are not a plan — a mega leg without exitPlan.stopPoints is untouched."""
    trade = _trade("SENSEX", Side.PUT, 340.33, 40.0)
    trade.entryContext["exitPlan"] = {"projectedMaxTp": 800.0, "stageSize": 75.0}
    assert planned_stop_price_exit_reason(
        trade, pnl_pts=-60.0, hold_seconds=120.0, settings=Settings(),
    ) is None


def test_zero_one_dte_left_to_near_expiry_price_stop():
    trade = _trade("SENSEX", Side.PUT, 429.4, 40.0, expiry="2026-11-26")
    assert planned_stop_price_exit_reason(
        trade, pnl_pts=-45.0, hold_seconds=104.0, settings=Settings(),
    ) is None


def test_first_seconds_fill_noise_ignored():
    trade = _trade("NIFTY", Side.CALL, 200.5, 33.2)
    assert planned_stop_price_exit_reason(
        trade, pnl_pts=-40.0, hold_seconds=5.0, settings=Settings(),
    ) is None


def test_disable_flag_and_symbol_list():
    trade = _trade("NIFTY", Side.CALL, 200.5, 33.2)
    off = Settings(planned_stop_price_exit_enabled=False)
    assert planned_stop_price_exit_reason(
        trade, pnl_pts=-34.0, hold_seconds=60.0, settings=off,
    ) is None
    sensex_only = Settings(planned_stop_price_exit_symbols_csv="SENSEX")
    assert planned_stop_price_exit_reason(
        trade, pnl_pts=-34.0, hold_seconds=60.0, settings=sensex_only,
    ) is None
    assert planned_stop_price_exit_reason(
        trade, pnl_pts=-34.0, hold_seconds=60.0, settings=Settings(),
    ) == "explosion_planned_stop_hit"
