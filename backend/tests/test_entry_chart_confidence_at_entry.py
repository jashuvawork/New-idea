"""The chart confidence at entry is kept in its own field that the live refresh never rewrites.

entryChartConfidence is overwritten by the 30 s refresh (closed trades held the value from
just before the exit). Exit behaviour is unchanged; only the frozen copy is new. CE + PE.
"""

from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

import pytest

from app.engines.auto_trader import entry_chart_confidence_frozen
from app.engines.chart_exit_levels import refresh_open_trade_chart_plan
from app.models.schemas import Breadth, MarketPhase, PaperTrade, Side, StrategyType, SymbolSnapshot

SIDES = [Side.CALL, Side.PUT]


def _trade(side):
    ctx = {"exitPlan": {"stopPoints": 20.0, "targetPoints": 30.0, "chartConfidence": 92.0},
           "entryChartConfidence": 92.0, **entry_chart_confidence_frozen(92.04)}
    return PaperTrade(
        id=f"conf-{side.value}", symbol="NIFTY", side=side, strike=25650.0, lots=1,
        entryPremium=100.0, currentPremium=100.0, openedAt=datetime.now(timezone.utc),
        strategyType=StrategyType.EXPLOSIVE, entryContext=ctx,
    )


def _snap():
    return SymbolSnapshot(symbol="NIFTY", timestamp=datetime.now(timezone.utc),
                          marketPhase=MarketPhase.LIVE_MARKET, dataAvailable=True, spot=25650.0,
                          breadth=Breadth(bias="NEUTRAL", score=50, aligned=False))


def _merge_to(conf):
    def merge(plan, *_a, **_k):
        out = dict(plan)
        out["chartConfidence"] = conf
        return out
    return merge


def test_frozen_fields_shape():
    d = entry_chart_confidence_frozen(88.26)
    assert d["entryChartConfidenceAtEntry"] == 88.3
    assert d["entryChartConfidenceAtEntryAt"]


@pytest.mark.parametrize("side", SIDES)
def test_live_refresh_never_rewrites_frozen_entry_value(side):
    s = MagicMock(chart_exit_levels_enabled=True, chart_exit_refresh_seconds=0)
    trade = _trade(side)
    stamped_at = trade.entryContext["entryChartConfidenceAtEntryAt"]
    for live in (80.0, 61.0, 55.0):
        with patch("app.engines.chart_exit_levels.get_settings", return_value=s), patch(
            "app.engines.chart_exit_levels.merge_chart_into_exit_plan", side_effect=_merge_to(live)
        ), patch("app.engines.chart_exit_levels.update_live_chart_trail",
                 side_effect=lambda t, _s: t.entryContext["exitPlan"]):
            refresh_open_trade_chart_plan(trade, _snap())
    ctx = trade.entryContext
    # Existing behaviour (exit tuning) unchanged: the legacy field follows the live chart.
    assert ctx["entryChartConfidence"] == 55.0
    # The true entry value is untouched.
    assert ctx["entryChartConfidenceAtEntry"] == 92.0
    assert ctx["entryChartConfidenceAtEntryAt"] == stamped_at


def test_execute_entry_stamps_frozen_value():
    import inspect

    from app.engines import auto_trader

    src = inspect.getsource(auto_trader)
    assert "**entry_chart_confidence_frozen(entry_chart_conf)" in src
