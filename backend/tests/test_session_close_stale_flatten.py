"""Session-close backstop: a leg with no fresh quote is still flattened at the close, and the
always-on background loop runs the exit pass when legs are still OPEN past close + grace.
CALL and PUT paired."""

from __future__ import annotations

import asyncio
from datetime import datetime
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

import pytest

from app.engines.replay_clock import install_replay_minutes, restore_replay_minutes
from app.engines.session_close_guard import session_close_backstop_due, session_close_stale_premium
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

IST = ZoneInfo("Asia/Kolkata")


def _settings(**kw) -> MagicMock:
    s = MagicMock()
    s.adaptive_exits_enabled = False
    s.explosion_capture_mode = True
    s.swing_trading_enabled = False
    s.enable_live_trading = False
    s.paper_live_parity_enabled = True
    s.paper_trading = False
    s.auto_trading_enabled = True
    s.edge_engine_enabled = False
    s.live_session_close_force_exit_enabled = True
    s.live_session_close_force_exit_hour = 15
    s.live_session_close_force_exit_minute = 15
    s.session_close_backstop_enabled = True
    s.session_close_backstop_grace_seconds = 30.0
    s.open_trade_exit_fallback_ltp_max_age_seconds = 15.0
    s.open_trade_exit_eval_gap_alert_seconds = 30.0
    for k, v in kw.items():
        setattr(s, k, v)
    return s


def _trade(side: Side, strike: float = 24000, current: float | None = 112.0) -> PaperTrade:
    t = PaperTrade(
        id=f"stale-{side.value}",
        symbol="NIFTY",
        side=side,
        strike=strike,
        entryPremium=100.0,
        lots=1,
        openedAt=datetime.now(IST),
        strategyType=StrategyType.EXPLOSIVE,
        entryContext={"explosionTier": "ELITE", "instrumentKey": "NSE_FO|12345"},
    )
    if current is not None:
        t.currentPremium = current
    return t


def _snap(strikes=(24000,)) -> SymbolSnapshot:
    return SymbolSnapshot(
        symbol="NIFTY",
        timestamp=datetime.now(IST),
        marketPhase=MarketPhase.LIVE_MARKET,
        dataAvailable=True,
        breadth=Breadth(score=50, bias="NEUTRAL", aligned=False),
        heatmap=[HeatmapStrike(strike=k, callLtp=120.0, putLtp=95.0) for k in strikes],
    )


def _run(trade: PaperTrade, snaps: dict, *, hm=(15, 16), tick=None, settings=None):
    """Run the exit loop at IST hh:mm with the session-close clock pinned."""
    from app.engines import auto_trader as at

    settings = settings or _settings()
    state = AutoTraderState(openPaperTrades=[trade])
    token = install_replay_minutes(lambda: hm[0] * 60 + hm[1])
    sim = AsyncMock(side_effect=lambda client, tr, cur: {"order_id": "SIM", "fill_premium": cur})
    try:
        with (
            patch("app.engines.auto_trader.get_settings", return_value=settings),
            patch("app.engines.session_close_guard.get_settings", return_value=settings),
            patch("app.engines.auto_trader._risk_engine"),
            patch("app.engines.snapshot_fast.get_ltp", return_value=None),
            patch("app.engines.auto_trader.get_ltp", side_effect=tick or (lambda key, max_age_seconds: None)),
            patch("app.engines.auto_trader.simulate_exit_order", sim),
            patch("app.engines.session_close_guard.get_market_phase", return_value="LIVE_MARKET"),
            patch("app.engines.session_close_guard.datetime") as mock_dt,
        ):
            mock_dt.now.return_value = datetime(2026, 12, 22, hm[0], hm[1], tzinfo=IST)
            at._auto_trader_state = state
            asyncio.run(at._process_open_trades(state, snaps, None))
    finally:
        restore_replay_minutes(token)
    return state


@pytest.mark.parametrize("side", [Side.CALL, Side.PUT])
def test_no_snapshot_at_close_still_flattens_at_last_mark(side: Side) -> None:
    t = _trade(side, current=112.0)
    _run(t, {})
    assert t.status == "CLOSED" and t.exitReason == "live_session_market_close"
    stale = t.entryContext["sessionCloseStaleQuote"]
    assert stale["reason"] == "no_snapshot" and stale["markPremium"] == 112.0 and stale["freshTick"] is False


@pytest.mark.parametrize("side", [Side.CALL, Side.PUT])
def test_no_premium_at_close_still_flattens(side: Side) -> None:
    t = _trade(side, strike=24500, current=90.0)  # contract not in the heatmap, no tick
    _run(t, {"NIFTY": _snap([24000])})
    assert t.status == "CLOSED" and t.exitReason == "live_session_market_close"
    assert t.entryContext["sessionCloseStaleQuote"]["reason"] == "no_premium"


@pytest.mark.parametrize("side", [Side.CALL, Side.PUT])
def test_missing_snapshot_but_real_tick_books_at_tick(side: Side) -> None:
    t = _trade(side, current=112.0)
    _run(t, {}, tick=lambda key, max_age_seconds: 104.5)
    assert t.status == "CLOSED"
    stale = t.entryContext["sessionCloseStaleQuote"]
    assert stale["freshTick"] is True and stale["markPremium"] == 104.5


@pytest.mark.parametrize("side", [Side.CALL, Side.PUT])
def test_without_any_mark_uses_entry_premium(side: Side) -> None:
    t = _trade(side, current=None)
    t.currentPremium = 0.0
    _run(t, {})
    assert t.status == "CLOSED" and t.entryContext["sessionCloseStaleQuote"]["markPremium"] == 100.0


@pytest.mark.parametrize("side", [Side.CALL, Side.PUT])
def test_before_close_missing_data_still_skips(side: Side) -> None:
    t = _trade(side)
    _run(t, {}, hm=(14, 30))
    assert t.status == "OPEN"
    assert "sessionCloseStaleQuote" not in t.entryContext
    assert t.entryContext["exitEvalGap"]["reason"] == "no_snapshot"


def test_backstop_disabled_keeps_old_behaviour() -> None:
    t = _trade(Side.CALL)
    _run(t, {}, settings=_settings(session_close_backstop_enabled=False))
    assert t.status == "OPEN"


def test_stale_premium_helper_requires_close() -> None:
    t = _trade(Side.PUT, current=88.0)
    s = _settings()
    with patch("app.engines.session_close_guard.live_session_close_force_exit_applies", return_value=False):
        assert session_close_stale_premium(t, s) is None
    with patch("app.engines.session_close_guard.live_session_close_force_exit_applies", return_value=True):
        assert session_close_stale_premium(t, s) == 88.0


@pytest.mark.parametrize(
    "hhmmss,due", [((15, 15, 10), False), ((15, 15, 31), True), ((15, 40, 0), True)],
)
def test_backstop_due_only_after_grace(hhmmss, due) -> None:
    s = _settings()
    with (
        patch("app.engines.session_close_guard.live_session_close_force_exit_applies", return_value=True),
        patch("app.engines.session_close_guard.datetime") as mock_dt,
    ):
        mock_dt.now.return_value = datetime(2026, 12, 22, *hhmmss, tzinfo=IST)
        assert session_close_backstop_due([_trade(Side.CALL)], s) is due
        assert session_close_backstop_due([], s) is False


def test_backstop_runner_runs_exit_pass_only_when_due() -> None:
    from app.engines import auto_trader as at

    t = _trade(Side.CALL)
    state = AutoTraderState(openPaperTrades=[t])

    async def _close(st, snaps, client):
        for tr in st.openPaperTrades:
            tr.status = "CLOSED"
        return []

    with (
        patch("app.engines.auto_trader.get_state", return_value=state),
        patch("app.engines.auto_trader.get_settings", return_value=_settings()),
        patch("app.engines.auto_trader._process_open_trades", side_effect=_close) as loop,
    ):
        with patch("app.engines.session_close_guard.session_close_backstop_due", return_value=False):
            assert asyncio.run(at.run_session_close_backstop({}, None)) == 0
            loop.assert_not_called()
        with patch("app.engines.session_close_guard.session_close_backstop_due", return_value=True):
            assert asyncio.run(at.run_session_close_backstop({}, None)) == 1
            assert loop.call_args.args[1] == {}


def test_background_cycle_is_throttled_and_uses_cache() -> None:
    from app.routers import market

    market._last_session_close_backstop_mono = 0.0
    runner = AsyncMock(return_value=0)
    with patch("app.engines.auto_trader.run_session_close_backstop", runner), patch.object(market, "_cache", None):
        asyncio.run(market.run_session_close_backstop_cycle())
        asyncio.run(market.run_session_close_backstop_cycle())  # within the retry window
    assert runner.await_count == 1
    assert runner.call_args.args[0] == {}


def test_defaults() -> None:
    from app.config import Settings

    s = Settings()
    assert s.session_close_backstop_enabled is True
    assert s.session_close_backstop_grace_seconds == 30.0
    assert s.live_session_close_force_exit_hour == 15 and s.live_session_close_force_exit_minute == 15
