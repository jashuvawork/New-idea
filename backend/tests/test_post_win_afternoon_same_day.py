"""#1018 post-win afternoon same-side block: same IST day only + near-base rising waiver."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch
from zoneinfo import ZoneInfo

from app.engines import session_intent_authority as sia
from app.models.schemas import AutoTraderState, PaperTrade, Side
from tests.mock_defaults import settings_mock

IST = ZoneInfo("Asia/Kolkata")
NOW = datetime(2026, 11, 23, 13, 54, 55, tzinfo=IST)


def _settings():
    s = settings_mock()
    s.session_intent_authority_enabled = True
    s.session_post_win_afternoon_hard_block_enabled = True
    s.session_post_win_afternoon_start_hour = 11
    s.session_post_win_afternoon_start_minute = 30
    s.session_post_win_afternoon_same_day_only = True
    s.session_post_win_afternoon_near_base_waive_enabled = True
    s.session_post_win_afternoon_near_base_max_pad_pct = 5.0
    s.session_post_win_afternoon_near_base_min_premium_5m_pct = 5.0
    s.order_time_entry_pass_enabled = True
    s.order_time_entry_pass_session_intent = True
    s.post_win_material_win_min_inr = 1500.0
    s.post_win_material_win_capital_pct = 0.05
    s.max_sizing_capital_inr = 40000.0
    s.fallback_capital_inr = 40000.0
    return s


def _trade(pnl: float, closed: datetime, side: Side = Side.PUT, tid: str = "w1") -> PaperTrade:
    return PaperTrade(
        id=tid,
        symbol="NIFTY",
        side=side,
        strike=25400.0,
        entryPremium=25.7,
        lots=10,
        pnlInr=pnl,
        openedAt=closed - timedelta(minutes=10),
        closedAt=closed,
        status="CLOSED",
        exitReason="profit_ladder",
    )


def _cand(pad: float = 4.2) -> SimpleNamespace:
    return SimpleNamespace(
        symbol="NIFTY",
        side=Side.PUT,
        alert={"localBaseMovePct": pad, "tier": "ELITE"},
        pretrade_meta={},
    )


def _chart(mom5: float, direction: str = "BULLISH", source: str = "upstox_live") -> dict:
    return {
        "source": source,
        "premiumMtf": {"timeframes": {"5m": {"direction": direction, "momentumPct": mom5}}},
    }


@contextmanager
def _env(now: datetime = NOW, archive_rows: list | None = None):
    class _Frozen(datetime):
        @classmethod
        def now(cls, tz=None):  # type: ignore[override]
            return now if tz else now.replace(tzinfo=None)

    with patch.object(sia, "datetime", _Frozen), patch(
        "app.services.trade_store.get_session_reset_at", return_value=None,
    ), patch(
        "app.services.trade_store.get_day_detail",
        return_value={"trades": list(archive_rows or [])},
    ), patch(
        "app.engines.index_tick_helpers.index_trend_breakout", return_value={},
    ), patch.object(
        sia, "resolve_session_intent", return_value={"enabled": True, "participation": "PUT"},
    ), patch.object(sia, "_side_counter_to_participation", return_value=False):
        yield


def _blocks(state, cand, *, chart_meta=None, order_time=False):
    return sia.session_intent_blocks_entry(
        cand, state, {"NIFTY": SimpleNamespace(symbol="NIFTY", dataAvailable=False, optionExpiry=None)},
        settings=_settings(), chart_meta=chart_meta, order_time=order_time,
    )


def _post_win_blocked(result) -> bool:
    return result[0] and result[1] == "session_post_win_afternoon_same_side"


def test_no_trades_today_never_arms_post_win_block():
    with _env():
        res = _blocks(AutoTraderState(), _cand(pad=20.0), chart_meta=_chart(-3.0), order_time=True)
    assert not _post_win_blocked(res)
    with _env():
        active, _ = sia._post_win_afternoon_band_active(AutoTraderState(), settings=_settings())
    assert active is False


def test_win_yesterday_does_not_block_today():
    state = AutoTraderState()
    # Stale in-memory win carried over from the previous session (not reset at day start).
    state.closedPaperTrades = [_trade(25535.25, NOW - timedelta(days=1))]
    archive = [{
        "id": "y1", "status": "CLOSED", "side": "PUT", "pnlInr": 9000.0,
        "exitReason": "profit_ladder", "closedAt": (NOW - timedelta(days=1)).isoformat(),
    }]
    with _env(archive_rows=archive):
        res = _blocks(state, _cand(pad=20.0), chart_meta=_chart(-3.0), order_time=True)
        active, _ = sia._post_win_afternoon_band_active(state, settings=_settings())
    assert active is False
    assert not _post_win_blocked(res)


def test_win_today_blocks_same_side_re_entry_without_exception():
    state = AutoTraderState()
    state.closedPaperTrades = [_trade(4709.25, NOW - timedelta(minutes=20))]
    with _env():
        far = _blocks(state, _cand(pad=12.0), chart_meta=_chart(9.0), order_time=True)
        fading = _blocks(state, _cand(pad=4.2), chart_meta=_chart(-2.0, "BEARISH"), order_time=True)
        weak = _blocks(state, _cand(pad=4.2), chart_meta=_chart(3.0), order_time=True)
    assert _post_win_blocked(far)
    assert _post_win_blocked(fading)
    assert _post_win_blocked(weak)


def test_win_today_near_base_rising_premium_passes():
    state = AutoTraderState()
    state.closedPaperTrades = [_trade(4709.25, NOW - timedelta(minutes=20))]
    with _env():
        res = _blocks(state, _cand(pad=4.2), chart_meta=_chart(7.828), order_time=True)
    assert not _post_win_blocked(res)
    assert res[2].get("postWinNearBaseWaiver") is True


def test_win_today_archive_only_still_blocks():
    archive = [{
        "id": "a1", "status": "CLOSED", "side": "PUT", "pnlInr": 4709.25,
        "exitReason": "profit_ladder", "closedAt": (NOW - timedelta(minutes=20)).isoformat(),
    }]
    with _env(archive_rows=archive):
        res = _blocks(AutoTraderState(), _cand(pad=12.0), chart_meta=_chart(9.0), order_time=True)
    assert _post_win_blocked(res)


def test_small_win_today_does_not_arm_band():
    state = AutoTraderState()
    state.closedPaperTrades = [_trade(1452.0, NOW - timedelta(minutes=20))]
    with _env():
        res = _blocks(state, _cand(pad=12.0), chart_meta=_chart(-1.0), order_time=True)
    assert not _post_win_blocked(res)


def test_loss_after_win_today_disarms_band():
    state = AutoTraderState()
    state.closedPaperTrades = [
        _trade(4709.25, NOW - timedelta(minutes=40), tid="w1"),
        _trade(-1200.0, NOW - timedelta(minutes=10), tid="l1"),
    ]
    with _env():
        res = _blocks(state, _cand(pad=12.0), chart_meta=_chart(-1.0), order_time=True)
    assert not _post_win_blocked(res)


def test_before_afternoon_band_not_blocked():
    state = AutoTraderState()
    morning = NOW.replace(hour=11, minute=0)
    state.closedPaperTrades = [_trade(4709.25, morning - timedelta(minutes=20))]
    with _env(now=morning):
        res = _blocks(state, _cand(pad=12.0), chart_meta=_chart(-1.0), order_time=True)
    assert not _post_win_blocked(res)


def test_pretrade_defers_near_base_but_order_time_decides():
    state = AutoTraderState()
    state.closedPaperTrades = [_trade(4709.25, NOW - timedelta(minutes=20))]
    with _env():
        pre = _blocks(state, _cand(pad=4.2), chart_meta=None, order_time=False)
        ot_missing = _blocks(state, _cand(pad=4.2), chart_meta=None, order_time=True)
        ot_stale = _blocks(
            state, _cand(pad=4.2), chart_meta=_chart(9.0, source="snapshot_fallback"), order_time=True,
        )
        pre_far = _blocks(state, _cand(pad=12.0), chart_meta=None, order_time=False)
    assert not _post_win_blocked(pre)
    assert pre[2].get("postWinNearBaseDeferred") is True
    assert _post_win_blocked(ot_missing)
    assert _post_win_blocked(ot_stale)
    assert _post_win_blocked(pre_far)


def test_pretrade_does_not_defer_when_order_time_session_intent_off():
    state = AutoTraderState()
    state.closedPaperTrades = [_trade(4709.25, NOW - timedelta(minutes=20))]
    s = _settings()
    s.order_time_entry_pass_session_intent = False
    with _env():
        res = sia.session_intent_blocks_entry(
            _cand(pad=4.2), state, {"NIFTY": SimpleNamespace(symbol="NIFTY", dataAvailable=False, optionExpiry=None)},
            settings=s, chart_meta=None,
        )
    assert _post_win_blocked(res)


def test_waiver_disabled_restores_block():
    state = AutoTraderState()
    state.closedPaperTrades = [_trade(4709.25, NOW - timedelta(minutes=20))]
    s = _settings()
    s.session_post_win_afternoon_near_base_waive_enabled = False
    with _env():
        res = sia.session_intent_blocks_entry(
            _cand(pad=4.2), state, {"NIFTY": SimpleNamespace(symbol="NIFTY", dataAvailable=False, optionExpiry=None)},
            settings=s, chart_meta=_chart(9.0), order_time=True,
        )
    assert _post_win_blocked(res)


def test_waiver_only_for_same_side_as_todays_win():
    """Nov25 class: CALL win then PUT near base with rising premium stays blocked."""
    state = AutoTraderState()
    state.closedPaperTrades = [_trade(2712.0, NOW - timedelta(minutes=30), side=Side.CALL)]
    with _env():
        res = _blocks(state, _cand(pad=3.1), chart_meta=_chart(22.6), order_time=True)
        pre = _blocks(state, _cand(pad=3.1), chart_meta=None, order_time=False)
    assert _post_win_blocked(res)
    assert _post_win_blocked(pre)
    assert res[2].get("postWinNearBaseSideMismatch") is True
