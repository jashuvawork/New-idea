"""Deny CALL rally-flip waiver on BEARISH DAY mid-pad chase at session high."""

from datetime import datetime
from unittest.mock import patch
from zoneinfo import ZoneInfo

from app.config import Settings
from app.engines.index_rally_side_flip import index_rally_side_flip_bypass
from app.models.schemas import (
    AutoTraderState,
    Breadth,
    MarketPhase,
    Regime,
    Side,
    SpotChart,
    SymbolSnapshot,
)

IST = ZoneInfo("Asia/Kolkata")


def _snap() -> SymbolSnapshot:
    return SymbolSnapshot(
        symbol="NIFTY",
        timestamp=datetime.now(IST),
        marketPhase=MarketPhase.LIVE_MARKET,
        dataAvailable=True,
        regime=Regime.CHOP,
        spot=25865.75,
        breadth=Breadth(bias="BEARISH", score=40, aligned=True),
        spotChart=SpotChart(
            direction="BULLISH",
            rsi=55,
            momentum5Pct=0.12,
            macdBias="NEUTRAL",
        ),
    )


@patch("app.engines.index_tick_helpers.resolve_index_session")
@patch("app.engines.directional_lock.session_locked_side", return_value=None)
@patch("app.engines.directional_lock.market_direction", return_value="BEARISH")
def test_rally_flip_denied_bearish_day_ce_near_high(_dir, _lock, mock_ext):
    mock_ext.return_value = {
        "hi": 25909.15,
        "lo": 25803.6,
        "last": 25865.75,
    }
    settings = Settings()
    state = AutoTraderState(dailyStrategy={"dayMode": "BEARISH DAY"})
    ok, reason, meta = index_rally_side_flip_bypass(
        "NIFTY",
        Side.CALL,
        _snap(),
        state=state,
        local_pad=14.84,
        settings=settings,
    )
    assert ok is False
    assert "index_rally_flip_denied" in reason
    assert meta.get("dayModeCounterNearExtreme") == "call_at_session_high"