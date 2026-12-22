"""Market snapshot API."""

import asyncio
import logging
import time
from datetime import datetime
from typing import Any, Optional
from zoneinfo import ZoneInfo

import orjson
from fastapi import APIRouter
from fastapi.responses import Response, StreamingResponse

from app.config import get_settings
from app.engines.auto_trader import get_state, process, process_exits_only, refresh_trading_capital
from app.engines.capital_allocator import refresh_lot_sizes
from app.engines.realtime_engine import build_symbol_snapshot
from app.engines.snapshot_fast import overlay_snapshot_live, overlay_snapshot_ltps
from app.engines.psychology_engine import analyze_psychology, psychology_to_dict
from app.engines.adaptive_exits import compute_adaptive_exit_plan
from app.models.schemas import MultiSnapshot, StrategyType, SymbolSnapshot
from app.services.news_intelligence import aggregate_news_intelligence, fetch_market_news
from app.services.redis_store import has_upstox_token
from app.services.upstox import UpstoxClient, UpstoxError, rate_limit_active, rate_limit_cooldown_remaining
from app.services.upstox_ws import is_ws_active
from app.engines.ws_snapshot import build_ws_index_snapshot

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/market", tags=["market"])

_cache: Optional[MultiSnapshot] = None
_cache_time: Optional[datetime] = None
_build_lock = asyncio.Lock()
_capital_refresh_at: Optional[datetime] = None
_news_cache: Optional[list] = None
_news_cache_at: Optional[datetime] = None
_last_full_scan_mono: float = 0.0
_last_fast_cycle_ms: Optional[float] = None
_last_full_cycle_ms: Optional[float] = None
_sse_queues: set[asyncio.Queue] = set()
_cache_json: Optional[bytes] = None
_last_touch_mono: float = 0.0
_last_ws_overlay_mono: float = 0.0
_last_ws_cache_serialize_mono: float = 0.0
_last_exit_eval_mono: float = 0.0
_last_full_rest_mono: float = 0.0
_last_json_meta_sync_mono: float = 0.0
_sse_payload_dict: Optional[dict[str, Any]] = None
IST = ZoneInfo("Asia/Kolkata")

# Min interval between WS overlay + re-serialize on hot /snapshots/cached path
_CACHED_TOUCH_MIN_MS = 250
_build_in_progress: bool = False
_EXIT_EVAL_MIN_MS = 200.0
_FULL_REST_MIN_SECONDS = 45.0
_JSON_META_SYNC_MS = 400.0
_WS_OVERLAY_MIN_MS = 1000.0
_full_rest_task: Optional[asyncio.Task] = None


def _serialize_snapshot(snap: MultiSnapshot) -> bytes:
    return orjson.dumps(snap.model_dump(mode="json"))


def _update_cache_memory(snap: MultiSnapshot) -> MultiSnapshot:
    """In-memory cache update without JSON serialize — hot tick path."""
    global _cache, _cache_time
    snap = _finalize_snapshot(_attach_ws_tick_age(snap))
    _cache = snap
    _cache_time = datetime.now(IST)
    return snap


def _sync_cache_json_meta(*, force: bool = False) -> bytes | None:
    """Patch timestamp + wsTickAgeMs into cached JSON — SSE heartbeat path only.

    Full orjson round-trip on every tick was removed (event-loop hang). Throttled
    meta sync keeps UI data age honest during REST rebuilds without re-serializing
    the ~130KB snapshot tree on the hot tick path.
    """
    global _cache_json, _sse_payload_dict, _last_json_meta_sync_mono
    if not _cache_json or not _cache:
        return _cache_json
    now_mono = time.monotonic()
    if not force and (now_mono - _last_json_meta_sync_mono) * 1000 < _JSON_META_SYNC_MS:
        return _cache_json
    _last_json_meta_sync_mono = now_mono
    snap = _attach_ws_tick_age(_cache)
    snap = snap.model_copy(update={"timestamp": datetime.now(IST)})
    try:
        payload = orjson.loads(_cache_json)
        payload["timestamp"] = snap.timestamp.isoformat()
        if snap.wsTickAgeMs is not None:
            payload["wsTickAgeMs"] = snap.wsTickAgeMs
        if snap.dataReady:
            reason = str(payload.get("waitingReason") or "")
            if not reason or "refresh in progress" in reason.lower():
                payload["waitingReason"] = None
        _cache_json = orjson.dumps(payload)
        _sse_payload_dict = None
    except Exception:
        pass
    return _cache_json


async def _sync_cache_json_meta_async(*, force: bool = False) -> bytes | None:
    """Off-loop meta patch — keeps /snapshots/cached responsive during REST rebuild."""
    return await asyncio.to_thread(_sync_cache_json_meta, force=force)


def _finalize_snapshot(snap: MultiSnapshot) -> MultiSnapshot:
    """Clear stale waitingReason when market data is ready (keeps rate-limit messages)."""
    if not snap.dataReady:
        return snap
    reason = (snap.waitingReason or "").lower()
    if "cooling down" in reason or "rate limit" in reason or "429" in reason:
        return snap
    if snap.waitingReason:
        return snap.model_copy(update={"waitingReason": None})
    return snap


def _attach_ws_tick_age(snap: MultiSnapshot) -> MultiSnapshot:
    if not is_ws_active():
        return snap
    from app.services.tick_store import status as tick_status

    age = tick_status().get("lastTickAgeMs")
    if age is None:
        return snap
    return snap.model_copy(update={"wsTickAgeMs": int(age)})


def _store_cache(snap: MultiSnapshot) -> None:
    global _cache, _cache_time, _cache_json, _sse_payload_dict
    snap = _finalize_snapshot(_attach_ws_tick_age(snap))
    _cache = snap
    _cache_time = datetime.now(IST)
    _cache_json = _serialize_snapshot(snap)
    _sse_payload_dict = None


async def _store_cache_async(snap: MultiSnapshot) -> None:
    """Serialize off the event loop — keeps /health responsive under load."""
    global _cache, _cache_time, _cache_json, _sse_payload_dict
    snap = _finalize_snapshot(_attach_ws_tick_age(snap))
    _cache = snap
    _cache_time = datetime.now(IST)
    _cache_json = await asyncio.to_thread(_serialize_snapshot, snap)
    _sse_payload_dict = None


def _ws_overlay_min_interval_ms() -> float:
    settings = get_settings()
    return max(_WS_OVERLAY_MIN_MS, settings.sse_heartbeat_seconds * 1000)


def ws_overlay_due() -> bool:
    """Throttle dedicated ws_overlay radar cycle (health source + optional broadcast)."""
    return (time.monotonic() - _last_ws_overlay_mono) * 1000 >= _ws_overlay_min_interval_ms()


def ws_cache_serialize_due() -> bool:
    """Throttle full cache re-serialize on hot WS paths without blocking ws_overlay health."""
    return (
        (time.monotonic() - _last_ws_cache_serialize_mono) * 1000
        >= _ws_overlay_min_interval_ms()
    )


def _mark_ws_cache_serialize_done() -> None:
    global _last_ws_cache_serialize_mono
    _last_ws_cache_serialize_mono = time.monotonic()


def exit_eval_due() -> bool:
    return (time.monotonic() - _last_exit_eval_mono) * 1000 >= _EXIT_EVAL_MIN_MS


def full_rest_rebuild_due() -> bool:
    """True when a full REST chain refresh is due — backs off after slow builds."""
    settings = get_settings()
    min_s = float(getattr(settings, "full_rest_min_seconds", _FULL_REST_MIN_SECONDS) or _FULL_REST_MIN_SECONDS)
    slow_ms = float(getattr(settings, "full_rest_backoff_slow_ms", 15000.0) or 15000.0)
    backoff_s = float(getattr(settings, "full_rest_backoff_seconds", 75.0) or 75.0)
    if _last_full_cycle_ms is not None and _last_full_cycle_ms >= slow_ms:
        min_s = max(min_s, backoff_s)
    return (time.monotonic() - _last_full_rest_mono) >= min_s


def mark_full_rest_done() -> None:
    global _last_full_rest_mono
    _last_full_rest_mono = time.monotonic()


def full_rest_rebuild_running() -> bool:
    return _full_rest_task is not None and not _full_rest_task.done()


def rebuild_load_active() -> bool:
    """True while a full REST rebuild holds the build lock or runs in background."""
    return _build_in_progress or full_rest_rebuild_running() or _build_lock.locked()


def schedule_chain_refresh(*, broadcast: bool = True) -> bool:
    """Refresh the REST chain without a second trader pass.

    The monitor loop already runs entries on the live websocket path. A trader
    pass inside this rebuild holds the build lock and stacks on that pass, which
    stalls the entry scan for the length of both.
    """
    return schedule_full_rest_rebuild(broadcast=broadcast, run_trader=False)


def schedule_full_rest_rebuild(*, broadcast: bool = True, run_trader: bool = True) -> bool:
    """
    Start a full REST rebuild as a background task.

    Critical: do NOT await this from the monitor loop — a slow Upstox rebuild
    (observed 90s+) blocks WS overlays and makes the UI look offline.
    """
    global _full_rest_task
    if full_rest_rebuild_running() or _build_in_progress:
        return False

    async def _run() -> None:
        try:
            # Dec 15: with force=False this task never rebuilt anything — it saw itself as
            # "rebuild running" (served stale) and the WS overlay keeps the cache TTL fresh,
            # so REST only refreshed via the entry scan's 120s stale-chain force (alert at
            # 105s). It is already paced by full_rest_rebuild_due() (45s / 75s backoff).
            await get_multi_snapshot(
                broadcast=broadcast,
                force=bool(
                    getattr(get_settings(), "full_rest_background_force_enabled", True)
                ),
                run_trader=run_trader,
                background=True,
            )
        except Exception as exc:
            logger.warning("Background full REST rebuild failed: %s", exc)
        finally:
            mark_full_rest_done()

    _full_rest_task = asyncio.create_task(_run())
    logger.info("Scheduled background full REST rebuild (timeout-protected)")
    return True


def _serve_stale_cache(*, reason: str = "") -> MultiSnapshot:
    """Instant read — never waits on _build_lock or REST rebuild."""
    now = datetime.now(IST)
    if _cache and _cache.snapshots:
        waiting = None
        if reason:
            low = reason.lower()
            if "refresh in progress" not in low:
                waiting = reason
        stale = _shallow_cache_copy(
            auto_trader=get_state(),
            waiting_reason=waiting if (_cache.dataReady and waiting) else (None if _cache.dataReady else reason),
        )
        stale.timestamp = now
        return stale
    return MultiSnapshot(
        timestamp=now,
        dataReady=False,
        waitingReason=reason or "Snapshot cache empty",
        snapshots={},
        autoTrader=get_state(),
    )


def _touch_cached_snapshot(
    *,
    overlay_ws: bool = False,
    light: bool = False,
    attach_trader: bool = True,
) -> Optional[MultiSnapshot]:
    """Refresh timestamp + WS overlay without a full REST rebuild."""
    global _cache
    if not _cache:
        return None
    settings = get_settings()
    overlays = None
    if overlay_ws and is_ws_active() and _cache.dataReady:
        if light:
            from app.engines.snapshot_fast import overlay_snapshot_spot_charts

            overlays = overlay_snapshot_spot_charts(
                _cache.snapshots,
                max_age_seconds=settings.tick_overlay_max_age_seconds,
            )
        else:
            overlays = overlay_snapshot_live(
                _cache.snapshots,
                max_age_seconds=settings.tick_overlay_max_age_seconds,
            )
    snap = _shallow_cache_copy(
        snapshots=overlays,
        auto_trader=get_state() if attach_trader else None,
    )
    return snap


def _refresh_cached_json(*, overlay_ws: bool = False) -> bytes:
    """
    Throttled serialize for hot UI poll.

    Prefer serving last `_cache_json` when still fresh — rebuilding model_dump
    on the event loop freezes /health under load. Full rebuild happens via
    `_store_cache_async` on overlay/REST paths.
    """
    global _cache_json, _last_touch_mono
    now_mono = time.monotonic()
    if _cache_json and (now_mono - _last_touch_mono) * 1000 < _CACHED_TOUCH_MIN_MS:
        return _cache_json
    # Serve stale JSON rather than blocking the loop on a full dump.
    if _cache_json:
        _last_touch_mono = now_mono
        return _cache_json
    _last_touch_mono = now_mono
    if not _cache or not _cache.snapshots:
        return b"{}"
    touched = _touch_cached_snapshot(overlay_ws=overlay_ws, light=True)
    snap = touched if touched else _cache
    _cache_json = _serialize_snapshot(snap)
    return _cache_json


def _effective_cache_seconds() -> float:
    settings = get_settings()
    if is_ws_active():
        # WS overlays LTPs on cache — avoid full REST rebuild every tick (was 75ms → 429s)
        return max(1.0, settings.ws_snapshot_cache_interval_ms / 1000.0)
    return settings.snapshot_cache_interval_ms / 1000.0


def invalidate_snapshot_cache(*, force: bool = False) -> None:
    """Force next snapshot build — used on WebSocket tick wake."""
    global _cache_time, _cache_json
    if not force and rebuild_load_active():
        return
    _cache_time = None
    _cache_json = None


def mark_full_scan_done() -> None:
    global _last_full_scan_mono
    _last_full_scan_mono = time.monotonic()


def entry_scan_due() -> bool:
    from app.engines.session_timing import effective_entry_scan_interval_ms

    if _last_full_scan_mono <= 0:
        return True
    elapsed_ms = (time.monotonic() - _last_full_scan_mono) * 1000
    interval_ms = effective_entry_scan_interval_ms()
    if entry_scan_skippable():
        interval_ms = max(
            interval_ms,
            float(
                getattr(
                    get_settings(),
                    "open_position_entry_scan_interval_ms",
                    5000.0,
                )
                or 5000.0
            ),
        )
    return elapsed_ms >= interval_ms


def _at_max_explosion_positions(state: Any = None) -> bool:
    """True when best-only / allocation sleeves are full — skip heavy entry scans."""
    s = get_settings()
    st = state if state is not None else get_state()
    best_only = bool(getattr(s, "selector_best_only_enabled", True))
    max_positions = max(
        1,
        int(getattr(s, "ftv_allocation_max_positions", 3) or 3),
    )
    if best_only:
        max_positions = 1
    open_explosions = sum(
        1
        for trade in getattr(st, "openPaperTrades", []) or []
        if getattr(trade, "strategyType", None) == StrategyType.EXPLOSIVE
    )
    return open_explosions >= max_positions


def entry_scan_skippable() -> bool:
    """Tick-fast exits own open positions — defer heavy entry scan while full."""
    if not bool(getattr(get_settings(), "open_position_skip_entry_scan_enabled", True)):
        return False
    if not can_run_tick_fast():
        return False
    return _at_max_explosion_positions()


_last_session_close_backstop_mono = 0.0


async def run_session_close_backstop_cycle() -> int:
    """Background-loop backstop: flatten legs still OPEN past session close (data or not)."""
    global _last_session_close_backstop_mono
    settings = get_settings()
    retry = float(getattr(settings, "session_close_backstop_retry_seconds", 10.0) or 10.0)
    if time.monotonic() - _last_session_close_backstop_mono < retry:
        return 0
    _last_session_close_backstop_mono = time.monotonic()
    from app.engines.auto_trader import run_session_close_backstop

    snaps = dict(_cache.snapshots) if _cache is not None and _cache.snapshots else {}
    try:
        overlays = overlay_snapshot_live(
            snaps, max_age_seconds=settings.tick_overlay_max_age_seconds,
        ) if snaps else {}
    except Exception:
        overlays = snaps
    return await run_session_close_backstop(overlays, client=UpstoxClient())


def can_run_tick_fast() -> bool:
    settings = get_settings()
    if not settings.tick_fast_exit_enabled or not _cache or not _cache.dataReady:
        return False
    if not get_state().openPaperTrades:
        return False
    return is_ws_active()


def latency_stats() -> dict[str, Any]:
    settings = get_settings()
    return {
        "latencyMode": settings.latency_mode,
        "tickFastExitEnabled": settings.tick_fast_exit_enabled,
        "entryScanIntervalMs": settings.entry_scan_interval_ms,
        "expiryEntryScanIntervalMs": settings.expiry_entry_scan_interval_ms,
        "explosionOpenScanIntervalMs": settings.explosion_open_scan_interval_ms,
        "marketPollIntervalWsMs": settings.market_poll_interval_ws_ms,
        "marketPollIntervalMs": settings.market_poll_interval_ms,
        "tickSnapshotIntervalMs": settings.tick_snapshot_interval_ms,
        "snapshotCacheIntervalMs": settings.snapshot_cache_interval_ms,
        "wsSnapshotCacheIntervalMs": settings.ws_snapshot_cache_interval_ms,
        "sseHeartbeatSeconds": settings.sse_heartbeat_seconds,
        "lastFastCycleMs": _last_fast_cycle_ms,
        "lastFullCycleMs": _last_full_cycle_ms,
        "buildInProgress": _build_in_progress,
        "fullRestRebuildRunning": full_rest_rebuild_running(),
        "buildLockHeld": _build_lock.locked(),
        "rebuildLoadActive": rebuild_load_active(),
        "entryScanDue": entry_scan_due(),
        "entryScanSkippable": entry_scan_skippable(),
        "atMaxExplosionPositions": _at_max_explosion_positions(),
        "canRunTickFast": can_run_tick_fast(),
        "buildingLtpMonitorEnabled": bool(
            getattr(settings, "building_ltp_monitor_enabled", True)
        ),
        "buildingLtpMonitorMinMs": float(
            getattr(settings, "building_ltp_monitor_min_ms", 75.0) or 75.0
        ),
        "fullRestMinSeconds": float(
            getattr(get_settings(), "full_rest_min_seconds", _FULL_REST_MIN_SECONDS) or _FULL_REST_MIN_SECONDS
        ),
        "fullRestTimeoutSeconds": float(
            getattr(get_settings(), "full_rest_rebuild_timeout_seconds", 25.0) or 25.0
        ),
    }


async def _fetch_news_cached() -> list:
    global _news_cache, _news_cache_at
    settings = get_settings()
    now = datetime.now(IST)
    if _news_cache is not None and _news_cache_at is not None:
        age = (now - _news_cache_at).total_seconds()
        if age < settings.news_cache_seconds:
            return _news_cache
    _news_cache = await fetch_market_news()
    _news_cache_at = now
    return _news_cache


def _news_payload(news: list) -> dict[str, Any]:
    """Dashboard news response with refresh metadata (5-minute cache cadence)."""
    settings = get_settings()
    now = datetime.now(IST)
    age = 0.0
    if _news_cache_at is not None:
        age = max(0.0, (now - _news_cache_at).total_seconds())
    remaining = max(0.0, settings.news_cache_seconds - age)
    return {
        "items": news,
        "refreshedAt": _news_cache_at.isoformat() if _news_cache_at else None,
        "cacheSeconds": settings.news_cache_seconds,
        "ageSeconds": round(age, 1),
        "nextRefreshInSeconds": round(remaining, 1),
        "aggregate": aggregate_news_intelligence(news),
    }


def _shallow_cache_copy(
    *,
    snapshots: Optional[dict] = None,
    auto_trader: Any = None,
    news: Any = None,
    waiting_reason: Any = ...,
) -> MultiSnapshot:
    """Shallow MultiSnapshot copy — deep=True on ~130KB trees freezes the event loop."""
    assert _cache is not None
    snap = _cache.model_copy(deep=False)
    snap.timestamp = datetime.now(IST)
    if snapshots is not None:
        snap.snapshots = snapshots
    if auto_trader is not None:
        snap.autoTrader = auto_trader
    if news is not None:
        snap.news = news
    if waiting_reason is not ...:
        snap.waitingReason = waiting_reason
    elif snap.dataReady:
        snap.waitingReason = None
    return snap


def snapshot_chain_ready(snap: SymbolSnapshot) -> bool:
    """True when REST option chain is present — WS spot-only shells are not tradable."""
    if not getattr(snap, "dataAvailable", False):
        return False
    if not getattr(snap, "optionExpiry", None):
        return False
    heatmap = getattr(snap, "heatmap", None) or []
    if len(heatmap) < 5:
        return False
    if float(getattr(snap, "spot", 0) or 0) <= 0:
        return False
    return True


def snapshot_needs_chain_rebuild(snap: SymbolSnapshot) -> bool:
    """Premarket / index-only cache must not survive into LIVE_MARKET."""
    from app.services.upstox import get_market_phase_for_symbol

    sym = str(getattr(snap, "symbol", "") or "")
    if get_market_phase_for_symbol(sym) != "LIVE_MARKET":
        return False
    phase = getattr(snap, "marketPhase", None)
    phase_s = phase.value if hasattr(phase, "value") else str(phase or "")
    if phase_s == "PREMARKET":
        return True
    return not snapshot_chain_ready(snap)


def max_symbol_snapshot_age_seconds(snapshots: dict) -> float:
    """Age of the oldest REST chain timestamp (ignores WS-only / premarket shells)."""
    now = datetime.now(IST)
    worst = 0.0
    seen = 0
    for snap in snapshots.values():
        if not snapshot_chain_ready(snap):
            continue
        seen += 1
        ts = getattr(snap, "timestamp", None)
        if ts is None:
            return 999999.0
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=IST)
        worst = max(worst, (now - ts).total_seconds())
    if seen == 0:
        return 999999.0
    return worst


def chain_data_stale(snapshots: Optional[dict] = None) -> bool:
    """True when heatmap/OI missing, phase stuck premarket, or REST chain too old."""
    snaps = snapshots
    if snaps is None:
        if not _cache or not _cache.snapshots:
            return True
        snaps = _cache.snapshots
    for snap in snaps.values():
        if snapshot_needs_chain_rebuild(snap):
            return True
    max_age = float(
        getattr(get_settings(), "ws_chain_refresh_max_age_seconds", 120.0) or 120.0
    )
    return max_symbol_snapshot_age_seconds(snaps) >= max_age


def _stamp_snapshot_symbols_now(snapshots: dict) -> dict:
    """WS overlay path — do not bump REST chain timestamps (Sep29 premarket shell bug)."""
    return snapshots


def _refresh_explosion_alerts_cpu(
    snapshots: dict,
    *,
    today: str,
) -> None:
    from app.engines.explosion_detector import refresh_snapshot_explosion_alerts

    for snap in snapshots.values():
        if not snap.dataAvailable or not snapshot_chain_ready(snap):
            continue
        expiry_day = bool(snap.optionExpiry and str(snap.optionExpiry)[:10] == today)
        refresh_snapshot_explosion_alerts(snap, expiry_day=expiry_day)


async def _refresh_explosion_alerts_async(snapshots: dict, *, today: str) -> None:
    await asyncio.to_thread(_refresh_explosion_alerts_cpu, snapshots, today=today)


async def _record_radar_pipeline_async(
    snapshots: dict,
    *,
    source: str,
) -> None:
    """Archive top radars + premium tape (must run from 9:15 open, not only entry scan)."""
    settings = get_settings()
    if not bool(getattr(settings, "radar_record_on_ws_overlay_enabled", True)):
        return
    try:
        from app.services.radar_archive import record_top_radars
        from app.services.radar_learning import record_market_observations
        from app.services.radar_health import record_component_success

        await asyncio.to_thread(record_top_radars, snapshots, source=source)
        await asyncio.to_thread(
            record_market_observations,
            snapshots,
            source=source,
        )
        record_component_success(
            "radarPipeline",
            detail={"source": source},
        )
    except Exception as exc:
        logger.warning("Failed to persist radar from %s: %s", source, exc)
        try:
            from app.services.radar_health import record_component_error

            record_component_error("radarPipeline", exc)
        except Exception:
            pass


async def _touch_ws_overlay_health_async(snapshots: dict) -> None:
    """Keep ws_overlay lastSeenAt fresh when overlay runs outside run_ws_overlay_cycle."""
    settings = get_settings()
    if not bool(getattr(settings, "radar_record_on_ws_overlay_enabled", True)):
        return
    try:
        from app.services.radar_health import record_source

        await asyncio.to_thread(record_source, "ws_overlay", snapshots)
    except Exception as exc:
        logger.debug("ws_overlay health touch failed: %s", exc)


async def _touch_ws_entry_scan_health_async(snapshots: dict) -> None:
    """Keep ws_entry_scan fresh on tick-fast / building paths when full entry scan is skipped."""
    settings = get_settings()
    if not bool(getattr(settings, "radar_record_on_ws_overlay_enabled", True)):
        return
    try:
        from app.services.radar_health import record_source

        await asyncio.to_thread(record_source, "ws_entry_scan", snapshots)
    except Exception as exc:
        logger.debug("ws_entry_scan health touch failed: %s", exc)


async def run_ws_overlay_cycle(*, broadcast: bool = False) -> Optional[MultiSnapshot]:
    """WS overlay only — refresh cache + SSE without trader REST work."""
    global _last_fast_cycle_ms, _last_ws_overlay_mono
    if not _cache or not _cache.dataReady or not is_ws_active():
        return None
    if not ws_overlay_due():
        return _cache

    t0 = time.perf_counter()
    settings = get_settings()
    overlays = overlay_snapshot_live(
        _cache.snapshots,
        max_age_seconds=settings.tick_overlay_max_age_seconds,
    )
    from app.engines.expiry_day_guards import _today_str

    today = _today_str()
    await _refresh_explosion_alerts_async(overlays, today=today)
    overlays = _stamp_snapshot_symbols_now(overlays)
    await _record_radar_pipeline_async(overlays, source="ws_overlay")
    await _touch_ws_entry_scan_health_async(overlays)
    snapshot = _shallow_cache_copy(snapshots=overlays, auto_trader=get_state())
    await _store_cache_async(snapshot)
    _last_ws_overlay_mono = time.monotonic()
    _mark_ws_cache_serialize_done()
    _last_fast_cycle_ms = round((time.perf_counter() - t0) * 1000, 2)

    if broadcast:
        await broadcast_snapshot(snapshot)
    return snapshot


async def run_building_ltp_entry_cycle(
    *,
    broadcast: bool = False,
    run_trader: bool = True,
) -> Optional[MultiSnapshot]:
    """On every meaningful BUILDING LTP move: refresh explosions and take if ready.

    Entry-scan cadence alone is too sparse for V-base lifts. This path feeds each
    WS LTP print into the explosion/ICT history and re-runs the trader so a
    local-base BUILDING lift is not missed between full scans.
    """
    global _last_fast_cycle_ms, _last_ws_overlay_mono
    if not _cache or not _cache.dataReady:
        return None
    if not is_ws_active():
        return None

    from app.engines.building_ltp_monitor import (
        building_ltp_monitor_due,
        clear_building_scoreboard,
        mark_building_ltp_cycle_done,
        mark_building_ltps_seen,
    )

    settings = get_settings()
    from app.engines.expiry_day_guards import _today_str

    today = _today_str()
    # WS LTPs first — explosion scan reads heatmap LTPs (Sep24: refresh-before-overlay = 0 alerts).
    probe = overlay_snapshot_live(
        _cache.snapshots,
        max_age_seconds=settings.tick_overlay_max_age_seconds,
    )
    await _refresh_explosion_alerts_async(probe, today=today)
    probe = _stamp_snapshot_symbols_now(probe)
    await _record_radar_pipeline_async(probe, source="building_ltp")
    await _touch_ws_overlay_health_async(probe)
    await _touch_ws_entry_scan_health_async(probe)
    if not building_ltp_monitor_due(probe):
        snapshot = _shallow_cache_copy(snapshots=probe, auto_trader=get_state())
        if ws_cache_serialize_due():
            await _store_cache_async(snapshot)
            _mark_ws_cache_serialize_done()
        else:
            _update_cache_memory(snapshot)
        return snapshot

    t0 = time.perf_counter()

    # Score EVERY watched BUILDING name on this LTP cycle; take only the best.
    auto_state = get_state()
    at_max = _at_max_explosion_positions(auto_state)
    try:
        from app.engines.building_ltp_monitor import publish_scoreboard_for_snapshots

        board = publish_scoreboard_for_snapshots(probe, state=auto_state)
        auto_state.buildingLtpMonitor = board
    except Exception as exc:
        logger.warning("BUILDING LTP scoreboard failed: %s", exc)
        clear_building_scoreboard()
        auto_state.buildingLtpMonitor = {"error": str(exc)[:200]}

    news = await _fetch_news_cached()
    if run_trader and not rate_limit_active() and not at_max:
        client = UpstoxClient()
        auto_state = await process(probe, news=news, client=client)
        # Keep scoreboard visible on trader state after process mutates it.
        try:
            from app.engines.building_ltp_monitor import building_scoreboard_snapshot

            auto_state.buildingLtpMonitor = {
                **(auto_state.buildingLtpMonitor or {}),
                **building_scoreboard_snapshot(),
            }
        except Exception:
            pass
    else:
        auto_state = get_state()

    snapshot = _shallow_cache_copy(
        snapshots=probe,
        auto_trader=auto_state,
        news=news,
    )
    _update_cache_memory(snapshot)
    mark_building_ltps_seen(probe)
    mark_building_ltp_cycle_done()
    clear_building_scoreboard()
    _last_fast_cycle_ms = round((time.perf_counter() - t0) * 1000, 2)

    if ws_cache_serialize_due():
        await _store_cache_async(snapshot)
        _mark_ws_cache_serialize_done()
        if broadcast:
            await broadcast_snapshot(snapshot)
    return snapshot


async def run_entry_scan_on_cache(
    *,
    broadcast: bool = False,
    run_trader: bool = True,
) -> Optional[MultiSnapshot]:
    """Entry scan on WS-overlaid cache — skip expensive REST chain rebuild when WS is live."""
    global _last_fast_cycle_ms
    if not _cache or not _cache.dataReady:
        try:
            from app.services.radar_learning import record_pipeline_event

            await asyncio.to_thread(
                record_pipeline_event,
                "ENTRY_SCAN_SKIPPED",
                source="ws_entry_scan",
                detail={
                    "cachePresent": bool(_cache),
                    "dataReady": bool(_cache and _cache.dataReady),
                    "waitingReason": str(getattr(_cache, "waitingReason", "") or "")[:200],
                },
                throttle_key="entry-scan-skipped",
                throttle_seconds=15.0,
            )
        except Exception as exc:
            logger.debug("Failed to persist skipped entry scan telemetry: %s", exc)
        return None

    if chain_data_stale(_cache.snapshots) and not rebuild_load_active():
        logger.warning(
            "Entry scan: chain cache stale (%.0fs) — forcing REST rebuild",
            max_symbol_snapshot_age_seconds(_cache.snapshots),
        )
        invalidate_snapshot_cache(force=True)
        return await get_multi_snapshot(
            broadcast=broadcast,
            force=True,
            run_trader=run_trader,
        )

    t0 = time.perf_counter()
    settings = get_settings()
    overlays = overlay_snapshot_live(
        _cache.snapshots,
        max_age_seconds=settings.tick_overlay_max_age_seconds,
    )
    from app.engines.expiry_day_guards import _today_str

    today = _today_str()
    auto_state = get_state()
    await _refresh_explosion_alerts_async(overlays, today=today)
    overlays = _stamp_snapshot_symbols_now(overlays)
    await _record_radar_pipeline_async(overlays, source="ws_entry_scan")
    await _touch_ws_overlay_health_async(overlays)
    news = await _fetch_news_cached()
    auto_state = get_state()
    at_max = _at_max_explosion_positions(auto_state)
    if not at_max:
        try:
            from app.engines.building_ltp_monitor import (
                clear_building_scoreboard,
                publish_scoreboard_for_snapshots,
            )

            board = publish_scoreboard_for_snapshots(overlays, state=auto_state)
            auto_state.buildingLtpMonitor = board
        except Exception as exc:
            logger.warning("BUILDING entry-scan scoreboard failed: %s", exc)
            try:
                from app.engines.building_ltp_monitor import clear_building_scoreboard

                clear_building_scoreboard()
            except Exception:
                pass

    if run_trader:
        client = UpstoxClient()
        if at_max and can_run_tick_fast():
            auto_state = await process_exits_only(overlays, client=client)
        else:
            auto_state = await process(overlays, news=news, client=client)
        if not at_max:
            try:
                from app.engines.building_ltp_monitor import building_scoreboard_snapshot

                auto_state.buildingLtpMonitor = {
                    **(auto_state.buildingLtpMonitor or {}),
                    **building_scoreboard_snapshot(),
                }
            except Exception:
                pass
    else:
        auto_state = get_state()

    if not at_max:
        try:
            from app.engines.building_ltp_monitor import (
                clear_building_scoreboard,
                mark_building_ltps_seen,
            )

            mark_building_ltps_seen(overlays)
            clear_building_scoreboard()
        except Exception:
            pass

    snapshot = _shallow_cache_copy(
        snapshots=overlays,
        auto_trader=auto_state,
        news=news,
    )
    _update_cache_memory(snapshot)

    if ws_cache_serialize_due():
        await _store_cache_async(snapshot)
        _mark_ws_cache_serialize_done()
        if broadcast:
            await broadcast_snapshot(snapshot)

    _last_fast_cycle_ms = round((time.perf_counter() - t0) * 1000, 2)
    return snapshot


async def run_tick_fast_cycle(*, broadcast: bool = False) -> Optional[MultiSnapshot]:
    """Tick-fast path — overlay WS LTPs on cache and evaluate exits only."""
    global _last_fast_cycle_ms, _last_exit_eval_mono
    if not _cache or not _cache.dataReady:
        return None
    if not exit_eval_due():
        return _cache

    t0 = time.perf_counter()
    settings = get_settings()
    overlays = overlay_snapshot_live(
        _cache.snapshots,
        max_age_seconds=settings.tick_overlay_max_age_seconds,
    )
    client = UpstoxClient()
    auto_state = await process_exits_only(overlays, client=client)

    snapshot = _shallow_cache_copy(snapshots=overlays, auto_trader=auto_state)
    _update_cache_memory(snapshot)
    _last_exit_eval_mono = time.monotonic()
    await _touch_ws_overlay_health_async(overlays)
    await _touch_ws_entry_scan_health_async(overlays)

    if ws_cache_serialize_due():
        await _store_cache_async(snapshot)
        _mark_ws_cache_serialize_done()
        if broadcast:
            await broadcast_snapshot(snapshot)

    _last_fast_cycle_ms = round((time.perf_counter() - t0) * 1000, 2)
    return snapshot


async def _serve_ws_fallback_during_cooldown(*, broadcast: bool = False) -> Optional[MultiSnapshot]:
    """Index LTP from WebSocket when REST is cooling down and no stale cache exists."""
    ws_snap = build_ws_index_snapshot()
    if not ws_snap:
        return None
    if broadcast:
        await broadcast_snapshot(ws_snap)
    return ws_snap


async def _serve_stale_during_cooldown(*, broadcast: bool = False) -> Optional[MultiSnapshot]:
    """Serve last good snapshot while Upstox REST is in 429 cooldown — no API hammering."""
    global _cache
    if not _cache or not _cache.dataReady:
        return None
    secs = int(rate_limit_cooldown_remaining())
    stale = _shallow_cache_copy(
        auto_trader=get_state(),
        waiting_reason=f"Upstox cooling down — retry in {secs}s · showing last good data",
    )
    if broadcast:
        await broadcast_snapshot(stale)
    return stale


def _enrich_snapshots_cpu(snapshots: dict, news: list) -> tuple[dict, bool, Optional[str]]:
    """Sync post-build enrichment — run off the event loop during full REST rebuild."""
    news_sentiment_agg = aggregate_news_intelligence(news).get("bias", "NEUTRAL")
    for sym, snap in snapshots.items():
        if not snap.dataAvailable:
            continue
        ps = analyze_psychology(snap, news)
        snap.psychology = psychology_to_dict(ps)
        hint = compute_adaptive_exit_plan(
            snap, StrategyType.SCALP, ps, snap.optimizedProfile, confidence=snap.tradeQualityScore, news=news,
        )
        snap.adaptiveExitHint = hint.to_dict()
        snap.psychology["newsAggregate"] = news_sentiment_agg

    _enrich_smt_divergence(snapshots)

    from app.engines.expiry_day_guards import refresh_expiry_session

    refresh_expiry_session(snapshots)

    data_ready = any(s.dataAvailable for s in snapshots.values())
    waiting_reason = None
    if not data_ready:
        errors = [s.error for s in snapshots.values() if s.error]
        waiting_reason = errors[0] if errors else "Waiting for real Upstox data"
    return snapshots, data_ready, waiting_reason


def _enrich_smt_divergence(snapshots: dict) -> None:
    """Cross-index SMT divergence between first two available symbols."""
    from app.engines.chart_advanced_analysis import detect_smt_divergence

    symbols = [s for s, snap in snapshots.items() if snap.dataAvailable and snap.chartAnalysis]
    if len(symbols) < 2:
        return
    primary, compare = symbols[0], symbols[1]
    p_snap = snapshots[primary]
    c_snap = snapshots[compare]
    p_closes = (p_snap.chartAnalysis.recentCloses or []) if p_snap.chartAnalysis else []
    c_closes = (c_snap.chartAnalysis.recentCloses or []) if c_snap.chartAnalysis else []
    if len(p_closes) < 15 or len(c_closes) < 15:
        return
    smt = detect_smt_divergence(p_closes, c_closes, primary_symbol=primary, compare_symbol=compare)
    if smt and p_snap.chartAnalysis:
        updated = p_snap.chartAnalysis.model_copy(update={"smtDivergence": smt})
        p_snap.chartAnalysis = updated
        if smt.get("bias") == "BEARISH":
            p_snap.chartAnalysis.keySignals = (p_snap.chartAnalysis.keySignals or [])[:8] + [
                f"SMT: {smt.get('message', '')}",
            ]


async def _build_multi_snapshot(*, run_trader: bool = True) -> MultiSnapshot:
    global _capital_refresh_at
    settings = get_settings()
    now = datetime.now(IST)

    if not await has_upstox_token():
        return MultiSnapshot(
            timestamp=now,
            dataReady=False,
            waitingReason="Upstox not authenticated — open /api/upstox/login-url",
            snapshots={},
            autoTrader=get_state(),
        )

    if rate_limit_active():
        secs = int(rate_limit_cooldown_remaining())
        raise UpstoxError(f"Upstox cooling down — retry in {secs}s")

    news = await _fetch_news_cached()
    # Only verified/corroborated, fresh India-relevant context reaches TQS.
    # Unverified social posts remain display-only in the news panel.
    news_sentiment = aggregate_news_intelligence(news).get("bias", "NEUTRAL")

    client = UpstoxClient()
    try:
        await refresh_lot_sizes(client)
    except Exception as e:
        logger.warning("Lot size refresh failed: %s", e)

    from app.engines.capital_allocator import ensure_paper_sizing_capital, should_use_live_broker_capital

    if should_use_live_broker_capital():
        refresh_due = (
            _capital_refresh_at is None
            or (now - _capital_refresh_at).total_seconds() >= settings.capital_refresh_seconds
        )
        if refresh_due:
            try:
                await refresh_trading_capital(client)
                _capital_refresh_at = now
            except Exception as e:
                logger.warning("Capital refresh failed: %s", e)
    else:
        ensure_paper_sizing_capital()

    snapshots = {}
    # Parallel symbol builds — throttle lock still serializes Upstox HTTP per request
    async def _build_one(sym: str):
        try:
            return sym, await build_symbol_snapshot(sym, client, news_sentiment)
        except Exception as e:
            logger.error("Snapshot failed for %s: %s", sym, e)
            return sym, e

    results = await asyncio.gather(*[_build_one(sym) for sym in settings.symbols])
    await asyncio.sleep(0)
    for sym, result in results:
        if isinstance(result, Exception):
            err_msg = str(result)
            if _cache and sym in _cache.snapshots and _cache.snapshots[sym].dataAvailable:
                logger.info("Reusing stale snapshot for %s", sym)
                snapshots[sym] = _cache.snapshots[sym]
            else:
                from app.models.schemas import MarketPhase, SymbolSnapshot
                snapshots[sym] = SymbolSnapshot(
                    symbol=sym,
                    timestamp=now,
                    marketPhase=MarketPhase.LIVE_MARKET,
                    dataAvailable=False,
                    error=err_msg[:200],
                )
        else:
            snapshots[sym] = result

    snapshots, data_ready, waiting_reason = await asyncio.to_thread(
        _enrich_snapshots_cpu, snapshots, news,
    )
    await asyncio.sleep(0)

    if data_ready and run_trader:
        auto_state = await process(snapshots, news=news, client=client)
    else:
        auto_state = get_state()

    return MultiSnapshot(
        timestamp=now,
        dataReady=data_ready,
        waitingReason=waiting_reason,
        snapshots=snapshots,
        autoTrader=auto_state,
        news=news,
    )


async def broadcast_snapshot(snapshot: MultiSnapshot | None = None) -> None:
    """Push snapshot to all SSE subscribers — never model_dump on the event loop."""
    global _sse_payload_dict
    if not _sse_queues:
        return
    snap = snapshot or _cache
    if snap is not None and snap is _cache and _cache_json:
        if _sse_payload_dict is None:
            _sse_payload_dict = await asyncio.to_thread(orjson.loads, _cache_json)
        payload = _sse_payload_dict
    elif snap is not None:
        # Prefer cached bytes; fall back to off-loop serialize (hang killer).
        if _cache_json and snap is _cache:
            payload = await asyncio.to_thread(orjson.loads, _cache_json)
        else:
            raw = await asyncio.to_thread(_serialize_snapshot, snap)
            payload = await asyncio.to_thread(orjson.loads, raw)
    else:
        return
    dead: list[asyncio.Queue] = []
    for q in list(_sse_queues):
        try:
            q.put_nowait(payload)
        except asyncio.QueueFull:
            try:
                q.get_nowait()
                q.put_nowait(payload)
            except Exception:
                dead.append(q)
    for q in dead:
        _sse_queues.discard(q)


async def get_multi_snapshot_fast(*, overlay_ws: bool = True) -> MultiSnapshot:
    """Fast read for diagnostics — never triggers a full REST rebuild."""
    now = datetime.now(IST)
    if _cache and _cache.snapshots:
        touched = _touch_cached_snapshot(overlay_ws=overlay_ws and is_ws_active())
        if touched:
            if touched.dataReady:
                touched.waitingReason = None
            return touched
        fresh = _shallow_cache_copy(auto_trader=get_state(), waiting_reason=None)
        return fresh
    if _cache:
        stale = _shallow_cache_copy(
            auto_trader=get_state(),
            waiting_reason=_cache.waitingReason or "No fresh snapshot — serving stale cache",
        )
        return stale
    return MultiSnapshot(
        timestamp=now,
        dataReady=False,
        waitingReason="Snapshot cache empty",
        snapshots={},
        autoTrader=get_state(),
    )


async def get_multi_snapshot(
    *,
    broadcast: bool = False,
    force: bool = False,
    run_trader: Optional[bool] = None,
    background: bool = False,
) -> MultiSnapshot:
    """Cached snapshot with single-flight — UI + background monitor share one build.

    ``background=True`` only from the scheduled REST refresh task itself: that task is
    the "rebuild running" it would otherwise wait for. A real build in progress (lock
    held) still makes it serve the cache.
    """
    global _cache, _cache_time, _last_full_cycle_ms, _build_in_progress
    cache_ttl = _effective_cache_seconds()
    now = datetime.now(IST)
    trader_pass = entry_scan_due() if run_trader is None else bool(run_trader)

    if (
        not force
        and _cache
        and _cache.dataReady
        and is_ws_active()
        and chain_data_stale(_cache.snapshots)
    ):
        logger.warning(
            "Chain cache stale (%.0fs) — forcing REST rebuild",
            max_symbol_snapshot_age_seconds(_cache.snapshots),
        )
        force = True
        invalidate_snapshot_cache(force=True)

    load_busy = (
        (_build_in_progress or _build_lock.locked())
        if background
        else rebuild_load_active()
    )
    if load_busy and _cache and _cache.dataReady:
        stale = _serve_stale_cache(reason="Refresh in progress — serving last good data")
        if broadcast:
            await broadcast_snapshot(stale)
        return stale

    if rate_limit_active():
        stale = await _serve_stale_during_cooldown(broadcast=broadcast)
        if stale:
            return stale
        ws_snap = await _serve_ws_fallback_during_cooldown(broadcast=broadcast)
        if ws_snap:
            return ws_snap
        secs = int(rate_limit_cooldown_remaining())
        return MultiSnapshot(
            timestamp=now,
            dataReady=False,
            waitingReason=f"Upstox cooling down — retry in {secs}s",
            snapshots={},
            autoTrader=get_state(),
        )

    if not force and _cache and _cache_time:
        age = (now - _cache_time).total_seconds()
        if age < cache_ttl:
            snap = _cache
            if snap and broadcast:
                await broadcast_snapshot(snap)
            return snap

    t0 = time.perf_counter()
    if _build_lock.locked() and _cache and _cache.dataReady:
        stale = _serve_stale_cache(reason="Refresh in progress — serving last good data")
        if broadcast:
            await broadcast_snapshot(stale)
        return stale

    async with _build_lock:
        if _cache and _cache.dataReady and not force:
            age = (datetime.now(IST) - _cache_time).total_seconds() if _cache_time else 999
            if age < cache_ttl:
                snap = _cache
                if snap and broadcast:
                    await broadcast_snapshot(snap)
                return snap

        if rate_limit_active():
            stale = await _serve_stale_during_cooldown(broadcast=broadcast)
            if stale:
                return stale
            ws_snap = await _serve_ws_fallback_during_cooldown(broadcast=broadcast)
            if ws_snap:
                return ws_snap
            secs = int(rate_limit_cooldown_remaining())
            return MultiSnapshot(
                timestamp=now,
                dataReady=False,
                waitingReason=f"Upstox cooling down — retry in {secs}s",
                snapshots={},
                autoTrader=get_state(),
            )

        if not force and _cache and _cache_time:
            age = (datetime.now(IST) - _cache_time).total_seconds()
            if age < cache_ttl:
                snap = _cache
                if snap and broadcast:
                    await broadcast_snapshot(snap)
                return snap
        _build_in_progress = True
        settings = get_settings()
        timeout_s = float(getattr(settings, "full_rest_rebuild_timeout_seconds", 25.0) or 25.0)
        try:
            try:
                snapshot = await asyncio.wait_for(
                    _build_multi_snapshot(run_trader=trader_pass),
                    timeout=max(8.0, timeout_s),
                )
            except asyncio.TimeoutError:
                elapsed = round((time.perf_counter() - t0) * 1000, 2)
                _last_full_cycle_ms = elapsed
                logger.warning(
                    "Full REST rebuild timed out after %.1fs — keeping WS cache live",
                    timeout_s,
                )
                mark_full_rest_done()
                if _cache and _cache.dataReady:
                    stale = _serve_stale_cache(
                        reason=f"Upstox refresh timed out after {timeout_s:.0f}s — showing live cache",
                    )
                    if is_ws_active():
                        touched = _touch_cached_snapshot(overlay_ws=True)
                        if touched:
                            stale = touched
                            stale.waitingReason = None
                            _update_cache_memory(stale)
                    if broadcast:
                        await broadcast_snapshot(stale)
                    return stale
                raise UpstoxError(f"Upstox refresh timed out after {timeout_s:.0f}s")
            mark_full_rest_done()
        except Exception as e:
            err = str(e)
            if _cache and _cache.dataReady and ("cooling down" in err.lower() or "rate limit" in err.lower()):
                logger.warning("Serving stale snapshot during Upstox cooldown: %s", e)
                stale = _shallow_cache_copy(
                    auto_trader=get_state(),
                    waiting_reason=f"{err} · showing last good data",
                )
                if broadcast:
                    await broadcast_snapshot(stale)
                return stale
            if "cooling down" in err.lower() or "rate limit" in err.lower():
                ws_snap = await _serve_ws_fallback_during_cooldown(broadcast=broadcast)
                if ws_snap:
                    return ws_snap
            if _cache:
                logger.warning("Serving stale snapshot after build error: %s", e)
                stale = _shallow_cache_copy(
                    auto_trader=get_state(),
                    waiting_reason=f"Stale data — {e}",
                )
                return stale
            raise
        finally:
            _build_in_progress = False
        if not snapshot.dataReady and _cache and _cache.dataReady:
            reason = snapshot.waitingReason or "Data refresh paused"
            logger.warning("Serving stale snapshot — fresh build unavailable: %s", reason)
            stale = _shallow_cache_copy(
                auto_trader=get_state(),
                waiting_reason=f"{reason} · showing last good data",
            )
            if broadcast:
                await broadcast_snapshot(stale)
            return stale
        # Merge live WS ticks onto fresh REST chain so UI age stays low after long builds.
        if is_ws_active() and snapshot.dataReady:
            snapshot.snapshots = overlay_snapshot_live(
                snapshot.snapshots,
                max_age_seconds=settings.tick_overlay_max_age_seconds,
            )
            snapshot.timestamp = datetime.now(IST)
            snapshot.waitingReason = None
        await _store_cache_async(snapshot)
        _last_full_cycle_ms = round((time.perf_counter() - t0) * 1000, 2)
        if force and not background:
            # The background chain refresh must not push back the next entry scan.
            mark_full_scan_done()
        if broadcast:
            await broadcast_snapshot(snapshot)
        return snapshot


@router.get("/snapshots")
async def get_snapshots():
    return await get_multi_snapshot()


@router.get("/snapshots/cached")
async def get_snapshots_cached():
    """Return pre-serialized cache instantly — zero overlay/serialize on read path."""
    if _cache_json:
        await _sync_cache_json_meta_async()
        return Response(content=_cache_json, media_type="application/json")
    if rebuild_load_active() and _cache and _cache.snapshots:
        stale = _serve_stale_cache(reason="Refresh in progress — serving last good data")
        raw = await asyncio.to_thread(_serialize_snapshot, stale)
        return Response(content=raw, media_type="application/json")
    fast = await get_multi_snapshot_fast(overlay_ws=False)
    if fast.snapshots:
        await _store_cache_async(fast)
        return Response(content=_cache_json or b"{}", media_type="application/json")
    if rebuild_load_active():
        return Response(content=b"{}", media_type="application/json")
    return await get_multi_snapshot()


@router.get("/latency")
async def get_market_latency():
    return latency_stats()


@router.get("/stream")
async def market_stream():
    """Server-Sent Events — push snapshots ~0.5s when WebSocket feed is active."""
    settings = get_settings()

    async def event_generator():
        queue: asyncio.Queue = asyncio.Queue(maxsize=4)
        _sse_queues.add(queue)
        try:
            # Instant first frame — EventSource times out if full rebuild blocks the handshake
            if _cache_json:
                meta = await _sync_cache_json_meta_async(force=True) or _cache_json
                yield f"data: {meta.decode()}\n\n"
            else:
                fast = await get_multi_snapshot_fast(overlay_ws=is_ws_active())
                yield f"data: {orjson.dumps(fast.model_dump(mode='json')).decode()}\n\n"

            while True:
                try:
                    data: dict[str, Any] = await asyncio.wait_for(
                        queue.get(),
                        timeout=settings.sse_heartbeat_seconds,
                    )
                    yield f"data: {orjson.dumps(data).decode()}\n\n"
                except asyncio.TimeoutError:
                    if _cache_json:
                        meta = await _sync_cache_json_meta_async() or _cache_json
                        yield f"data: {meta.decode()}\n\n"
                    else:
                        fast = await get_multi_snapshot_fast(overlay_ws=False)
                        yield f"data: {orjson.dumps(fast.model_dump(mode='json')).decode()}\n\n"
        except asyncio.CancelledError:
            raise
        finally:
            _sse_queues.discard(queue)

    if not settings.sse_enabled:
        return await get_snapshots()

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.get("/news")
async def get_market_news():
    """Market news for the dashboard — Finnhub feed cached every NEWS_CACHE_SECONDS (default 5 min)."""
    news = await _fetch_news_cached()
    return _news_payload(news)


@router.get("/premarket/{symbol}")
async def get_premarket_analysis(symbol: str):
    """Dedicated pre-open gap/volume analysis (9:00–9:15 IST and early open)."""
    if not await has_upstox_token():
        return {"dataAvailable": False, "error": "Upstox not authenticated", "symbol": symbol.upper()}
    from app.engines.premarket_engine import build_premarket_analysis

    client = UpstoxClient()
    news = await fetch_market_news()
    news_sentiment = aggregate_news_intelligence(news).get("bias", "NEUTRAL")
    try:
        analysis = await build_premarket_analysis(symbol.upper(), client, news_sentiment)
        return {"dataAvailable": True, "symbol": symbol.upper(), "premarket": analysis.model_dump(mode="json")}
    except Exception as e:
        logger.warning("Premarket API error for %s: %s", symbol, e)
        return {"dataAvailable": False, "error": str(e), "symbol": symbol.upper()}


@router.get("/constituents/{symbol}")
async def get_constituent_heatmap(symbol: str):
    """NIFTY/SENSEX/BANKNIFTY constituent heatmap with breadth analysis."""
    if not await has_upstox_token():
        return {
            "dataAvailable": False,
            "error": "Upstox not authenticated",
            "symbol": symbol.upper(),
        }
    from app.engines.constituent_engine import build_constituent_heatmap

    client = UpstoxClient()
    hm = await build_constituent_heatmap(symbol.upper(), client, force_refresh=False)
    return hm.model_dump(mode="json")
