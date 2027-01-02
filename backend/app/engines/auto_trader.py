"""Auto trader — paper execution with simple profit mode."""

import asyncio
import logging
import math
import threading
import time as _time
import uuid
from datetime import datetime
from typing import Any, Optional
from zoneinfo import ZoneInfo

from app.config import get_settings
from app.engines.rejection_context import (
    compact_gate_meta,
    exec_reject_exemption_fields,
    reject_context_fields,
)
from app.engines.daily_18pct_strategy import (
    compute_trading_limits,
    scale_lots_for_limits,
    set_session_limits,
    get_session_limits,
)
from app.engines.daily_profit_strategy import DailyCalibration
from app.engines.capital_allocator import _capital_base_for_stages
from app.engines.ai_learning import get_ai_learning
from app.engines.risk_engine import RiskEngine
from app.engines.explosion_profit import evaluate_explosion_exit, record_explosion_stop
from app.engines.swing_profit import evaluate_swing_exit
from app.engines.adaptive_exits import (
    AdaptiveExitPlan,
    compute_adaptive_exit_plan,
    evaluate_adaptive_explosion_exit,
    evaluate_adaptive_scalp_exit,
    evaluate_adaptive_swing_exit,
)
from app.engines.chart_exit_levels import refresh_open_trade_chart_plan, update_live_chart_trail
from app.engines.capital_allocator import (
    RankedAllocation,
    cap_lots_to_allocation,
    effective_ranked_allocation,
    one_lot_unit_cost_inr,
    capital_book_summary,
    clamp_lots,
    compute_lots,
    compute_session_pnl,
    get_capital_snapshot,
    get_lot_sizes_meta,
    lot_multiplier,
    next_ranked_allocation_rank,
    ranked_allocation_for_state,
    refresh_capital_from_upstox,
    reset_session_profit_gate,
    set_manual_capital_limit,
    tune_exit_plan_for_position,
    update_daily_profit_gate,
)
from app.engines.symbol_cooldown import record_symbol_result, reset_symbol_cooldowns
from app.engines.instrument_cooldown import record_instrument_close, record_instrument_entry
from app.engines.preorder_rejection_suppression import (
    reset_preorder_rejection_suppressions,
    suppress_after_preorder_rejection,
)
from app.engines.chop_day_guards import (
    apply_tiered_lot_cap,
    chop_guard_summary,
    is_loss_streak_elite_bypass_candidate,
    is_large_loss_pause_elite_candidate,
    record_session_trade_close,
    reset_session_guards,
    resolve_daily_trade_cap,
    resolve_session_entry_pause,
)
from app.engines.whipsaw_guards import (
    check_session_whipsaw_pause,
    record_trade_close as record_whipsaw_close,
)
from app.engines.edge_engine import (
    check_edge_realtime_exit,
    compute_entry_edge,
    scale_lots_by_edge,
    session_pf_feedback,
    tune_plan_with_edge,
)
from app.engines.trade_selector import EntryCandidate, diagnose_missed_entries, find_best_entry
from app.engines.paper_slippage import (
    apply_entry_fill,
    exit_premium_for_trade,
    finalize_closed_pnl_inr,
    mark_to_market,
    should_simulate_slippage,
)
from app.engines.simple_profit import (
    evaluate_exit,
    get_session_targets,
)
from app.models.schemas import (
    AutoTraderState,
    PaperTrade,
    Side,
    StrategyType,
    SymbolSnapshot,
    TradeMastermind,
)
from app.engines.quick_sideways import (
    cap_quick_sideways_lots,
    evaluate_quick_sideways_exit,
    get_quick_sideways_profile,
    snapshot_in_chop,
)
from app.engines.worst_day_itm_fade import (
    cap_worst_day_itm_fade_lots,
    evaluate_worst_day_itm_fade_exit,
    get_worst_day_itm_fade_profile,
)
from app.engines.session_timing import entries_allowed_now, entry_window_label, explosion_entries_allowed_now
from app.engines.open_trade_exit_health import (
    clear_exit_eval_gap,
    note_exit_eval_gap,
    note_exit_order_pending,
)
from app.engines.snapshot_fast import resolve_trade_premium
from app.services.tick_store import get_ltp
from app.services import trade_store
from app.services.order_executor import (
    find_existing_exit_order,
    live_order_fill,
    live_order_fill_complete,
    live_order_fill_rejected,
    place_entry_order,
    entry_settle_decision,
    pending_entry_resolution,
    place_exit_order,
    settle_entry_fill,
)
from app.services.paper_broker import simulate_entry_order, simulate_exit_order
from app.services.upstox import (
    UpstoxClient,
    UpstoxError,
    effective_market_phase_for_session,
    get_market_phase,
)

logger = logging.getLogger(__name__)
IST = ZoneInfo("Asia/Kolkata")

# Singleton state
_auto_trader_state: Optional[AutoTraderState] = None
_risk_engine = RiskEngine()
_calibration = DailyCalibration()
_capital_inr: float = 500_000
_exit_claims: dict[str, object] = {}
_exit_claims_guard = threading.Lock()
_entry_claims: dict[str, object] = {}
_entry_claims_guard = threading.Lock()
# One trader pass at a time. A second pass returns immediately so the monitor
# loop can keep the entry scan and radar heartbeat moving.
# The flag is set before any await. An asyncio.Lock yields inside acquire, so
# several passes started in the same beat all see it free and then wait. The
# in-flight pass then waits for claim conflicts those waiters never log, and
# the backend job sits until the 15-minute timeout cancels it.
_process_running: bool = False


# Pre-order rejects that only mean "one lot costs more than this sleeve" (the pick itself
# passed every other gate checked so far) — the cycle may try the next-best pick.
UNAFFORDABLE_REJECT_REASONS = frozenset({
    "ftv_capital_insufficient_for_one_lot",
    "ftv_allocation_below_one_lot",
    # One lot costs more than the per-trade cap: try the next-best pick, do not burn the cycle.
    "per_trade_capital_exceeded",
})


def _release_exit_claim(trade_id: str, token: object) -> None:
    """Release only the matching attempt, never a newer retry's claim."""
    with _exit_claims_guard:
        if _exit_claims.get(trade_id) is token:
            _exit_claims.pop(trade_id, None)


def _try_claim_exit(trade_id: str) -> object | None:
    """Atomically claim one trade without awaiting or serializing other trades."""
    token = object()
    with _exit_claims_guard:
        if trade_id in _exit_claims:
            return None
        _exit_claims[trade_id] = token
    task = asyncio.current_task()
    if task is not None:
        task.add_done_callback(lambda _task: _release_exit_claim(trade_id, token))
    return token


def _release_entry_claim(candidate_key: str, token: object) -> None:
    """Release only the matching selected-to-open attempt."""
    with _entry_claims_guard:
        if _entry_claims.get(candidate_key) is token:
            _entry_claims.pop(candidate_key, None)


def _try_claim_entry(candidate_key: str) -> object | None:
    """Atomically allow one cycle through preorder for a contract."""
    token = object()
    with _entry_claims_guard:
        if candidate_key in _entry_claims:
            return None
        _entry_claims[candidate_key] = token
    task = asyncio.current_task()
    if task is not None:
        task.add_done_callback(
            lambda _task: _release_entry_claim(candidate_key, token)
        )
    return token


async def refresh_trading_capital(client, *, force: bool = False) -> None:
    """Pull Upstox margin and sync risk engine exposure limits."""
    from app.engines.capital_allocator import should_use_live_broker_capital

    if should_use_live_broker_capital():
        snap = await refresh_capital_from_upstox(client, force=force)
    else:
        from app.engines.capital_allocator import ensure_paper_sizing_capital

        snap = ensure_paper_sizing_capital()
    global _capital_inr
    _capital_inr = snap.availableMarginInr
    settings = get_settings()
    from app.models.schemas import RiskProfile
    profile = _risk_engine.profile
    profile.maxExposureInr = snap.maxExposureInr
    profile.maxOpenTrades = settings.aggressive_max_open_scalps if settings.aggressive_lot_sizing else profile.maxOpenTrades
    _risk_engine.set_profile(profile)


_state_loaded: bool = False


def _closed_trade_from_store_row(
    row: dict,
    *,
    fallback_id: str,
    session_date: str,
) -> PaperTrade:
    """Rebuild a closed paper trade without dropping the peak the gates read.

    A restart used to keep pnlInr and forget pnlPoints, bestPnlPoints, and
    maxLtp. Same-strike reentry and peak-fade then treated a real winner as flat.
    """
    raw = dict(row)
    raw["id"] = str(raw.get("id") or fallback_id)
    raw["status"] = "CLOSED"
    raw["sessionDate"] = str(raw.get("sessionDate") or session_date)
    if not raw.get("side"):
        raw["side"] = "CALL"
    if not raw.get("strategyType"):
        raw["strategyType"] = "EXPLOSIVE"
    if not isinstance(raw.get("entryContext"), dict):
        raw["entryContext"] = {}
    try:
        entry = float(raw.get("entryPremium") or 0)
    except (TypeError, ValueError):
        entry = 0.0
    try:
        current = float(raw.get("currentPremium") or raw.get("exitPremium") or entry)
    except (TypeError, ValueError):
        current = entry
    if raw.get("currentPremium") is None:
        raw["currentPremium"] = current
    if raw.get("pnlPoints") is None:
        raw["pnlPoints"] = current - entry
    if raw.get("bestPnlPoints") is None:
        ctx_best = raw["entryContext"].get("bestPnlPoints")
        try:
            raw["bestPnlPoints"] = float(ctx_best) if ctx_best is not None else float(raw["pnlPoints"])
        except (TypeError, ValueError):
            raw["bestPnlPoints"] = float(raw["pnlPoints"] or 0)
    if raw.get("lots") in (None, ""):
        raw["lots"] = 1
    return PaperTrade.model_validate(raw)


def _ensure_state_loaded() -> None:
    """Restore open + today's closed paper trades from persistent store after restart."""
    global _auto_trader_state, _state_loaded
    if _state_loaded:
        return
    _state_loaded = True
    if not _auto_trader_state:
        return

    saved = trade_store.load_open_trades()
    if saved:
        seen_open_ids = {trade.id for trade in _auto_trader_state.openPaperTrades}
        for raw in saved:
            try:
                trade = PaperTrade(**raw)
                if trade.status == "OPEN" and trade.id not in seen_open_ids:
                    _auto_trader_state.openPaperTrades.append(trade)
                    seen_open_ids.add(trade.id)
            except Exception as e:
                logger.warning("Failed to restore open trade: %s", e)
        if saved:
            logger.info("Restored %d open paper trades from store", len(_auto_trader_state.openPaperTrades))

    try:
        today = datetime.now(IST).strftime("%Y-%m-%d")
        reset_at = trade_store.get_session_reset_at()
        day = trade_store.get_day_detail(today)
        restored_closed = 0
        seen_ids = {t.id for t in _auto_trader_state.closedPaperTrades}
        for row in day.get("trades", []):
            if row.get("status") != "CLOSED":
                continue
            exit_reason = str(row.get("exitReason") or "")
            if exit_reason in ("SESSION_RESET", "manual_reset"):
                continue
            tid = str(row.get("id", ""))
            if tid and tid in seen_ids:
                continue
            from app.engines.session_trade_integrity import is_phantom_trade_row

            if is_phantom_trade_row(row):
                continue
            closed_raw = row.get("closedAt")
            if reset_at and closed_raw:
                try:
                    closed_at = datetime.fromisoformat(str(closed_raw))
                    if closed_at <= reset_at:
                        continue
                except ValueError:
                    pass
            try:
                if not row.get("exitReason"):
                    row = {**row, "exitReason": exit_reason}
                _auto_trader_state.closedPaperTrades.append(
                    _closed_trade_from_store_row(
                        row,
                        fallback_id=tid or f"restored-{restored_closed}",
                        session_date=today,
                    )
                )
                restored_closed += 1
            except Exception as e:
                logger.warning("Failed to restore closed trade %s: %s", tid, e)
        if restored_closed:
            logger.info("Restored %d closed paper trades for %s", restored_closed, today)
        from app.engines.session_trade_integrity import purge_phantom_trades_from_state

        purged = purge_phantom_trades_from_state(_auto_trader_state)
        if purged:
            logger.warning("Purged %d phantom trades from session state", purged)
        if restored_closed or purged:
            from app.engines.session_trade_integrity import prune_prior_session_closed_trades

            prune_prior_session_closed_trades(_auto_trader_state)
            _auto_trader_state.dailyReport = _calibration.build_report(
                _auto_trader_state.closedPaperTrades
            )
    except Exception as e:
        logger.warning("Failed to hydrate closed trades: %s", e)
    if bool(getattr(get_settings(), "session_brakes_restore_on_startup_enabled", True)):
        try:
            from app.engines.session_brakes_restore import restore_session_brakes
            from app.process_info import record_startup_restore

            record_startup_restore(
                "sessionBrakes", restore_session_brakes(_auto_trader_state)
            )
        except Exception as e:
            logger.warning("Failed to restore session brakes: %s", e)


def _build_context(snap: Optional[SymbolSnapshot], extra: Optional[dict] = None) -> dict:
    from app.engines.entry_context import snapshot_chart_context

    ctx: dict = dict(extra or {})
    if snap:
        ctx.update(snapshot_chart_context(snap))
        ctx.update({
            "tqs": snap.tradeQualityScore,
            "regime": snap.regime.value if hasattr(snap.regime, "value") else snap.regime,
            "spot": snap.spot,
            "session": snap.optimizedProfile.sessionLabel if snap.optimizedProfile else "",
        })
        if snap.psychology:
            ctx["psychology"] = snap.psychology.get("label")
    return ctx


def _attach_exit_plan(
    snap: SymbolSnapshot,
    strategy_type: StrategyType,
    side: str,
    confidence: float,
    news: Optional[list[dict]] = None,
    *,
    entry_premium: Optional[float] = None,
    entry_velocity_3s: Optional[float] = None,
    explosion_tier: Optional[str] = None,
    local_base_premium: Optional[float] = None,
    strike: Optional[float] = None,
) -> dict[str, Any]:
    """Build ML + psychology adaptive SL/TP plan for a new trade."""
    settings = get_settings()
    if not settings.adaptive_exits_enabled:
        return {}

    from app.engines.psychology_engine import PsychologyState, analyze_psychology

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
    plan = compute_adaptive_exit_plan(
        snap,
        strategy_type,
        psychology,
        profile,
        side=side,
        confidence=confidence,
        news=news,
        entry_premium=entry_premium,
        entry_velocity_3s=entry_velocity_3s,
        explosion_tier=explosion_tier,
    )
    from app.engines.chart_exit_levels import merge_chart_into_exit_plan

    # Prefer explicit ICT base; else snap topExplosion ictBasePremium (same contract only).
    base_prem = float(local_base_premium or 0)
    if base_prem <= 0:
        base_prem = top_explosion_base_for_contract(snap, side, strike)

    # Return full merged dict (not AdaptiveExitPlan) so localSupportStopPoints /
    # chartExitSources / naturalStopPoints survive into the trade exit plan.
    return merge_chart_into_exit_plan(
        plan.to_dict(),
        snap,
        side,
        float(entry_premium or snap.spot or 50),
        local_base_premium=base_prem if base_prem > 0 else None,
    )


def top_explosion_base_for_contract(
    snap: SymbolSnapshot,
    side: Any,
    strike: Optional[float],
) -> float:
    """ICT base of ``snap.topExplosion`` only when it is the same contract (CE and PE).

    Dec 23 SENSEX 83000 CE @₹259 had no ICT base of its own and borrowed the radar top
    alert's base ₹564.8 — another strike — for sizing, the exit plan and the entry
    context. ``strike=None`` keeps the legacy any-top fallback for callers without one.
    """
    top = snap.topExplosion or {}
    if not top:
        return 0.0
    try:
        base = float(top.get("ictBasePremium") or 0)
    except (TypeError, ValueError):
        return 0.0
    if base <= 0:
        return 0.0
    if strike is None or not bool(
        getattr(get_settings(), "top_alert_base_same_contract_only", True)
    ):
        return base
    side_v = str(getattr(side, "value", side) or "").upper()
    if str(top.get("side") or "").upper() != side_v:
        return 0.0
    try:
        top_strike = float(top.get("strike") or 0)
    except (TypeError, ValueError):
        return 0.0
    if top_strike <= 0 or abs(top_strike - float(strike)) > 0.5:
        return 0.0
    top_sym = str(top.get("symbol") or "").upper()
    snap_sym = str(getattr(snap, "symbol", "") or "").upper()
    if top_sym and snap_sym and top_sym != snap_sym:
        return 0.0
    return base


def _trade_premium_velocity(snap: SymbolSnapshot, trade: PaperTrade) -> float:
    """Live premium velocity % for this leg — used to avoid adaptive SL during expansion."""
    instrument_key = str((trade.entryContext or {}).get("instrumentKey") or "")
    if instrument_key:
        from app.services.tick_store import get_velocity_pct

        ws_velocity = get_velocity_pct(instrument_key, window_seconds=3.0)
        if ws_velocity is not None:
            return float(ws_velocity)

    side_v = trade.side.value
    strike = trade.strike
    for entry in snap.explosiveRunnerWatchlist or []:
        if str(entry.get("side", "")).upper() != side_v:
            continue
        if abs(float(entry.get("strike") or 0) - strike) > 0.5:
            continue
        return float(entry.get("premiumVelocityPct") or 0)
    runner = snap.explosiveRunner
    if runner and runner.side == trade.side and runner.signal:
        if abs(float(runner.strike or 0) - strike) <= 0.5:
            return float(runner.signal.premiumVelocityPct or 0)
    top = snap.topExplosion or {}
    if str(top.get("side", "")).upper() == side_v:
        from app.engines.moneyness import strike_step

        near = max(50.0, float(strike_step(str(trade.symbol or ""))))
        if abs(float(top.get("strike") or 0) - strike) <= near:
            return float(top.get("velocity3s") or 0)
    return 0.0


def _trade_premium_velocity_points(snap: SymbolSnapshot, trade: PaperTrade) -> float:
    """Premium velocity in points for exit gates (converts WS % to points)."""
    from app.engines.explosion_profit import premium_velocity_pct_to_points

    raw_pct = _trade_premium_velocity(snap, trade)
    return premium_velocity_pct_to_points(raw_pct, float(trade.entryPremium or 0))


def _stamp_entry_ltp_multiple_captures(
    ctx: dict[str, Any],
    peak_before: float,
    peak_after: float,
    entry: float,
    crossed_at: datetime,
) -> None:
    """Record first IST time peak sanitized LTP crosses each integer N× entry (N ≥ 2)."""
    settings = get_settings()
    if not bool(getattr(settings, "trade_entry_multiple_capture_enabled", True)):
        return
    if entry <= 0 or peak_after <= peak_before + 1e-9:
        return
    max_n = int(getattr(settings, "trade_entry_multiple_capture_max_n", 20) or 20)
    max_n = max(2, min(max_n, 50))
    key = "entryLtpMultipleCaptures"
    raw = ctx.get(key)
    existing: list[dict[str, Any]] = [dict(x) for x in raw] if isinstance(raw, list) else []
    have = set()
    for row in existing:
        try:
            have.add(int(row.get("n", 0)))
        except (TypeError, ValueError):
            continue
    eps = 1e-6
    for n in range(2, max_n + 1):
        thr = n * entry
        if thr > peak_after + eps:
            break
        if n in have:
            continue
        if peak_before + eps < thr <= peak_after + eps:
            existing.append(
                {
                    "n": n,
                    "thresholdLtp": round(thr, 2),
                    "at": crossed_at.isoformat(),
                    "peakLtp": round(peak_after, 2),
                },
            )
            have.add(n)
    if existing:
        existing.sort(key=lambda r: int(r.get("n", 0)))
        ctx[key] = existing


def _record_observed_max_ltp(trade: PaperTrade, current_ltp: float) -> None:
    """Persist the highest raw market LTP independently of simulated fill marks."""
    def _finite_positive(value: Any) -> float:
        try:
            parsed = float(value or 0)
        except (TypeError, ValueError):
            return 0.0
        return parsed if math.isfinite(parsed) and parsed > 0 else 0.0

    try:
        current = float(current_ltp)
    except (TypeError, ValueError):
        return
    if not math.isfinite(current) or current <= 0:
        return

    ctx = dict(trade.entryContext or {})
    peak_before = max(
        _finite_positive(trade.maxLtp),
        _finite_positive(ctx.get("maxLtp")),
        _finite_positive(trade.entryPremium),
    )
    crossed_at: Optional[datetime] = None
    if current > peak_before:
        crossed_at = datetime.now(IST)
        trade.maxLtpAt = crossed_at
        ctx["maxLtpAt"] = trade.maxLtpAt.isoformat()
    peak_after = max(peak_before, current)
    trade.maxLtp = round(peak_after, 2)
    ctx["maxLtp"] = trade.maxLtp
    entry = _finite_positive(trade.entryPremium)
    if crossed_at is not None:
        _stamp_entry_ltp_multiple_captures(ctx, peak_before, peak_after, entry, crossed_at)
    if entry > 0 and peak_after > entry:
        best_pts = round(peak_after - entry, 2)
        if best_pts > _finite_positive(trade.bestPnlPoints):
            trade.bestPnlPoints = best_pts
    giveback = max(0.0, peak_after - current)
    ctx["givebackFromMaxLtpPoints"] = round(giveback, 2)
    ctx["givebackFromMaxLtpPct"] = round(giveback / peak_after * 100.0, 3) if peak_after > 0 else 0.0
    trade.entryContext = ctx


def _mark_open_trade_ltp(
    trade: PaperTrade,
    raw_ltp: float,
    *,
    snap: Optional[SymbolSnapshot] = None,
    instrument_key: Optional[str] = None,
) -> Optional[float]:
    from app.engines.ltp_sanity import apply_open_trade_mark, reconcile_max_ltp

    accepted = apply_open_trade_mark(
        trade,
        raw_ltp,
        snap=snap,
        instrument_key=instrument_key,
    )
    if accepted is None:
        return None
    _record_observed_max_ltp(trade, accepted)
    reconcile_max_ltp(trade)
    return accepted


def _record_open_trade_tick_peak(instrument_key: str, ltp: float) -> None:
    """Capture sub-200ms spikes before the throttled exit evaluator runs."""
    state = _auto_trader_state
    if state is None:
        return
    key = str(instrument_key or "").replace(":", "|")
    for trade in state.openPaperTrades:
        trade_key = str((trade.entryContext or {}).get("instrumentKey") or "").replace(
            ":", "|",
        )
        if trade_key and trade_key == key:
            _mark_open_trade_ltp(trade, ltp, instrument_key=key)


from app.services.tick_store import on_tick as _on_tick

_on_tick(_record_open_trade_tick_peak)


async def _checkpoint_open_trade_if_due(trade: PaperTrade, settings: Any) -> None:
    """Durably checkpoint peak/trail state without blocking the tick-fast loop."""
    ctx = trade.entryContext or {}
    interval = max(
        0.5,
        float(getattr(settings, "trade_mark_persist_seconds", 2.0) or 2.0),
    )
    last_raw = ctx.get("tradeMarkPersistedAt")
    if last_raw:
        try:
            last = datetime.fromisoformat(str(last_raw))
            if last.tzinfo is None:
                last = last.replace(tzinfo=IST)
            if (datetime.now(IST) - last.astimezone(IST)).total_seconds() < interval:
                return
        except (TypeError, ValueError):
            pass
    await asyncio.to_thread(trade_store.record_trade_mark, trade)
    if trade.entryContext is None:
        trade.entryContext = {}
    trade.entryContext["tradeMarkPersistedAt"] = datetime.now(IST).isoformat()


def _exit_plan_for_trade(
    trade: PaperTrade,
    snap: SymbolSnapshot,
    news: Optional[list[dict]] = None,
) -> dict[str, Any]:
    """Resolve or rebuild per-trade adaptive exit plan."""
    ctx = trade.entryContext or {}
    plan_dict = ctx.get("exitPlan")
    if plan_dict:
        return plan_dict
    if not get_settings().adaptive_exits_enabled:
        return {}
    confidence = float(
        ctx.get("explosionScore") or ctx.get("confidence") or ctx.get("selectionScore") or 70,
    )
    return _attach_exit_plan(
        snap,
        trade.strategyType,
        trade.side.value,
        confidence,
        news,
        entry_premium=trade.entryPremium,
        entry_velocity_3s=float(ctx.get("velocity3s") or 0) or None,
        explosion_tier=ctx.get("explosionTier"),
        strike=trade.strike,
    )


def _execution_mode(settings) -> str:
    if settings.enable_live_trading and settings.auto_trading_enabled:
        return "LIVE"
    if settings.paper_live_parity_enabled:
        return "PAPER_LIVE_PARITY"
    return "PAPER"


def _uses_paper_live_parity(settings) -> bool:
    is_live = settings.enable_live_trading and settings.auto_trading_enabled
    return (
        settings.paper_live_parity_enabled
        and settings.paper_simulate_broker_orders
        and not is_live
    )


def _exec_premium_fade_funnel_fields(chart_meta: Optional[dict]) -> dict[str, Any]:
    """Premium momentum at exec-chart reject — EOD funnel RCA for fade blocks."""
    if not chart_meta:
        return {}
    prem = chart_meta.get("premiumChart") or {}
    fields: dict[str, Any] = {}
    mom3 = chart_meta.get("premiumMomentum3Pct")
    mom5 = chart_meta.get("premiumMomentum5Pct")
    if mom3 is None and prem:
        mom3 = prem.get("momentum3Pct")
    if mom5 is None and prem:
        mom5 = prem.get("momentum5Pct")
    if mom3 is not None:
        fields["premiumMomentum3Pct"] = float(mom3)
    if mom5 is not None:
        fields["momentum5Pct"] = float(mom5)
    direction = chart_meta.get("premiumDirection") or prem.get("direction")
    if direction:
        fields["premiumDirection"] = str(direction)
    if chart_meta.get("indexTurnExecFadeBypass") is not None:
        fields["indexTurnExecFadeBypass"] = bool(chart_meta.get("indexTurnExecFadeBypass"))
    if chart_meta.get("indexTurnExecFade"):
        fields["indexTurnExecFade"] = chart_meta.get("indexTurnExecFade")
    if bool(getattr(get_settings(), "rejection_context_logging_enabled", True)):
        fields.update(exec_reject_exemption_fields(chart_meta))
    return fields




def _stash_exec_chart_reject_telemetry(
    candidate: EntryCandidate,
    chart_meta: Optional[dict],
    reason: str,
) -> None:
    r = str(reason or "")
    log_all = bool(getattr(get_settings(), "rejection_context_logging_enabled", True))
    if not log_all and "premium_fading" not in r and "premium_chart_fading" not in r:
        return
    payload = _exec_premium_fade_funnel_fields(chart_meta)
    if not payload:
        return
    base = dict(candidate.pretrade_meta or {})
    base["execChartReject"] = {**payload, "reason": r}
    candidate.pretrade_meta = base


def _stash_broker_reject(
    candidate: EntryCandidate,
    order: dict[str, Any],
    settled: dict[str, Any],
    decision: str,
) -> None:
    """Keep the broker's own reject reason for the funnel ORDER_REJECTED row (Dec 08: 412
    ``live_entry_broker_rejected`` with no reason recorded)."""
    base = dict(candidate.pretrade_meta or {})
    base["brokerReject"] = {
        "decision": decision,
        "outcome": settled.get("outcome"),
        "status": settled.get("status"),
        "statusMessage": settled.get("statusMessage") or "",
        "orderId": order.get("order_id"),
        "quantity": order.get("quantity"),
        "filledQuantity": settled.get("filledQuantity"),
        "cancelError": settled.get("cancelError"),
    }
    candidate.pretrade_meta = base


def _stash_entry_chart_confidence(candidate: EntryCandidate, conf: Optional[float], source: str = "") -> None:
    """Keep the chart confidence this entry attempt was judged on, for the funnel ORDER_REJECTED row
    (Dec 28: NIFTY 25050 PE orders sent with no chart score on record, only blocks logged it).
    ``None`` clears it at the start of an attempt so a retried candidate never shows an old score."""
    base = dict(getattr(candidate, "pretrade_meta", None) or {})
    if conf is None:
        if "entryChartConfidence" not in base:
            return
        base.pop("entryChartConfidence", None)
        base.pop("entryChartConfidenceSource", None)
    else:
        base["entryChartConfidence"] = round(float(conf), 1)
        base["entryChartConfidenceSource"] = source
    candidate.pretrade_meta = base


def _stash_gate_reject_meta(candidate: EntryCandidate, gate: str, meta: Any) -> None:
    if not bool(getattr(get_settings(), "rejection_context_logging_enabled", True)):
        return
    compact = compact_gate_meta(meta)
    if not compact:
        return
    base = dict(candidate.pretrade_meta or {})
    base["gateRejectMeta"] = {"gate": gate, **compact}
    candidate.pretrade_meta = base


def _record_deferred_candidate_fallback(
    candidate: EntryCandidate,
    reason: str,
) -> bool:
    """Record only typed failures emitted by the chart gate before order submission."""
    return suppress_after_preorder_rejection(candidate, reason)


from app.engines.trend_day_atm_call_waiver import track_entry_attempt as _track_trend_day_entry


@_track_trend_day_entry
async def _open_from_candidate(
    candidate: EntryCandidate,
    state: AutoTraderState,
    client: Optional[UpstoxClient] = None,
    news: Optional[list[dict]] = None,
    snapshots: Optional[dict[str, SymbolSnapshot]] = None,
    allocation: Optional[RankedAllocation] = None,
    entry_cycle_id: Optional[str] = None,
) -> tuple[bool, str]:
    """Open one trade from best-ranked setup — paper journal + optional live broker order."""
    _stash_entry_chart_confidence(candidate, None)
    settings = get_settings()
    symbol = candidate.symbol
    from app.engines.capital_allocator import entry_symbol_allowed

    sym_ok, sym_reason = entry_symbol_allowed(symbol, settings=settings, snapshots=snapshots)
    if not sym_ok:
        return False, sym_reason
    from app.engines.entry_side_pause import entry_side_paused

    # Paused side (entry_sides_csv, CE and PE alike): every auto path, not only the selector.
    side_paused, side_reason = entry_side_paused(candidate.side, settings)
    if side_paused:
        return False, side_reason
    from app.engines.otm_call_block import otm_call_blocked as _otm_call_blocked

    _otm, _otm_reason = _otm_call_blocked(
        candidate.symbol, candidate.side, candidate.strike, getattr(candidate, "snap", None), settings,
    )
    if _otm:
        return False, _otm_reason
    from app.engines.chop_day_guards import sideways_standdown_blocks_leg

    # Afternoon sideways pause, per index and side (one index may be released, the other not).
    sideways_paused, sideways_reason = sideways_standdown_blocks_leg(
        symbol, candidate.side, snapshots, settings,
    )
    if sideways_paused:
        return False, sideways_reason
    from app.engines.session_timing import after_entry_cutoff, entry_latest_label

    # Hard last-order clock (selector, lift-confirm retries and every other auto path).
    if after_entry_cutoff(symbol):
        return False, f"after_entry_cutoff_{entry_latest_label()}_IST"
    snap = candidate.snap
    policy_decision = None
    policy_ranking = None
    final_ranking = None
    elite_preview: dict[str, Any] = {}

    # Jul29: stop scalp entries — explosions only.
    if not getattr(settings, "scalp_entries_enabled", False):
        mode = str(candidate.mode or "").lower()
        st = candidate.strategy_type
        st_u = st.value if hasattr(st, "value") else str(st or "").upper()
        if mode == "scalp" or st_u in ("SCALP", "DUAL_SCALP"):
            return False, "scalp_entries_disabled"

    if candidate.mode == "explosion":
        from app.engines.session_mode_feedback import (
            exhausted_ftv_reentry_blocked,
            open_duplicate_leg_blocked,
            same_strike_post_win_premium_blowout_blocked,
            win_reentry_velocity_blocked,
            failed_launch_reentry_blocked,
            peak_fade_same_side_reentry_blocked,
            reentry_ml_win_prob_blocked,
            session_near_strike_loss_reentry_blocked,
            session_peak_late_reentry_blocked,
            session_same_side_loss_reentry_blocked,
            session_same_strike_loss_reentry_blocked,
        )

        dup_blocked, dup_reason, _dup_meta = open_duplicate_leg_blocked(
            state,
            symbol=symbol,
            side=candidate.side,
            strike=float(candidate.strike or 0),
        )
        if dup_blocked:
            return False, dup_reason or "same_leg_already_open"

        from app.engines.chop_rally_session_discipline import (
            chop_rally_same_strike_reentry_discipline_blocked,
            chop_rally_symbol_side_open_cap_blocked,
        )

        _alert_raw = getattr(candidate, "alert", None)
        _alert_dict = _alert_raw if isinstance(_alert_raw, dict) else {}
        _v3 = float(
            getattr(candidate.explosion_event, "velocity_3s", 0)
            if candidate.explosion_event is not None
            else 0
        ) or 0.0
        cr_open, cr_open_reason, _cr_open_meta = chop_rally_symbol_side_open_cap_blocked(
            state,
            symbol=symbol,
            side=candidate.side,
            snap=snap,
        )
        if cr_open:
            return False, cr_open_reason or "chop_rally_one_open_leg_per_symbol_side"

        cr_strike, cr_strike_reason, _cr_strike_meta = (
            chop_rally_same_strike_reentry_discipline_blocked(
                state,
                symbol=symbol,
                side=candidate.side,
                strike=float(candidate.strike or 0),
                premium=float(candidate.premium or 0),
                velocity_3s=_v3,
                alert=_alert_dict,
                snap=snap,
            )
        )
        if cr_strike:
            return False, cr_strike_reason or "chop_rally_same_strike_requires_fresh_base"

        fail_blocked, _fail_meta = failed_launch_reentry_blocked(
            state,
            symbol=symbol,
            side=candidate.side,
            strike=float(candidate.strike or 0),
        )
        if fail_blocked:
            return False, "failed_launch_reentry_cooldown"

        peak_fade_blocked, _peak_fade_meta = peak_fade_same_side_reentry_blocked(
            state,
            symbol=symbol,
            side=candidate.side,
        )
        if peak_fade_blocked:
            return False, "peak_fade_same_side_reentry_cooldown"

        blowout_blocked, blowout_reason, _blowout_meta = (
            same_strike_post_win_premium_blowout_blocked(
                state,
                symbol=symbol,
                side=candidate.side,
                strike=float(candidate.strike or 0),
                premium=float(candidate.premium or 0),
                velocity_3s=float(
                    getattr(candidate.explosion_event, "velocity_3s", 0) or 0
                ),
            )
        )
        if blowout_blocked:
            return False, blowout_reason or "same_strike_post_win_premium_blowout"

        strike_loss_blocked, _strike_loss_meta = session_same_strike_loss_reentry_blocked(
            state,
            symbol=symbol,
            side=candidate.side,
            strike=float(candidate.strike or 0),
        )
        if strike_loss_blocked:
            reason = _strike_loss_meta.get("reason") or "session_same_strike_loss_reentry_blocked"
            return False, reason

        near_strike_blocked, _near_strike_meta = session_near_strike_loss_reentry_blocked(
            state,
            symbol=symbol,
            side=candidate.side,
            strike=float(candidate.strike or 0),
        )
        if near_strike_blocked:
            reason = _near_strike_meta.get("reason") or "session_near_strike_loss_reentry_blocked"
            return False, reason

        session_loss_blocked, _session_loss_meta = session_same_side_loss_reentry_blocked(
            state,
            symbol=symbol,
            side=candidate.side,
            candidate=candidate,
        )
        if session_loss_blocked:
            reason = _session_loss_meta.get("reason") or "session_same_side_loss_reentry_cooldown"
            return False, reason

        ml_blocked, _ml_meta = reentry_ml_win_prob_blocked(
            state,
            symbol=symbol,
            side=candidate.side,
            strike=float(candidate.strike or 0),
            snap=snap,
            confidence=float(candidate.score or 0),
        )
        if ml_blocked:
            return False, "reentry_ml_win_prob_low"

        reentry_velocity = float(
            getattr(candidate.explosion_event, "velocity_3s", 0) or 0
        )
        win_blocked, win_reason = win_reentry_velocity_blocked(
            state,
            symbol=symbol,
            side=candidate.side,
            strike=float(candidate.strike or 0),
            velocity_3s=reentry_velocity,
        )
        if win_blocked:
            return False, win_reason or "win_reentry_velocity_required"
        reentry_blocked, _ = exhausted_ftv_reentry_blocked(
            state,
            symbol=symbol,
            side=candidate.side,
            strike=float(candidate.strike or 0),
            premium=float(candidate.premium or 0),
            velocity_3s=reentry_velocity,
        )
        if reentry_blocked:
            return False, "exhausted_ftv_requires_new_base_reacceleration"

        alert_d = candidate.alert if isinstance(getattr(candidate, "alert", None), dict) else {}
        late_peak_blocked, late_peak_reason = session_peak_late_reentry_blocked(
            symbol=symbol,
            side=candidate.side,
            strike=float(candidate.strike or 0),
            premium=float(candidate.premium or 0),
            velocity_3s=reentry_velocity,
            alert=alert_d,
            state=state,
            snap=snap,
        )
        if late_peak_blocked:
            return False, late_peak_reason or "late_reentry_near_session_peak"

        from app.engines.sep09_intent_guards import sep09_intent_explosion_entry_blocked

        sep_blocked, sep_reason, _sep_meta = sep09_intent_explosion_entry_blocked(
            state, candidate, snap, settings=settings,
        )
        if sep_blocked:
            return False, sep_reason or "sep09_intent_blocked"

    if bool(getattr(settings, "ftv_elite_top_only_enabled", True)):
        from app.engines.moneyness import atm_itm_entry_allows
        from app.engines.trade_ranking import (
            ftv_authorization_policy,
            ftv_policy_settings,
            rank_entry_candidate,
        )

        policy_snap = (
            (snapshots or {}).get(str(symbol).upper())
            or snap
        )
        policy_faded = False
        if candidate.mode == "explosion" and candidate.explosion_event is not None:
            from app.engines.explosion_entry_guards import detect_faded_vertical_rip

            policy_faded, _ = detect_faded_vertical_rip(
                candidate.explosion_event,
                policy_snap,
            )
        # Recompute from current candidate evidence. Selector metadata is audit-only
        # and must never serve as an execution authorization token.
        from app.engines.trade_ranking import (
            ftv_authorization_policy,
            ftv_policy_settings,
            rank_entry_candidate,
            resolve_policy_day_mode,
        )

        policy_ranking = rank_entry_candidate(
            candidate, faded=policy_faded, snapshot=policy_snap
        )
        if getattr(settings, "elite_trade_engine_enabled", False):
            from app.engines.elite_score_engine import build_elite_assessment

            elite_preview = build_elite_assessment(
                policy_ranking.get("evidence") or {},
                policy_ranking,
            )
        money_ok, _, _ = atm_itm_entry_allows(
            candidate.side,
            candidate.strike,
            policy_snap,
        )
        policy_decision = ftv_authorization_policy(
            policy_ranking.get("evidence") or {},
            policy_ranking,
            snapshot_available=True,
            atm_itm_allowed=money_ok,
            allocation_rank=allocation.rank if allocation is not None else None,
            require_allocation_rank_one=True,
            day_mode=resolve_policy_day_mode(state),
            **ftv_policy_settings(settings),
        )
        if not policy_decision.allowed:
            return False, policy_decision.reason

        if candidate.mode == "explosion":
            from app.engines.sep917_live_checklist import sep917_live_checklist_entry_blocked

            sep917_blocked, sep917_reason, _sep917_meta = sep917_live_checklist_entry_blocked(
                state,
                candidate,
                snap,
                snapshots=snapshots,
                settings=settings,
            )
            if sep917_blocked:
                return False, sep917_reason or "sep917_checklist_blocked"

        elite_engine = bool(getattr(settings, "elite_trade_engine_enabled", False))
        if elite_engine or bool(getattr(settings, "top_moments_only_enabled", True)):
            from app.engines.top_moment_gate import top_moment_entry_allowed

            top_ok, top_reason, _ = top_moment_entry_allowed(
                policy_ranking.get("evidence") or {},
                policy_ranking,
                top_moments_only_enabled=not elite_engine,
                min_grade=str(getattr(settings, "top_moments_min_grade", "A") or "A"),
                day_mode=resolve_policy_day_mode(state),
                state=state,
                snapshots=snapshots,
                side=str(getattr(candidate.side, "value", candidate.side) or ""),
            )
            if not top_ok:
                return False, top_reason
            if elite_engine:
                from app.engines.elite_trade_budget import elite_budget_blocks_entry

                blocked, budget_reason, _ = elite_budget_blocks_entry(
                    state,
                    policy_ranking.get("evidence") or {},
                    policy_ranking,
                    settings=settings,
                    snapshots=snapshots,
                    day_mode=resolve_policy_day_mode(state),
                    candidate=candidate,
                )
                if blocked:
                    return False, budget_reason

    if snapshots:
        from app.engines.worst_day_guard import worst_day_allows_candidate
        from app.engines.extreme_explosion_moment import is_extreme_explosion_all_in_bypass

        if not is_extreme_explosion_all_in_bypass(candidate=candidate):
            wd_ok, wd_reason, _ = worst_day_allows_candidate(candidate, state, snapshots)
            if not wd_ok:
                return False, wd_reason

    if snapshots and settings.controlled_trading_enabled:
        from app.engines.pretrade_validator import validate_candidate

        vt_ok, vt_reason, _ = validate_candidate(candidate, state, snapshots=snapshots)
        if not vt_ok:
            return False, vt_reason

    profile = snap.optimizedProfile or get_session_targets()
    if candidate.mode == "worst_day_itm_fade":
        profile = get_worst_day_itm_fade_profile(candidate.premium)
    elif candidate.mode in ("quick_sideways", "slow_bounce"):
        profile = get_quick_sideways_profile(candidate.premium)
    stop_pts = 8.0 if candidate.strategy_type == StrategyType.SWING else profile.stopPoints
    faded_rip_meta: dict[str, Any] = {}
    trap_meta: dict[str, Any] = {}
    trap_reason: str = ""
    from app.engines.explosion_entry_guards import trap_post_small_win_active

    early_base_entry_ready = False
    if candidate.mode == "explosion" and candidate.explosion_event:
        from app.engines.explosion_entry_guards import (
            detect_fake_explosion_trap,
            detect_faded_vertical_rip,
            faded_rip_stop_multiplier,
        )
        from app.engines.ict_breakout_monitor import analyze_explosion_event_ict

        faded, faded_rip_meta = detect_faded_vertical_rip(candidate.explosion_event, snap)
        if faded:
            stop_pts *= faded_rip_stop_multiplier()
        trap_ict = analyze_explosion_event_ict(candidate.explosion_event, snap)
        trap_block, trap_reason, trap_meta = detect_fake_explosion_trap(
            candidate, snap, state=state, ict=trap_ict,
        )

        if trap_block or trap_meta.get("action") == "block":
            from app.engines.building_ftv_gates import building_rip_bypasses_fake_trap

            if not building_rip_bypasses_fake_trap(candidate=candidate):
                from app.engines.explosion_entry_guards import fake_explosion_trap_reject_reason

                return False, fake_explosion_trap_reject_reason(
                    trap_meta, trap_reason=trap_reason,
                )

        from app.engines.chop_day_guards import (
            post_win_different_strike_explosion_blocked,
        )

        post_win_ladder_block, post_win_ladder_reason, _post_win_ladder_meta = (
            post_win_different_strike_explosion_blocked(
                candidate, snap, state, ict=trap_ict, settings=settings,
            )
        )
        if post_win_ladder_block:
            return False, post_win_ladder_reason

        from app.engines.best_trade_policy import (
            best_trade_chop_deep_chase_blocked,
            expiry_cheap_otm_entry_blocked,
        )

        otm_blocked, otm_reason = expiry_cheap_otm_entry_blocked(
            candidate,
            snap,
            alert=candidate.alert if isinstance(getattr(candidate, "alert", None), dict) else {},
            state=state,
            settings=settings,
        )
        if otm_blocked:
            return False, otm_reason

        if bool(getattr(settings, "best_trade_block_chop_deep_chase_enabled", True)):
            from app.engines.trade_ranking import rank_entry_candidate, resolve_policy_day_mode

            preview = elite_preview
            if not preview:
                from app.engines.elite_score_engine import build_elite_assessment

                pr = rank_entry_candidate(candidate, faded=faded, snapshot=snap)
                preview = build_elite_assessment(pr.get("evidence") or {}, pr)
            deep_blocked, deep_reason = best_trade_chop_deep_chase_blocked(
                candidate,
                trap_meta,
                preview,
                day_mode=resolve_policy_day_mode(state),
                settings=settings,
            )
            if deep_blocked:
                return False, deep_reason

    # Per-trade timing quality — COLD/LATE/CHASE cannot open full-size on dead tape.
    timing_meta: dict[str, Any] = {}
    if candidate.mode == "explosion" and candidate.explosion_event is not None:
        from app.engines.entry_timing import (
            assess_timing_for_event,
            cap_lots_for_timing,
            timing_allows_full_size,
            timing_blocks_entry,
        )
        from app.engines.morning_premium_capture import is_premium_capture_event

        timing_meta = assess_timing_for_event(
            candidate.explosion_event,
            snap=snap,
            state=state,
            premium_capture=is_premium_capture_event(
                candidate.explosion_event, chart=snap.spotChart,
            ),
        )
        timing_blocked, timing_reason = timing_blocks_entry(timing_meta)
        coil_blocked, coil_reason = (False, "")
        if not timing_blocked:
            from app.engines.explosion_entry_guards import coil_top_entry_blocked

            coil_blocked, coil_reason = coil_top_entry_blocked(
                candidate.explosion_event,
                tier=str(candidate.tier or ""),
                velocity_3s=float(getattr(candidate.explosion_event, "velocity_3s", 0) or 0),
                snapshots=snapshots,
                state=state,
            )
        from app.engines.ict_breakout_monitor import first_lift_entry_ready

        early_base_entry_ready = first_lift_entry_ready(
            snap=snap,
            event=candidate.explosion_event,
            alert=(
                candidate.alert
                if isinstance(getattr(candidate, "alert", None), dict)
                else None
            ),
        )
        alert_row = (
            candidate.alert
            if isinstance(getattr(candidate, "alert", None), dict)
            else {}
        )
        if (
            timing_blocked
            and not (
                early_base_entry_ready
                and bool(
                    getattr(
                        settings,
                        "first_lift_bypasses_cold_timing_enabled",
                        True,
                    )
                )
            )
        ):
            from app.engines.elite_never_block import elite_must_take_bypass_allowed

            if not elite_must_take_bypass_allowed(
                candidate=candidate,
                event=candidate.explosion_event,
                alert=getattr(candidate, "alert", None)
                if isinstance(getattr(candidate, "alert", None), dict)
                else None,
                snap=snap,
                timing=timing_meta,
            ):
                return False, timing_reason
        elif coil_blocked:
            return False, coil_reason

        from app.engines.explosion_entry_guards import session_trough_late_chase_blocked
        from app.engines.ict_breakout_monitor import analyze_explosion_event_ict

        pre_ict = analyze_explosion_event_ict(candidate.explosion_event, snap)
        causal = (candidate.pretrade_meta or {}).get("causalRanking") or {}
        st_blocked, st_reason = session_trough_late_chase_blocked(
            candidate.explosion_event,
            ict=pre_ict,
            alert=alert_row,
            ranking=causal if isinstance(causal, dict) else None,
        )
        from app.engines.call_steady_climb import (
            call_steady_climb_chase_waiver,
            mark_event_chase_waived,
        )

        # Steady CALL grind with the index rising = trend, not chase (post-peak still applies).
        steady_climb_ok, steady_climb_meta = call_steady_climb_chase_waiver(
            candidate.explosion_event, snap,
        )
        from app.engines.with_day_waivers import with_day_chase_waiver

        if st_blocked:
            if steady_climb_ok:
                mark_event_chase_waived(candidate.explosion_event, steady_climb_meta, st_reason)
            elif not with_day_chase_waiver(
                candidate.symbol, candidate.side, snap, reason=st_reason or "",
            )[0]:
                from app.engines.trend_day_atm_call_waiver import apply_waiver as _trend_day_waiver

                if not _trend_day_waiver(
                    candidate.symbol, candidate.side, candidate.strike, snap,
                    reason=st_reason or "", stage="auto_trader",
                    event=candidate.explosion_event, settings=settings,
                ):
                    return False, st_reason

        from app.engines.explosion_entry_guards import (
            _post_session_win,
            armed_base_late_entry_blocked,
            post_peak_chase_blocked,
            tier_promotion_pad_chase_blocked,
        )

        post_session_win, _post_win_meta = _post_session_win(state)

        pad_chase, pad_reason = tier_promotion_pad_chase_blocked(
            candidate.explosion_event,
            ict=pre_ict,
            alert=alert_row if alert_row else None,
        )
        if pad_chase and not (early_base_entry_ready and not post_session_win):
            if not steady_climb_ok:
                return False, pad_reason
            mark_event_chase_waived(candidate.explosion_event, steady_climb_meta, pad_reason)

        late_armed, late_reason = armed_base_late_entry_blocked(
            candidate.explosion_event,
            ict=pre_ict,
            alert=alert_row if alert_row else None,
        )
        if late_armed:
            return False, late_reason

        peak_chase, peak_reason = post_peak_chase_blocked(candidate.explosion_event)
        if peak_chase and not with_day_chase_waiver(
            candidate.symbol, candidate.side, snap, reason=peak_reason or "",
        )[0]:
            from app.engines.trend_day_atm_call_waiver import apply_waiver as _trend_day_waiver

            if not _trend_day_waiver(
                candidate.symbol, candidate.side, candidate.strike, snap,
                reason=peak_reason or "", stage="auto_trader",
                event=candidate.explosion_event, settings=settings,
            ):
                return False, peak_reason

        from app.engines.explosion_entry_guards import (
            deep_itm_near_strike_substitute_blocked,
            far_otm_near_base_substitute_blocked,
        )

        itm_substitute, itm_reason = deep_itm_near_strike_substitute_blocked(
            candidate.side,
            float(candidate.strike or 0),
            snap,
        )
        if itm_substitute:
            return False, itm_reason

        alert_exec = alert_row if alert_row else {}
        far_otm, far_reason = far_otm_near_base_substitute_blocked(
            candidate.side,
            float(candidate.strike or 0),
            snap,
            alert=alert_exec,
            candidate_score=float(
                alert_exec.get("score") or getattr(candidate, "score", 0) or 0
            ),
        )
        if far_otm:
            return False, far_reason

    signal_premium = candidate.premium
    is_live = settings.enable_live_trading and settings.auto_trading_enabled
    use_parity = _uses_paper_live_parity(settings)
    tier = candidate.tier if candidate.mode == "explosion" else None

    from app.engines.live_paper_parity import paper_book_entry_fill_slippage_applies

    # Entry fill: paper slippage for lot sizing on live too when live_match_paper_book.
    if use_parity or paper_book_entry_fill_slippage_applies(settings):
        fill_premium, slip_meta = apply_entry_fill(
            signal_premium, candidate.strategy_type, tier=tier,
        )
    else:
        fill_premium = signal_premium
        slip_meta = {
            "enabled": False,
            "signalPremium": round(signal_premium, 2),
            "fillPremium": round(signal_premium, 2),
        }

    lots = compute_lots(
        symbol, fill_premium, stop_pts,
        tqs=candidate.tqs,
        strategy_type=candidate.strategy_type,
        confidence=candidate.confidence,
        tier=candidate.tier,
    )
    from app.engines.capital_allocator import (
        entry_mode_eligible_for_executed_max_lots,
        executed_entry_always_max_lots_enabled,
        force_executed_entry_max_lots,
    )

    always_max_entry = (
        executed_entry_always_max_lots_enabled(settings)
        and entry_mode_eligible_for_executed_max_lots(str(candidate.mode or ""))
    )
    if candidate.mode == "explosion":
        from app.engines.sep09_intent_guards import sep09_intent_suppresses_rank_one_lot_bypass

        if sep09_intent_suppresses_rank_one_lot_bypass(state, candidate, snap, settings=settings):
            always_max_entry = False
    if candidate.mode == "explosion":
        from app.engines.explosion_profit import cap_explosion_lots

        if not always_max_entry:
            lots = cap_explosion_lots(lots, fill_premium)
            from app.engines.explosion_entry_guards import (
                cap_extended_chase_lots,
                cap_faded_rip_lots,
            )
            from app.engines.ict_breakout_monitor import analyze_explosion_event_ict

            chase_ict = (
                analyze_explosion_event_ict(candidate.explosion_event, snap)
                if candidate.explosion_event is not None
                else None
            )
            lots = cap_extended_chase_lots(lots, candidate.explosion_event, ict=chase_ict)
            if faded_rip_meta:
                lots = cap_faded_rip_lots(lots)
            if timing_meta:
                from app.engines.entry_timing import cap_lots_for_timing

                lots = cap_lots_for_timing(lots, timing_meta)
    elif candidate.mode == "worst_day_itm_fade":
        lots = cap_worst_day_itm_fade_lots(lots)
    elif candidate.mode in ("quick_sideways", "slow_bounce"):
        lots = cap_quick_sideways_lots(lots, fill_premium)
    snap_map = snapshots or {symbol: snap}
    if not always_max_entry:
        from app.engines.bad_day_routing import bad_day_lot_cap

        lots = bad_day_lot_cap(fill_premium, lots, state, snap_map)
        from app.engines.explosion_profit import expiry_session_lot_cap

        lots = expiry_session_lot_cap(lots, fill_premium, snap.tradeQualityScore, snap_map)
        lots = apply_tiered_lot_cap(
            lots, candidate.score, snap.breadth.aligned, symbol,
            velocity_pct=(
                (candidate.explosion_event.velocity_3s if candidate.explosion_event else 0)
                or (candidate.suggestion.runnerSignal.premiumVelocityPct
                    if candidate.suggestion and candidate.suggestion.runnerSignal else 0)
            ),
            volume_surge=(candidate.explosion_event.volume_surge if candidate.explosion_event else 1.0),
        )
    limits = get_session_limits()
    if limits is not None:
        lots = scale_lots_for_limits(lots, limits)
    if lots <= 0:
        return False, "tiered_lot_cap_zero"

    entry_velocity_3s = 0.0
    if candidate.explosion_event:
        entry_velocity_3s = float(candidate.explosion_event.velocity_3s or 0)
    elif candidate.suggestion and candidate.suggestion.runnerSignal:
        entry_velocity_3s = float(candidate.suggestion.runnerSignal.premiumVelocityPct or 0)

    edge = compute_entry_edge(candidate, snap, state)
    lots = scale_lots_by_edge(lots, edge)
    if lots <= 0:
        return False, "edge_lot_scale_zero"
    if settings.lot_size_multiplier > 1.0:
        lots = max(1, int(lots * settings.lot_size_multiplier))

    good_day_ict = False
    ict_meta: dict[str, Any] = {}
    if candidate.mode == "explosion" and candidate.explosion_event and snapshots:
        from app.engines.ict_breakout_monitor import (
            analyze_explosion_event_ict,
            good_day_ict_capture_active,
        )

        ict = analyze_explosion_event_ict(candidate.explosion_event, snap)
        good_day_ict, ict_meta = good_day_ict_capture_active(
            state, snapshots, event=candidate.explosion_event, ict=ict,
        )
        # Never force max lots on chop/RANGE — Jul20 good-day override → 49-lot FOMO.
        chopish_day = False
        if getattr(settings, "ict_force_max_lots_block_on_chop", True):
            day_type = str(ict_meta.get("dayType") or "").upper()
            regime = str(
                snap.regime.value if hasattr(snap.regime, "value") else snap.regime or ""
            ).upper()
            from app.engines.chop_day_guards import is_chop_session

            chopish_day = (
                day_type in ("CHOP", "WORST")
                or regime in ("CHOP", "RANGE_BOUND")
                or is_chop_session(snapshots)
            )
        tier_u = str(getattr(candidate, "tier", "") or "").upper()
        full_lots_raw = str(
            getattr(
                settings,
                "ict_defensive_base_rip_full_lots_tiers_csv",
                "ELITE,EXPLODING",
            )
            or "ELITE,EXPLODING"
        )
        full_lots_tiers = {
            t.strip().upper() for t in full_lots_raw.split(",") if t.strip()
        }
        # Aug10: never full-lot BUILDING (or unknown tier) on defensive/worst base rip.
        if (
            ict_meta.get("baseWindowFullLots")
            and tier_u not in full_lots_tiers
        ):
            ict_meta["baseWindowFullLots"] = False
        defensive_full = bool(
            ict_meta.get("defensiveBaseRip")
            and getattr(settings, "ict_defensive_base_rip_full_lots", True)
            and tier_u in full_lots_tiers
        )
        # Defensive rip force-max only for eligible top tiers — lotMultiplier=1.0
        # must not max-size BUILDING / unknown on a non-chop DEFENSIVE day.
        defensive_rip = bool(ict_meta.get("defensiveBaseRip"))
        can_force_max = (not defensive_rip) or defensive_full
        _post_win_trap = trap_post_small_win_active(trap_meta)
        if (
            good_day_ict
            and settings.ict_good_day_force_max_lots
            and ict_meta.get("maxProfitCapture")
            and float(ict_meta.get("lotMultiplier") or 1.0) >= 0.99
            and (not chopish_day or defensive_full)
            and can_force_max
            and not _post_win_trap
        ):
            from app.engines.capital_allocator import max_lots_for_capital

            # Structured defensive base rip (Jul31 24500 CE) → capital max, not 0.55×/6.
            lots = max(lots, max_lots_for_capital(symbol, fill_premium))
            if defensive_full:
                ict_meta["baseWindowFullLots"] = True
        elif good_day_ict and (
            ict_meta.get("allDayIctCapture") or ict_meta.get("defensiveBaseRip")
        ):
            lot_scale = float(ict_meta.get("lotMultiplier") or 0.85)
            if defensive_rip and not defensive_full and lot_scale >= 0.99:
                lot_scale = float(
                    getattr(settings, "ict_defensive_base_rip_lot_multiplier", 0.55)
                    or 0.55
                )
                if lot_scale >= 0.99:
                    lot_scale = 0.55
            lots = max(1, int(lots * lot_scale))

    # High-conviction base rip → take MAX lots (bypass defensive/first-green throttles).
    # Soft fake-trap lot-cap is skipped for high-conviction; hard trap block still applies.
    high_conviction = False
    elevated_size = False
    top_explosion_max = False
    base_window_full_lots = bool((ict_meta or {}).get("baseWindowFullLots"))
    if candidate.mode == "explosion" and candidate.explosion_event is not None:
        from app.engines.chart_exit_levels import chart_trade_confidence
        from app.engines.explosion_confidence import (
            is_elevated_size_entry,
            is_high_conviction_entry,
            is_top_explosion_max_lots_entry,
        )

        ev = candidate.explosion_event
        conv_chart_conf, _ = chart_trade_confidence(snap, candidate.side)
        conv_score = float(candidate.confidence or getattr(ev, "explosion_score", 0) or 0)
        # Moves to test against the 28-55% sizing window. Off-the-day-low move is the
        # default. A fast base rip can blow past 55% off the day low before ELITE score
        # confirms, which would drop a genuine flat→vertical breakout back to base lots
        # (entered but tiny — the "small position on a great runner" problem). For a
        # confirmed flat→vertical breakout also test the base-relative move (distance
        # from the consolidation base) so the runner still earns elevated/high-conviction
        # lots. Purely additive: only ADDS a qualifying move, never removes one. Mirrors
        # the extended-chase entry-guard base-relative bypass.
        move_candidates = [
            max(
                float(getattr(ev, "daily_move_pct", 0) or 0),
                float(getattr(ev, "peak_move_pct", 0) or 0),
            )
        ]
        base_relative_rip = False
        try:
            from app.engines.ict_breakout_monitor import analyze_explosion_event_ict

            ict_sizing = analyze_explosion_event_ict(ev, snap)
            if (
                ict_sizing.active
                and ict_sizing.flat_then_vertical
                and float(ict_sizing.base_relative_move_pct or 0) > 0
            ):
                move_candidates.append(float(ict_sizing.base_relative_move_pct))
                base_relative_rip = True
        except Exception:
            pass

        entry_v3 = float(getattr(ev, "velocity_3s", 0) or 0)

        def _size_gate(gate_fn: Any) -> bool:
            kwargs_base = dict(
                side=candidate.side,
                snap=snap,
                tier=str(candidate.tier or ""),
                score=conv_score,
                chart_confidence=conv_chart_conf,
            )
            return any(
                gate_fn(move_pct=mv, velocity_3s=entry_v3, **kwargs_base)
                if gate_fn is is_high_conviction_entry
                else gate_fn(move_pct=mv, **kwargs_base)
                for mv in move_candidates
            )

        from app.engines.entry_timing import timing_allows_full_size

        timing_ok_full = (
            timing_allows_full_size(timing_meta, elite_preview)
            if timing_meta
            else True
        )
        high_conviction = bool(timing_ok_full) and _size_gate(is_high_conviction_entry)
        if high_conviction and getattr(settings, "high_conviction_sizing_enabled", True):
            from app.engines.capital_allocator import max_lots_for_capital

            lots = max(lots, max_lots_for_capital(symbol, fill_premium))
        elif timing_ok_full and getattr(settings, "elevated_size_enabled", True):
            # Strong EXPLODING base rip (not full high-conviction) → elevated size.
            if _size_gate(is_elevated_size_entry):
                from app.engines.capital_allocator import max_lots_for_capital

                scale = float(getattr(settings, "elevated_size_lot_scale", 1.5) or 1.5)
                # Confirmed flat→vertical base rip (the genuine runner) → scale harder
                # (~2x) so we actually double the capture instead of a token bump.
                if base_relative_rip:
                    scale = max(
                        scale,
                        float(
                            getattr(settings, "elevated_size_base_relative_lot_scale", 2.0)
                            or 2.0
                        ),
                    )
                cap = max_lots_for_capital(symbol, fill_premium)
                lots = min(cap, max(lots, int(round(lots * scale))))
                elevated_size = True

        # ELITE/EXPLODING → capital max on first take (Jul29 77500 CE under-sized at 6).
        # Does not require HC score/move windows; still skip true CHOP/WORST days.
        # Cold timing must not force max lots.
        if timing_ok_full and is_top_explosion_max_lots_entry(
            side=candidate.side,
            snap=snap,
            tier=str(candidate.tier or ""),
            chart_confidence=conv_chart_conf,
        ):
            block_days = {
                t.strip().upper()
                for t in str(
                    getattr(settings, "top_explosion_force_max_block_day_types_csv", "CHOP,WORST")
                    or "CHOP,WORST"
                ).split(",")
                if t.strip()
            }
            # Reuse dayType from the good-day ICT block above when available.
            day_type = str((ict_meta or {}).get("dayType") or "").upper()
            if day_type not in block_days and not trap_post_small_win_active(trap_meta):
                from app.engines.capital_allocator import max_lots_for_capital

                lots = max(lots, max_lots_for_capital(symbol, fill_premium))
                top_explosion_max = True

    # Structured base-window / defensive base rip → full capital lots (no 6-lot soft caps).
    # Skip when timing is COLD/LATE — structure alone must not max-size a dead tape.
    if candidate.mode == "explosion" and getattr(settings, "base_window_full_lots_enabled", True):
        from app.engines.entry_timing import timing_allows_full_size as _timing_full

        if (not timing_meta or _timing_full(timing_meta)) and (
            base_window_full_lots
            or bool((trap_meta or {}).get("baseWindowFullLots"))
        ):
            from app.engines.capital_allocator import max_lots_for_capital

            lots = max(lots, max_lots_for_capital(symbol, fill_premium))
            base_window_full_lots = True
            top_explosion_max = True

    # Structured cold-base pause: probe-sized only unless timing is hot (GOOD/OK).
    structured_cold_max = False
    if (
        candidate.mode == "explosion"
        and timing_meta
        and timing_allows_full_size(timing_meta, elite_preview)
        and (
            timing_meta.get("structuredColdBase")
            or str(timing_meta.get("assessment") or "").upper() == "COLD_BASE"
        )
    ):
        from app.engines.capital_allocator import max_lots_for_capital

        lots = max(lots, max_lots_for_capital(symbol, fill_premium))
        structured_cold_max = True
        top_explosion_max = True

    call_base_best_max = False
    if (
        candidate.mode == "explosion"
        and getattr(candidate, "side", None) == Side.CALL
        and state is not None
        and bool(getattr(settings, "best_trade_near_base_max_lots_enabled", True))
    ):
        from app.engines.best_trade_policy import call_at_base_best_trade_from_candidate
        from app.engines.entry_timing import timing_allows_full_size

        timing_ok = (
            timing_allows_full_size(timing_meta, elite_preview)
            if timing_meta
            else True
        )
        if timing_ok and call_at_base_best_trade_from_candidate(
            candidate,
            snap,
            elite_assessment=elite_preview,
            state=state,
            settings=settings,
        ):
            from app.engines.capital_allocator import max_lots_for_capital

            lots = max(lots, max_lots_for_capital(symbol, fill_premium))
            call_base_best_max = True
            top_explosion_max = True

    strict_s_full_sleeve = _exceptional_armed_launch_full_sleeve_allowed(
        candidate=candidate,
        snap=snap,
        allocation=allocation,
        early_base_entry_ready=early_base_entry_ready,
    )
    if policy_decision is not None and policy_decision.mode != "S_STRICT":
        strict_s_full_sleeve = False
    lots, top_ftv_a_full_sleeve = _top_ftv_a_policy_max_lots(
        lots=lots,
        symbol=symbol,
        premium=fill_premium,
        policy_decision=policy_decision,
        allocation=allocation,
    )
    lots, building_rip_full_sleeve = _building_rip_ftv_policy_max_lots(
        lots=lots,
        symbol=symbol,
        premium=fill_premium,
        policy_decision=policy_decision,
        allocation=allocation,
        candidate=candidate,
        timing_meta=timing_meta,
    )
    lots, armed_base_full_sleeve = _building_armed_base_grade_a_policy_max_lots(
        lots=lots,
        symbol=symbol,
        premium=fill_premium,
        policy_decision=policy_decision,
        allocation=allocation,
    )
    lots, pad_lane_full_sleeve = _pad_lane_ftv_policy_max_lots(
        lots=lots,
        symbol=symbol,
        premium=fill_premium,
        policy_decision=policy_decision,
        allocation=allocation,
        timing_meta=timing_meta,
    )
    lots, winner_index_full_sleeve = _winner_index_helpers_max_lots(
        lots=lots,
        symbol=symbol,
        premium=fill_premium,
        policy_decision=policy_decision,
        allocation=allocation,
        candidate=candidate,
        snap=snap,
    )
    full_sleeve_authorized = (
        strict_s_full_sleeve
        or top_ftv_a_full_sleeve
        or building_rip_full_sleeve
        or armed_base_full_sleeve
        or pad_lane_full_sleeve
        or winner_index_full_sleeve
    )
    if (
        top_ftv_a_full_sleeve
        or building_rip_full_sleeve
        or armed_base_full_sleeve
        or pad_lane_full_sleeve
        or winner_index_full_sleeve
    ):
        top_explosion_max = True
    force_max_size = full_sleeve_authorized

    lots = clamp_lots(lots, symbol, fill_premium)
    if timing_meta and not always_max_entry:
        from app.engines.entry_timing import cap_lots_for_timing

        lots = cap_lots_for_timing(lots, timing_meta)
    # India VIX day-type sizing — default OFF (observe-only). Always records the regime;
    # only scales lots when vix_regime_sizing_enabled is on (calm/spike days shrink).
    from app.engines.vix_regime import vix_size_multiplier

    vix_mult, vix_ctx = vix_size_multiplier(snap)
    if (
        not always_max_entry
        and bool(getattr(settings, "vix_regime_sizing_enabled", False))
        and vix_mult < 1.0
    ):
        lots = max(1, int(round(lots * vix_mult)))
        vix_ctx["applied"] = True
    # Index-confirmed near-base FTV: a genuine index thrust means this is NOT a premium-only
    # fake trap, so it keeps its elevated (~2x, still <= ordinary 35% cap) size on a chop day
    # instead of being clipped to the fake-trap floor. Bounded: not full sleeve; whipsaw /
    # never-green / daily-loss guards still apply, and it carries a wider per-trade rupee stop.
    _alert_d = candidate.alert if isinstance(getattr(candidate, "alert", None), dict) else {}
    _idx_helpers = _alert_d.get("indexHelpers") or []
    _idx_confirm = bool(
        _alert_d.get("indexHelpersConfirm")
        or _alert_d.get("indexDrift")
        or _alert_d.get("indexSpikeBurst")
        or "index_drift" in _idx_helpers
        or "index_spike_burst" in _idx_helpers
    )
    _base_rel = float(
        _alert_d.get("ictBaseRelativeMovePct")
        or _alert_d.get("localBaseMovePct")
        or 0
    )
    _tier_u = str(candidate.tier or "").upper()
    _size_up_on = bool(getattr(settings, "index_confirmed_ftv_size_up_enabled", True))
    _max_base_rel = float(
        getattr(settings, "index_confirmed_ftv_max_base_rel_pct", 20.0) or 20.0
    )
    # The live trading-loop snapshot does not stamp the index-helper fields onto alerts
    # (only the HTTP snapshot path does), so compute index confirmation DIRECTLY here — the
    # same evaluate_index_tick_helpers used by must-take — rather than trusting the stamp.
    if (
        _size_up_on
        and candidate.mode == "explosion"
        and _tier_u in ("ELITE", "EXPLODING")
        and not _idx_confirm
    ):
        try:
            from app.engines.index_tick_helpers import evaluate_index_tick_helpers

            _idx = evaluate_index_tick_helpers(
                snap=snap, side=candidate.side, alert=_alert_d,
            )
            _idx_confirm = bool(_idx.confirming or _idx.drift_align or _idx.spike_burst)
        except Exception:
            pass
    index_confirmed_ftv = bool(
        _size_up_on
        and candidate.mode == "explosion"
        and _tier_u in ("ELITE", "EXPLODING")
        and _idx_confirm
        and 0 < _base_rel <= _max_base_rel
    )
    # ELITE full-lot: deploy the full per-trade capital budget (~₹1.8L) and ride to max TP.
    # Do not shrink to a ₹10k/8pt risk envelope — that under-sizes the sleeve and stop-outs
    # V/FTV runners on a normal shakeout. Daily ₹20k loss stop remains the session backstop.
    elite_full_lot = bool(
        getattr(settings, "elite_full_lot_enabled", True)
        and candidate.mode == "explosion"
        and _tier_u in ("ELITE", "EXPLODING")
        and (
            index_confirmed_ftv
            or not bool(getattr(settings, "elite_full_lot_requires_index_confirm", True))
        )
    )
    if elite_full_lot and trap_post_small_win_active(trap_meta):
        elite_full_lot = False
    if elite_full_lot:
        try:
            from app.engines.capital_allocator import (
                lot_multiplier as _lot_multiplier,
                max_lots_for_capital,
            )

            cap_full = max_lots_for_capital(symbol, fill_premium)
            if bool(getattr(settings, "elite_full_lot_use_full_capital", True)):
                target_lots = max(1, cap_full)
            else:
                risk_inr = float(
                    getattr(settings, "elite_full_lot_risk_inr", 10_000.0) or 10_000.0
                )
                est_stop = float(
                    getattr(settings, "elite_full_lot_est_stop_points", 8.0) or 8.0
                )
                units = int(_lot_multiplier(symbol) or 0)
                risk_lots = (
                    int(risk_inr / max(1.0, est_stop * units)) if units > 0 and risk_inr > 0 else 0
                )
                target_lots = max(1, min(cap_full, risk_lots) if risk_lots > 0 else cap_full)
            if target_lots > lots:
                lots = target_lots
            # Bypass the defensive chop/fake-trap cap and ride to max TP.
            top_explosion_max = True
        except Exception:
            elite_full_lot = False

    # Ordinary 35% cap for non-top entries only — must run AFTER elite/top force-max
    # (Sep 3 SENSEX 77000 PE ELITE: top max then 35% cap → 10 lots on a +22pt runner).
    if (
        not always_max_entry
        and not full_sleeve_authorized
        and not top_explosion_max
        and not elite_full_lot
        and not high_conviction
        and not base_window_full_lots
        and not elevated_size
    ):
        from app.engines.capital_allocator import max_lots_for_capital_pct
        from app.engines.entry_day_adaptive import (
            probe_capital_pct_for_timing,
            resolve_entry_day_policy,
        )

        entry_policy = resolve_entry_day_policy(
            state=state,
            snapshots=snapshots or {symbol: snap},
            settings=settings,
        )
        probe_pct = probe_capital_pct_for_timing(entry_policy, timing_meta)
        if probe_pct < 1.0:
            ordinary_pct = probe_pct
        else:
            ordinary_pct = float(
                getattr(settings, "ordinary_entry_max_capital_pct", 0.35) or 0.35
            )
        if (
            policy_decision is not None
            and policy_decision.mode
            in {
                "TOP_FTV_A",
                "WINNER_LOCAL_BASE",
                "BUILDING_RIP_FTV",
                "SLOW_GRIND_FTV",
                "FAST_BULLISH_FTV",
                "SQUEEZE_RELEASE_FTV",
                "INDEX_LED_OPTION_LAG_FTV",
                "STEALTH_CVD_COIL_FTV",
                "MICRO_PULLBACK_RETEST_FTV",
                "PREMIUM_FVG_PAD_FTV",
                "DOUBLE_DIP_VBASE_FTV",
                "EARLY_RADAR_PAD_FTV",
                "BUILDING_ARMED_BASE_GRADE_A",
                "BUILDING_COIL_PAD_FTV",
            }
            and policy_decision.max_capital_pct is not None
        ):
            ordinary_pct = min(ordinary_pct, float(policy_decision.max_capital_pct))
        lots = min(
            lots,
            max_lots_for_capital_pct(symbol, fill_premium, ordinary_pct),
        )

    lots, top_moment_lot_meta = _enforce_top_moment_max_lots_only(
        lots=lots,
        symbol=symbol,
        premium=fill_premium,
        candidate=candidate,
        policy_ranking=policy_ranking,
        settings=settings,
    )
    if not top_moment_lot_meta.get("topMomentMaxLots", True):
        top_explosion_max = False
        elite_full_lot = False
        full_sleeve_authorized = False
        base_window_full_lots = False
        structured_cold_max = False
        high_conviction = False
        elevated_size = False

    if candidate.mode == "explosion" and trap_meta:
        from app.engines.building_ftv_gates import building_rip_bypasses_fake_trap
        from app.engines.explosion_entry_guards import (
            cap_fake_explosion_trap_lots,
            fake_explosion_trap_reject_reason,
        )

        if index_confirmed_ftv:
            trap_meta["indexConfirmedFtv"] = True
        if good_day_ict and ict_meta.get("defensiveBaseRip"):
            trap_meta["defensiveBaseRip"] = True

        # Must run AFTER good-day ICT max-lot force (Jul20 49-lot FOMO hole).
        bypass_soft = always_max_entry or (
            full_sleeve_authorized and (
                (bool(high_conviction) and bool(
                    getattr(settings, "high_conviction_bypasses_fake_trap_lot_cap", True)
                ))
                or (bool(top_explosion_max) and bool(
                    getattr(settings, "top_explosion_force_max_bypasses_fake_trap_lot_cap", True)
                ))
                or (
                    base_window_full_lots
                    and bool(getattr(settings, "base_window_full_lots_enabled", True))
                )
            )
        ) or index_confirmed_ftv
        if not building_rip_bypasses_fake_trap(candidate=candidate):
            lots = cap_fake_explosion_trap_lots(
                lots, trap_meta, bypass_soft_cap=bypass_soft,
            )
            if lots <= 0:
                return False, fake_explosion_trap_reject_reason(
                    trap_meta, trap_reason=trap_reason,
                )
    skip_first_green = always_max_entry or (
        force_max_size and (
            high_conviction
            or base_window_full_lots
            or bool(getattr(settings, "top_explosion_force_max_bypasses_first_green", True))
        )
    ) or elite_full_lot or (
        candidate.mode == "explosion"
        and bool(getattr(settings, "explosion_always_force_max_lots", True))
    )
    if candidate.mode in ("explosion", "scalp") and not skip_first_green:
        from app.engines.session_mode_feedback import cap_lots_until_first_green

        lots = cap_lots_until_first_green(lots, state, mode=candidate.mode)
        if lots <= 0:
            return False, "size_until_first_green"

    # AFTER force-max: same-strike explosive win → cut next entry (Jul29 77500 CE).
    post_win_cap_meta: dict[str, Any] = {}
    flip_cap_meta: dict[str, Any] = {}
    if candidate.mode == "explosion" and not always_max_entry:
        from app.engines.session_mode_feedback import (
            cap_same_strike_explosion_reentry_after_win,
        )

        lots, post_win_cap_meta = cap_same_strike_explosion_reentry_after_win(
            lots,
            state,
            symbol=symbol,
            side=candidate.side,
            strike=float(candidate.strike or 0),
        )
        if lots <= 0:
            return False, "same_strike_post_win_lot_cap"

        # Whipsaw flip: after a same-session WIN on the opposite side, don't max-size the
        # counter-flip (Aug6 78800 PE −20k). Runs even for high-conviction/top-explosion.
        from app.engines.session_mode_feedback import cap_opposite_side_flip_after_win

        lots, flip_cap_meta = cap_opposite_side_flip_after_win(
            lots,
            state,
            symbol=symbol,
            side=candidate.side,
            velocity_3s=entry_velocity_3s,
            snap=snap,
            premium=float(fill_premium or 0),
        )
        if flip_cap_meta.get("blocked"):
            return False, str(
                flip_cap_meta.get("blockReason")
                or "whipsaw_flip_velocity_below_breakout"
            )
        if flip_cap_meta.get("applied"):
            post_win_cap_meta["whipsawFlipCap"] = flip_cap_meta
        # Force-max stamp is misleading if post-win cut the size back down.
        if post_win_cap_meta.get("applied") or flip_cap_meta.get("applied"):
            top_explosion_max = False

    size_cap_applied = bool(
        post_win_cap_meta.get("applied") or flip_cap_meta.get("applied")
    )
    from app.engines.capital_allocator import apply_explosion_always_max_lots
    from app.engines.entry_timing import timing_allows_full_size as _timing_allows_max

    timing_ok_for_max = (
        not timing_meta
        or _timing_allows_max(timing_meta)
    )
    if always_max_entry or (
        not size_cap_applied
        and not trap_post_small_win_active(trap_meta)
        and timing_ok_for_max
    ):
        lots = apply_explosion_always_max_lots(
            lots,
            symbol,
            fill_premium,
            mode=str(candidate.mode or ""),
        )
        if always_max_entry or (
            candidate.mode == "explosion"
            and bool(getattr(settings, "explosion_always_force_max_lots", True))
        ):
            top_explosion_max = True
            elite_full_lot = True

    allocation_for_cap = allocation
    use_full_remaining = False
    if allocation is not None and allocation.rank == 1:
        _cap_alert = (
            candidate.alert if isinstance(getattr(candidate, "alert", None), dict) else {}
        )
        try:
            from app.engines.pad_lane_capture import ftv_direct_trade_active

            use_full_remaining = bool(
                full_sleeve_authorized
                or ftv_direct_trade_active(
                    candidate=candidate,
                    alert=_cap_alert,
                    snap=snap,
                )
            )
        except Exception:
            use_full_remaining = bool(full_sleeve_authorized)
        if use_full_remaining:
            allocation_for_cap = effective_ranked_allocation(
                allocation,
                use_full_remaining=True,
            )

    lots = cap_lots_to_allocation(
        lots,
        symbol,
        fill_premium,
        allocation_for_cap,
        use_full_remaining=use_full_remaining,
    )
    if lots <= 0:
        unit_cost = one_lot_unit_cost_inr(symbol, fill_premium)
        alloc_ref = allocation_for_cap or allocation
        remaining = float(getattr(alloc_ref, "remainingBeforeInr", 0) or 0)
        if unit_cost > 0 and remaining < unit_cost:
            return False, "ftv_capital_insufficient_for_one_lot"
        return False, "ftv_allocation_below_one_lot"

    lot_mult = lot_multiplier(symbol)

    from app.engines.snapshot_fast import _heatmap_instrument_key

    instrument_key = _heatmap_instrument_key(snap, candidate.strike, candidate.side)

    from app.engines.live_entry_score import refresh_candidate_live_entry_score
    from app.engines.pretrade_validator import candidate_trade_score

    live_score_meta = refresh_candidate_live_entry_score(candidate, snap)
    trade_score = candidate_trade_score(candidate)

    if not settings.execution_chart_gate_enabled or not client:
        from app.engines.live_entry_score import live_entry_score_blocks_entry

        live_blocked, live_reason, live_gate_meta = live_entry_score_blocks_entry(
            candidate, snap,
        )
        live_score_meta = {**live_score_meta, **live_gate_meta}
        if live_blocked:
            return False, live_reason
        trade_score = candidate_trade_score(candidate)
        if settings.execution_chart_gate_enabled and not client:
            from app.engines.execution_chart_monitor import index_candle_rollover_gate

            roll_blocked, roll_reason, roll_meta = index_candle_rollover_gate(
                candidate.side,
                symbol=symbol,
                snap=snap,
                settings=settings,
            )
            if roll_blocked:
                live_score_meta["indexCandleRollover"] = roll_meta
                return False, f"exec_{roll_reason}"

    if settings.execution_chart_gate_enabled:
        if client:
            from app.engines.execution_chart_monitor import monitor_trade_chart_before_execution

            from app.engines.entry_context import alert_for_execution_chart

            chart_ok, chart_reason, chart_meta = await monitor_trade_chart_before_execution(
                client,
                symbol,
                candidate.side,
                candidate.strike,
                snap,
                trade_score=trade_score,
                instrument_key=instrument_key,
                mode=candidate.mode or "",
                explosion_event=candidate.explosion_event,
                alert=alert_for_execution_chart(candidate),
                state=state,
            )
            if not chart_ok:
                # This is structurally before place_entry_order/simulate_entry_order.
                _stash_exec_chart_reject_telemetry(candidate, chart_meta, chart_reason)
                _record_deferred_candidate_fallback(candidate, chart_reason)
                return False, chart_reason
            prem_chart_obj = None
            if (chart_meta or {}).get("premiumChart"):
                try:
                    from app.models.schemas import PremiumChart

                    prem_chart_obj = PremiumChart(**(chart_meta.get("premiumChart") or {}))
                except Exception:
                    prem_chart_obj = None
            from app.engines.live_entry_score import live_entry_score_blocks_entry

            live_blocked, live_reason, live_gate_meta = live_entry_score_blocks_entry(
                candidate,
                snap,
                premium_chart=prem_chart_obj,
            )
            live_score_meta = {**live_score_meta, **live_gate_meta}
            if live_blocked:
                _record_deferred_candidate_fallback(candidate, live_reason)
                return False, live_reason
            trade_score = candidate_trade_score(candidate)
            if candidate.mode == "explosion" and candidate.explosion_event:
                from app.engines.explosion_entry_guards import (
                    cap_fake_explosion_trap_lots,
                    detect_fake_explosion_trap,
                )
                from app.engines.ict_breakout_monitor import analyze_explosion_event_ict

                live_prem = (chart_meta or {}).get("premiumChart")
                trap_ict = analyze_explosion_event_ict(candidate.explosion_event, snap)
                trap_block, trap_reason, live_trap = detect_fake_explosion_trap(
                    candidate,
                    snap,
                    state=state,
                    premium_chart=live_prem,
                    ict=trap_ict,
                )
                if live_trap.get("fakeExplosionTrap"):
                    trap_meta = {**trap_meta, **live_trap}
                if trap_block or live_trap.get("action") == "block":
                    from app.engines.building_ftv_gates import (
                        building_rip_bypasses_fake_trap,
                        top_must_take_bypasses_fake_trap,
                    )
                    from app.engines.elite_never_block import elite_must_take_bypass_allowed

                    must_take = elite_must_take_bypass_allowed(
                        event=candidate.explosion_event,
                        candidate=candidate,
                        alert=getattr(candidate, "alert", None),
                        snap=snap,
                    )
                    if not building_rip_bypasses_fake_trap(
                        candidate=candidate
                    ) and not top_must_take_bypasses_fake_trap(
                        must_take=must_take,
                        candidate=candidate,
                        snap=snap,
                    ):
                        return False, trap_reason
                if trap_meta.get("action") == "cut_size":
                    if index_confirmed_ftv:
                        trap_meta["indexConfirmedFtv"] = True
                    if good_day_ict and ict_meta.get("defensiveBaseRip"):
                        trap_meta["defensiveBaseRip"] = True
                    bypass_soft = (
                        full_sleeve_authorized and (
                            (bool(high_conviction) and bool(
                                getattr(settings, "high_conviction_bypasses_fake_trap_lot_cap", True)
                            ))
                            or (bool(top_explosion_max) and bool(
                                getattr(settings, "top_explosion_force_max_bypasses_fake_trap_lot_cap", True)
                            ))
                            or (
                                base_window_full_lots
                                or bool(trap_meta.get("baseWindowFullLots"))
                            )
                        )
                    ) or index_confirmed_ftv
                    lots = cap_fake_explosion_trap_lots(
                        lots, trap_meta, bypass_soft_cap=bypass_soft,
                    )
                    if lots <= 0:
                        return False, "fake_explosion_trap"
        else:
            from app.engines.expiry_day_guards import expiry_pm_itm_chart_bypass_allowed
            from app.engines.aligned_explosion_bypass import expiry_chart_bypass_for_candidate
            from app.engines.morning_premium_capture import premium_led_bypass_for_snap
            from app.engines.vertical_rip_bypass import vertical_rip_bypass_for_snap
            from app.engines.spot_direction import chart_blocks_side, side_aligned_with_chart

            breadth_bypass = expiry_pm_itm_chart_bypass_allowed(
                candidate.side, snap, mode=candidate.mode or "",
            )
            premium_bypass = premium_led_bypass_for_snap(
                candidate.side, snap, explosion_event=candidate.explosion_event,
            )
            vertical_bypass = vertical_rip_bypass_for_snap(
                candidate.side, snap, explosion_event=candidate.explosion_event,
            )
            from app.engines.local_base_chart_bypass import local_base_ichimoku_bypass_for_snap

            local_ichi_bypass = local_base_ichimoku_bypass_for_snap(
                candidate.side, snap, explosion_event=candidate.explosion_event,
            )
            from app.engines.pad_lane_capture import resolve_strict_pad_lane_chart_bypass

            pad_lane_chart_bypass, strict_first_lift_bypass = (
                resolve_strict_pad_lane_chart_bypass(candidate, snap)
            )
            from app.engines.spot_direction import index_trough_momentum_turn

            _alert_row = (
                candidate.alert
                if isinstance(getattr(candidate, "alert", None), dict)
                else None
            )
            index_trough_bypass = bool(
                (_alert_row or {}).get("ictIndexTroughSlowV")
                or (_alert_row or {}).get("indexTroughSlowV")
                or index_trough_momentum_turn(candidate.side, snap.spotChart)
            )
            from app.engines.ftv_candlestick_confirm import ftv_candlestick_bypass_for_snap

            candlestick_bypass = ftv_candlestick_bypass_for_snap(
                candidate.side,
                snap,
                explosion_event=candidate.explosion_event,
                alert=(
                    candidate.alert
                    if isinstance(getattr(candidate, "alert", None), dict)
                    else None
                ),
            )
            expiry_chart_bypass = expiry_chart_bypass_for_candidate(candidate, snap)
            from app.engines.spot_direction import hard_counter_trend_chart

            if (
                getattr(settings, "chart_counter_trend_bypass_block_enabled", True)
                and hard_counter_trend_chart(candidate.side, snap.spotChart)
                and not strict_first_lift_bypass
                and not index_trough_bypass
            ):
                expiry_chart_bypass = False
                premium_bypass = False
                vertical_bypass = False
                local_ichi_bypass = False
                breadth_bypass = False
                pad_lane_chart_bypass = False
                candlestick_bypass = False
            blocked, chart_reason = chart_blocks_side(
                candidate.side, snap.spotChart, trade_score=trade_score,
                breadth_aligned_bypass=breadth_bypass,
                premium_led_bypass=(
                    premium_bypass or vertical_bypass or local_ichi_bypass
                    or pad_lane_chart_bypass or candlestick_bypass
                ),
                expiry_explosion_bypass=expiry_chart_bypass,
                strict_first_lift_bypass=strict_first_lift_bypass,
                index_trough_bypass=index_trough_bypass,
                scalp_mode=(candidate.mode or "").lower() in {"scalp", "quick_sideways", "slow_bounce"},
            )
            if blocked:
                return False, f"exec_{chart_reason}"
            chart_meta = {
                "enabled": True,
                "source": "snapshot_only",
                "indexChart": snap.spotChart.model_dump() if snap.spotChart else {},
                "snapshotChart": snap.spotChart.model_dump() if snap.spotChart else {},
                "snapshotAligned": side_aligned_with_chart(candidate.side, snap.spotChart),
                "alignedWithChart": side_aligned_with_chart(candidate.side, snap.spotChart),
                "chartBypassUsed": bool(
                    premium_bypass or vertical_bypass or expiry_chart_bypass
                    or breadth_bypass or local_ichi_bypass or pad_lane_chart_bypass
                    or candlestick_bypass or strict_first_lift_bypass
                    or index_trough_bypass
                ),
                "premiumLedBypass": premium_bypass,
                "verticalRipBypass": vertical_bypass,
                "localBaseIchimokuBypass": local_ichi_bypass,
                "padLaneChartBypass": pad_lane_chart_bypass,
                "ftvCandlestickBypass": candlestick_bypass,
                "strictFirstLiftBypass": strict_first_lift_bypass,
                "expiryExplosionBypass": expiry_chart_bypass,
            }
    else:
        chart_meta = {"enabled": False}

    local_base_prem = 0.0
    if candidate.explosion_event:
        try:
            from app.engines.ict_breakout_monitor import analyze_explosion_event_ict

            _ict_for_sl = analyze_explosion_event_ict(candidate.explosion_event, snap)
            local_base_prem = float(getattr(_ict_for_sl, "base_premium", 0) or 0)
        except Exception:
            local_base_prem = 0.0
    if local_base_prem <= 0:
        local_base_prem = top_explosion_base_for_contract(
            snap, candidate.side, candidate.strike,
        )

    # Size so a normal retest to the local base can't trip the per-trade/daily stop and shake
    # the winner out (Aug31 24150 CE: full-capital size → the ₹37→₹33.6 base retest hit the
    # ₹20k cap BEFORE the +185% rally). Protective: only reduces lots, never raises them.
    if (
        candidate.mode == "explosion"
        and local_base_prem > 0
        and fill_premium > 0
        and not always_max_entry
    ):
        from app.engines.capital_allocator import cap_lots_for_base_retest

        lots = cap_lots_for_base_retest(lots, symbol, fill_premium, local_base_prem)

    exit_plan = _attach_exit_plan(
        snap, candidate.strategy_type, candidate.side.value,
        candidate.confidence, news,
        entry_premium=fill_premium,
        entry_velocity_3s=entry_velocity_3s or None,
        explosion_tier=(
            candidate.explosion_event.tier if candidate.explosion_event else None
        ),
        local_base_premium=local_base_prem if local_base_prem > 0 else None,
        strike=candidate.strike,
    )
    # A final-policy-authorized rank-1 top explosion may keep every cash-affordable
    # sleeve lot when its calculated stop exceeds the standard 8% sleeve-risk budget.
    # Late/fading continuations, lower-ranked trades and post-win/whipsaw-capped
    # entries remain risk-sized.
    top_rank_full_budget_lots = _top_rank_full_budget_lots_allowed(
        enabled=bool(
            getattr(settings, "top_rank_first_lift_full_budget_lots_enabled", True)
        ),
        allocation=allocation,
        strict_first_lift=full_sleeve_authorized,
        top_explosion_max=top_explosion_max,
        faded_rip=bool(faded_rip_meta),
        post_win_capped=bool(post_win_cap_meta.get("applied")),
        explosion_always_max=(
            always_max_entry
            or (
                candidate.mode == "explosion"
                and bool(getattr(settings, "explosion_always_force_max_lots", True))
            )
        ),
        executed_always_max=always_max_entry,
    )
    if candidate.mode == "explosion":
        from app.engines.sep09_intent_guards import sep09_intent_suppresses_rank_one_lot_bypass

        if sep09_intent_suppresses_rank_one_lot_bypass(
            state, candidate, snap, settings=settings,
        ):
            top_rank_full_budget_lots = False
    # ELITE / EXPLODING full-capital sleeve: keep cash-affordable lots; do not shrink
    # to fit an 8% SL INR budget.
    if elite_full_lot and bool(
        getattr(settings, "elite_full_lot_preserve_lots_over_sl_budget", True)
    ):
        top_rank_full_budget_lots = True
    live_structural_hold = (
        bool(getattr(settings, "enable_live_trading", False))
        and bool(getattr(settings, "live_hold_to_structural_sl", False))
        and candidate.mode == "explosion"
    )
    if live_structural_hold:
        top_rank_full_budget_lots = True
    exit_plan = tune_exit_plan_for_position(
        exit_plan,
        lots,
        fill_premium,
        symbol,
        trade_budget_inr=allocation.budgetInr if allocation else None,
        preserve_lots_over_sl_budget=top_rank_full_budget_lots,
    )
    # Size-tune may shrink lots so preserved natural SL fits the INR risk budget
    # (Aug11 63-lot NIFTY claimed SL ≤₹15k while risking ~₹37k).
    if exit_plan and int(exit_plan.get("lots") or 0) > 0:
        lots = int(exit_plan["lots"])
    # Post-tune floor: size-tune must not leave top explosion / elite below capital max.
    # COLD_BASE / COLD probe entries must stay capped — never restore max lots here.
    from app.engines.entry_timing import timing_allows_full_size as _timing_allows_max_floor

    timing_ok_for_max_floor = (
        not timing_meta
        or _timing_allows_max_floor(timing_meta, elite_preview)
    )
    if always_max_entry or (
        candidate.mode == "explosion"
        and (top_explosion_max or elite_full_lot)
        and bool(getattr(settings, "explosion_always_force_max_lots", True))
        and timing_ok_for_max_floor
    ):
        from app.engines.capital_allocator import apply_explosion_always_max_lots

        floor_lots = apply_explosion_always_max_lots(
            lots, symbol, fill_premium, mode=str(candidate.mode or "explosion"),
        )
        if floor_lots > lots or always_max_entry:
            lots = floor_lots
            if (
                trap_meta.get("fakeExplosionTrap")
                and not always_max_entry
            ):
                from app.engines.explosion_entry_guards import cap_fake_explosion_trap_lots

                prev = lots
                lots = cap_fake_explosion_trap_lots(
                    lots, trap_meta, bypass_soft_cap=False,
                )
                if lots < prev and trap_meta.get("action") == "cut_size":
                    top_explosion_max = False
                    elite_full_lot = False
            if exit_plan is not None:
                exit_plan["lots"] = lots
                reasons = list(exit_plan.get("reasoning") or [])
                reasons.append(
                    f"Post-tune max-lot floor: restored {lots} lots "
                    f"({'executed-entry always max' if always_max_entry else 'top explosion / elite full lot'})"
                )
                exit_plan["reasoning"] = reasons
    if timing_meta and not always_max_entry:
        from app.engines.entry_timing import cap_lots_for_timing

        capped = cap_lots_for_timing(lots, timing_meta)
        if capped < lots:
            lots = capped
            top_explosion_max = False
            if exit_plan is not None:
                exit_plan["lots"] = lots
    if always_max_entry:
        lots = force_executed_entry_max_lots(
            lots, symbol, fill_premium, mode=str(candidate.mode or ""), settings=settings,
        )
        if exit_plan is not None:
            exit_plan["lots"] = lots
        top_explosion_max = True
        elite_full_lot = True
        top_rank_full_budget_lots = True
    if exit_plan and settings.edge_engine_enabled:
        plan_obj = AdaptiveExitPlan.from_dict(exit_plan)
        # Jul30: edge_tighten crushed calculated ~20pt SL to 7.99 on max-lot ELITE.
        skip_edge_sl_tighten = bool(
            exit_plan.get("naturalStopPoints")
            or high_conviction
            or top_explosion_max
            or elevated_size
            or elite_full_lot
        )
        plan_obj = tune_plan_with_edge(
            plan_obj, edge, snap.spotChart, entry_velocity_3s,
        )
        # Merge edge fields only — do not drop size-tune / chart metadata.
        exit_plan = {**exit_plan, **plan_obj.to_dict()}
        natural = float(exit_plan.get("naturalStopPoints") or 0)
        if natural > 0:
            preserve = float(
                getattr(settings, "explosion_sl_preserve_natural_frac", 0.85) or 0.85
            )
            floor = natural * max(0.0, min(1.0, preserve))
            if float(exit_plan.get("stopPoints") or 0) < floor:
                exit_plan["stopPoints"] = round(floor, 2)
                reasons = list(exit_plan.get("reasoning") or [])
                reasons.append(f"Protect natural SL {floor:.1f}pt from edge/chart crush")
                exit_plan["reasoning"] = reasons
            # Keep entry baseline in lockstep after final SL.
            exit_plan["entryStopPoints"] = float(exit_plan["stopPoints"])
            exit_plan["naturalStopPoints"] = natural
        elif skip_edge_sl_tighten and exit_plan.get("entryStopPoints"):
            exit_plan["entryStopPoints"] = float(exit_plan.get("stopPoints") or exit_plan["entryStopPoints"])

    # ELITE full-capital FTV: floor SL to proper room (% of premium / min points) so a
    # toy 8pt stop does not clip the runner before the vertical develops.
    if elite_full_lot and exit_plan:
        min_pts = float(
            getattr(settings, "elite_full_lot_min_stop_points", 16.0) or 16.0
        )
        min_pct = float(
            getattr(settings, "elite_full_lot_min_stop_pct_of_premium", 0.18) or 0.18
        )
        floor_sl = max(min_pts, float(fill_premium or 0) * max(0.0, min_pct))
        cur_sl = float(exit_plan.get("stopPoints") or 0)
        if floor_sl > 0 and cur_sl + 1e-9 < floor_sl:
            exit_plan["stopPoints"] = round(floor_sl, 2)
            exit_plan["entryStopPoints"] = round(floor_sl, 2)
            reasons = list(exit_plan.get("reasoning") or [])
            reasons.append(
                f"ELITE full-lot SL floor {floor_sl:.1f}pt "
                f"(min {min_pts:.0f}pt / {min_pct:.0%} of entry)"
            )
            exit_plan["reasoning"] = reasons

    final_stop_points = float(exit_plan.get("stopPoints") or stop_pts)
    trap_cap_locked = bool(
        trap_meta.get("fakeExplosionTrap")
        and trap_meta.get("action") == "cut_size"
        and trap_meta.get("lotCap") is not None
        and lots <= int(trap_meta["lotCap"])
    )
    ignore_daily_loss_stop = False
    if snapshots and bool(
        (state.dailyProfitGate or {}).get("dailyLossStopExpiryTopOnly")
    ):
        from app.engines.bad_day_routing import candidate_qualifies_expiry_daily_loss_stop_bypass

        ignore_daily_loss_stop = candidate_qualifies_expiry_daily_loss_stop_bypass(
            candidate, snapshots,
        )
    ignore_per_trade_risk = always_max_entry or _ignore_per_trade_risk_cap_for_entry(
        elite_full_lot=bool(elite_full_lot),
        top_rank_full_budget_lots=bool(top_rank_full_budget_lots),
        high_conviction=bool(high_conviction),
        allocation=allocation,
        candidate_score=float(candidate.score or 0),
        trap_cap_locked=trap_cap_locked,
        state=state,
        snapshots=snapshots,
    )
    final_risk_ok, final_risk_reason = _risk_engine.check_new_entry(
        state,
        symbol,
        candidate.side,
        lots,
        fill_premium,
        lot_mult,
        strategy_type=candidate.strategy_type,
        strike=candidate.strike,
        stop_points=final_stop_points,
        ignore_per_trade_risk_cap=ignore_per_trade_risk,
        ignore_daily_loss_stop=ignore_daily_loss_stop,
    )
    if (
        not final_risk_ok
        and final_risk_reason == "per_trade_risk_exceeded"
        and bool(getattr(settings, "elite_preentry_risk_cap_reduce_enabled", True))
        and bool(getattr(settings, "elite_trade_engine_enabled", False))
        and not ignore_per_trade_risk
        and not always_max_entry
    ):
        reduced_lots = _elite_preentry_risk_cap_lots(
            lots=lots,
            lot_mult=lot_mult,
            stop_points=final_stop_points,
            settings=settings,
        )
        if reduced_lots < lots:
            lots = reduced_lots
            final_risk_ok, final_risk_reason = _risk_engine.check_new_entry(
                state,
                symbol,
                candidate.side,
                lots,
                fill_premium,
                lot_mult,
                strategy_type=candidate.strategy_type,
                strike=candidate.strike,
                stop_points=final_stop_points,
                ignore_per_trade_risk_cap=ignore_per_trade_risk,
                ignore_daily_loss_stop=ignore_daily_loss_stop,
            )
    if not final_risk_ok:
        return False, final_risk_reason

    entry_chart_conf = float(exit_plan.get("chartConfidence") or 0)
    chart_conf_source = "exit_plan"
    if entry_chart_conf <= 0:
        from app.engines.chart_exit_levels import chart_trade_confidence
        entry_chart_conf, _ = chart_trade_confidence(snap, candidate.side)
        chart_conf_source = "chart_trade_confidence"
    _stash_entry_chart_confidence(candidate, entry_chart_conf, chart_conf_source)
    conf_floor_blocked, conf_floor_reason = entry_chart_confidence_floor_blocks(
        entry_chart_conf, datetime.now(IST), settings,
    )
    if conf_floor_blocked:
        return False, conf_floor_reason
    sized_lots = entry_chart_confidence_lots(lots, entry_chart_conf, datetime.now(IST), settings)
    chart_conf_half_size = sized_lots < lots
    lots = sized_lots
    if chart_conf_half_size and isinstance(exit_plan, dict):
        exit_plan["lots"] = lots

    ctx_extra: dict[str, Any] = {
        "selectionScore": round(candidate.score, 2),
        "radarScoreAtEntry": round(
            float(getattr(candidate, "radarScoreAtEntry", 0) or 0), 2
        ),
        "liveEntryScore": round(float(getattr(candidate, "liveEntryScore", 0) or candidate.score), 2),
        "liveEntryScoreMeta": getattr(candidate, "liveEntryScoreMeta", None) or live_score_meta,
        "selectionMode": candidate.mode,
        "radarKey": (
            f"{symbol.upper()}:{candidate.side.value}:{float(candidate.strike):g}"
        ),
        "lots": lots,
        "edgeScore": edge.to_dict(),
        "tradeBudgetInr": exit_plan.get("tradeBudgetInr"),
        "exitPlan": exit_plan,
        "entryChartConfidence": round(entry_chart_conf, 1),
        **entry_chart_confidence_frozen(entry_chart_conf),
        **entry_vwap_read(symbol, candidate),
        "chartConfidenceHalfSize": chart_conf_half_size,
        "chartConfidence": round(entry_chart_conf, 1),
        "executionMode": _execution_mode(settings),
        "optionExpiry": snap.optionExpiry,
        "slippage": slip_meta,
        "signalPremium": signal_premium,
        "paperLiveParity": use_parity,
        "executionChart": chart_meta,
        "highConviction": bool(high_conviction),
        "elevatedSize": bool(elevated_size),
        "indexConfirmedFtv": bool(index_confirmed_ftv),
        "eliteFullLot": bool(elite_full_lot),
        "topExplosionMaxLots": bool(top_explosion_max),
        "executedEntryAlwaysMaxLots": bool(always_max_entry),
        "topRankFullBudgetLots": top_rank_full_budget_lots,
        "fullSleeveQualified": full_sleeve_authorized,
        "ftvAuthorizationMode": (
            policy_decision.mode if policy_decision is not None else None
        ),
        "ftvAuthorizationReason": (
            policy_decision.reason if policy_decision is not None else None
        ),
        "ftvMaxCapitalPct": (
            policy_decision.max_capital_pct
            if policy_decision is not None
            else None
        ),
        "baseWindowFullLots": bool(base_window_full_lots),
        "structuredColdMaxLots": bool(structured_cold_max),
        "callAtBaseBestTrade": bool(call_base_best_max),
        "topMomentMaxLots": top_moment_lot_meta.get("topMomentMaxLots"),
        "topMomentType": top_moment_lot_meta.get("topMomentType"),
        "topMomentMaxLotsCapReason": top_moment_lot_meta.get("topMomentMaxLotsCapReason"),
        "sameStrikePostWinCap": post_win_cap_meta or None,
        "timingAssessment": timing_meta or None,
    }
    from app.engines.trade_ranking import rank_entry_candidate

    causal_ranking = dict(
        (getattr(candidate, "pretrade_meta", None) or {}).get("causalRanking")
        or rank_entry_candidate(candidate)
    )
    causal_ranking.setdefault(
        "cycleRank",
        allocation.rank if allocation is not None else 1,
    )
    ctx_extra.update(
        {
            "cycleRank": causal_ranking["cycleRank"],
            "rankScore": causal_ranking.get("rankScore"),
            "rankGrade": causal_ranking.get("grade"),
            "rankReasons": list(causal_ranking.get("reasons") or []),
            "rankPenalties": list(causal_ranking.get("penalties") or []),
            "causalRanking": causal_ranking,
        }
    )
    if allocation is not None:
        ctx_extra.update(
            {
                "allocationRank": allocation.rank,
                "allocationBudgetInr": round(allocation.budgetInr, 2),
                "allocationRemainingBeforeInr": round(
                    allocation.remainingBeforeInr,
                    2,
                ),
                "allocationCashReserveInr": round(allocation.cashReserveInr, 2),
                "allocationWeight": round(allocation.weight, 4),
                "allocatedCostInr": round(fill_premium * lots * lot_mult, 2),
            }
        )
    from app.engines.moneyness import classify_moneyness

    if snap.spot and snap.spot > 0:
        ctx_extra["moneyness"] = classify_moneyness(
            candidate.side,
            candidate.strike,
            float(snap.spot),
            symbol=symbol,
            atm=float(snap.atmStrike) if snap.atmStrike else None,
        )
        ctx_extra["atmStrike"] = snap.atmStrike
    if snap.psychology:
        ctx_extra["psychology"] = snap.psychology.get("label", "NEUTRAL")
        ctx_extra["psychologyLabel"] = snap.psychology.get("label", "NEUTRAL")
        ctx_extra["psychologyExitBias"] = snap.psychology.get("exitBias", "BALANCED")
    if trap_meta.get("fakeExplosionTrap"):
        ctx_extra.update({k: v for k, v in trap_meta.items() if v is not None})
        escalate = trap_meta.get("psychologyEscalate")
        if escalate:
            ctx_extra["psychology"] = escalate
            ctx_extra["psychologyLabel"] = escalate
            ctx_extra["psychologyExitBias"] = "PROTECT"
            ctx_extra["psychologyTrapOverride"] = True
        if trap_meta.get("lotCap") is not None and lots <= int(trap_meta["lotCap"]):
            ctx_extra["trapCapHonored"] = True
        # Keep lots in context aligned with trap-capped size.
        ctx_extra["lots"] = lots
    if getattr(candidate, "pretrade_meta", None):
        ctx_extra["pretrade"] = candidate.pretrade_meta
    if entry_velocity_3s > 0:
        ctx_extra["velocity3s"] = entry_velocity_3s
        ctx_extra["entryVelocity3s"] = entry_velocity_3s
    if candidate.mode == "explosion" and candidate.explosion_event:
        ev = candidate.explosion_event
        from app.engines.extreme_explosion_moment import (
            extreme_all_in_meta,
            is_extreme_explosion_all_in_bypass,
        )
        from app.engines.morning_premium_capture import is_afternoon_capture_event

        afternoon = is_afternoon_capture_event(ev, chart=snap.spotChart)
        from app.engines.ict_breakout_monitor import (
            analyze_explosion_event_ict,
            first_lift_entry_readiness,
        )

        ict = analyze_explosion_event_ict(ev, snap)
        alert = candidate.alert if isinstance(candidate.alert, dict) else {}
        early_base_runner, lift_readiness_reason = first_lift_entry_readiness(
            snap=snap,
            event=ev,
            ict=ict,
            alert=alert,
        )
        if lift_readiness_reason:
            ctx_extra["ictBaseReadinessReason"] = lift_readiness_reason
        first_lift_runner = bool(
            early_base_runner
            and (alert.get("ictFirstLift") or getattr(ict, "first_lift", False))
        )
        # Preserve the strict selector proof if live ICT re-analysis flickers at fill.
        # Otherwise a valid WATCH first-lift falls back to the standard 12pt exit path.
        ict_flat_vertical = bool(ict.flat_then_vertical or early_base_runner)
        base_rel = float(
            getattr(ict, "base_relative_move_pct", 0)
            or alert.get("ictBaseRelativeMovePct")
            or 0
        )
        base_premium = float(
            getattr(ict, "base_premium", 0)
            or alert.get("ictBasePremium")
            or local_base_prem
            or 0
        )
        from app.engines.sep09_intent_guards import classify_sep09_rip_lane_for_entry

        ctx_extra["sep09RipLane"] = classify_sep09_rip_lane_for_entry(
            state, candidate, snap,
        )
        ctx_extra.update({
            "explosionTier": ev.tier,
            "explosionScore": ev.explosion_score,
            "afternoonCapture": afternoon,
            "dailyMovePct": float(ev.daily_move_pct or 0),
            "peakMovePct": float(ev.peak_move_pct or 0),
            "ictBreakout": ict.active,
            "ictPattern": ict.pattern,
            "ictScore": round(ict.score, 1),
            "ictMegaRip": ict.mega_rip,
            "ictPremiumFvg": ict.premium_fvg,
            "ictFlatThenVertical": ict_flat_vertical,
            "ictFirstLift": bool(first_lift_runner),
            "firstLiftCapture": bool(first_lift_runner),
            "ictBaseArmed": bool(
                alert.get("ictBaseArmed") or getattr(ict, "base_armed", False)
            ),
            "ictArmedBaseLaunch": bool(
                alert.get("ictArmedBaseLaunch")
                or getattr(ict, "armed_base_launch", False)
            ),
            "armedBaseCapture": bool(
                early_base_runner
                and (
                    alert.get("ictArmedBaseLaunch")
                    or getattr(ict, "armed_base_launch", False)
                )
            ),
            "armedBaseExpiresAt": str(getattr(ict, "armed_base_expires_at", "") or ""),
            "armedAt": str(getattr(ict, "armed_at", "") or ""),
            "ictFlatVerticalQuality": round(float(getattr(ict, "flat_vertical_quality", 0) or 0), 1),
            "ictFlatVerticalGrade": getattr(ict, "flat_vertical_grade", ""),
            "ictReasons": ict.reasons,
            # Local-base entry instrumentation — correlate entry base-rel% + the adaptive
            # window used with the trade outcome to tune the 15–40 range from real data.
            "localBaseBaseRelPct": round(base_rel, 1),
            "localBaseBasePremium": round(base_premium, 2),
        })
        ctx_extra["vixRegime"] = vix_ctx
        from app.engines.advanced_indicators import build_entry_confluence

        ctx_extra["signalConfluence"] = build_entry_confluence(snap, ev)
        from app.engines.local_base_chart_bypass import local_base_entry_window

        _lb_min, _lb_max = local_base_entry_window(
            str(ev.tier or ""), float(getattr(ev, "volume_surge", 0) or 0),
        )
        ctx_extra["localBaseEntryWindow"] = [round(_lb_min, 1), round(_lb_max, 1)]
        if good_day_ict:
            ctx_extra["maxProfitCapture"] = bool(ict_meta.get("maxProfitCapture"))
            ctx_extra["goodDayIctCapture"] = bool(ict_meta.get("maxProfitCapture"))
            ctx_extra["allDayIctCapture"] = bool(ict_meta.get("allDayIctCapture"))
            ctx_extra["defensiveBaseRip"] = bool(ict_meta.get("defensiveBaseRip"))
            ctx_extra["ictCapturePath"] = ict_meta.get("capturePath")
            ctx_extra["ictCaptureMeta"] = ict_meta
        if first_lift_runner:
            # Entry already passed strict quality, heat, volume and live-turn proof.
            # Give it the same peak-managed exit semantics even before chart alignment.
            ctx_extra["maxProfitCapture"] = True
            ctx_extra["momentType"] = "first_lift_local_base"
        elif bool(ctx_extra.get("armedBaseCapture")):
            # Armed local-base launch — same hold-to-max path as first lift (100%+ FTV).
            ctx_extra["maxProfitCapture"] = True
            ctx_extra["momentType"] = "armed_base_local_base"
        elif ict_flat_vertical:
            # Authorized FTV at local base — always ride toward max points.
            ctx_extra["maxProfitCapture"] = True
            ctx_extra["momentType"] = "flat_then_vertical"
        from app.engines.pad_lane_capture import ALL_PAD_LANE_REASONS

        _pad_lane_reasons = set(ALL_PAD_LANE_REASONS) | {
            "building_local_base_lift_ready",
        }
        _pad_lane_moment_stamps = {
            "slow_grind_sudden_lift_ready": (
                "slow_grind_sudden_lift",
                {"slowGrindSuddenLift": True},
            ),
            "fast_bullish_local_base_ready": (
                "fast_bullish_local_base",
                {"fastBullishLocalBase": True},
            ),
            "v_rip_session_low_ready": ("v_rip_session_local_base", {}),
            "building_local_base_lift_ready": ("building_local_base_lift", {}),
            "squeeze_release_ready": (
                "squeeze_release",
                {"squeezeRelease": True},
            ),
            "index_led_option_lag_ready": (
                "index_led_option_lag",
                {"indexLedOptionLag": True},
            ),
            "stealth_cvd_coil_ready": (
                "stealth_cvd_coil",
                {"stealthCvdCoil": True},
            ),
            "micro_pullback_retest_ready": (
                "micro_pullback_retest",
                {"microPullbackRetest": True},
            ),
            "premium_fvg_pad_ready": (
                "premium_fvg_pad",
                {"premiumFvgPad": True},
            ),
            "double_dip_vbase_ready": (
                "double_dip_vbase",
                {"doubleDipVbase": True},
            ),
            "early_radar_pad_ready": (
                "early_radar_pad_ftv",
                {"earlyRadarPadCapture": True},
            ),
        }
        if lift_readiness_reason in _pad_lane_reasons:
            ctx_extra["maxProfitCapture"] = True
            ctx_extra["vBaseFtvRunner"] = True
            stamp = _pad_lane_moment_stamps.get(lift_readiness_reason)
            if stamp is not None:
                ctx_extra["momentType"] = stamp[0]
                ctx_extra.update(stamp[1])
        # ELITE always rides to max TP (peak-capture hold) when enabled — the top tier is
        # exactly the runner we must not clip early.
        if bool(getattr(settings, "elite_ride_max_tp_enabled", True)) and str(
            getattr(ev, "tier", "") or ""
        ).upper() == "ELITE":
            ctx_extra["maxProfitCapture"] = True
        elif ict.mega_rip:
            ctx_extra["momentType"] = "mega_rip"
        elif ict.premium_fvg:
            ctx_extra["momentType"] = "premium_fvg"
        # Closed loop: apply the accumulated EOD knowledge for THIS moment type. Once enough
        # samples exist, stamp the LEARNED trail keep-ratio so the runner rides high-hit
        # movers (e.g. SENSEX ELITE FTV, learned ~0.85) harder and tightens low-hit buckets
        # (~0.60). Near-base / stop learned fields are stamped observe-only for now.
        if bool(getattr(settings, "eod_learning_apply_enabled", False)):
            try:
                from app.engines.eod_ftv_learning import learned_ftv_profile

                _tier_l = str(getattr(ev, "tier", "") or "").upper()
                _side_l = str(
                    getattr(candidate.side, "value", candidate.side) or ""
                ).upper()
                prof = learned_ftv_profile(symbol, _side_l, _tier_l)
                min_n = int(getattr(settings, "eod_learning_apply_min_samples", 5) or 5)
                if prof and int(prof.get("count", 0)) >= min_n:
                    keep = float(prof.get("recommendedTrailKeepRatio") or 0)
                    if keep > 0:
                        ctx_extra["learnedTrailKeepRatio"] = max(0.60, min(0.85, keep))
                    ctx_extra["learnedNearBaseMaxPct"] = prof.get("recommendedNearBaseMaxPct")
                    ctx_extra["learnedStopPct"] = prof.get("recommendedStopPct")
                    ctx_extra["learnedProfileCount"] = int(prof.get("count", 0))
            except Exception:
                pass
        # Stamp V/FTV near-base runners so exits hold soft locks until ~100% of
        # entry premium, then trail for multi-bagger extensions (68→140→220).
        _vbase_rel = float(base_rel or 0)
        _vbase_max_rel = float(
            getattr(settings, "ftv_vbase_hundred_pct_max_entry_rel_pct", 25.0) or 25.0
        )
        if (
            bool(getattr(settings, "ftv_vbase_hundred_pct_hold_enabled", True))
            and bool(ctx_extra.get("maxProfitCapture"))
            and (
                lift_readiness_reason in _pad_lane_reasons
                or (
                    0 < _vbase_rel <= _vbase_max_rel
                    and (
                        first_lift_runner
                        or bool(ctx_extra.get("armedBaseCapture"))
                        or ict_flat_vertical
                        or bool(ctx_extra.get("ictFirstLift"))
                        or str(ctx_extra.get("momentType") or "")
                        in (
                            "first_lift_local_base",
                            "armed_base_local_base",
                            "flat_then_vertical",
                            "slow_grind_sudden_lift",
                            "fast_bullish_local_base",
                            "v_rip_session_local_base",
                            "building_local_base_lift",
                            "squeeze_release",
                            "index_led_option_lag",
                            "stealth_cvd_coil",
                            "micro_pullback_retest",
                            "premium_fvg_pad",
                            "double_dip_vbase",
                        )
                    )
                )
            )
        ):
            ctx_extra["vBaseFtvRunner"] = True
        # Stage trail ladder — project max TP + stage size for flat→vertical / FVG / mega.
        from app.engines.moment_stage_trail import build_moment_stage_plan

        _max_profit = bool(
            ctx_extra.get("maxProfitCapture")
            or ctx_extra.get("defensiveBaseRip")
            or ict_flat_vertical
            or ict.mega_rip
        )
        stage_plan = build_moment_stage_plan(
            entry_premium=float(fill_premium or candidate.premium or 50),
            base_premium=base_premium,
            exit_plan=exit_plan if isinstance(exit_plan, dict) else None,
            velocity_3s=float(
                getattr(ict, "velocity_3s", 0)
                or entry_velocity_3s
                or 0
            ),
            volume_surge=float(getattr(ict, "volume_surge", 0) or getattr(ev, "volume_surge", 0) or 1),
            session_move_pct=float(getattr(ict, "session_move_pct", 0) or getattr(ev, "daily_move_pct", 0) or 0),
            premium_fvg=bool(ict.premium_fvg),
            flat_then_vertical=ict_flat_vertical,
            mega_rip=bool(ict.mega_rip),
            max_profit=_max_profit,
        )
        if stage_plan:
            ctx_extra.update(stage_plan)
            plan = dict(ctx_extra.get("exitPlan") or {})
            plan.update(stage_plan)
            ctx_extra["exitPlan"] = plan
        from app.engines.moment_capture_tp_anchor import stamp_moment_capture_index_scope_on_context

        stamp_moment_capture_index_scope_on_context(
            ctx_extra,
            symbol=symbol,
            side=candidate.side,
            snap=snap,
            settings=settings,
        )
        from app.engines.peak_prediction import predict_peak, stamp_peak_prediction_on_context

        peak_pred = predict_peak(
            symbol=symbol,
            side=candidate.side,
            strike=float(candidate.strike),
            entry_premium=float(fill_premium or candidate.premium or 50),
            snap=snap,
            tier=str(ev.tier or ""),
            base_premium=base_premium,
            base_rel_pct=base_rel,
            alert=candidate.alert if isinstance(candidate.alert, dict) else None,
            ict=ict,
            exit_plan=exit_plan if isinstance(exit_plan, dict) else None,
            velocity_3s=float(
                getattr(ict, "velocity_3s", 0) or entry_velocity_3s or 0
            ),
            volume_surge=float(
                getattr(ict, "volume_surge", 0) or getattr(ev, "volume_surge", 0) or 1
            ),
            session_move_pct=float(
                getattr(ict, "session_move_pct", 0) or getattr(ev, "daily_move_pct", 0) or 0
            ),
            premium_fvg=bool(ict.premium_fvg),
            flat_then_vertical=ict_flat_vertical,
            mega_rip=bool(ict.mega_rip),
            max_profit=_max_profit,
        )
        if peak_pred.get("enabled"):
            ctx_extra = stamp_peak_prediction_on_context(ctx_extra, peak_pred)
        if call_base_best_max and getattr(candidate, "side", None) == Side.CALL:
            from app.engines.best_trade_policy import stamp_call_at_base_exit_hold
            from app.engines.pe_win_ce_mirror import call_ce_base_context_armed

            alert_dict = candidate.alert if isinstance(candidate.alert, dict) else {}
            _, base_reason, _ = call_ce_base_context_armed(
                state,
                snap,
                symbol,
                alert_dict,
                readiness_reason=str(lift_readiness_reason or ""),
                settings=settings,
            )
            stamp_call_at_base_exit_hold(
                ctx_extra,
                assessment=(
                    ctx_extra.get("eliteAssessment") or elite_preview or None
                ),
                base_rel_pct=float(ctx_extra.get("localBaseBaseRelPct") or base_rel or 0),
                base_premium=float(
                    ctx_extra.get("localBaseBasePremium") or base_premium or 0
                ),
                entry_premium=float(fill_premium or candidate.premium or 50),
                exit_plan=exit_plan if isinstance(exit_plan, dict) else None,
                tier=str(getattr(ev, "tier", "") or ""),
                velocity_3s=float(
                    getattr(ict, "velocity_3s", 0) or entry_velocity_3s or 0
                ),
                volume_surge=float(
                    getattr(ict, "volume_surge", 0)
                    or getattr(ev, "volume_surge", 0)
                    or 1
                ),
                session_move_pct=float(
                    getattr(ict, "session_move_pct", 0)
                    or getattr(ev, "daily_move_pct", 0)
                    or 0
                ),
                first_lift=bool(first_lift_runner),
                ict_flat_vertical=bool(ict_flat_vertical),
                settings=settings,
                base_context_reason=base_reason,
            )
        from app.engines.modest_peak_mode import (
            apply_modest_peak_entry_stamp,
            cap_modest_peak_stage_plan,
        )

        modest_stamped = apply_modest_peak_entry_stamp(
            ctx_extra,
            edge=edge,
            tier=str(getattr(ev, "tier", "") or ""),
            afternoon_capture=afternoon,
            ict_flat_vertical=ict_flat_vertical,
            mega_rip=bool(ict.mega_rip),
            first_lift_runner=first_lift_runner,
            velocity_3s=float(
                getattr(ict, "velocity_3s", 0) or entry_velocity_3s or 0
            ),
            lift_readiness_reason=str(lift_readiness_reason or ""),
            entry_premium=float(fill_premium or candidate.premium or 50),
            snapshots=snapshots,
            settings=settings,
        )
        if modest_stamped and stage_plan:
            capped = cap_modest_peak_stage_plan(
                stage_plan,
                float(fill_premium or candidate.premium or 50),
                settings=settings,
            )
            ctx_extra.update(capped)
            plan = dict(ctx_extra.get("exitPlan") or {})
            plan.update(capped)
            ctx_extra["exitPlan"] = plan
        if is_extreme_explosion_all_in_bypass(candidate=candidate):
            ctx_extra.update(extreme_all_in_meta(candidate=candidate))
        if faded_rip_meta:
            ctx_extra.update(faded_rip_meta)
    elif candidate.mode == "scalp" and candidate.suggestion:
        ctx_extra.update({
            "tqs": candidate.suggestion.tqs,
            "confidence": candidate.suggestion.confidence,
        })
    elif candidate.mode == "swing" and candidate.alert:
        ctx_extra.update({
            "swingType": candidate.alert.get("swingType"),
            "confidence": candidate.confidence,
            "targetPct": candidate.alert.get("targetPct"),
            "stopPct": candidate.alert.get("stopPct"),
            "maxHoldDays": candidate.alert.get("maxHoldDays"),
            "reason": candidate.swing_setup.reason if candidate.swing_setup else "",
        })
    elif candidate.mode in ("quick_sideways", "slow_bounce"):
        regime = snap.regime
        ctx_extra["inChop"] = snapshot_in_chop(snap)
        ctx_extra["regime"] = regime.value if hasattr(regime, "value") else str(regime)
        if candidate.mode == "slow_bounce":
            ctx_extra.update(candidate.pretrade_meta or {})
    elif candidate.mode == "worst_day_itm_fade":
        regime = snap.regime
        ctx_extra["inChop"] = snapshot_in_chop(snap)
        ctx_extra["regime"] = regime.value if hasattr(regime, "value") else str(regime)
        ctx_extra.update(candidate.pretrade_meta or {})

    if entry_cycle_id:
        ctx_extra["entryCycleId"] = str(entry_cycle_id)

    if not ctx_extra.get("instrumentKey"):
        if instrument_key:
            ctx_extra["instrumentKey"] = instrument_key
        else:
            ik = _heatmap_instrument_key(snap, candidate.strike, candidate.side)
            if ik:
                ctx_extra["instrumentKey"] = ik

    # Defense in depth immediately before any paper/live order path. Candidate
    # ranking and ELITE bypasses cannot make an OTM contract executable.
    from app.engines.moneyness import atm_itm_entry_allows

    hard_mn_ok, hard_mn_reason, hard_mn_meta = atm_itm_entry_allows(
        candidate.side,
        candidate.strike,
        snap,
    )
    if not hard_mn_ok:
        return False, hard_mn_reason
    ctx_extra.update(hard_mn_meta)

    if bool(getattr(settings, "ftv_elite_top_only_enabled", True)):
        from app.engines.trade_ranking import (
            ftv_authorization_policy,
            ftv_policy_settings,
            rank_entry_candidate,
        )

        latest_policy_snap = (
            (snapshots or {}).get(str(symbol).upper())
            or snap
        )
        final_faded = False
        if candidate.mode == "explosion" and candidate.explosion_event is not None:
            from app.engines.explosion_entry_guards import detect_faded_vertical_rip

            final_faded, _ = detect_faded_vertical_rip(
                candidate.explosion_event, latest_policy_snap
            )
        from app.engines.trade_ranking import (
            ftv_authorization_policy,
            ftv_policy_settings,
            rank_entry_candidate,
            resolve_policy_day_mode,
        )

        final_ranking = rank_entry_candidate(
            candidate,
            faded=final_faded,
            snapshot=latest_policy_snap,
        )
        final_money_ok, _, _ = atm_itm_entry_allows(
            candidate.side,
            candidate.strike,
            latest_policy_snap,
        )
        final_policy = ftv_authorization_policy(
            final_ranking.get("evidence") or {},
            final_ranking,
            snapshot_available=True,
            atm_itm_allowed=final_money_ok,
            allocation_rank=allocation.rank if allocation is not None else None,
            require_allocation_rank_one=True,
            day_mode=resolve_policy_day_mode(state),
            **ftv_policy_settings(settings),
        )
        if not final_policy.allowed:
            return False, final_policy.reason
        elite_engine = bool(getattr(settings, "elite_trade_engine_enabled", False))
        if elite_engine or bool(getattr(settings, "top_moments_only_enabled", True)):
            from app.engines.top_moment_gate import top_moment_entry_allowed

            top_ok, top_reason, _ = top_moment_entry_allowed(
                final_ranking.get("evidence") or {},
                final_ranking,
                top_moments_only_enabled=not elite_engine,
                min_grade=str(getattr(settings, "top_moments_min_grade", "A") or "A"),
                day_mode=resolve_policy_day_mode(state),
                state=state,
                snapshots=snapshots,
                side=str(getattr(candidate.side, "value", candidate.side) or ""),
            )
            if not top_ok:
                return False, top_reason
            if elite_engine:
                from app.engines.elite_trade_budget import elite_budget_blocks_entry

                blocked, budget_reason, assessment = elite_budget_blocks_entry(
                    state,
                    final_ranking.get("evidence") or {},
                    final_ranking,
                    settings=settings,
                    snapshots=snapshots,
                    day_mode=resolve_policy_day_mode(state),
                    candidate=candidate,
                )
                if blocked:
                    return False, budget_reason
                ctx_extra["eliteAssessment"] = assessment
                ctx_extra["eliteTradeBudget"] = assessment.get("mustTake")
                if assessment.get("sameStrikePostWinFreshBase"):
                    ctx_extra["sameStrikePostWinFreshBase"] = True
                    pre_fb = (candidate.pretrade_meta or {}).get(
                        "sameStrikePostWinFreshBaseMeta"
                    )
                    if isinstance(pre_fb, dict):
                        ctx_extra["sameStrikePostWinFreshBaseMeta"] = pre_fb
                if assessment.get("adjacentStrikePeakKeepContinuation"):
                    ctx_extra["adjacentStrikePeakKeepContinuation"] = True
                    pre_adj = (candidate.pretrade_meta or {}).get(
                        "adjacentStrikePeakKeepContinuationMeta"
                    )
                    if isinstance(pre_adj, dict):
                        ctx_extra["adjacentStrikePeakKeepContinuationMeta"] = pre_adj
                alert_fb = (
                    candidate.alert
                    if isinstance(getattr(candidate, "alert", None), dict)
                    else None
                )
                if alert_fb and alert_fb.get("sameStrikePostWinFreshBase"):
                    ctx_extra.setdefault("sameStrikePostWinFreshBase", True)
                    meta_fb = alert_fb.get("sameStrikePostWinFreshBaseMeta")
                    if isinstance(meta_fb, dict):
                        ctx_extra.setdefault("sameStrikePostWinFreshBaseMeta", meta_fb)
                if alert_fb and alert_fb.get("adjacentStrikePeakKeepContinuation"):
                    ctx_extra.setdefault("adjacentStrikePeakKeepContinuation", True)
                    meta_adj = alert_fb.get("adjacentStrikePeakKeepContinuationMeta")
                    if isinstance(meta_adj, dict):
                        ctx_extra.setdefault(
                            "adjacentStrikePeakKeepContinuationMeta", meta_adj,
                        )
                if candidate.mode == "explosion" and candidate.explosion_event:
                    from app.engines.elite_runner_exit_bundle import (
                        apply_elite_runner_exit_bundle,
                        refresh_runner_exit_plans,
                    )

                    _ev = candidate.explosion_event
                    _base_rel = float(ctx_extra.get("localBaseBaseRelPct") or 0)
                    apply_elite_runner_exit_bundle(
                        ctx_extra,
                        assessment=assessment,
                        base_rel_pct=_base_rel,
                        first_lift=bool(
                            ctx_extra.get("ictFirstLift")
                            or ctx_extra.get("firstLiftCapture")
                        ),
                        ict_flat_vertical=bool(ctx_extra.get("ictFlatThenVertical")),
                        tier=str(getattr(_ev, "tier", "") or ""),
                        settings=settings,
                    )
                    refresh_runner_exit_plans(
                        ctx_extra,
                        entry_premium=float(
                            fill_premium or candidate.premium or 50
                        ),
                        base_premium=float(
                            ctx_extra.get("localBaseBasePremium") or base_premium or 0
                        ),
                        exit_plan=(
                            ctx_extra.get("exitPlan")
                            if isinstance(ctx_extra.get("exitPlan"), dict)
                            else exit_plan
                        ),
                        velocity_3s=float(
                            ctx_extra.get("velocity3s")
                            or ctx_extra.get("entryVelocity3s")
                            or 0
                        ),
                        volume_surge=float(
                            getattr(_ev, "volume_surge", 0) or 1
                        ),
                        session_move_pct=float(
                            getattr(_ev, "daily_move_pct", 0) or 0
                        ),
                        premium_fvg=bool(ctx_extra.get("ictPremiumFvg")),
                        flat_then_vertical=bool(ctx_extra.get("ictFlatThenVertical")),
                        mega_rip=bool(ctx_extra.get("ictMegaRip")),
                        settings=settings,
                    )
        if (
            full_sleeve_authorized
            and (
                policy_decision is None
                or final_policy.mode != policy_decision.mode
                or allocation is None
                or allocation.rank != 1
            )
        ):
            return False, "full_sleeve_policy_changed_before_order"
        # Audit the actual authorization used at the order boundary.
        ctx_extra["ftvAuthorizationMode"] = final_policy.mode
        ctx_extra["ftvAuthorizationReason"] = final_policy.reason
        ctx_extra["ftvMaxCapitalPct"] = final_policy.max_capital_pct

    from app.engines.chop_live_guards import (
        chop_live_entry_blocked,
        chop_live_guard_day_active,
        chop_second_same_side_leg_blocked,
    )

    # Same chop-live entry bar as paper — only when the day is chop-classified, not
    # because enable_live_trading is true (live = paper book + real broker orders).
    if candidate.mode == "explosion" and chop_live_guard_day_active(
        state, snap, snapshots,
    ):
        chop_blocked, chop_reason, chop_meta = chop_live_entry_blocked(
            candidate,
            snap,
            state,
            snapshots=snapshots,
            chart_meta=chart_meta if chart_meta else None,
        )
        if chop_blocked:
            return False, chop_reason
        leg_blocked, leg_reason, leg_meta = chop_second_same_side_leg_blocked(
            candidate,
            state,
            snap,
            snapshots=snapshots,
        )
        if leg_blocked:
            return False, leg_reason
        if chop_live_guard_day_active(state, snap, snapshots):
            ctx_extra["chopLiveGuard"] = True
            ctx_extra.update({k: v for k, v in chop_meta.items() if k != "chopLiveGuard"})

    # Lift-confirm (last gate before the order): never buy a still-falling premium —
    # arm, track the low, buy only after the premium lifts off it (CE/PE symmetric).
    from app.engines.lift_confirm_entry import expiry_counter_trend_blocked, lift_confirm_blocked

    # Expiry day, index trend against the side: breakout or EMA21 reclaim only (CE/PE).
    ect_blocked, ect_reason, ect_meta = expiry_counter_trend_blocked(candidate, settings=settings)
    if ect_meta:
        ctx_extra["expiryCounterTrend"] = ect_meta
    if ect_blocked:
        return False, ect_reason

    from app.engines.put_higher_low_rearm import META_KEY as _REARM_KEY, candidate_is_rearm

    _rearm = candidate_is_rearm(candidate)
    if _rearm:
        # Re-arm already waited for a ≥10 % lift off a higher low — no second lift wait.
        # The falling-premium weak-index guard (inside lift_confirm_blocked) is also not
        # applied: it reads "≥10 % below the 5-min high" as still falling, but a re-arm has
        # already lifted ≥10 % off a deep-pullback low, so the 5-min high is the pre-drop
        # print. Replay (27 sessions): it would block 12 of 17 re-arm trades — 6 wins / 6
        # losses, net +53 % per lot — including Dec 10 84500 PE at 10:09.
        ctx_extra[_REARM_KEY] = (candidate.pretrade_meta or {}).get(_REARM_KEY)
        lc_blocked, lc_reason, lc_meta = False, "put_higher_low_rearm", {}
    else:
        lc_blocked, lc_reason, lc_meta = lift_confirm_blocked(candidate, settings=settings)
        from app.engines.lift_confirm_entry import dip_recovery_may_own_lift_block

        # Only the lift *wait* may be owned by the dip rule; the falling-premium weak-index
        # block (Nov 25-26 losers) keeps its say for every side (Dec 29).
        if dip_recovery_may_own_lift_block(lc_blocked, lc_reason):
            from app.engines.dip_recovery_waiver import dip_recovery_owns_rise_for

            # Rising 8–25 % off its dip-stop low: lift-confirm reads the pre-dip 5-min high as
            # "still falling" and would wait for a second 12 % lift — the dip-recovery rule
            # already waited for the lift, so it decides (Dec 26, same as the re-arm above).
            _owned, _owned_meta = dip_recovery_owns_rise_for(candidate, "lift_confirm")
            if _owned:
                from app.engines.lift_confirm_entry import clear_lift_confirm_key

                clear_lift_confirm_key(candidate)
                lc_meta = {**(lc_meta or {}), "dipRecoveryOwnsRise": _owned_meta}
                lc_blocked, lc_reason = False, "dip_recovery_owns_rise"
    if lc_meta:
        ctx_extra["liftConfirm"] = lc_meta
    if lc_blocked:
        return False, lc_reason

    from app.engines.otm_call_block import otm_call_blocked as _final_otm_call_blocked

    _otm, _otm_reason = _final_otm_call_blocked(candidate.symbol, candidate.side, candidate.strike, snap, settings)
    if _otm:
        return False, _otm_reason

    from app.engines.trend_day_atm_call_waiver import current_marker as _trend_day_marker, final_check as _trend_day_final_check

    if _trend_day_marker():
        _td_ok, _td_reason = _trend_day_final_check(candidate, snap, entry_chart_conf)
        if not _td_ok:
            return False, _td_reason
        ctx_extra["trendDayAtmCallWaiver"] = _trend_day_marker()
        ctx_extra["entryWaiver"] = "trend_day_atm_call_waiver"

    if is_live or use_parity:
        if not client:
            return False, "broker client required for live / paper-live-parity"
        try:
            if is_live:
                order = await place_entry_order(
                    client, snap, candidate.strike, candidate.side, lots,
                )
                ctx_extra.update({
                    "instrumentKey": order["instrument_key"],
                    "brokerOrderId": order["order_id"],
                    "brokerQuantity": order["quantity"],
                    "lotSize": order.get("lot_size", lot_mult),
                    "brokerSimulated": False,
                })
                # Keep checking, cancel if still unfilled, adopt any fill (Dec 08 untracked leg).
                settled = await settle_entry_fill(
                    client,
                    str(order.get("order_id") or ""),
                    wait_seconds=float(getattr(settings, "live_entry_fill_wait_seconds", 4.0)),
                    poll_seconds=float(getattr(settings, "live_entry_fill_poll_seconds", 0.5)),
                    cancel_unfilled=bool(
                        getattr(settings, "live_entry_cancel_unfilled_enabled", True)
                    ),
                )
                ctx_extra["brokerEntrySettle"] = settled
                outcome = settled["outcome"]
                open_trade, decision = entry_settle_decision(outcome)
                if not open_trade:
                    _stash_broker_reject(candidate, order, settled, decision)
                    logger.error(
                        "LIVE ENTRY %s %s %s order %s %s — broker status=%s message=%r",
                        symbol, candidate.side.value, candidate.strike, order.get("order_id"),
                        decision, settled.get("status"), settled.get("statusMessage"),
                    )
                    return False, decision
                if outcome == "filled":
                    fill_premium = round(float(settled["averagePrice"]), 2)
                    filled_qty = int(settled["filledQuantity"] or 0)
                    ordered_qty = int(order.get("quantity") or 0)
                    if 0 < filled_qty < ordered_qty:
                        lot_size = int(order.get("lot_size") or lot_mult) or 1
                        lots = max(1, filled_qty // lot_size)
                        ctx_extra["brokerQuantity"] = filled_qty
                        ctx_extra["brokerPartialFill"] = True
                    slip_meta = dict(slip_meta or {})
                    slip_meta["signalPremium"] = round(float(signal_premium), 2)
                    slip_meta["fillPremium"] = fill_premium
                    ctx_extra["slippage"] = slip_meta
                    ctx_extra["brokerEntryFillPremium"] = fill_premium
                else:
                    # Order still open at the broker: track it at the signal price (Nov 23);
                    # the open-trade loop records the broker fill once it completes.
                    ctx_extra["brokerEntryFillPending"] = True
                    logger.error(
                        "LIVE ENTRY %s %s %s order %s fill not confirmed — tracking it",
                        symbol, candidate.side.value, candidate.strike, order.get("order_id"),
                    )
                state.liveOrdersPlaced += 1
            else:
                order = await simulate_entry_order(
                    client,
                    snap,
                    candidate.strike,
                    candidate.side,
                    lots,
                    signal_premium,
                    candidate.strategy_type,
                    tier=tier,
                )
                fill_premium = order["fill_premium"]
                slip_meta = order.get("slippage", slip_meta)
                ctx_extra["slippage"] = slip_meta
                ctx_extra.update({
                    "instrumentKey": order["instrument_key"],
                    "brokerOrderId": order["order_id"],
                    "brokerQuantity": order["quantity"],
                    "lotSize": order.get("lot_size", lot_mult),
                    "brokerSimulated": True,
                    "orderType": order.get("order_type"),
                    "product": order.get("product"),
                })
        except UpstoxError as e:
            logger.error("Entry failed for %s (%s): %s", symbol, _execution_mode(settings), e)
            return False, f"entry failed: {e}"

    paper = PaperTrade(
        id=str(uuid.uuid4())[:8],
        symbol=symbol,
        side=candidate.side,
        strike=candidate.strike,
        entryPremium=fill_premium,
        currentPremium=fill_premium,
        lots=lots,
        openedAt=datetime.now(IST),
        strategyType=candidate.strategy_type,
        sessionDate=datetime.now(IST).strftime("%Y-%m-%d"),
    )

    from app.engines.call_steady_climb import recent_grant as _steady_climb_grant

    _steady_grant = _steady_climb_grant(symbol, candidate.strike, candidate.side)
    if _steady_grant:
        ctx_extra["callSteadyClimbWaiver"] = _steady_grant
    from app.engines.dip_recovery_waiver import recent_grant as _dip_recovery_grant

    _dip_grant = _dip_recovery_grant(symbol, candidate.strike, candidate.side)
    if _dip_grant:
        ctx_extra["dipRecoveryChaseWaiver"] = _dip_grant
    ctx = _build_context(snap, ctx_extra)
    from app.engines.entry_context import annotate_breadth_bypass, merge_execution_chart_context

    ctx = merge_execution_chart_context(ctx, chart_meta if chart_meta.get("enabled") else None)
    ctx = annotate_breadth_bypass(ctx, side=candidate.side, snap=snap, score=candidate.score)
    if ctx_extra.get("entryWaiver") == "trend_day_atm_call_waiver":
        ctx["trendDayAtmCallWaiver"] = dict(ctx_extra["trendDayAtmCallWaiver"])
        ctx["entryWaiver"] = "trend_day_atm_call_waiver"
    paper.entryContext = ctx
    state.openPaperTrades.append(paper)
    await asyncio.to_thread(trade_store.record_trade_opened, paper, ctx)
    record_instrument_entry(symbol, candidate.side, candidate.strike)
    if _rearm:
        from app.engines.put_higher_low_rearm import record_put_higher_low_rearm_entry

        record_put_higher_low_rearm_entry(
            symbol, candidate.strike, candidate.side, at=paper.openedAt,
        )
    if _steady_grant:
        from app.engines.call_steady_climb import record_call_steady_climb_entry

        record_call_steady_climb_entry(symbol, candidate.strike, candidate.side, at=paper.openedAt)
    if _dip_grant:
        from app.engines.dip_recovery_waiver import record_dip_recovery_entry

        record_dip_recovery_entry(symbol, candidate.strike, candidate.side, at=paper.openedAt)
    if bool(getattr(settings, "elite_trade_engine_enabled", False)):
        from app.engines.elite_trade_budget import record_elite_trade_entry

        pretrade = candidate.pretrade_meta or {}
        gate = pretrade.get("topMomentGate") or {}
        assessment = gate.get("eliteAssessment") or ctx_extra.get("eliteAssessment") or {}
        if assessment:
            record_elite_trade_entry(
                state,
                assessment,
                symbol=symbol,
                side=candidate.side.value,
                strike=float(candidate.strike),
                settings=settings,
            )
    from app.engines.directional_lock import record_trade_side

    record_trade_side(symbol, candidate.side, snap)
    from app.engines.loss_triggered_side_flip import (
        loss_triggered_opposite_flip_ready,
        mark_loss_triggered_flip_used,
    )

    flip_ok, _, _ = loss_triggered_opposite_flip_ready(
        symbol, candidate.side, snap, state, candidate=candidate,
    )
    if flip_ok:
        mark_loss_triggered_flip_used(symbol, candidate.side)
    # Full 18-dim ML features — 3-float stub broke online retrain.
    try:
        from app.engines.ml_engine import get_ml_engine

        of = snap.orderflow
        gk = snap.greeks
        br = snap.breadth
        session_label = (
            (snap.optimizedProfile.sessionLabel if snap.optimizedProfile else None)
            or "normal"
        )
        vel = 0.0
        if candidate.explosion_event is not None:
            vel = float(candidate.explosion_event.velocity_3s or 0)
        elif candidate.suggestion and candidate.suggestion.runnerSignal:
            vel = float(candidate.suggestion.runnerSignal.premiumVelocityPct or 0)
        ml_ctx = {
            "tqs": float(candidate.tqs or snap.tradeQualityScore or 50),
            "delta_velocity": float(getattr(of, "deltaVelocity", 0) or 0) if of else 0,
            "volume_accel": float(getattr(of, "volumeAcceleration", 0) or 0) if of else 0,
            "breakout_vel": float(getattr(of, "breakoutVelocity", 0) or 0) if of else 0,
            "tick_momentum": float(getattr(of, "tickMomentum", 0) or 0) if of else 0,
            "breadth_score": float(br.score if br else 50),
            "iv_expansion": float(getattr(gk, "ivExpansion", 1.0) or 1.0) if gk else 1.0,
            "iv_rank": float(getattr(gk, "ivRank", 50) or 50) if gk else 50,
            "pcr": float(snap.pcr or 1.0),
            "liquidity_score": max(
                (float(h.liquidityScore or 0) for h in (snap.heatmap or [])),
                default=50.0,
            ),
            "velocity_pct": vel,
            "regime": str(
                snap.regime.value if hasattr(snap.regime, "value") else snap.regime or "RANGE_BOUND"
            ),
            "session": session_label,
            "hour_ist": datetime.now(IST).hour + datetime.now(IST).minute / 60,
        }
        # extract_features reads signal.side / signal.confidence
        class _Sig:
            side = candidate.side
            confidence = float(candidate.confidence or candidate.score or 50)

        features = get_ml_engine().extract_features(_Sig(), ml_ctx)
    except Exception:
        features = [float(candidate.tqs or 0), float(candidate.confidence or 0), float(candidate.score or 0)] + [0.0] * 15
    get_ai_learning().record_trade_open(
        paper.id,
        features,
        candidate.strategy_type.value,
    )
    state.lastEntry = {
        "tradeId": paper.id,
        "symbol": symbol,
        "side": candidate.side.value,
        "strike": candidate.strike,
        "lots": lots,
        "mode": candidate.mode,
        "score": round(candidate.score, 2),
        "executionMode": ctx_extra["executionMode"],
        "brokerOrderId": ctx_extra.get("brokerOrderId"),
        "chartDirection": (
            (chart_meta.get("snapshotChart") or {}).get("direction")
            or chart_meta.get("indexChart", {}).get("direction")
        ),
        "execChartDirection": chart_meta.get("indexChart", {}).get("direction"),
        "chartAligned": (
            chart_meta.get("snapshotAligned")
            if chart_meta.get("snapshotAligned") is not None
            else chart_meta.get("alignedWithChart")
        ),
        "chartBypass": (
            "expiry explosion"
            if chart_meta.get("expiryExplosionBypass")
            else "premium-led"
            if chart_meta.get("premiumLedBypass")
            else "breadth-aligned"
            if chart_meta.get("chartBypassUsed")
            else None
        ),
        "at": datetime.now(IST).isoformat(),
    }
    logger.info(
        "BEST %s trade [%s]: %s %s %s signal=%.2f fill=%.2f ×%d lots (score %.1f)",
        candidate.mode, ctx_extra["executionMode"], symbol, candidate.side.value,
        candidate.strike, signal_premium, fill_premium, lots, candidate.score,
    )
    return True, "opened"


def get_state() -> AutoTraderState:
    global _auto_trader_state
    if _auto_trader_state is None:
        settings = get_settings()
        _auto_trader_state = AutoTraderState(
            paperTrading=settings.paper_trading,
            liveTradingEnabled=settings.enable_live_trading,
            autoTradingEnabled=settings.auto_trading_enabled,
            running=True,
            tradeMastermind=TradeMastermind(
                simpleProfitMode=settings.paper_simple_profit_mode,
                dualStrategyEnabled=settings.paper_dual_strategy_enabled,
                swingTradingEnabled=settings.swing_trading_enabled,
                simpleMaxLots=settings.simple_max_lots,
                simpleTargetLots=settings.simple_target_lots,
                simpleMinLots=settings.simple_min_lots,
                simpleMicroTargetPoints=settings.enhanced_micro_target_points,
                enhancedMode=True,
                adaptiveTargets=settings.adaptive_target_enabled,
            ),
        )
    _ensure_state_loaded()
    from app.engines.session_trade_integrity import prune_prior_session_closed_trades

    pruned = prune_prior_session_closed_trades(_auto_trader_state)
    if pruned:
        _auto_trader_state.dailyReport = _calibration.build_report(
            _auto_trader_state.closedPaperTrades
        )
    return _auto_trader_state


def entries_execution_active(state: Optional[AutoTraderState] = None) -> bool:
    """Whether the entry loop may place new trades (ignores manual stop by default)."""
    settings = get_settings()
    if not settings.auto_trading_enabled:
        return False
    if getattr(settings, "execution_stop_endpoint_pauses_entries", False):
        st = state if state is not None else _auto_trader_state
        return bool(st and st.running)
    return True


def stop_trading() -> None:
    settings = get_settings()
    if getattr(settings, "execution_stop_endpoint_pauses_entries", False):
        get_state().running = False


def resume_trading() -> None:
    get_state().running = True


def reset_session_calibration() -> None:
    """Clear side blocks and per-symbol loss streaks without wiping trade history."""
    _calibration.reset()
    reset_symbol_cooldowns()
    reset_preorder_rejection_suppressions()
    from app.engines.explosion_entry_guards import reset_post_win_afternoon_trap_latch

    reset_post_win_afternoon_trap_latch()
    reset_session_guards()
    reset_session_profit_gate()
    from app.engines.chop_live_guards import reset_chop_live_adoption_cache

    reset_chop_live_adoption_cache()
    from app.engines.lift_confirm_entry import reset_lift_confirm

    reset_lift_confirm()
    from app.engines.put_higher_low_rearm import reset_put_higher_low_rearm

    reset_put_higher_low_rearm()
    from app.engines.dip_recovery_waiver import reset_dip_recovery_waiver

    reset_dip_recovery_waiver()


def reset_session(*, preserve_open_trades: bool = True) -> None:
    """Reset calibration without converting active positions into synthetic exits."""
    global _auto_trader_state, _state_loaded
    current_state = get_state()
    preserved: list[PaperTrade] = []
    if preserve_open_trades:
        preserved = [
            trade for trade in current_state.openPaperTrades
            if trade.status == "OPEN"
        ]
        for trade in preserved:
            trade_store.record_trade_mark(trade)
        trade_store.record_session_reset(
            reason="manual_reset_preserved_open",
            open_trade_ids=[trade.id for trade in preserved],
        )
    else:
        closed_ids = trade_store.close_open_trades_on_reset()
        trade_store.record_session_reset(open_trade_ids=closed_ids)
    reset_session_calibration()
    settings = get_settings()
    _auto_trader_state = AutoTraderState(
        paperTrading=settings.paper_trading,
        liveTradingEnabled=settings.enable_live_trading,
        autoTradingEnabled=settings.auto_trading_enabled,
        running=True,
        tradeMastermind=TradeMastermind(
            simpleProfitMode=settings.paper_simple_profit_mode,
            dualStrategyEnabled=settings.paper_dual_strategy_enabled,
            swingTradingEnabled=settings.swing_trading_enabled,
            simpleMaxLots=settings.simple_max_lots,
            simpleTargetLots=settings.simple_target_lots,
            simpleMinLots=settings.simple_min_lots,
            simpleMicroTargetPoints=settings.enhanced_micro_target_points,
            enhancedMode=True,
            adaptiveTargets=settings.adaptive_target_enabled,
        ),
        openPaperTrades=preserved,
    )
    _state_loaded = True


def set_capital(amount: float) -> None:
    global _capital_inr
    snap = set_manual_capital_limit(amount)
    _capital_inr = snap.availableMarginInr


def get_risk_engine() -> RiskEngine:
    """Shared engine used by both HTTP controls and live entry checks."""
    return _risk_engine


def _remember_prior_exit_order(broker_ctx: dict[str, Any], order_id: Any) -> None:
    """Keep every SELL order id for this trade: a cancelled one may have part-filled."""
    oid = str(order_id or "")
    if not oid:
        return
    prior = [str(x) for x in (broker_ctx.get("brokerExitPriorOrderIds") or []) if x]
    if oid not in prior:
        prior.append(oid)
    broker_ctx["brokerExitPriorOrderIds"] = prior


async def _blended_exit_premium(
    client: Any,
    broker_ctx: dict[str, Any],
    final_order_id: str,
    final_average: float,
) -> float:
    """Exit premium to book: the final SELL average, blended with any earlier part-fills."""
    final = round(float(final_average), 2)
    prior = [str(x) for x in (broker_ctx.get("brokerExitPriorOrderIds") or []) if x]
    if not prior:
        return final
    from app.services.order_executor import exit_orders_blended_fill

    try:
        qty, avg = await exit_orders_blended_fill(client, prior + [final_order_id])
    except Exception as e:  # accounting read only: never block the close itself
        logger.error("Blended exit fill read failed (%s) — booking final SELL average", e)
        broker_ctx["brokerExitBlendError"] = str(e)[:200]
        return final
    if qty > 0 and avg > 0:
        broker_ctx["brokerExitBlended"] = {
            "orderIds": prior + [final_order_id],
            "filledQty": qty,
            "averagePrice": round(avg, 2),
            "finalOrderAverage": final,
        }
        return round(avg, 2)
    return final


async def _resolve_pending_live_entry(
    state: AutoTraderState,
    trade: PaperTrade,
    broker_ctx: dict[str, Any],
    client: UpstoxClient,
    settings: Any,
) -> bool:
    """Live entry whose fill is not recorded yet: True once exits may run on it.

    A buy still unconfirmed after the settle's cancel is tracked (#1058), but no sell
    may go out until the broker says how much was bought:
      filled       → record the price and the quantity actually bought (partial fills
                     shrink brokerQuantity / lots, so the exit never oversells)
      never_filled → cancelled/rejected with nothing bought: drop the trade, no sell
      wait         → still open or unreadable: block exits, retry the cancel
    """
    order_id = str(broker_ctx["brokerOrderId"])
    try:
        entry_fill = await live_order_fill(client, order_id)
    except UpstoxError as e:
        logger.warning("Entry fill check failed for %s order %s: %s", trade.id, order_id, e)
        entry_fill = {}
    resolution = pending_entry_resolution(entry_fill)
    if resolution == "wait":
        now_s = _time.time()
        since = float(broker_ctx.get("brokerEntryUnresolvedSince") or now_s)
        broker_ctx["brokerEntryUnresolvedSince"] = since
        trade.entryContext = broker_ctx
        adopt_after = float(getattr(settings, "live_entry_unresolved_adopt_seconds", 20.0) or 0)
        if adopt_after > 0 and now_s - since >= adopt_after and broker_ctx.get("instrumentKey"):
            from app.services.order_executor import broker_long_position

            try:
                held, avg = await broker_long_position(client, str(broker_ctx["instrumentKey"]))
            except UpstoxError as e:
                logger.warning("Positions check for unconfirmed entry %s failed: %s", trade.id, e)
                held, avg = 0, 0.0
            ordered = int(broker_ctx.get("brokerQuantity") or 0) or held
            if 0 < held < ordered:
                # Part of the BUY may still be working: cancel the rest before adopting,
                # or a later fill would land after the bot exits the first part.
                cancel_error = ""
                try:
                    await client.cancel_order(order_id)
                except Exception as e:  # already complete / gone: positions decide
                    cancel_error = str(e)[:200]
                    logger.warning("Cancel of unresolved entry %s failed: %s", order_id, e)
                broker_ctx["brokerEntryAdoptCancel"] = {
                    "orderId": order_id,
                    "heldBeforeCancel": held,
                    "error": cancel_error,
                }
                try:
                    held, avg = await broker_long_position(
                        client, str(broker_ctx["instrumentKey"]),
                    )
                except UpstoxError as e:
                    logger.warning(
                        "Positions re-check after cancel for %s failed: %s", trade.id, e,
                    )
                    held, avg = 0, 0.0  # unknown: keep waiting, exits stay blocked
            if held > 0:
                orig_status = str(entry_fill.get("status") or "")
                entry_fill = {
                    "status": "complete",
                    "averagePrice": avg if avg > 0 else float(trade.entryPremium or 0),
                    "filledQuantity": float(min(held, ordered)),
                }
                resolution = "filled"
                broker_ctx["brokerEntryAdoptedFromPositions"] = {
                    "orderStatus": orig_status,
                    "heldQty": held,
                    "brokerAvg": avg,
                    "unresolvedSeconds": round(now_s - since),
                }
                logger.error(
                    "LIVE ENTRY %s order %s unresolved %.0fs — Upstox holds %d; adopting so "
                    "stops run", trade.id, order_id, now_s - since, held,
                )

    if resolution == "filled":
        bought = round(float(entry_fill["averagePrice"]), 2)
        filled_qty = int(float(entry_fill.get("filledQuantity") or 0))
        trade.entryPremium = bought
        broker_ctx["brokerEntryFillPremium"] = bought
        broker_ctx.pop("brokerEntryFillPending", None)
        if filled_qty > 0:
            ordered_qty = int(broker_ctx.get("brokerQuantity") or 0)
            if ordered_qty and filled_qty < ordered_qty:
                lot_size = int(broker_ctx.get("lotSize") or lot_multiplier(trade.symbol)) or 1
                trade.lots = max(1, filled_qty // lot_size)
                broker_ctx["brokerPartialFill"] = True
                logger.error(
                    "LIVE ENTRY %s order %s partially filled %d of %d — exit sells %d",
                    trade.id, order_id, filled_qty, ordered_qty, filled_qty,
                )
            broker_ctx["brokerQuantity"] = filled_qty
        slip = dict(broker_ctx.get("slippage") or {})
        slip["fillPremium"] = bought
        broker_ctx["slippage"] = slip
        trade.entryContext = broker_ctx
        trade_store.record_trade_mark(trade)
        return True

    if resolution == "never_filled":
        logger.error(
            "LIVE ENTRY %s order %s %s with nothing bought — dropping the trade, no sell",
            trade.id, order_id, entry_fill.get("status"),
        )
        broker_ctx.pop("brokerEntryFillPending", None)
        broker_ctx["brokerEntryNeverFilled"] = True
        broker_ctx["brokerEntryFinalStatus"] = entry_fill.get("status")
        trade.entryContext = broker_ctx
        trade.status = "CLOSED"
        trade.exitReason = "live_entry_never_filled"
        trade.pnlInr = 0.0
        trade.pnlPoints = 0.0
        trade.currentPremium = trade.entryPremium
        trade.closedAt = datetime.now(IST)
        trade.sessionDate = trade.closedAt.strftime("%Y-%m-%d")
        state.openPaperTrades = [t for t in state.openPaperTrades if t.id != trade.id]
        await asyncio.to_thread(trade_store.record_trade_closed, trade, broker_ctx)
        return False

    # wait: still open at the broker (or unreadable). No sell until it resolves.
    note_exit_eval_gap(trade, "entry_fill_unconfirmed", settings)
    now = _time.time()
    retry_s = float(getattr(settings, "live_entry_pending_cancel_retry_seconds", 15.0) or 0.0)
    last = float(broker_ctx.get("brokerEntryCancelRetryAt") or 0.0)
    if retry_s > 0 and now - last >= retry_s and str(entry_fill.get("status") or ""):
        broker_ctx["brokerEntryCancelRetryAt"] = now
        trade.entryContext = broker_ctx
        try:
            await client.cancel_order(order_id)
        except UpstoxError as e:
            logger.warning("Re-cancel of pending entry %s failed: %s", order_id, e)
    return False


async def _process_open_trades(
    state: AutoTraderState,
    snapshots: dict[str, SymbolSnapshot],
    client: Optional[UpstoxClient],
) -> list[dict[str, Any]]:
    """Evaluate exits on open trades — safe for tick-fast path."""
    settings = get_settings()
    skipped: list[dict[str, Any]] = []

    from app.engines.moment_stage_trail import sync_cycle_moment_peaks
    from app.engines.session_close_guard import session_close_stale_premium

    sync_cycle_moment_peaks(state.openPaperTrades, settings=settings)

    for trade in list(state.openPaperTrades):
        if trade.status != "OPEN":
            continue
        lot_mult = lot_multiplier(trade.symbol)
        snap = snapshots.get(trade.symbol)
        # Session close: a leg with no fresh quote is still flattened (MARKET sell live),
        # booked at the last good mark — never skipped past the close while data is down.
        stale_close: Optional[float] = None
        stale_reason = ""
        if not snap or not snap.dataAvailable:
            note_exit_eval_gap(trade, "no_snapshot", settings)
            stale_close = session_close_stale_premium(trade, settings)
            if stale_close is None:
                continue
            stale_reason, snap = "no_snapshot", None

        broker_ctx = dict(trade.entryContext or {})
        is_live_book = settings.enable_live_trading and settings.auto_trading_enabled
        if (
            is_live_book
            and client is not None
            and broker_ctx.get("brokerOrderId")
            and not broker_ctx.get("brokerEntryFillPremium")
            and not broker_ctx.get("brokerSimulated")
        ):
            proceed = await _resolve_pending_live_entry(state, trade, broker_ctx, client, settings)
            if not proceed:
                continue
            broker_ctx = dict(trade.entryContext or {})
        raw_ltp = (
            resolve_trade_premium(snap, trade.strike, trade.side, broker_ctx.get("instrumentKey"))
            if snap is not None
            else None
        )
        if raw_ltp is None and broker_ctx.get("instrumentKey"):
            # Contract left the heatmap window and its 1s tick is older than 1s:
            # a slightly older real tick still lets the planned stop fire.
            raw_ltp = get_ltp(
                str(broker_ctx["instrumentKey"]),
                max_age_seconds=float(
                    getattr(settings, "open_trade_exit_fallback_ltp_max_age_seconds", 15.0)
                ),
            )
        if raw_ltp is None and stale_close is None:
            note_exit_eval_gap(trade, "no_premium", settings)
            stale_close = session_close_stale_premium(trade, settings)
            if stale_close is None:
                continue
            stale_reason = "no_premium"

        if raw_ltp is not None and snap is not None:
            current = _mark_open_trade_ltp(
                trade,
                raw_ltp,
                snap=snap,
                instrument_key=broker_ctx.get("instrumentKey"),
            )
        elif raw_ltp is not None:
            current = float(raw_ltp)  # real ≤15 s tick while the snapshot is missing
        else:
            current = None
        if current is None and stale_close is None:
            note_exit_eval_gap(trade, "mark_rejected", settings)
            stale_close = session_close_stale_premium(trade, settings)
            if stale_close is None:
                continue
            stale_reason = "mark_rejected"
        if current is None:
            current = stale_close
        if stale_reason:
            logger.error(
                "SESSION_CLOSE_STALE_FLATTEN %s %s %s %s reason=%s mark=%.2f — flattening without a fresh quote",
                trade.id, trade.symbol, getattr(trade.side, "value", trade.side), trade.strike,
                stale_reason, float(current),
            )
            ctx_stale = dict(trade.entryContext or {})
            ctx_stale["sessionCloseStaleQuote"] = {
                "reason": stale_reason,
                "markPremium": round(float(current), 2),
                "freshTick": raw_ltp is not None,
                "at": datetime.now(IST).isoformat(),
            }
            trade.entryContext = ctx_stale

        trade.currentPremium = current
        clear_exit_eval_gap(trade)
        broker_ctx = dict(trade.entryContext or {})
        eval_premium = exit_premium_for_trade(trade, current)
        if should_simulate_slippage(trade):
            mtm_pts, mtm_inr = mark_to_market(
                trade.entryPremium, eval_premium, trade.lots, lot_mult,
            )
            trade.pnlPoints = mtm_pts
            trade.pnlInr = mtm_inr
            trade.bestPnlPoints = max(trade.bestPnlPoints, mtm_pts)
        else:
            trade.pnlPoints = current - trade.entryPremium
            trade.pnlInr = trade.pnlPoints * trade.lots * lot_mult
            trade.bestPnlPoints = max(trade.bestPnlPoints, trade.pnlPoints)
            eval_premium = current

        profile = (snap.optimizedProfile if snap is not None else None) or get_session_targets()
        is_explosion = trade.strategyType == StrategyType.EXPLOSIVE
        is_swing = trade.strategyType == StrategyType.SWING
        plan_dict = (trade.entryContext or {}).get("exitPlan")
        use_adaptive = settings.adaptive_exits_enabled and (
            plan_dict or trade.strategyType == StrategyType.EXPLOSIVE
        )

        live_vel = _trade_premium_velocity_points(snap, trade) if snap is not None else 0.0
        if trade.entryContext is None:
            trade.entryContext = {}
        if snap is not None:
            try:
                trade.entryContext["liveVelocity3s"] = round(float(live_vel or 0.0), 3)
                trade.entryContext["liveVelocity3sPct"] = round(
                    float(_trade_premium_velocity(snap, trade) or 0.0), 3
                )
            except (TypeError, ValueError):
                trade.entryContext["liveVelocity3s"] = 0.0
            refresh_open_trade_chart_plan(trade, snap)
            update_live_chart_trail(trade, snap)
        plan_dict = (trade.entryContext or {}).get("exitPlan") or plan_dict
        exit_reason, pnl = None, 0.0
        if is_live_book and client is not None and broker_ctx.get("brokerExitOrderId"):
            try:
                pending_fill = await live_order_fill(
                    client, str(broker_ctx["brokerExitOrderId"]),
                )
            except UpstoxError as e:
                # One unreadable order book must not abort the exit pass for every trade.
                note_exit_order_pending(broker_ctx, trade, settings)
                trade.entryContext = broker_ctx
                skipped.append({
                    "symbol": trade.symbol,
                    "reason": "exit_pending",
                    "message": f"exit fill check failed: {e}",
                    "tradeId": trade.id,
                })
                continue
            if live_order_fill_rejected(pending_fill):
                _remember_prior_exit_order(broker_ctx, broker_ctx.get("brokerExitOrderId"))
                broker_ctx.pop("brokerExitOrderId", None)
                broker_ctx.pop("brokerExitReason", None)
                broker_ctx.pop("exitOrderPendingSince", None)
                broker_ctx["exitVerifyHeld"] = True
                trade.entryContext = broker_ctx
                trade.exitReason = None
            elif live_order_fill_complete(pending_fill):
                eval_premium = await _blended_exit_premium(
                    client, broker_ctx, str(broker_ctx["brokerExitOrderId"]),
                    float(pending_fill["averagePrice"]),
                )
                _pts, pnl = mark_to_market(
                    trade.entryPremium, eval_premium, trade.lots, lot_mult,
                )
                exit_reason = str(
                    broker_ctx.get("brokerExitReason") or trade.exitReason or "live_broker_fill"
                )
                trade.currentPremium = eval_premium
                broker_ctx["brokerExitFillPremium"] = eval_premium
                trade.entryContext = broker_ctx
            else:
                age = note_exit_order_pending(broker_ctx, trade, settings)
                resend_after = float(
                    getattr(settings, "live_exit_pending_resend_seconds", 30.0) or 0
                )
                if resend_after > 0 and age >= resend_after:
                    stuck_id = str(broker_ctx.get("brokerExitOrderId") or "")
                    try:
                        await client.cancel_order(stuck_id)
                    except Exception as e:  # already filled / gone: the held-qty check decides
                        logger.warning("Cancel of stuck exit %s failed: %s", stuck_id, e)
                    logger.error(
                        "EXIT_ORDER_RESEND trade=%s %s %s order=%s status=%r unfilled %.0fs — "
                        "cancelled; next exit sells only what Upstox still holds",
                        trade.id, trade.symbol, trade.strike, stuck_id,
                        pending_fill.get("status"), age,
                    )
                    _remember_prior_exit_order(broker_ctx, stuck_id)
                    broker_ctx.pop("brokerExitOrderId", None)
                    broker_ctx.pop("exitOrderPendingSince", None)
                    broker_ctx["exitVerifyHeld"] = True
                    broker_ctx["exitResendCount"] = int(broker_ctx.get("exitResendCount") or 0) + 1
                    trade.exitReason = None
                trade.entryContext = broker_ctx
                continue
        from app.engines.session_close_guard import live_session_close_force_exit

        if not exit_reason:
            session_close = live_session_close_force_exit(trade, eval_premium, lot_mult)
            if session_close:
                exit_reason, pnl = session_close

        if not exit_reason and settings.edge_engine_enabled:
            edge_exit, edge_pnl = check_edge_realtime_exit(
                trade, eval_premium, snap,
                current_velocity_3s=live_vel,
                lot_multiplier=lot_mult,
            )
            if edge_exit:
                exit_reason, pnl = edge_exit, edge_pnl

        if not exit_reason and is_swing and settings.swing_trading_enabled:
            if trade.entryContext is None:
                trade.entryContext = {}
            pct = ((eval_premium - trade.entryPremium) / trade.entryPremium * 100) if trade.entryPremium else 0
            trade.entryContext["bestPnlPct"] = max(trade.entryContext.get("bestPnlPct", 0), pct)
            if use_adaptive:
                exit_reason, pnl = evaluate_adaptive_swing_exit(
                    trade, eval_premium, AdaptiveExitPlan.from_dict(plan_dict), lot_mult,
                )
            else:
                exit_reason, pnl = evaluate_swing_exit(trade, eval_premium, lot_mult)
        elif not exit_reason and is_explosion and settings.explosion_capture_mode:
            tier = (trade.entryContext or {}).get("explosionTier") or (
                "ELITE" if (trade.bestPnlPoints or 0) >= 10 else "EXPLODING"
            )
            if use_adaptive:
                plan_dict = _exit_plan_for_trade(trade, snap, news=None)
                exit_reason, pnl = evaluate_adaptive_explosion_exit(
                    trade,
                    eval_premium,
                    AdaptiveExitPlan.from_dict(plan_dict),
                    tier,
                    lot_mult,
                    current_velocity_3s=live_vel,
                )
            else:
                from app.engines.morning_premium_capture import afternoon_capture_exit_params

                exit_params = None
                if (trade.entryContext or {}).get("afternoonCapture"):
                    exit_params = afternoon_capture_exit_params(tier)
                exit_reason, pnl = evaluate_explosion_exit(
                    trade,
                    eval_premium,
                    tier,
                    lot_mult,
                    params=exit_params,
                    live_velocity_3s=live_vel,
                )
        elif not exit_reason and (trade.entryContext or {}).get("selectionMode") == "worst_day_itm_fade":
            exit_reason, pnl = evaluate_worst_day_itm_fade_exit(
                trade, eval_premium, lot_mult, snap=snap,
            )
        elif not exit_reason and (trade.entryContext or {}).get("selectionMode") in (
            "quick_sideways", "slow_bounce",
        ):
            from app.engines.chart_exit_levels import should_promote_quick_to_trailing

            best_pts = max(trade.bestPnlPoints, eval_premium - trade.entryPremium)
            if should_promote_quick_to_trailing(
                trade, snap, best_pts=best_pts, live_velocity=live_vel,
            ) and plan_dict:
                exit_reason, pnl = evaluate_adaptive_scalp_exit(
                    trade,
                    eval_premium,
                    AdaptiveExitPlan.from_dict(plan_dict),
                    profile,
                    lot_mult,
                )
            else:
                exit_reason, pnl = evaluate_quick_sideways_exit(
                    trade, eval_premium, lot_mult, snap=snap,
                )
        elif not exit_reason and use_adaptive:
            exit_reason, pnl = evaluate_adaptive_scalp_exit(
                trade, eval_premium, AdaptiveExitPlan.from_dict(plan_dict), profile, lot_mult,
            )
        elif not exit_reason:
            exit_reason, pnl = evaluate_exit(trade, eval_premium, profile, lot_mult)

        if not broker_ctx.get("brokerExitOrderId"):
            # Wide trail (post-open explosion trades): hold profit-taking exits until the
            # trade gives back 25% from a +30% peak. Stops and other risk exits pass through.
            # Skipped once a broker exit order exists — that sell is already at the broker.
            from app.engines.wide_trail_exit import apply_wide_trail_exit

            exit_reason, pnl = apply_wide_trail_exit(
                trade,
                market_ltp=current,
                eval_premium=eval_premium,
                exit_reason=exit_reason,
                pnl=pnl,
                lot_mult=lot_mult,
                settings=settings,
            )
            # broker_ctx was copied before the wide trail stamped its read; carry it over so
            # the closed-trade journal shows the giveback levels.
            wide_meta = (trade.entryContext or {}).get("wideTrail")
            if isinstance(wide_meta, dict):
                broker_ctx["wideTrail"] = wide_meta

        if not exit_reason:
            try:
                await _checkpoint_open_trade_if_due(trade, settings)
            except Exception as exc:
                logger.warning("Open-trade mark checkpoint failed for %s: %s", trade.id, exc)
            continue

        from app.engines.session_trade_integrity import is_phantom_session_trade

        if is_phantom_session_trade(trade):
            logger.warning(
                "Dropped phantom trade exit: %s %s strike=%s id=%s",
                trade.symbol,
                trade.side,
                trade.strike,
                trade.id,
            )
            state.openPaperTrades = [t for t in state.openPaperTrades if t.id != trade.id]
            continue

        exit_claim = _try_claim_exit(trade.id)
        if exit_claim is None:
            continue
        # The tick-fast exit pass and the main pass both walk open trades. A pass that read
        # this trade as OPEN before an await can claim it after the other pass has already
        # closed it and released its claim — re-check under the claim so it is never sold
        # twice (Mumbai diagnostic report, Dec 27).
        if trade.status != "OPEN" or not any(
            t is trade or t.id == trade.id for t in state.openPaperTrades
        ):
            _release_exit_claim(trade.id, exit_claim)
            continue

        is_live = settings.enable_live_trading and settings.auto_trading_enabled
        use_parity = _uses_paper_live_parity(settings)
        needs_broker_exit = (is_live or use_parity) and broker_ctx.get("instrumentKey")

        if needs_broker_exit and not broker_ctx.get("brokerExitOrderId"):
            try:
                trade.exitReason = exit_reason
                send_live = False
                if is_live:
                    from app.services.order_executor import broker_long_quantity, trade_bought_live

                    if trade_bought_live(trade) and not broker_ctx.get("exitVerifyHeld"):
                        send_live = True
                    else:
                        # Live mode, but no live BUY on record (opened in paper, or the buy
                        # was never confirmed). Sell only what Upstox actually holds; if it
                        # holds nothing, close on paper — never sell a position we don't own.
                        held = await broker_long_quantity(
                            client, str(broker_ctx.get("instrumentKey") or ""),
                        )
                        lot_size = int(broker_ctx.get("lotSize") or lot_mult)
                        expected = int(broker_ctx.get("brokerQuantity") or trade.lots * lot_size)
                        broker_ctx["exitBrokerCheck"] = {
                            "reason": (
                                "exit_resend_after_stuck_order"
                                if broker_ctx.get("exitVerifyHeld")
                                else "no_live_buy_record"
                            ),
                            "brokerHeldQty": held,
                            "expectedQty": expected,
                        }
                        if held > 0:
                            broker_ctx["brokerQuantity"] = min(held, expected)
                            send_live = True
                        else:
                            logger.warning(
                                "Exit %s %s %s: no live buy on record and broker holds none — "
                                "closing on paper, no SELL sent",
                                trade.symbol, trade.side, trade.strike,
                            )
                        trade.entryContext = broker_ctx
                if send_live:
                    existing_exit_id = await find_existing_exit_order(client, trade)
                    exit_result = (
                        {"order_id": existing_exit_id, "reconciled": True}
                        if existing_exit_id
                        else await place_exit_order(client, trade)
                    )
                    sell_fill = await live_order_fill(
                        client, str(exit_result.get("order_id") or ""),
                    )
                    broker_ctx["brokerExitReason"] = exit_reason
                    broker_ctx["brokerExitMarkPremium"] = round(float(eval_premium), 2)
                    if live_order_fill_complete(sell_fill):
                        eval_premium = await _blended_exit_premium(
                            client, broker_ctx, str(exit_result.get("order_id") or ""),
                            float(sell_fill["averagePrice"]),
                        )
                        _pts, pnl = mark_to_market(
                            trade.entryPremium, eval_premium, trade.lots, lot_mult,
                        )
                        trade.currentPremium = eval_premium
                        broker_ctx["brokerExitFillPremium"] = eval_premium
                    else:
                        broker_ctx["brokerExitOrderId"] = exit_result.get("order_id")
                        broker_ctx["brokerExitSimulated"] = False
                        trade.entryContext = broker_ctx
                        trade.exitReason = exit_reason
                        trade_store.record_trade_mark(trade)
                        state.liveOrdersPlaced += 1
                        _release_exit_claim(trade.id, exit_claim)
                        continue
                else:
                    exit_result = await simulate_exit_order(client, trade, current)
                    sim_fill = exit_result.get("fill_premium", eval_premium)
                    gross_pts, gross_inr = mark_to_market(
                        trade.entryPremium, sim_fill, trade.lots, lot_mult,
                    )
                    pnl = finalize_closed_pnl_inr(
                        gross_inr,
                        entry_premium=trade.entryPremium,
                        exit_premium=sim_fill,
                        lots=trade.lots,
                        lot_mult=lot_mult,
                    )
                    eval_premium = sim_fill
                broker_ctx["brokerExitOrderId"] = exit_result.get("order_id")
                broker_ctx["brokerExitSimulated"] = not send_live
                trade.entryContext = broker_ctx
                # Persist the broker acknowledgement while the trade is still OPEN.
                # A crash after this checkpoint restores the exit id and cannot sell twice.
                trade_store.record_trade_mark(trade)
                if send_live:
                    state.liveOrdersPlaced += 1
            except UpstoxError as e:
                _release_exit_claim(trade.id, exit_claim)
                logger.error(
                    "Exit failed for %s (%s): %s — will retry",
                    trade.id, _execution_mode(settings), e,
                )
                skipped.append({
                    "symbol": trade.symbol,
                    "reason": "exit_pending",
                    "message": str(e),
                    "tradeId": trade.id,
                })
                continue
            except Exception:
                _release_exit_claim(trade.id, exit_claim)
                raise
        elif should_simulate_slippage(trade) and not broker_ctx.get("brokerExitFillPremium"):
            pnl = finalize_closed_pnl_inr(
                pnl,
                entry_premium=trade.entryPremium,
                exit_premium=eval_premium,
                lots=trade.lots,
                lot_mult=lot_mult,
            )

        trade.status = "CLOSED"
        trade.exitReason = exit_reason
        trade.pnlInr = pnl
        trade.pnlPoints = pnl / (trade.lots * lot_mult) if trade.lots else 0
        trade.closedAt = datetime.now(IST)
        trade.sessionDate = datetime.now(IST).strftime("%Y-%m-%d")
        # The CLOSED mutation is synchronous: later cycles now skip this trade while
        # persistence completes, so the in-flight claim can be cleaned immediately.
        _release_exit_claim(trade.id, exit_claim)
        from app.engines.session_brakes_restore import (
            explosion_stop_cooldown_for_close,
            record_close_brakes,
        )

        stop_record, cooldown = explosion_stop_cooldown_for_close(
            trade, exit_reason or "", pnl, settings
        )
        if stop_record:
            record_explosion_stop(trade.symbol, cooldown_seconds=cooldown)
        from app.engines.entry_context import merge_close_context

        peak_profit_points = max(0.0, float(trade.maxLtp or 0) - float(trade.entryPremium or 0))
        capture_efficiency = (
            max(0.0, float(trade.pnlPoints or 0)) / peak_profit_points * 100.0
            if peak_profit_points > 0
            else 0.0
        )

        ctx = merge_close_context(broker_ctx, snap, {
            "exitReason": exit_reason,
            "instrumentKey": broker_ctx.get("instrumentKey"),
            "brokerOrderId": broker_ctx.get("brokerOrderId"),
            "brokerExitOrderId": broker_ctx.get("brokerExitOrderId"),
            "executionMode": broker_ctx.get("executionMode", _execution_mode(settings)),
            "exitPlan": broker_ctx.get("exitPlan"),
            "explosionTier": broker_ctx.get("explosionTier"),
            "selectionMode": broker_ctx.get("selectionMode"),
            "selectionScore": broker_ctx.get("selectionScore"),
            "bestPnlPoints": trade.bestPnlPoints,
            "maxLtp": trade.maxLtp,
            "maxLtpAt": trade.maxLtpAt.isoformat() if trade.maxLtpAt else None,
            "peakCaptureEfficiencyPct": round(min(100.0, capture_efficiency), 1),
            "pnlPoints": trade.pnlPoints,
            "pnlInr": trade.pnlInr,
        })
        trade.entryContext = ctx
        closed_ftv = bool(
            trade.strategyType == StrategyType.EXPLOSIVE
            and (
                ctx.get("ictArmedBaseLaunch")
                or ctx.get("armedBaseCapture")
                or ctx.get("ictFlatThenVertical")
                or ctx.get("ictFirstLift")
                or ctx.get("firstLiftCapture")
            )
        )
        if closed_ftv:
            from app.engines.explosion_detector import consume_armed_base_anchor

            consume_armed_base_anchor(
                trade.symbol,
                trade.strike,
                trade.side,
                closed_at=trade.closedAt,
            )
        state.closedPaperTrades.append(trade)
        _calibration.record_trade(trade)
        # Same recorder the startup replay uses (session_brakes_restore) — keeps parity.
        record_close_brakes(trade, pnl, exit_reason or "")
        from app.engines.snapshot_lag_analyzer import build_trade_close_report
        from app.services import trade_store as ts

        report = build_trade_close_report(trade, snapshots, state)
        report["sessionDate"] = trade.sessionDate or datetime.now(IST).strftime("%Y-%m-%d")
        await asyncio.to_thread(trade_store.record_trade_closed, trade, ctx)
        await asyncio.to_thread(ts.record_trade_report, report)
        from app.engines.post_exit_ltp_monitor import register_post_exit_watch

        register_post_exit_watch(trade, exit_premium=eval_premium)
        get_ai_learning().record_trade_close(trade)
        state.lastExit = {
            "tradeId": trade.id,
            "symbol": trade.symbol,
            "side": trade.side.value if hasattr(trade.side, "value") else str(trade.side),
            "reason": exit_reason,
            "pnlInr": round(pnl, 2),
            "executionMode": ctx.get("executionMode"),
            "brokerExitOrderId": broker_ctx.get("brokerExitOrderId"),
            "at": datetime.now(IST).isoformat(),
        }
        logger.info("Trade closed: %s reason=%s pnl=%.2f", trade.id, exit_reason, pnl)

    state.openPaperTrades = [t for t in state.openPaperTrades if t.status == "OPEN"]
    return skipped


def entry_vwap_read(symbol: str, candidate: Any) -> dict[str, Any]:
    """Option VWAP read at entry (log only; never changes the order)."""
    try:
        from app.engines.vwap_wave_shadow import vwap_read

        read = vwap_read(
            symbol, getattr(candidate, "side", ""), getattr(candidate, "strike", 0),
            getattr(candidate, "premium", None),
        )
    except Exception:
        return {}
    return {"entryVwapRead": read} if read else {}


def entry_chart_confidence_frozen(chart_confidence: float) -> dict[str, Any]:
    """Chart confidence as it was when the order went in — never rewritten afterwards.

    ``entryChartConfidence`` is overwritten by the 30 s live chart refresh while the trade
    is open, so on a closed trade it holds the value from just before the exit. Studies
    of entry quality must read this field instead.
    """
    return {
        "entryChartConfidenceAtEntry": round(float(chart_confidence or 0), 1),
        "entryChartConfidenceAtEntryAt": datetime.now(IST).isoformat(),
    }


def entry_chart_confidence_floor_blocks(
    chart_confidence: float, now: datetime, settings: Any,
) -> tuple[bool, str]:
    """Block entries whose chart confidence is under the floor (same rule for CE and PE)."""
    if not bool(getattr(settings, "entry_min_chart_confidence_enabled", True)):
        return False, ""
    floor = float(getattr(settings, "entry_min_chart_confidence", 75.0) or 0)
    if floor <= 0:
        return False, ""
    start = str(getattr(settings, "entry_min_chart_confidence_from_hm", "09:45") or "09:45")
    if now.astimezone(IST).strftime("%H:%M") < start:
        return False, ""
    conf = float(chart_confidence or 0)
    if conf <= 0 or conf >= floor:
        return False, ""
    return True, f"chart_confidence_below_entry_min ({conf:.1f} < {floor:.0f})"


def entry_chart_confidence_lots(
    lots: int, chart_confidence: float, now: datetime, settings: Any,
) -> int:
    """Halve lots (min 1) when chart confidence is above the floor but under the full-size line."""
    if lots <= 1 or not bool(getattr(settings, "entry_half_size_chart_confidence_enabled", True)):
        return lots
    start = str(getattr(settings, "entry_min_chart_confidence_from_hm", "09:45") or "09:45")
    if now.astimezone(IST).strftime("%H:%M") < start:
        return lots
    conf = float(chart_confidence or 0)
    full_at = float(getattr(settings, "entry_half_size_chart_confidence_below", 90.0) or 0)
    if conf <= 0 or conf >= full_at:
        return lots
    return max(1, int(lots) // 2)


async def run_session_close_backstop(
    snapshots: dict[str, SymbolSnapshot],
    client: Optional[UpstoxClient] = None,
) -> int:
    """Exit pass for legs still OPEN past session close + grace. Returns legs closed.

    Called from the always-on background loop, independent of the tick-fast / entry-scan
    cycles (which stop while the market-data cache is not ready). Only runs the open-trade
    exit loop — no entries, no gate/state rebuild; legs without a fresh quote take the
    session-close stale-quote flatten inside that loop.
    """
    from app.engines.session_close_guard import session_close_backstop_due

    state = get_state()
    settings = get_settings()
    if not session_close_backstop_due(list(state.openPaperTrades), settings):
        return 0
    before = sum(1 for t in state.openPaperTrades if t.status == "OPEN")
    logger.error(
        "SESSION_CLOSE_BACKSTOP %d leg(s) still OPEN past the session close — running exit pass",
        before,
    )
    await _process_open_trades(state, snapshots or {}, client)
    after = sum(1 for t in state.openPaperTrades if t.status == "OPEN")
    return max(0, before - after)


async def process_exits_only(
    snapshots: dict[str, SymbolSnapshot],
    client: Optional[UpstoxClient] = None,
) -> AutoTraderState:
    """Tick-fast path — WS LTP overlay + exit evaluation only."""
    state = get_state()
    settings = get_settings()
    state.calibrationBlocks = _calibration.get_blocks()
    state.autoTradingEnabled = settings.auto_trading_enabled
    state.liveTradingEnabled = settings.enable_live_trading
    state.paperTrading = settings.paper_trading

    exit_skipped = await _process_open_trades(state, snapshots, client)
    profit_gate = update_daily_profit_gate(state, snapshots)
    cap_snap = get_capital_snapshot()
    state.capitalAllocation = {
        **cap_snap.to_dict(),
        **get_lot_sizes_meta(),
        **capital_book_summary(state),
    }
    state.dailyProfitGate = profit_gate.to_dict()
    state.chopGuards = chop_guard_summary(state, snapshots)
    state.skipped = exit_skipped
    state.dailyReport = _calibration.build_report(state.closedPaperTrades)
    _risk_engine.update_daily_pnl(compute_session_pnl(state))
    from app.engines.post_exit_ltp_monitor import post_exit_monitor_hud, tick_post_exit_monitors

    tick_post_exit_monitors(snapshots)
    state.postExitMonitors = post_exit_monitor_hud()
    return state


_index_extremes_sync_task: Optional["asyncio.Task[Any]"] = None


def _schedule_index_extremes_candle_sync(client: Optional[UpstoxClient]) -> None:
    """Background: refill today's index high/low (and which came first) from 1m candles.

    Keeps the index-already-turned waivers working after a restart. Never blocks the cycle;
    the helper itself only calls Upstox right after start and every few minutes.
    """
    global _index_extremes_sync_task
    if client is None:
        return
    if _index_extremes_sync_task is not None and not _index_extremes_sync_task.done():
        return
    try:
        from app.engines.index_tick_helpers import sync_index_session_extremes_from_candles

        async def _run() -> None:
            try:
                await asyncio.wait_for(sync_index_session_extremes_from_candles(client), timeout=20.0)
            except Exception as exc:  # never disturb the live loop
                logger.debug("index extremes candle sync skipped: %s", exc)

        _index_extremes_sync_task = asyncio.create_task(_run())
    except Exception as exc:
        logger.debug("index extremes candle sync not scheduled: %s", exc)


def _early_window_shadow_scan(
    snapshots: dict[str, SymbolSnapshot],
    state: AutoTraderState,
    trading_limits: Any,
    *,
    entries_would_be_allowed: bool,
) -> None:
    """Shadow only: what the selector would buy before the first-order clock. Never orders."""
    try:
        from app.engines.early_window_shadow import scan_live
        from app.services.radar_learning import record_early_window_shadow

        now = datetime.now(IST)
        rows = scan_live(
            now,
            snapshots,
            state,
            trading_limits,
            entries_would_be_allowed=entries_would_be_allowed,
        )
        record_early_window_shadow(now.strftime("%Y-%m-%d"), rows, now)
    except Exception as exc:  # shadow research must never disturb the live loop
        logger.debug("early-window shadow scan skipped: %s", exc)


async def _chase_shadow_scan(
    client: Any,
    snapshots: dict[str, SymbolSnapshot],
    state: AutoTraderState,
    trading_limits: Any,
    excluded_keys: set[str],
) -> None:
    """Shadow only: chase-gate counterfactual pick, followed on the tape. Never orders."""
    try:
        from app.engines.chase_shadow import scan_live

        await scan_live(
            client, snapshots, state, trading_limits, excluded_keys=set(excluded_keys),
        )
    except Exception as exc:  # shadow research must never disturb the live loop
        logger.debug("chase shadow scan skipped: %s", exc)


async def _first_pick_shadow_scan(
    snapshots: dict[str, SymbolSnapshot], state: AutoTraderState, trading_limits: Any,
) -> None:
    """Paper only: first top-ranked pick of the day on the followed sides. Never orders."""
    try:
        from app.engines.first_pick_shadow import scan_live

        await scan_live(snapshots, state, trading_limits)
    except Exception as exc:  # paper research must never disturb the live loop
        logger.debug("first-pick shadow scan skipped: %s", exc)


async def _record_funnel_event_safe(event: dict[str, Any]) -> None:
    """Keep observability failures from affecting order selection/execution."""
    try:
        from app.services.radar_learning import record_funnel_event

        await asyncio.to_thread(record_funnel_event, event)
    except Exception as exc:
        logger.warning("Failed to persist radar funnel event: %s", exc)
        try:
            from app.services.radar_health import record_component_error

            record_component_error("radarFunnel", exc)
        except Exception:
            pass


def _is_ranked_ftv_candidate(candidate: EntryCandidate) -> bool:
    """Only first-lift/flat-to-vertical explosions may consume ranked sleeves."""
    if candidate.mode != "explosion":
        return False
    alert = candidate.alert if isinstance(candidate.alert, dict) else {}
    if bool(alert.get("ictFirstLift") or alert.get("ictFlatThenVertical")):
        return True
    event = candidate.explosion_event
    if event is None:
        return False
    try:
        from app.engines.ict_breakout_monitor import analyze_explosion_event_ict

        ict = analyze_explosion_event_ict(event, candidate.snap)
        return bool(
            getattr(ict, "active", False)
            and (
                getattr(ict, "first_lift", False)
                or getattr(ict, "flat_then_vertical", False)
            )
        )
    except Exception:
        return False


def _exceptional_armed_launch_full_sleeve_allowed(
    *,
    candidate: EntryCandidate,
    snap: SymbolSnapshot,
    allocation: RankedAllocation | None,
    early_base_entry_ready: bool,
) -> bool:
    """Reserve the 90% sleeve for a rank-1 proven launch or preauthorization."""
    settings = get_settings()
    event = getattr(candidate, "explosion_event", None)
    alert = (
        candidate.alert
        if isinstance(getattr(candidate, "alert", None), dict)
        else {}
    )
    if not bool(getattr(settings, "full_sleeve_requires_armed_launch", True)):
        return bool(early_base_entry_ready and allocation and allocation.rank == 1)
    if not early_base_entry_ready or allocation is None or allocation.rank != 1:
        return False
    from app.engines.trade_ranking import rank_entry_candidate

    # Recompute at sizing time instead of trusting selector metadata: the latter
    # is persisted for audit, but must not become an authorization token.
    causal_ranking = rank_entry_candidate(candidate)
    if not bool(causal_ranking.get("fullSleeveEligible")):
        return False
    elite_base_ready = bool(alert.get("ictEliteBaseReady"))
    if elite_base_ready:
        min_move = float(
            getattr(settings, "ict_elite_base_ready_min_move_pct", 2.0) or 2.0
        )
        max_move = float(
            getattr(settings, "ict_elite_base_ready_max_move_pct", 5.0) or 5.0
        )
        base_move = float(alert.get("ictBaseRelativeMovePct") or 0)
        if (
            not bool(alert.get("ictBaseArmed"))
            or not (min_move <= base_move < max_move)
            or causal_ranking.get("executionAuthorization") != "S_PREAUTHORIZED"
        ):
            return False
    if event is None or not (
        bool(alert.get("ictArmedBaseLaunch")) or elite_base_ready
    ):
        return False
    min_v3 = float(
        getattr(
            settings,
            (
                "ict_elite_base_ready_min_velocity_3s"
                if elite_base_ready
                else "ict_armed_base_launch_min_velocity_3s"
            ),
            1.5,
        )
        or 1.5
    )
    min_v9 = float(
        getattr(
            settings,
            (
                "ict_elite_base_ready_min_velocity_9s"
                if elite_base_ready
                else "ict_armed_base_launch_min_velocity_9s"
            ),
            1.5,
        )
        or 1.5
    )
    if float(getattr(event, "velocity_3s", 0) or 0) < min_v3:
        return False
    if float(getattr(event, "velocity_9s", 0) or 0) < min_v9:
        return False
    volume_proof = bool(
        alert.get("ictVolumeAwakening")
        or alert.get("volumeAwaken")
        or (
            float(getattr(event, "volume", 0) or 0)
            >= float(
                getattr(
                    settings,
                    "ict_armed_base_launch_min_absolute_volume",
                    25_000.0,
                )
                or 25_000.0
            )
            and float(getattr(event, "volume_surge", 0) or 0) >= 1.0
        )
    )
    if not volume_proof:
        return False
    try:
        from app.engines.advanced_indicators import (
            option_cvd_acceleration_confirms_buying,
            option_cvd_confirms_buying,
        )

        if bool(getattr(settings, "full_sleeve_requires_cvd", True)) and not (
            option_cvd_confirms_buying(snap, candidate.strike, candidate.side)
        ):
            return False
        if bool(
            getattr(settings, "full_sleeve_requires_cvd_acceleration", True)
        ) and not option_cvd_acceleration_confirms_buying(
            snap, candidate.strike, candidate.side
        ):
            return False
    except Exception:
        return False
    return True


def _top_rank_full_budget_lots_allowed(
    *,
    enabled: bool,
    allocation: RankedAllocation | None,
    strict_first_lift: bool,
    top_explosion_max: bool,
    faded_rip: bool,
    post_win_capped: bool,
    explosion_always_max: bool = False,
    executed_always_max: bool = False,
) -> bool:
    """Keep cash-affordable lots — do not SL-shrink fresh top / always-max entries."""
    if executed_always_max:
        return True
    if not (
        enabled
        and allocation is not None
        and top_explosion_max
        and not faded_rip
        and not post_win_capped
    ):
        return False
    if allocation.rank == 1 and strict_first_lift:
        return True
    # Aug28 NIFTY 24200/24100: explosion_always_force_max_lots raised lots to
    # capital max, then tune_exit_plan_for_position shrank to 1 lot because FTV
    # full-sleeve was not stamped (strict_first_lift=False).
    return bool(explosion_always_max)


def _elite_preentry_risk_cap_lots(
    *,
    lots: int,
    lot_mult: int,
    stop_points: float,
    settings: Any,
) -> int:
    """Shrink lots so stop×units fits max_risk_per_trade_inr before hard reject."""
    max_loss = float(getattr(settings, "max_risk_per_trade_inr", 0) or 0)
    if max_loss <= 0 or stop_points <= 0 or lot_mult <= 0:
        return lots
    from app.engines.risk_engine import profile_stop_points

    risk_one = profile_stop_points(1, lot_mult, stop_points)
    if risk_one <= 0:
        return lots
    fit = int(max_loss // risk_one)
    min_lots = int(getattr(settings, "elite_preentry_risk_cap_min_lots", 1) or 1)
    return max(min_lots, min(int(lots), fit))


def _ignore_per_trade_risk_cap_for_entry(
    *,
    elite_full_lot: bool,
    top_rank_full_budget_lots: bool,
    high_conviction: bool,
    allocation: RankedAllocation | None,
    candidate_score: float,
    trap_cap_locked: bool,
    state: Any = None,
    snapshots: dict[str, Any] | None = None,
) -> bool:
    """Skip INR risk clip when the sleeve is sized for a wide structural stop."""
    if trap_cap_locked:
        return False
    if elite_full_lot or top_rank_full_budget_lots or high_conviction:
        return True
    settings = get_settings()
    if not getattr(settings, "top_score_per_trade_risk_bypass_enabled", True):
        return False
    from app.engines.entry_day_adaptive import resolve_entry_day_policy

    policy = resolve_entry_day_policy(
        state=state,
        snapshots=snapshots,
        settings=settings,
    )
    min_score = float(policy.top_score_risk_bypass_min_score or 0)
    if min_score <= 0:
        return False
    if candidate_score + 1e-9 < min_score:
        return False
    if allocation is not None and int(getattr(allocation, "rank", 0) or 0) == 1:
        return True
    return False


def _enforce_top_moment_max_lots_only(
    *,
    lots: int,
    symbol: str,
    premium: float,
    candidate: Any,
    policy_ranking: Any,
    settings: Any,
) -> tuple[int, dict[str, Any]]:
    """Cap non-top moments to ordinary capital — max lots only for FTV/V/ELITE/EXPLODING."""
    meta: dict[str, Any] = {}
    if str(getattr(candidate, "mode", "") or "") != "explosion":
        meta["topMomentMaxLots"] = True
        return int(lots), meta
    if bool(getattr(settings, "executed_entry_always_max_lots", True)):
        meta["topMomentMaxLots"] = True
        meta["executedEntryAlwaysMaxLots"] = True
        return int(lots), meta
    if bool(getattr(settings, "explosion_always_force_max_lots", True)):
        meta["topMomentMaxLots"] = True
        meta["explosionAlwaysMaxLots"] = True
        return int(lots), meta
    if not bool(getattr(settings, "top_moments_max_lots_only_enabled", True)):
        meta["topMomentMaxLots"] = True
        meta["topMomentType"] = "disabled"
        return int(lots), meta

    from app.engines.capital_allocator import max_lots_for_capital_pct
    from app.engines.top_moment_gate import qualifies_for_top_moment_max_lots
    from app.engines.trade_ranking import rank_entry_candidate

    ranking = policy_ranking if isinstance(policy_ranking, dict) else None
    if not ranking:
        ranking = rank_entry_candidate(candidate)
    evidence = ranking.get("evidence") or {}
    ok, reason, moment = qualifies_for_top_moment_max_lots(
        evidence,
        ranking,
        top_moments_max_lots_only_enabled=True,
        min_grade=str(getattr(settings, "top_moments_min_grade", "A") or "A"),
    )
    if ok:
        meta["topMomentMaxLots"] = True
        meta["topMomentType"] = moment
        return int(lots), meta

    ordinary_pct = float(
        getattr(settings, "ordinary_entry_max_capital_pct", 0.35) or 0.35
    )
    capped = min(
        int(lots),
        max_lots_for_capital_pct(symbol, premium, ordinary_pct),
    )
    meta.update(
        {
            "topMomentMaxLots": False,
            "topMomentMaxLotsCapReason": reason,
            "topMomentType": moment,
        }
    )
    return max(1, capped), meta


def _top_ftv_a_policy_max_lots(
    *,
    lots: int,
    symbol: str,
    premium: float,
    policy_decision: Any,
    allocation: RankedAllocation | None,
) -> tuple[int, bool]:
    """Apply max lots only from the current rank-1 TOP_FTV_A policy decision."""
    authorized = bool(
        policy_decision is not None
        and policy_decision.mode == "TOP_FTV_A"
        and policy_decision.allowed
        and policy_decision.max_capital_pct is not None
        and allocation is not None
        and allocation.rank == 1
    )
    if not authorized:
        return int(lots), False

    from app.engines.capital_allocator import max_lots_for_capital_pct

    # policy_decision was rebuilt from the current snapshot, including live CVD
    # buying/acceleration. Cached causal A ranking is deliberately not accepted.
    max_lots = max_lots_for_capital_pct(
        symbol,
        premium,
        float(policy_decision.max_capital_pct),
    )
    return max(int(lots), max_lots), True


def _building_armed_base_grade_a_policy_max_lots(
    *,
    lots: int,
    symbol: str,
    premium: float,
    policy_decision: Any,
    allocation: RankedAllocation | None,
) -> tuple[int, bool]:
    """Max lots for grade-B/C armed-base pad entries at local base."""
    settings = get_settings()
    if not bool(
        getattr(settings, "building_armed_base_grade_a_ftv_force_max_lots", True)
    ):
        return int(lots), False
    authorized = bool(
        policy_decision is not None
        and policy_decision.mode == "BUILDING_ARMED_BASE_GRADE_A"
        and policy_decision.allowed
        and policy_decision.max_capital_pct is not None
        and allocation is not None
        and allocation.rank == 1
    )
    if not authorized:
        return int(lots), False

    from app.engines.capital_allocator import max_lots_for_capital_pct

    capital_pct = max(
        float(policy_decision.max_capital_pct),
        float(getattr(settings, "per_trade_capital_pct", 0.90) or 0.90),
    )
    max_lots = max_lots_for_capital_pct(symbol, premium, capital_pct)
    return max(int(lots), max_lots), True


def _building_rip_ftv_policy_max_lots(
    *,
    lots: int,
    symbol: str,
    premium: float,
    policy_decision: Any,
    allocation: RankedAllocation | None,
    candidate: Any = None,
    timing_meta: dict[str, Any] | None = None,
) -> tuple[int, bool]:
    """Max lots when BUILDING sudden-lift helpers authorize the take."""
    from app.engines.entry_timing import timing_allows_full_size

    if timing_meta and not timing_allows_full_size(timing_meta):
        return int(lots), False
    settings = get_settings()
    if not bool(getattr(settings, "building_rip_ftv_force_max_lots", True)):
        return int(lots), False
    authorized = bool(
        policy_decision is not None
        and policy_decision.mode == "BUILDING_RIP_FTV"
        and policy_decision.allowed
        and policy_decision.max_capital_pct is not None
        and allocation is not None
        and allocation.rank == 1
    )
    if not authorized:
        return int(lots), False

    # Prefer live helper stamp from alert / pretrade / causal evidence.
    alert = getattr(candidate, "alert", None) if candidate is not None else None
    if not isinstance(alert, dict):
        alert = {}
    pretrade = (
        getattr(candidate, "pretrade_meta", None) if candidate is not None else None
    ) or {}
    causal = pretrade.get("causalRanking") if isinstance(pretrade, dict) else {}
    evidence = (causal or {}).get("evidence") if isinstance(causal, dict) else {}
    helping = bool(
        alert.get("buildingLiftHelping")
        or alert.get("buildingRipHelpersOk")
        or alert.get("ictBuildingRipReady")
        or (evidence or {}).get("buildingLiftHelping")
        or (evidence or {}).get("buildingRipHelpersOk")
        or (evidence or {}).get("buildingRipReady")
    )
    if not helping:
        return int(lots), False

    from app.engines.capital_allocator import max_lots_for_capital_pct

    capital_pct = float(policy_decision.max_capital_pct)
    # Floor at per-trade capital so BUILDING helper takes match TOP_FTV_A sleeve.
    capital_pct = max(
        capital_pct,
        float(getattr(settings, "per_trade_capital_pct", 0.90) or 0.90),
    )
    max_lots = max_lots_for_capital_pct(symbol, premium, capital_pct)
    return max(int(lots), max_lots), True


def _pad_lane_ftv_policy_max_lots(
    *,
    lots: int,
    symbol: str,
    premium: float,
    policy_decision: Any,
    allocation: RankedAllocation | None,
    timing_meta: dict[str, Any] | None = None,
) -> tuple[int, bool]:
    """Max lots for pre-lift pad sleeves (slow-grind through premium FVG pad)."""
    from app.engines.entry_timing import timing_allows_full_size

    if timing_meta and not timing_allows_full_size(timing_meta):
        return int(lots), False
    from app.engines.pad_lane_capture import PAD_LANE_FTV_MODES

    settings = get_settings()
    mode = str(getattr(policy_decision, "mode", "") or "")
    if mode not in PAD_LANE_FTV_MODES:
        return int(lots), False

    force_attr = {
        "SLOW_GRIND_FTV": "slow_grind_ftv_force_max_lots",
        "FAST_BULLISH_FTV": "fast_bullish_ftv_force_max_lots",
        "SQUEEZE_RELEASE_FTV": "squeeze_release_ftv_force_max_lots",
        "INDEX_LED_OPTION_LAG_FTV": "index_led_option_lag_ftv_force_max_lots",
        "STEALTH_CVD_COIL_FTV": "stealth_cvd_coil_ftv_force_max_lots",
        "MICRO_PULLBACK_RETEST_FTV": "micro_pullback_retest_ftv_force_max_lots",
        "PREMIUM_FVG_PAD_FTV": "premium_fvg_pad_ftv_force_max_lots",
        "DOUBLE_DIP_VBASE_FTV": "double_dip_vbase_ftv_force_max_lots",
        "EARLY_RADAR_PAD_FTV": "early_radar_pad_ftv_force_max_lots",
        "BUILDING_COIL_PAD_FTV": "building_coil_pad_ftv_force_max_lots",
    }.get(mode, "")
    if force_attr and not bool(getattr(settings, force_attr, True)):
        return int(lots), False

    authorized = bool(
        policy_decision is not None
        and policy_decision.allowed
        and policy_decision.max_capital_pct is not None
        and allocation is not None
        and allocation.rank == 1
    )
    if not authorized:
        return int(lots), False

    from app.engines.capital_allocator import max_lots_for_capital_pct

    capital_pct = max(
        float(policy_decision.max_capital_pct),
        float(getattr(settings, "per_trade_capital_pct", 0.90) or 0.90),
    )
    max_lots = max_lots_for_capital_pct(symbol, premium, capital_pct)
    return max(int(lots), max_lots), True


def _winner_index_helpers_max_lots(
    *,
    lots: int,
    symbol: str,
    premium: float,
    policy_decision: Any,
    allocation: RankedAllocation | None,
    candidate: Any = None,
    snap: Any = None,
) -> tuple[int, bool]:
    """Promote WINNER_LOCAL_BASE to max lots when index helpers confirm the lift."""
    settings = get_settings()
    if not bool(getattr(settings, "winner_local_base_index_helpers_max_lots", True)):
        return int(lots), False
    authorized = bool(
        policy_decision is not None
        and policy_decision.mode == "WINNER_LOCAL_BASE"
        and policy_decision.allowed
        and allocation is not None
        and allocation.rank == 1
    )
    if not authorized:
        return int(lots), False

    alert = getattr(candidate, "alert", None) if candidate is not None else None
    if not isinstance(alert, dict):
        alert = {}
    confirming = False
    try:
        from app.engines.index_tick_helpers import (
            evaluate_index_tick_helpers,
            index_helpers_confirm_from_alert,
        )

        if index_helpers_confirm_from_alert(alert):
            confirming = True
        else:
            resolved_snap = snap
            if resolved_snap is None and candidate is not None:
                resolved_snap = getattr(candidate, "snap", None)
            side = getattr(candidate, "side", "") if candidate is not None else ""
            if resolved_snap is not None and side:
                idx = evaluate_index_tick_helpers(
                    snap=resolved_snap, side=side, alert=alert,
                )
                confirming = bool(idx.confirming or idx.tick_spike)
    except Exception:
        confirming = False
    if not confirming:
        return int(lots), False

    from app.engines.capital_allocator import max_lots_for_capital_pct

    capital_pct = max(
        float(getattr(policy_decision, "max_capital_pct", 0) or 0),
        float(getattr(settings, "per_trade_capital_pct", 0.90) or 0.90),
    )
    max_lots = max_lots_for_capital_pct(symbol, premium, capital_pct)
    return max(int(lots), max_lots), True


async def process(
    snapshots: dict[str, SymbolSnapshot],
    news: Optional[list[dict[str, Any]]] = None,
    client: Optional[UpstoxClient] = None,
) -> AutoTraderState:
    """Process open/update/close trades from snapshot candidates."""
    global _process_running
    if _process_running:
        logger.info("Skipping overlapping trader pass")
        return get_state()
    _process_running = True
    try:
        return await _process_locked(snapshots, news=news, client=client)
    finally:
        _process_running = False


async def _process_locked(
    snapshots: dict[str, SymbolSnapshot],
    news: Optional[list[dict[str, Any]]] = None,
    client: Optional[UpstoxClient] = None,
) -> AutoTraderState:
    state = get_state()
    settings = get_settings()
    skipped: list[dict[str, Any]] = []
    cycle_id = uuid.uuid4().hex[:12]

    state.calibrationBlocks = _calibration.get_blocks()
    state.autoTradingEnabled = settings.auto_trading_enabled
    state.liveTradingEnabled = settings.enable_live_trading
    state.paperTrading = settings.paper_trading

    skipped.extend(await _process_open_trades(state, snapshots, client))
    _schedule_index_extremes_candle_sync(client)
    try:
        from app.engines.session_gap_backfill import schedule_session_gap_backfill

        schedule_session_gap_backfill(client, snapshots)
    except Exception as exc:
        logger.debug("session gap backfill not scheduled: %s", exc)
    try:
        from app.engines.lift_confirm_entry import observe_lift_confirm

        observe_lift_confirm(snapshots, settings=settings)
    except Exception as exc:
        logger.warning("lift-confirm observe failed: %s", exc)
    try:
        from app.engines.put_higher_low_rearm import observe_put_higher_low_rearm

        observe_put_higher_low_rearm(snapshots, settings=settings)
    except Exception as exc:
        logger.warning("put higher-low re-arm observe failed: %s", exc)
    try:
        from app.engines.dip_recovery_waiver import observe_dip_recovery

        observe_dip_recovery(snapshots, settings=settings)
    except Exception as exc:
        logger.warning("dip-recovery waiver observe failed: %s", exc)

    market_live = effective_market_phase_for_session() == "LIVE_MARKET"
    profit_gate = update_daily_profit_gate(state, snapshots)
    cap_snap = get_capital_snapshot()
    state.capitalAllocation = {
        **cap_snap.to_dict(),
        **get_lot_sizes_meta(),
        **capital_book_summary(state),
    }
    state.dailyProfitGate = profit_gate.to_dict()

    from app.engines.pretrade_validator import collect_session_trades
    session_pnl = compute_session_pnl(state)
    trading_limits = compute_trading_limits(
        snapshots,
        state,
        session_pnl=session_pnl,
        capital_base=_capital_base_for_stages(),
        trades_today=len(collect_session_trades(state)),
    )
    edge_fb = session_pf_feedback(state)
    from app.engines.day_adaptive_engine import build_day_adaptive_profile

    day_adaptive = build_day_adaptive_profile(
        trading_limits.dayMode,
        trading_limits.confidenceTier,
        snapshots,
        phase=trading_limits.phase,
        state=state,
    )
    state.dailyStrategy = {
        **trading_limits.to_dict(),
        "edgeSession": {
            "profitFactor": round(edge_fb.profit_factor, 2),
            "winRate": round(edge_fb.win_rate, 1),
            "tradeCount": edge_fb.trade_count,
            "lotScale": round(edge_fb.lot_scale, 2),
            "rankPenalty": round(edge_fb.rank_penalty, 1),
            "tightenExits": edge_fb.tighten_exits,
            "pauseQuickScalps": edge_fb.pause_quick_scalps,
            "message": edge_fb.message,
            "pfTarget": settings.edge_session_pf_target,
        },
        "dayAdaptive": day_adaptive.to_dict(),
    }
    set_session_limits(trading_limits)

    state.chopGuards = chop_guard_summary(state, snapshots)

    if settings.enable_live_trading and client is not None:
        from app.engines.chop_live_guards import adopt_untracked_broker_legs

        adopted = await adopt_untracked_broker_legs(state, client, snapshots)
        for row in adopted:
            skipped.append({
                "symbol": row.get("symbol"),
                "reason": "broker_leg_adopted",
                "message": (
                    f"Adopted untracked broker leg {row.get('side')} "
                    f"{row.get('strike')} for exit management"
                ),
            })

    if not profit_gate.newEntriesAllowed:
        skipped.append({
            "symbol": "SESSION",
            "reason": profit_gate.status,
            "message": profit_gate.message,
        })
    elif profit_gate.dailyLossStopExpiryTopOnly:
        skipped.append({
            "symbol": "SESSION",
            "reason": "daily_loss_stop_expiry_top_bypass",
            "message": profit_gate.message,
        })

    # Try new entries — best setup only, max lots on 85% sizing capital
    entries_ok, entry_window_reason = entries_allowed_now()
    explosion_early_ok, _ = explosion_entries_allowed_now()
    if market_live and not entries_ok and not explosion_early_ok:
        skipped.append({
            "symbol": "SESSION",
            "reason": entry_window_reason,
            "message": f"Entries from {entry_window_label()} — skipping open auction minute",
        })
        _early_window_shadow_scan(
            snapshots,
            state,
            trading_limits,
            entries_would_be_allowed=bool(
                settings.auto_trading_enabled and profit_gate.newEntriesAllowed
            ),
        )

    if (
        settings.auto_trading_enabled
        and market_live
        and profit_gate.newEntriesAllowed
        and (entries_ok or explosion_early_ok)
    ):
        standdown = False
        paused, pause_reason, pause_meta = resolve_session_entry_pause(snapshots)
        loss_streak_elite_only = bool(pause_meta.get("lossStreakEliteOnly"))
        large_loss_elite_only = bool(pause_meta.get("largeLossPauseBypass"))
        if paused:
            skipped.append({
                "symbol": "SESSION",
                "reason": pause_reason,
                "message": "Loss streak pause — no new entries",
            })
        elif loss_streak_elite_only:
            bypass_msg = (
                f"Large loss pause lifted — elite only ({pause_meta.get('dayMode') or 'session'})"
                if large_loss_elite_only
                else "Loss streak pause lifted — high-confidence ELITE / top explosive only"
            )
            bypass_reason = (
                "large_loss_pause_bypass"
                if large_loss_elite_only
                else "loss_streak_elite_bypass"
            )
            skipped.append({
                "symbol": "SESSION",
                "reason": bypass_reason,
                "message": bypass_msg,
            })
        from app.engines.chop_day_guards import plain_chop_afternoon_standdown_active

        standdown, standdown_reason, _standdown_meta = plain_chop_afternoon_standdown_active(
            snapshots,
        )
        if standdown:
            skipped.append({
                "symbol": "SESSION",
                "reason": standdown_reason,
                "message": "Plain chop afternoon stand-down — no new entries",
            })
        else:
            from app.engines.chop_day_guards import (
                sideways_afternoon_standdown_active,
                sideways_standdown_released_legs,
            )

            standdown, sideways_reason, _sideways_meta = sideways_afternoon_standdown_active(
                snapshots,
            )
            # A leg whose index has started to move is let through; the selector filter and
            # _open_from_candidate keep every other leg paused.
            if standdown and sideways_standdown_released_legs(snapshots, settings):
                standdown = False
            if standdown:
                skipped.append({
                    "symbol": "SESSION",
                    "reason": sideways_reason,
                    "message": "Index stuck sideways this afternoon — no new entries "
                    + ", ".join(
                        f"{sym} {r.get('movePct', 0):+.2f}% eff {r.get('efficiency', 0):.2f}"
                        for sym, r in (_sideways_meta.get("sidewaysIndex") or {}).items()
                        if isinstance(r, dict)
                    ),
                })
        cap_hit, cap_reason, cap_meta = resolve_daily_trade_cap(state, snapshots)
        cap_elite_only = bool(cap_meta.get("dailyCapEliteOnly"))
        daily_loss_expiry_top_only = bool(profit_gate.dailyLossStopExpiryTopOnly)
        if cap_hit:
            skipped.append({
                "symbol": "SESSION",
                "reason": cap_reason,
                "message": "Daily trade cap on chop session",
            })
        elif cap_elite_only:
            skipped.append({
                "symbol": "SESSION",
                "reason": "daily_trade_cap_elite_bypass",
                "message": "Daily trade cap lifted — ELITE / top explosive only",
            })
        from app.engines.pretrade_validator import check_last_n_trades_pause, resolve_controlled_daily_cap
        ctrl_cap, ctrl_reason, ctrl_meta = resolve_controlled_daily_cap(state, snapshots)
        ctrl_elite_only = bool(ctrl_meta.get("controlledCapEliteOnly"))
        if ctrl_cap:
            skipped.append({
                "symbol": "SESSION",
                "reason": ctrl_reason,
                "message": "Controlled trading daily cap",
            })
        elif ctrl_elite_only:
            skipped.append({
                "symbol": "SESSION",
                "reason": ctrl_reason,
                "message": "Controlled cap lifted — ELITE / top explosive only",
            })
        last_n_paused, last_n_reason, last_n_meta = check_last_n_trades_pause(state, snapshots)
        if last_n_paused:
            skipped.append({
                "symbol": "SESSION",
                "reason": last_n_reason,
                "message": f"Last {last_n_meta.get('lookback', 5)} trades: "
                f"{last_n_meta.get('losses', 0)} losses, net ₹{last_n_meta.get('netPnlInr', 0):,.0f}",
            })
        whipsaw_paused, whipsaw_reason, whipsaw_meta = check_session_whipsaw_pause(state, snapshots)
        if whipsaw_paused:
            skipped.append({
                "symbol": "SESSION",
                "reason": whipsaw_reason,
                "message": whipsaw_meta.get("dualLegWhipsaw")
                or f"Whipsaw/churn pause — CE↔PE flip-flops in bearish sideways",
            })
        from app.engines.expiry_day_guards import (
            check_expiry_entry_allowed,
        )
        from app.engines.top_signal_session_lift import (
            candidate_qualifies_daily_cap_elite_bypass,
            snapshots_have_top_signal_session_lift,
        )
        from app.engines.bad_day_routing import (
            candidate_qualifies_expiry_daily_loss_stop_bypass,
            expiry_daily_loss_stop_bypass_active,
            severe_pause_expiring_deep_itm_lift_active,
        )
        from app.engines.worst_day_guard import session_entry_policy

        policy, policy_meta = session_entry_policy(state, snapshots)
        extreme_session = snapshots_have_top_signal_session_lift(snapshots)

        deep_itm_pause_lift = severe_pause_expiring_deep_itm_lift_active(state, snapshots)
        daily_loss_expiry_bypass = expiry_daily_loss_stop_bypass_active(state, snapshots)
        session_lift = extreme_session or deep_itm_pause_lift or daily_loss_expiry_bypass
        if deep_itm_pause_lift:
            policy_meta["severePauseDeepItmLift"] = True
        if daily_loss_expiry_bypass:
            policy_meta["dailyLossStopExpiryTopBypass"] = True
        if policy == "PAUSED" and not session_lift:
            skipped.append({
                "symbol": "SESSION",
                "reason": policy_meta.get("pauseReason", "worst_day_paused"),
                "message": f"Worst day — trading paused ({', '.join(policy_meta.get('worstDay', {}).get('reasons', []))})",
            })

        expiry_ok, expiry_reason, expiry_meta = check_expiry_entry_allowed(state, snapshots)
        if not expiry_ok and not session_lift:
            skipped.append({
                "symbol": "SESSION",
                "reason": expiry_reason,
                "message": expiry_meta.get("worstDayReasons")
                and f"Expiry guard — {', '.join(expiry_meta.get('worstDayReasons', []))}"
                or "Expiry-day entry blocked",
            })
        from app.engines.power_hour_guards import check_power_hour_session_allowed

        power_ok, power_reason, power_meta = check_power_hour_session_allowed(state, snapshots)
        if not power_ok and not session_lift:
            skipped.append({
                "symbol": "SESSION",
                "reason": power_reason,
                "message": "Power hour (15:00+) — top FTV/V/ELITE/explosives only",
            })
        session_entries_ok = (
            not paused and not standdown and not cap_hit and not ctrl_cap and not last_n_paused
            and not whipsaw_paused
            and (expiry_ok or session_lift)
            and (power_ok or session_lift)
            and (policy != "PAUSED" or session_lift)
        )
        if session_entries_ok:
            allocation_enabled = bool(
                getattr(settings, "ftv_ranked_allocation_enabled", True)
            )
            best_only = bool(getattr(settings, "selector_best_only_enabled", True))
            max_positions = max(
                1,
                int(getattr(settings, "ftv_allocation_max_positions", 3) or 3),
            )
            if best_only:
                max_positions = 1
            # Non-FTV explosions are skipped without consuming a sleeve; inspect
            # enough ranked legs to reach genuine first-lift candidates farther down.
            if best_only:
                attempt_limit = 1
            else:
                attempt_limit = max_positions * 10 if allocation_enabled else 1
            excluded_keys: set[str] = set()
            allocation_rows: list[dict[str, Any]] = []
            found_candidate = False

            lifted_open = await _retry_lift_confirmed_entries(
                state, client, news, snapshots, cycle_id, skipped,
            )
            if not lifted_open:
                lifted_open = await _retry_put_higher_low_rearm(
                    state, client, news, snapshots, cycle_id, skipped,
                    restrictions={
                        "lossStreakEliteOnly": loss_streak_elite_only,
                        "largeLossEliteOnly": large_loss_elite_only,
                        "dailyCapEliteOnly": cap_elite_only,
                        "controlledCapEliteOnly": ctrl_elite_only,
                        "dailyLossExpiryTopOnly": daily_loss_expiry_top_only,
                    },
                )
            if lifted_open and best_only:
                attempt_limit = 0

            # A pick rejected only because one lot costs more than the sleeve does not use
            # up the cycle's attempt: skip it and try the next-best pick (all gates again).
            # Dec 11: 95 of 136 rejects were NIFTY 25450 CE (₹289 × 65 > ₹14.4k sleeve) —
            # every cycle spent its single best-only attempt on the same unaffordable leg.
            unaffordable_skip_max = (
                max(0, int(getattr(settings, "selector_skip_unaffordable_max_per_cycle", 3) or 0))
                if attempt_limit > 0
                else 0
            )
            unaffordable_skips = 0
            for _attempt in range(attempt_limit + unaffordable_skip_max):
                if _attempt - unaffordable_skips >= attempt_limit:
                    break
                open_explosions = sum(
                    1
                    for trade in state.openPaperTrades
                    if trade.strategyType == StrategyType.EXPLOSIVE
                )
                if allocation_enabled and open_explosions >= max_positions:
                    break

                best = find_best_entry(
                    snapshots,
                    state,
                    trading_limits,
                    excluded_keys=excluded_keys,
                )
                if best is None:
                    break
                found_candidate = True
                radar_key = (
                    f"{best.symbol.upper()}:{best.side.value}:"
                    f"{float(best.strike):g}"
                )
                excluded_keys.add(radar_key)
                best.pretrade_meta = dict(best.pretrade_meta or {})
                causal_ranking = dict(
                    best.pretrade_meta.get("causalRanking") or {}
                )
                if causal_ranking:
                    causal_ranking["cycleRank"] = _attempt + 1
                    best.pretrade_meta["causalRanking"] = causal_ranking
                for ranked_out in (best.pretrade_meta or {}).get("rankedOut", []):
                    await _record_funnel_event_safe(
                        {
                            "event": "RANKED_OUT",
                            "stage": "selector",
                            "cycleId": cycle_id,
                            **ranked_out,
                        }
                    )

                if (
                    allocation_enabled
                    and best.mode == "explosion"
                    and getattr(settings, "ftv_allocation_require_ftv", True)
                    and not _is_ranked_ftv_candidate(best)
                ):
                    skipped.append(
                        {
                            "symbol": best.symbol,
                            "side": best.side.value,
                            "strike": best.strike,
                            "reason": "ranked_allocation_requires_ftv",
                            "mode": best.mode,
                            "score": best.score,
                            "tier": getattr(best, "tier", None),
                        }
                    )
                    continue

                if explosion_early_ok and not entries_ok and best.mode != "explosion":
                    skipped.append(
                        {
                            "symbol": best.symbol,
                            "reason": "outside_regular_entry_window",
                            "mode": best.mode,
                            "score": best.score,
                        }
                    )
                    break
                from app.engines.open_setup_guards import validate_open_setup_entry

                setup_ok, setup_reason, setup_meta = validate_open_setup_entry(
                    best,
                    settings=settings,
                    snapshots=snapshots,
                )
                if not setup_ok:
                    skipped.append(
                        {
                            "symbol": best.symbol,
                            "side": best.side.value,
                            "strike": best.strike,
                            "reason": setup_reason,
                            "mode": best.mode,
                            "score": best.score,
                            "tier": getattr(best, "tier", None),
                            "openSetupGuard": setup_meta,
                        }
                    )
                    continue
                from app.engines.open_side_confirmation import open_side_confirmation

                open_blocked, open_reason, open_meta = open_side_confirmation(
                    best.symbol, best.side, snapshots.get(best.symbol), settings=settings,
                )
                if open_blocked:
                    skipped.append(
                        {
                            "symbol": best.symbol,
                            "side": best.side.value,
                            "strike": best.strike,
                            "reason": open_reason,
                            "mode": best.mode,
                            "score": best.score,
                            "tier": getattr(best, "tier", None),
                            "openSideConfirmation": open_meta,
                        }
                    )
                    continue
                if loss_streak_elite_only:
                    elite_ok = (
                        is_large_loss_pause_elite_candidate(best, snapshots)
                        if large_loss_elite_only
                        else is_loss_streak_elite_bypass_candidate(best, snapshots=snapshots)
                    )
                else:
                    elite_ok = True
                if loss_streak_elite_only and not elite_ok:
                    skipped.append({
                        "symbol": best.symbol,
                        "reason": "loss_streak_elite_only",
                        "message": "Loss streak pause — only high-confidence ELITE / top explosive allowed",
                        "mode": best.mode,
                        "score": best.score,
                        "tier": getattr(best, "tier", None),
                    })
                    continue
                if cap_elite_only and not candidate_qualifies_daily_cap_elite_bypass(best):
                    skipped.append({
                        "symbol": best.symbol,
                        "reason": "daily_trade_cap_elite_only",
                        "message": "Daily trade cap — only ELITE / top explosive allowed",
                        "mode": best.mode,
                        "score": best.score,
                        "tier": getattr(best, "tier", None),
                    })
                    continue
                if ctrl_elite_only and not candidate_qualifies_daily_cap_elite_bypass(best):
                    skipped.append({
                        "symbol": best.symbol,
                        "reason": "controlled_cap_elite_only",
                        "message": "Controlled cap — only ELITE / top explosive allowed",
                        "mode": best.mode,
                        "score": best.score,
                        "tier": getattr(best, "tier", None),
                    })
                    continue
                if daily_loss_expiry_top_only and not candidate_qualifies_expiry_daily_loss_stop_bypass(
                    best, snapshots,
                ):
                    skipped.append({
                        "symbol": best.symbol,
                        "reason": "daily_loss_stop_expiry_top_only",
                        "message": "Daily loss stop — same-day expiry top trades only",
                        "mode": best.mode,
                        "score": best.score,
                        "tier": getattr(best, "tier", None),
                    })
                    continue

                allocation = None
                allocation_row: Optional[dict[str, Any]] = None
                if allocation_enabled and best.mode == "explosion":
                    allocation_rank = next_ranked_allocation_rank(state)
                    if allocation_rank is None:
                        break
                    allocation = ranked_allocation_for_state(
                        state,
                        allocation_rank,
                    )
                    causal_ranking = dict(
                        (best.pretrade_meta or {}).get("causalRanking") or {}
                    )
                    if causal_ranking:
                        causal_ranking["allocationRank"] = allocation.rank
                        best.pretrade_meta["causalRanking"] = causal_ranking
                    allocation_row = {
                        **allocation.to_dict(),
                        "key": radar_key,
                        "symbol": best.symbol.upper(),
                        "side": best.side.value,
                        "strike": best.strike,
                        "tier": getattr(best, "tier", None),
                        "score": round(best.score, 2),
                        "premium": round(float(best.premium or 0), 2),
                        "status": "SELECTED",
                    }
                    allocation_rows.append(allocation_row)
                    if allocation.budgetInr <= 0:
                        allocation_row["status"] = "SKIPPED"
                        allocation_row["reason"] = "ftv_capital_fully_allocated"
                        skipped.append(
                            {
                                "symbol": best.symbol,
                                "side": best.side.value,
                                "strike": best.strike,
                                "reason": "ftv_capital_fully_allocated",
                                "mode": best.mode,
                                "score": best.score,
                                "tier": getattr(best, "tier", None),
                            }
                        )
                        break

                selected_ranking = (
                    (best.pretrade_meta or {}).get("causalRanking") or {}
                )
                entry_claim = _try_claim_entry(radar_key)
                if entry_claim is None:
                    reason = "entry_preorder_claim_conflict"
                    if allocation_row is not None:
                        allocation_row["status"] = "ABORTED"
                        allocation_row["reason"] = reason
                    await _record_funnel_event_safe({
                        "event": "ENTRY_ABORTED",
                        "key": radar_key,
                        "symbol": best.symbol.upper(),
                        "side": best.side.value,
                        "strike": best.strike,
                        "stage": "preorder",
                        "cycleId": cycle_id,
                        "reason": reason,
                        "selectionMode": best.mode,
                        "selectionScore": best.score,
                    })
                    skipped.append({
                        "symbol": best.symbol,
                        "side": best.side.value,
                        "strike": best.strike,
                        "reason": reason,
                        "mode": best.mode,
                        "score": best.score,
                        "tier": getattr(best, "tier", None),
                    })
                    continue
                entry_abort_recorded = False
                try:
                    from app.engines.session_mode_feedback import fresh_base_funnel_fields

                    fresh_fb = fresh_base_funnel_fields(
                        pretrade_meta=(best.pretrade_meta or {}),
                        elite_assessment=(
                            ((best.pretrade_meta or {}).get("topMomentGate") or {}).get(
                                "eliteAssessment"
                            )
                            or {}
                        ),
                    )
                    await _record_funnel_event_safe({
                        "event": "SELECTED",
                        "key": radar_key,
                        "symbol": best.symbol.upper(),
                        "side": best.side.value,
                        "strike": best.strike,
                        "stage": "selector",
                        "cycleId": cycle_id,
                        "selectionMode": best.mode,
                        "selectionScore": best.score,
                        "legacySelectionScore": (
                            (best.pretrade_meta or {}).get("legacySelectionScore")
                        ),
                        "causalGrade": selected_ranking.get("grade"),
                        "causalRankScore": selected_ranking.get("rankScore"),
                        "tier": getattr(best, "tier", None),
                        "allocationRank": allocation.rank if allocation else None,
                        "allocationBudgetInr": (
                            round(allocation.budgetInr, 2) if allocation else None
                        ),
                        **fresh_fb,
                    })
                    try:
                        from app.engines.plus50_pick_shadow import note_selected

                        note_selected(best, causal_rank=selected_ranking.get("rankScore"))
                    except Exception:  # shadow only — never blocks the live pick
                        pass
                    if fresh_fb.get("sameStrikePostWinFreshBase"):
                        await _record_funnel_event_safe({
                            "event": "FRESH_BASE_REENTRY",
                            "key": radar_key,
                            "symbol": best.symbol.upper(),
                            "side": best.side.value,
                            "strike": best.strike,
                            "stage": "selector",
                            "cycleId": cycle_id,
                            **fresh_fb,
                        })
                    try:
                        opened, reason = await _open_from_candidate(
                            best,
                            state,
                            client,
                            news,
                            snapshots,
                            allocation=allocation,
                            entry_cycle_id=cycle_id,
                        )
                    except BaseException as exc:
                        cancelled = isinstance(exc, asyncio.CancelledError)
                        reason = (
                            "entry_cancelled"
                            if cancelled
                            else f"entry_exception_{type(exc).__name__}"
                        )
                        if allocation_row is not None:
                            allocation_row["status"] = "ABORTED"
                            allocation_row["reason"] = reason
                        entry_abort_recorded = True
                        await _record_funnel_event_safe({
                            "event": "ENTRY_ABORTED",
                            "key": radar_key,
                            "symbol": best.symbol.upper(),
                            "side": best.side.value,
                            "strike": best.strike,
                            "stage": "preorder",
                            "cycleId": cycle_id,
                            "reason": reason,
                            "exceptionType": type(exc).__name__,
                            "selectionMode": best.mode,
                            "selectionScore": best.score,
                        })
                        raise
                    if allocation_row is not None:
                        allocation_row["status"] = "OPENED" if opened else "REJECTED"
                        allocation_row["reason"] = reason
                    if not opened:
                        from app.engines.explosion_entry_guards import (
                            record_post_win_afternoon_trap_reject,
                        )

                        record_post_win_afternoon_trap_reject(
                            best, reason=reason,
                        )
                        try:
                            from app.engines.put_higher_low_rearm import arm_on_fade_reject

                            arm_on_fade_reject(best, str(reason or ""), settings=settings)
                        except Exception as exc:
                            logger.warning("put higher-low re-arm arm failed: %s", exc)
                        try:
                            from app.engines.dip_recovery_waiver import note_fade_reject

                            note_fade_reject(best, str(reason or ""), settings=settings)
                        except Exception as exc:
                            logger.warning("dip-recovery waiver note failed: %s", exc)
                        reject_evt: dict[str, Any] = {
                            "event": "ORDER_REJECTED",
                            "key": radar_key,
                            "symbol": best.symbol.upper(),
                            "side": best.side.value,
                            "strike": best.strike,
                            "stage": "preorder",
                            "cycleId": cycle_id,
                            "reason": reason,
                            "selectionMode": best.mode,
                            "selectionScore": best.score,
                        }
                        _pre = getattr(best, "pretrade_meta", None) or {}
                        _exec_reject = _pre.get("execChartReject") or {}
                        _log_ctx = bool(
                            getattr(get_settings(), "rejection_context_logging_enabled", True)
                        )
                        if _log_ctx:
                            _alert = (
                                best.alert
                                if isinstance(getattr(best, "alert", None), dict)
                                else {}
                            )
                            reject_evt.update(reject_context_fields(_alert))
                            _gm = (best.pretrade_meta or {}).get("gateRejectMeta")
                            if _gm:
                                reject_evt["gateMeta"] = _gm
                        if _exec_reject and (
                            _log_ctx
                            or "premium_fading" in str(reason or "")
                            or "premium_chart_fading" in str(reason or "")
                        ):
                            reject_evt.update(
                                {
                                    k: v
                                    for k, v in _exec_reject.items()
                                    if k != "reason"
                                }
                            )
                        # Only on a broker outcome — a retried candidate must not carry a
                        # stale broker message onto an unrelated reject.
                        _broker_reject = (
                            _pre.get("brokerReject")
                            if str(reason or "").startswith("live_entry_broker")
                            else None
                        )
                        if _broker_reject:
                            reject_evt["brokerReject"] = _broker_reject
                        # Chart score this attempt was judged on (set only once it got that far).
                        if _pre.get("entryChartConfidence") is not None:
                            reject_evt["chartConfidence"] = _pre.get("entryChartConfidence")
                            reject_evt["chartConfidenceSource"] = _pre.get("entryChartConfidenceSource")
                        await _record_funnel_event_safe(reject_evt)
                        from app.services.operator_event_log import append_operator_event

                        append_operator_event(
                            "entry_blocked",
                            {
                                "symbol": best.symbol.upper(),
                                "side": best.side.value,
                                "strike": best.strike,
                                "reason": reason,
                                **(
                                    {"brokerMessage": _broker_reject.get("statusMessage")}
                                    if _broker_reject
                                    else {}
                                ),
                                "mode": best.mode,
                                "score": round(float(best.score or 0), 2),
                                "tier": getattr(best, "tier", None),
                                "cycleId": cycle_id,
                            },
                        )
                        skipped.append(
                            {
                                "symbol": best.symbol,
                                "side": best.side.value,
                                "strike": best.strike,
                                "reason": reason,
                                "mode": best.mode,
                                "score": best.score,
                                "tier": getattr(best, "tier", None),
                            }
                        )
                    elif settings.enable_live_trading and client is not None:
                        # Re-read broker funds after every acknowledged live fill before
                        # assigning the next sleeve in this same radar cycle.
                        try:
                            await refresh_trading_capital(client, force=True)
                        except Exception as exc:
                            skipped.append(
                                {
                                    "symbol": "SESSION",
                                    "reason": "post_fill_capital_refresh_failed",
                                    "message": str(exc),
                                }
                            )
                            break
                except BaseException as exc:
                    if not entry_abort_recorded:
                        cancelled = isinstance(exc, asyncio.CancelledError)
                        reason = (
                            "entry_cancelled"
                            if cancelled
                            else f"entry_exception_{type(exc).__name__}"
                        )
                        if allocation_row is not None:
                            allocation_row["status"] = "ABORTED"
                            allocation_row["reason"] = reason
                        await _record_funnel_event_safe({
                            "event": "ENTRY_ABORTED",
                            "key": radar_key,
                            "symbol": best.symbol.upper(),
                            "side": best.side.value,
                            "strike": best.strike,
                            "stage": "preorder",
                            "cycleId": cycle_id,
                            "reason": reason,
                            "exceptionType": type(exc).__name__,
                            "selectionMode": best.mode,
                            "selectionScore": best.score,
                        })
                    raise
                finally:
                    _release_entry_claim(radar_key, entry_claim)
                if (
                    not opened
                    and reason in UNAFFORDABLE_REJECT_REASONS
                    and unaffordable_skips < unaffordable_skip_max
                ):
                    unaffordable_skips += 1
                    continue
                if best.mode != "explosion" or not allocation_enabled:
                    break

            # Shadow only (never orders): re-run the selector with the chase gates skipped
            # when a live chase gate just blocked a top pick. Quiet — no funnel rows.
            await _chase_shadow_scan(client, snapshots, state, trading_limits, excluded_keys)
            # Paper only (never orders): the day's first top-ranked put, while puts are paused.
            await _first_pick_shadow_scan(snapshots, state, trading_limits)

            state.capitalAllocation = {
                **cap_snap.to_dict(),
                **get_lot_sizes_meta(),
                **capital_book_summary(state, planned=allocation_rows),
            }
            if not found_candidate:
                skipped.extend(diagnose_missed_entries(snapshots, state))

    state.skipped = skipped
    state.dailyReport = _calibration.build_report(state.closedPaperTrades)
    _risk_engine.update_daily_pnl(compute_session_pnl(state))
    try:
        from app.services.radar_learning import record_funnel_state

        await asyncio.to_thread(
            record_funnel_state,
            snapshots,
            list(state.skipped or []),
            cycle_id=cycle_id,
        )
    except Exception as exc:
        logger.warning("Failed to persist radar funnel state: %s", exc)
        try:
            from app.services.radar_health import record_component_error

            record_component_error("radarFunnel", exc)
        except Exception:
            pass

    from app.engines.post_exit_ltp_monitor import post_exit_monitor_hud, tick_post_exit_monitors

    tick_post_exit_monitors(snapshots)
    state.postExitMonitors = post_exit_monitor_hud()
    return state


async def _retry_lift_confirmed_entries(
    state: AutoTraderState,
    client: Optional[UpstoxClient],
    news: Optional[list[dict]],
    snapshots: dict[str, SymbolSnapshot],
    cycle_id: str,
    skipped: list[dict[str, Any]],
) -> bool:
    """Re-run armed lift-confirm candidates whose premium has lifted (all gates again)."""
    from app.engines.lift_confirm_entry import due_lift_candidates

    settings = get_settings()
    for cand in due_lift_candidates(settings=settings):
        if any(
            t.strategyType == StrategyType.EXPLOSIVE for t in state.openPaperTrades
        ) and bool(getattr(settings, "selector_best_only_enabled", True)):
            return False
        radar_key = f"{cand.symbol.upper()}:{cand.side.value}:{float(cand.strike):g}"
        claim = _try_claim_entry(radar_key)
        if claim is None:
            continue
        try:
            opened, reason = await _open_from_candidate(
                cand, state, client, news, snapshots, entry_cycle_id=cycle_id,
            )
        finally:
            _release_entry_claim(radar_key, claim)
        await _record_funnel_event_safe({
            "event": "ENTERED_LIFT_CONFIRM" if opened else "LIFT_CONFIRM_RETRY_REJECTED",
            "key": radar_key,
            "symbol": cand.symbol.upper(),
            "side": cand.side.value,
            "strike": cand.strike,
            "stage": "preorder",
            "cycleId": cycle_id,
            "reason": reason,
            "premium": cand.premium,
            "selectionMode": cand.mode,
            "selectionScore": cand.score,
        })
        if opened:
            return True
        skipped.append({
            "symbol": cand.symbol,
            "side": cand.side.value,
            "strike": cand.strike,
            "reason": reason,
            "mode": cand.mode,
            "score": cand.score,
            "tier": getattr(cand, "tier", None),
            "liftConfirmRetry": True,
        })
    return False


def _rearm_session_restriction(
    cand: EntryCandidate,
    snapshots: dict[str, SymbolSnapshot],
    restrictions: dict[str, bool],
) -> Optional[str]:
    """Same per-candidate session checks the main loop applies after selection."""
    from app.engines.bad_day_routing import candidate_qualifies_expiry_daily_loss_stop_bypass
    from app.engines.top_signal_session_lift import candidate_qualifies_daily_cap_elite_bypass

    if restrictions.get("lossStreakEliteOnly"):
        elite_ok = (
            is_large_loss_pause_elite_candidate(cand, snapshots)
            if restrictions.get("largeLossEliteOnly")
            else is_loss_streak_elite_bypass_candidate(cand, snapshots=snapshots)
        )
        if not elite_ok:
            return "loss_streak_elite_only"
    if restrictions.get("dailyCapEliteOnly") and not candidate_qualifies_daily_cap_elite_bypass(cand):
        return "daily_trade_cap_elite_only"
    if restrictions.get("controlledCapEliteOnly") and not candidate_qualifies_daily_cap_elite_bypass(
        cand,
    ):
        return "controlled_cap_elite_only"
    if restrictions.get("dailyLossExpiryTopOnly") and not candidate_qualifies_expiry_daily_loss_stop_bypass(
        cand, snapshots,
    ):
        return "daily_loss_stop_expiry_top_only"
    return None


async def _retry_put_higher_low_rearm(
    state: AutoTraderState,
    client: Optional[UpstoxClient],
    news: Optional[list[dict]],
    snapshots: dict[str, SymbolSnapshot],
    cycle_id: str,
    skipped: list[dict[str, Any]],
    *,
    restrictions: Optional[dict[str, bool]] = None,
) -> bool:
    """Re-run fade-cancelled PUT legs that lifted off a higher low (all pre-order gates).

    The session's candidate-specific restrictions (loss-streak / daily-cap / controlled-cap
    ELITE-only, expiry daily-loss top-only) are checked in the main loop after selection,
    not inside ``_open_from_candidate`` — so they are re-applied here before the opener.
    """
    from app.engines.put_higher_low_rearm import META_KEY, due_put_higher_low_rearm_candidates

    settings = get_settings()
    for cand in due_put_higher_low_rearm_candidates(settings=settings):
        if any(
            t.strategyType == StrategyType.EXPLOSIVE for t in state.openPaperTrades
        ) and bool(getattr(settings, "selector_best_only_enabled", True)):
            return False
        restricted = _rearm_session_restriction(cand, snapshots, restrictions or {})
        if restricted:
            skipped.append({
                "symbol": cand.symbol,
                "side": cand.side.value,
                "strike": cand.strike,
                "reason": restricted,
                "mode": cand.mode,
                "score": cand.score,
                "tier": getattr(cand, "tier", None),
                "higherLowRearmRetry": True,
            })
            continue
        radar_key = f"{cand.symbol.upper()}:{cand.side.value}:{float(cand.strike):g}"
        claim = _try_claim_entry(radar_key)
        if claim is None:
            continue
        try:
            opened, reason = await _open_from_candidate(
                cand, state, client, news, snapshots, entry_cycle_id=cycle_id,
            )
        finally:
            _release_entry_claim(radar_key, claim)
        await _record_funnel_event_safe({
            "event": "ENTERED_HIGHER_LOW_REARM" if opened else "HIGHER_LOW_REARM_REJECTED",
            "key": radar_key,
            "symbol": cand.symbol.upper(),
            "side": cand.side.value,
            "strike": cand.strike,
            "stage": "preorder",
            "cycleId": cycle_id,
            "reason": reason,
            "premium": cand.premium,
            "selectionMode": cand.mode,
            "selectionScore": cand.score,
            "rearm": (cand.pretrade_meta or {}).get(META_KEY),
        })
        if opened:
            return True
        skipped.append({
            "symbol": cand.symbol,
            "side": cand.side.value,
            "strike": cand.strike,
            "reason": reason,
            "mode": cand.mode,
            "score": cand.score,
            "tier": getattr(cand, "tier", None),
            "higherLowRearmRetry": True,
        })
    return False


def _find_premium(snap: SymbolSnapshot, strike: float, side: Side) -> Optional[float]:
    return resolve_trade_premium(snap, strike, side)


def get_performance_analysis() -> dict[str, Any]:
    state = get_state()
    return _calibration.performance_analysis(state.closedPaperTrades)


def get_readiness(symbol: str, snapshots: dict[str, SymbolSnapshot]) -> dict[str, Any]:
    settings = get_settings()
    snap = snapshots.get(symbol)
    checks = {
        "upstoxConnected": snap.dataAvailable if snap else False,
        "marketLive": snap.marketPhase.value == "LIVE_MARKET" if snap else False,
        "tqsAboveThreshold": (snap.tradeQualityScore or 0) >= settings.enhanced_tqs_entry if snap else False,
        "liveTradingEnabled": settings.enable_live_trading,
        "paperTradingActive": settings.paper_trading,
        "riskEngineOk": not _risk_engine.safe_mode,
        "calibrationClear": not any(get_state().calibrationBlocks.values()),
    }
    checks["readyForLive"] = all([
        checks["upstoxConnected"],
        checks["marketLive"],
        checks["riskEngineOk"],
        checks["calibrationClear"],
        settings.enable_live_trading,
    ])
    return {"symbol": symbol, "checks": checks, "allPassed": checks["readyForLive"]}
