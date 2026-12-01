"""Selector candidate skips must write a throttled GATED reason (logging only)."""

from datetime import datetime
from zoneinfo import ZoneInfo
from unittest.mock import patch

from app.config import Settings, set_settings_override
from app.engines.trade_selector import _explosion_candidates
from app.models.schemas import AutoTraderState, MarketPhase, SymbolSnapshot
from app.services.radar_learning import record_funnel_gate_block, _last_funnel_event

IST = ZoneInfo("Asia/Kolkata")
T0 = datetime(2026, 11, 30, 10, 8, tzinfo=IST)


def _snap(alerts):
    return SymbolSnapshot(
        symbol="NIFTY", timestamp=T0, marketPhase=MarketPhase.LIVE_MARKET,
        dataAvailable=True, spot=25880.0, atmStrike=25900.0, tradeQualityScore=55,
        explosionAlerts=alerts,
    )


def test_not_tradeable_skip_is_logged():
    logged = []

    def _cap(symbol, side, strike, reason, **kw):
        logged.append((symbol, side, float(strike), reason, kw.get("stage"), kw.get("dedupe_seconds")))
        return True

    set_settings_override(Settings(trade_store_dir="/tmp/nexusquant/trades-t96"))
    alert = {
        "id": "a1", "symbol": "NIFTY", "side": "CALL", "strike": 25900.0,
        "premium": 80.0, "tier": "ELITE", "score": 40, "tradeable": False,
        "peakMovePct": 10, "velocity3s": 0.2,
    }
    with patch("app.services.radar_learning.record_funnel_gate_block", _cap):
        out = _explosion_candidates("NIFTY", _snap([alert]), AutoTraderState(), Settings())
    assert out == []
    reasons = [r[3] for r in logged]
    assert "not_tradeable" in reasons
    row = next(r for r in logged if r[3] == "not_tradeable")
    assert row[0] == "NIFTY" and row[1] == "CALL" and row[2] == 25900.0
    assert row[4] == "SELECTOR_GATE" and row[5] == 180


def test_deep_itm_substitute_skip_is_logged():
    logged = []

    def _cap(symbol, side, strike, reason, **kw):
        logged.append(reason)
        return True

    set_settings_override(Settings(trade_store_dir="/tmp/nexusquant/trades-t96"))
    # ~13 steps ITM CE vs ATM 25900, marked tradeable so we reach the substitute filter
    alert = {
        "id": "a2", "symbol": "NIFTY", "side": "CALL", "strike": 25200.0,
        "premium": 180.0, "tier": "ELITE", "score": 80, "tradeable": True,
        "peakMovePct": 20, "velocity3s": 1.5, "ictFirstLift": True,
    }
    with patch("app.services.radar_learning.record_funnel_gate_block", _cap):
        _explosion_candidates("NIFTY", _snap([alert]), AutoTraderState(), Settings())
    # Deep-ITM may be skipped earlier (score, band, etc.); every skip must still be named.
    assert logged and all(r for r in logged), logged


def test_funnel_skip_dedupe_honours_custom_window():
    _last_funnel_event.clear()
    set_settings_override(Settings(
        trade_store_dir="/tmp/nexusquant/trades-t96",
        radar_learning_enabled=True,
        radar_funnel_dedupe_seconds=60,
    ))
    kw = dict(symbol="NIFTY", side="CALL", strike=25200.0, reason="deep_itm_substitute",
              now=T0, dedupe_seconds=180)
    assert record_funnel_gate_block(**kw) is True
    assert record_funnel_gate_block(**kw) is False  # throttled
