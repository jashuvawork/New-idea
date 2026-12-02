"""SENSEX planned stop fires during the 300s min-hold on 2+ DTE (CE/PE); NIFTY keeps the hold.

Paths mirror Nov25 83600 PE / Nov26 84400 CE (−40 hit at 104s / 147s) moved to a far
expiry — on their real 0–1 DTE days near_expiry_price_stop owns the exit.
"""

from datetime import datetime
from unittest.mock import patch
from zoneinfo import ZoneInfo

from app.config import Settings
from app.engines.explosion_profit import (
    ExplosionExitParams,
    early_hold_hard_stop_reason,
    evaluate_explosion_exit,
)
from app.models.schemas import PaperTrade, Side, StrategyType

IST = ZoneInfo("Asia/Kolkata")


def _trade(symbol: str, side: Side, entry: float, stop: float, *, far_expiry: bool = True) -> PaperTrade:
    return PaperTrade(
        id=f"ehs-{symbol}-{side.value}",
        symbol=symbol,
        side=side,
        strike=83600.0 if symbol == "SENSEX" else 25800.0,
        entryPremium=entry,
        currentPremium=entry,
        lots=8,
        openedAt=datetime(2026, 11, 25, 13, 28, 5, tzinfo=IST),
        strategyType=StrategyType.EXPLOSIVE,
        bestPnlPoints=1.1,
        sessionDate="2026-11-25",
        entryContext={
            "selectionMode": "explosion",
            "explosionTier": "ELITE",
            # Far expiry so the 0–1 DTE near-expiry price stop does not apply.
            "optionExpiry": "2026-12-31" if far_expiry else "2026-11-25",
            "sessionDate": "2026-11-25",
            "exitPlan": {"stopPoints": stop, "entryStopPoints": stop, "adaptiveStop": True},
        },
    )


def _params(stop: float) -> ExplosionExitParams:
    return ExplosionExitParams(
        stop_points=stop,
        target_points=80.0,
        trail_arm_points=8.0,
        trail_keep_ratio=0.75,
        adaptive_stop=True,
    )


def _evaluate(trade: PaperTrade, premium: float, hold: float, settings: Settings):
    with patch("app.engines.explosion_profit._hold_seconds", return_value=hold):
        with patch("app.engines.explosion_profit.get_settings", return_value=settings):
            return evaluate_explosion_exit(
                trade,
                premium,
                "ELITE",
                lot_multiplier=20,
                params=_params(40.0),
                live_velocity_3s=-0.5,
            )


def test_sensex_put_stops_at_plan_inside_min_hold():
    """83600 PE path: −40 at 104s, then −125 inside the 300s hold."""
    trade = _trade("SENSEX", Side.PUT, 429.4, 40.0)
    reason, pnl = _evaluate(trade, 389.0, 104.0, Settings())
    assert reason == "explosion_early_hold_hard_stop"
    assert pnl < 0


def test_sensex_call_stops_at_plan_inside_min_hold():
    """84400 CE path: −40 at 147s, exited −72 after the hold."""
    trade = _trade("SENSEX", Side.CALL, 232.2, 40.0)
    reason, _ = _evaluate(trade, 192.0, 147.0, Settings())
    assert reason == "explosion_early_hold_hard_stop"


def test_sensex_dip_inside_plan_is_left_alone_ce_pe():
    for side in (Side.CALL, Side.PUT):
        trade = _trade("SENSEX", side, 429.4, 40.0)
        reason, _ = _evaluate(trade, 400.0, 120.0, Settings())
        assert reason != "explosion_early_hold_hard_stop"


def test_nifty_keeps_min_hold_ce_pe():
    """NIFTY early −stop dips recover 35% of the time on the tape — hold stays."""
    for side in (Side.CALL, Side.PUT):
        trade = _trade("NIFTY", side, 200.5, 33.2)
        assert (
            early_hold_hard_stop_reason(
                trade, pnl_pts=-40.0, hold_seconds=120.0, settings=Settings(),
            )
            is None
        )


def test_first_seconds_fill_noise_ignored():
    trade = _trade("SENSEX", Side.PUT, 429.4, 40.0)
    assert (
        early_hold_hard_stop_reason(
            trade, pnl_pts=-45.0, hold_seconds=5.0, settings=Settings(),
        )
        is None
    )


def test_disable_flag_and_symbol_list():
    trade = _trade("SENSEX", Side.CALL, 232.2, 40.0)
    off = Settings(early_hold_hard_stop_enabled=False)
    assert early_hold_hard_stop_reason(
        trade, pnl_pts=-41.0, hold_seconds=60.0, settings=off,
    ) is None
    nifty_too = Settings(early_hold_hard_stop_symbols_csv="SENSEX,NIFTY")
    n = _trade("NIFTY", Side.CALL, 200.5, 33.2)
    assert early_hold_hard_stop_reason(
        n, pnl_pts=-34.0, hold_seconds=60.0, settings=nifty_too,
    ) == "explosion_early_hold_hard_stop"


def test_no_planned_stop_means_no_early_stop():
    """Tier-default stops are not the plan — a mega leg without exitPlan.stopPoints is untouched."""
    trade = _trade("SENSEX", Side.PUT, 340.33, 40.0)
    trade.entryContext["exitPlan"] = {"projectedMaxTp": 800.0, "stageSize": 75.0}
    assert early_hold_hard_stop_reason(
        trade, pnl_pts=-60.0, hold_seconds=120.0, settings=Settings(),
    ) is None


def test_after_window_normal_stops_own_the_exit():
    """Nov25 SENSEX 84400 CE hit −40 at 715s and recovered to +22.6 under the normal owners."""
    trade = _trade("SENSEX", Side.CALL, 537.8, 40.0)
    assert early_hold_hard_stop_reason(
        trade, pnl_pts=-41.0, hold_seconds=715.0, settings=Settings(),
    ) is None


def test_zero_one_dte_left_to_near_expiry_price_stop():
    trade = _trade("SENSEX", Side.PUT, 429.4, 40.0, far_expiry=False)
    assert early_hold_hard_stop_reason(
        trade, pnl_pts=-45.0, hold_seconds=104.0, settings=Settings(),
    ) is None
