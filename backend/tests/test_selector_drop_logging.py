"""Selector drop logging (Dec 09 RCA).

Dec 08's rollback removed ``extra`` from ``record_funnel_gate_block`` while
``_record_selector_gate_rejection`` still passed it, so every selector-stage
rejection raised a swallowed TypeError and wrote nothing. Several selector
filters also dropped candidates without any funnel row. On Dec 09 SENSEX
84400 CE (ELITE 100) vanished for 7 minutes with no recorded reason.

These tests use the real ``record_funnel_gate_block`` so a signature drift
cannot hide again. Logging only: no selection behaviour is asserted to change.
"""

from __future__ import annotations

import json
from contextlib import ExitStack
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest

from app.config import Settings
from app.models.schemas import (
    AutoTraderState,
    Breadth,
    MarketPhase,
    Regime,
    Side,
    SpotChart,
    StrategyType,
    SymbolSnapshot,
)
from app.services import radar_learning as rl

# These tests cover PUT entry logic too: run with both sides allowed (entry_sides_csv).
pytestmark = pytest.mark.usefixtures("allow_both_entry_sides")

IST = ZoneInfo("Asia/Kolkata")
SIDES = [Side.CALL, Side.PUT]


@pytest.fixture
def funnel(tmp_path):
    s = SimpleNamespace(
        trade_store_dir=str(tmp_path),
        radar_archive_dir="",
        radar_learning_enabled=True,
        radar_funnel_dedupe_seconds=60,
        radar_pipeline_history_enabled=True,
        radar_premium_tape_sample_seconds=10,
        radar_alerts_tape_enabled=False,
        radar_telemetry_fsync_enabled=False,
    )
    with ExitStack() as stack:
        for target in (
            "app.services.radar_learning.get_settings",
            "app.services.radar_archive.get_settings",
            "app.services.radar_health.get_settings",
        ):
            stack.enter_context(patch(target, return_value=s))
        rl.reset_learning_state_for_tests()
        rl.drain_deferred_funnel_rows()

        def rows() -> list[dict]:
            rl.drain_deferred_funnel_rows()
            date = datetime.now(IST).strftime("%Y-%m-%d")
            path = rl.funnel_path(date)
            if not path.exists():
                return []
            return [json.loads(x) for x in path.read_text().splitlines() if x.strip()]

        yield rows
        rl.drain_deferred_funnel_rows()
        rl.reset_learning_state_for_tests()


def _snap(symbol: str = "SENSEX") -> SymbolSnapshot:
    return SymbolSnapshot(
        symbol=symbol,
        timestamp=datetime.now(IST),
        marketPhase=MarketPhase.LIVE_MARKET,
        dataAvailable=True,
        tradeQualityScore=70.0,
        spot=84400.0,
        atmStrike=84400.0,
        regime=Regime.TREND_EXPANSION,
        breadth=Breadth(bias="NEUTRAL", score=50.0, aligned=True),
        spotChart=SpotChart(direction="NEUTRAL"),
    )


def _cand(side: Side, strike: float = 84400.0, score: float = 100.0):
    from app.engines.trade_selector import EntryCandidate

    return EntryCandidate(
        symbol="SENSEX",
        snap=_snap(),
        mode="explosion",
        score=score,
        side=side,
        strike=strike,
        premium=303.0,
        strategy_type=StrategyType.EXPLOSIVE,
        confidence=score,
        tqs=70.0,
        tier="ELITE",
        alert={"side": side.value, "strike": strike, "tier": "ELITE", "premium": 303.0},
    )


@pytest.mark.parametrize("side", ["CALL", "PUT"])
def test_gate_block_accepts_extra_without_overriding_core_fields(funnel, side):
    assert rl.record_funnel_gate_block(
        "SENSEX", side, 84400.0, "elite_timing_not_good_or_ok",
        extra={"reason": "ignored", "premium": 303.0, "tier": "ELITE", "skip": None},
    )
    (row,) = funnel()
    assert row["reason"] == "elite_timing_not_good_or_ok"
    assert row["side"] == side
    assert row["premium"] == 303.0 and row["tier"] == "ELITE"
    assert "skip" not in row


@pytest.mark.parametrize("side", SIDES)
def test_selector_gate_rejection_writes_row(funnel, side):
    """Dec 08 regression: this call raised a swallowed TypeError and wrote nothing."""
    from app.engines.trade_selector import _record_selector_gate_rejection

    _record_selector_gate_rejection(_cand(side), "elite_score_below_78")
    rows = funnel()
    assert [(r["key"], r["reason"], r["stage"]) for r in rows] == [
        (f"SENSEX:{side.value}:84400", "elite_score_below_78", "SELECTOR_GATE"),
    ]


@pytest.mark.parametrize("side", SIDES)
def test_record_selector_drops_logs_only_removed(funnel, side):
    from app.engines.trade_selector import _record_selector_drops

    kept, dropped = _cand(side, 84300.0), _cand(side, 84400.0, score=96.9)
    _record_selector_drops([kept, dropped], [kept], lambda c: f"why_{int(c.strike)}")
    rows = funnel()
    assert [(r["key"], r["reason"], r["stage"]) for r in rows] == [
        (f"SENSEX:{side.value}:84400", "why_84400", "SELECTOR_FILTER"),
    ]
    assert rows[0]["selectorScore"] == 96.9


@pytest.mark.parametrize("side", SIDES)
def test_preorder_suppression_drop_is_logged(funnel, side):
    from app.engines import trade_selector as ts

    c = _cand(side)
    with patch.object(ts, "candidate_preorder_rejection_suppressed", return_value=True):
        assert ts._exclude_preorder_rejected_candidates([c]) == []
    assert [r["reason"] for r in funnel()] == ["preorder_reject_leg_suppressed"]


def _find_best_with(side: Side, settings: Settings, **patches):
    from app.engines import trade_selector as ts

    cand = _cand(side)
    with ExitStack() as stack:
        stack.enter_context(patch.object(ts, "get_settings", return_value=settings))
        stack.enter_context(
            patch.object(ts, "_explosion_candidates", return_value=[cand]),
        )
        for name, value in patches.items():
            stack.enter_context(patch.object(ts, name, value))
        return ts.find_best_entry({"SENSEX": cand.snap}, AutoTraderState())


@pytest.mark.parametrize("side", SIDES)
def test_find_best_entry_logs_pretrade_drop(funnel, side):
    def _drop_all(candidates, state, snapshots):
        for c in candidates:
            c.pretrade_meta = {**(c.pretrade_meta or {}), "pretradeBlock": "pretrade_rank_below_65"}
        return []

    settings = Settings(
        ftv_elite_top_only_enabled=False,
        top_moments_only_enabled=False,
        elite_trade_engine_enabled=False,
        missed_explosion_promote_enabled=False,
    )
    with patch(
        "app.engines.trade_ranking.rank_entry_candidate",
        return_value={"grade": "A", "evidence": {"tier": "ELITE"}},
    ):
        result = _find_best_with(side, settings, filter_candidates_pretrade=_drop_all)
    assert result is None
    rows = [r for r in funnel() if r["stage"] == "SELECTOR_PRETRADE"]
    assert [(r["key"], r["reason"]) for r in rows] == [
        (f"SENSEX:{side.value}:84400", "pretrade_rank_below_65"),
    ]


@pytest.mark.parametrize("side", SIDES)
def test_find_best_entry_logs_ftv_policy_reject(funnel, side):
    """Selector-gate rejects (here FTV policy) reach the funnel again after the Dec 08 drift."""
    from app.engines.trade_ranking import FtvAuthorization

    settings = Settings(
        selector_best_only_enabled=True,
        ftv_elite_top_only_enabled=True,
        top_moments_only_enabled=False,
        elite_trade_engine_enabled=False,
        explosion_elite_exploding_only=False,
    )
    with patch(
        "app.engines.trade_ranking.rank_entry_candidate",
        return_value={"grade": "A", "allocationRank": 2, "evidence": {"tier": "ELITE"}},
    ), patch(
        "app.engines.trade_ranking.ftv_authorization_policy",
        return_value=FtvAuthorization(mode=None, reason="allocation_rank_not_one"),
    ):
        result = _find_best_with(side, settings)
    assert result is None
    assert [(r["key"], r["reason"], r["stage"]) for r in funnel()] == [
        (f"SENSEX:{side.value}:84400", "allocation_rank_not_one", "SELECTOR_GATE"),
    ]
