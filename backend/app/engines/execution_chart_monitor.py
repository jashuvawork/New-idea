"""Fresh Upstox chart fetch + pro MTF analysis immediately before trade execution."""

from __future__ import annotations

import logging
from datetime import datetime
from types import SimpleNamespace
from typing import Any, Mapping, Optional
from zoneinfo import ZoneInfo

from app.config import get_settings
from app.engines.mtf_chart_analysis import fetch_mtf_charts, mtf_summary, validate_mtf_scalp
from app.engines.realtime_engine import _build_profile
from app.engines.index_chart_candles import fetch_index_chart_candles
from app.engines.spot_direction import (
    analyze_premium_chart,
    build_spot_chart,
    chart_blocks_side,
    chart_summary_dict,
    index_trough_momentum_turn,
    live_direction_blocks_side,
    premium_blocks_entry,
    pro_index_quote_context,
    reconcile_spot_chart_with_mtf,
    side_aligned_with_chart,
)
from app.models.schemas import PremiumChart, Side, SpotChart, SymbolSnapshot
from app.engines.index_lift_turn_guards import index_turn_exec_premium_fade_waiver_active
from app.services.upstox import INDEX_KEYS, UpstoxClient

logger = logging.getLogger(__name__)
IST = ZoneInfo("Asia/Kolkata")


def _premium_chart_dict(premium: Optional[PremiumChart]) -> dict[str, Any]:
    if not premium:
        return {}
    return {
        "direction": premium.direction,
        "lastPremium": premium.lastPremium,
        "momentum3Pct": premium.momentum3Pct,
        "momentum5Pct": premium.momentum5Pct,
        "volumeSurge": premium.volumeSurge,
        "vwap": premium.vwap,
        "aboveVwap": premium.aboveVwap,
    }


def _snapshot_chart_delta(snap_chart: SpotChart, live_chart: SpotChart) -> dict[str, Any]:
    return {
        "directionChanged": snap_chart.direction != live_chart.direction,
        "snapshotDirection": snap_chart.direction,
        "liveDirection": live_chart.direction,
        "momentum5Delta": round(live_chart.momentum5Pct - snap_chart.momentum5Pct, 3),
    }


async def fetch_live_trade_charts(
    client: UpstoxClient,
    symbol: str,
    side: Side,
    strike: float,
    snap: SymbolSnapshot,
    *,
    instrument_key: Optional[str] = None,
) -> dict[str, Any]:
    """
    Pull fresh index + option premium charts from Upstox for the exact trade leg.
    Includes multi-timeframe (1m/5m/15m/1h/4h) pre-test analysis.
    """
    settings = get_settings()
    from app.services.upstox import rate_limit_active

    force = settings.execution_chart_force_upstox_refresh and not rate_limit_active()
    count = settings.execution_chart_candle_count
    sym = symbol.upper()

    quote = await client.get_index_quote(sym, force_refresh=force)
    spot = float(quote.get("last_price") or snap.spot or 0)
    try:
        from app.services.tick_store import is_ws_active, overlay_index_ltp

        if is_ws_active():
            spot = overlay_index_ltp(sym, spot, max_age_seconds=3.0)
    except Exception:
        pass

    index_key = INDEX_KEYS.get(sym)
    candles_5m, index_candles = await fetch_index_chart_candles(client, sym, force_refresh=force)
    if not index_candles:
        index_candles = await client.get_candles(sym, count=count, force_refresh=force)
    profile = _build_profile(index_candles, spot)
    index_chart = build_spot_chart(candles_5m, spot, profile, indicator_candles_1m=index_candles)
    breadth_bias = snap.breadth.bias if snap.breadth else "NEUTRAL"
    from_open_pct = float(getattr(snap, "dayFromOpenPct", 0) or 0)
    if snap.chartAnalysis:
        index_chart = reconcile_spot_chart_with_mtf(
            index_chart,
            snap.chartAnalysis,
            breadth_bias=breadth_bias,
            from_open_pct=from_open_pct,
        )
    quote_ctx = pro_index_quote_context(quote, spot)

    index_mtf_reads = None
    premium_mtf_reads = None
    if settings.execution_mtf_enabled and index_key:
        try:
            index_mtf_reads = await fetch_mtf_charts(client, index_key, spot, force_refresh=force)
            index_mtf = mtf_summary(index_mtf_reads, side)
        except Exception as exc:
            logger.warning("Index MTF fetch failed for %s: %s", sym, exc)
            index_mtf = {"error": str(exc)[:120]}
    else:
        index_mtf = {}

    premium_chart: Optional[PremiumChart] = None
    premium_mtf: dict[str, Any] = {}
    premium_mtf_reads = None
    prem_ltp = 0.0
    if instrument_key:
        try:
            opt_candles = await client.get_historical_candles(
                instrument_key, count=min(30, count), force_refresh=force,
            )
            quotes = await client.get_full_quotes([instrument_key])
            leg = quotes.get(instrument_key) or quotes.get(instrument_key.replace("|", ":")) or {}
            prem_ltp = float(
                leg.get("last_price") or leg.get("ltp") or strike or snap.spot or 0,
            )
            from app.engines.snapshot_fast import resolve_trade_premium

            ws_prem = resolve_trade_premium(
                snap, strike, side, instrument_key=instrument_key, max_age_seconds=3.0,
            )
            if ws_prem is not None and ws_prem > 0:
                prem_ltp = ws_prem
            if not prem_ltp:
                prem_ltp = float(strike)
            premium_chart = analyze_premium_chart(opt_candles, prem_ltp)

            if settings.execution_mtf_enabled:
                try:
                    premium_mtf_reads = await fetch_mtf_charts(
                        client, instrument_key, prem_ltp, force_refresh=force,
                    )
                    premium_mtf = mtf_summary(premium_mtf_reads, side)
                except Exception as exc:
                    logger.warning("Premium MTF fetch failed: %s", exc)
                    premium_mtf = {}
            else:
                premium_mtf = {}
        except Exception as exc:
            logger.warning("Option chart fetch failed for %s: %s", instrument_key, exc)

    return {
        "source": "upstox_live",
        "fetchedAt": datetime.now(IST).isoformat(),
        "symbol": sym,
        "side": side.value,
        "strike": strike,
        "instrumentKey": instrument_key,
        "spot": round(spot, 2),
        "indexChart": chart_summary_dict(index_chart),
        "indexChartFull": index_chart.model_dump(),
        "quoteContext": quote_ctx,
        "premiumChart": _premium_chart_dict(premium_chart),
        "indexMtf": index_mtf,
        "premiumMtf": premium_mtf,
        "snapshotDelta": _snapshot_chart_delta(snap.spotChart, index_chart),
        "alignedWithChart": side_aligned_with_chart(side, index_chart),
        "recommendedSide": chart_summary_dict(index_chart).get("recommendedSide"),
        "_indexMtfReads": index_mtf_reads,
        "_premiumMtfReads": premium_mtf_reads,
        "_indexCandles1m": index_candles,
        "_indexCandles5m": candles_5m,
    }


def _strip_mtf_reads(mtf: dict[str, Any]) -> dict[str, Any]:
    return mtf or {}


def _is_scalp_mode(mode: str) -> bool:
    return (mode or "").lower() in {"scalp", "quick_sideways", "slow_bounce"}


def index_candle_rollover_gate(
    side: Side,
    *,
    symbol: str = "",
    snap: SymbolSnapshot | None = None,
    candles_1m: list[Any] | None = None,
    candles_5m: list[Any] | None = None,
    spot: float = 0.0,
    settings: Any = None,
    now: Optional[datetime] = None,
) -> tuple[bool, str, dict[str, Any]]:
    """Cash-candle side gate. Returns (blocked, reason, meta).

    Uses explicit 1m/5m series when provided; otherwise the snapshot candle cache.
    """
    from app.engines.index_candle_rollover import index_candle_rollover_blocked
    from app.engines.index_chart_candles import cached_snapshot_index_candles

    settings = settings or get_settings()
    c1 = list(candles_1m or [])
    c5 = list(candles_5m or [])
    if not c1 and not c5 and symbol:
        c5, c1 = cached_snapshot_index_candles(symbol, settings=settings)
    if not c1 and not c5:
        return False, "", {}
    spot_v = float(spot or 0)
    if spot_v <= 0 and snap is not None:
        spot_v = float(getattr(snap, "spot", 0) or 0)
    blocked, reason, meta = index_candle_rollover_blocked(
        side,
        c1,
        c5,
        spot=spot_v,
        now=(now or datetime.now(IST)).astimezone(IST),
        settings=settings,
    )
    if blocked:
        meta = {**(meta or {}), "source": meta.get("source") or "index_candle_gate"}
    return blocked, reason, meta


def validate_execution_charts(
    side: Side,
    index_chart: SpotChart,
    *,
    premium_chart: Optional[PremiumChart] = None,
    trade_score: float = 0.0,
    index_mtf_reads: Optional[dict] = None,
    premium_mtf_reads: Optional[dict] = None,
    breadth_aligned_bypass: bool = False,
    premium_led_bypass: bool = False,
    vertical_rip_bypass: bool = False,
    first_lift_bypass: bool = False,
    expiry_explosion_bypass: bool = False,
    explosion_event: Any = None,
    mode: str = "",
    confirmed_ftv_bypass: bool = False,
    pad_lane_bypass: bool = False,
    pe_win_mirror_bypass: bool = False,
    index_trough_bypass: bool = False,
    symmetric_near_base_bypass: bool = False,
    building_rip_bypass: bool = False,
    open_caution_bypass: bool = False,
    open_setup_fade_bypass: bool = False,
    index_anchor_htf_bypass: bool = False,
    nifty_expiry_1m_relief: bool = False,
    nifty_expiry_flip_bypass: bool = False,
    index_turn_fade_bypass: bool = False,
    index_v_recovery_bypass: bool = False,
    with_day_fade_bypass: bool = False,
) -> tuple[bool, str, dict[str, Any]]:
    """Final chart gate — 1m index + MTF scalp pre-test + premium."""
    mtf_meta: dict[str, Any] = {}
    scalp_mode = _is_scalp_mode(mode)
    # Index V-turn aligned with side: CE rally / PE slide may still show stale 5m BULLISH/BEARISH.
    chart_turn_bypass = bool(index_turn_fade_bypass)
    led_bypass = (
        premium_led_bypass
        or vertical_rip_bypass
        or first_lift_bypass
        or chart_turn_bypass
    )

    # Index already turned for this side (high→low→back past mid for CE; mirror for PE):
    # lifts only the 5m direction blocks below, not the premium / MTF fade checks.
    direction_turn_bypass = bool(chart_turn_bypass or index_v_recovery_bypass)
    blocked, reason = live_direction_blocks_side(
        side,
        index_chart,
        breadth_aligned_bypass=breadth_aligned_bypass,
        premium_led_bypass=led_bypass,
        expiry_explosion_bypass=expiry_explosion_bypass,
        strict_first_lift_bypass=first_lift_bypass,
        index_trough_bypass=index_trough_bypass,
        index_turn_bypass=direction_turn_bypass,
        scalp_mode=scalp_mode,
    )
    if blocked:
        return False, f"exec_{reason}", mtf_meta

    blocked, reason = chart_blocks_side(
        side, index_chart, trade_score=trade_score,
        breadth_aligned_bypass=breadth_aligned_bypass,
        premium_led_bypass=led_bypass,
        expiry_explosion_bypass=expiry_explosion_bypass,
        strict_first_lift_bypass=first_lift_bypass,
        index_trough_bypass=index_trough_bypass,
        index_turn_bypass=direction_turn_bypass,
        scalp_mode=scalp_mode,
    )
    if blocked:
        return False, f"exec_{reason}", mtf_meta

    from app.engines.premium_spike_dump_guard import live_execution_trade_score

    live_score, live_score_meta = live_execution_trade_score(
        trade_score, premium_chart,
    )
    mtf_meta["liveExecutionScore"] = live_score_meta

    blocked, reason = premium_blocks_entry(
        side, premium_chart, trade_score=live_score, explosion_event=explosion_event,
        confirmed_ftv_bypass=confirmed_ftv_bypass,
        pad_lane_bypass=pad_lane_bypass,
        pe_win_mirror_bypass=pe_win_mirror_bypass,
        symmetric_near_base_bypass=symmetric_near_base_bypass,
        building_rip_bypass=building_rip_bypass,
        open_caution_bypass=open_caution_bypass,
        nifty_expiry_flip_bypass=nifty_expiry_flip_bypass,
        index_turn_fade_bypass=index_turn_fade_bypass,
        with_day_fade_bypass=with_day_fade_bypass,
    )
    if blocked:
        return False, f"exec_{reason}", mtf_meta
    if str(reason or "").startswith("with_day_fade_waived"):
        mtf_meta["withDayFadeWaived"] = reason

    # Trough/peak turn bypass applies only when momentum turn matches entry side.
    from app.engines.spot_direction import index_trough_momentum_turn

    side_trough_bypass = bool(
        index_trough_bypass
        and index_trough_momentum_turn(side, index_chart)
    )
    mtf_first_lift_bypass = bool(first_lift_bypass or side_trough_bypass)
    mtf_pad_lane_bypass = bool(pad_lane_bypass or side_trough_bypass)
    if index_mtf_reads:
        passed, reason, mtf_meta = validate_mtf_scalp(
            side,
            index_mtf_reads,
            premium_mtf_reads,
            trade_score=trade_score,
            premium_led_bypass=premium_led_bypass,
            vertical_rip_bypass=vertical_rip_bypass,
            first_lift_bypass=mtf_first_lift_bypass,
            pad_lane_bypass=mtf_pad_lane_bypass,
            open_setup_fade_bypass=open_setup_fade_bypass,
            index_anchor_htf_bypass=index_anchor_htf_bypass,
            nifty_expiry_1m_relief=nifty_expiry_1m_relief,
            index_turn_fade_bypass=index_turn_fade_bypass,
            scalp_mode=scalp_mode,
            with_day_fade_bypass=with_day_fade_bypass,
        )
        if not passed:
            return False, reason, mtf_meta

    return True, "ok", mtf_meta


def resolve_nifty_expiry_1m_fade_relief(
    symbol: str,
    side: Side,
    snap: SymbolSnapshot,
    *,
    explosion_event: Any = None,
    alert: Optional[dict[str, Any]] = None,
    settings: Any = None,
) -> bool:
    """Shallow 1m premium fade floor on NIFTY expiry CE near base (post-10:30 noise)."""
    settings = settings or get_settings()
    if not bool(getattr(settings, "nifty_expiry_day_mtf_1m_fade_relief_enabled", True)):
        return False
    if str(symbol or "").upper() != "NIFTY":
        return False
    side_v = side.value if isinstance(side, Side) else str(side).upper()
    call_only = bool(getattr(settings, "nifty_expiry_day_mtf_1m_fade_call_only", True))
    put_slide = bool(getattr(settings, "nifty_expiry_day_mtf_1m_fade_put_slide_enabled", True))
    if call_only and side_v == "PUT":
        if not put_slide:
            return False
        from app.engines.index_rally_side_flip import index_rally_side_flip_bypass

        slide_ok, _, _ = index_rally_side_flip_bypass(
            str(symbol or "").upper(), "PUT", snap, settings=settings,
        )
        if not slide_ok:
            return False
    elif call_only and side_v != "CALL":
        return False
    from app.engines.expiry_day_guards import is_symbol_expiry_day

    if not is_symbol_expiry_day(snap):
        return False
    tier = str(getattr(explosion_event, "tier", "") or "").upper()
    if tier not in ("ELITE", "EXPLODING"):
        alert_d = alert if isinstance(alert, dict) else {}
        tier = str(alert_d.get("tier") or alert_d.get("bestTier") or "").upper()
    if tier not in ("ELITE", "EXPLODING"):
        return False
    alert_d = alert if isinstance(alert, dict) else {}
    local_pad = float(
        alert_d.get("localBaseMovePct")
        or alert_d.get("ictBaseRelativeMovePct")
        or getattr(explosion_event, "daily_move_pct", 0)
        or 0
    )
    max_pad = float(
        getattr(settings, "nifty_expiry_day_mtf_1m_fade_max_local_base_pct", 22.0) or 22.0
    )
    return 0 < local_pad <= max_pad + 1e-6


def _note_lift_turn_shadow(
    symbol: str,
    side: Any,
    strike: Any,
    explosion_event: Any,
    turn_blocked: bool,
    turn_reason: str,
    turn_meta: Mapping[str, Any],
) -> None:
    """Filter-lift shadow: the lift-turn block was waived (or would be, switch off)."""
    try:
        from app.engines.index_turn_lift_shadow import lift_meta_waived, note_filter_outcome

        side_v = getattr(side, "value", side)
        note_filter_outcome(
            "lift_turn", symbol, side, strike,
            lifted=(not turn_blocked) and lift_meta_waived(turn_meta),
            would_lift=bool(turn_blocked and (turn_meta or {}).get("vRecoveryWouldWaive")),
            meta=turn_meta,
            premium=getattr(explosion_event, "premium", None),
            tier=getattr(explosion_event, "tier", None),
            blocked_reason=turn_reason if turn_blocked else f"index_lift_turn_blocks_{str(side_v).lower()}",
        )
    except Exception as exc:  # pragma: no cover - shadow must never break trading
        logger.debug("lift-turn shadow note skipped: %s", exc)


def _note_chart_live_lift_shadow(
    symbol: str,
    side: Any,
    strike: Any,
    explosion_event: Any,
    index_chart: Any,
    vec_kwargs: Mapping[str, Any],
    *,
    passed: bool,
    reason: str,
    v_meta: Mapping[str, Any],
) -> None:
    """Filter-lift shadow: did the V-recovery bypass decide the live-chart check?"""
    try:
        from app.engines.index_turn_lift_shadow import enabled, note_filter_outcome

        if not enabled():
            return
        bypass = bool(vec_kwargs.get("index_v_recovery_bypass"))
        lifted = would = False
        blocked_reason = ""
        if bypass and passed:
            ok2, reason2, _ = validate_execution_charts(
                side, index_chart, **{**vec_kwargs, "index_v_recovery_bypass": False},
            )
            lifted, blocked_reason = (not ok2), reason2
        elif not bypass and not passed and (v_meta or {}).get("vRecoveryWouldWaive"):
            ok2, _, _ = validate_execution_charts(
                side, index_chart, **{**vec_kwargs, "index_v_recovery_bypass": True},
            )
            would, blocked_reason = ok2, reason
        note_filter_outcome(
            "chart_live", symbol, side, strike,
            lifted=lifted, would_lift=would, meta=v_meta,
            premium=getattr(explosion_event, "premium", None),
            tier=getattr(explosion_event, "tier", None),
            blocked_reason=blocked_reason,
        )
    except Exception as exc:  # pragma: no cover - shadow must never break trading
        logger.debug("chart-live lift shadow note skipped: %s", exc)


def recheck_without_lagging_5m_fade(
    symbol: str,
    side: Side,
    strike: float,
    index_chart: SpotChart,
    vec_kwargs: Mapping[str, Any],
    *,
    passed: bool,
    reason: str,
    mtf_meta: dict[str, Any],
    meta: dict[str, Any],
) -> tuple[bool, str, dict[str, Any]]:
    """Dip-recovery owns the rise: re-check without the 5-min premium read still printing the dip.

    Only when the sole failure is ``exec_mtf_premium_5m_fading`` and the contract sits in its
    dip-recovery band (Dec 26). Every gate re-runs — the 1-min fade, index and premium checks
    all still apply; only the lagging 5-min premium candle is left out.
    """
    reads = vec_kwargs.get("premium_mtf_reads")
    if passed or reason != "exec_mtf_premium_5m_fading" or not reads:
        return passed, reason, mtf_meta
    from app.engines.dip_recovery_waiver import dip_recovery_owns_rise

    premium_chart = vec_kwargs.get("premium_chart")
    owned, owned_meta = dip_recovery_owns_rise(
        symbol, side, strike, reason=reason,
        premium=getattr(premium_chart, "lastPremium", None),
    )
    if not owned:
        return passed, reason, mtf_meta
    no_5m = {k: v for k, v in dict(reads).items() if k != "5m"}
    passed2, reason2, mtf_meta2 = validate_execution_charts(
        side, index_chart, **{**vec_kwargs, "premium_mtf_reads": no_5m},
    )
    meta["dipRecoveryOwnsRise"] = {**owned_meta, "recheck": "passed" if passed2 else reason2}
    return passed2, reason2, mtf_meta2


async def monitor_trade_chart_before_execution(
    client: UpstoxClient,
    symbol: str,
    side: Side,
    strike: float,
    snap: SymbolSnapshot,
    *,
    trade_score: float,
    instrument_key: Optional[str] = None,
    mode: str = "",
    explosion_event: Any = None,
    alert: Optional[dict[str, Any]] = None,
    state: Any = None,
) -> tuple[bool, str, dict[str, Any]]:
    """
    Fetch live Upstox charts (1m–4h) for this trade and block if misaligned.
    Returns (passed, reason, metadata for entryContext.executionChart).
    """
    settings = get_settings()
    if not settings.execution_chart_gate_enabled:
        return True, "ok", {"enabled": False}

    from app.engines.expiry_day_guards import expiry_pm_itm_chart_bypass_allowed
    from app.engines.aligned_explosion_bypass import expiry_chart_bypass_for_event
    from app.engines.morning_premium_capture import premium_led_bypass_for_snap
    from app.engines.vertical_rip_bypass import vertical_rip_bypass_for_snap

    scalp_mode = _is_scalp_mode(mode)
    breadth_bypass = expiry_pm_itm_chart_bypass_allowed(side, snap, mode=mode)
    premium_bypass = premium_led_bypass_for_snap(
        side, snap, explosion_event=explosion_event,
    )
    vertical_bypass = vertical_rip_bypass_for_snap(
        side, snap, explosion_event=explosion_event,
    )
    from app.engines.pad_lane_capture import resolve_strict_pad_lane_for_entry

    pad_lane_chart_bypass, strict_first_lift_bypass = resolve_strict_pad_lane_for_entry(
        side,
        snap,
        mode=mode or "",
        explosion_event=explosion_event,
        alert=alert if isinstance(alert, dict) else None,
    )
    first_lift_bypass = strict_first_lift_bypass
    from app.engines.local_base_chart_bypass import local_base_ichimoku_bypass_for_snap
    from app.engines.open_gap_capture import elite_open_gap_mtf_bypass

    local_ichi_bypass = local_base_ichimoku_bypass_for_snap(
        side, snap, explosion_event=explosion_event,
    )
    strict_chart_bypass = strict_first_lift_bypass
    open_gap_mtf_bypass = elite_open_gap_mtf_bypass(
        side, snap, explosion_event=explosion_event, mode=mode,
    )
    expiry_chart_bypass = (
        expiry_chart_bypass_for_event(explosion_event, snap)
        if explosion_event is not None
        else False
    )
    structure_chart_bypass = (
        premium_bypass
        or vertical_bypass
        or local_ichi_bypass
        or open_gap_mtf_bypass
        or strict_first_lift_bypass
        or pad_lane_chart_bypass
    )
    index_trough_bypass = bool(
        (alert or {}).get("ictIndexTroughSlowV")
        or (alert or {}).get("indexTroughSlowV")
        or (alert or {}).get("ictIndexPeakSlowV")
        or (alert or {}).get("indexPeakSlowV")
        or index_trough_momentum_turn(side, snap.spotChart)
    )
    # Aug6 78800 PE: counter-trend PUT filled via expiry/local-base bypasses.
    from app.engines.spot_direction import hard_counter_trend_chart

    if (
        getattr(settings, "chart_counter_trend_bypass_block_enabled", True)
        and hard_counter_trend_chart(side, snap.spotChart)
        and not strict_first_lift_bypass
        and not index_trough_bypass
    ):
        expiry_chart_bypass = False
        structure_chart_bypass = False
        premium_bypass = False
        vertical_bypass = False
        first_lift_bypass = False
        local_ichi_bypass = False
        open_gap_mtf_bypass = False
        breadth_bypass = False
        pad_lane_chart_bypass = False

    # A confirmed near-base FTV first-lift (ELITE/EXPLODING) may fill through a shallow
    # base-retest dip instead of being blocked as "premium fading" — take it AT the base.
    # strict_first_lift_bypass covers v_rip/armed_base stamps even when chart aligns.
    _event_tier = str(getattr(explosion_event, "tier", "") or "").upper()
    # The ATM armed-base premium-fade bypass waives the premium-fade check ONLY (not the chart
    # gate) — an ATM ELITE/EXPLODING armed base may fill through a shallow base-retest dip
    # (Sep01 NIFTY PUT 23950). Applied here, not in the chart strict_bypass, so it can't skip
    # the chart-direction gate on a counter-trend setup.
    from app.engines.pad_lane_capture import (
        local_base_premium_fade_bypass,
        open_caution_premium_fade_bypass,
        post_open_setup_premium_fade_bypass,
    )

    _snap_when = getattr(snap, "timestamp", None) if snap is not None else None
    alert_map = alert if isinstance(alert, dict) else None
    _causal_rank = None
    _causal_grade = None
    if alert_map:
        try:
            _causal_rank = float(
                alert_map.get("causalRankScore")
                or alert_map.get("rankScore")
                or 0
            ) or None
        except (TypeError, ValueError):
            _causal_rank = None
        _causal_grade = str(
            alert_map.get("causalGrade") or alert_map.get("grade") or ""
        ).upper() or None

    open_caution_fade_bypass = open_caution_premium_fade_bypass(
        alert_map,
        explosion_event,
        when=_snap_when,
        snap=snap,
        causal_rank_score=_causal_rank,
        causal_grade=_causal_grade,
    )
    post_open_fade_bypass = post_open_setup_premium_fade_bypass(
        alert_map,
        explosion_event,
        when=_snap_when,
        snap=snap,
        causal_rank_score=_causal_rank,
        causal_grade=_causal_grade,
    )
    open_setup_fade_bypass = open_caution_fade_bypass or post_open_fade_bypass
    atm_armed_fade_bypass = local_base_premium_fade_bypass(
        alert if isinstance(alert, dict) else None,
        explosion_event,
        snap=snap,
        when=_snap_when,
    )
    from app.engines.best_trade_policy import symmetric_near_base_premium_fade_bypass

    symmetric_fade_bypass = symmetric_near_base_premium_fade_bypass(
        alert if isinstance(alert, dict) else None,
        explosion_event,
    )
    from app.engines.building_ftv_gates import building_rip_premium_fade_bypass

    building_rip_fade_bypass = building_rip_premium_fade_bypass(
        alert if isinstance(alert, dict) else None,
        explosion_event,
    )
    premium_fade_pad_lane = (
        strict_first_lift_bypass
        or pad_lane_chart_bypass
        or atm_armed_fade_bypass
        or symmetric_fade_bypass
        or building_rip_fade_bypass
        or open_setup_fade_bypass
    )
    confirmed_ftv_bypass = bool(
        (strict_first_lift_bypass or atm_armed_fade_bypass)
        and _event_tier in ("ELITE", "EXPLODING")
    ) or pad_lane_chart_bypass
    pe_win_mirror_bypass = False
    if state is not None and side in (Side.CALL, Side.PUT):
        from app.engines.trade_ranking import rank_entry_candidate
        from app.engines.elite_score_engine import build_elite_assessment

        alert_map = alert if isinstance(alert, dict) else {}
        ranking = rank_entry_candidate(
            type(
                "MirrorCandidate",
                (),
                {
                    "side": side,
                    "symbol": symbol,
                    "alert": alert_map,
                    "explosion_event": explosion_event,
                    "mode": mode or "explosion",
                },
            )(),
            snapshot=snap,
        )
        evidence = {**alert_map, **dict(ranking.get("evidence") or {})}
        assessment = build_elite_assessment(evidence, ranking)
        if side == Side.CALL:
            from app.engines.pe_win_ce_mirror import pe_win_ce_mirror_premium_fade_bypass

            pe_win_mirror_bypass = pe_win_ce_mirror_premium_fade_bypass(
                side=side,
                state=state,
                snap=snap,
                symbol=symbol,
                evidence=evidence,
                ranking=ranking,
                assessment=assessment,
            )
        else:
            from app.engines.put_slide_ce_mirror import put_slide_premium_fade_bypass

            pe_win_mirror_bypass = put_slide_premium_fade_bypass(
                side=side,
                state=state,
                snap=snap,
                symbol=symbol,
                evidence=evidence,
                ranking=ranking,
                assessment=assessment,
            )
        if pe_win_mirror_bypass:
            premium_fade_pad_lane = True

    nifty_expiry_flip_bypass = False
    if state is not None and snap is not None:
        from app.engines.nifty_expiry_flip_capture import nifty_expiry_flip_premium_fade_bypass

        alert_map = alert if isinstance(alert, dict) else {}
        nifty_expiry_flip_bypass = nifty_expiry_flip_premium_fade_bypass(
            side=side,
            symbol=symbol,
            snap=snap,
            state=state,
            alert=alert_map,
            explosion_event=explosion_event,
            settings=settings,
        )
        if nifty_expiry_flip_bypass:
            premium_fade_pad_lane = True

    try:
        meta = await fetch_live_trade_charts(
            client, symbol, side, strike, snap, instrument_key=instrument_key,
        )
    except Exception as exc:
        logger.warning("Execution chart fetch failed for %s — using snapshot: %s", symbol, exc)
        fallback = {
            "enabled": True,
            "source": "snapshot_fallback",
            "error": str(exc)[:200],
            "indexChart": chart_summary_dict(snap.spotChart),
            "alignedWithChart": side_aligned_with_chart(side, snap.spotChart),
            "firstLiftBypass": first_lift_bypass,
            "padLaneChartBypass": pad_lane_chart_bypass,
        }
        roll_blocked, roll_reason, roll_meta = index_candle_rollover_gate(
            side,
            symbol=symbol,
            snap=snap,
            settings=settings,
        )
        if roll_blocked:
            fallback["indexCandleRollover"] = roll_meta
            fallback["passed"] = False
            fallback["blockReason"] = f"exec_{roll_reason}"
            return False, f"exec_{roll_reason}", fallback
        blocked, reason = chart_blocks_side(
            side, snap.spotChart, trade_score=trade_score,
            breadth_aligned_bypass=breadth_bypass,
            premium_led_bypass=structure_chart_bypass,
            expiry_explosion_bypass=expiry_chart_bypass,
            strict_first_lift_bypass=strict_chart_bypass,
            index_trough_bypass=index_trough_bypass,
        )
        if blocked:
            return False, f"exec_{reason}", fallback
        return True, "ok", fallback

    index_chart = SpotChart(**meta["indexChartFull"])

    from app.engines.index_lift_turn_guards import index_lift_turn_blocks_side

    live_spot = float(meta.get("spot") or getattr(snap, "spot", 0) or 0)
    live_snap = snap.model_copy(
        update={"spotChart": index_chart, "spot": live_spot or snap.spot}
    )
    turn_blocked, turn_reason, turn_meta = index_lift_turn_blocks_side(
        symbol,
        side,
        live_snap,
        explosion_event=explosion_event,
        alert=alert if isinstance(alert, dict) else None,
    )
    _note_lift_turn_shadow(
        symbol, side, strike, explosion_event, turn_blocked, turn_reason, turn_meta,
    )
    if turn_blocked:
        meta["indexLiftTurn"] = turn_meta
        meta["enabled"] = True
        meta["passed"] = False
        block_reason = (
            turn_reason
            if str(turn_reason).startswith("exec_")
            else f"exec_{turn_reason}"
        )
        meta["blockReason"] = block_reason
        return False, block_reason, meta

    # 09:15–09:45 cash-candle side. Intentionally before first-lift and premium bypasses.
    candles_1m = meta.pop("_indexCandles1m", None)
    candles_5m = meta.pop("_indexCandles5m", None)
    roll_blocked, roll_reason, roll_meta = index_candle_rollover_gate(
        side,
        symbol=symbol,
        snap=snap,
        candles_1m=candles_1m,
        candles_5m=candles_5m,
        spot=float(meta.get("spot") or getattr(snap, "spot", 0) or 0),
        settings=settings,
    )
    if roll_blocked:
        meta.pop("_indexMtfReads", None)
        meta.pop("_premiumMtfReads", None)
        meta["indexCandleRollover"] = roll_meta
        meta["enabled"] = True
        meta["passed"] = False
        meta["blockReason"] = f"exec_{roll_reason}"
        return False, f"exec_{roll_reason}", meta
    if not index_trough_bypass:
        index_trough_bypass = index_trough_momentum_turn(side, index_chart)
    premium_data = meta.get("premiumChart") or {}
    premium_chart = PremiumChart(**premium_data) if premium_data else None
    if premium_chart is not None and getattr(premium_chart, "postSpikeDump", False):
        confirmed_ftv_bypass = False
        premium_fade_pad_lane = False
        pe_win_mirror_bypass = False
        symmetric_fade_bypass = False
        open_caution_fade_bypass = False
        post_open_fade_bypass = False
        open_setup_fade_bypass = False
        building_rip_fade_bypass = False
    index_mtf_reads = meta.pop("_indexMtfReads", None)
    premium_mtf_reads = meta.pop("_premiumMtfReads", None)

    index_anchor_htf_bypass = False
    if bool(
        getattr(settings, "execution_premium_htf_oppose_index_anchor_bypass_enabled", True)
    ) and index_mtf_reads:
        from app.engines.mtf_chart_analysis import index_mtf_anchor_aligned
        from app.engines.premium_vertical_chase_guard import (
            index_lift_waives_extended_session_top_block,
        )

        if index_mtf_anchor_aligned(side, index_mtf_reads):
            waived, _wmeta = index_lift_waives_extended_session_top_block(
                SimpleNamespace(
                    symbol=symbol,
                    side=side,
                    strike=strike,
                    snap=snap,
                    alert=alert if isinstance(alert, dict) else None,
                    tier=str(getattr(explosion_event, "tier", "") or ""),
                ),
                snap,
                settings=settings,
            )
            index_anchor_htf_bypass = waived

    nifty_expiry_1m_relief = resolve_nifty_expiry_1m_fade_relief(
        symbol,
        side,
        snap,
        explosion_event=explosion_event,
        alert=alert if isinstance(alert, dict) else None,
        settings=settings,
    )

    index_turn_fade_bypass = False
    index_turn_fade_meta: dict[str, Any] = {}
    index_turn_fade_bypass, index_turn_fade_meta = index_turn_exec_premium_fade_waiver_active(
        symbol,
        side,
        live_snap,
        explosion_event=explosion_event,
        settings=settings,
    )
    from app.engines.with_day_waivers import with_day_premium_fade_waiver

    with_day_fade_bypass, with_day_fade_meta = with_day_premium_fade_waiver(
        symbol, side, live_snap, settings=settings,
    )
    from app.engines.index_lift_turn_guards import index_v_recovery_for_side

    index_v_recovery_bypass, index_v_recovery_meta = index_v_recovery_for_side(
        symbol,
        side,
        live_snap,
        enabled_key="chart_live_v_recovery_bypass_enabled",
        settings=settings,
    )

    vec_kwargs: dict[str, Any] = dict(
        premium_chart=premium_chart,
        trade_score=trade_score,
        index_mtf_reads=index_mtf_reads,
        premium_mtf_reads=premium_mtf_reads,
        breadth_aligned_bypass=breadth_bypass,
        premium_led_bypass=structure_chart_bypass,
        vertical_rip_bypass=vertical_bypass,
        first_lift_bypass=bool(strict_chart_bypass or index_trough_bypass),
        expiry_explosion_bypass=expiry_chart_bypass,
        explosion_event=explosion_event,
        mode=mode,
        confirmed_ftv_bypass=confirmed_ftv_bypass,
        pad_lane_bypass=bool(premium_fade_pad_lane or index_trough_bypass),
        pe_win_mirror_bypass=pe_win_mirror_bypass,
        index_trough_bypass=index_trough_bypass,
        symmetric_near_base_bypass=symmetric_fade_bypass,
        building_rip_bypass=building_rip_fade_bypass,
        open_caution_bypass=open_setup_fade_bypass,
        open_setup_fade_bypass=open_setup_fade_bypass,
        index_anchor_htf_bypass=index_anchor_htf_bypass,
        nifty_expiry_1m_relief=nifty_expiry_1m_relief,
        nifty_expiry_flip_bypass=nifty_expiry_flip_bypass,
        index_turn_fade_bypass=index_turn_fade_bypass,
        index_v_recovery_bypass=index_v_recovery_bypass,
        with_day_fade_bypass=with_day_fade_bypass,
    )
    passed, reason, mtf_meta = validate_execution_charts(side, index_chart, **vec_kwargs)
    if not passed:
        passed, reason, mtf_meta = recheck_without_lagging_5m_fade(
            symbol, side, strike, index_chart, vec_kwargs,
            passed=passed, reason=reason, mtf_meta=mtf_meta, meta=meta,
        )
    if with_day_fade_bypass:
        meta["withDayFadeWaiver"] = with_day_fade_meta
        if passed and (mtf_meta or {}).get("withDayFadeWaived"):
            from app.engines.with_day_waivers import note_fade_waiver_used

            note_fade_waiver_used({**with_day_fade_meta, "waived": mtf_meta.get("withDayFadeWaived")})
    _note_chart_live_lift_shadow(
        symbol, side, strike, explosion_event, index_chart, vec_kwargs,
        passed=passed, reason=reason, v_meta=index_v_recovery_meta,
    )
    if index_v_recovery_bypass:
        meta["indexVRecoveryChartBypass"] = index_v_recovery_meta
    if mtf_meta:
        meta["mtfPreTest"] = mtf_meta
    meta["firstLiftBypass"] = first_lift_bypass
    meta["strictFirstLiftBypass"] = strict_first_lift_bypass
    meta["padLaneChartBypass"] = pad_lane_chart_bypass
    meta["ftvFadeFillBypass"] = confirmed_ftv_bypass
    meta["premiumFadePadLaneBypass"] = premium_fade_pad_lane
    meta["buildingRipFadeBypass"] = building_rip_fade_bypass
    meta["symmetricNearBaseFadeBypass"] = symmetric_fade_bypass
    meta["openCautionFadeBypass"] = open_caution_fade_bypass
    meta["postOpenSetupFadeBypass"] = post_open_fade_bypass
    meta["openSetupFadeBypass"] = open_setup_fade_bypass
    meta["indexAnchorHtfBypass"] = index_anchor_htf_bypass
    meta["peWinCeMirrorFadeBypass"] = pe_win_mirror_bypass
    meta["indexTroughBypass"] = index_trough_bypass
    meta["niftyExpiry1mFadeRelief"] = nifty_expiry_1m_relief
    meta["niftyExpiryFlipCaptureFadeBypass"] = nifty_expiry_flip_bypass
    meta["indexTurnExecFadeBypass"] = index_turn_fade_bypass
    if index_turn_fade_meta:
        meta["indexTurnExecFade"] = index_turn_fade_meta
    if premium_chart is not None:
        meta["premiumMomentum3Pct"] = float(getattr(premium_chart, "momentum3Pct", 0) or 0)
        meta["premiumMomentum5Pct"] = float(getattr(premium_chart, "momentum5Pct", 0) or 0)
        meta["premiumDirection"] = str(getattr(premium_chart, "direction", "") or "")

    delta = meta.get("snapshotDelta") or {}
    if delta.get("directionChanged"):
        live_dir = str(delta.get("liveDirection") or "").upper()
        side_val = side.value
        flip_blocks = (
            (side_val == "CALL" and live_dir == "BEARISH")
            or (side_val == "PUT" and live_dir == "BULLISH")
        )
        if flip_blocks and not (
            expiry_chart_bypass
            or vertical_bypass
            or strict_chart_bypass
            or index_trough_bypass
            or (premium_bypass and not scalp_mode)
            or (breadth_bypass and not scalp_mode)
        ):
            meta["enabled"] = True
            meta["passed"] = False
            meta["blockReason"] = "exec_snapshot_direction_flip"
            return False, "exec_snapshot_direction_flip", meta

    meta["enabled"] = True
    meta["passed"] = passed
    meta["blockReason"] = reason if not passed else None
    meta["premiumLedBypass"] = premium_bypass
    meta["verticalRipBypass"] = vertical_bypass
    meta["localBaseIchimokuBypass"] = local_ichi_bypass
    meta["expiryExplosionBypass"] = expiry_chart_bypass
    meta["breadthAlignedBypass"] = breadth_bypass
    snap_aligned = side_aligned_with_chart(side, snap.spotChart)
    exec_aligned = side_aligned_with_chart(side, index_chart)
    meta["snapshotAligned"] = snap_aligned
    meta["snapshotChart"] = chart_summary_dict(snap.spotChart) if snap.spotChart else {}
    meta["chartBypassUsed"] = bool(
        passed
        and not exec_aligned
        and (
            premium_bypass or vertical_bypass or expiry_chart_bypass
            or breadth_bypass or local_ichi_bypass
        )
    )
    if meta["chartBypassUsed"] and snap_aligned:
        meta["alignedWithChart"] = True
    return passed, reason, meta
