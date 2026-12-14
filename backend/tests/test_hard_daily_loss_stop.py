"""Daily loss stop is 25% of sizing capital and hard on every day (expiry included)."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest

from app.config import Settings
from app.engines.capital_allocator import resolve_daily_loss_stop_inr, update_daily_profit_gate
from app.models.schemas import AutoTraderState, PaperTrade, Side, StrategyType
from tests.mock_defaults import settings_mock

IST = ZoneInfo("Asia/Kolkata")
ROOT = Path(__file__).resolve().parents[2]


def _template_values() -> dict[str, str]:
    values: dict[str, str] = {}
    for line in (ROOT / "deploy/env.production.template").read_text().splitlines():
        if "=" in line and not line.lstrip().startswith("#"):
            key, value = line.split("=", 1)
            values[key] = value
    return values


def _losing_state(side: Side, symbol: str, pnl_inr: float) -> AutoTraderState:
    state = AutoTraderState()
    state.closedPaperTrades = [
        PaperTrade(
            id=f"loss-{symbol}-{side.value}",
            symbol=symbol,
            side=side,
            strike=25_800.0 if symbol == "NIFTY" else 84_000.0,
            entryPremium=150.0,
            lots=1,
            pnlInr=pnl_inr,
            openedAt=datetime.now(IST),
            strategyType=StrategyType.EXPLOSIVE,
        ),
    ]
    return state


def test_settings_defaults_are_hard_25_pct():
    settings = Settings()
    assert settings.daily_loss_stop_capital_pct == 0.25
    assert settings.expiry_daily_loss_stop_bypass_enabled is False


def test_production_template_and_deploy_scripts_carry_both_keys():
    env = _template_values()
    assert env["DAILY_LOSS_STOP_CAPITAL_PCT"] == "0.25"
    assert env["DAILY_LOSS_STOP_INR"] == "0"
    assert env["EXPIRY_DAILY_LOSS_STOP_BYPASS_ENABLED"] == "false"
    # Deploy overwrites stale server values for synced keys; arming live pins them.
    ec2 = (ROOT / "deploy/ec2-update.sh").read_text()
    arm = (ROOT / "deploy/set-execution-mode.sh").read_text()
    assert "    EXPIRY_DAILY_LOSS_STOP_BYPASS_ENABLED\n" in ec2
    assert "  EXPIRY_DAILY_LOSS_STOP_BYPASS_ENABLED\n" in arm


def test_loss_stop_is_quarter_of_20k_book():
    cfg = settings_mock(max_sizing_capital_inr=20_000, fallback_capital_inr=20_000)
    assert resolve_daily_loss_stop_inr(settings=cfg) == 5_000.0
    assert resolve_daily_loss_stop_inr(20_000.0, settings=cfg) == 5_000.0


@pytest.mark.parametrize("expiring", ["NIFTY", "SENSEX"])
@pytest.mark.parametrize("side", [Side.CALL, Side.PUT])
def test_expiry_top_signal_does_not_lift_loss_stop(expiring, side):
    """CE and PE losses on either expiring index: entries stay paused at −₹5k."""
    cfg = settings_mock(max_sizing_capital_inr=20_000, fallback_capital_inr=20_000)
    state = _losing_state(side, expiring, -5_200.0)
    with (
        patch("app.engines.capital_allocator.get_settings", return_value=cfg),
        patch("app.engines.bad_day_routing.get_settings", return_value=cfg),
        patch("app.engines.capital_allocator._capital_base_for_stages", return_value=20_000.0),
        patch("app.engines.bad_day_routing.is_expiry_session", return_value=True),
        patch(
            "app.engines.bad_day_routing.snapshots_have_expiring_top_trade_signal",
            return_value=True,
        ),
    ):
        from app.engines.bad_day_routing import expiry_daily_loss_stop_bypass_active

        assert expiry_daily_loss_stop_bypass_active(state, {expiring: object()}) is False
        gate = update_daily_profit_gate(state, {expiring: object()})
    assert gate.newEntriesAllowed is False
    assert gate.status == "DAILY_LOSS_STOP"
    assert gate.dailyLossStopExpiryTopOnly is False


@pytest.mark.parametrize("side", [Side.CALL, Side.PUT])
def test_loss_below_25_pct_keeps_entries_open(side):
    cfg = settings_mock(max_sizing_capital_inr=20_000, fallback_capital_inr=20_000)
    state = _losing_state(side, "NIFTY", -4_800.0)
    with (
        patch("app.engines.capital_allocator.get_settings", return_value=cfg),
        patch("app.engines.capital_allocator._capital_base_for_stages", return_value=20_000.0),
    ):
        gate = update_daily_profit_gate(state)
    assert gate.status != "DAILY_LOSS_STOP"
