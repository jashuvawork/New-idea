"""Status pages must not freeze the trading event loop (Dec 14: 5-7 s stalls, radar stale).

Production loop-stall log (50 stalls, Dec 08-14): ~30 in the live/paper parity source scan on
/api/deployment/status (reads ~250 app/*.py files per call), plus closed-trade disk reads in
/api/deployment/readiness, /api/auto-trader/milestone, /api/auto-trader/log and the radar
archive list. Disk work now runs in worker threads and the source scan runs once per process.
"""

from __future__ import annotations

import asyncio
import time
from unittest.mock import patch

import pytest

from app.engines import live_paper_parity as lpp

SLOW = 0.4  # seconds of simulated slow disk per call
STORE = {"storeDir": "/tmp/t", "logFile": "/tmp/t/events.jsonl", "logSizeBytes": 0, "checks": {"healthy": True}}


def _slow(value):
    def fn(*_a, **_k):
        time.sleep(SLOW)
        return value
    return fn


async def _max_loop_gap(coro) -> tuple[float, object]:
    """Run `coro` while a 20 ms heartbeat measures the longest loop freeze."""
    gaps: list[float] = []
    done = asyncio.Event()

    async def beat():
        last = time.perf_counter()
        while not done.is_set():
            await asyncio.sleep(0.02)
            now = time.perf_counter()
            gaps.append(now - last)
            last = now

    hb = asyncio.create_task(beat())
    try:
        result = await coro
    finally:
        done.set()
        await hb
    return max(gaps or [0.0]), result


@pytest.fixture(autouse=True)
def _fresh_scan_cache():
    lpp._scan_cache = None
    yield
    lpp._scan_cache = None


def test_enable_live_scan_runs_once_per_process():
    with patch.object(lpp, "scan_enable_live_outside_allowlist", return_value=["x.py"]) as scan:
        assert lpp.cached_enable_live_scan() == ["x.py"]
        assert lpp.cached_enable_live_scan() == ["x.py"]
        lpp.live_paper_parity_status()
    scan.assert_called_once()


def test_parity_status_still_reports_violations():
    with patch.object(lpp, "scan_enable_live_outside_allowlist", return_value=["app/engines/bad.py"]):
        status = lpp.live_paper_parity_status()
    assert status["enableLiveAllowlistViolations"] == ["app/engines/bad.py"]


def test_cached_scan_returns_a_copy():
    with patch.object(lpp, "scan_enable_live_outside_allowlist", return_value=["a.py"]):
        lpp.cached_enable_live_scan().append("mutated.py")
        assert lpp.cached_enable_live_scan() == ["a.py"]


def test_deployment_status_keeps_loop_responsive_on_slow_disk():
    from app.routers.health import deployment_status

    with patch("app.routers.health.trade_store.check_store_health", side_effect=_slow(STORE)), patch(
        "app.routers.health.trade_store.count_today_trades", side_effect=_slow({"open": 0, "closed": 0, "total": 0})
    ), patch.object(lpp, "scan_enable_live_outside_allowlist", side_effect=_slow([])):
        gap, payload = asyncio.run(_max_loop_gap(deployment_status()))
    assert gap < SLOW * 0.6, f"event loop froze {gap:.2f}s"
    assert payload["flags"]["livePaperParity"]["enableLiveAllowlistViolations"] == []
    assert payload["status"] == "ok"


def test_deployment_readiness_keeps_loop_responsive_on_slow_disk():
    from app.routers.health import deployment_readiness

    with patch("app.routers.health.trade_store.check_store_health", side_effect=_slow(STORE)), patch(
        "app.routers.health.trade_store.count_today_trades", side_effect=_slow({"open": 0, "closed": 1, "total": 1})
    ), patch(
        "app.engines.performance_milestone.compute_milestone_stats",
        side_effect=_slow({"readyForLiveMilestone": True, "message": "ok"}),
    ):
        gap, payload = asyncio.run(_max_loop_gap(deployment_readiness()))
    assert gap < SLOW * 0.6, f"event loop froze {gap:.2f}s"
    assert payload["tradeLog"]["todayCounts"] == {"open": 0, "closed": 1, "total": 1}


def test_milestone_log_and_archive_routes_keep_loop_responsive():
    from app.routers.ai import radar_archives
    from app.routers.auto_trader import performance_milestone, trade_log_tail

    with patch("app.engines.performance_milestone.compute_milestone_stats", side_effect=_slow({"ok": 1})):
        gap, out = asyncio.run(_max_loop_gap(performance_milestone()))
    assert gap < SLOW * 0.6 and out == {"ok": 1}

    with patch("app.routers.auto_trader.trade_store.get_recent_log_lines", side_effect=_slow([{"e": 1}])):
        gap, out = asyncio.run(_max_loop_gap(trade_log_tail(limit=5)))
    assert gap < SLOW * 0.6 and out["entries"] == [{"e": 1}]

    with patch("app.services.radar_archive.list_archives", side_effect=_slow([{"date": "2026-12-14"}])):
        gap, out = asyncio.run(_max_loop_gap(radar_archives(limit=3)))
    assert gap < SLOW * 0.6 and out == {"archives": [{"date": "2026-12-14"}]}
