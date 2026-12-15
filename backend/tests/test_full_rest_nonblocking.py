"""Full REST rebuild must not block the monitor / overlay loop."""

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

from app.routers import market


def test_schedule_full_rest_rebuild_returns_immediately():
    """Sync wrapper — avoids requiring pytest-asyncio plugin."""

    async def _exercise():
        market._full_rest_task = None
        market._build_in_progress = False

        slow = asyncio.Event()

        async def _hang(**kwargs):
            await slow.wait()
            return MagicMock()

        with patch.object(market, "get_multi_snapshot", new=AsyncMock(side_effect=_hang)):
            started = market.schedule_full_rest_rebuild(broadcast=False, run_trader=False)
            assert started is True
            assert market.full_rest_rebuild_running() is True
            # Second schedule is a no-op while first runs
            assert market.schedule_full_rest_rebuild() is False

            slow.set()
            await market._full_rest_task
            assert market.full_rest_rebuild_running() is False

    asyncio.run(_exercise())


def test_full_rest_backoff_after_slow_cycle():
    market._last_full_rest_mono = 0.0
    market._last_full_cycle_ms = 93000.0
    settings = MagicMock()
    settings.full_rest_min_seconds = 45.0
    settings.full_rest_backoff_slow_ms = 15000.0
    settings.full_rest_backoff_seconds = 75.0
    with patch.object(market, "get_settings", return_value=settings):
        with patch.object(market.time, "monotonic", return_value=50.0):
            # 50s since last rest < 75s backoff → not due
            assert market.full_rest_rebuild_due() is False
        with patch.object(market.time, "monotonic", return_value=80.0):
            assert market.full_rest_rebuild_due() is True


def test_chain_refresh_does_not_run_a_second_trader_pass():
    async def _exercise():
        market._full_rest_task = None
        market._build_in_progress = False
        with patch.object(market, "get_multi_snapshot", new=AsyncMock()) as snap:
            started = market.schedule_chain_refresh(broadcast=False)
            assert started is True
            await market._full_rest_task
            snap.assert_awaited()
            assert snap.await_args.kwargs["run_trader"] is False

    asyncio.run(_exercise())


def test_overlapping_trader_pass_returns_without_waiting():
    from app.engines import auto_trader
    from app.models.schemas import AutoTraderState

    async def _exercise():
        auto_trader._process_running = False
        auto_trader._state_loaded = True
        auto_trader._auto_trader_state = AutoTraderState()
        started = asyncio.Event()
        release = asyncio.Event()

        async def _slow(snapshots, news=None, client=None):
            started.set()
            await release.wait()
            return auto_trader.get_state()

        with patch.object(auto_trader, "_process_locked", side_effect=_slow):
            first = asyncio.create_task(auto_trader.process({}))
            await started.wait()
            second = await auto_trader.process({})
            assert second is auto_trader._auto_trader_state
            release.set()
            await first

        auto_trader._auto_trader_state = None
        auto_trader._state_loaded = False

    try:
        asyncio.run(_exercise())
    finally:
        auto_trader._process_running = False
        auto_trader._auto_trader_state = None
        auto_trader._state_loaded = False


def test_trader_pass_runs_again_on_a_new_event_loop():
    """A pass on one loop must not leave the next loop waiting."""
    from app.engines import auto_trader
    from app.models.schemas import AutoTraderState

    async def _once():
        auto_trader._state_loaded = True
        auto_trader._auto_trader_state = AutoTraderState()
        with patch.object(
            auto_trader,
            "_process_locked",
            new=AsyncMock(return_value=auto_trader._auto_trader_state),
        ):
            return await auto_trader.process({})

    try:
        auto_trader._process_running = False
        first = asyncio.run(_once())
        second = asyncio.run(_once())
        assert first is not None
        assert second is not None
        assert auto_trader._process_running is False
    finally:
        auto_trader._process_running = False
        auto_trader._auto_trader_state = None
        auto_trader._state_loaded = False


# ---- Dec 15: the scheduled background REST refresh never rebuilt anything ----------


def _fresh_cache_state():
    from datetime import datetime

    snap = MagicMock()
    snap.dataReady = True
    snap.snapshots = {}
    market._cache = snap
    market._cache_time = datetime.now(market.IST)  # WS overlay keeps this fresh
    market._full_rest_task = None
    market._build_in_progress = False
    return snap


def _run_refresh(*, force_enabled=True, hold_lock=False):
    built = MagicMock()
    built.dataReady = True
    built.snapshots = {}
    build = AsyncMock(return_value=built)
    settings = MagicMock()
    settings.full_rest_background_force_enabled = force_enabled
    settings.full_rest_rebuild_timeout_seconds = 25.0
    settings.tick_overlay_max_age_seconds = 3.0
    settings.ws_snapshot_cache_interval_ms = 3000
    scan_done = MagicMock()

    async def _exercise():
        _fresh_cache_state()
        with patch.object(market, "get_settings", return_value=settings), patch.object(
            market, "_build_multi_snapshot", new=build
        ), patch.object(market, "is_ws_active", return_value=True), patch.object(
            market, "chain_data_stale", return_value=False
        ), patch.object(market, "rate_limit_active", return_value=False), patch.object(
            market, "_store_cache_async", new=AsyncMock()
        ), patch.object(market, "broadcast_snapshot", new=AsyncMock()), patch.object(
            market, "overlay_snapshot_live", side_effect=lambda s, **k: s
        ), patch.object(market, "mark_full_scan_done", scan_done):
            if hold_lock:
                await market._build_lock.acquire()
            try:
                assert market.schedule_chain_refresh(broadcast=False) is True
                await market._full_rest_task
            finally:
                if hold_lock:
                    market._build_lock.release()

    asyncio.run(_exercise())
    return build, scan_done


def test_background_chain_refresh_really_rebuilds_rest():
    build, scan_done = _run_refresh()
    build.assert_awaited_once()
    assert build.await_args.kwargs["run_trader"] is False
    scan_done.assert_not_called()  # must not push back the next entry scan


def test_background_refresh_switch_off_keeps_old_noop():
    build, _ = _run_refresh(force_enabled=False)
    build.assert_not_awaited()


def test_background_refresh_waits_for_a_real_build_in_progress():
    build, _ = _run_refresh(hold_lock=True)
    build.assert_not_awaited()


def test_other_callers_still_get_cache_while_background_refresh_runs():
    async def _exercise():
        _fresh_cache_state()
        gate = asyncio.Event()

        async def _hang():
            await gate.wait()

        market._full_rest_task = asyncio.create_task(_hang())
        try:
            with patch.object(market, "_build_multi_snapshot", new=AsyncMock()) as build, patch.object(
                market, "is_ws_active", return_value=True
            ), patch.object(market, "chain_data_stale", return_value=False):
                out = await market.get_multi_snapshot(force=True)
            build.assert_not_awaited()
            assert out is not None
        finally:
            gate.set()
            await market._full_rest_task
            market._full_rest_task = None

    asyncio.run(_exercise())


def test_settings_default_background_force_on():
    from app.config import Settings

    assert Settings().full_rest_background_force_enabled is True
