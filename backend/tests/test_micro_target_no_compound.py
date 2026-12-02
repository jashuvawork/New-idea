"""Live chart refresh must not compound microTargetPoints (Dec02 NIFTY 25550 PE: 1.4e12 pts)."""

from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

import pytest

from app.engines.chart_exit_levels import refresh_open_trade_chart_plan
from app.models.schemas import Breadth, MarketPhase, PaperTrade, Side, StrategyType, SymbolSnapshot


def _trade(side: Side, **plan) -> PaperTrade:
    return PaperTrade(
        id=f"micro-{side.value}",
        symbol="NIFTY",
        side=side,
        strike=25550.0,
        lots=3,
        entryPremium=154.7,
        currentPremium=160.0,
        openedAt=datetime.now(timezone.utc),
        strategyType=StrategyType.EXPLOSIVE,
        bestPnlPoints=5.0,
        entryContext={"exitPlan": {"stopPoints": 27.85, "targetPoints": 26.7, "trailArmPoints": 8.25, **plan}},
    )


def _snap() -> SymbolSnapshot:
    return SymbolSnapshot(
        symbol="NIFTY",
        timestamp=datetime.now(timezone.utc),
        marketPhase=MarketPhase.LIVE_MARKET,
        dataAvailable=True,
        spot=25550.0,
        breadth=Breadth(bias="NEUTRAL", score=50, aligned=False),
    )


def _inflating_merge(plan, *_a, **_k):
    """Mimic merge_chart_into_exit_plan high-confidence blend: micro × 1.1 every refresh."""
    out = dict(plan)
    out["microTargetPoints"] = float(plan.get("microTargetPoints") or 0) * 1.1
    out["chartConfidence"] = 80.0
    return out


@pytest.mark.parametrize("side", [Side.CALL, Side.PUT])
def test_three_hundred_refreshes_do_not_compound_micro(side):
    s = MagicMock(chart_exit_levels_enabled=True, chart_exit_refresh_seconds=0)
    trade = _trade(side, microTargetPoints=4.0)
    with patch("app.engines.chart_exit_levels.get_settings", return_value=s), patch(
        "app.engines.chart_exit_levels.merge_chart_into_exit_plan", side_effect=_inflating_merge
    ), patch("app.engines.chart_exit_levels.update_live_chart_trail", side_effect=lambda t, _s: t.entryContext["exitPlan"]):
        for _ in range(300):
            plan = refresh_open_trade_chart_plan(trade, _snap())
    assert plan["entryMicroTargetPoints"] == 4.0
    assert plan["microTargetPoints"] == pytest.approx(4.4)  # one blend step from entry, not 1.1**300


@pytest.mark.parametrize("side", [Side.CALL, Side.PUT])
def test_already_compounded_plan_is_capped_at_target(side):
    s = MagicMock(chart_exit_levels_enabled=True, chart_exit_refresh_seconds=0)
    trade = _trade(side, microTargetPoints=1444223322770.32)
    with patch("app.engines.chart_exit_levels.get_settings", return_value=s), patch(
        "app.engines.chart_exit_levels.merge_chart_into_exit_plan", side_effect=_inflating_merge
    ), patch("app.engines.chart_exit_levels.update_live_chart_trail", side_effect=lambda t, _s: t.entryContext["exitPlan"]):
        plan = refresh_open_trade_chart_plan(trade, _snap())
    assert plan["microTargetPoints"] <= 26.7
    assert plan["entryMicroTargetPoints"] <= 26.7
