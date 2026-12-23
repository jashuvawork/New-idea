"""Owner Dec 23 (85% per trade): a pick whose single lot costs more than the per-trade
cap is skipped for the next-best pick — it must not be sized and then rejected by the
risk engine as per_trade_capital_exceeded, burning the cycle's only attempt."""

from unittest.mock import patch

import pytest

from app.engines import capital_allocator as ca
from app.engines.auto_trader import UNAFFORDABLE_REJECT_REASONS
from app.engines.risk_engine import RiskEngine
from app.models.schemas import AutoTraderState, Side, StrategyType


def _snap():
    return ca.CapitalSnapshot(availableMarginInr=20000.0, totalEquityInr=20000.0, source="manual",
                              perTradeRiskInr=17000.0, perTradeCapitalInr=17000.0, maxExposureInr=17000.0,
                              minLots=1, targetLots=1, maxLots=5)


def _rank_one():
    # Ranked allocation: 90% of the free ₹20k book = ₹18k budget, ₹20k remaining.
    return ca.RankedAllocation(rank=1, budgetInr=18000.0, remainingBeforeInr=20000.0, cashReserveInr=0.0,
                               capitalBaseInr=20000.0, committedInr=0.0, weight=0.9)


@pytest.mark.parametrize("side", [Side.CALL, Side.PUT])
@pytest.mark.parametrize("premium,expected", [(255.0, 1), (266.0, 1), (275.0, 0), (300.0, 0)])
def test_rank_one_floor_respects_per_trade_cap(side, premium, expected):
    # NIFTY lot 65: ₹255 → ₹16,575 and ₹266 → ₹17,290 fit ₹17,000 +2%; ₹275 → ₹17,875 does not.
    with patch.object(ca, "get_capital_snapshot", return_value=_snap()), \
         patch.object(ca, "lot_multiplier", return_value=65):
        assert ca.cap_lots_to_allocation(1, "NIFTY", premium, _rank_one()) == expected, side


@pytest.mark.parametrize("side", [Side.CALL, Side.PUT])
def test_full_sleeve_does_not_buy_an_over_cap_single_lot(side):
    with patch.object(ca, "get_capital_snapshot", return_value=_snap()), \
         patch.object(ca, "lot_multiplier", return_value=65):
        # Full sleeve (budget = whole remaining ₹20k) is still held to the per-trade cap.
        assert ca.cap_lots_to_allocation(1, "NIFTY", 290.0, _rank_one(), use_full_remaining=True) == 0
        # Multi-lot sizing already under 85% is untouched: 5 × ₹45 × 65 = ₹14,625.
        assert ca.cap_lots_to_allocation(5, "NIFTY", 45.0, _rank_one(), use_full_remaining=True) == 5


@pytest.mark.parametrize("side", [Side.CALL, Side.PUT])
def test_risk_engine_reason_for_over_cap_lot_is_skippable(side):
    with patch("app.engines.risk_engine.get_capital_snapshot", return_value=_snap()):
        ok, reason = RiskEngine().check_new_entry(
            AutoTraderState(), "NIFTY", side, 1, 280.0, 65, strategy_type=StrategyType.EXPLOSIVE,
            strike=25500.0, stop_points=30.0, ignore_per_trade_risk_cap=True, ignore_daily_loss_stop=True,
        )
    assert not ok and reason == "per_trade_capital_exceeded"
    assert reason in UNAFFORDABLE_REJECT_REASONS


def test_existing_skip_reasons_kept():
    assert {"ftv_capital_insufficient_for_one_lot", "ftv_allocation_below_one_lot"} <= UNAFFORDABLE_REJECT_REASONS
