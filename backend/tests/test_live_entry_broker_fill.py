"""Live entry fill handling after removing #1006 (Dec 08): track every placed order the broker holds."""

from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from app.config import Settings
from app.engines.session_trade_integrity import is_phantom_session_trade
from app.models.schemas import PaperTrade, Side, StrategyType

IST = ZoneInfo("Asia/Kolkata")


def _trade(side: Side, **ctx) -> PaperTrade:
    return PaperTrade(
        id=f"t-{side.value}",
        symbol="NIFTY",
        side=side,
        strike=25850,
        entryPremium=200.0,
        currentPremium=200.0,
        lots=1,
        openedAt=datetime.now(IST),
        strategyType=StrategyType.EXPLOSIVE,
        entryContext={"brokerOrderId": "123", "brokerSimulated": False, "executionMode": "LIVE", **ctx},
    )


@pytest.mark.parametrize("side", [Side.CALL, Side.PUT])
def test_live_row_without_broker_fill_is_not_phantom(side):
    """#1006 removed (Dec 08): a live trade whose fill price is not recorded yet is real —
    it must keep its stops and profit exits, not be dropped as a phantom."""
    assert is_phantom_session_trade(_trade(side)) is False


@pytest.mark.parametrize("side", [Side.CALL, Side.PUT])
def test_live_row_with_broker_fill_is_real(side):
    assert is_phantom_session_trade(_trade(side, brokerEntryFillPremium=201.5)) is False


def test_1006_fill_gate_removed():
    assert not hasattr(Settings(), "live_entry_require_broker_fill_enabled")


@pytest.mark.parametrize("outcome,opens,reason", [
    ("filled", True, "filled"),
    ("unknown", True, "fill_pending"),          # still open at the broker → track it (Nov 23)
    ("rejected", False, "live_entry_broker_rejected"),       # broker said no → no trade
    ("unfilled", False, "live_entry_broker_unfilled_cancelled"),  # cancelled, nothing held
])
def test_entry_settle_decision(outcome, opens, reason):
    from app.services.order_executor import entry_settle_decision

    assert entry_settle_decision(outcome) == (opens, reason)


def test_post_nov23_entry_blocks_not_in_book():
    s = Settings()
    for name in (
        "explosion_session_rip_fall_entry_block_enabled",
        "execution_order_preflight_enabled",
        "live_index_leg_hard_align_enabled",
        "session_intent_authority_enabled",
        "order_time_entry_pass_enabled",
        "pre_entry_index_extreme_block_enabled",
    ):
        assert not hasattr(s, name), name


def test_exit_protection_kept():
    s = Settings()
    assert s.planned_stop_price_exit_enabled is True
    assert s.near_expiry_price_stop_enabled is True
    assert s.lift_confirm_entry_enabled is True
