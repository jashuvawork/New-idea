"""Open-trade exit health: silent exit-loop skips are recorded, alerted and shown on the HUD,
and a contract that drops out of the heatmap still gets its stop checked from its own tick.
CALL and PUT paired."""

from __future__ import annotations

import asyncio
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest

from app.engines.open_trade_exit_health import (
    GAP_KEY,
    PENDING_KEY,
    clear_exit_eval_gap,
    exit_health_summary,
    note_exit_eval_gap,
    note_exit_order_pending,
)
from app.models.schemas import (
    AutoTraderState,
    Breadth,
    HeatmapStrike,
    MarketPhase,
    PaperTrade,
    Side,
    StrategyType,
    SymbolSnapshot,
)
from tests.mock_defaults import settings_mock

IST = ZoneInfo("Asia/Kolkata")
CFG = SimpleNamespace(open_trade_exit_eval_gap_alert_seconds=30.0, open_trade_exit_fallback_ltp_max_age_seconds=15.0)


def _trade(side: Side, strike: float = 24000) -> PaperTrade:
    return PaperTrade(
        id=f"t-{side.value}",
        symbol="NIFTY",
        side=side,
        strike=strike,
        entryPremium=100.0,
        lots=1,
        openedAt=datetime.now(IST),
        strategyType=StrategyType.EXPLOSIVE,
        entryContext={"explosionTier": "BUILDING", "instrumentKey": "NSE_FO|99999"},
    )


@pytest.mark.parametrize("side", [Side.CALL, Side.PUT])
def test_gap_is_tracked_from_first_skip_and_cleared(side: Side) -> None:
    t = _trade(side)
    assert note_exit_eval_gap(t, "no_premium", CFG, now=1000.0) == 0.0
    assert note_exit_eval_gap(t, "no_premium", CFG, now=1045.0) == 45.0
    assert t.entryContext[GAP_KEY]["since"] == 1000.0
    s = exit_health_summary([t], CFG, now=1045.0)
    assert not s["healthy"] and s["staleOpenTrades"][0]["reason"] == "no_premium"
    clear_exit_eval_gap(t)
    assert GAP_KEY not in t.entryContext
    assert exit_health_summary([t], CFG, now=1046.0)["healthy"]


def test_gap_logs_error_after_alert_seconds(caplog) -> None:
    t = _trade(Side.CALL)
    with caplog.at_level("ERROR"):
        note_exit_eval_gap(t, "no_snapshot", CFG, now=0.0)
        note_exit_eval_gap(t, "no_snapshot", CFG, now=10.0)
        assert "EXIT_EVAL_GAP" not in caplog.text
        note_exit_eval_gap(t, "no_snapshot", CFG, now=31.0)
        assert "EXIT_EVAL_GAP" in caplog.text


@pytest.mark.parametrize("side", [Side.CALL, Side.PUT])
def test_pending_exit_order_reported(side: Side) -> None:
    t = _trade(side)
    ctx = dict(t.entryContext, brokerExitOrderId="X1")
    note_exit_order_pending(ctx, t, CFG, now=100.0)
    note_exit_order_pending(ctx, t, CFG, now=140.0)
    t.entryContext = ctx
    assert ctx[PENDING_KEY] == 100.0
    s = exit_health_summary([t], CFG, now=140.0)
    assert s["staleOpenTrades"][0]["reason"] == "exit_order_pending"
    assert s["staleOpenTrades"][0]["seconds"] == 40


def _snap(strikes: list[float]) -> SymbolSnapshot:
    return SymbolSnapshot(
        symbol="NIFTY",
        timestamp=datetime.now(IST),
        marketPhase=MarketPhase.LIVE_MARKET,
        dataAvailable=True,
        breadth=Breadth(score=50, bias="NEUTRAL", aligned=False),
        heatmap=[HeatmapStrike(strike=k, callLtp=100.0, putLtp=95.0) for k in strikes],
    )


def _run_loop(trade: PaperTrade, snaps: dict, tick):
    import app.engines.auto_trader as at

    settings = settings_mock(
        adaptive_exits_enabled=False, swing_trading_enabled=False, enable_live_trading=False,
        edge_engine_enabled=False, auto_trading_enabled=False,
    )
    state = AutoTraderState(openPaperTrades=[trade])
    with (
        patch("app.engines.auto_trader.get_settings", return_value=settings),
        patch("app.engines.auto_trader._risk_engine"),
        patch("app.engines.snapshot_fast.get_ltp", return_value=None),
        patch("app.engines.auto_trader.get_ltp", side_effect=tick) as fallback,
    ):
        at._auto_trader_state = state
        asyncio.run(at._process_open_trades(state, snaps, None))
    return fallback


@pytest.mark.parametrize("side", [Side.CALL, Side.PUT])
def test_contract_out_of_heatmap_uses_own_tick(side: Side) -> None:
    t = _trade(side, strike=24500)  # not in the heatmap window
    fb = _run_loop(t, {"NIFTY": _snap([24000])}, lambda key, max_age_seconds: 70.0)
    assert fb.call_args.kwargs["max_age_seconds"] == 15.0
    assert fb.call_args.args[0] == "NSE_FO|99999"
    assert t.currentPremium == 70.0
    assert GAP_KEY not in (t.entryContext or {})


@pytest.mark.parametrize("side", [Side.CALL, Side.PUT])
def test_no_price_anywhere_records_gap(side: Side) -> None:
    t = _trade(side, strike=24500)
    _run_loop(t, {"NIFTY": _snap([24000])}, lambda key, max_age_seconds: None)
    assert t.entryContext[GAP_KEY]["reason"] == "no_premium"


def test_missing_snapshot_records_gap() -> None:
    t = _trade(Side.CALL)
    _run_loop(t, {}, lambda key, max_age_seconds: None)
    assert t.entryContext[GAP_KEY]["reason"] == "no_snapshot"


def test_deployment_status_exposes_exit_health() -> None:
    from app.routers.health import _open_trade_exit_health

    out = _open_trade_exit_health(settings_mock())
    assert "staleOpenTrades" in out and "healthy" in out
