"""Mega stage-ladder pullback exits — Oct 21 SENSEX 73400 PE giveback hole."""

from app.engines.explosion_profit import _evaluate_explosion_exit_core as _core_exit
from datetime import datetime, timedelta
from unittest.mock import patch

import pytest
from zoneinfo import ZoneInfo

from app.engines.explosion_profit import evaluate_explosion_exit
from app.engines.moment_stage_trail import profit_ladder_floor

from tests.test_moment_stage_trail import _settings

IST = ZoneInfo("Asia/Kolkata")


def _oct21_sensex_73400(*, pnl_pts: float, seconds: int = 400, since_peak: int = 200):
    from app.models.schemas import PaperTrade, Side, StrategyType

    entry = 340.33
    return PaperTrade(
        id="03ed488f",
        symbol="SENSEX",
        side=Side.PUT,
        strike=73400.0,
        entryPremium=entry,
        currentPremium=entry + pnl_pts,
        lots=26,
        openedAt=datetime.now(IST) - timedelta(seconds=seconds),
        strategyType=StrategyType.EXPLOSIVE,
        bestPnlPoints=47.67,
        maxLtp=entry + 47.67,
        entryContext={
            "maxProfitCapture": True,
            "momentStageLadder": True,
            "projectedMaxTp": 800.0,
            "stageSize": 75.0,
            "tpRungLadder": True,
            "tpRungsPts": [28.0, 36.0, 75.0, 150.0, 225.0, 300.0, 375.0, 450.0, 525.0, 600.0, 675.0, 750.0, 800.0],
            "exitPlan": {
                "projectedMaxTp": 800.0,
                "stageSize": 75.0,
                "trailArmPoints": 28.21,
                "microTargetPoints": 27.0,
            },
        },
    )


@patch("app.engines.explosion_profit.get_settings")
@patch("app.engines.moment_stage_trail.get_settings")
def test_mega_runner_unified_ladder_arms_at_14pct_gain(mock_ms, mock_s):
    s = _settings()
    mock_s.return_value = s
    mock_ms.return_value = s
    trade = _oct21_sensex_73400(pnl_pts=47.0)
    floor, layer = profit_ladder_floor(trade, 47.67, settings=s)
    assert layer == "peak_keep"
    assert floor == pytest.approx(47.67 * 0.75, rel=0.01)


def test_mega_projected_defers_unified_peak_keep_below_stage_one():
    from app.models.schemas import PaperTrade, Side, StrategyType

    s = _settings()
    entry = 308.98
    trade = PaperTrade(
        id="nov5",
        symbol="SENSEX",
        side=Side.CALL,
        strike=79000.0,
        entryPremium=entry,
        currentPremium=entry + 49.0,
        lots=29,
        openedAt=datetime.now(IST),
        strategyType=StrategyType.EXPLOSIVE,
        entryContext={
            "maxProfitCapture": True,
            "momentStageLadder": True,
            "projectedMaxTp": 1409.0,
            "stageSize": 75.0,
            "exitPlan": {"projectedMaxTp": 1409.0, "stageSize": 75.0},
        },
    )
    assert profit_ladder_floor(trade, 65.52, settings=s) is None
    floor, layer = profit_ladder_floor(trade, 76.0, settings=s)
    assert layer == "peak_keep"


@patch("app.engines.ict_breakout_monitor._ict_max_profit_trade", return_value=True)
@patch("app.engines.explosion_profit.get_settings")
@patch("app.engines.moment_stage_trail.get_settings")
def test_oct21_73400_hole_take_banks_green_on_fast_pullback(mock_ms, mock_s, _mp):
    import app.engines.explosion_profit as ep

    s = _settings()
    mock_s.return_value = s
    mock_ms.return_value = s
    trade = _oct21_sensex_73400(pnl_pts=10.7)
    with patch.object(ep, "_hold_seconds", return_value=400):
        with patch.object(ep, "_seconds_since_peak", return_value=200):
            reason, pnl_inr = evaluate_explosion_exit(
                trade, trade.currentPremium, "EXPLODING", 20, live_velocity_3s=-0.5,
            )
    assert reason in (
        "explosion_profit_ladder_peak_keep",
        "explosion_tp_rung_between_fade",
        "explosion_tp_rung_floor_hole",
        "explosion_tp_rung_floor",
    )
    assert pnl_inr > 0


@patch("app.engines.ict_breakout_monitor._ict_max_profit_trade", return_value=True)
@patch("app.engines.explosion_profit.get_settings")
@patch("app.engines.moment_stage_trail.get_settings")
def test_oct21_73400_red_giveback_after_mega_peak(mock_ms, mock_s, _mp):
    import app.engines.explosion_profit as ep

    s = _settings()
    mock_s.return_value = s
    mock_ms.return_value = s
    trade = _oct21_sensex_73400(pnl_pts=-16.3)
    with patch.object(ep, "_hold_seconds", return_value=400):
        with patch.object(ep, "_seconds_since_peak", return_value=200):
            # Core stack still picks this exit; the public evaluate_explosion_exit now
            # holds profit-protection exits under entry (test_profit_lock_hold_below_entry.py).
            reason, _ = _core_exit(
                trade, trade.currentPremium, "EXPLODING", 20, live_velocity_3s=-0.5,
            )
    assert reason in (
        "explosion_profit_ladder_peak_keep",
        "explosion_tp_rung_red_giveback",
        "explosion_stage_runner_red_giveback",
        "explosion_early_green_breakeven",
    )


@patch("app.engines.ict_breakout_monitor._ict_max_profit_trade", return_value=True)
@patch("app.engines.explosion_profit.get_settings")
@patch("app.engines.moment_stage_trail.get_settings")
def test_oct21_73400_red_giveback_without_three_minute_peak_wait(mock_ms, mock_s, _mp):
    import app.engines.explosion_profit as ep

    s = _settings()
    mock_s.return_value = s
    mock_ms.return_value = s
    trade = _oct21_sensex_73400(pnl_pts=-20.0)
    with patch.object(ep, "_hold_seconds", return_value=120):
        with patch.object(ep, "_seconds_since_peak", return_value=50):
            # Core stack still picks this exit; the public evaluate_explosion_exit now
            # holds profit-protection exits under entry (test_profit_lock_hold_below_entry.py).
            reason, _ = _core_exit(
                trade, trade.currentPremium, "EXPLODING", 20, live_velocity_3s=-1.0,
            )
    assert reason in (
        "explosion_stage_runner_red_giveback",
        "explosion_profit_ladder_peak_keep",
        "explosion_tp_rung_red_giveback",
        "explosion_runner_profit_guard",
    )


@patch("app.engines.ict_breakout_monitor._ict_max_profit_trade", return_value=True)
@patch("app.engines.explosion_profit.get_settings")
@patch("app.engines.moment_stage_trail.get_settings")
def test_oct21_73400_holds_at_peak(mock_ms, mock_s, _mp):
    import app.engines.explosion_profit as ep

    s = _settings()
    mock_s.return_value = s
    mock_ms.return_value = s
    trade = _oct21_sensex_73400(pnl_pts=47.67)
    with patch.object(ep, "_hold_seconds", return_value=400):
        with patch.object(ep, "_seconds_since_peak", return_value=30):
            reason, _ = evaluate_explosion_exit(
                trade, trade.currentPremium, "EXPLODING", 20, live_velocity_3s=1.0,
            )
    assert reason is None


def test_oct21_73400_falling_through_75_line_sells_before_three_minutes():
    """After the high, a falling print under the 75% line sells. A 12s dip holds."""
    from app.config import Settings
    from app.engines.explosion_profit import unified_profit_ladder_exit_reason

    s = Settings()
    entry = 340.33
    best = 47.67
    floor = round(best * 0.75, 2)
    under = floor - 8.0

    def _at(age: int, pnl: float, v3: float):
        trade = _oct21_sensex_73400(pnl_pts=pnl, seconds=400)
        trade.maxLtpAt = datetime.now(IST) - timedelta(seconds=age)
        with patch("app.config.get_settings", lambda: s), patch(
            "app.engines.explosion_profit.get_settings", lambda: s
        ), patch("app.engines.moment_stage_trail.get_settings", lambda: s):
            return unified_profit_ladder_exit_reason(
                trade, best=best, pnl_pts=pnl, hold_seconds=400, live_velocity_3s=v3,
            )

    assert _at(12, under, -1.0) is None
    assert _at(50, under, -1.0) == "explosion_profit_ladder_peak_keep"
    assert _at(50, under, 0.4) is None
    assert _at(50, -8.0, -1.0) == "explosion_profit_ladder_peak_keep"


@patch("app.engines.ict_breakout_monitor._ict_max_profit_trade", return_value=True)
def test_oct29_sensex_73000_shallow_hole_defers_stage_runner_hole_take(_mp):
    """Oct 29: +52pt peak, +35pt on pullback — tape later 830+; hole-take was too eager."""
    from app.config import Settings
    from app.engines.explosion_profit import stage_runner_mega_pullback_exit_reason
    from app.models.schemas import PaperTrade, Side, StrategyType

    s = Settings()
    entry = 753.5
    best = 52.3
    pnl = 34.65
    trade = PaperTrade(
        id="oct29-sensex",
        symbol="SENSEX",
        side=Side.CALL,
        strike=73000.0,
        entryPremium=entry,
        currentPremium=entry + pnl,
        lots=11,
        openedAt=datetime.now(IST) - timedelta(seconds=180),
        strategyType=StrategyType.EXPLOSIVE,
        bestPnlPoints=best,
        maxLtp=entry + best,
        maxLtpAt=datetime.now(IST) - timedelta(seconds=55),
        entryContext={
            "maxProfitCapture": True,
            "momentStageLadder": True,
            "projectedMaxTp": 800.0,
            "stageSize": 75.0,
            "momentType": "first_lift_local_base",
            "exitPlan": {"projectedMaxTp": 800.0, "stageSize": 75.0},
        },
    )
    with patch("app.engines.explosion_profit.get_settings", return_value=s), patch(
        "app.engines.moment_stage_trail.get_settings", return_value=s
    ):
        reason = stage_runner_mega_pullback_exit_reason(
            trade,
            best=best,
            pnl_pts=pnl,
            hold_seconds=180,
            live_velocity_3s=-0.5,
        )
    assert reason is None
    # Deep hole like Oct 21 still books.
    deep_pnl = 10.7
    trade.currentPremium = entry + deep_pnl
    with patch("app.engines.explosion_profit.get_settings", return_value=s), patch(
        "app.engines.moment_stage_trail.get_settings", return_value=s
    ):
        reason = stage_runner_mega_pullback_exit_reason(
            trade,
            best=best,
            pnl_pts=deep_pnl,
            hold_seconds=400,
            live_velocity_3s=-0.5,
        )
    assert reason == "explosion_stage_runner_hole_take"


@patch("app.engines.ict_breakout_monitor._ict_max_profit_trade", return_value=True)
def test_nov16_82200_pre_stage_pullback_defers_shallow_hole_take(_mp):
    """Nov 16: +35pt best → +9pt on first dip — hold for stage-one / continuation rip."""
    from app.config import Settings
    from app.engines.explosion_profit import stage_runner_mega_pullback_exit_reason
    from app.models.schemas import PaperTrade, Side, StrategyType

    s = Settings()
    entry = 595.5
    best = 34.9
    pnl = 9.0
    trade = PaperTrade(
        id="nov16-82200",
        symbol="SENSEX",
        side=Side.CALL,
        strike=82200.0,
        entryPremium=entry,
        currentPremium=entry + pnl,
        lots=2,
        openedAt=datetime.now(IST) - timedelta(seconds=180),
        strategyType=StrategyType.EXPLOSIVE,
        bestPnlPoints=best,
        maxLtp=entry + best,
        maxLtpAt=datetime.now(IST) - timedelta(seconds=55),
        entryContext={
            "maxProfitCapture": True,
            "momentStageLadder": True,
            "projectedMaxTp": 800.0,
            "stageSize": 75.0,
            "exitPlan": {"projectedMaxTp": 800.0, "stageSize": 75.0},
        },
    )
    with patch("app.engines.explosion_profit.get_settings", return_value=s), patch(
        "app.engines.moment_stage_trail.get_settings", return_value=s
    ):
        reason = stage_runner_mega_pullback_exit_reason(
            trade,
            best=best,
            pnl_pts=pnl,
            hold_seconds=180,
            live_velocity_3s=-0.5,
        )
    assert reason is None


@patch("app.engines.ict_breakout_monitor._ict_max_profit_trade", return_value=True)
def test_nov17_82600_shallow_hole_deferred_for_continuation(_mp):
    """Nov 17 SENSEX 82600 CE: +32pt peak, +6.8pt pullback — hold for afternoon leg."""
    from app.config import Settings
    from app.engines.explosion_profit import stage_runner_mega_pullback_exit_reason
    from app.models.schemas import PaperTrade, Side, StrategyType

    s = Settings()
    entry = 446.95
    best = 32.35
    pnl = 6.8
    trade = PaperTrade(
        id="nov17-82600",
        symbol="SENSEX",
        side=Side.CALL,
        strike=82600.0,
        entryPremium=entry,
        currentPremium=entry + pnl,
        lots=2,
        openedAt=datetime.now(IST) - timedelta(seconds=600),
        strategyType=StrategyType.EXPLOSIVE,
        bestPnlPoints=best,
        maxLtp=entry + best,
        maxLtpAt=datetime.now(IST) - timedelta(seconds=120),
        entryContext={
            "maxProfitCapture": True,
            "momentStageLadder": True,
            "projectedMaxTp": 800.0,
            "stageSize": 75.0,
            "exitPlan": {"projectedMaxTp": 800.0, "stageSize": 75.0, "stopPoints": 40.0},
        },
    )
    with patch("app.engines.explosion_profit.get_settings", return_value=s), patch(
        "app.engines.moment_stage_trail.get_settings", return_value=s
    ):
        reason = stage_runner_mega_pullback_exit_reason(
            trade,
            best=best,
            pnl_pts=pnl,
            hold_seconds=600,
            live_velocity_3s=-0.5,
        )
    assert reason is None
