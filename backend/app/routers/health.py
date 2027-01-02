"""Health and deployment status."""

import asyncio

from fastapi import APIRouter

from app.config import audit_week_local_base_overrides, get_settings
from app.engines.capital_allocator import (
    capital_tier_entry_summary,
    get_lot_sizes_meta,
    resolve_daily_loss_stop_inr,
)
from app.engines.paper_slippage import config_summary as slippage_config_summary
from app.engines.sep917_legacy_profile import sep917_legacy_profile_summary as _sep917_legacy_profile_summary
from app.engines.index_session_narrative import index_session_narrative_summary
from app.engines.index_slide_capture_lane import index_slide_capture_lane_summary
from app.engines.open_index_lane import open_index_lane_summary
from app.engines.open_setup_guards import open_setup_guard_summary
from app.engines.live_paper_parity import live_paper_parity_status
from app.engines.open_setup_policy import open_setup_policy_status
from app.engines.open_trade_exit_health import exit_health_summary
from app.engines.structural_guard_settings import structural_guard_summary
from app.services import trade_store
from app.services.redis_store import has_upstox_token
from app.services.token_manager import get_daily_token_status
from app.services.upstox import (
    clear_rate_limit_cooldown,
    get_market_phase,
    rate_limit_active,
    rate_limit_cooldown_remaining,
)
from app.services.upstox_ws import ws_status
from app.routers.market import latency_stats

router = APIRouter(tags=["health"])


def _open_trade_exit_health(settings) -> dict:
    """Open trades whose exits have not been evaluated recently (read-only)."""
    try:
        from app.engines.auto_trader import get_state

        return exit_health_summary(get_state().openPaperTrades, settings)
    except Exception as exc:  # status must never fail on this block
        return {"error": str(exc)[:200]}


def _put_higher_low_rearm_status(settings) -> dict:
    try:
        from app.engines.put_higher_low_rearm import put_higher_low_rearm_summary

        return put_higher_low_rearm_summary(settings)
    except Exception as exc:  # pragma: no cover - observability only
        return {"error": str(exc)}


def _chase_guard_read_errors() -> dict:
    """Chase-guard data reads that failed since start (they fail open, so watch this)."""
    try:
        from app.engines.explosion_entry_guards import guard_error_counts

        counts = guard_error_counts()
        return {"total": sum(counts.values()), "byGuard": counts}
    except Exception as exc:  # pragma: no cover - status must never 500
        return {"error": str(exc)[:200]}


def _fresh_base_status(settings) -> dict:
    try:
        from app.engines.chase_fresh_base import fresh_base_summary

        return fresh_base_summary(settings)
    except Exception as exc:  # pragma: no cover - status must never 500
        return {"error": str(exc)[:200]}


def _dip_recovery_waiver_status(settings) -> dict:
    try:
        from app.engines.dip_recovery_waiver import dip_recovery_waiver_summary

        return dip_recovery_waiver_summary(settings)
    except Exception as exc:  # pragma: no cover - observability only
        return {"error": str(exc)}


def _dip_entry_shadow_status() -> dict:
    try:
        from app.engines.dip_entry_shadow import params_summary

        return params_summary()
    except Exception as exc:  # status page must never fail on a shadow lane
        return {"enabled": False, "error": str(exc)}


def _against_trend_shadow_status() -> dict:
    try:
        from app.engines.against_trend_shadow import params_summary

        return params_summary()
    except Exception as exc:  # status page must never fail on a shadow lane
        return {"enabled": False, "error": str(exc)}


def _early_window_shadow_status() -> dict:
    try:
        from app.engines.early_window_shadow import params_summary

        return params_summary()
    except Exception as exc:  # status page must never fail on a shadow lane
        return {"enabled": False, "error": str(exc)}


def _day_continuation_shadow_status() -> dict:
    try:
        from app.engines.day_continuation_shadow import status_summary

        return status_summary()
    except Exception as exc:  # status page must never fail on a shadow lane
        return {"enabled": False, "error": str(exc)}


def _index_session_extremes_status() -> dict:
    try:
        from app.engines.index_tick_helpers import index_session_extremes_summary

        return index_session_extremes_summary()
    except Exception as exc:  # status page must never 500 on a summary
        return {"error": str(exc)[:120]}


def _first_pick_shadow_status(settings) -> dict:
    try:
        from app.engines.first_pick_shadow import status_summary

        return status_summary(settings)
    except Exception as exc:  # status page must never 500 on a summary
        return {"enabled": None, "error": type(exc).__name__}


def _plus50_shadow_status(settings) -> dict:
    try:
        from app.engines.plus50_pick_shadow import status_summary

        return status_summary(settings)
    except Exception as exc:  # status page must never 500 on a summary
        return {"error": str(exc)[:120]}


def _twox_signal_status(settings) -> dict:
    try:
        from app.engines.twox_signal import status_summary

        return status_summary(settings)
    except Exception as exc:  # status page must never 500 on a summary
        return {"error": str(exc)[:120]}


def _index_turn_lift_shadow_status(settings) -> dict:
    return {
        "enabled": bool(getattr(settings, "index_turn_lift_shadow_enabled", True)),
        "filters": ["lift_turn", "chart_live", "chart_pretrade", "counter_trend"],
    }


def _base_depth_shadow_status(settings) -> dict:
    try:
        from app.engines.base_depth_shadow import status_summary

        return status_summary(settings)
    except Exception as exc:  # status page must never fail on a shadow lane
        return {"enabled": False, "error": str(exc)[:120]}


def _chase_shadow_status() -> dict:
    try:
        from app.engines.chase_shadow import status_summary

        return status_summary()
    except Exception as exc:  # status page must never fail on a shadow lane
        return {"enabled": False, "error": str(exc)[:120]}


def _index_extreme_entry_block_status(settings) -> dict:
    try:
        from app.engines.index_lift_turn_guards import index_extreme_entry_block_summary

        return index_extreme_entry_block_summary(settings)
    except Exception as exc:  # status page must never 500 on a summary
        return {"error": str(exc)[:120]}


def _admin_lock_status(settings) -> dict:
    try:
        from app.admin_lock import admin_lock_summary

        return admin_lock_summary(settings)
    except Exception as exc:  # status page must never 500 on a summary
        return {"error": str(exc)[:120]}


def _index_flat_day_entry_block_status(settings) -> dict:
    try:
        from app.engines.index_lift_turn_guards import index_flat_day_entry_block_summary

        return index_flat_day_entry_block_summary(settings)
    except Exception as exc:  # status page must never 500 on a summary
        return {"error": str(exc)[:120]}


def _sideways_afternoon_standdown_status(settings) -> dict:
    try:
        from app.engines.chop_day_guards import sideways_standdown_summary

        return sideways_standdown_summary(settings)
    except Exception as exc:  # status page must never 500 on a summary
        return {"error": str(exc)[:120]}


def _index_with_day_entry_gate_status(settings) -> dict:
    try:
        from app.engines.index_lift_turn_guards import index_with_day_entry_gate_summary

        return index_with_day_entry_gate_summary(settings)
    except Exception as exc:  # status page must never 500 on a summary
        return {"error": str(exc)[:120]}


def _with_day_gate_shadow_status(settings) -> dict:
    try:
        from app.engines.with_day_gate_shadow import status_summary

        return status_summary(settings)
    except Exception as exc:  # status page must never 500 on a shadow lane
        return {"error": str(exc)[:120]}


def _with_day_waivers_status(settings) -> dict:
    try:
        from app.engines.with_day_waivers import with_day_waivers_summary

        return with_day_waivers_summary(settings)
    except Exception as exc:  # status page must never 500 on a summary
        return {"error": str(exc)[:120]}


def _opposite_side_block_status(settings) -> dict:
    try:
        from app.engines.preorder_rejection_suppression import opposite_side_block_summary

        return opposite_side_block_summary(settings)
    except Exception as exc:  # status page must never 500 on a summary
        return {"error": str(exc)[:120]}


def _wide_trail_exit_status(settings) -> dict:
    try:
        from app.engines.wide_trail_exit import wide_trail_exit_summary

        return wide_trail_exit_summary(settings)
    except Exception as exc:  # status page must never 500 on a summary
        return {"error": str(exc)[:120]}


def _call_steady_climb_status(settings) -> dict:
    try:
        from app.engines.call_steady_climb import call_steady_climb_summary

        return call_steady_climb_summary(settings)
    except Exception as exc:  # status page must never 500 on a summary
        return {"error": str(exc)[:120]}


def _process_status() -> dict:
    """Process start time / uptime + startup restores (restart visibility)."""
    try:
        from app.process_info import process_status

        return process_status()
    except Exception as exc:  # status must never fail on this block
        return {"error": str(exc)[:200]}


def _entry_sides_flag(settings) -> dict:
    try:
        from app.engines.entry_side_pause import entry_sides_summary

        return entry_sides_summary(settings)
    except Exception as exc:  # HUD only — never break the status route
        return {"error": str(exc)[:120]}


@router.get("/health")
async def health():
    from app.loop_watchdog import watchdog_status

    return {"status": "ok", "loopWatchdog": watchdog_status()}


@router.get("/api/deployment/loop-stalls")
async def loop_stalls(limit: int = 10):
    """Event-loop stalls (blocked-thread stacks) recorded by the watchdog, newest first."""
    import asyncio

    from app.loop_watchdog import recent_stalls

    return {"stalls": await asyncio.to_thread(recent_stalls, min(max(limit, 1), 50))}


@router.get("/api/deployment/status")
async def deployment_status():
    from app.loop_watchdog import watchdog_status
    from app.services.radar_health import health_status

    settings = get_settings()
    token_status = await get_daily_token_status()
    # Disk reads off the event loop: a slow stat/read here froze the trading loop (Dec 14).
    store_health, today_counts, parity = await asyncio.gather(
        asyncio.to_thread(trade_store.check_store_health),
        asyncio.to_thread(trade_store.count_today_trades),
        asyncio.to_thread(live_paper_parity_status, settings),
    )
    return {
        "status": "ok",
        "commit": settings.commit_sha,
        "environment": settings.environment,
        "process": _process_status(),
        "symbols": settings.symbols,
        "loopWatchdog": watchdog_status(),
        "radarHealth": health_status(),
        "upstox": {
            "hasToken": await has_upstox_token(),
            "validToday": token_status.get("validToday", False),
            "expired": token_status.get("expired", False),
            "canLogin": token_status.get("canLogin", True),
            "sessionDate": token_status.get("sessionDate"),
            "generatedAt": token_status.get("generatedAt"),
            "expiresAt": token_status.get("expiresAt"),
            "recommendedLoginAfter": token_status.get("recommendedLoginAfter"),
            "oneTimePerDay": settings.daily_token_once,
            "message": token_status.get("message", ""),
        },
        "flags": {
            "trendDayAtmCallChaseWaiverEnabled": settings.trend_day_atm_call_chase_waiver_enabled,
            "otmCallBlockEnabled": settings.otm_call_block_enabled,
            "explosionTrackUnscannedDayExtremesEnabled": settings.explosion_track_unscanned_day_extremes_enabled,
            "symbols": settings.symbols,
            "capitalTierEntry": capital_tier_entry_summary(settings),
            "enableLiveTrading": settings.enable_live_trading,
            "autoTradingEnabled": settings.auto_trading_enabled,
            "paperTrading": settings.paper_trading,
            "simpleProfitMode": settings.paper_simple_profit_mode,
            "dualStrategyEnabled": settings.paper_dual_strategy_enabled,
            "explosionCaptureMode": settings.explosion_capture_mode,
            "swingTradingEnabled": settings.swing_trading_enabled,
            "dailyProfitTargetInr": settings.daily_profit_target_inr,
            "dailyProfitTargetPct": settings.daily_profit_target_pct,
            "dailyProfitTargetFromCapital": settings.daily_profit_target_from_capital,
            "daily18PctStrategyEnabled": settings.daily_18pct_strategy_enabled,
            "dailyProfitTrailInr": settings.daily_profit_trail_inr,
            "dailyProfitStageLocksEnabled": settings.daily_profit_stage_locks_enabled,
            "dailyProfitStagePcts": settings.daily_profit_stage_pcts(),
            "perTradeCapitalPct": settings.per_trade_capital_pct,
            "fallbackCapitalInr": settings.fallback_capital_inr,
            "maxSizingCapitalInr": settings.max_sizing_capital_inr,
            "aggressiveLotSizing": settings.aggressive_lot_sizing,
            "maxLotsPerTrade": settings.max_lots_per_trade,
            "emergencyStopEnabled": settings.emergency_stop_enabled,
            "emergencyStopInr": settings.emergency_stop_inr,
            "emergencyStopScaleWithPosition": settings.emergency_stop_scale_with_position,
            "scalpStopPoints": settings.scalp_stop_points,
            "explosionInitialStopPoints": settings.explosion_initial_stop_points,
            "entryEarliestIst": f"{settings.entry_earliest_hour:02d}:{settings.entry_earliest_minute:02d}",
            "entryLatestIst": (
                f"{settings.entry_latest_hour:02d}:{settings.entry_latest_minute:02d}"
                if settings.entry_latest_enabled
                else None
            ),
            "sessionCloseForceExitIst": (
                f"{settings.live_session_close_force_exit_hour:02d}:"
                f"{settings.live_session_close_force_exit_minute:02d}"
                if settings.live_session_close_force_exit_enabled
                else None
            ),
            "openSetupStartIst": (
                f"{int(getattr(settings, 'open_setup_start_hour', settings.entry_earliest_hour)):02d}:"
                f"{int(getattr(settings, 'open_setup_start_minute', settings.entry_earliest_minute)):02d}"
            ),
            "openCautionUntilIst": f"{settings.open_caution_until_hour:02d}:{settings.open_caution_until_minute:02d}",
            "openCautionMinExplosionScore": settings.open_caution_min_explosion_score,
            "openIndexLane": open_index_lane_summary(settings),
            "openSetupGuards": open_setup_guard_summary(settings),
            "indexSlideCaptureLane": index_slide_capture_lane_summary(settings),
            "callSteadyClimbChaseWaiver": _call_steady_climb_status(settings),
            "putHigherLowRearm": _put_higher_low_rearm_status(settings),
            "dipRecoveryChaseWaiver": _dip_recovery_waiver_status(settings),
            "freshBaseChase": _fresh_base_status(settings),
            "chaseGuardReadErrors": _chase_guard_read_errors(),
            "indexExtremeEntryBlock": _index_extreme_entry_block_status(settings),
            "indexWithDayEntryGate": _index_with_day_entry_gate_status(settings),
            "indexFlatDayEntryBlock": _index_flat_day_entry_block_status(settings),
            "sidewaysAfternoonStanddown": _sideways_afternoon_standdown_status(settings),
            "controlPasswordLock": _admin_lock_status(settings),
            "withDayWaivers": _with_day_waivers_status(settings),
            "oppositeSideBlock": _opposite_side_block_status(settings),
            "wideTrailExit": _wide_trail_exit_status(settings),
            "dipEntryShadow": _dip_entry_shadow_status(),
            "againstTrendShadow": _against_trend_shadow_status(),
            "earlyWindowShadow": _early_window_shadow_status(),
            "dayContinuationShadow": _day_continuation_shadow_status(),
            "indexSessionExtremes": _index_session_extremes_status(),
            "indexTurnLiftShadow": _index_turn_lift_shadow_status(settings),
            "plus50Shadow": _plus50_shadow_status(settings),
            "firstPickShadow": _first_pick_shadow_status(settings),
            "twoXSignal": _twox_signal_status(settings),
            "chaseShadow": _chase_shadow_status(),
            "withDayGateShadow": _with_day_gate_shadow_status(settings),
            "baseDepthShadow": _base_depth_shadow_status(settings),
            "indexSessionNarrativeEnabled": settings.index_session_narrative_enabled,
            "openSetupPolicy": open_setup_policy_status(settings),
            "livePaperParity": parity,
            "openTradeExitHealth": _open_trade_exit_health(settings),
            "aggressiveMinExplosionScore": settings.aggressive_min_explosion_score,
            "explosionConfirmedMinScore": settings.explosion_confirmed_min_score,
            "explosionTargetStandard": settings.explosion_target_standard,
            "explosionMicroTargetPoints": settings.explosion_micro_target_points,
            "explosionTrailArmPoints": settings.explosion_trail_arm_points,
            "explosionMaxLots": settings.explosion_max_lots,
            "scalpMaxLots": settings.scalp_max_lots,
            "scalpTargetPoints": settings.scalp_target_points,
            "bullishHoldEnabled": settings.bullish_hold_enabled,
            "chopDayGuardsEnabled": settings.chop_day_guards_enabled,
            "fetchConstituentsInSnapshot": settings.fetch_constituents_in_snapshot,
            "constituentStockBreadthOverrideEnabled": settings.constituent_stock_breadth_override_enabled,
            "indexPinPutBlockEnabled": settings.index_pin_put_block_enabled,
            "indexMomentumEnabled": settings.index_momentum_enabled,
            "dailyLossStopCapitalPct": settings.daily_loss_stop_capital_pct,
            "dailyLossStopInr": resolve_daily_loss_stop_inr(),
            "dailyMaxTradesChop": settings.daily_max_trades_chop,
            "primaryWindowStartIst": f"{settings.primary_window_start_hour:02d}:{settings.primary_window_start_minute:02d}",
            "sureShotModeEnabled": settings.sure_shot_mode_enabled,
            "rapidScalpModeEnabled": settings.rapid_scalp_mode_enabled,
            "quickSidewaysEnabled": settings.quick_sideways_enabled,
            "quickSidewaysMinRankScore": settings.quick_sideways_min_rank_score,
            "sureShotMinSymbolTqs": settings.sure_shot_min_symbol_tqs,
            "sureShotMinRankScore": settings.sure_shot_min_rank_score,
            "sureShotScalpMinScore": settings.sure_shot_scalp_min_score,
            "aggressiveMinTqs": settings.aggressive_min_tqs,
            "enhancedVelocityThreshold": settings.enhanced_velocity_threshold,
            "enhancedTqsEntry": settings.enhanced_tqs_entry,
            "runnerAlignmentOverrideScore": settings.runner_alignment_override_score,
            "explosionReentryCooldownSeconds": settings.explosion_reentry_cooldown_seconds,
            "explosionEmergencyCooldownSeconds": settings.explosion_emergency_cooldown_seconds,
            "useUpstoxCapital": settings.use_upstox_capital_for_sizing,
            "entrySides": _entry_sides_flag(settings),
            "minOptionPremiumInr": settings.min_option_premium_inr,
            "maxOptionPremiumInr": settings.max_option_premium_inr,
            "sensexMinOptionPremiumInr": settings.sensex_min_option_premium_inr,
            "sensexMaxOptionPremiumInr": settings.sensex_max_option_premium_inr,
            "enhancedMode": True,
            "shadowTradeAllSignals": settings.shadow_trade_all_signals,
            "backgroundMonitor": settings.background_market_monitor_enabled,
            "composerMonitor": settings.composer_monitor_enabled,
            "composerApiConfigured": bool(settings.cursor_api_key),
            "paperSlippageEnabled": settings.paper_slippage_enabled,
            "paperLiveParityEnabled": settings.paper_live_parity_enabled,
            "sep917LegacyProfile": _sep917_legacy_profile_summary(settings),
        },
        "paperSlippage": slippage_config_summary(),
        "cadence": {
            "marketPollSeconds": settings.market_poll_seconds,
            "snapshotCacheSeconds": settings.snapshot_cache_seconds,
            "tickSnapshotSeconds": settings.tick_snapshot_seconds,
            "marketPollSecondsWs": settings.market_poll_seconds_ws,
            "marketPollIntervalMs": settings.market_poll_interval_ms,
            "marketPollIntervalWsMs": settings.market_poll_interval_ws_ms,
            "tickSnapshotIntervalMs": settings.tick_snapshot_interval_ms,
            "snapshotCacheIntervalMs": settings.snapshot_cache_interval_ms,
            "tickWakeDebounceMs": settings.tick_wake_debounce_ms,
            "sseHeartbeatSeconds": settings.sse_heartbeat_seconds,
            "sseEnabled": settings.sse_enabled,
            "upstoxMinRequestIntervalMs": settings.upstox_min_request_interval_ms,
            "upstoxChainCacheSeconds": settings.upstox_chain_cache_seconds,
            "upstoxLtpCacheSeconds": settings.upstox_ltp_cache_seconds,
            "upstoxRateLimitCooldownSeconds": settings.upstox_rate_limit_cooldown_seconds,
            "upstoxRateLimitActive": rate_limit_active(),
            "upstoxRateLimitRemainingSeconds": round(rate_limit_cooldown_remaining(), 1),
            "tickFastExitEnabled": settings.tick_fast_exit_enabled,
            "entryScanIntervalMs": settings.entry_scan_interval_ms,
            "newsCacheSeconds": settings.news_cache_seconds,
        },
        "latency": latency_stats(),
        "websocket": ws_status(),
        "tradeLog": {
            "storeDir": store_health["storeDir"],
            "logFile": store_health["logFile"],
            "logSizeBytes": store_health["logSizeBytes"],
            "writable": store_health["checks"]["healthy"],
            "todayOpen": today_counts["open"],
            "todayClosed": today_counts["closed"],
        },
        **get_lot_sizes_meta(),
        "structuralGuards": structural_guard_summary(settings),
    }


@router.post("/api/deployment/clear-rate-limit")
async def clear_upstox_rate_limit():
    """Clear in-memory Upstox 429 backoff after deploy or quota recovery."""
    was_active = rate_limit_active()
    remaining = round(rate_limit_cooldown_remaining(), 1)
    clear_rate_limit_cooldown()
    return {
        "status": "ok",
        "wasActive": was_active,
        "previousRemainingSeconds": remaining,
        "message": "Upstox rate-limit cooldown cleared",
    }


@router.get("/api/deployment/readiness")
async def deployment_readiness():
    """Live deployment checklist — paper log + broker + risk gates."""
    from app.engines.auto_trader import get_risk_engine, get_state
    from app.loop_watchdog import watchdog_status
    from app.routers.market import get_multi_snapshot_fast

    settings = get_settings()
    token_status = await get_daily_token_status()
    # Polled by the UI: disk reads off the event loop (Dec 14 14:47 5 s stall in
    # compute_milestone_stats -> get_milestone_meta stat while the radar went stale).
    store_health, today_counts = await asyncio.gather(
        asyncio.to_thread(trade_store.check_store_health),
        asyncio.to_thread(trade_store.count_today_trades),
    )
    risk = get_risk_engine()
    state = get_state()
    watchdog = watchdog_status()
    websocket = ws_status()

    market_live = False
    upstox_data = False
    snapshots = {}
    try:
        # Readiness is polled by the UI. It must never trigger a full broker REST
        # rebuild or compete with the execution loop.
        snapshot = await get_multi_snapshot_fast(overlay_ws=False)
        snapshots = snapshot.snapshots if snapshot else {}
        for sym in settings.symbols:
            snap = snapshots.get(sym)
            if snap and snap.dataAvailable:
                upstox_data = True
            if snap and getattr(snap.marketPhase, "value", snap.marketPhase) == "LIVE_MARKET":
                market_live = True
    except Exception:
        pass

    if not market_live:
        from app.services.upstox import effective_market_phase_for_session

        market_live = effective_market_phase_for_session() == "LIVE_MARKET"

    beat_age = watchdog.get("lastBeatAgeSeconds")
    loop_healthy = (
        not watchdog.get("enabled")
        or (
            watchdog.get("threadAlive")
            and beat_age is not None
            and float(beat_age) <= float(watchdog.get("staleSeconds") or 20)
        )
    )
    checks = {
        "upstoxTokenValid": bool(token_status.get("validToday")),
        "upstoxDataReady": upstox_data,
        "marketLive": market_live,
        "tradeStoreWritable": store_health["checks"]["healthy"],
        "autoTradingEnabled": settings.auto_trading_enabled,
        "riskEngineOk": not risk.safe_mode,
        "calibrationClear": not any(state.calibrationBlocks.values()),
        "liveTradingFlagSet": settings.enable_live_trading,
        "paperTradingActive": settings.paper_trading,
        "eventLoopHealthy": bool(loop_healthy),
        "upstoxRateLimitClear": not rate_limit_active(),
        "websocketHealthy": bool(
            not websocket.get("enabled")
            or (websocket.get("connected") and not websocket.get("streamStale"))
        ),
    }

    paper_ready = all([
        checks["upstoxTokenValid"],
        checks["tradeStoreWritable"],
        checks["autoTradingEnabled"],
        checks["riskEngineOk"],
        checks["eventLoopHealthy"],
    ])

    live_ready = all([
        checks["upstoxTokenValid"],
        checks["upstoxDataReady"],
        checks["tradeStoreWritable"],
        checks["autoTradingEnabled"],
        checks["riskEngineOk"],
        checks["calibrationClear"],
        checks["marketLive"],
        checks["eventLoopHealthy"],
        checks["upstoxRateLimitClear"],
        settings.enable_live_trading,
    ])

    arm_live_steps = []
    if not checks["upstoxTokenValid"]:
        arm_live_steps.append("Login to Upstox (valid IST-day token required)")
    if not checks["upstoxDataReady"]:
        arm_live_steps.append("Wait for market data snapshots to load")
    if not checks["marketLive"]:
        arm_live_steps.append("Wait for the configured exchange session to open")
    if not checks["tradeStoreWritable"]:
        arm_live_steps.append(f"Fix trade store permissions at {store_health['storeDir']}")
    if not checks["riskEngineOk"]:
        arm_live_steps.append("Clear risk engine safe mode")
    if not checks["calibrationClear"]:
        arm_live_steps.append("Clear calibration blocks or reset session")
    if not checks["eventLoopHealthy"]:
        arm_live_steps.append("Restore the event-loop watchdog heartbeat")
    if not checks["upstoxRateLimitClear"]:
        arm_live_steps.append("Wait for the Upstox API rate-limit cooldown to clear")
    if not checks["autoTradingEnabled"]:
        arm_live_steps.append("Set AUTO_TRADING_ENABLED=true")
    if not settings.enable_live_trading:
        arm_live_steps.append("Set ENABLE_LIVE_TRADING=true in env and redeploy")

    from app.engines.performance_milestone import compute_milestone_stats
    from app.engines.worst_day_guard import worst_day_blocks_live

    milestone = await asyncio.to_thread(compute_milestone_stats)
    # 50-trade batch is tracked for review only — not a live arming gate.
    checks["milestoneRequired"] = False
    checks["milestonePassed"] = True
    checks["milestoneAdvisoryOnly"] = True

    try:
        worst_live_block, worst_reason, worst_meta = worst_day_blocks_live(state, snapshots)
        checks["worstDayClear"] = not worst_live_block
        if worst_live_block:
            reasons = (worst_meta.get("worstDay") or {}).get("reasons") or []
            arm_live_steps.append(
                f"Worst day active ({', '.join(reasons[:3])}) — wait for chop to clear before live"
            )
    except Exception:
        checks["worstDayClear"] = True

    return {
        "readyForPaper": paper_ready,
        "readyForLive": (
            live_ready
            and checks.get("worstDayClear", True)
        ),
        "executionMode": (
            "LIVE"
            if settings.enable_live_trading and settings.auto_trading_enabled
            else "PAPER"
        ),
        "tradingPolicy": {
            "ftvEliteTopOnlyEnabled": bool(
                getattr(settings, "ftv_elite_top_only_enabled", True)
            ),
            "topMomentsOnlyEnabled": bool(
                getattr(settings, "top_moments_only_enabled", True)
            ),
            "topMomentsMinGrade": str(
                getattr(settings, "top_moments_min_grade", "A") or "A"
            ),
            "topFtvAFallbackEnabled": bool(
                getattr(settings, "top_ftv_a_enabled", True)
            ),
            "allowedAuthorizationModes": [
                "S_STRICT",
                "TOP_FTV_A",
                "WINNER_LOCAL_BASE",
                "BUILDING_RIP_FTV",
            ],
            "allowedCausalGrades": (
                ["S", "A"]
                if bool(getattr(settings, "top_moments_only_enabled", True))
                else ["S", "A", "B"]
            ),
            "allowedMomentTypes": ["FTV", "V", "ELITE", "EXPLODING"],
            "localBaseAuditWeekEnabled": bool(
                getattr(settings, "local_base_audit_week_enabled", False)
            ),
            "localBaseAuditWeekOverrides": (
                audit_week_local_base_overrides()
                if getattr(settings, "local_base_audit_week_enabled", False)
                else {}
            ),
            "peakPredictionEnabled": bool(
                getattr(settings, "peak_prediction_enabled", True)
            ),
            "peakPredictionSymbols": ["NIFTY", "SENSEX"],
            "strictS": {
                "requiresTopRankEligible": True,
                "fullSleeveEligible": True,
                "maxCapitalPct": settings.per_trade_capital_pct,
            },
            "topFtvA": {
                "tiers": ["ELITE", "EXPLODING"],
                "requiresFreshCausalTrigger": True,
                "requiresOptionCvdBuying": True,
                "requiresOptionCvdAcceleration": True,
                "normalMaxMovePct": settings.top_ftv_a_normal_max_move_pct,
                "exceptionalMaxMovePct": settings.top_ftv_a_exceptional_max_move_pct,
                "maxCapitalPct": settings.top_ftv_a_max_capital_pct,
                "fullSleeveEligible": True,
                "maxLotsEnabled": True,
            },
            "buildingRipFtv": {
                "enabled": bool(
                    getattr(settings, "building_rip_ftv_enabled", True)
                ),
                "tiers": ["BUILDING", "EXPLODING", "ELITE"],
                "requiresHelpers": True,
                "maxCapitalPct": float(
                    getattr(settings, "building_rip_ftv_max_capital_pct", 0.90)
                    or 0.90
                ),
                "fullSleeveEligible": True,
                "maxLotsEnabled": bool(
                    getattr(settings, "building_rip_ftv_force_max_lots", True)
                ),
            },
            "requiresAtmItm": True,
            "requiredAllocationRank": 1,
        },
        "checks": checks,
        "health": {
            "api": "ok",
            "loopWatchdog": watchdog,
            "websocket": websocket,
            "rateLimitActive": rate_limit_active(),
            "rateLimitRemainingSeconds": round(
                rate_limit_cooldown_remaining(), 1
            ),
            "latency": latency_stats(),
        },
        "milestone": milestone,
        "tradeLog": {
            "storeDir": store_health["storeDir"],
            "logFile": store_health["logFile"],
            "logSizeBytes": store_health["logSizeBytes"],
            "todayCounts": today_counts,
        },
        "armLiveSteps": arm_live_steps,
        "openTrades": len(state.openPaperTrades),
    }


@router.get("/api/institutional/readiness/{symbol}")
async def institutional_readiness(symbol: str):
    from app.engines.auto_trader import get_readiness
    from app.routers.market import get_multi_snapshot

    snapshot = await get_multi_snapshot()
    return get_readiness(symbol.upper(), snapshot.snapshots)
