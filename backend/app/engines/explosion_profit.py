"""Explosion profit mode — ride premium explosions with trailing SL/TP while winning."""

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Optional
from zoneinfo import ZoneInfo

from app.config import get_settings
from app.engines.capital_allocator import compute_lots
from app.engines.explosion_detector import ExplosionEvent
from app.models.schemas import Breadth, PaperTrade, Side, SpotChart, StrategyType, SuggestedTrade, SymbolSnapshot

IST = ZoneInfo("Asia/Kolkata")


def premium_velocity_pct_to_points(velocity_pct: float, entry_premium: float) -> float:
    """Convert WS/snapshot % velocity to premium points for exit gates (calibrated on points)."""
    v = float(velocity_pct or 0)
    entry = float(entry_premium or 0)
    if entry <= 0:
        return v
    return v / 100.0 * entry


def exit_near_best_hold_active(
    trade: PaperTrade,
    *,
    best: float,
    pnl_pts: float,
    live_velocity_3s: float = 0.0,
    settings: Any = None,
) -> bool:
    """Defer fade/floor exits while price still hugs the observed peak (LTP still 'high')."""
    settings = settings or get_settings()
    if not bool(getattr(settings, "exit_near_best_hold_enabled", True)):
        return False
    best = float(best or 0)
    pnl = float(pnl_pts or 0)
    if best <= 0 or pnl <= 0:
        return False
    frac = _cfg_float(settings, "exit_near_best_hold_min_frac_of_best", 0.90)
    if pnl + 1e-6 < best * frac:
        return False
    max_gb = _cfg_float(settings, "exit_near_best_hold_max_giveback_points", 5.0)
    if (best - pnl) > max_gb + 1e-6:
        return False
    v3 = float(live_velocity_3s or 0)
    ctx = trade.entryContext or {}
    plan = ctx.get("exitPlan") or {}
    runner = bool(
        ctx.get("eliteRunnerExitBundle")
        or (ctx.get("maxProfitCapture") and ctx.get("vBaseFtvRunner"))
        or (
            ctx.get("maxProfitCapture")
            and (
                ctx.get("momentStageLadder")
                or plan.get("momentStageLadder")
            )
        )
    )
    min_v = _cfg_float(
        settings,
        "exit_near_best_hold_runner_min_velocity_3s" if runner else "exit_near_best_hold_min_velocity_3s",
        -2.5 if runner else -1.0,
    )
    return v3 + 1e-6 >= min_v


def _cfg_float(settings, name: str, default: float) -> float:
    """Float setting with MagicMock-safe fallback (tests often stub settings)."""
    v = getattr(settings, name, default)
    if isinstance(v, bool) or v is None:
        return float(default)
    if isinstance(v, (int, float)):
        return float(v)
    if isinstance(v, str):
        try:
            return float(v)
        except ValueError:
            return float(default)
    return float(default)


def _ict_flat_vertical_entry_ok(
    event: ExplosionEvent,
    snap: Optional[SymbolSnapshot],
    *,
    alert: Optional[dict[str, Any]] = None,
) -> bool:
    """ICT flat→vertical entry, including BUILDING rip / first-lift readiness.

    Helper-confirmed BUILDING (and promoted buildingRip EXPLODING) short-circuit
    before elite-build / Ichimoku bars so Aug19-style V-rips can open.
    """
    if event is None or snap is None:
        return False
    tier_u = str(getattr(event, "tier", "") or "").upper()
    from app.engines.building_ftv_gates import (
        BUILDING_READY_REASONS,
        PAD_LANE_READY_REASONS,
        alert_has_building_rip_signal,
    )
    from app.engines.ict_breakout_monitor import (
        analyze_explosion_event_ict,
        first_lift_entry_readiness,
    )
    from app.engines.spot_direction import side_aligned_with_chart

    ict = analyze_explosion_event_ict(event, snap)
    first_lift_ready, ready_reason = first_lift_entry_readiness(
        snap=snap,
        event=event,
        ict=ict,
        alert=alert,
    )
    from app.engines.pad_lane_capture import pad_lane_early_near_miss_waive

    if pad_lane_early_near_miss_waive(
        alert, readiness_reason=ready_reason, snap=snap,
    ):
        return True
    if first_lift_ready and (
        ready_reason in BUILDING_READY_REASONS
        or ready_reason in PAD_LANE_READY_REASONS
        or ready_reason.startswith("buildingRip")
        or alert_has_building_rip_signal(alert)
        or bool(getattr(ict, "building_rip_ready", False))
    ):
        return True
    chart = getattr(snap, "spotChart", None)
    if (
        chart is not None
        and not side_aligned_with_chart(event.side, chart)
        and not first_lift_ready
    ):
        return False
    if first_lift_ready:
        return True
    if not bool(getattr(ict, "active", False)):
        return False
    if not bool(getattr(ict, "flat_then_vertical", False)):
        return False
    heat = bool(
        getattr(ict, "volume_awakening", False)
        or getattr(ict, "displacement", False)
        or getattr(ict, "premium_fvg", False)
    )
    if not heat:
        return False
    if tier_u not in ("BUILDING", "EXPLODING", "ELITE"):
        return False
    settings = get_settings()
    if tier_u == "BUILDING":
        if not bool(getattr(settings, "explosion_building_aligned_ict_enabled", True)):
            return False
        min_score = float(getattr(settings, "explosion_building_elite_min_score", 62.0) or 62.0)
        if float(getattr(event, "explosion_score", 0) or 0) < min_score:
            return False
        min_v3 = float(
            getattr(settings, "explosion_building_elite_min_velocity_3s", 2.5) or 2.5
        )
        if float(getattr(event, "velocity_3s", 0) or 0) < min_v3:
            return False
        # Sustained heat — Aug10 CE spiked v3 then cooled (v9≈0).
        min_v9 = float(
            getattr(settings, "explosion_building_elite_min_velocity_9s", 2.5) or 2.5
        )
        if float(getattr(event, "velocity_9s", 0) or 0) < min_v9:
            return False
        min_ict = float(getattr(settings, "explosion_building_elite_min_ict_score", 35.0) or 35.0)
        if float(getattr(ict, "score", 0) or 0) < min_ict:
            return False
    # GainzAlgo-style break-P confirm — reject shallow/fake cloud exits.
    from app.engines.smart_ichimoku import ichimoku_break_supports_side

    ok, _reason = ichimoku_break_supports_side(event.side, snap, require_confirmed=True)
    return ok


def _is_base_rip_runner_trade(trade: PaperTrade) -> bool:
    """High-conviction / ICT flat→vertical / max-profit — deserve never-green grace."""
    ctx = trade.entryContext or {}
    if ctx.get("highConviction") or ctx.get("ictFlatThenVertical") or ctx.get("maxProfitCapture"):
        return True
    try:
        from app.engines.explosion_confidence import trade_is_high_conviction
        from app.engines.ict_breakout_monitor import _ict_max_profit_trade

        if trade_is_high_conviction(trade) or _ict_max_profit_trade(trade):
            return True
    except Exception:
        pass
    return False


def _is_mid_rip_elite_trade(trade: PaperTrade, *, settings: Any = None) -> bool:
    """Sep15-style mid-rip ELITE — defer loss exits until min hold (not 77s scratch)."""
    settings = settings or get_settings()
    ctx = trade.entryContext or {}
    alert = ctx.get("alert") if isinstance(ctx.get("alert"), dict) else {}
    assessment = ctx.get("eliteAssessment") or {}
    tier = str(ctx.get("explosionTier") or "")
    from app.engines.best_trade_policy import _mid_rip_best_trade_signals

    return _mid_rip_best_trade_signals(
        alert, assessment, tier=tier, settings=settings,
    )


def _cfg_int(settings, name: str, default: int) -> int:
    return int(_cfg_float(settings, name, float(default)))


def _is_chop_second_tier_trade(trade: PaperTrade, *, settings: Any = None) -> bool:
    """Chop-day EXPLODING pad entry without mustTake — not entitled to elite hold defer."""
    settings = settings or get_settings()
    if not bool(getattr(settings, "chop_second_tier_sl_exit_enabled", True)):
        return False
    ctx = trade.entryContext or {}
    if not ctx.get("chopLiveGuard"):
        return False
    if str(ctx.get("explosionTier") or "").upper() != "EXPLODING":
        return False
    if ctx.get("callAtBaseBestTrade") or ctx.get("eliteRunnerExitBundle"):
        return False
    if ctx.get("vBaseFtvRunner") and ctx.get("maxProfitCapture"):
        return False
    assessment = ctx.get("eliteAssessment") or {}
    if isinstance(assessment, dict) and assessment.get("mustTake"):
        return False
    return True


def trade_option_dte_days(trade: PaperTrade, *, as_of: Optional[datetime] = None) -> Optional[int]:
    """Calendar days from session/open day to option chain expiry (0 = expiry day)."""
    from datetime import date
    from zoneinfo import ZoneInfo

    ctx = trade.entryContext or {}
    raw = ctx.get("optionExpiry") or ctx.get("option_expiry")
    if not raw:
        return None
    try:
        expiry = date.fromisoformat(str(raw)[:10])
    except ValueError:
        return None
    ist = ZoneInfo("Asia/Kolkata")
    if as_of is not None:
        ref = as_of.astimezone(ist) if as_of.tzinfo else as_of.replace(tzinfo=ist)
    else:
        ref = trade.openedAt
        if ref.tzinfo is None:
            ref = ref.replace(tzinfo=ist)
        else:
            ref = ref.astimezone(ist)
    session = str(ctx.get("sessionDate") or "")[:10]
    if session:
        try:
            ref_day = date.fromisoformat(session)
        except ValueError:
            ref_day = ref.date()
    else:
        ref_day = ref.date()
    return (expiry - ref_day).days


def near_expiry_price_stop_active(
    trade: PaperTrade,
    *,
    settings: Any = None,
    as_of: Optional[datetime] = None,
) -> bool:
    """True when planned stop should fire on price for 0–1 DTE (CE + PE)."""
    settings = settings or get_settings()
    if not bool(getattr(settings, "near_expiry_price_stop_enabled", True)):
        return False
    dte = trade_option_dte_days(trade, as_of=as_of)
    if dte is None:
        return False
    max_dte = int(getattr(settings, "near_expiry_price_stop_max_dte_days", 1) or 1)
    return 0 <= dte <= max_dte


def _near_expiry_price_stop_min_hold(trade: PaperTrade, *, settings: Any = None) -> float:
    settings = settings or get_settings()
    return float(
        getattr(settings, "near_expiry_price_stop_min_hold_seconds", 15.0) or 15.0
    )


def _executed_entry_min_hold_before_loss(trade: PaperTrade, *, settings: Any = None) -> int:
    """Minimum seconds before adaptive SL may cut an executed best-trade entry."""
    settings = settings or get_settings()
    if near_expiry_price_stop_active(trade, settings=settings):
        return int(_near_expiry_price_stop_min_hold(trade, settings=settings))
    if not sl_only_loss_exits_enabled(settings):
        return 0
    if _is_chop_second_tier_trade(trade, settings=settings):
        return _cfg_int(settings, "chop_second_tier_min_hold_before_loss_seconds", 120)
    base_min = _cfg_int(settings, "executed_entry_min_hold_before_loss_seconds", 300)
    elite_min = _cfg_int(settings, "executed_entry_elite_min_hold_before_loss_seconds", 600)
    ctx = trade.entryContext or {}
    assessment = ctx.get("eliteAssessment") or {}
    tier = str(ctx.get("explosionTier") or "").upper()
    try:
        elite_score = float(assessment.get("eliteScore") or 0)
    except (TypeError, ValueError):
        elite_score = 0.0
    if tier in ("ELITE", "EXPLODING") or elite_score >= 88.0:
        return max(base_min, elite_min)
    if _is_mid_rip_elite_trade(trade, settings=settings):
        return max(base_min, elite_min)
    if ctx.get("callAtBaseBestTrade") and bool(
        getattr(settings, "call_at_base_best_trade_exit_hold_enabled", True)
    ):
        ce_min = _cfg_int(
            settings, "call_at_base_best_trade_min_hold_before_loss_seconds", 600
        )
        return max(base_min, elite_min, ce_min)
    return base_min


def _elite_failed_launch_runner(trade: PaperTrade, *, settings: Any = None) -> bool:
    """True when trade is an elite runner that deserves relaxed failed_launch thresholds."""
    settings = settings or get_settings()
    if not bool(getattr(settings, "elite_failed_launch_relax_enabled", True)):
        return False
    ctx = trade.entryContext or {}
    assessment = ctx.get("eliteAssessment") or {}
    if isinstance(assessment, dict) and assessment:
        min_score = float(
            getattr(settings, "elite_failed_launch_relax_min_score", 90.0) or 90.0
        )
        if float(assessment.get("eliteScore") or 0) < min_score - 1e-6:
            return False
        min_grade = str(
            getattr(settings, "elite_failed_launch_relax_min_grade", "A") or "A"
        ).upper()
        grade = str(assessment.get("grade") or "").upper()
        grade_rank = {"S": 0, "A": 1, "B": 2, "C": 3}
        if grade_rank.get(grade, 9) > grade_rank.get(min_grade, 1):
            return False
        if bool(getattr(settings, "elite_failed_launch_relax_require_good_timing", True)):
            timing = str(
                assessment.get("timing")
                or ctx.get("timingAssessment")
                or ""
            ).upper()
            if timing and timing not in ("GOOD",):
                return False
        max_local = float(
            getattr(settings, "elite_failed_launch_relax_max_local_base_pct", 25.0) or 25.0
        )
        local = float(
            assessment.get("localBasePct")
            or ctx.get("localBaseBaseRelPct")
            or ctx.get("localBaseMovePct")
            or 999
        )
        if local > max_local + 1e-6:
            return False
        setup = str(assessment.get("setup") or "").upper()
        if setup and setup not in ("FTV", "V", "EXPLOSIVE"):
            return False
        return True
    from app.engines.elite_runner_exit_bundle import elite_runner_failed_launch_relax

    if elite_runner_failed_launch_relax(trade, settings=settings):
        return True
    if not bool(getattr(settings, "elite_trade_engine_enabled", False)):
        return False
    if ctx.get("maxProfitCapture") and ctx.get("ictFlatThenVertical"):
        max_local = float(
            getattr(settings, "elite_failed_launch_relax_max_local_base_pct", 25.0) or 25.0
        )
        local = float(ctx.get("localBaseBaseRelPct") or ctx.get("localBaseMovePct") or 999)
        return local <= max_local + 1e-6
    return False


def _should_skip_elite_runner_early_exits(trade: PaperTrade, *, settings: Any = None) -> bool:
    """Skip failed_launch / barely-green for elite-gated and bundle-stamped runners."""
    settings = settings or get_settings()
    ctx = trade.entryContext or {}
    if _is_chop_second_tier_trade(trade, settings=settings):
        return False
    flags = {str(f).lower() for f in (ctx.get("conflictFlags") or []) if f}
    if (
        ctx.get("fakeExplosionTrap")
        and "chop_regime" in flags
        and "elite_hot" in flags
    ):
        # Sep08: trap-stamped chop elite must not defer chop_live early-fail to adaptive SL.
        return False
    assessment = ctx.get("eliteAssessment") or {}
    relax_on = bool(getattr(settings, "elite_failed_launch_relax_enabled", True))
    skip_on = bool(getattr(settings, "elite_runner_skip_failed_launch_enabled", True))

    if ctx.get("callAtBaseBestTrade") and bool(
        getattr(settings, "call_at_base_best_trade_exit_hold_enabled", True)
    ):
        if ctx.get("eliteRunnerExitBundle") or ctx.get("vBaseFtvRunner"):
            return True

    if isinstance(assessment, dict) and assessment:
        if assessment.get("mustTake"):
            return True
        if assessment.get("legacyBypass"):
            min_score = float(getattr(settings, "elite_trade_min_score", 90.0) or 90.0)
            if float(assessment.get("eliteScore") or 0) + 1e-6 >= min_score:
                return True
            if ctx.get("eliteRunnerExitBundle"):
                return True
            return False
        if skip_on and relax_on:
            return True

    if not (
        ctx.get("eliteRunnerExitBundle")
        or (ctx.get("vBaseFtvRunner") and ctx.get("maxProfitCapture"))
    ):
        return False
    from app.engines.elite_runner_exit_bundle import elite_runner_failed_launch_relax

    if skip_on and elite_runner_failed_launch_relax(trade, settings=settings):
        return True
    if relax_on and _elite_failed_launch_runner(trade, settings=settings):
        return True
    return False


def sl_only_loss_exits_enabled(settings: Any = None) -> bool:
    """When True, scratch/time loss exits are off — only structural/adaptive SL cuts losers."""
    settings = settings or get_settings()
    val = getattr(settings, "executed_entry_sl_only_loss_exits", True)
    if isinstance(val, bool):
        return val
    return False


def _apply_elite_respected_early_exit(
    trade: PaperTrade,
    exit_reason: Optional[str],
    *,
    settings: Any = None,
) -> Optional[str]:
    """Honor elite launch room for short-hold scratch exits (chop/live/faded/never-green)."""
    if not exit_reason:
        return None
    settings = settings or get_settings()
    if sl_only_loss_exits_enabled(settings):
        if not (
            exit_reason == "explosion_failed_launch"
            and bool(getattr(settings, "explosion_failed_launch_allow_with_sl_only", True))
            and bool(getattr(settings, "explosion_failed_launch_exit_enabled", False))
        ):
            return None
    if _should_skip_elite_runner_early_exits(trade, settings=settings):
        return None
    return exit_reason


def _skip_explosion_time_stop_for_runner(
    trade: PaperTrade,
    *,
    best: float,
    hold: float,
    settings: Any = None,
) -> bool:
    """Defer time-stop while an elite-gated runner has not yet printed meaningful green."""
    settings = settings or get_settings()
    if not bool(getattr(settings, "elite_runner_skip_time_stop_enabled", True)):
        return False
    ctx = trade.entryContext or {}
    assessment = ctx.get("eliteAssessment") or {}
    relax_on = bool(getattr(settings, "elite_failed_launch_relax_enabled", True))
    if isinstance(assessment, dict) and assessment:
        if assessment.get("mustTake"):
            return True
        if assessment.get("legacyBypass"):
            min_score = float(getattr(settings, "elite_trade_min_score", 90.0) or 90.0)
            if float(assessment.get("eliteScore") or 0) + 1e-6 >= min_score:
                return True
            if ctx.get("eliteRunnerExitBundle"):
                return True
            return False
        if relax_on:
            return True
    if not (
        ctx.get("eliteRunnerExitBundle")
        or ctx.get("vBaseFtvRunner")
        or ctx.get("maxProfitCapture")
    ):
        return False
    min_hold = int(
        getattr(settings, "elite_runner_skip_time_stop_min_hold_seconds", 600) or 600
    )
    max_best = float(
        getattr(settings, "elite_runner_skip_time_stop_max_best_points", 3.0) or 3.0
    )
    return hold < min_hold and best <= max_best


def _unproven_building_pad_trade(trade: PaperTrade, *, settings: Any = None) -> bool:
    """BUILDING pad entries without runner bundle — defer stage-trail until real peak."""
    ctx = trade.entryContext or {}
    if ctx.get("eliteRunnerExitBundle") or (
        ctx.get("vBaseFtvRunner") and ctx.get("maxProfitCapture")
    ):
        return False
    tier_u = str(ctx.get("explosionTier") or ctx.get("tier") or "").upper()
    reason = str(ctx.get("entryReason") or "").lower()
    if tier_u == "BUILDING":
        return True
    return "coil_pad" in reason or "pad_ready" in reason


def _failed_launch_thresholds(
    trade: PaperTrade,
    *,
    settings: Any = None,
) -> tuple[int, int, float, float, float]:
    """Return (min_hold, max_hold, max_best, min_loss, max_velocity_3s) for failed_launch."""
    settings = settings or get_settings()
    min_hold = int(
        _cfg_float(settings, "explosion_failed_launch_min_hold_seconds", 15)
    )
    max_hold = int(
        _cfg_float(settings, "explosion_failed_launch_max_hold_seconds", 45)
    )
    max_best = _cfg_float(settings, "explosion_failed_launch_max_best_points", 1.0)
    min_loss = _cfg_float(settings, "explosion_failed_launch_min_loss_points", 1.5)
    max_v = _cfg_float(settings, "explosion_failed_launch_max_velocity_3s", 0.0)
    if _elite_failed_launch_runner(trade, settings=settings):
        max_hold = max(
            max_hold,
            int(getattr(settings, "elite_failed_launch_relaxed_max_hold_seconds", 90) or 90),
        )
        max_best = max(
            max_best,
            float(getattr(settings, "elite_failed_launch_relaxed_max_best_points", 3.0) or 3.0),
        )
        min_loss = max(
            min_loss,
            float(getattr(settings, "elite_failed_launch_relaxed_min_loss_points", 2.5) or 2.5),
        )
        max_v = min(
            max_v,
            float(getattr(settings, "elite_failed_launch_relaxed_max_velocity_3s", -1.0) or -1.0),
        )
    return min_hold, max_hold, max_best, min_loss, max_v


def _failed_launch_premium_not_bullish(trade: PaperTrade, *, settings: Any = None) -> bool:
    """Long CE/PE: scratch only when premium tape is not supporting the long (not bullish)."""
    settings = settings or get_settings()
    if not bool(getattr(settings, "explosion_failed_launch_premium_direction_gate_enabled", True)):
        return True
    ctx = trade.entryContext or {}
    meta = ctx.get("liveEntryScoreMeta") or ctx.get("chartMeta") or {}
    direction = str(meta.get("premiumDirection") or ctx.get("premiumDirection") or "").upper()
    mom5 = meta.get("premiumMomentum5Pct")
    if mom5 is None:
        mom5 = meta.get("premiumMom5Pct")
    try:
        mom5_f = float(mom5) if mom5 is not None else None
    except (TypeError, ValueError):
        mom5_f = None
    min_mom = float(
        getattr(settings, "explosion_failed_launch_min_premium_momentum_5_pct", 0.0) or 0.0
    )
    if direction == "BULLISH" and (mom5_f is None or mom5_f + 1e-6 >= min_mom):
        return False
    return True


def explosion_failed_launch_exit_reason(
    trade: PaperTrade,
    *,
    hold_seconds: float,
    best_points: float,
    pnl_points: float,
    live_velocity_3s: float,
    settings: Any = None,
) -> Optional[str]:
    """After min hold: scratch when premium is falling and tape is not bullish."""
    settings = settings or get_settings()
    if not bool(getattr(settings, "explosion_failed_launch_exit_enabled", False)):
        return None
    if _should_skip_elite_runner_early_exits(trade, settings=settings):
        return None
    min_hold, max_hold, max_best, min_loss, max_v = _failed_launch_thresholds(
        trade, settings=settings
    )
    if not (min_hold <= hold_seconds <= max_hold):
        return None
    if best_points > max_best + 1e-6:
        return None
    if pnl_points > -min_loss + 1e-6:
        return None
    if live_velocity_3s >= max_v - 1e-6:
        return None
    if not _failed_launch_premium_not_bullish(trade, settings=settings):
        return None
    return "explosion_failed_launch"


def _failed_launch_exit_allowed(settings: Any) -> bool:
    if not bool(getattr(settings, "explosion_failed_launch_exit_enabled", False)):
        return False
    if sl_only_loss_exits_enabled(settings):
        return bool(getattr(settings, "explosion_failed_launch_allow_with_sl_only", True))
    return True


# symbol -> last explosion stop timestamp (IST)
_explosion_stop_at: dict[str, datetime] = {}
_explosion_stop_cooldown_sec: dict[str, int] = {}


@dataclass
class ExplosionExitParams:
    stop_points: float
    target_points: float
    trail_arm_points: float
    trail_keep_ratio: float
    micro_target_points: float = 3.0
    adaptive_stop: bool = False  # per-trade plan — no fixed explosion_stop_loss


def default_explosion_exit_params(event_tier: str = "EXPLODING") -> ExplosionExitParams:
    settings = get_settings()
    return ExplosionExitParams(
        stop_points=settings.explosion_initial_stop_points,
        target_points=_target_points(event_tier),
        trail_arm_points=settings.explosion_trail_arm_points,
        trail_keep_ratio=settings.explosion_trail_keep_ratio,
        micro_target_points=3.0,
    )


def explosion_exit_params_from_plan(plan, event_tier: str = "EXPLODING") -> ExplosionExitParams:
    """Map adaptive exit plan onto explosion exit knobs — per-trade SL, no fixed stop."""
    base = default_explosion_exit_params(event_tier)
    return ExplosionExitParams(
        stop_points=plan.stopPoints or base.stop_points,
        target_points=plan.targetPoints or base.target_points,
        trail_arm_points=plan.trailArmPoints or base.trail_arm_points,
        trail_keep_ratio=plan.trailKeepRatio or base.trail_keep_ratio,
        micro_target_points=plan.microTargetPoints or base.micro_target_points,
        adaptive_stop=True,
    )


def _merge_afternoon_capture_exit_params(
    params: ExplosionExitParams,
    event_tier: str,
) -> ExplosionExitParams:
    """Afternoon breakouts use tighter trail arms than chart adaptive plans."""
    from app.engines.morning_premium_capture import afternoon_capture_exit_params

    afternoon = afternoon_capture_exit_params(event_tier)

    def _f(value: Any, default: float) -> float:
        try:
            return float(value)
        except (TypeError, ValueError):
            return default

    return ExplosionExitParams(
        stop_points=min(_f(params.stop_points, 8.0), afternoon.stop_points),
        target_points=min(_f(params.target_points, 18.0), afternoon.target_points),
        trail_arm_points=min(_f(params.trail_arm_points, 10.0), afternoon.trail_arm_points),
        trail_keep_ratio=min(_f(params.trail_keep_ratio, 0.65), afternoon.trail_keep_ratio),
        micro_target_points=min(_f(params.micro_target_points, 3.0), afternoon.micro_target_points),
        adaptive_stop=params.adaptive_stop,
    )


def afternoon_capture_peak_halve_lock_reason(
    trade: PaperTrade,
    *,
    best: float,
    pnl_pts: float,
    hold_seconds: Optional[float] = None,
) -> Optional[str]:
    """Book afternoon momentum when peak profit has halved (₹121 peak → ~₹111 exit)."""
    ctx = trade.entryContext or {}
    if not ctx.get("afternoonCapture"):
        return None
    settings = get_settings()
    if not bool(getattr(settings, "afternoon_capture_peak_halve_lock_enabled", True)):
        return None

    from app.engines.moment_stage_trail import trade_uses_moment_stage_ladder

    if trade_uses_moment_stage_ladder(trade):
        try:
            projected = float(
                ctx.get("projectedMaxTp")
                or ((ctx.get("exitPlan") or {}).get("projectedMaxTp"))
                or 0
            )
        except (TypeError, ValueError):
            projected = 0.0
        skip_tp = float(
            getattr(
                settings,
                "afternoon_capture_peak_halve_skip_stage_ladder_min_projected_tp",
                80.0,
            )
            or 80.0
        )
        if projected >= skip_tp:
            return None

    hold = _hold_seconds(trade) if hold_seconds is None else float(hold_seconds)
    min_hold = float(
        getattr(settings, "afternoon_capture_peak_halve_min_hold_seconds", 120) or 120
    )
    if hold < min_hold:
        return None

    min_best = float(
        getattr(settings, "afternoon_capture_peak_halve_min_best_points", 10.0) or 10.0
    )
    if best < min_best:
        return None
    min_remain = float(
        getattr(settings, "afternoon_capture_peak_halve_min_remain_points", 1.0) or 1.0
    )
    if pnl_pts < min_remain:
        return None
    ratio = float(
        getattr(settings, "afternoon_capture_peak_halve_giveback_ratio", 0.50) or 0.50
    )
    giveback = best - pnl_pts
    if giveback + 1e-9 >= best * ratio:
        return "afternoon_capture_peak_halve_lock"
    return None


def record_explosion_stop(symbol: str, cooldown_seconds: Optional[int] = None) -> None:
    sym = symbol.upper()
    _explosion_stop_at[sym] = datetime.now(IST)
    if cooldown_seconds is not None:
        _explosion_stop_cooldown_sec[sym] = cooldown_seconds
    else:
        _explosion_stop_cooldown_sec.pop(sym, None)


def explosion_in_cooldown(symbol: str) -> bool:
    settings = get_settings()
    ts = _explosion_stop_at.get(symbol.upper())
    if not ts:
        return False
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=IST)
    elapsed = (datetime.now(IST) - ts.astimezone(IST)).total_seconds()
    cooldown = _explosion_stop_cooldown_sec.get(
        symbol.upper(),
        int(_cfg_float(settings, "explosion_reentry_cooldown_seconds", 90)),
    )
    return elapsed < cooldown


def cooldown_remaining_seconds(symbol: str) -> int:
    settings = get_settings()
    ts = _explosion_stop_at.get(symbol.upper())
    if not ts:
        return 0
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=IST)
    elapsed = (datetime.now(IST) - ts.astimezone(IST)).total_seconds()
    cooldown = _explosion_stop_cooldown_sec.get(
        symbol.upper(),
        int(_cfg_float(settings, "explosion_reentry_cooldown_seconds", 90)),
    )
    return max(0, int(cooldown - elapsed))


def check_explosion_entry(
    event: ExplosionEvent,
    trade: SuggestedTrade,
    breadth: Breadth,
    calibration_blocked: bool,
    *,
    index_moment: bool = False,
    chart: Optional[SpotChart] = None,
    snap: Optional[SymbolSnapshot] = None,
    alert: Optional[dict[str, Any]] = None,
) -> tuple[bool, str]:
    """Fast entry on explosion — minimal gates, speed is everything."""
    if calibration_blocked:
        return False, "calibration_block"

    from app.engines.extreme_explosion_moment import is_extreme_explosion_all_in_bypass

    if is_extreme_explosion_all_in_bypass(event=event):
        if explosion_in_cooldown(event.symbol):
            return False, f"explosion_cooldown_{cooldown_remaining_seconds(event.symbol)}s"
        return True, "extreme_all_in_explosion_confirmed"

    # Require chart align — but honor the same capture/structure bypasses as
    # chart_blocks_explosion_side later (afternoon / all-day / premium-led / local-base).
    settings = get_settings()
    from app.engines.early_radar_pad_capture import alert_has_early_radar_pad_capture

    early_pad = isinstance(alert, dict) and alert_has_early_radar_pad_capture(alert)
    early_ict_ok = _ict_flat_vertical_entry_ok(event, snap, alert=alert) or early_pad
    if bool(getattr(settings, "explosion_require_chart_align_enabled", True)):
        from app.engines.spot_direction import side_aligned_with_chart

        align_chart = chart or (getattr(snap, "spotChart", None) if snap is not None else None)
        if align_chart is not None and not side_aligned_with_chart(event.side, align_chart):
            from app.engines.local_base_chart_bypass import local_base_ichimoku_chart_bypass
            from app.engines.morning_premium_capture import (
                afternoon_capture_skips_chart_block,
                is_all_day_explosion_event,
                premium_led_explosion_bypass,
            )

            breadth_bias = (breadth.bias or "NEUTRAL") if breadth else "NEUTRAL"
            premium_bypass = premium_led_explosion_bypass(
                event, align_chart, breadth_bias, snap=snap,
            )
            local_ichi_bypass = (
                local_base_ichimoku_chart_bypass(
                    event.side, snap, event=event, alert=alert,
                )
                if snap is not None
                else False
            )
            if not (
                premium_bypass
                or local_ichi_bypass
                or early_ict_ok
                or early_pad
                or afternoon_capture_skips_chart_block(event, align_chart)
                or is_all_day_explosion_event(event, chart=align_chart)
            ):
                return False, "explosion_requires_chart_align"

    if snap is not None:
        from app.engines.aligned_side_guard import breadth_hard_blocks_side
        from app.engines.morning_premium_capture import counter_trend_entry_allowed

        bias = (snap.breadth.bias if snap.breadth else breadth.bias or "NEUTRAL") or "NEUTRAL"
        hard_blocked, hard_reason = breadth_hard_blocks_side(
            event.side, bias, event=event, snap=snap, alert=alert,
        )
        if hard_blocked:
            return False, hard_reason
        if not counter_trend_entry_allowed(
            event.side,
            snap,
            explosion_event=event,
            alert=alert if isinstance(alert, dict) else None,
        ):
            return False, "counter_trend_requires_elite"

    if snap is not None:
        from app.engines.expiry_day_guards import check_expiry_explosion_open_block

        blocked, reason = check_expiry_explosion_open_block(
            snap=snap,
            tier=event.tier,
            side=event.side,
            breadth=breadth,
            alert=alert if isinstance(alert, dict) else None,
        )
        if blocked:
            return False, reason

    if explosion_in_cooldown(event.symbol):
        return False, f"explosion_cooldown_{cooldown_remaining_seconds(event.symbol)}s"

    if event.tier not in ("EXPLODING", "ELITE"):
        from app.engines.morning_premium_capture import is_premium_capture_event

        if is_premium_capture_event(event, chart=chart):
            pass  # premium-capture BUILDING continues through remaining gates
        elif early_ict_ok or early_pad:
            pass  # confirmed first-lift, elite-build ICT flat→vertical, or early pad FTV
        else:
            return False, f"tier_{event.tier}_not_tradeable"

    if isinstance(alert, dict):
        from app.engines.early_radar_pad_capture import building_coil_pad_live_blocked

        coil_blocked, coil_reason = building_coil_pad_live_blocked(alert)
        if coil_blocked:
            return False, coil_reason

    from app.engines.morning_premium_capture import is_afternoon_capture_event

    if (
        not early_ict_ok
        and not early_pad
        and event.velocity_3s < 2.0
        and event.velocity_9s < 3.0
    ):
        open_move = float(getattr(event, "daily_move_pct", 0) or 0)
        open_min = float(getattr(get_settings(), "open_premium_min_move_pct", 25.0) or 25.0)
        if not is_afternoon_capture_event(event, chart=chart) and open_move < open_min:
            return False, "velocity_too_low"

    from app.engines.rally_capture import (
        breadth_blocks_explosion_side,
        chart_blocks_explosion_side,
        cross_side_chase_blocked,
        explosion_exhausted,
        index_pin_blocks_put_explosion,
    )
    from app.engines.morning_premium_capture import (
        afternoon_capture_skips_chart_block,
        is_all_day_explosion_event,
        is_premium_capture_event,
        premium_led_explosion_bypass,
    )

    breadth_bias = (breadth.bias or "NEUTRAL") if breadth else "NEUTRAL"
    from app.engines.aligned_side_guard import breadth_hard_blocks_side

    hard_blocked, hard_reason = breadth_hard_blocks_side(
        event.side, breadth_bias, event=event, snap=snap, alert=alert,
    )
    if hard_blocked:
        return False, hard_reason

    premium_bypass = premium_led_explosion_bypass(event, chart, breadth_bias, snap=snap)

    blocked, reason = breadth_blocks_explosion_side(
        event.side, breadth.bias, event.tier, event=event, snap=snap,
    )
    if blocked and not premium_bypass and not early_pad:
        return False, reason

    if snap is not None:
        blocked, reason = index_pin_blocks_put_explosion(event, snap)
        if blocked and not premium_bypass:
            return False, reason

    from app.engines.local_base_chart_bypass import local_base_ichimoku_chart_bypass

    local_ichi_bypass = local_base_ichimoku_chart_bypass(
        event.side, snap, event=event, alert=alert if isinstance(alert, dict) else None,
    )
    blocked, reason = chart_blocks_explosion_side(
        event.side, chart, event.tier, event=event, breadth_bias=breadth_bias, snap=snap,
        alert=alert if isinstance(alert, dict) else None,
    )
    if (
        blocked
        and not premium_bypass
        and not local_ichi_bypass
        and not early_ict_ok
        and not early_pad
        and not afternoon_capture_skips_chart_block(event, chart)
    ):
        if not is_all_day_explosion_event(event, chart=chart):
            return False, reason

    blocked, reason = explosion_exhausted(event)
    if blocked:
        return False, reason

    from app.engines.explosion_entry_guards import (
        explosion_entry_window_blocked,
        live_explosion_confirmation_blocked,
        tier_promotion_pad_chase_blocked,
    )
    from app.engines.ict_breakout_monitor import (
        analyze_explosion_event_ict,
        first_lift_entry_ready,
    )

    # Analyze from event even when snap is missing — event carries move/velocity/tier
    # needed for ICT structure. Skipping analyze when snap is None falsely blocked
    # BUILDING+ICT flat→vertical entries (no structure → no_ict_structure_confirmation).
    ict_live = analyze_explosion_event_ict(event, snap)
    first_lift_ready = first_lift_entry_ready(
        snap=snap,
        event=event,
        ict=ict_live,
        alert=alert if isinstance(alert, dict) else None,
    )
    from app.engines.elite_never_block import elite_must_take_bypass_allowed

    must_take = elite_must_take_bypass_allowed(
        event=event,
        snap=snap,
        ict=ict_live,
        alert=alert if isinstance(alert, dict) else None,
    )
    # Flat→vertical ELITE/EXPLODING/BUILDING — require GainzAlgo-style break-P.
    if (
        bool(getattr(ict_live, "flat_then_vertical", False))
        and not first_lift_ready
    ):
        from app.engines.smart_ichimoku import ichimoku_break_supports_side

        ichi_ok, ichi_reason = ichimoku_break_supports_side(
            event.side, snap, require_confirmed=True,
        )
        if not ichi_ok:
            return False, ichi_reason
    from app.engines.advanced_indicators import squeeze_early_base_active
    from app.engines.bullish_local_base import bullish_local_base_prediction

    bullish_base = bullish_local_base_prediction(snap, event, ict_live)

    window_blocked, window_reason = explosion_entry_window_blocked(
        event, ict=ict_live, top_must_take=must_take,
        squeeze_early_base=squeeze_early_base_active(event, snap),
        bullish_local_base=bool(bullish_base.get("active")),
        alert=alert if isinstance(alert, dict) else None,
    )
    if window_blocked and not first_lift_ready and not early_pad:
        return False, window_reason
    chase_blocked, chase_reason = tier_promotion_pad_chase_blocked(
        event,
        ict=ict_live,
        alert=alert if isinstance(alert, dict) else None,
    )
    if chase_blocked and not first_lift_ready and not early_pad:
        return False, chase_reason
    live_blocked, live_reason = live_explosion_confirmation_blocked(
        event,
        ict=ict_live,
        alert=alert if isinstance(alert, dict) else None,
        premium_capture=is_premium_capture_event(event, chart=chart),
        snap=snap,
    )
    if live_blocked and not must_take and not first_lift_ready and not early_pad:
        return False, live_reason

    from app.engines.entry_timing import assess_entry_timing, timing_blocks_entry

    timing = assess_entry_timing(
        event,
        ict=ict_live,
        snap=snap,
        premium_capture=is_premium_capture_event(event, chart=chart),
    )
    timing_blocked, timing_reason = timing_blocks_entry(timing)
    if (
        timing_blocked
        and not must_take
        and not early_pad
        and not (
            first_lift_ready
            and bool(
                getattr(
                    settings,
                    "first_lift_bypasses_cold_timing_enabled",
                    True,
                )
            )
        )
    ):
        return False, timing_reason

    from app.engines.chop_day_guards import neutral_breadth_blocks_entry

    score = max(event.explosion_score, trade.tqs or 0, trade.confidence or 0)
    if snap is not None:
        from app.engines.expiry_day_guards import is_symbol_expiry_day

        if is_symbol_expiry_day(snap):
            label = str((snap.psychology or {}).get("label", "NEUTRAL")).upper()
            if label in ("CAUTION", "FEAR") and event.tier != "ELITE":
                return False, f"expiry_psychology_block_{label.lower()}"
            settings = get_settings()
            if (breadth.bias or "NEUTRAL").upper() == "NEUTRAL" and score < settings.expiry_min_rank_score:
                return False, f"expiry_neutral_breadth_below_{settings.expiry_min_rank_score:.0f}"
            from app.engines.symbol_cooldown import side_aligned_with_breadth

            if settings.expiry_counter_breadth_elite_only:
                side_val = event.side.value if hasattr(event.side, "value") else str(event.side).upper()
                if not side_aligned_with_breadth(side_val, breadth.bias) and event.tier != "ELITE":
                    if not (premium_bypass and event.tier in ("EXPLODING", "ELITE", "BUILDING")):
                        return False, "expiry_counter_breadth_elite_only"

    # The strict first-lift proof already requires a measured 15–25% local pad,
    # quality, sustained premium heat, volume and a live side-specific index turn.
    # Do not wait for neutral breadth, a lagging cloud/chart flip or a 2% velocity
    # threshold after those stronger early facts have passed. Expiry safety above,
    # chase/window, live confirmation and cooldown checks still apply.
    if first_lift_ready:
        return True, "first_lift_local_base_confirmed"
    if early_pad:
        return True, "early_radar_pad_ftv_confirmed"

    blocked, nb_reason = neutral_breadth_blocks_entry(
        breadth.bias,
        score,
        event.velocity_3s,
        explosion=True,
        volume_surge=event.volume_surge,
    )
    if blocked and not index_moment:
        return False, nb_reason

    from app.engines.chop_day_guards import in_momentum_rally_window

    if in_momentum_rally_window() and event.tier == "EXPLODING" and event.velocity_3s < 2.0:
        return False, "explosion_wait_velocity"

    from app.engines.spot_direction import chart_blocks_side

    expiry_chart_bypass = False
    if snap is not None:
        from app.engines.aligned_explosion_bypass import expiry_chart_bypass_for_event

        expiry_chart_bypass = expiry_chart_bypass_for_event(event, snap)

    afternoon_chart_skip = afternoon_capture_skips_chart_block(event, chart)
    all_day_capture = is_all_day_explosion_event(event, chart=chart)

    blocked_chart, chart_reason = chart_blocks_side(
        event.side,
        chart,
        trade_score=score,
        momentum_surge=index_moment,
        premium_led_bypass=premium_bypass or afternoon_chart_skip or all_day_capture,
        expiry_explosion_bypass=expiry_chart_bypass,
    )
    # Aug6 hard-counter-trend may ignore premium_led_bypass inside chart_blocks_side;
    # still allow intentional afternoon / all-day / premium-led capture paths here.
    if (
        blocked_chart
        and not afternoon_chart_skip
        and not premium_bypass
        and not all_day_capture
        and not first_lift_ready
    ):
        return False, chart_reason

    if event.tier == "ELITE":
        return True, "elite_explosion" if not premium_bypass else "premium_led_elite_explosion"

    settings = get_settings()
    min_score = settings.aggressive_min_explosion_score
    open_move = float(getattr(event, "daily_move_pct", 0) or 0)
    session_move_min = _cfg_float(settings, "all_day_explosion_session_move_min_pct", 40.0)
    if open_move >= session_move_min:
        min_score = min(min_score, _cfg_float(settings, "all_day_explosion_min_score", 38.0))

    if event.tier == "EXPLODING" and event.explosion_score >= min_score:
        return True, "explosion_confirmed" if not premium_bypass else "premium_led_explosion_confirmed"

    if event.tier == "BUILDING" and event.explosion_score >= min_score:
        ict_flat_ok = _ict_flat_vertical_entry_ok(event, snap, alert=alert)
        if (
            is_all_day_explosion_event(event, chart=chart)
            or is_premium_capture_event(event, chart=chart)
            or ict_flat_ok
        ):
            return True, (
                "ict_building_flat_vertical"
                if ict_flat_ok
                else ("building_explosion_confirmed" if not premium_bypass else "premium_led_building_confirmed")
            )

    if event.velocity_3s >= 3.0 and event.volume_surge >= 1.5:
        return True, "early_explosion"

    if is_premium_capture_event(event, chart=chart):
        return True, "premium_capture_confirmed"

    return False, "not_confirmed"


def compute_explosion_lots(event: ExplosionEvent, tqs: float, premium: float) -> int:
    """Size explosion trades at 85% capital max — same as compute_lots."""
    lots = compute_lots(
        event.symbol,
        premium,
        stop_points=get_settings().explosion_initial_stop_points,
        tqs=tqs,
        strategy_type=StrategyType.EXPLOSIVE,
        confidence=event.explosion_score,
        tier=event.tier,
    )
    return cap_explosion_lots(lots, premium)


def cap_explosion_lots(lots: int, premium: float) -> int:
    settings = get_settings()
    from app.engines.capital_allocator import executed_entry_always_max_lots_enabled

    if executed_entry_always_max_lots_enabled(settings):
        return int(lots)
    if premium > settings.explosion_high_premium_threshold_inr:
        return min(lots, settings.explosion_high_premium_lot_cap)
    if premium <= settings.expiry_cheap_premium_threshold_inr:
        return min(lots, settings.expiry_cheap_premium_lot_cap)
    return lots


def expiry_session_lot_cap(
    lots: int,
    premium: float,
    symbol_tqs: float,
    snapshots: dict[str, SymbolSnapshot],
) -> int:
    """Cap oversized lot counts on cheap premiums / low TQS during expiry sessions."""
    from app.engines.expiry_day_guards import is_expiry_session

    settings = get_settings()
    if not settings.expiry_day_guards_enabled or not is_expiry_session(snapshots):
        return lots
    if premium <= settings.expiry_cheap_premium_threshold_inr:
        lots = min(lots, settings.expiry_cheap_premium_lot_cap)
    if float(symbol_tqs or 0) < settings.expiry_low_tqs_lot_cap_tqs:
        lots = min(lots, settings.expiry_low_tqs_lot_cap)
    return lots


def _hold_seconds(trade: PaperTrade) -> float:
    opened = trade.openedAt
    if opened.tzinfo is None:
        opened = opened.replace(tzinfo=IST)
    return (datetime.now(IST) - opened.astimezone(IST)).total_seconds()


def _seconds_since_peak(trade: PaperTrade) -> Optional[float]:
    """Age of the last new high. None when the trade never stamped a peak time."""
    peak_at = getattr(trade, "maxLtpAt", None)
    if peak_at is None:
        raw = (trade.entryContext or {}).get("maxLtpAt")
        if isinstance(raw, str) and raw:
            try:
                peak_at = datetime.fromisoformat(raw)
            except ValueError:
                peak_at = None
    if peak_at is None or not isinstance(peak_at, datetime):
        return None
    if peak_at.tzinfo is None:
        peak_at = peak_at.replace(tzinfo=IST)
    return (datetime.now(IST) - peak_at.astimezone(IST)).total_seconds()


def _green_profit_hold_ready(
    trade: PaperTrade,
    hold_seconds: float,
    settings: Any,
) -> bool:
    """True once a winner has been open long enough and the high is no longer fresh."""
    if hold_seconds < _cfg_float(settings, "unified_profit_ladder_min_hold_seconds", 180.0):
        return False
    min_after_peak = _cfg_float(
        settings, "unified_profit_ladder_min_seconds_after_peak", 180.0
    )
    if min_after_peak <= 0:
        return True
    since_peak = _seconds_since_peak(trade)
    if since_peak is None:
        return True
    return since_peak + 1e-6 >= min_after_peak


def _falling_under_profit_floor(pnl_pts: float, floor_pts: float, live_v3: float) -> bool:
    """True when price is at or under the 75% line and the tick is falling."""
    return live_v3 < 0 and pnl_pts <= floor_pts + 1e-6


def _profit_floor_exit_ready(
    trade: PaperTrade,
    hold_seconds: float,
    settings: Any,
    *,
    falling_under: bool,
) -> bool:
    """A fall through the 75% line can sell before the full three-minute wait.

    The short clock still skips a dip a few seconds after the high. A flat or
    rising print keeps the normal hold.
    """
    if not falling_under:
        return _green_profit_hold_ready(trade, hold_seconds, settings)
    min_hold = _cfg_float(settings, "unified_profit_ladder_fall_min_hold_seconds", 60.0)
    if hold_seconds < min_hold:
        return False
    min_after = _cfg_float(
        settings, "unified_profit_ladder_fall_min_seconds_after_peak", 45.0
    )
    ctx = trade.entryContext or {}
    plan = ctx.get("exitPlan") or {}
    projected = float(ctx.get("projectedMaxTp") or plan.get("projectedMaxTp") or 0)
    stage = float(ctx.get("stageSize") or plan.get("stageSize") or 0)
    if (
        bool(ctx.get("maxProfitCapture"))
        and projected
        + 1e-6
        >= _cfg_float(
            settings, "stage_runner_defer_unified_peak_keep_min_projected_tp", 1200.0
        )
        and stage > 0
    ):
        from app.engines.moment_stage_trail import _local_observed_best

        if _local_observed_best(trade, 0) + 1e-6 < stage:
            min_after = max(
                min_after,
                _cfg_float(
                    settings, "stage_runner_pre_stage_fall_min_seconds_after_peak", 120.0
                ),
            )
    if min_after <= 0:
        return True
    since_peak = _seconds_since_peak(trade)
    if since_peak is None:
        return True
    return since_peak + 1e-6 >= min_after


def _profit_floor_touch_sell(
    pnl_pts: float,
    floor_pts: float,
    live_v3: float,
    settings: Any,
) -> bool:
    """True when price should leave the 75% line.

    A falling tick at or under the line sells, including a print already well
    through it. Oct 21 SENSEX 73400 PE peaked at 388 and the hole-hold rode
    that fall into the loss stop. A flat or rising print sells only while it
    is still within ``unified_profit_ladder_floor_touch_points`` of the line.
    """
    if pnl_pts > floor_pts + 1e-6:
        return False
    if live_v3 < 0:
        return True
    touch = max(0.0, _cfg_float(settings, "unified_profit_ladder_floor_touch_points", 2.0))
    if pnl_pts < floor_pts - touch - 1e-6:
        return False
    return live_v3 <= 0


def _armed_base_expires_at_iso(trade: PaperTrade) -> str:
    ctx = trade.entryContext or {}
    iso = str(ctx.get("armedBaseExpiresAt") or "")
    if iso:
        return iso
    ict_meta = ctx.get("ictCaptureMeta") or {}
    if isinstance(ict_meta, dict):
        ict = ict_meta.get("ict") or {}
        if isinstance(ict, dict):
            return str(ict.get("armedBaseExpiresAt") or "")
    return ""


def _armed_base_thesis_expired(trade: PaperTrade, *, grace_seconds: float = 0.0) -> bool:
    iso = _armed_base_expires_at_iso(trade)
    if not iso:
        return False
    try:
        expires = datetime.fromisoformat(iso.replace("Z", "+00:00"))
        if expires.tzinfo is None:
            expires = expires.replace(tzinfo=IST)
        now = datetime.now(IST)
        return now >= expires + timedelta(seconds=max(0.0, grace_seconds))
    except (TypeError, ValueError):
        return False


def _target_points(event_tier: str) -> float:
    settings = get_settings()
    if event_tier == "ELITE":
        return settings.explosion_target_elite
    return settings.explosion_target_standard


def _trail_floor_pts(
    trade: PaperTrade,
    best: float,
    settings,
    *,
    trail_arm_points: Optional[float] = None,
    keep_ratio_override: Optional[float] = None,
) -> Optional[float]:
    """Trailing floor in PnL points — arms only after minimum profit."""
    from app.engines.trail_engine import ratcheting_trail_floor

    from app.engines.ict_breakout_monitor import ict_trail_arm_multiplier

    arm = trail_arm_points if trail_arm_points is not None else _cfg_float(settings, "explosion_trail_arm_points", 10.0)
    arm *= ict_trail_arm_multiplier(trade)
    keep_ratio = (
        keep_ratio_override
        if keep_ratio_override is not None
        else _cfg_float(settings, "explosion_trail_keep_ratio", 0.65)
    )
    return ratcheting_trail_floor(
        trade,
        best,
        arm_points=arm,
        keep_ratio=keep_ratio,
        step_points=_cfg_float(settings, "explosion_trail_step_points", 2.0),
        tight_arm=_cfg_float(settings, "explosion_trail_tight_arm", 999.0),
        tight_points=_cfg_float(settings, "explosion_trail_tight_points", 0.0),
        floor_key="explosionTrailFloorPts",
        best_key="explosionBestPts",
    )


def _defer_explosion_trail_while_continuing(
    trade: PaperTrade,
    *,
    best: float,
    pnl_pts: float,
    live_v: float,
    projected_max: float,
    stage_ladder: bool,
    max_profit: bool,
    settings,
) -> bool:
    """Hold through a green trail tick while the vertical is still expanding.

    Never defer into/through a loss. Near the projected ceiling, allow the trail
    to bank. Peak-capture / hard SL still cut dying moves when heat dies.
    """
    if pnl_pts <= 0:
        return False
    if not bool(getattr(settings, "explosion_trail_hot_defer_enabled", True)):
        return False
    if (trade.entryContext or {}).get("afternoonCapture"):
        return False
    if not (stage_ladder or max_profit):
        return False
    from app.engines.moment_stage_trail import defer_pre_stage_runner_trail_exits

    hot_min = _cfg_float(settings, "moment_stage_hot_hold_velocity_3s", 2.5)
    if defer_pre_stage_runner_trail_exits(trade, best, settings=settings):
        hot_min = min(
            hot_min,
            _cfg_float(settings, "stage_runner_pre_stage_hot_defer_min_velocity_3s", 1.0),
        )
    if live_v < hot_min:
        return False
    if projected_max > 0:
        frac = _cfg_float(settings, "moment_stage_extend_trigger_frac", 0.92)
        if best >= projected_max * frac:
            return False
    return True


def _chart_aligned_with_trade(trade: PaperTrade) -> bool:
    """CALL+BULLISH or PUT+BEARISH — snapshot scan chart or entry execution chart."""
    from app.engines.bullish_hold import direction_aligned_with_breadth

    if direction_aligned_with_breadth(trade):
        return True
    ctx = trade.entryContext or {}
    exec_chart = (ctx.get("executionChart") or {}).get("indexChart") or {}
    snap_chart = (ctx.get("executionChart") or {}).get("snapshotChart") or {}
    for chart in (snap_chart, exec_chart):
        direction = str(chart.get("direction", "NEUTRAL")).upper()
        if trade.side == Side.CALL and direction == "BULLISH":
            return True
        if trade.side == Side.PUT and direction == "BEARISH":
            return True
    return False


def _should_skip_no_progress(trade: PaperTrade, settings) -> bool:
    """Bullish/directional holds can grind for minutes before premium expands."""
    if not settings.explosion_no_progress_enabled:
        return True
    if not settings.explosion_no_progress_skip_when_aligned:
        return False
    from app.engines.bullish_hold import direction_aligned_with_breadth

    if direction_aligned_with_breadth(trade) or _chart_aligned_with_trade(trade):
        return True
    ctx = trade.entryContext or {}
    if ctx.get("extremeAllInBypass"):
        return True
    from app.engines.explosion_entry_guards import is_faded_rip_caution_trade

    if is_faded_rip_caution_trade(trade):
        return False
    if (
        ctx.get("ictFirstLift")
        or ctx.get("firstLiftCapture")
        or ctx.get("ictMegaRip")
        or ctx.get("goodDayIctCapture")
        or ctx.get("allDayIctCapture")
        or ctx.get("maxProfitCapture")
        or ctx.get("ictFlatThenVertical")
        or ctx.get("defensiveBaseRip")
    ):
        return True
    edge = ctx.get("edgeScore") or {}
    if edge.get("letRunners"):
        return True
    return False


def _adaptive_stop_min_hold(trade: PaperTrade, settings) -> int:
    """Minimum hold before adaptive SL — longer when chart/breadth support the trade."""
    from app.engines.confidence_hold import chart_confidence_for_trade, is_confidence_runner_hold

    if near_expiry_price_stop_active(trade, settings=settings):
        return int(_near_expiry_price_stop_min_hold(trade, settings=settings))
    base = settings.explosion_stop_min_hold_seconds
    executed_min = _executed_entry_min_hold_before_loss(trade, settings=settings)
    if executed_min > 0:
        base = max(base, executed_min)
    elevated = _cfg_float(settings, "chart_confidence_elevated_threshold", 56.9)
    if is_confidence_runner_hold(trade):
        conf = chart_confidence_for_trade(trade)
        if conf >= elevated:
            return max(base, 90)
        return max(base, 60)

    chart_conf = chart_confidence_for_trade(trade)
    from app.engines.bullish_hold import direction_aligned_with_breadth

    min_conf = _cfg_float(settings, "all_day_min_chart_confidence", 48.2)
    if direction_aligned_with_breadth(trade) and chart_conf >= min_conf:
        return max(base, 45)
    if chart_conf >= elevated:
        return max(base, 35)
    return base


def _effective_stop_points(trade: PaperTrade, stop_points: float) -> float:
    """Chart-tuned SL from exit plan.

    Confidence may widen thin legacy stops, but must NOT stack multipliers on top
    of an already-calculated local-support / natural SL (Jul30 77700: 40×1.4→56).
    Entry stop is always the hard ceiling.
    """
    from app.engines.confidence_hold import (
        chart_confidence_for_trade,
        confidence_hold_stop_multiplier,
    )

    settings = get_settings()
    ctx = trade.entryContext or {}
    plan = ctx.get("exitPlan") or {}
    plan_stop = float(plan.get("stopPoints") or 0)
    entry_stop = float(plan.get("entryStopPoints") or 0)
    natural = float(plan.get("naturalStopPoints") or plan.get("localSupportStopPoints") or 0)
    base = plan_stop if plan_stop > 0 else stop_points

    # Already at calculated support/natural — do not widen further with conf mult.
    calculated = natural > 0 or bool(plan.get("localSupportStopPoints"))
    if calculated:
        capped = base
        if entry_stop > 0:
            capped = min(capped, entry_stop)
        return round(max(0.0, capped), 2)

    mult = confidence_hold_stop_multiplier(trade)
    conf = chart_confidence_for_trade(trade)
    elevated = _cfg_float(settings, "chart_confidence_elevated_threshold", 56.9)
    if conf >= elevated:
        mult = max(mult, 1.4)
    elif conf >= _cfg_float(settings, "all_day_min_chart_confidence", 48.2):
        mult = max(mult, 1.2)
    widened = base * mult
    if entry_stop > 0:
        widened = min(widened, entry_stop)
    return round(widened, 2)


def _defer_adaptive_stop(
    trade: PaperTrade,
    best: float,
    hold: float,
    settings,
    *,
    pnl_pts: float = 0.0,
    stop_floor: float = 0.0,
) -> bool:
    """Defer adaptive SL while high-confidence trade works toward chart TP."""
    # Base-rip runners get a short never-green grace with a wider floor so a
    # brief dip after entry (Jul23 76300 PE) does not kill the rip at best=0.
    runner = _is_base_rip_runner_trade(trade)
    grace_s = _cfg_float(settings, "base_rip_never_green_grace_seconds", 150.0)
    grace_mult = _cfg_float(settings, "base_rip_never_green_stop_mult", 2.0)
    hard_floor = float(stop_floor or 0)
    if runner and best <= 0 and hold < grace_s and hard_floor > 0:
        hard_floor = hard_floor * grace_mult

    if hard_floor > 0 and pnl_pts <= -hard_floor:
        return False
    if near_expiry_price_stop_active(trade, settings=settings):
        breach = float(
            getattr(settings, "near_expiry_price_stop_breach_ratio", 1.0) or 1.0
        )
        threshold = hard_floor * breach if hard_floor > 0 else 0.0
        min_hold = _near_expiry_price_stop_min_hold(trade, settings=settings)
        if threshold > 0 and pnl_pts <= -threshold and hold >= min_hold:
            return False
    if bool(getattr(settings, "peak_keep_block_adaptive_stop_defer", True)):
        min_best = _cfg_float(settings, "peak_velocity_reversal_min_best_points", 8.0)
        if best >= min_best:
            keep = _cfg_float(settings, "peak_velocity_reversal_keep_ratio", 0.75)
            floor_pts = best * min(0.95, max(0.5, keep))
            if pnl_pts <= floor_pts + 1e-6:
                return False
    # Never defer a never-green loser — except ICT/HC base-rip grace and executed min-hold.
    if best <= 0 and pnl_pts < 0:
        if near_expiry_price_stop_active(trade, settings=settings):
            min_hold = _near_expiry_price_stop_min_hold(trade, settings=settings)
            if hold < min_hold:
                return True
            return False
        min_loss_hold = _executed_entry_min_hold_before_loss(trade, settings=settings)
        if min_loss_hold > 0 and hold < min_loss_hold:
            return True
        mid_rip_grace = _cfg_float(settings, "mid_rip_never_green_grace_seconds", 600.0)
        if _is_mid_rip_elite_trade(trade, settings=settings) and hold < mid_rip_grace:
            return True
        if runner and hold < grace_s:
            return True
        return False
    from app.engines.confidence_hold import (
        hold_until_target_active,
        is_confidence_runner_hold,
        chart_confidence_for_trade,
    )
    from app.engines.bullish_hold import direction_aligned_with_breadth
    from app.engines.explosion_entry_guards import is_faded_rip_caution_trade

    if is_faded_rip_caution_trade(trade):
        return False

    if hold_until_target_active(trade, best):
        return True

    if not is_confidence_runner_hold(trade):
        chart_conf = chart_confidence_for_trade(trade)
        if not direction_aligned_with_breadth(trade):
            return False
        if chart_conf < _cfg_float(settings, "all_day_min_chart_confidence", 48.2):
            return False
        if best < 5.0 and hold < 60:
            return True
        if best < 3.0 and hold < 45:
            return True
    return False


def _no_progress_limit_seconds(trade: PaperTrade, settings) -> int:
    """How long to wait before no-progress exit — longer on aligned bullish holds."""
    if not settings.explosion_no_progress_enabled:
        return 999_999
    from app.engines.bullish_hold import direction_aligned_with_breadth
    from app.engines.ict_breakout_monitor import ict_no_progress_seconds

    ict_limit = ict_no_progress_seconds(trade, settings)
    if ict_limit != settings.explosion_no_progress_seconds:
        return ict_limit
    if direction_aligned_with_breadth(trade) or _chart_aligned_with_trade(trade):
        return settings.explosion_no_progress_aligned_seconds
    ctx = trade.entryContext or {}
    if float(ctx.get("selectionScore") or 0) >= 80:
        return int(settings.explosion_no_progress_seconds * 1.5)
    return settings.explosion_no_progress_seconds


def _peak_fade_bullish_continuation(
    trade: PaperTrade,
    *,
    pnl_pts: float,
    settings: Any,
) -> bool:
    """True when live analysis still supports holding a healthy pullback.

    Chart/breadth bullish alone is NOT enough — options often die while the
    index chart stays bullish. Require aligned direction + live heat, and that
    we still have meaningful remaining green (not almost back to entry).
    """
    if not getattr(settings, "explosion_peak_fade_defer_when_bullish", True):
        return False
    ctx = trade.entryContext or {}
    from app.engines.modest_peak_mode import trade_uses_modest_peak_mode

    if (
        trade_uses_modest_peak_mode(trade)
        and bool(getattr(settings, "modest_peak_tighten_peak_fade_defer", True))
    ):
        return False
    min_remain = float(
        getattr(settings, "explosion_peak_fade_bullish_min_remain_points", 3.0) or 3.0
    )
    if pnl_pts < min_remain:
        return False

    from app.engines.bullish_hold import direction_aligned_with_breadth

    aligned = direction_aligned_with_breadth(trade) or _chart_aligned_with_trade(trade)
    if not aligned:
        return False

    ctx = trade.entryContext or {}
    # Live premium velocity if present on context; else treat as not hot.
    live_v3 = float(
        ctx.get("liveVelocity3s")
        or ctx.get("velocity3s")
        or ctx.get("entryVelocity3s")
        or 0
    )
    # Prefer freshest chart premium momentum when execution chart is attached.
    exec_chart = ctx.get("executionChart") or {}
    prem_chart = exec_chart.get("premiumChart") or ctx.get("premiumChart") or {}
    try:
        mom = float(prem_chart.get("momentum3Pct") or prem_chart.get("momentum5Pct") or 0)
    except (TypeError, ValueError):
        mom = 0.0
    min_v3 = float(
        getattr(settings, "explosion_peak_fade_bullish_min_velocity_3s", 1.5) or 1.5
    )
    # Still expanding / not dead → allow bullish pullback hold.
    return live_v3 >= min_v3 or mom >= 0.8


def _live_premium_heat(trade: PaperTrade, *, live_velocity_3s: float = 0.0) -> tuple[float, float]:
    """Return (live_v3, premium_mom_pct) for rollover detection."""
    ctx = trade.entryContext or {}
    live_v3 = float(
        live_velocity_3s
        or ctx.get("liveVelocity3s")
        or ctx.get("velocity3s")
        or 0
    )
    exec_chart = ctx.get("executionChart") or {}
    prem_chart = exec_chart.get("premiumChart") or ctx.get("premiumChart") or {}
    try:
        mom = float(prem_chart.get("momentum3Pct") or prem_chart.get("momentum5Pct") or 0)
    except (TypeError, ValueError):
        mom = 0.0
    return live_v3, mom


def _premium_rolling_over(
    trade: PaperTrade,
    *,
    settings: Any,
    live_velocity_3s: float = 0.0,
) -> bool:
    """True when live premium heat is dying — safe to capture near the peak.

    Hot velocity vetoes capture so still-expanding rips are not forced out.
    Cold velocity + flat/negative mom confirms rollover.
    """
    live_v3, mom = _live_premium_heat(trade, live_velocity_3s=live_velocity_3s)
    max_v3 = float(
        getattr(settings, "explosion_peak_capture_max_live_velocity_3s", 1.0) or 1.0
    )
    max_mom = float(
        getattr(settings, "explosion_peak_capture_max_premium_mom_pct", 0.15) or 0.15
    )
    if live_v3 > max_v3:
        return False
    return mom <= max_mom


def _near_base_top_runner(trade: PaperTrade) -> bool:
    """True when this trade entered very near its local base on a top tier — the base
    rip is still ahead, so soft profit-locks should wait for a bigger peak."""
    settings = get_settings()
    if not getattr(settings, "explosion_near_base_hold_enabled", True):
        return False
    ctx = trade.entryContext or {}
    rel = ctx.get("localBaseBaseRelPct")
    if rel is None:
        return False
    try:
        rel = float(rel)
    except (TypeError, ValueError):
        return False
    max_rel = float(
        getattr(settings, "explosion_near_base_hold_max_entry_rel_pct", 20.0) or 20.0
    )
    # ICT flat→vertical / max-profit: hold further into the pad toward max TP.
    ict_max = bool(
        ctx.get("ictFirstLift")
        or ctx.get("firstLiftCapture")
        or ctx.get("ictFlatThenVertical")
        or ctx.get("maxProfitCapture")
        or ctx.get("defensiveBaseRip")
        or ctx.get("vBaseFtvRunner")
    )
    if ict_max:
        max_rel = max(
            max_rel,
            float(
                getattr(settings, "explosion_near_base_hold_ict_max_entry_rel_pct", 40.0)
                or 40.0
            ),
        )
    if rel <= 0 or rel > max_rel:
        return False
    # True protective psychology overrides the hold. OVERCONFIDENCE must NOT —
    # it often prints on strong ICT winners and was disabling the hold on Aug6
    # SENSEX 78700 CE (14.5% off base → soft-locked +6.5 before LTP 460).
    psych = str(ctx.get("psychologyLabel") or ctx.get("psychology") or "").upper()
    if psych in ("CAUTION", "FEAR") or str(
        ctx.get("psychologyExitBias") or ""
    ).upper() in ("PROTECT", "TIGHT_STOPS"):
        return False
    tier = str(ctx.get("explosionTier") or ctx.get("tier") or "").upper()
    if tier in ("ELITE", "EXPLODING") or ict_max:
        return True
    from app.engines.explosion_confidence import trade_is_high_conviction

    return bool(trade_is_high_conviction(trade))


def _is_vbase_ftv_runner(trade: PaperTrade) -> bool:
    """V / flat→vertical taken near local base — expect ~100%+ premium expansion."""
    settings = get_settings()
    if not bool(getattr(settings, "ftv_vbase_hundred_pct_hold_enabled", True)):
        return False
    ctx = trade.entryContext or {}
    if not (
        ctx.get("vBaseFtvRunner")
        or ctx.get("maxProfitCapture")
        or ctx.get("ictFlatThenVertical")
        or ctx.get("ictFirstLift")
        or ctx.get("armedBaseCapture")
        or ctx.get("slowGrindSuddenLift")
        or ctx.get("fastBullishLocalBase")
        or ctx.get("squeezeRelease")
        or ctx.get("indexLedOptionLag")
        or ctx.get("stealthCvdCoil")
        or ctx.get("microPullbackRetest")
        or ctx.get("premiumFvgPad")
        or ctx.get("doubleDipVbase")
    ):
        return False
    rel = ctx.get("localBaseBaseRelPct")
    try:
        rel_f = float(rel) if rel is not None else -1.0
    except (TypeError, ValueError):
        rel_f = -1.0
    max_rel = float(
        getattr(settings, "ftv_vbase_hundred_pct_max_entry_rel_pct", 25.0) or 25.0
    )
    # Explicit stamp always qualifies; otherwise require near-base entry pad.
    if ctx.get("vBaseFtvRunner"):
        return True
    return 0 < rel_f <= max_rel


def _ftv_vbase_hundred_pct_min_best(trade: PaperTrade, base_min: float) -> float:
    """Hold soft locks until ~100% from entry on V-base FTV (68→136 before trailing)."""
    if not _is_vbase_ftv_runner(trade):
        return base_min
    settings = get_settings()
    entry = float(getattr(trade, "entryPremium", 0) or 0)
    pct = float(
        getattr(settings, "ftv_vbase_hundred_pct_min_move_pct", 100.0) or 100.0
    )
    floor = float(
        getattr(settings, "ftv_vbase_hundred_pct_min_best_points_floor", 40.0)
        or 40.0
    )
    need = floor
    if entry > 0 and pct > 0:
        need = max(need, entry * pct / 100.0)
    return max(base_min, need)


def _near_base_hold_min_best(
    trade: PaperTrade,
    base_min_best: float,
    *,
    max_profit: bool = False,
) -> float:
    """Raise the soft-lock min-best for a near-base top runner so a small early peak
    doesn't book before the base rip develops."""
    if not _near_base_top_runner(trade):
        # Still apply 100% hold when explicitly stamped as V-base FTV runner.
        if max_profit:
            return _ftv_vbase_hundred_pct_min_best(trade, base_min_best)
        return base_min_best
    settings = get_settings()
    hold_min = float(
        getattr(settings, "explosion_near_base_hold_min_best_points", 40.0) or 40.0
    )
    if max_profit:
        hold_min = max(
            hold_min,
            float(
                getattr(
                    settings,
                    "explosion_near_base_hold_max_profit_min_best_points",
                    55.0,
                )
                or 55.0
            ),
        )
        hold_min = _ftv_vbase_hundred_pct_min_best(trade, hold_min)
    return max(base_min_best, hold_min)


def peak_capture_profit_lock_reason(
    trade: PaperTrade,
    *,
    best: float,
    pnl_pts: float,
    max_profit: bool = False,
    live_velocity_3s: float = 0.0,
) -> Optional[str]:
    """Bank near the peak once a real top prints and premium starts rolling over.

    Unlike deep peak-fade (55% giveback), this keeps ~75–80% of the peak when
    analysis shows the move is dying — e.g. best +12 → exit around +9.
    Still-rising heat (hot velocity / positive mom) skips capture so runners extend.
    """
    settings = get_settings()
    if not getattr(settings, "explosion_peak_capture_enabled", True):
        return None

    min_best = float(
        getattr(settings, "explosion_peak_capture_min_best_points", 8.0) or 8.0
    )
    giveback_ratio = float(
        getattr(settings, "explosion_peak_capture_giveback_ratio", 0.22) or 0.22
    )
    if max_profit:
        min_best = max(
            min_best,
            float(
                getattr(settings, "explosion_peak_capture_max_profit_min_best", 28.0)
                or 28.0
            ),
        )
        giveback_ratio = max(
            giveback_ratio,
            float(
                getattr(
                    settings, "explosion_peak_capture_max_profit_giveback_ratio", 0.35
                )
                or 0.35
            ),
        )

    ctx = trade.entryContext or {}
    # Psychology tighten is for normal trades only — never shrink ICT max-profit
    # capture band (Aug6 78700 CE OVERCONFIDENCE forced an early bank).
    if not max_profit:
        psych = str(
            ctx.get("psychologyLabel")
            or ctx.get("psychology")
            or ((ctx.get("exitPlan") or {}).get("psychologyLabel"))
            or ""
        ).upper()
        if psych in ("CAUTION", "FEAR", "OVERCONFIDENCE") or str(
            ctx.get("psychologyExitBias") or ""
        ).upper() in ("PROTECT", "TIGHT_STOPS"):
            min_best = max(6.0, min_best * 0.85)
            giveback_ratio = min(giveback_ratio, 0.18)

    # Large confirmed-rollover peak → bank near the top. Ordinary trades tighten at
    # +25pt (6% giveback). Max-profit FTV / local-base winners wait for a true
    # expansion peak (≥80pt) so 100%+ rips are not clipped on a mid-leg dip.
    if max_profit:
        big_peak = float(
            getattr(
                settings,
                "explosion_peak_capture_max_profit_big_peak_points",
                80.0,
            )
            or 80.0
        )
        big_peak_ratio = float(
            getattr(
                settings,
                "explosion_peak_capture_max_profit_big_peak_giveback_ratio",
                0.28,
            )
            or 0.28
        )
    else:
        big_peak = float(
            getattr(settings, "explosion_peak_capture_big_peak_points", 25.0) or 25.0
        )
        big_peak_ratio = float(
            getattr(settings, "explosion_peak_capture_big_peak_giveback_ratio", 0.22)
            or 0.22
        )
    if big_peak > 0 and best >= big_peak:
        giveback_ratio = min(giveback_ratio, big_peak_ratio)

    # Near-base top runner → hold for a bigger peak before capturing (base rip ahead).
    min_best = _near_base_hold_min_best(trade, min_best, max_profit=max_profit)

    # V/FTV from local base: after ~100% of entry prints, loosen trail so
    # multi-baggers (68→140→220) are not banked on the first mid-peak dip.
    vbase_after_hundred = False
    hundred_need = 0.0
    if max_profit and _is_vbase_ftv_runner(trade):
        hundred_need = float(_ftv_vbase_hundred_pct_min_best(trade, 0.0) or 0.0)
        if hundred_need > 0 and best + 1e-9 >= hundred_need:
            vbase_after_hundred = True
            after_ratio = float(
                getattr(settings, "ftv_vbase_after_hundred_giveback_ratio", 0.32)
                or 0.32
            )
            if bool(getattr(settings, "ftv_vbase_parabolic_trail_enabled", True)):
                parabolic_ratio = float(
                    getattr(settings, "ftv_vbase_parabolic_giveback_ratio", 0.40)
                    or 0.40
                )
                entry = float(getattr(trade, "entryPremium", 0) or 0)
                live_v = float(live_velocity_3s or 0)
                hot_v = float(
                    getattr(settings, "moment_stage_parabolic_min_velocity_3s", 8.0)
                    or 8.0
                )
                if live_v + 1e-6 >= hot_v or (entry > 0 and best >= entry * 1.5):
                    after_ratio = max(after_ratio, parabolic_ratio)
            if after_ratio > 0:
                giveback_ratio = max(giveback_ratio, after_ratio)

    if best < min_best:
        return None

    giveback = best - pnl_pts
    min_give = float(
        getattr(settings, "explosion_peak_capture_min_giveback_points", 2.0) or 2.0
    )
    max_give = _cfg_float(settings, "explosion_peak_capture_max_giveback_points", 8.0)
    if max_profit:
        # Mid-leg FTV (< big-peak threshold): ratio-only — an 8pt dip must not bank
        # before 100%+. After a true expansion peak, allow a higher absolute ceiling
        # so confirmed rollovers still bank near the top without waiting a full 28%.
        mp_big = float(
            getattr(
                settings,
                "explosion_peak_capture_max_profit_big_peak_points",
                80.0,
            )
            or 80.0
        )
        # Hold ratio-only longer on V-base runners until a true multi-bagger peak.
        if vbase_after_hundred:
            after_big = float(
                getattr(settings, "ftv_vbase_after_hundred_big_peak_points", 100.0)
                or 100.0
            )
            if after_big > 0:
                mp_big = max(mp_big, after_big)
        if best < mp_big:
            max_give = 0.0
        else:
            max_give = _cfg_float(
                settings,
                "explosion_peak_capture_max_profit_max_giveback_points",
                24.0,
            )
            if vbase_after_hundred:
                after_max_gb = float(
                    getattr(
                        settings,
                        "ftv_vbase_after_hundred_max_giveback_points",
                        36.0,
                    )
                    or 36.0
                )
                if after_max_gb > 0:
                    max_give = max(max_give, after_max_gb)
    min_remain = float(
        getattr(settings, "explosion_peak_capture_min_remain_points", 1.0) or 1.0
    )
    if pnl_pts < min_remain:
        return None
    ratio_giveback = best * giveback_ratio
    required_giveback = max(
        min_give,
        min(ratio_giveback, max_give) if max_give > 0 else ratio_giveback,
    )
    if giveback < required_giveback:
        return None
    # Only capture when the tape shows rollover — not on a still-expanding rip.
    if not _premium_rolling_over(
        trade, settings=settings, live_velocity_3s=live_velocity_3s,
    ):
        return None
    return "explosion_peak_capture"


def _observed_worst_pnl(trade: PaperTrade, *, pnl_pts: float) -> float:
    ctx = trade.entryContext or {}
    try:
        worst = float(
            getattr(trade, "worstPnlPoints", 0)
            or ctx.get("worstPnlPoints")
            or 0
        )
    except (TypeError, ValueError):
        worst = 0.0
    return min(worst, float(pnl_pts))


def loss_recovery_entry_snatch_reason(
    trade: PaperTrade,
    *,
    pnl_pts: float,
    hold_seconds: float,
    max_profit: bool = False,
    live_velocity_3s: float = 0.0,
) -> Optional[str]:
    """Book a few points when a losing trade revisits entry green then fades again.

    Weak CE / PE slides often bounce to breakeven / +2–8pt while index charts stay
    bullish; near-base hold and bullish deferrals then block normal peak-fade locks.
    """
    settings = get_settings()
    if not bool(getattr(settings, "explosion_loss_recovery_snatch_enabled", True)):
        return None
    if max_profit and bool(
        getattr(settings, "explosion_loss_recovery_skip_max_profit", True)
    ):
        return None
    min_hold = float(
        getattr(settings, "explosion_loss_recovery_min_hold_seconds", 45.0) or 45.0
    )
    if hold_seconds < min_hold:
        return None

    underwater_min = float(
        getattr(settings, "explosion_loss_recovery_min_underwater_pts", 8.0) or 8.0
    )
    worst = _observed_worst_pnl(trade, pnl_pts=pnl_pts)
    if worst > -underwater_min:
        return None

    profit_lo = float(
        getattr(settings, "explosion_loss_recovery_profit_min_pts", 0.35) or 0.35
    )
    profit_hi = float(
        getattr(settings, "explosion_loss_recovery_profit_max_pts", 9.0) or 9.0
    )
    if pnl_pts < profit_lo or pnl_pts > profit_hi:
        return None

    max_v3 = float(
        getattr(settings, "explosion_loss_recovery_max_velocity_3s", 0.25) or 0.25
    )
    if live_velocity_3s > max_v3:
        return None

    if not _premium_rolling_over(
        trade, settings=settings, live_velocity_3s=live_velocity_3s,
    ):
        return None

    return "explosion_loss_recovery_snatch"


def peak_fade_profit_lock_reason(
    trade: PaperTrade,
    *,
    best: float,
    pnl_pts: float,
    max_profit: bool = False,
    live_velocity_3s: float = 0.0,
) -> Optional[str]:
    """Book remaining profit (or scratch near BE) when a peaked trade is fading to losses.

    Trail only arms after a high peak (often 20pt+). Jul31 NIFTY 24500 CE peaked
    +12.5pt then faded toward red with trail still unarmed — this closes that hole
    without forcing tiny early TPs on still-rising rips.

    Order: peak-capture (near top) → breakeven protect → deep fade lock.
    Bullish continuation can defer the deep soft lock only.
    """
    settings = get_settings()

    # Even an FTV runner loses its free option once a small winner fully rolls over.
    # This acts only near breakeven with non-positive live velocity, so a normal
    # pullback that remains green or is already reaccelerating keeps running.
    # Exception: near-base max-profit FTV must hold through tiny early +3–5pt
    # fades (Aug19 76900 PE scratched at early_green after best +5) — require the
    # same meaningful peak floor as near-base hold before BE-locking.
    if bool(getattr(settings, "explosion_early_green_lock_enabled", True)):
        early_min_best = _cfg_float(
            settings, "explosion_early_green_lock_min_best_points", 3.5
        )
        early_buffer = _cfg_float(
            settings, "explosion_early_green_lock_buffer_points", 0.5
        )
        early_max_v = _cfg_float(
            settings, "explosion_early_green_lock_max_velocity_3s", 0.0
        )
        if max_profit and _near_base_top_runner(trade):
            # Absolute near-base floor only — do NOT wait for 100%-of-premium before
            # BE-locking a failed rip (e.g. +60 → red on a ₹168 entry).
            early_min_best = max(
                early_min_best,
                _cfg_float(
                    settings,
                    "explosion_early_green_lock_near_base_max_profit_min_best_points",
                    55.0,
                ),
                float(
                    getattr(
                        settings,
                        "explosion_near_base_hold_max_profit_min_best_points",
                        55.0,
                    )
                    or 55.0
                ),
            )
        if (
            best >= early_min_best
            and pnl_pts <= early_buffer
            and live_velocity_3s <= early_max_v
        ):
            return "explosion_early_green_breakeven"

    # Near-peak capture when rollover is confirmed (best +12 → book ~+9).
    # Own enable flag — runs even if deep peak-fade lock is disabled.
    capture = peak_capture_profit_lock_reason(
        trade,
        best=best,
        pnl_pts=pnl_pts,
        max_profit=max_profit,
        live_velocity_3s=live_velocity_3s,
    )
    if capture:
        return capture

    if not getattr(settings, "explosion_peak_fade_lock_enabled", True):
        return None

    min_best = float(
        getattr(settings, "explosion_peak_fade_min_best_points", 6.0) or 6.0
    )
    giveback_ratio = float(
        getattr(settings, "explosion_peak_fade_giveback_ratio", 0.55) or 0.55
    )
    if max_profit:
        min_best = max(
            min_best,
            float(
                getattr(settings, "explosion_peak_fade_max_profit_min_best", 28.0)
                or 28.0
            ),
        )
        giveback_ratio = max(
            giveback_ratio,
            float(
                getattr(settings, "explosion_peak_fade_max_profit_giveback_ratio", 0.80)
                or 0.80
            ),
        )

    # CAUTION / PROTECT psychology → slightly tighter fade lock on normal trades.
    # Never tighten ICT max-profit runners — that undoes the hold band.
    ctx = trade.entryContext or {}
    if not max_profit:
        psych = str(
            ctx.get("psychologyLabel")
            or ctx.get("psychology")
            or ((ctx.get("exitPlan") or {}).get("psychologyLabel"))
            or ""
        ).upper()
        if psych in ("CAUTION", "FEAR", "OVERCONFIDENCE") or str(
            ctx.get("psychologyExitBias") or ""
        ).upper() in ("PROTECT", "TIGHT_STOPS"):
            min_best = max(5.0, min_best * 0.85)
            giveback_ratio = min(giveback_ratio, 0.50)

    if best < min_best:
        return None

    giveback = best - pnl_pts
    min_give = float(
        getattr(settings, "explosion_peak_fade_min_giveback_points", 4.0) or 4.0
    )
    min_remain = float(
        getattr(settings, "explosion_peak_fade_min_remain_points", 0.4) or 0.4
    )

    # Peaked then back to ~breakeven / slightly red — ALWAYS protect.
    # Chart may still print BULLISH while premium is already dead.
    if getattr(settings, "explosion_peak_fade_breakeven_lock", True):
        be_buf = float(
            getattr(settings, "explosion_peak_fade_breakeven_buffer", 0.5) or 0.5
        )
        if pnl_pts <= be_buf and giveback >= min_give:
            return "explosion_peak_fade_breakeven"

    # Soft lock: still green, but most of the peak is gone.
    # Near-base top runner → require a bigger peak before the soft lock so a small early
    # fade doesn't book the base rip early (breakeven lock above still protects downside).
    soft_min_best = _near_base_hold_min_best(trade, min_best, max_profit=max_profit)
    if (
        pnl_pts >= min_remain
        and best >= soft_min_best
        and giveback >= max(min_give, best * giveback_ratio)
    ):
        if _peak_fade_bullish_continuation(trade, pnl_pts=pnl_pts, settings=settings):
            # Healthy bullish pullback — hold; do not force early bank.
            return None
        return "explosion_peak_fade_profit_lock"

    return None


def _defer_peak_velocity_reversal_for_elite_runner(
    trade: PaperTrade,
    *,
    best: float,
    settings: Any,
) -> bool:
    """Hold elite stage-ladder runners through early velocity pullbacks (not structural peaks).

    Sep09 SENSEX 75100 PE: +9pt peak (+4% gain) on a Grade-A armed-base runner with
    projectedMaxTp 800 — velocity dip is noise, not the top. Sep08 23800 PE +16pt (+10.6%)
    still qualifies for slow-bleed keep once the leg has matured.
    """
    if not bool(getattr(settings, "peak_velocity_reversal_defer_elite_runner_enabled", True)):
        return False
    ctx = trade.entryContext or {}
    if not (
        ctx.get("eliteRunnerExitBundle")
        or (ctx.get("vBaseFtvRunner") and ctx.get("maxProfitCapture"))
    ):
        return False
    from app.engines.moment_stage_trail import trade_uses_moment_stage_ladder

    if not trade_uses_moment_stage_ladder(trade):
        return False

    min_rank = _cfg_float(settings, "peak_velocity_reversal_defer_elite_runner_min_rank_score", 85.0)
    rank_score = float(ctx.get("rankScore") or 0)
    grade = str(ctx.get("rankGrade") or "").upper()
    assessment = ctx.get("eliteAssessment") or {}
    elite_score = float(assessment.get("eliteScore") or 0)
    score_ok = rank_score + 1e-6 >= min_rank or grade in ("S", "A") or elite_score + 1e-6 >= 90.0
    if not score_ok:
        return False

    entry = float(trade.entryPremium or 0)
    best = float(best or 0)
    if entry <= 0 or best <= 0:
        return False

    min_gain_pct = _cfg_float(
        settings, "peak_velocity_reversal_defer_elite_runner_min_gain_pct", 8.0
    )
    gain_pct = best / entry * 100.0
    if gain_pct + 1e-6 < min_gain_pct:
        return True

    max_progress = _cfg_float(
        settings, "peak_velocity_reversal_defer_elite_runner_max_progress_frac", 0.05
    )
    projected = float(
        ctx.get("projectedMaxTp")
        or ((ctx.get("exitPlan") or {}).get("projectedMaxTp"))
        or 0
    )
    if projected > 0 and (best / projected) + 1e-6 < max_progress:
        return True

    chart_live = ctx.get("chartExitLive") or {}
    if chart_live.get("letRun") and gain_pct + 1e-6 < min_gain_pct * 1.25:
        return True

    return False


def _reversal_keep_rollover_confirmed(
    trade: PaperTrade,
    *,
    settings: Any,
    live_velocity_3s: float = 0.0,
) -> bool:
    """True when live premium heat has died after a peak (velocity + momentum rollover)."""
    if not bool(getattr(settings, "peak_velocity_reversal_require_rollover_confirm", True)):
        return True
    return _premium_rolling_over(
        trade, settings=settings, live_velocity_3s=live_velocity_3s,
    )


def peak_velocity_reversal_keep_reason(
    trade: PaperTrade,
    *,
    best: float,
    pnl_pts: float,
    live_velocity_3s: float = 0.0,
) -> Optional[str]:
    """Bank at the 75% peak-keep floor after a observed peak and confirmed rollover.

    Sequence: peak prints (best/giveback/floor gates) → premium loses heat (cold v3
    + flat momentum via ``_premium_rolling_over``) → book at the 75% keep floor.
    Elite runners defer entirely while the early leg is immature (#590).
    """
    settings = get_settings()
    if not bool(getattr(settings, "peak_velocity_reversal_keep_enabled", True)):
        return None

    if _defer_peak_velocity_reversal_for_elite_runner(trade, best=best, settings=settings):
        return None
    if not _green_profit_hold_ready(trade, _hold_seconds(trade), settings):
        return None

    if _peak_fade_bullish_continuation(trade, pnl_pts=pnl_pts, settings=settings):
        return None

    if exit_near_best_hold_active(
        trade, best=best, pnl_pts=pnl_pts, live_velocity_3s=live_velocity_3s, settings=settings,
    ):
        return None

    min_best = _cfg_float(settings, "peak_velocity_reversal_min_best_points", 8.0)
    best = float(best or 0)
    pnl_pts = float(pnl_pts or 0)
    if best < min_best:
        return None

    keep = _cfg_float(settings, "peak_velocity_reversal_keep_ratio", 0.75)
    from app.engines.modest_peak_mode import modest_peak_pct_arm_thresholds

    modest = modest_peak_pct_arm_thresholds(trade, settings=settings)
    if modest is not None:
        keep = modest[2]
    keep = min(0.95, max(0.5, keep))
    floor_pts = best * keep
    if pnl_pts > floor_pts + 1e-6:
        return None

    min_giveback = _cfg_float(settings, "peak_velocity_reversal_min_giveback_points", 2.0)
    if best - pnl_pts < min_giveback:
        return None

    live_v3, _ = _live_premium_heat(trade, live_velocity_3s=live_velocity_3s)
    skip_hot = _cfg_float(settings, "peak_velocity_reversal_skip_hot_velocity_3s", 2.0)
    if live_v3 >= skip_hot:
        return None

    min_reversal_v = _cfg_float(settings, "peak_velocity_reversal_min_velocity_3s", 2.0)
    if live_v3 > -min_reversal_v:
        ctx = trade.entryContext or {}
        entry = float(trade.entryPremium or 0)
        deep_itm = entry >= _cfg_float(settings, "modest_peak_deep_itm_min_premium_inr", 100.0)
        arm_gain_pct = _cfg_float(settings, "modest_peak_arm_gain_pct", 15.0)
        pct_arm_pts = entry * arm_gain_pct / 100.0 if entry > 0 else 0.0
        modest = bool(ctx.get("modestPeakMode"))
        allow_slow = deep_itm and (not modest or best < pct_arm_pts)
        if (
            allow_slow
            and bool(getattr(settings, "peak_velocity_reversal_slow_bleed_enabled", True))
        ):
            slow_giveback = _cfg_float(
                settings, "peak_velocity_reversal_slow_bleed_min_giveback_points", 5.0
            )
            if (best - pnl_pts) >= slow_giveback and pnl_pts <= floor_pts + 1e-6:
                if _reversal_keep_rollover_confirmed(
                    trade, settings=settings, live_velocity_3s=live_velocity_3s,
                ):
                    return "explosion_peak_velocity_reversal_keep"
        return None

    if _reversal_keep_rollover_confirmed(
        trade, settings=settings, live_velocity_3s=live_velocity_3s,
    ):
        return "explosion_peak_velocity_reversal_keep"
    return None


def _never_green_min_hold_seconds(trade: PaperTrade, settings: Any) -> float:
    """Minimum hold before never-green hard stop — longer on ELITE/EXPLODING."""
    if near_expiry_price_stop_active(trade, settings=settings):
        return _near_expiry_price_stop_min_hold(trade, settings=settings)
    base = _cfg_float(settings, "never_green_hard_stop_min_hold_seconds", 300.0)
    ctx = getattr(trade, "entryContext", None) or {}
    tier = str(ctx.get("explosionTier") or "").upper()
    if tier in ("ELITE", "EXPLODING"):
        elite = _cfg_float(
            settings, "never_green_hard_stop_elite_min_hold_seconds", 600.0
        )
        return max(base, elite)
    return base


def _planned_stop_points(trade: PaperTrade) -> float:
    """The trade's own entry-time stop (exitPlan), 0 when none was planned."""
    plan = (trade.entryContext or {}).get("exitPlan") or {}
    for key in ("stopPoints", "entryStopPoints"):
        try:
            v = float(plan.get(key) or 0)
        except (TypeError, ValueError):
            v = 0.0
        if v > 0:
            return v
    return 0.0


def early_hold_hard_stop_reason(
    trade: PaperTrade,
    *,
    pnl_pts: float,
    hold_seconds: float,
    settings: Any = None,
) -> Optional[str]:
    """Honour the planned stop during the min-hold window on fast-premium symbols.

    The 300s executed-entry / never-green holds suit NIFTY (cheap premium, slow rupee
    moves) but let SENSEX losers run 2–3× past the plan before any stop could fire.
    Only the trade's own exitPlan stop is used, and only inside that window — after it
    the normal adaptive / never-green owners decide. Same rule for CALL and PUT.
    """
    settings = settings or get_settings()
    if not bool(getattr(settings, "early_hold_hard_stop_enabled", True)):
        return None
    raw = str(getattr(settings, "early_hold_hard_stop_symbols_csv", "SENSEX") or "")
    symbols = {s.strip().upper() for s in raw.split(",") if s.strip()}
    if str(trade.symbol or "").upper() not in symbols:
        return None
    # 0–1 DTE already honours the planned stop on price (near_expiry_price_stop) — one owner.
    if near_expiry_price_stop_active(trade, settings=settings):
        return None
    stop_points = _planned_stop_points(trade)
    if stop_points <= 0:
        return None
    hold = float(hold_seconds or 0)
    min_hold = _cfg_float(settings, "early_hold_hard_stop_min_hold_seconds", 10.0)
    window = _cfg_float(settings, "early_hold_hard_stop_window_seconds", 300.0)
    if hold < min_hold or hold >= window:
        return None
    ratio = _cfg_float(settings, "early_hold_hard_stop_breach_ratio", 1.0)
    if float(pnl_pts or 0) <= -stop_points * ratio:
        return "explosion_early_hold_hard_stop"
    return None


def never_green_hard_stop_reason(
    trade: PaperTrade,
    *,
    best: float,
    pnl_pts: float,
    hold_seconds: float,
    stop_points: float,
    settings: Any = None,
) -> Optional[str]:
    """Cut a never-green loser once the adaptive stop is reached.

    The elite min-hold (600s) defers ``adaptive_stop_loss``. This stop is not
    deferred and is the same for CALL and PUT. It waits
    ``never_green_hard_stop_min_hold_seconds`` (300; ELITE up to 900) so a dip
    that then goes green is left alone.
    """
    settings = settings or get_settings()
    if getattr(settings, "never_green_hard_stop_enabled", False) is not True:
        return None
    entry = float(trade.entryPremium or 0)
    if entry <= 0:
        return None
    pnl_pts = float(pnl_pts or 0)
    if pnl_pts >= 0:
        return None
    stop_points = float(stop_points or 0)
    if stop_points <= 0:
        return None
    min_hold = _never_green_min_hold_seconds(trade, settings)
    if hold_seconds < min_hold:
        return None
    green_max = max(
        0.5,
        entry * _cfg_float(settings, "never_green_hard_stop_max_best_pct", 2.0) / 100.0,
    )
    if float(best or 0) > green_max:
        return None
    if pnl_pts <= -stop_points:
        return "explosion_never_green_hard_stop"
    return None


def unified_profit_ladder_exit_reason(
    trade: PaperTrade,
    *,
    best: float,
    pnl_pts: float,
    hold_seconds: float,
    live_velocity_3s: float = 0.0,
) -> Optional[str]:
    """Book when P&L is on the unified ladder floor, or on an N× fast fade.

    Same rule for CALL and PUT. A falling tick at or under the 75% line sells,
    even if the print is already through that line. A flat or rising print
    sells only inside ``unified_profit_ladder_floor_touch_points`` of the line.
    The multiple lock still sells on a floor break. A hot tick (v3 ≥ +2)
    defers one evaluation but never lowers the floor.
    """
    settings = get_settings()
    from app.engines.moment_stage_trail import profit_ladder_floor

    ladder = profit_ladder_floor(trade, best, settings=settings)
    if ladder is None:
        return None
    floor_pts, layer = ladder
    pnl_pts = float(pnl_pts or 0)
    live_v3, _ = _live_premium_heat(trade, live_velocity_3s=live_velocity_3s)
    falling_under = _falling_under_profit_floor(pnl_pts, floor_pts, live_v3)
    # A small peak that is simply red stays with the loss stop. A mega peak
    # that has already fallen through its 75% line does not.
    mega_best = _cfg_float(settings, "stage_runner_mega_red_giveback_min_best_points", 28.0)
    if pnl_pts <= 0 and not (falling_under and float(best or 0) + 1e-6 >= mega_best):
        return None
    hot_v3 = _cfg_float(settings, "unified_profit_ladder_hot_defer_velocity_3s", 2.0)
    try:
        from app.engines.paper_lab_base_rip import paper_lab_hot_defer_velocity

        lab_v3 = paper_lab_hot_defer_velocity(settings)
        if lab_v3 is not None:
            hot_v3 = lab_v3
    except Exception:
        pass
    if live_v3 >= hot_v3:
        return None
    if exit_near_best_hold_active(
        trade,
        best=float(best or 0),
        pnl_pts=pnl_pts,
        live_velocity_3s=live_velocity_3s,
        settings=settings,
    ):
        return None

    if layer == "multiple":
        entry = float(trade.entryPremium or 0)
        peak_ltp = max(float(trade.maxLtp or 0), entry + float(best or 0))
        min_gb = max(
            _cfg_float(settings, "unified_profit_ladder_multiple_min_giveback_points", 3.0),
            peak_ltp
            * _cfg_float(settings, "unified_profit_ladder_multiple_min_giveback_pct_of_peak", 5.0)
            / 100.0,
        )
        fade_v = _cfg_float(settings, "unified_profit_ladder_fast_fade_velocity_3s", 2.0)
        if float(best or 0) - pnl_pts + 1e-6 >= min_gb and live_v3 <= -fade_v:
            return "explosion_profit_ladder_multiple_fast_fade"
        if pnl_pts <= floor_pts + 1e-6:
            return "explosion_profit_ladder_multiple"
        return None

    if not _profit_floor_exit_ready(
        trade, hold_seconds, settings, falling_under=falling_under
    ):
        return None
    if not _profit_floor_touch_sell(pnl_pts, floor_pts, live_v3, settings):
        return None
    return f"explosion_profit_ladder_{layer}"


def runner_profit_guard_floor(
    trade: PaperTrade,
    *,
    settings: Any = None,
    pnl_pts: float = 0.0,
) -> Optional[float]:
    """Locked profit points for a trade that has run, or None before tier 1.

    Uses this contract's own observed peak, never a sibling's cycle gain.
    Side-agnostic: CALL and PUT premiums both lock on their own rise.
    """
    s = settings or get_settings()
    if not bool(getattr(s, "runner_profit_guard_enabled", True)):
        return None
    entry = float(trade.entryPremium or 0)
    if entry <= 0:
        return None
    from app.engines.moment_stage_trail import _local_observed_best

    best = _local_observed_best(trade, pnl_pts)
    if best + 1e-9 < _cfg_float(s, "runner_profit_guard_min_best_points", 4.0):
        return None
    gain_pct = best / entry * 100.0
    keep: Optional[float] = None
    for tier in (1, 2, 3, 4):
        arm = _cfg_float(s, f"runner_profit_guard_tier{tier}_gain_pct", 0.0)
        if arm > 0 and gain_pct + 1e-9 >= arm:
            keep = _cfg_float(s, f"runner_profit_guard_tier{tier}_keep_ratio", 0.0)
    if keep is None:
        return None
    return best * keep


def _defer_runner_profit_guard_for_vbase_runner(
    trade: PaperTrade,
    *,
    best: float,
    settings: Any,
) -> bool:
    """Hold stage-ladder V-base / micro-pullback runners through early guard floors.

    The runner guard exists for sub-+28pt legs that would otherwise bleed to the
    adaptive stop (Oct 21 73300 PE). Micro-pullback entries *expect* flat/negative
    v3 on the retest — selling at tier-1 20% keep after a +5% wiggle exits winners
    before the TP rung ladder or stage trail can work (Oct 29 NIFTY 22800 CE).
    """
    if not bool(getattr(settings, "runner_profit_guard_defer_vbase_runner_enabled", True)):
        return False
    ctx = trade.entryContext or {}
    from app.engines.moment_stage_trail import trade_uses_moment_stage_ladder

    if not trade_uses_moment_stage_ladder(trade):
        return False
    best_f = float(best or 0)
    if best_f + 1e-6 >= _cfg_float(settings, "tp_rung_ladder_min_best_to_arm_exits", 28.0):
        return False
    moment = str(ctx.get("momentType") or "").lower()
    vbase = bool(
        ctx.get("vBaseFtvRunner")
        or ctx.get("microPullbackRetest")
        or moment in ("micro_pullback_retest", "v_rip_session_low")
    )
    if not vbase or not ctx.get("maxProfitCapture"):
        return False
    entry = float(trade.entryPremium or 0)
    if entry <= 0 or best_f <= 0:
        return False
    gain_pct = best_f / entry * 100.0
    max_gain = _cfg_float(settings, "runner_profit_guard_defer_vbase_max_gain_pct", 12.0)
    if gain_pct > max_gain + 1e-6:
        return False
    projected = float(
        ctx.get("projectedMaxTp")
        or ((ctx.get("exitPlan") or {}).get("projectedMaxTp"))
        or 0
    )
    if projected > 0:
        max_prog = _cfg_float(
            settings, "runner_profit_guard_defer_vbase_max_progress_frac", 0.08
        )
        if (best_f / projected) + 1e-6 < max_prog:
            return True
    return gain_pct + 1e-6 < max_gain


def _defer_runner_profit_guard_pre_tp_rung(
    trade: PaperTrade,
    *,
    best: float,
    settings: Any,
) -> bool:
    """Disable runner guard for tier-2+ moment captures until TP rung owns exits (+28pt best).

    Small pullbacks are not exit signals — stage trail, profit ladder, rungs, and adaptive
    stop carry the book. Tier-1-only legs (Oct 21 73300 PE +6.8%) still use the guard.
    """
    if not bool(getattr(settings, "runner_profit_guard_defer_pre_rung_enabled", True)):
        return False
    ctx = trade.entryContext or {}
    from app.engines.moment_stage_trail import trade_uses_moment_stage_ladder

    if not trade_uses_moment_stage_ladder(trade) or not ctx.get("maxProfitCapture"):
        return False
    best_f = float(best or 0)
    rung_arm = _cfg_float(settings, "tp_rung_ladder_min_best_to_arm_exits", 28.0)
    if best_f + 1e-6 >= rung_arm:
        return False
    entry = float(trade.entryPremium or 0)
    if entry <= 0 or best_f <= 0:
        return False
    gain_pct = best_f / entry * 100.0
    min_tier = _cfg_float(
        settings, "runner_profit_guard_defer_pre_rung_min_tier_gain_pct", 12.0
    )
    return gain_pct + 1e-6 >= min_tier


def _stage_runner_mega_hole_defer_green_pullback(
    trade: PaperTrade,
    *,
    best: float,
    pnl_pts: float,
    settings: Any,
) -> bool:
    """Hold pre-stage mega runners through shallow/mid green pullbacks (not deep holes)."""
    if not bool(
        getattr(settings, "stage_runner_mega_hole_defer_green_pullback_enabled", True)
    ):
        return False
    ctx = trade.entryContext or {}
    from app.engines.moment_stage_trail import trade_uses_moment_stage_ladder

    if not ctx.get("maxProfitCapture") or not trade_uses_moment_stage_ladder(trade):
        return False
    stage_size = float(
        ctx.get("stageSize") or ((ctx.get("exitPlan") or {}).get("stageSize")) or 75.0
    )
    if best + 1e-6 >= stage_size:
        return False
    pnl = float(pnl_pts or 0)
    if pnl <= 0 or best <= 0:
        return False
    giveback_frac = (best - pnl) / best
    max_giveback = _cfg_float(
        settings, "stage_runner_mega_hole_defer_max_giveback_frac", 0.792
    )
    if giveback_frac + 1e-6 >= max_giveback:
        return False
    min_remain = _cfg_float(
        settings, "stage_runner_mega_hole_defer_min_remain_frac_of_peak", 0.20
    )
    return (pnl / best) + 1e-6 >= min_remain


def runner_profit_guard_exit_reason(
    trade: PaperTrade,
    *,
    pnl_pts: float,
    live_velocity_3s: float = 0.0,
) -> Optional[str]:
    """Sell a runner that stays under its guard floor.

    A dip under the floor must persist ``runner_profit_guard_confirm_seconds``
    before it sells — one-print shakeouts right after a high recover (Oct 21
    NIFTY 22700 PE dipped to 148.95 after 160.5, then ran to 186.9). Rising
    prints (v3 > 0) defer; a flat print counts as not rising, with no fallback
    to the entry-time velocity.
    """
    settings = get_settings()
    from app.engines.moment_stage_trail import _local_observed_best

    best = _local_observed_best(trade, pnl_pts)
    floor_pts = runner_profit_guard_floor(trade, settings=settings, pnl_pts=pnl_pts)
    ctx = trade.entryContext if trade.entryContext is not None else {}
    pnl = float(pnl_pts or 0)
    from app.engines.moment_capture_tp_anchor import moment_capture_anchor_hold_active

    entry = float(trade.entryPremium or 0)
    gain_pct = (float(best or 0) / entry * 100.0) if entry > 0 else 0.0
    tier2 = _cfg_float(settings, "runner_profit_guard_defer_pre_rung_min_tier_gain_pct", 12.0)
    anchor_tier2 = (
        moment_capture_anchor_hold_active(trade, best, settings=settings)
        and gain_pct + 1e-6 >= tier2
    )
    if (
        _defer_runner_profit_guard_for_vbase_runner(trade, best=best, settings=settings)
        or _defer_runner_profit_guard_pre_tp_rung(trade, best=best, settings=settings)
        or anchor_tier2
    ):
        ctx.pop("runnerGuardBelowSince", None)
        trade.entryContext = ctx
        return None
    if floor_pts is None or pnl > floor_pts + 1e-6:
        ctx.pop("runnerGuardBelowSince", None)
        return None
    try:
        live_v3 = float(live_velocity_3s or 0.0)
    except (TypeError, ValueError):
        live_v3 = 0.0
    now = datetime.now(IST)
    since_raw = ctx.get("runnerGuardBelowSince")
    since: Optional[datetime] = None
    if isinstance(since_raw, str) and since_raw:
        try:
            since = datetime.fromisoformat(since_raw)
        except ValueError:
            since = None
    if since is None:
        since = now
        ctx["runnerGuardBelowSince"] = now.isoformat()
        trade.entryContext = ctx
    if live_v3 > 0:
        return None
    confirm = _cfg_float(settings, "runner_profit_guard_confirm_seconds", 0.0)
    if since.tzinfo is None:
        since = since.replace(tzinfo=IST)
    if (now - since.astimezone(IST)).total_seconds() + 1e-6 < confirm:
        return None
    return "explosion_runner_profit_guard"


def stage_runner_mega_pullback_exit_reason(
    trade: PaperTrade,
    *,
    best: float,
    pnl_pts: float,
    hold_seconds: float,
    live_velocity_3s: float = 0.0,
) -> Optional[str]:
    """Book mega stage-ladder rips that hole through the 75% line or fade to red.

    Oct 21 SENSEX 73400 PE: +47pt peak, unified ladder missed 15% by 0.1%, FTV
    floor sat at +35pt while stage-trail sells stay off — fast bleed to +10pt then
    red had no exit. Touch-sell at the 75% line when price returns; hole-take and
    red-giveback when it does not.
    """
    settings = get_settings()
    from app.engines.ict_breakout_monitor import _ict_max_profit_trade
    from app.engines.moment_stage_trail import ftv_runner_pct_floor, trade_uses_moment_stage_ladder

    if not bool(getattr(settings, "stage_runner_mega_hole_exit_enabled", True)) and not bool(
        getattr(settings, "stage_runner_mega_red_giveback_enabled", True)
    ):
        return None
    if not _ict_max_profit_trade(trade) or not trade_uses_moment_stage_ladder(trade):
        return None
    ctx = trade.entryContext or {}
    plan = ctx.get("exitPlan") or {}
    projected = float(ctx.get("projectedMaxTp") or plan.get("projectedMaxTp") or 0)
    if projected + 1e-6 < _cfg_float(settings, "stage_runner_defer_pct_keep_min_projected_tp", 400.0):
        return None

    best = float(best or 0)
    pnl_pts = float(pnl_pts or 0)
    if best <= 0:
        return None

    pct_floor = ftv_runner_pct_floor(trade, best, settings=settings)
    if pct_floor is None:
        return None

    live_v3, _ = _live_premium_heat(trade, live_velocity_3s=live_velocity_3s)
    if live_v3 >= _cfg_float(settings, "unified_profit_ladder_hot_defer_velocity_3s", 2.0):
        return None

    min_best_red = _cfg_float(settings, "stage_runner_mega_red_giveback_min_best_points", 28.0)
    giveback = best - pnl_pts
    falling_under = _falling_under_profit_floor(pnl_pts, pct_floor, live_v3)
    mega_red = (
        bool(getattr(settings, "stage_runner_mega_red_giveback_enabled", True))
        and best + 1e-6 >= min_best_red
        and pnl_pts <= 0
        and live_v3 <= 0
    )
    if not _profit_floor_exit_ready(
        trade,
        hold_seconds,
        settings,
        falling_under=falling_under or mega_red,
    ):
        return None

    touch = max(0.0, _cfg_float(settings, "unified_profit_ladder_floor_touch_points", 2.0))
    min_best_hole = _cfg_float(settings, "stage_runner_mega_hole_exit_min_best_points", 28.0)
    min_remain = _cfg_float(settings, "stage_runner_mega_hole_exit_min_remain_points", 6.0)

    min_hole_giveback = _cfg_float(
        settings, "stage_runner_mega_hole_exit_min_giveback_frac", 0.45
    )
    stage_size = float(ctx.get("stageSize") or plan.get("stageSize") or 75.0)
    if best + 1e-6 < stage_size:
        min_hole_giveback = max(
            min_hole_giveback,
            _cfg_float(
                settings,
                "stage_runner_mega_hole_pre_stage_min_giveback_frac",
                0.78,
            ),
        )
    hole_giveback_frac = (giveback / best) if best > 0 else 0.0
    from app.engines.moment_capture_tp_anchor import moment_capture_anchor_hold_active

    if moment_capture_anchor_hold_active(trade, best, settings=settings):
        return None
    if _stage_runner_mega_hole_defer_green_pullback(
        trade, best=best, pnl_pts=pnl_pts, settings=settings
    ):
        return None
    if (
        bool(getattr(settings, "stage_runner_mega_hole_exit_enabled", True))
        and best + 1e-6 >= min_best_hole
        and pnl_pts + 1e-6 >= min_remain
        and pnl_pts + 1e-6 < pct_floor - touch - 1e-6
        and hole_giveback_frac + 1e-6 >= min_hole_giveback
        and live_v3 <= 0
    ):
        return "explosion_stage_runner_hole_take"

    scratch_max = _cfg_float(settings, "stage_runner_mega_scratch_max_points", 2.0)
    scratch_gb = _cfg_float(settings, "stage_runner_mega_scratch_min_giveback_frac", 0.70)
    if bool(getattr(settings, "stage_runner_mega_red_giveback_enabled", True)) and best + 1e-6 >= min_best_red:
        if pnl_pts <= 0 and live_v3 <= 0:
            return "explosion_stage_runner_red_giveback"
        if (
            pnl_pts + 1e-6 <= scratch_max
            and giveback + 1e-6 >= best * scratch_gb
            and live_v3 <= 0
        ):
            return "explosion_stage_runner_red_giveback"
    return None


def evaluate_explosion_exit(
    trade: PaperTrade,
    current_premium: float,
    event_tier: str = "EXPLODING",
    lot_multiplier: int = 25,
    params: Optional[ExplosionExitParams] = None,
    *,
    live_velocity_3s: float = 0.0,
    symbol_snapshot: Any = None,
    trader_state: Any = None,
) -> tuple[Optional[str], float]:
    """
    Explosion exits: hard SL when losing, trailing SL + TP while winning.
    Lets runners extend; locks profit as peak builds.
    """
    settings = get_settings()
    from app.engines.risk_stops import live_hold_to_structural_sl

    hold_to_sl = live_hold_to_structural_sl(settings)
    exit_params = params or default_explosion_exit_params(event_tier)
    ctx = trade.entryContext or {}
    if ctx.get("afternoonCapture"):
        from app.engines.moment_stage_trail import trade_uses_moment_stage_ladder

        skip_tighten = bool(
            getattr(settings, "afternoon_capture_skip_exit_tighten_on_stage_ladder", True)
        )
        if not (skip_tighten and trade_uses_moment_stage_ladder(trade)):
            exit_params = _merge_afternoon_capture_exit_params(exit_params, event_tier)
    pnl_pts = current_premium - trade.entryPremium
    pnl_inr = pnl_pts * trade.lots * lot_multiplier
    from app.engines.moment_stage_trail import effective_best_pnl

    best = effective_best_pnl(trade, pnl_pts)
    hold = _hold_seconds(trade)
    try:
        v3 = float(live_velocity_3s or 0.0)
    except (TypeError, ValueError):
        v3 = 0.0
    if trade.entryContext is None:
        trade.entryContext = {}
    if v3 or "liveVelocity3s" not in trade.entryContext:
        trade.entryContext["liveVelocity3s"] = round(v3, 3)

    if not hold_to_sl:
        early_stop = early_hold_hard_stop_reason(
            trade,
            pnl_pts=pnl_pts,
            hold_seconds=hold,
            settings=settings,
        )
        if early_stop:
            return early_stop, pnl_inr

    from app.engines.explosion_entry_guards import faded_rip_no_green_exit_reason

    if not sl_only_loss_exits_enabled(settings):
        faded_exit = faded_rip_no_green_exit_reason(trade, hold_seconds=hold, best_points=best)
        faded_exit = _apply_elite_respected_early_exit(trade, faded_exit, settings=settings)
        if faded_exit and not hold_to_sl:
            return faded_exit, pnl_inr

        from app.engines.chop_live_guards import chop_live_early_fail_exit_reason

        chop_exit = chop_live_early_fail_exit_reason(
            trade,
            hold_seconds=hold,
            best_points=best,
            pnl_points=pnl_pts,
            live_velocity_3s=v3,
        )
        chop_exit = _apply_elite_respected_early_exit(trade, chop_exit, settings=settings)
        if chop_exit:
            return chop_exit, pnl_inr

        from app.engines.live_trade_thesis_monitor import live_wrong_side_thesis_exit_reason

        thesis_exit = live_wrong_side_thesis_exit_reason(
            trade,
            symbol_snapshot,
            trader_state,
            pnl_pts=pnl_pts,
            best=best,
            hold_seconds=hold,
            live_velocity_3s=v3,
            settings=settings,
        )
        if thesis_exit:
            return thesis_exit, pnl_inr

    # Failed launch: wait ≥1m, then scratch if premium is falling and not bullish.
    if not hold_to_sl and _failed_launch_exit_allowed(settings):
        failed_exit = explosion_failed_launch_exit_reason(
            trade,
            hold_seconds=hold,
            best_points=best,
            pnl_points=pnl_pts,
            live_velocity_3s=v3,
            settings=settings,
        )
        if failed_exit:
            return failed_exit, pnl_inr

    # Armed-base launch window expired without establishing a real runner (Sep03 23850 PE).
    if (
        not sl_only_loss_exits_enabled(settings)
        and not hold_to_sl
        and bool(getattr(settings, "explosion_armed_base_expiry_exit_enabled", True))
        and not _should_skip_elite_runner_early_exits(trade, settings=settings)
        and _armed_base_thesis_expired(
            trade,
            grace_seconds=_cfg_float(
                settings, "explosion_armed_base_expiry_grace_seconds", 30.0
            ),
        )
    ):
        ctx_ab = trade.entryContext or {}
        if ctx_ab.get("armedBaseCapture") or ctx_ab.get("ictArmedBaseLaunch"):
            plan = ctx_ab.get("exitPlan") or {}
            trail_arm = float(
                plan.get("trailArmPoints")
                or _cfg_float(settings, "explosion_trail_arm_points", 8.0)
            )
            max_best = _cfg_float(
                settings, "explosion_armed_base_expiry_max_best_points", 8.0
            )
            if best < max(trail_arm, max_best):
                return "explosion_armed_base_expired", pnl_inr

    # Barely-green: one tick green then bleed — too green for never-green, too weak to trail.
    if (
        not sl_only_loss_exits_enabled(settings)
        and not hold_to_sl
        and bool(getattr(settings, "explosion_barely_green_stop_enabled", True))
        and not (
            _should_skip_elite_runner_early_exits(trade, settings=settings)
            and bool(getattr(settings, "elite_runner_skip_barely_green_enabled", True))
        )
    ):
        ng_min_green = _cfg_float(settings, "explosion_never_green_min_green_points", 0.5)
        bg_max = _cfg_float(settings, "explosion_barely_green_max_best_points", 3.0)
        bg_loss = _cfg_float(settings, "explosion_barely_green_min_loss_points", 1.5)
        bg_hold = int(_cfg_float(settings, "explosion_barely_green_min_hold_seconds", 180))
        if (
            ng_min_green < best <= bg_max
            and hold >= bg_hold
            and pnl_pts <= -bg_loss
        ):
            return "explosion_barely_green_stop", pnl_inr

    # Never-green hard cut: a trade that printed NO green and is now down past a tight
    # floor is directionally wrong from entry (Aug6 78800 PE: best=0 → ran to −37pt).
    # Cut it faster than the full adaptive stop. Threshold = max(points floor, % of entry
    # premium) so cheap and expensive options are both handled sensibly.
    if (
        not sl_only_loss_exits_enabled(settings)
        and not hold_to_sl
        and bool(getattr(settings, "explosion_never_green_stop_enabled", True))
        and not _should_skip_elite_runner_early_exits(trade, settings=settings)
    ):
        ng_min_green = _cfg_float(settings, "explosion_never_green_min_green_points", 0.5)
        ng_floor = _cfg_float(settings, "explosion_never_green_stop_points", 18.0)
        ng_pct = _cfg_float(settings, "explosion_never_green_stop_pct", 6.0)
        ng_min_hold = int(_cfg_float(settings, "explosion_never_green_min_hold_seconds", 20))
        ng_stop = max(ng_floor, float(trade.entryPremium or 0) * ng_pct / 100.0)
        if best <= ng_min_green and hold >= ng_min_hold and pnl_pts <= -ng_stop:
            return "explosion_never_green_stop", pnl_inr

    from app.engines.ict_breakout_monitor import _ict_max_profit_trade

    max_profit = _ict_max_profit_trade(trade)

    halve_lock = afternoon_capture_peak_halve_lock_reason(
        trade, best=best, pnl_pts=pnl_pts, hold_seconds=hold,
    )
    if halve_lock:
        return halve_lock, pnl_inr

    from app.engines.tp_rung_ladder import (
        tp_rung_mega_leg,
        trade_uses_tp_rung_ladder,
        tp_rung_exit_reason,
    )

    tp_rung_owned = trade_uses_tp_rung_ladder(trade, settings=settings)
    tp_rung_armed = tp_rung_owned and best + 1e-6 >= _cfg_float(
        settings, "tp_rung_ladder_min_best_to_arm_exits", 28.0
    )
    mega_ladder_first = (
        tp_rung_armed
        and tp_rung_mega_leg(trade, settings=settings)
        and best + 1e-6
        >= _cfg_float(settings, "tp_rung_ladder_mega_ladder_first_min_best_points", 55.0)
    )
    if mega_ladder_first:
        ladder_exit = unified_profit_ladder_exit_reason(
            trade, best=best, pnl_pts=pnl_pts, hold_seconds=hold, live_velocity_3s=v3,
        )
        if ladder_exit:
            return ladder_exit, pnl_inr
        mega_pullback = stage_runner_mega_pullback_exit_reason(
            trade, best=best, pnl_pts=pnl_pts, hold_seconds=hold, live_velocity_3s=v3,
        )
        if mega_pullback:
            return mega_pullback, pnl_inr

    if tp_rung_armed:
        rung_exit = tp_rung_exit_reason(
            trade,
            best=best,
            pnl_pts=pnl_pts,
            hold_seconds=hold,
            live_velocity_3s=v3,
            settings=settings,
        )
        if rung_exit:
            return rung_exit, pnl_inr

    if not mega_ladder_first:
        ladder_exit = unified_profit_ladder_exit_reason(
            trade, best=best, pnl_pts=pnl_pts, hold_seconds=hold, live_velocity_3s=v3,
        )
        if ladder_exit:
            return ladder_exit, pnl_inr

        mega_pullback = stage_runner_mega_pullback_exit_reason(
            trade, best=best, pnl_pts=pnl_pts, hold_seconds=hold, live_velocity_3s=v3,
        )
        if mega_pullback:
            return mega_pullback, pnl_inr

    runner_guard = runner_profit_guard_exit_reason(
        trade, pnl_pts=pnl_pts, live_velocity_3s=v3,
    )
    if runner_guard:
        return runner_guard, pnl_inr

    reversal_keep = peak_velocity_reversal_keep_reason(
        trade, best=best, pnl_pts=pnl_pts, live_velocity_3s=v3,
    )
    if reversal_keep:
        return reversal_keep, pnl_inr

    recovery_snatch = loss_recovery_entry_snatch_reason(
        trade,
        pnl_pts=pnl_pts,
        hold_seconds=hold,
        max_profit=max_profit,
        live_velocity_3s=v3,
    )
    if recovery_snatch:
        return recovery_snatch, pnl_inr

    # Peak→fade toward losses: book remaining green / BE before hard SL.
    # Runs before trail-arm gates so unarmed trails cannot give winners back.
    fade_lock = peak_fade_profit_lock_reason(
        trade,
        best=best,
        pnl_pts=pnl_pts,
        max_profit=max_profit,
        live_velocity_3s=v3,
    )
    if fade_lock:
        return fade_lock, pnl_inr

    from app.engines.moment_stage_trail import (
        compose_trail_floor_with_stages,
        defer_pre_stage_runner_trail_exits,
        effective_best_pnl,
        maybe_extend_projected_max,
        moment_stage_near_complete,
        trade_uses_moment_stage_ladder,
    )

    try:
        target = float(exit_params.target_points or 0)
    except (TypeError, ValueError):
        target = 0.0
    if max_profit:
        target = max(
            target,
            float(getattr(settings, "ict_max_profit_target_points", 180.0) or 180.0),
        )
    # Flat→vertical stage ladder: hold toward projected max TP (e.g. 440).
    stage_ladder = trade_uses_moment_stage_ladder(trade)
    projected_max = 0.0
    if stage_ladder:
        projected_max = maybe_extend_projected_max(trade, best, settings)
        if projected_max <= 0:
            try:
                projected_max = float(
                    (trade.entryContext or {}).get("projectedMaxTp")
                    or ((trade.entryContext or {}).get("exitPlan") or {}).get("projectedMaxTp")
                    or 0
                )
            except (TypeError, ValueError):
                projected_max = 0.0
        if projected_max > 0:
            target = max(target, projected_max)

    pre_stage_runner_hold = defer_pre_stage_runner_trail_exits(
        trade, best, settings=settings,
    )

    # High-conviction base rip → hold the runner (wider trail = lower keep floor).
    # Still exits on real reversal; just does not book at ~38% of peak (Jul22 SENSEX PE).
    from app.engines.explosion_confidence import trade_is_high_conviction

    high_conviction_trade = trade_is_high_conviction(trade)
    hc_keep = (
        float(getattr(settings, "high_conviction_trail_keep_ratio", 0.30) or 0.30)
        if high_conviction_trade
        else None
    )
    trail_floor = _trail_floor_pts(
        trade, best, settings, trail_arm_points=exit_params.trail_arm_points,
        keep_ratio_override=hc_keep,
    )
    trail_floor, stage_floor = compose_trail_floor_with_stages(
        trade, best, trail_floor, settings=settings,
    )
    try:
        stage_size = float(
            (trade.entryContext or {}).get("stageSize")
            or ((trade.entryContext or {}).get("exitPlan") or {}).get("stageSize")
            or 0
        )
    except (TypeError, ValueError):
        stage_size = 0.0
    trail_keep = (
        settings.runner_trail_keep_ratio
        if best >= settings.runner_min_best_points
        else exit_params.trail_keep_ratio
    )
    if max_profit:
        trail_keep = min(
            trail_keep,
            float(getattr(settings, "ict_max_profit_trail_keep_ratio", 0.42) or 0.42),
        )
    if high_conviction_trade and best >= settings.runner_min_best_points and hc_keep is not None:
        trail_keep = min(trail_keep, hc_keep)

    if (
        not exit_params.adaptive_stop
        and trail_floor is None
        and hold >= settings.explosion_stop_min_hold_seconds
        and pnl_pts <= -_effective_stop_points(trade, exit_params.stop_points)
    ):
        return "explosion_stop_loss", pnl_inr

    if (
        not hold_to_sl
        and settings.emergency_stop_enabled
        and pnl_inr <= -settings.emergency_stop_inr
    ):
        return "explosion_emergency_stop", pnl_inr

    # Base→vertical ICT (12→392 PE): skip tiny hard TP — trail toward max.
    # Stage-ladder trades also skip tiny TP and ride stages to projectedMaxTp.
    from app.engines.chop_live_guards import broker_adopted_trade_exit_blocked

    skip_hard_tp = (max_profit or stage_ladder) and bool(
        getattr(settings, "ict_max_profit_skip_hard_target", True)
    )
    if broker_adopted_trade_exit_blocked(trade):
        skip_hard_tp = True
    if not skip_hard_tp:
        # Peak touch counts — polling can miss the exact TP tick (e.g. best 12pt, current 8pt)
        if best >= target:
            return "explosion_target_hit", pnl_inr
        near = max(0.5, target * 0.04)
        if best >= target - near and best >= settings.explosion_trail_arm_points:
            return "explosion_target_hit", pnl_inr
    # Max-profit / stage-ladder targets are projections, not clairvoyant tops.
    # Once reached, keep following the observed LTP and let confirmed rollover,
    # peak capture, or the ratcheting stage floor exit the move.

    from app.engines.confidence_hold import (
        chart_confidence_for_trade,
        half_tp_giveback_exit,
        hold_until_target_active,
        should_defer_profit_lock,
        target_points_for_trade,
    )

    chart_target = target_points_for_trade(trade)
    chart_conf = chart_confidence_for_trade(trade)
    defer_tp_min = _cfg_float(settings, "chart_confidence_defer_tp_min", 60.6)
    defer_target = chart_target if chart_conf >= defer_tp_min else target
    if stage_ladder and projected_max > 0:
        defer_target = max(defer_target, projected_max)

    def _profit_lock_ok() -> bool:
        if max_profit or stage_ladder:
            # Let ICT / stage-ladder base rips run — only trail after a real expansion.
            return best >= min(40.0, target * 0.25)
        if not should_defer_profit_lock(trade, best, target_points=defer_target):
            return True
        if chart_conf >= defer_tp_min:
            return False
        # Standard explosion TP zone reached — don't block trail for distant chart TP
        return best >= _cfg_float(settings, "explosion_target_standard", 18.0) * 0.95

    defer_hc_lock = high_conviction_trade and bool(
        getattr(settings, "high_conviction_defer_profit_lock", True)
    )
    if (
        not max_profit
        and not stage_ladder
        and not defer_hc_lock
        and half_tp_giveback_exit(trade, best, pnl_pts, target_points=defer_target)
    ):
        return "explosion_half_tp_profit_lock", pnl_inr

    # Stage ladder (incl. pre-stage provisional floor): pullback through the
    # stage floor books profit; otherwise hold toward projectedMaxTp.
    from app.engines.moment_stage_trail import ftv_runner_pct_floor

    pct_keep_floor = (
        ftv_runner_pct_floor(trade, best, settings=settings)
        if stage_ladder
        and bool(getattr(settings, "ftv_runner_pct_trail_enabled", True))
        else None
    )
    min_pct_best = _cfg_float(settings, "ftv_runner_pct_trail_min_best_points", 6.0)
    stage_min_hold = _cfg_float(settings, "explosion_stage_trail_min_hold_seconds", 180.0)
    ctx_stage = trade.entryContext or {}
    if ctx_stage.get("vBaseFtvRunner") or ctx_stage.get("eliteRunnerExitBundle"):
        stage_min_hold = max(
            stage_min_hold,
            _cfg_float(settings, "elite_runner_stage_trail_min_hold_seconds", 240.0),
        )
    falling_under_pct = (
        pct_keep_floor is not None
        and _falling_under_profit_floor(pnl_pts, pct_keep_floor, v3)
    )
    pct_ready = _profit_floor_exit_ready(
        trade, hold, settings, falling_under=falling_under_pct
    )
    tp_rung_mega_peak_keep = (
        tp_rung_armed
        and tp_rung_mega_leg(trade, settings=settings)
        and best + 1e-6
        >= _cfg_float(settings, "tp_rung_ladder_mega_disable_between_fade_min_best_points", 55.0)
    )
    from app.engines.moment_stage_trail import defer_unified_peak_keep_for_mega_projected_runner

    if (
        (not tp_rung_armed or tp_rung_mega_peak_keep)
        and pct_keep_floor is not None
        and best >= min_pct_best
        and not defer_unified_peak_keep_for_mega_projected_runner(trade, best, settings=settings)
        and not pre_stage_runner_hold
        and pct_ready
        and (falling_under_pct or hold >= stage_min_hold)
        and _profit_floor_touch_sell(pnl_pts, pct_keep_floor, v3, settings)
    ):
        # Aug28 24100 PE: peaked +31pt — stage_armed waits for +45pt, so this
        # 75% line must be able to sell before stage 1. A falling tick at or
        # under the line sells. A flat hole is left for a return to the line.
        return "explosion_peak_keep_trail", pnl_inr

    stage_armed = stage_floor is not None and (
        best >= exit_params.trail_arm_points
        or (stage_size > 0 and best >= stage_size)
        or moment_stage_near_complete(trade, best, stage_size, settings=settings)
    )
    if _unproven_building_pad_trade(trade, settings=settings):
        entry_prem = float(getattr(trade, "entryPremium", 0) or 0)
        min_peak_pts = max(
            _cfg_float(settings, "eod_replay_pad_stage_trail_min_best_points", 8.0),
            entry_prem
            * _cfg_float(settings, "eod_replay_pad_stage_trail_min_peak_pct", 15.0)
            / 100.0,
        )
        if best + 1e-6 < min_peak_pts:
            stage_armed = False
    # Stage-trail sale is off. Oct 21 SENSEX 74200 PE was explosion_stage_trail
    # at +18.4pt, 12s after a +26.8 peak, and that put later reached ~855.
    # The 75% peak-keep above sells a falling tick at or under that line.
    # A flat print already through the line holds.
    # While a stage floor is armed, the micro trail stays off so the leg holds.

    # When stage ladder owns the trail, skip micro step / keep-ratio locks —
    # stage floors + projectedMaxTp are the profit path.
    if not stage_armed and not pre_stage_runner_hold:
        if trail_floor is not None and pnl_pts <= trail_floor and best >= exit_params.trail_arm_points:
            # Hot continuing ICT/stage rips: defer green trail ticks so a 6pt
            # dip cannot cut a still-expanding move (392→500 case). Never defer
            # into a loss — _defer_explosion_trail_while_continuing enforces that.
            if not _defer_explosion_trail_while_continuing(
                trade,
                best=best,
                pnl_pts=pnl_pts,
                live_v=v3,
                projected_max=projected_max,
                stage_ladder=stage_ladder,
                max_profit=max_profit,
                settings=settings,
            ):
                return "explosion_trail_sl", pnl_inr

        # Keep-ratio lock only after trail is armed and still green — never book a
        # loss here (Sep10 75000 PE: best +29 / arm 43, dipped −1.5pt → trail_lock
        # while LTP later ran 392→500). Losses use SL / failed-launch paths.
        if (
            trail_floor is not None
            and pnl_pts > 0
            and pnl_pts < best * trail_keep
            and best >= exit_params.trail_arm_points
            and _profit_lock_ok()
        ):
            if not _defer_explosion_trail_while_continuing(
                trade,
                best=best,
                pnl_pts=pnl_pts,
                live_v=v3,
                projected_max=projected_max,
                stage_ladder=stage_ladder,
                max_profit=max_profit,
                settings=settings,
            ):
                return "explosion_trail_lock", pnl_inr

    if (
        not max_profit
        and not stage_ladder
        and pnl_pts >= exit_params.micro_target_points
        and best - pnl_pts >= settings.runner_micro_giveback_points
        and best >= settings.runner_min_best_points
    ):
        if _profit_lock_ok():
            return "explosion_micro_profit_lock", pnl_inr

    stop_floor = _effective_stop_points(trade, exit_params.stop_points)
    ng_reason = never_green_hard_stop_reason(
        trade,
        best=best,
        pnl_pts=pnl_pts,
        hold_seconds=hold,
        stop_points=stop_floor,
        settings=settings,
    )
    if ng_reason:
        return ng_reason, pnl_inr
    if _is_chop_second_tier_trade(trade, settings=settings) and stop_floor > 0:
        chop_min = _cfg_int(settings, "chop_second_tier_min_hold_before_loss_seconds", 120)
        breach_ratio = float(
            getattr(settings, "chop_second_tier_stop_breach_ratio", 0.85) or 0.85
        )
        if (
            hold >= chop_min
            and pnl_pts <= -stop_floor * breach_ratio
        ):
            return "chop_second_tier_stop_loss", pnl_inr

    if (
        exit_params.adaptive_stop
        and hold >= _adaptive_stop_min_hold(trade, settings)
        and pnl_pts <= -stop_floor
        and not _defer_adaptive_stop(
            trade, best, hold, settings, pnl_pts=pnl_pts, stop_floor=stop_floor,
        )
    ):
        return "adaptive_stop_loss", pnl_inr

    if not sl_only_loss_exits_enabled(settings):
        if _should_skip_no_progress(trade, settings):
            pass
        elif hold >= _no_progress_limit_seconds(trade, settings) and best < exit_params.trail_arm_points:
            from app.engines.confidence_hold import hold_until_target_active

            if not hold_until_target_active(trade, best, target_points=target):
                return "explosion_no_progress", pnl_inr

    # Peak fade after reaching explosion TP zone — even without confidence-runner hold
    target_std = _cfg_float(settings, "explosion_target_standard", 18.0)
    if (
        not max_profit
        and best >= target_std * 0.85
        and pnl_pts > 0
        and best >= exit_params.trail_arm_points
    ):
        giveback = best - pnl_pts
        min_give = max(
            settings.runner_micro_giveback_points,
            best * float(getattr(settings, "chart_confidence_half_tp_giveback_ratio", 0.40) or 0.40),
        )
        if giveback >= min_give:
            return "explosion_runner_giveback", pnl_inr

    max_hold = 420 if best >= settings.runner_min_best_points else (360 if event_tier == "ELITE" or best >= 15 else 300)
    from app.engines.confidence_hold import confidence_hold_max_seconds, hold_until_target_active

    conf_max = confidence_hold_max_seconds(trade)
    if conf_max > 0:
        max_hold = max(max_hold, conf_max)
    ctx = trade.entryContext or {}
    if max_profit:
        max_hold = max(
            max_hold,
            int(getattr(settings, "ict_max_profit_max_hold_seconds", 1200) or 1200),
        )
    if ctx.get("afternoonCapture"):
        max_hold = max(max_hold, settings.afternoon_capture_exit_max_hold_seconds)
    # ELITE/EXPLODING runners need room for the vertical (Jul29 77600 CE timed out
    # at +0.3pt / best +5.5 then LTP ran 253→290).
    tier_u = str(event_tier or ctx.get("explosionTier") or "").upper()
    elite_hold = int(getattr(settings, "explosion_elite_max_hold_seconds", 1800) or 1800)
    if tier_u in ("ELITE", "EXPLODING") and elite_hold > 0:
        max_hold = max(max_hold, elite_hold)
    if ctx.get("chopLiveGuard") and not sl_only_loss_exits_enabled(settings):
        chop_elite_hold = int(
            getattr(settings, "explosion_chop_elite_max_hold_seconds", 900) or 900
        )
        if chop_elite_hold > 0 and tier_u in ("ELITE", "EXPLODING"):
            max_hold = min(max_hold, chop_elite_hold)
    if ctx.get("topExplosionMaxLots") or high_conviction_trade:
        max_hold = max(
            max_hold,
            int(getattr(settings, "ict_max_profit_max_hold_seconds", 1200) or 1200),
        )
    breadth_raw = ctx.get("breadth")
    breadth_bias = (
        str((breadth_raw or {}).get("bias") or "").upper()
        if isinstance(breadth_raw, dict)
        else str(breadth_raw or "").upper()
    )
    side_bias = "BULLISH" if trade.side.value == "CALL" else "BEARISH"
    if breadth_bias == side_bias:
        max_hold = int(max_hold * 1.4)
    # Structured + already-green thesis: hold via trail/SL/TP, not the clock
    # (Aug4 24550 PUT → 90–100). Never-green losers keep the elite time-stop.
    thesis_hold = _structured_green_thesis_hold_seconds(trade, best=best, settings=settings)
    if thesis_hold > 0:
        max_hold = max(max_hold, thesis_hold)
    if hold >= max_hold:
        if _skip_explosion_time_stop_for_runner(
            trade, best=best, hold=hold, settings=settings,
        ):
            return None, pnl_inr
        if pre_stage_runner_hold and pnl_pts > 0:
            return None, pnl_inr
        # Prefer trail/giveback over blind time exit when runner peaked then faded
        if best >= exit_params.trail_arm_points:
            giveback = best - pnl_pts
            min_give = max(
                settings.runner_micro_giveback_points,
                best * settings.explosion_trail_keep_ratio * 0.5,
            )
            if (
                giveback >= min_give
                and pnl_pts > 0
                and not pre_stage_runner_hold
            ):
                return "explosion_trail_sl", pnl_inr
            if (
                trail_floor is not None
                and pnl_pts <= trail_floor
                and not pre_stage_runner_hold
            ):
                return "explosion_trail_sl", pnl_inr
            if (
                pnl_pts > 0
                and pnl_pts < best * trail_keep
                and best >= exit_params.trail_arm_points
            ):
                return "explosion_trail_lock", pnl_inr
        # Once thesis has gone green: never time-exit — SL / trail / peak-capture only.
        if _skip_time_exit_for_green_thesis(trade, best=best, settings=settings):
            return None, pnl_inr
        # A green FTV stage runner exits on observed rollover / its ratcheting
        # floor, never because a projection or generic hold clock expired.
        if pnl_pts > 0 and stage_ladder:
            return None, pnl_inr
        # Jul29 77600 CE: explosion_time_profit @ +0.3pt while still far from TP 37 —
        # LTP later printed 290. Skip green time-exit on top explosions working to TP.
        if pnl_pts > 0 and _skip_explosion_time_profit(
            trade,
            best=best,
            target=target,
            event_tier=tier_u,
            settings=settings,
        ):
            return None, pnl_inr
        if pnl_pts > 0 and hold_until_target_active(trade, best, target_points=target):
            return None, pnl_inr
        if pnl_pts <= 0 and sl_only_loss_exits_enabled(settings):
            return None, pnl_inr
        return ("explosion_time_profit" if pnl_pts > 0 else "explosion_time_stop"), pnl_inr

    return None, pnl_inr


def _green_thesis_active(trade: Any, *, best: float, settings: Any) -> bool:
    """True when ICT/HC structure has already printed meaningful green + side aligned."""
    if not bool(getattr(settings, "explosion_thesis_hold_enabled", True)):
        return False
    min_best = _cfg_float(settings, "explosion_thesis_hold_min_best_points", 2.0)
    if float(best or 0) < min_best:
        return False

    ctx = getattr(trade, "entryContext", None) or {}
    pattern = str(ctx.get("ictPattern") or "").lower()
    structured = bool(
        ctx.get("ictFirstLift")
        or ctx.get("firstLiftCapture")
        or ctx.get("ictFlatThenVertical")
        or ctx.get("ictMegaRip")
        or ctx.get("maxProfitCapture")
        or ctx.get("callAtBaseBestTrade")
        or ctx.get("momentStageLadder")
        or ctx.get("highConviction")
        or ctx.get("defensiveBaseRip")
        or pattern
        in (
            "flat_then_vertical",
            "mega_rip",
            "early_flat_break",
            "local_swing_base",
            "first_lift_local_base",
            "premium_fvg",
            "call_at_base_best_trade",
        )
    )
    if not structured:
        return False

    side_v = trade.side.value if hasattr(trade.side, "value") else str(trade.side).upper()
    side_bias = "BULLISH" if side_v == "CALL" else "BEARISH"
    breadth_raw = ctx.get("breadth")
    breadth_bias = (
        str((breadth_raw or {}).get("bias") or "").upper()
        if isinstance(breadth_raw, dict)
        else str(breadth_raw or "").upper()
    )
    chart_dir = str(
        (ctx.get("indexChart") or {}).get("direction")
        or (ctx.get("spotChart") or {}).get("direction")
        or ""
    ).upper()
    return breadth_bias == side_bias or chart_dir == side_bias


def _skip_time_exit_for_green_thesis(trade: Any, *, best: float, settings: Any) -> bool:
    """Once green thesis is active, never fire time_stop / time_profit."""
    if not bool(getattr(settings, "explosion_thesis_hold_skip_time_exit", True)):
        return False
    return _green_thesis_active(trade, best=best, settings=settings)


def _structured_green_thesis_hold_seconds(
    trade: Any,
    *,
    best: float,
    settings: Any,
) -> int:
    """Fallback max-hold bump for green ICT/HC thesis (used if skip-time is off).

    Qualifies as soon as best clears the green floor + structure + side aligned.
    Does NOT qualify never-green losers — they keep the elite time-stop clock.
    """
    if not _green_thesis_active(trade, best=best, settings=settings):
        return 0
    return int(getattr(settings, "explosion_thesis_hold_max_seconds", 10800) or 10800)


def _skip_explosion_time_profit(
    trade: Any,
    *,
    best: float,
    target: float,
    event_tier: str,
    settings: Any,
) -> bool:
    """True → do not fire explosion_time_profit; let trail/SL/TP manage the exit."""
    if not getattr(settings, "explosion_skip_time_profit_enabled", True):
        return False
    ctx = getattr(trade, "entryContext", None) or {}
    tiers_raw = str(
        getattr(settings, "explosion_skip_time_profit_tiers_csv", "ELITE,EXPLODING")
        or "ELITE,EXPLODING"
    )
    tiers = {t.strip().upper() for t in tiers_raw.split(",") if t.strip()}
    tier = str(event_tier or ctx.get("explosionTier") or "").upper()
    top_size = bool(
        ctx.get("topExplosionMaxLots")
        or ctx.get("callAtBaseBestTrade")
        or ctx.get("highConviction")
        or ctx.get("ictFirstLift")
        or ctx.get("firstLiftCapture")
    )
    if tier not in tiers and not top_size:
        return False
    frac = float(
        getattr(settings, "explosion_skip_time_profit_until_target_frac", 0.85) or 0.85
    )
    entry_tp = float(
        (ctx.get("exitPlan") or {}).get("entryTargetPoints")
        or (ctx.get("exitPlan") or {}).get("targetPoints")
        or target
        or 0
    )
    floor = max(float(getattr(settings, "runner_min_best_points", 5.0) or 5.0), entry_tp * frac)
    return best < floor
