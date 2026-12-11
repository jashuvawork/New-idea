"""Radar health: a lagging REST backup must not mark the radar unhealthy when WS is fresh."""

from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch
from zoneinfo import ZoneInfo

from app.services.radar_health import (
    health_status,
    record_source,
    reset_health_for_tests,
)

IST = ZoneInfo("Asia/Kolkata")


def _snaps():
    snap = SimpleNamespace(explosionAlerts=[], dataAvailable=True)
    return {"SENSEX": snap}


def _health(now):
    # Live market + a healthy WS feed so only source-cadence logic is under test.
    with (
        patch("app.services.upstox.get_market_phase", return_value="LIVE_MARKET"),
        patch(
            "app.services.upstox_ws.ws_status",
            return_value={"connected": True, "streamStale": False, "hasRecentTicks": True},
        ),
        patch("app.routers.market.latency_stats", return_value={}),
    ):
        return health_status(now=now)


def test_stale_rest_backup_does_not_flip_unhealthy_when_ws_fresh():
    reset_health_for_tests()
    now = datetime.now(IST)
    # REST backup last seen 200s ago (stale, threshold ~105s); WS entry scan fresh (1s).
    record_source("rest_snapshot", _snaps(), now=now - timedelta(seconds=200))
    record_source("ws_entry_scan", _snaps(), now=now - timedelta(seconds=1))
    h = _health(now)
    assert h["healthy"] is True
    rest_alerts = [a for a in h["alerts"] if a["code"] == "RADAR_SCAN_STALE"]
    assert rest_alerts and all(a["severity"] == "info" for a in rest_alerts)


def test_both_sources_stale_is_unhealthy():
    reset_health_for_tests()
    now = datetime.now(IST)
    # Both the REST backup and the primary WS entry scan are stale → real outage.
    record_source("rest_snapshot", _snaps(), now=now - timedelta(seconds=200))
    record_source("ws_entry_scan", _snaps(), now=now - timedelta(seconds=200))
    h = _health(now)
    assert h["healthy"] is False
    sevs = {a["severity"] for a in h["alerts"] if a["code"] == "RADAR_SCAN_STALE"}
    assert "warning" in sevs


def test_all_fresh_is_healthy():
    reset_health_for_tests()
    now = datetime.now(IST)
    record_source("rest_snapshot", _snaps(), now=now - timedelta(seconds=5))
    record_source("ws_entry_scan", _snaps(), now=now - timedelta(seconds=1))
    h = _health(now)
    assert h["healthy"] is True
    assert not [a for a in h["alerts"] if a["code"] == "RADAR_SCAN_STALE"]


def test_stale_ws_entry_info_when_open_position_scan_skipped_and_overlay_fresh():
    reset_health_for_tests()
    now = datetime.now(IST)
    record_source("ws_entry_scan", _snaps(), now=now - timedelta(seconds=200))
    record_source("ws_overlay", _snaps(), now=now - timedelta(seconds=1))
    with (
        patch("app.services.upstox.get_market_phase", return_value="LIVE_MARKET"),
        patch(
            "app.services.upstox_ws.ws_status",
            return_value={"connected": True, "streamStale": False, "hasRecentTicks": True},
        ),
        patch(
            "app.routers.market.latency_stats",
            return_value={"entryScanSkippable": True},
        ),
    ):
        h = health_status(now=now)
    assert h["healthy"] is True
    stale_alerts = [a for a in h["alerts"] if a["code"] == "RADAR_SCAN_STALE"]
    assert any(a["severity"] == "info" for a in stale_alerts)


def _alert_snaps(symbol, side, strike):
    snap = SimpleNamespace(
        explosionAlerts=[{"side": side, "strike": strike}], dataAvailable=True,
    )
    return {symbol: snap}


def _divergence_alerts(h):
    return [a for a in h["alerts"] if a["code"] == "REST_WS_DIVERGENCE"]


def test_neighbour_strike_divergence_with_lagging_rest_is_info():
    # Dec 11 production case: REST 99s old picks SENSEX PUT 83700, live WS picks 83800.
    reset_health_for_tests()
    now = datetime.now(IST)
    record_source("rest_snapshot", _alert_snaps("SENSEX", "PUT", 83700), now=now - timedelta(seconds=99))
    record_source("ws_entry_scan", _alert_snaps("SENSEX", "PUT", 83800), now=now - timedelta(seconds=1))
    h = _health(now)
    assert h["sourceDivergence"]["active"] is True
    alerts = _divergence_alerts(h)
    assert alerts and alerts[0]["severity"] == "info"
    assert h["healthy"] is True


def test_neighbour_strike_divergence_with_fresh_rest_is_info():
    reset_health_for_tests()
    now = datetime.now(IST)
    record_source("rest_snapshot", _alert_snaps("SENSEX", "PUT", 83700), now=now - timedelta(seconds=5))
    record_source("ws_entry_scan", _alert_snaps("SENSEX", "PUT", 83800), now=now - timedelta(seconds=1))
    h = _health(now)
    assert _divergence_alerts(h)[0]["severity"] == "info"
    assert h["healthy"] is True


def test_side_divergence_with_lagging_rest_is_info():
    reset_health_for_tests()
    now = datetime.now(IST)
    record_source("rest_snapshot", _alert_snaps("NIFTY", "CALL", 25600), now=now - timedelta(seconds=99))
    record_source("ws_entry_scan", _alert_snaps("NIFTY", "PUT", 25600), now=now - timedelta(seconds=1))
    h = _health(now)
    assert _divergence_alerts(h)[0]["severity"] == "info"
    assert h["healthy"] is True


def test_side_divergence_with_fresh_rest_still_warns_call_vs_put():
    reset_health_for_tests()
    now = datetime.now(IST)
    record_source("rest_snapshot", _alert_snaps("NIFTY", "CALL", 25600), now=now - timedelta(seconds=5))
    record_source("ws_entry_scan", _alert_snaps("NIFTY", "PUT", 25600), now=now - timedelta(seconds=1))
    h = _health(now)
    assert _divergence_alerts(h)[0]["severity"] == "warning"
    assert h["healthy"] is False


def test_side_divergence_with_fresh_rest_still_warns_put_vs_call():
    reset_health_for_tests()
    now = datetime.now(IST)
    record_source("rest_snapshot", _alert_snaps("SENSEX", "PUT", 83700), now=now - timedelta(seconds=5))
    record_source("ws_entry_scan", _alert_snaps("SENSEX", "CALL", 83700), now=now - timedelta(seconds=1))
    h = _health(now)
    assert _divergence_alerts(h)[0]["severity"] == "warning"
    assert h["healthy"] is False


def test_matching_top_picks_have_no_divergence_alert():
    reset_health_for_tests()
    now = datetime.now(IST)
    record_source("rest_snapshot", _alert_snaps("SENSEX", "PUT", 83700), now=now - timedelta(seconds=60))
    record_source("ws_entry_scan", _alert_snaps("SENSEX", "PUT", 83700), now=now - timedelta(seconds=1))
    h = _health(now)
    assert not _divergence_alerts(h)
    assert h["sourceDivergence"]["active"] is False
