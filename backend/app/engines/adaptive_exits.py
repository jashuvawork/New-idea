"""Adaptive SL/TP/trailing — ML + psychology + session tuned exits."""

from dataclasses import dataclass, asdict
from typing import Any, Optional

from app.config import get_settings
from app.engines.psychology_engine import PsychologyState
from app.engines.ml_engine import get_ml_engine
from app.models.schemas import OptimizedProfile, PaperTrade, StrategyType, SymbolSnapshot


@dataclass
class AdaptiveExitPlan:
    stopPoints: float
    targetPoints: float
    trailArmPoints: float
    trailKeepRatio: float
    trailStepPoints: float = 2.5
    trailTightArm: float = 8.0
    trailTightPoints: float = 3.0
    microTargetPoints: float = 2.5
    stopPct: float = 0.0
    targetPct: float = 0.0
    mlWinProb: float = 0.5
    psychologyLabel: str = "NEUTRAL"
    exitBias: str = "BALANCED"
    # Pre-chart premium/structure invalidation — chart/edge must not crush below this.
    naturalStopPoints: float = 0.0
    reasoning: list[str] = None

    def __post_init__(self):
        if self.reasoning is None:
            self.reasoning = []

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "AdaptiveExitPlan":
        return cls(
            stopPoints=data.get("stopPoints", 3.0),
            targetPoints=data.get("targetPoints", 6.0),
            trailArmPoints=data.get("trailArmPoints", 3.0),
            trailKeepRatio=data.get("trailKeepRatio", 0.55),
            microTargetPoints=data.get("microTargetPoints", 2.5),
            trailStepPoints=data.get("trailStepPoints", 2.5),
            trailTightArm=data.get("trailTightArm", 8.0),
            trailTightPoints=data.get("trailTightPoints", 3.0),
            stopPct=data.get("stopPct", 0.0),
            targetPct=data.get("targetPct", 0.0),
            mlWinProb=data.get("mlWinProb", 0.5),
            psychologyLabel=data.get("psychologyLabel", "NEUTRAL"),
            exitBias=data.get("exitBias", "BALANCED"),
            naturalStopPoints=float(data.get("naturalStopPoints") or 0.0),
            reasoning=data.get("reasoning", []),
        )


def compute_adaptive_exit_plan(
    snap: SymbolSnapshot,
    strategy_type: StrategyType,
    psychology: PsychologyState,
    session_profile: OptimizedProfile,
    side: str = "CALL",
    confidence: float = 70.0,
    news: Optional[list[dict[str, Any]]] = None,
    *,
    entry_premium: Optional[float] = None,
    entry_velocity_3s: Optional[float] = None,
    explosion_tier: Optional[str] = None,
) -> AdaptiveExitPlan:
    """Derive SL, TP, and trailing parameters from ML + psychology + session."""
    settings = get_settings()
    ml = get_ml_engine()
    reasoning: list[str] = []

    ctx = _build_ml_context(snap, psychology, session_profile, side, confidence)
    features = ml.extract_features(type("Sig", (), {"side": type("S", (), {"value": side})(), "confidence": confidence})(), ctx)
    win_prob = ml.predict_win_probability(features)

    if strategy_type == StrategyType.SWING:
        return _swing_plan(settings, psychology, win_prob, reasoning)

    if strategy_type == StrategyType.EXPLOSIVE:
        top = snap.topExplosion or {}
        tier = explosion_tier or str(top.get("tier") or "EXPLODING")
        vel = entry_velocity_3s
        if vel is None:
            vel = float(top.get("velocity3s") or 0)
            if not vel and snap.explosiveRunner and snap.explosiveRunner.signal:
                vel = float(snap.explosiveRunner.signal.premiumVelocityPct or 0)
        premium = entry_premium
        if premium is None:
            premium = float(top.get("premium") or 0)
            if not premium and snap.explosiveRunner:
                premium = float(snap.explosiveRunner.premium or 0)
        premium = max(premium, 25.0)

        # Per-trade SL from premium + momentum — not a global fixed point value
        stop_pct = float(getattr(settings, "explosion_stop_pct_of_premium", 0.10) or 0.10)
        base_stop = max(settings.scalp_stop_min_points, premium * stop_pct)
        base_target = settings.explosion_target_standard
        trail_arm, trail_keep = settings.explosion_trail_arm_points, settings.explosion_trail_keep_ratio
        trail_step = settings.explosion_trail_step_points
        trail_tight_arm = settings.explosion_trail_tight_arm
        trail_tight_pts = settings.explosion_trail_tight_points
        micro = settings.explosion_micro_target_points
        reasoning.append(
            f"Explosion SL from premium {premium:.1f} × {stop_pct:.0%} = {base_stop:.1f}pt"
        )

        if vel >= 2.5:
            base_stop *= 1.25
            reasoning.append(f"Explosion vel {vel:.1f}% — wider adaptive SL")
        if vel >= 4.0:
            base_stop *= 1.15
        if tier == "ELITE":
            base_stop *= 1.12
            base_target = settings.explosion_target_elite
            trail_arm = max(trail_arm, 8.0)
            reasoning.append("ELITE explosion — wider SL + elite target")
        # High explosion score must not keep a flat ~8pt toy stop (Jul30 77400/77500).
        if float(confidence or 0) >= 90:
            base_stop *= 1.10
            reasoning.append(f"High explosion score {confidence:.0f} — wider calculated SL")
        daily_move = float(top.get("dailyMovePct") or top.get("openPremiumMove") or 0)
        if (
            settings.extreme_explosion_all_in_enabled
            and daily_move >= settings.extreme_explosion_elite_move_min_pct
        ):
            base_target = max(base_target, settings.explosion_target_elite * 1.6)
            trail_arm = max(trail_arm, settings.extreme_explosion_hold_min_best_points)
            trail_keep = min(0.82, trail_keep + 0.08)
            micro = max(micro, 5.0)
            reasoning.append(f"extreme_rip_{daily_move:.0f}pct_chart_hold")
    else:
        # Calculated scalp SL from entry premium (not fixed 3pt).
        # Jul27 23900 CE @121: fixed 3pt stopped a bullish rip; 10% ≈ 12pt breathes.
        premium = float(entry_premium or 0)
        if premium <= 0:
            top = snap.topExplosion or {}
            premium = float(top.get("premium") or 0)
        premium = max(premium, 25.0)
        pct = float(getattr(settings, "scalp_stop_pct_of_premium", 0.10) or 0.10)
        base_stop = max(settings.scalp_stop_min_points, premium * pct)
        # Session profile can only widen slightly — never collapse back to fixed 3pt.
        base_stop = max(base_stop, float(session_profile.stopPoints or 0))
        base_target = session_profile.targetPoints
        trail_arm = settings.scalp_trail_arm_points
        trail_keep = settings.scalp_trail_keep_ratio
        trail_step = settings.scalp_trail_step_points
        trail_tight_arm = settings.scalp_trail_tight_arm
        trail_tight_pts = settings.scalp_trail_tight_points
        micro = session_profile.microTargetPoints
        reasoning.append(
            f"Scalp SL from premium {premium:.1f} x {pct:.0%} = {base_stop:.1f}pt"
        )

    stop = base_stop
    target = base_target

    # ML tuning
    if win_prob >= 0.72:
        target *= 1.2
        trail_arm *= 1.15
        if strategy_type == StrategyType.EXPLOSIVE:
            stop *= 1.1
        reasoning.append(f"ML win prob {win_prob:.0%} — wider target")
    elif win_prob <= 0.42:
        stop = max(settings.scalp_stop_min_points, stop * 0.9)
        target = max(base_target * 0.92, target * 0.92)
        reasoning.append(f"ML win prob {win_prob:.0%} — slightly tighter SL/TP")

    # Psychology tuning
    if psychology.exit_bias == "TIGHT_STOPS":
        stop = max(settings.scalp_stop_min_points, stop * 0.92)
        target = max(base_target * 0.95, target * 0.95)
        micro *= 0.95
        reasoning.append(f"Psychology {psychology.label} — modestly tighter stops")
    elif psychology.exit_bias == "LET_RUNNERS":
        target *= 1.25
        trail_arm *= 1.2
        trail_keep = min(0.75, trail_keep + 0.05)
        if strategy_type == StrategyType.EXPLOSIVE:
            stop *= 1.15
        reasoning.append(f"Psychology {psychology.label} — let runners run")
    elif psychology.exit_bias == "TIGHT_TRAIL":
        trail_arm *= 0.7
        trail_keep = max(0.5, trail_keep - 0.05)
        reasoning.append("Euphoria — early trail arm")

    # News event risk
    if news:
        bearish = sum(1 for n in news[:5] if n.get("sentiment") == "BEARISH")
        bullish = sum(1 for n in news[:5] if n.get("sentiment") == "BULLISH")
        if side == "CALL" and bearish >= 3:
            stop *= 0.85
            reasoning.append("Bearish news — tighten call stops")
        if side == "PUT" and bullish >= 3:
            stop *= 0.85
            reasoning.append("Bullish news — tighten put stops")

    # TQS boost
    tqs = snap.tradeQualityScore or 50
    if tqs >= 80:
        target *= 1.1
    elif tqs < 60:
        stop *= 0.9

    if strategy_type == StrategyType.EXPLOSIVE:
        if session_profile.sessionLabel in ("momentum_rally", "open_drive"):
            stop = max(settings.scalp_stop_min_points, stop * 1.12)
            trail_arm *= 1.1
            target = max(target, session_profile.targetPoints)
            reasoning.append(f"{session_profile.sessionLabel} — ride rally, wider adaptive SL")

    stop_floor = settings.scalp_stop_min_points
    natural_stop = 0.0
    if strategy_type == StrategyType.EXPLOSIVE:
        # Jul30: flat 20pt cap erased ELITE/velocity widening then chart crushed to ~8pt.
        stop_cap_pct = float(
            getattr(settings, "explosion_stop_max_pct_of_premium", 0.18) or 0.18
        )
        stop_abs_max = float(
            getattr(settings, "explosion_stop_abs_max_points", 40.0) or 40.0
        )
        from app.engines.nifty_expiry_sensex_parity import (
            resolve_nifty_expiry_stop_abs_max_points,
        )

        _sym = str(getattr(snap, "symbol", "") or "").upper()
        nifty_cap = resolve_nifty_expiry_stop_abs_max_points(_sym, snap, settings=settings)
        if nifty_cap is not None:
            stop_abs_max = min(stop_abs_max, nifty_cap)
        stop_cap = min(stop_abs_max, max(12.0, premium * stop_cap_pct))
        natural_stop = round(min(stop_cap, max(stop_floor, stop)), 2)
    else:
        stop_cap = float(getattr(settings, "scalp_stop_max_points", 15.0) or 15.0)
        # Scalps also stamp natural so chart/edge cannot crush below premium floor.
        natural_stop = round(min(stop_cap, max(stop_floor, stop)), 2)
    target_floor = base_target * 0.95 if strategy_type != StrategyType.EXPLOSIVE else settings.explosion_target_standard * 0.85

    return AdaptiveExitPlan(
        stopPoints=round(min(stop_cap, max(stop_floor, stop)), 2),
        targetPoints=round(max(target_floor, target), 2),
        trailArmPoints=round(max(1.5, trail_arm), 2),
        trailKeepRatio=round(trail_keep, 2),
        trailStepPoints=round(max(1.0, trail_step), 2),
        trailTightArm=round(trail_tight_arm, 2),
        trailTightPoints=round(max(1.0, trail_tight_pts), 2),
        microTargetPoints=round(max(1.5, micro), 2),
        mlWinProb=round(win_prob, 3),
        psychologyLabel=psychology.label,
        exitBias=psychology.exit_bias,
        naturalStopPoints=natural_stop,
        reasoning=reasoning,
    )


def apply_chart_exit_tuning(
    plan: AdaptiveExitPlan,
    snap: SymbolSnapshot,
    side: str,
    entry_premium: float,
    *,
    local_base_premium: Optional[float] = None,
) -> AdaptiveExitPlan:
    """Merge multi-chart SL/TP/trail levels into adaptive plan."""
    from app.engines.chart_exit_levels import merge_chart_into_exit_plan

    merged = merge_chart_into_exit_plan(
        plan.to_dict(),
        snap,
        side,
        entry_premium,
        local_base_premium=local_base_premium,
    )
    return AdaptiveExitPlan.from_dict(merged)


def _swing_plan(settings, psychology: PsychologyState, win_prob: float, reasoning: list[str]) -> AdaptiveExitPlan:
    target_pct = settings.swing_target_pct
    stop_pct = settings.swing_stop_pct
    if psychology.exit_bias == "LET_RUNNERS":
        target_pct *= 1.15
        reasoning.append("Swing: greed — higher TP%")
    elif psychology.exit_bias == "TIGHT_STOPS":
        stop_pct *= 0.85
        target_pct *= 0.9
        reasoning.append("Swing: fear — tighter SL%")
    if win_prob >= 0.7:
        target_pct *= 1.1
    return AdaptiveExitPlan(
        stopPoints=0,
        targetPoints=0,
        trailArmPoints=0,
        trailKeepRatio=settings.swing_trail_keep,
        microTargetPoints=0,
        stopPct=round(stop_pct, 2),
        targetPct=round(target_pct, 2),
        mlWinProb=round(win_prob, 3),
        psychologyLabel=psychology.label,
        exitBias=psychology.exit_bias,
        reasoning=reasoning,
    )


def predict_entry_ml_win_prob(
    snap: SymbolSnapshot,
    *,
    side: str,
    confidence: float = 70.0,
    news: Optional[list[dict[str, Any]]] = None,
) -> float:
    """ML win probability for a candidate entry (same features as adaptive exit plan)."""
    settings = get_settings()
    if not getattr(settings, "adaptive_exits_enabled", True):
        return 0.5

    from app.engines.psychology_engine import PsychologyState, analyze_psychology
    from app.engines.simple_profit import get_session_targets

    ps_data = snap.psychology or {}
    if ps_data:
        psychology = PsychologyState(
            score=ps_data.get("score", 0),
            label=ps_data.get("label", "NEUTRAL"),
            exit_bias=ps_data.get("exitBias", "BALANCED"),
            news_bias=ps_data.get("newsBias", "NEUTRAL"),
            breadth_bias=ps_data.get("breadthBias", "NEUTRAL"),
        )
    else:
        psychology = analyze_psychology(snap, news)

    profile = snap.optimizedProfile or get_session_targets()
    ml = get_ml_engine()
    ctx = _build_ml_context(snap, psychology, profile, side, confidence)
    sig = type(
        "Sig",
        (),
        {
            "side": type("S", (), {"value": side})(),
            "confidence": confidence,
        },
    )()
    features = ml.extract_features(sig, ctx)
    return float(ml.predict_win_probability(features))


def _build_ml_context(
    snap: SymbolSnapshot,
    psychology: PsychologyState,
    profile: OptimizedProfile,
    side: str,
    confidence: float,
) -> dict[str, Any]:
    from datetime import datetime
    from zoneinfo import ZoneInfo
    IST = ZoneInfo("Asia/Kolkata")
    now = datetime.now(IST)
    return {
        "tqs": snap.tradeQualityScore,
        "delta_velocity": snap.orderflow.deltaVelocity,
        "volume_accel": snap.orderflow.volumeAcceleration,
        "breakout_vel": snap.orderflow.breakoutVelocity,
        "tick_momentum": snap.orderflow.tickMomentum,
        "breadth_score": snap.breadth.score,
        "iv_expansion": snap.greeks.ivExpansion,
        "iv_rank": snap.greeks.ivRank,
        "pcr": snap.pcr or 1.0,
        "liquidity_score": max((h.liquidityScore for h in snap.heatmap), default=50),
        "velocity_pct": snap.explosiveRunner.signal.premiumVelocityPct if snap.explosiveRunner.signal else 0,
        "regime": snap.regime.value if hasattr(snap.regime, "value") else str(snap.regime),
        "session": profile.sessionLabel,
        "hour_ist": now.hour + now.minute / 60,
    }


def evaluate_adaptive_scalp_exit(
    trade: PaperTrade,
    current_premium: float,
    plan: AdaptiveExitPlan,
    profile: OptimizedProfile,
    lot_multiplier: int,
) -> tuple[Optional[str], float]:
    """Scalp exit using adaptive plan (wraps simple_profit rules with dynamic levels)."""
    from datetime import datetime
    from app.models.schemas import OptimizedProfile as OP

    adapted = OP(
        targetPoints=plan.targetPoints,
        stopPoints=plan.stopPoints,
        microTargetPoints=plan.microTargetPoints,
        maxHoldSeconds=profile.maxHoldSeconds,
        sessionLabel=profile.sessionLabel,
    )
    if plan.exitBias == "LET_RUNNERS" or plan.mlWinProb >= 0.72:
        adapted = OP(
            targetPoints=adapted.targetPoints,
            stopPoints=adapted.stopPoints,
            microTargetPoints=adapted.microTargetPoints,
            maxHoldSeconds=int(adapted.maxHoldSeconds * 1.25),
            sessionLabel=adapted.sessionLabel,
        )
    from app.engines.simple_profit import evaluate_exit

    exit_reason, pnl = evaluate_exit(
        trade,
        current_premium,
        adapted,
        lot_multiplier,
        trail_arm=plan.trailArmPoints,
        trail_keep=plan.trailKeepRatio,
        trail_step=plan.trailStepPoints,
        trail_tight_arm=plan.trailTightArm,
        trail_tight_pts=plan.trailTightPoints,
    )
    return exit_reason, pnl


def evaluate_adaptive_explosion_exit(
    trade: PaperTrade,
    current_premium: float,
    plan: AdaptiveExitPlan,
    tier: str,
    lot_multiplier: int,
    *,
    current_velocity_3s: float = 0.0,
) -> tuple[Optional[str], float]:
    """Explosion exits — per-trade adaptive SL/trail; no fixed global stop."""
    from datetime import datetime
    from zoneinfo import ZoneInfo

    from app.engines.explosion_profit import (
        evaluate_explosion_exit,
        explosion_exit_params_from_plan,
    )

    IST = ZoneInfo("Asia/Kolkata")
    params = explosion_exit_params_from_plan(plan, tier)
    exit_reason, pnl = evaluate_explosion_exit(
        trade,
        current_premium,
        tier,
        lot_multiplier,
        params=params,
        live_velocity_3s=current_velocity_3s,
    )
    if exit_reason:
        return exit_reason, pnl

    pnl_pts = current_premium - trade.entryPremium
    best = max(trade.bestPnlPoints, pnl_pts)
    pnl_inr = pnl_pts * trade.lots * lot_multiplier

    from app.engines.bullish_hold import direction_aligned_with_breadth
    from app.models.schemas import StrategyType

    min_arm = plan.trailArmPoints
    ctx = trade.entryContext or {}
    from app.engines.ict_breakout_monitor import ict_trail_arm_multiplier

    min_arm *= ict_trail_arm_multiplier(trade)
    extreme_hold = bool(ctx.get("extremeAllInBypass"))
    from app.engines.confidence_hold import should_defer_profit_lock, is_confidence_runner_hold
    from app.engines.explosion_confidence import trade_is_high_conviction
    from app.engines.moment_stage_trail import trade_uses_moment_stage_ladder

    if trade.strategyType == StrategyType.EXPLOSIVE:
        if direction_aligned_with_breadth(trade):
            min_arm = max(min_arm, 4.0)
        elif extreme_hold:
            min_arm = max(min_arm, float(get_settings().extreme_explosion_hold_min_best_points))
        if is_confidence_runner_hold(trade):
            min_arm = max(min_arm, plan.targetPoints * 0.45)

    # Aug12 NIFTY 24350 PE: explosion/stage path correctly held (best +36.7 → ~₹135,
    # stage/HC floor still green) then this fallback cut at +20pt (~₹120) using the
    # stamped plan keep 0.56 — undoing LET_RUNNERS / high-conviction / stage ladder.
    if trade_uses_moment_stage_ladder(trade) or bool(ctx.get("maxProfitCapture")):
        return None, pnl_inr

    settings = get_settings()
    keep = float(plan.trailKeepRatio or 0.0)
    if trade_is_high_conviction(trade) and best >= float(
        getattr(settings, "runner_min_best_points", 6.0) or 6.0
    ):
        hc_keep = float(getattr(settings, "high_conviction_trail_keep_ratio", 0.30) or 0.30)
        keep = min(keep, hc_keep)

    if best >= min_arm and keep > 0 and pnl_pts < best * keep:
        if not should_defer_profit_lock(
            trade, best, target_points=plan.targetPoints, pnl_pts=pnl_pts,
        ):
            from app.engines.profit_lock_hold import hold_profit_lock_below_entry

            if not hold_profit_lock_below_entry(
                trade, "adaptive_trail_sl", current_premium, settings=settings
            ):
                return "adaptive_trail_sl", pnl_inr

    return None, pnl_inr


def evaluate_adaptive_swing_exit(
    trade: PaperTrade,
    current_premium: float,
    plan: AdaptiveExitPlan,
    lot_multiplier: int,
) -> tuple[Optional[str], float]:
    from app.engines.swing_profit import evaluate_swing_exit

    trade.entryContext = trade.entryContext or {}
    if plan.targetPct:
        trade.entryContext["targetPct"] = plan.targetPct
    if plan.stopPct:
        trade.entryContext["stopPct"] = plan.stopPct
    return evaluate_swing_exit(trade, current_premium, lot_multiplier)
