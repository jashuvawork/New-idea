"""Selector reject rows carry rank grade, penalties, timing and chart confidence (logging only)."""

from unittest.mock import patch

import pytest

from app.engines import trade_selector as ts
from app.models.schemas import Side, StrategyType


def _cand(side, *, meta=None, alert=None):
    return ts.EntryCandidate(
        symbol="NIFTY", snap=None, mode="explosion", score=90.0, side=side, strike=25800.0,
        premium=100.0, strategy_type=StrategyType.EXPLOSIVE, confidence=0.9, tqs=60.0,
        alert=alert, pretrade_meta=meta,
    )


RANKING = {
    "grade": "REJECT", "score": 19.0,
    "penalties": [{"code": "failed_launch", "points": 45.0}],
    "evidence": {"timingAssessment": "FAILED_LAUNCH", "chartConfidence": 82.5},
}


@pytest.mark.parametrize("side", [Side.CALL, Side.PUT])
def test_entry_read_from_ranking(side):
    read = ts.selector_entry_read(_cand(side, meta={"causalRanking": RANKING}, alert={"tier": "ELITE", "dailyMovePct": 12.0}))
    assert read == {
        "grade": "REJECT", "rankScore": 19.0, "penalties": ["failed_launch"],
        "timing": "FAILED_LAUNCH", "chartConfidence": 82.5, "tier": "ELITE", "dailyMovePct": 12.0,
    }


@pytest.mark.parametrize("side", [Side.CALL, Side.PUT])
def test_entry_read_falls_back_to_alert(side):
    read = ts.selector_entry_read(_cand(side, alert={"timingAssessment": {"assessment": "COLD"}, "chartConfidence": 70}))
    assert read == {"timing": "COLD", "chartConfidence": 70}


@pytest.mark.parametrize("side", [Side.CALL, Side.PUT])
def test_reject_row_includes_entry_read(side):
    seen = {}

    def _rec(symbol, side_s, strike, reason, **kw):
        seen.update(kw.get("extra") or {})
        return True

    with patch("app.services.radar_learning.record_funnel_gate_block", _rec):
        ts._record_selector_gate_rejection(_cand(side, meta={"causalRanking": RANKING}), "elite_timing_not_good_or_ok")
    assert seen["entryRead"]["timing"] == "FAILED_LAUNCH"
    assert seen["entryRead"]["penalties"] == ["failed_launch"]


def test_entry_read_never_breaks_existing_reject_context():
    from types import SimpleNamespace

    cand = SimpleNamespace(side=SimpleNamespace(value="PUT"), alert={"premium": 30.0})
    assert ts.selector_entry_read(cand) == {}
    assert ts._selector_reject_extra(cand, "elite_score_below_84") is not None
