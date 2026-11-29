"""Post-win expiry morning chase — 26 Nov cross-index stack (CE/PE)."""

from datetime import datetime
from types import SimpleNamespace
from unittest.mock import patch
from zoneinfo import ZoneInfo

from app.engines.capital_allocator import resolve_post_win_material_win_inr
from app.engines.post_win_expiry_morning_chase import (
    post_win_expiry_morning_aligned_chase_blocked,
)
from app.models.schemas import AutoTraderState, MarketPhase, Side, SymbolSnapshot
from tests.mock_defaults import settings_mock

IST = ZoneInfo("Asia/Kolkata")
NOV26_1117 = datetime(2025, 11, 26, 11, 17, tzinfo=IST)


def test_resolve_post_win_material_win_scales_with_capital():
    s = settings_mock()
    s.post_win_material_win_min_inr = 1500.0
    s.post_win_material_win_capital_pct = 0.05
    assert resolve_post_win_material_win_inr(40_000, settings=s) == 2000.0
    assert resolve_post_win_material_win_inr(25_000, settings=s) == 1500.0
    assert resolve_post_win_material_win_inr(200_000, settings=s) == 10_000.0


@patch("app.engines.expiry_day_guards.is_expiry_session", return_value=True)
@patch(
    "app.engines.explosion_entry_guards._post_session_win",
    return_value=(
        True,
        {"lastPnlInr": 7309.0, "lastWinSide": "CALL", "postSessionWin": True},
    ),
)
@patch("app.engines.explosion_entry_guards._collect_session_trades_safe")
def test_blocks_cross_index_ce_after_morning_win(mock_trades, _pw, _exp):
    mock_trades.return_value = [
        SimpleNamespace(
            symbol="NIFTY",
            side=Side.CALL,
            pnl_inr=7309.0,
            strike=25800.0,
        )
    ]
    settings = settings_mock()
    settings.session_intent_authority_enabled = True
    settings.fallback_capital_inr = 40_000
    settings.max_sizing_capital_inr = 40_000
    settings.entry_earliest_hour = 10
    settings.entry_earliest_minute = 0
    snap_n = SymbolSnapshot(
        symbol="NIFTY",
        timestamp=NOV26_1117,
        marketPhase=MarketPhase.LIVE_MARKET,
        dataAvailable=True,
        spot=25900.0,
    )
    snap_s = SymbolSnapshot(
        symbol="SENSEX",
        timestamp=NOV26_1117,
        marketPhase=MarketPhase.LIVE_MARKET,
        dataAvailable=True,
        spot=84400.0,
    )
    cand = SimpleNamespace(
        symbol="SENSEX",
        side=Side.CALL,
        alert={"localBaseMovePct": 6.3, "tier": "EXPLODING"},
    )
    with patch(
        "app.engines.post_win_expiry_morning_chase.datetime",
    ) as mock_dt:
        mock_dt.now.return_value = NOV26_1117
        mock_dt.side_effect = lambda *a, **k: datetime(*a, **k)
        blocked, reason, meta = post_win_expiry_morning_aligned_chase_blocked(
            cand,
            AutoTraderState(),
            {"NIFTY": snap_n, "SENSEX": snap_s},
            settings=settings,
        )
    assert blocked
    assert reason == "session_post_win_expiry_morning_cross_index_chase"
    assert meta.get("crossIndexPostWin") is True


@patch("app.engines.expiry_day_guards.is_expiry_session", return_value=True)
@patch(
    "app.engines.explosion_entry_guards._post_session_win",
    return_value=(
        True,
        {"lastPnlInr": 1200.0, "lastWinSide": "CALL", "postSessionWin": True},
    ),
)
def test_small_win_below_40k_material_floor_passes(_pw, _exp):
    settings = settings_mock()
    settings.fallback_capital_inr = 40_000
    settings.max_sizing_capital_inr = 40_000
    settings.entry_earliest_hour = 10
    settings.entry_earliest_minute = 0
    snap = SymbolSnapshot(
        symbol="SENSEX",
        timestamp=NOV26_1117,
        marketPhase=MarketPhase.LIVE_MARKET,
        dataAvailable=True,
        spot=84400.0,
    )
    cand = SimpleNamespace(
        symbol="SENSEX",
        side=Side.CALL,
        alert={"localBaseMovePct": 6.3},
    )
    with patch(
        "app.engines.post_win_expiry_morning_chase.datetime",
    ) as mock_dt:
        mock_dt.now.return_value = NOV26_1117
        mock_dt.side_effect = lambda *a, **k: datetime(*a, **k)
        blocked, _, meta = post_win_expiry_morning_aligned_chase_blocked(
            cand,
            AutoTraderState(),
            {"SENSEX": snap},
            settings=settings,
        )
    assert not blocked
    assert meta.get("reason") == "no_material_post_win"


@patch("app.engines.expiry_day_guards.is_expiry_session", return_value=True)
@patch(
    "app.engines.explosion_entry_guards._post_session_win",
    return_value=(
        True,
        {"lastPnlInr": 8000.0, "lastWinSide": "PUT", "postSessionWin": True},
    ),
)
@patch("app.engines.explosion_entry_guards._collect_session_trades_safe")
def test_pe_symmetric_cross_index_block(mock_trades, _pw, _exp):
    mock_trades.return_value = [
        SimpleNamespace(symbol="NIFTY", side=Side.PUT, pnl_inr=8000.0, strike=25700.0)
    ]
    settings = settings_mock()
    settings.fallback_capital_inr = 40_000
    settings.max_sizing_capital_inr = 40_000
    settings.entry_earliest_hour = 10
    settings.entry_earliest_minute = 0
    snap_n = SymbolSnapshot(
        symbol="NIFTY",
        timestamp=NOV26_1117,
        marketPhase=MarketPhase.LIVE_MARKET,
        dataAvailable=True,
        spot=25600.0,
    )
    snap_s = SymbolSnapshot(
        symbol="SENSEX",
        timestamp=NOV26_1117,
        marketPhase=MarketPhase.LIVE_MARKET,
        dataAvailable=True,
        spot=83000.0,
    )
    cand = SimpleNamespace(
        symbol="SENSEX",
        side=Side.PUT,
        alert={"localBaseMovePct": 6.0},
    )
    with patch(
        "app.engines.post_win_expiry_morning_chase.datetime",
    ) as mock_dt:
        mock_dt.now.return_value = NOV26_1117
        mock_dt.side_effect = lambda *a, **k: datetime(*a, **k)
        blocked, reason, _ = post_win_expiry_morning_aligned_chase_blocked(
            cand,
            AutoTraderState(),
            {"NIFTY": snap_n, "SENSEX": snap_s},
            settings=settings,
        )
    assert blocked
    assert reason == "session_post_win_expiry_morning_cross_index_chase"