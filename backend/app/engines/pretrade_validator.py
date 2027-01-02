"""Pre-trade validation — session backtest stats, index selection, controlled entry gates."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime
from typing import Any, Optional
from zoneinfo import ZoneInfo

from app.config import get_settings
from app.models.schemas import AutoTraderState, Side, SymbolSnapshot

IST = ZoneInfo("Asia/Kolkata")


def candidate_trade_score(candidate: Any) -> float:
    """Composite score used consistently across pretrade and execution chart gates."""
    live = float(getattr(candidate, "liveEntryScore", 0) or 0)
    alert = getattr(candidate, "alert", None)
    if live <= 0 and isinstance(alert, dict):
        live = float(alert.get("liveEntryScore") or 0)
    base = max(
        float(getattr(candidate, "tqs", 0) or 0),
        float(getattr(candidate, "confidence", 0) or 0),
        float(getattr(candidate, "score", 0) or 0),
    )
    if live > 0:
        return max(live, float(getattr(candidate, "tqs", 0) or 0) * 0.5)
    return base


@dataclass
class TradeRecord:
    symbol: str
    side: str
    pnl_inr: float
    exit_reason: str = ""
    strike: float = 0.0
    trade_id: str = ""
    mode: str = ""
    best_pnl_points: float = 0.0
    closed_at: str = ""


@dataclass
class SymbolSessionStats:
    symbol: str
    trades: int = 0
    wins: int = 0
    losses: int = 0
    net_pnl_inr: float = 0.0
    profit_factor: float = 0.0
    win_rate: float = 0.0


def _profit_factor(trades: list[TradeRecord]) -> float:
    gross_win = sum(t.pnl_inr for t in trades if t.pnl_inr > 0)
    gross_loss = abs(sum(t.pnl_inr for t in trades if t.pnl_inr < 0))
    if gross_loss <= 0:
        return gross_win if gross_win > 0 else 0.0
    return gross_win / gross_loss


def _paper_trade_records(state: AutoTraderState, reset_at: Optional[datetime] = None) -> list[TradeRecord]:
    from app.engines.session_trade_integrity import is_phantom_session_trade

    out: list[TradeRecord] = []
    for t in state.closedPaperTrades:
        if is_phantom_session_trade(t):
            continue
        if reset_at:
            closed_at = t.closedAt
            if closed_at is None:
                continue
            if closed_at.tzinfo is None:
                closed_at = closed_at.replace(tzinfo=IST)
            if closed_at <= reset_at:
                continue
        side = t.side.value if isinstance(t.side, Side) else str(t.side).upper()
        ctx = getattr(t, "entryContext", None) or {}
        mode = str(ctx.get("selectionMode") or "").strip().lower()
        out.append(TradeRecord(
            symbol=t.symbol.upper(),
            side=side,
            pnl_inr=float(t.pnlInr or 0),
            exit_reason=str(t.exitReason or ""),
            strike=float(t.strike or 0),
            trade_id=str(t.id),
            mode=mode,
            best_pnl_points=float(getattr(t, "bestPnlPoints", 0) or 0),
            closed_at=t.closedAt.isoformat() if getattr(t, "closedAt", None) else "",
        ))
    return out


def collect_session_trades(state: AutoTraderState) -> list[TradeRecord]:
    """Session closed trades — in-memory plus today's archive (survives restarts)."""
    today = datetime.now(IST).strftime("%Y-%m-%d")
    reset_at: Optional[datetime] = None

    try:
        from app.services import trade_store

        reset_at = trade_store.get_session_reset_at()
    except Exception:
        pass

    records = _paper_trade_records(state, reset_at)
    seen = {r.trade_id for r in records if r.trade_id}

    try:
        from app.services import trade_store

        day = trade_store.get_day_detail(today)
        for row in day.get("trades", []):
            if row.get("status") != "CLOSED":
                continue
            exit_reason = str(row.get("exitReason") or "")
            if exit_reason in ("SESSION_RESET", "manual_reset"):
                continue
            closed_raw = row.get("closedAt")
            if reset_at and closed_raw:
                try:
                    closed_at = datetime.fromisoformat(str(closed_raw))
                    if closed_at <= reset_at:
                        continue
                except ValueError:
                    pass
            tid = str(row.get("id", ""))
            if tid and tid in seen:
                continue
            from app.engines.session_trade_integrity import is_phantom_trade_row

            if is_phantom_trade_row(row):
                continue
            ctx = row.get("entryContext") or {}
            mode = str(
                row.get("selectionMode")
                or (ctx.get("selectionMode") if isinstance(ctx, dict) else "")
                or ""
            ).strip().lower()
            records.append(TradeRecord(
                symbol=str(row.get("symbol", "")).upper(),
                side=str(row.get("side", "")).upper(),
                pnl_inr=float(row.get("pnlInr") or 0),
                exit_reason=exit_reason,
                strike=float(row.get("strike") or 0),
                trade_id=tid,
                mode=mode,
                best_pnl_points=float(row.get("bestPnlPoints") or 0),
                closed_at=str(closed_raw or ""),
            ))
    except Exception:
        pass

    if reset_at:
        filtered: list[TradeRecord] = []
        for rec in records:
            if rec.exit_reason in ("SESSION_RESET", "manual_reset"):
                continue
            filtered.append(rec)
        records = filtered

    return records


def momentum_rally_bypass_last_n(snapshots: Optional[dict[str, SymbolSnapshot]]) -> bool:
    """Allow entries during 11:00–13:45 rally when premium velocity is expanding."""
    if not snapshots:
        return False
    settings = get_settings()
    if not settings.last_n_momentum_rally_bypass_enabled:
        return False
    from app.engines.chop_day_guards import in_momentum_rally_window, is_momentum_surge

    if not in_momentum_rally_window():
        return False
    for snap in snapshots.values():
        if not snap.dataAvailable:
            continue
        vel = 0.0
        vol = 1.0
        score = 0.0
        runner = snap.explosiveRunner
        if runner and runner.signal:
            vel = float(runner.signal.premiumVelocityPct or 0)
            score = float(runner.score or 0)
            vol = float(runner.signal.volumeSurge or 1.0)
        top = snap.topExplosion or {}
        if top:
            vel = max(vel, float(top.get("velocity3s") or 0))
            score = max(score, float(top.get("score") or 0))
        if is_momentum_surge(vel, vol, score):
            return True
    return False


def compute_symbol_stats(trades: list[TradeRecord]) -> dict[str, SymbolSessionStats]:
    buckets: dict[str, list[TradeRecord]] = {}
    for t in trades:
        buckets.setdefault(t.symbol, []).append(t)

    stats: dict[str, SymbolSessionStats] = {}
    for symbol, rows in buckets.items():
        wins = sum(1 for r in rows if r.pnl_inr > 0)
        losses = sum(1 for r in rows if r.pnl_inr < 0)
        net = sum(r.pnl_inr for r in rows)
        stats[symbol] = SymbolSessionStats(
            symbol=symbol,
            trades=len(rows),
            wins=wins,
            losses=losses,
            net_pnl_inr=round(net, 2),
            profit_factor=round(_profit_factor(rows), 2),
            win_rate=round(100.0 * wins / len(rows), 1) if rows else 0.0,
        )
    return stats


def index_rank_from_backtest(stats: dict[str, SymbolSessionStats]) -> dict[str, float]:
    """Prefer index with better session PF when both have enough samples."""
    settings = get_settings()
    min_n = settings.pretrade_min_symbol_trades_for_stats
    eligible = {sym: st for sym, st in stats.items() if st.trades >= min_n}
    if len(eligible) < 2:
        return {}

    ranked = sorted(
        eligible.items(),
        key=lambda item: (item[1].profit_factor, item[1].net_pnl_inr),
        reverse=True,
    )
    best_sym, best_st = ranked[0]
    adjustments: dict[str, float] = {best_sym: settings.index_selection_pf_bonus}

    for sym, st in ranked[1:]:
        if st.profit_factor < settings.pretrade_block_symbol_pf_below:
            adjustments[sym] = -settings.index_selection_pf_bonus
        elif st.net_pnl_inr < 0 and best_st.net_pnl_inr > 0:
            adjustments[sym] = -settings.index_selection_pf_bonus * 0.5

    return adjustments


def seconds_since_last_exit(state: AutoTraderState) -> float:
    last = state.lastExit
    if not last or not last.get("at"):
        return 999_999.0
    try:
        closed = datetime.fromisoformat(str(last["at"]).replace("Z", "+00:00")).astimezone(IST)
        return (datetime.now(IST) - closed).total_seconds()
    except Exception:
        return 999_999.0


def check_min_entry_interval(
    state: AutoTraderState,
    *,
    chop: bool = False,
    quick_sideways: bool = False,
    candidate: Any = None,
    snapshots: Optional[dict[str, SymbolSnapshot]] = None,
) -> tuple[bool, str]:
    settings = get_settings()
    last = state.lastExit
    if not last or not last.get("at"):
        return True, "ok"
    try:
        closed = datetime.fromisoformat(str(last["at"]).replace("Z", "+00:00")).astimezone(IST)
    except Exception:
        return True, "ok"

    pnl = float(last.get("pnlInr", 0) or 0)
    after_loss = pnl < 0
    if after_loss:
        from app.engines.symbol_cooldown import post_loss_brakes_active

        # Owner rule: below the 25 % daily loss stop a loss gets the normal post-exit gap.
        after_loss = post_loss_brakes_active(settings)

    from app.engines.aligned_explosion_bypass import (
        entry_interval_gap_seconds,
        is_aligned_explosion_rip,
    )

    aligned_rip = False
    all_in_rip = False
    if candidate is not None and snapshots is not None:
        sym = str(getattr(candidate, "symbol", "")).upper()
        snap = snapshots.get(sym) or getattr(candidate, "snap", None)
        if snap is not None:
            aligned_rip, _ = is_aligned_explosion_rip(candidate, snap)
            from app.engines.extreme_explosion_moment import is_extreme_explosion_all_in_bypass

            all_in_rip = is_extreme_explosion_all_in_bypass(candidate=candidate)

    gap = entry_interval_gap_seconds(
        chop=chop,
        quick_sideways=quick_sideways,
        after_loss=after_loss and not aligned_rip and not all_in_rip,
        aligned_rip=aligned_rip or all_in_rip,
    )

    elapsed = (datetime.now(IST) - closed).total_seconds()
    if elapsed < gap:
        remain = int(gap - elapsed)
        if aligned_rip or all_in_rip:
            suffix = "aligned_rip"
        elif after_loss:
            suffix = "after_loss"
        else:
            suffix = "after_exit"
        return False, f"pretrade_entry_interval_{suffix}_{remain}s"
    return True, "ok"


def resolve_effective_daily_trade_cap(
    state: AutoTraderState,
    snapshots: Optional[dict] = None,
) -> tuple[int, str]:
    """
    Effective closed-trade cap — merges controlled base, daily 18% strategy, rally windows.
    Avoids hard 6-trade ceiling blocking momentum rallies toward 18% target.
    """
    settings = get_settings()
    if not settings.controlled_trading_enabled:
        return 999, "off"

    cap = settings.controlled_max_trades_per_day
    label = "controlled"

    from app.engines.daily_18pct_strategy import get_session_limits

    limits = get_session_limits()
    if limits and settings.daily_18pct_strategy_enabled:
        cap = max(cap, limits.maxTradesToday)
        label = "daily_strategy"

    if snapshots:
        from app.engines.chop_day_guards import in_momentum_rally_window, is_chop_session
        from app.engines.morning_premium_capture import (
            in_afternoon_premium_capture_window,
            in_morning_premium_capture_window,
        )

        if limits and settings.dual_mode_enabled:
            from app.models.schemas import AutoTraderState as _ATS

            if isinstance(state, _ATS):
                from app.engines.dual_mode_strategy import (
                    aggressive_trade_cap_bonus,
                    resolve_trading_session_mode,
                )

                mode, _ = resolve_trading_session_mode(
                    state,
                    snapshots,
                    day_mode=str(getattr(limits, "dayMode", "") or ""),
                    confidence_tier=str(getattr(limits, "confidenceTier", "") or "MEDIUM"),
                )
                cap += aggressive_trade_cap_bonus(mode)

        if in_momentum_rally_window():
            cap = max(cap, settings.daily_18pct_chop_max_trades)
            cap += settings.controlled_rally_trade_cap_bonus
            label = "momentum_rally"
        elif in_morning_premium_capture_window():
            cap = max(cap, settings.controlled_max_trades_per_day + 4)
            label = "morning_capture"
        elif in_afternoon_premium_capture_window():
            cap = max(cap, settings.controlled_max_trades_per_day + 2)
            label = "afternoon_capture"
        elif is_chop_session(snapshots):
            cap = max(cap, settings.daily_18pct_chop_max_trades)

        if limits and settings.day_adaptive_enabled:
            from app.engines.day_adaptive_engine import build_day_adaptive_profile

            profile = build_day_adaptive_profile(
                limits.dayMode,
                limits.confidenceTier,
                snapshots,
                phase=limits.phase,
                state=state,
            )
            if profile.day_type in ("GOOD", "ELITE"):
                cap = max(cap, settings.daily_18pct_chop_max_trades + 2)

    return cap, label


def controlled_daily_cap_reached(
    state: AutoTraderState,
    snapshots: Optional[dict] = None,
) -> tuple[bool, str]:
    """Backward-compatible wrapper — prefer resolve_controlled_daily_cap for meta."""
    hit, reason, _ = resolve_controlled_daily_cap(state, snapshots)
    return hit, reason


def resolve_controlled_daily_cap(
    state: AutoTraderState,
    snapshots: Optional[dict] = None,
) -> tuple[bool, str, dict[str, Any]]:
    """Controlled daily cap with top-signal elite-only lift."""
    meta: dict[str, Any] = {}
    settings = get_settings()
    if not settings.controlled_trading_enabled:
        return False, "ok", meta
    cap, _ = resolve_effective_daily_trade_cap(state, snapshots)
    if cap <= 0:
        return False, "ok", meta
    closed = len(collect_session_trades(state))
    if closed < cap:
        return False, "ok", meta
    if (
        snapshots
        and bool(getattr(settings, "controlled_cap_top_signal_bypass_enabled", True))
    ):
        from app.engines.top_signal_session_lift import snapshots_have_top_signal_session_lift

        if snapshots_have_top_signal_session_lift(snapshots):
            meta["controlledCapEliteOnly"] = True
            meta["controlledCapTopSignalBypass"] = True
            return False, "controlled_cap_top_signal_bypass", meta
    return True, f"controlled_daily_cap_{cap}", meta


def analyze_last_n_trades(trades: list[TradeRecord], n: int = 5) -> dict[str, Any]:
    """Summarize the most recent closed trades for gating."""
    recent = trades[-n:] if trades else []
    if not recent:
        return {"count": 0, "wins": 0, "losses": 0, "netPnlInr": 0.0, "profitFactor": 0.0}

    wins = sum(1 for t in recent if t.pnl_inr > 0)
    losses = sum(1 for t in recent if t.pnl_inr < 0)
    net = sum(t.pnl_inr for t in recent)
    pf = round(_profit_factor(recent), 2)

    return {
        "count": len(recent),
        "lookback": n,
        "wins": wins,
        "losses": losses,
        "netPnlInr": round(net, 2),
        "profitFactor": pf,
        "allLosses": losses == len(recent) and len(recent) >= n,
        "trades": [
            {
                "symbol": t.symbol,
                "side": t.side,
                "strike": t.strike,
                "pnlInr": round(t.pnl_inr, 2),
                "exitReason": t.exit_reason,
            }
            for t in recent
        ],
    }


def last_n_trades_summary(state: AutoTraderState) -> dict[str, Any]:
    settings = get_settings()
    trades = collect_session_trades(state)
    n = settings.last_n_trades_lookback
    return analyze_last_n_trades(trades, n)


def check_last_n_trades_pause(
    state: AutoTraderState,
    snapshots: Optional[dict[str, SymbolSnapshot]] = None,
) -> tuple[bool, str, dict[str, Any]]:
    """Session-level pause when last N trades are catastrophic (e.g. 4/5 losses)."""
    settings = get_settings()
    if not settings.last_n_trades_gate_enabled:
        return False, "ok", {}

    trades = collect_session_trades(state)
    if len(trades) < settings.last_n_trades_min_count:
        return False, "ok", last_n_trades_summary(state)

    summary = analyze_last_n_trades(trades, settings.last_n_trades_lookback)
    if snapshots and settings.dual_mode_enabled:
        from app.engines.daily_18pct_strategy import get_session_limits
        from app.engines.dual_mode_strategy import (
            resolve_trading_session_mode,
            skip_last_n_session_pause,
        )

        limits = get_session_limits()
        mode, _ = resolve_trading_session_mode(
            state,
            snapshots,
            day_mode=str(getattr(limits, "dayMode", "") or "") if limits else "",
            confidence_tier=str(getattr(limits, "confidenceTier", "") or "MEDIUM") if limits else "MEDIUM",
        )
        if skip_last_n_session_pause(mode, snapshots):
            return False, "aggressive_good_day_bypass", summary

    if momentum_rally_bypass_last_n(snapshots):
        return False, "momentum_rally_bypass", summary

    if (
        snapshots
        and bool(getattr(settings, "last_n_top_signal_bypass_enabled", True))
    ):
        from app.engines.top_signal_session_lift import snapshots_have_top_signal_session_lift

        if snapshots_have_top_signal_session_lift(snapshots):
            summary = summary or last_n_trades_summary(state)
            summary["topSignalSessionLiftBypass"] = True
            return False, "top_signal_session_lift_bypass", summary

    from app.engines.morning_premium_capture import premium_capture_active

    if premium_capture_active(snapshots):
        return False, "premium_capture_bypass", summary

    losses = summary["losses"]
    count = summary["count"]

    if count >= settings.last_n_trades_lookback and losses >= settings.last_n_pause_after_losses:
        return True, f"last_n_pause_{losses}_of_{count}_losses", summary

    if count >= settings.last_n_trades_lookback and summary.get("allLosses"):
        return True, f"last_n_pause_all_{count}_losses", summary

    if count >= settings.last_n_trades_lookback and summary["profitFactor"] < settings.last_n_block_pf_below:
        return True, f"last_n_pause_pf_{summary['profitFactor']:.2f}", summary

    if summary["netPnlInr"] <= settings.last_n_block_net_inr_below:
        return True, f"last_n_pause_net_{summary['netPnlInr']:.0f}", summary

    return False, "ok", summary


def last_n_elevated_min_rank(
    state: AutoTraderState,
    snapshots: Optional[dict[str, SymbolSnapshot]] = None,
) -> float:
    """Raise rank floor when last N shows a loss cluster."""
    settings = get_settings()
    if not settings.last_n_trades_gate_enabled:
        return 0.0
    if snapshots and settings.dual_mode_enabled:
        from app.engines.daily_18pct_strategy import get_session_limits
        from app.engines.dual_mode_strategy import resolve_trading_session_mode

        limits = get_session_limits()
        mode, _ = resolve_trading_session_mode(
            state,
            snapshots,
            day_mode=str(getattr(limits, "dayMode", "") or "") if limits else "",
            confidence_tier=str(getattr(limits, "confidenceTier", "") or "MEDIUM") if limits else "MEDIUM",
        )
        if mode == "AGGRESSIVE":
            return 0.0

    trades = collect_session_trades(state)
    if len(trades) < settings.last_n_trades_min_count:
        return 0.0
    summary = analyze_last_n_trades(trades, settings.last_n_trades_lookback)
    if summary["losses"] >= settings.last_n_elevate_after_losses:
        return settings.last_n_elevated_min_rank_score
    return 0.0


def check_last_n_candidate_gate(
    candidate: Any,
    state: AutoTraderState,
    session_trades: Optional[list[TradeRecord]] = None,
) -> tuple[bool, str, dict[str, Any]]:
    """Per-candidate gate from last N trade performance."""
    settings = get_settings()
    trades = session_trades if session_trades is not None else collect_session_trades(state)
    summary = analyze_last_n_trades(trades, settings.last_n_trades_lookback)
    meta = {"lastN": summary}

    if not settings.last_n_trades_gate_enabled or len(trades) < settings.last_n_trades_min_count:
        return True, "ok", meta

    score = float(getattr(candidate, "score", 0) or 0)
    elevated = last_n_elevated_min_rank(state)
    if elevated > 0 and score < elevated:
        from app.engines.extreme_explosion_moment import is_high_mover_elite_bypass

        if not is_high_mover_elite_bypass(candidate=candidate):
            return False, f"last_n_elevated_rank_{elevated:.0f}", meta

    if (
        settings.best_trades_only_enabled
        and summary["losses"] >= settings.best_trades_explosion_only_after_losses
        and getattr(candidate, "mode", "") != "explosion"
    ):
        return False, "last_n_explosion_only", meta

    if settings.best_trades_only_enabled and getattr(candidate, "mode", "") == "quick_sideways":
        return True, "ok", meta

    snap = getattr(candidate, "snap", None)
    if snap is not None:
        from app.engines.aligned_explosion_bypass import expiry_aligned_explosion_trade_allowed

        if expiry_aligned_explosion_trade_allowed(candidate, snap)[0]:
            return True, "ok", meta

    if settings.best_trades_only_enabled and score < settings.best_trades_min_rank_score:
        return False, f"best_trades_rank_below_{settings.best_trades_min_rank_score:.0f}", meta

    return True, "ok", meta


def validate_candidate(
    candidate: Any,
    state: AutoTraderState,
    session_trades: Optional[list[TradeRecord]] = None,
    snapshots: Optional[dict[str, SymbolSnapshot]] = None,
) -> tuple[bool, str, dict[str, Any]]:
    """
    Pre-trade backtest checks before execution.
    Returns (passed, reason, metadata for entryContext.pretrade).
    """
    settings = get_settings()
    policy_meta: dict[str, Any] = {}
    from app.engines.power_hour_guards import (
        candidate_qualifies_power_hour_top_trade,
        in_power_hour_window,
    )

    if in_power_hour_window() and not candidate_qualifies_power_hour_top_trade(
        candidate, snapshots=snapshots,
    ):
        return False, "power_hour_top_only", policy_meta

    from app.engines.open_setup_guards import validate_open_setup_entry

    setup_ok, setup_reason, setup_meta = validate_open_setup_entry(
        candidate,
        settings=settings,
        snapshots=snapshots,
    )
    policy_meta.update(setup_meta)
    if not setup_ok:
        return False, setup_reason, policy_meta

    day_mode_early = ""
    try:
        from app.engines.trade_ranking import resolve_policy_day_mode

        day_mode_early = resolve_policy_day_mode(state)
    except Exception:
        day_mode_early = ""
    from app.engines.bad_day_routing import (
        candidate_is_expiry_deep_itm_trade,
        severe_pause_expiring_deep_itm_lift_active,
    )

    if severe_pause_expiring_deep_itm_lift_active(
        state, snapshots or {},
    ) and not candidate_is_expiry_deep_itm_trade(
        candidate, snapshots or {}, power_hour_only=True,
    ):
        policy_meta["severePauseDeepItmOnly"] = True
        return False, "severe_pause_expiring_deep_itm_only", policy_meta

    from app.engines.bad_day_routing import (
        candidate_qualifies_expiry_daily_loss_stop_bypass,
        expiry_daily_loss_stop_bypass_active,
    )

    if expiry_daily_loss_stop_bypass_active(
        state, snapshots or {},
    ) and not candidate_qualifies_expiry_daily_loss_stop_bypass(
        candidate, snapshots or {},
    ):
        policy_meta["dailyLossStopExpiryTopOnly"] = True
        return False, "daily_loss_stop_expiry_top_only", policy_meta

    if bool(getattr(settings, "ftv_elite_top_only_enabled", True)):
        from app.engines.moneyness import atm_itm_entry_allows
        from app.engines.session_mode_feedback import (
            exhausted_ftv_reentry_blocked,
            session_peak_late_reentry_blocked,
        )
        from app.engines.trade_ranking import (
            ftv_authorization_policy,
            ftv_policy_settings,
            rank_entry_candidate,
            resolve_policy_day_mode,
        )

        exhausted = False
        if str(getattr(candidate, "mode", "") or "").lower() == "explosion":
            exhausted, _ = exhausted_ftv_reentry_blocked(
                state,
                symbol=str(getattr(candidate, "symbol", "") or ""),
                side=getattr(candidate, "side", ""),
                strike=float(getattr(candidate, "strike", 0) or 0),
                premium=float(getattr(candidate, "premium", 0) or 0),
                velocity_3s=float(
                    getattr(
                        getattr(candidate, "explosion_event", None),
                        "velocity_3s",
                        0,
                    )
                    or 0
                ),
            )
            if not exhausted:
                alert_d = (
                    candidate.alert
                    if isinstance(getattr(candidate, "alert", None), dict)
                    else {}
                )
                late_peak, late_reason = session_peak_late_reentry_blocked(
                    symbol=str(getattr(candidate, "symbol", "") or ""),
                    side=getattr(candidate, "side", ""),
                    strike=float(getattr(candidate, "strike", 0) or 0),
                    premium=float(getattr(candidate, "premium", 0) or 0),
                    velocity_3s=float(
                        getattr(
                            getattr(candidate, "explosion_event", None),
                            "velocity_3s",
                            0,
                        )
                        or 0
                    ),
                    alert=alert_d,
                    state=state,
                    snap=getattr(candidate, "snap", None),
                )
                if late_peak:
                    return False, late_reason or "late_reentry_near_session_peak", {
                        "lateReentryBlocked": True,
                    }
        causal_ranking = rank_entry_candidate(
            candidate,
            exhausted_reentry=exhausted,
        )
        policy_snap = getattr(candidate, "snap", None)
        money_ok = True
        alert_d = (
            candidate.alert if isinstance(getattr(candidate, "alert", None), dict) else None
        )
        if policy_snap is not None:
            money_ok, _, _ = atm_itm_entry_allows(
                candidate.side,
                candidate.strike,
                policy_snap,
                alert=alert_d,
            )
        policy_decision = ftv_authorization_policy(
            causal_ranking.get("evidence") or {},
            causal_ranking,
            snapshot_available=policy_snap is not None,
            atm_itm_allowed=money_ok,
            day_mode=resolve_policy_day_mode(state),
            **ftv_policy_settings(settings),
        )
        policy_ok = policy_decision.allowed
        policy_reason = policy_decision.reason
        policy_meta = {
            "ftvEliteTopPolicy": {
                "enabled": True,
                "passed": policy_ok,
                "reason": policy_reason,
                "authorizationMode": policy_decision.mode,
                "maxCapitalPct": policy_decision.max_capital_pct,
            },
            "causalRanking": causal_ranking,
        }
        if not policy_ok:
            return False, policy_reason, policy_meta
    if not settings.controlled_trading_enabled:
        return True, "ok", policy_meta

    trades = session_trades if session_trades is not None else collect_session_trades(state)
    meta: dict[str, Any] = {**policy_meta, "controlledTrading": True}

    if str(getattr(candidate, "mode", "") or "").lower() == "explosion":
        from app.engines.sep09_intent_guards import sep09_intent_explosion_entry_blocked

        snap_for_sep09 = None
        if snapshots:
            snap_for_sep09 = snapshots.get(str(getattr(candidate, "symbol", "") or "").upper())
        sep_blocked, sep_reason, sep_meta = sep09_intent_explosion_entry_blocked(
            state,
            candidate,
            snap_for_sep09,
            settings=settings,
        )
        meta["sep09IntentEarlyGate"] = sep_meta
        if sep_blocked:
            return False, sep_reason, meta

        from app.engines.sep917_live_checklist import sep917_live_checklist_entry_blocked

        snap_for_checklist = snap_for_sep09
        if snapshots and snap_for_checklist is None:
            snap_for_checklist = snapshots.get(
                str(getattr(candidate, "symbol", "") or "").upper()
            )
        sep917_blocked, sep917_reason, sep917_meta = sep917_live_checklist_entry_blocked(
            state,
            candidate,
            snap_for_checklist,
            snapshots=snapshots,
            settings=settings,
        )
        meta["sep917IntentEarlyGate"] = sep917_meta
        if sep917_blocked:
            return False, sep917_reason, meta

    # Composer advisory → hard gate (standDown / opposing bias).
    if getattr(settings, "composer_hard_gate_enabled", True):
        try:
            from app.engines.composer_market_monitor import get_latest_brief

            brief = get_latest_brief() or {}
            if brief.get("standDown"):
                meta["composerStandDown"] = True
                meta["composerBias"] = brief.get("tradeBias")
                # Session stand-aside must not bury high-confidence base-rip explosions.
                stand_down_bypass = False
                from app.engines.elite_never_block import elite_must_take_bypass_allowed

                if elite_must_take_bypass_allowed(candidate=candidate, state=state):
                    stand_down_bypass = True
                    meta["composerStandDownBypass"] = "elite_never_block"
                # (1) Expiry early-window ELITE top.
                if not stand_down_bypass and getattr(settings, "expiry_worst_day_elite_top_composer_bypass", True):
                    from app.engines.expiry_day_guards import is_expiry_elite_top_candidate

                    if is_expiry_elite_top_candidate(candidate):
                        stand_down_bypass = True
                        meta["composerStandDownBypass"] = "elite_top"
                # (2) Any-day TOP explosion (ELITE/EXPLODING) off a local base (Jul24
                #     24000 CE +61% buried by a chop-day STAND_ASIDE while it ripped off
                #     a local base). Never miss the best base rips.
                if not stand_down_bypass and getattr(
                    settings, "top_explosion_local_base_bypass_enabled", True
                ):
                    from app.engines.local_base_chart_bypass import (
                        is_top_explosion_local_base_bypass,
                    )

                    if is_top_explosion_local_base_bypass(candidate):
                        stand_down_bypass = True
                        meta["composerStandDownBypass"] = "local_base_top_explosion"
                if not stand_down_bypass:
                    return False, "composer_stand_down", meta
            if getattr(settings, "composer_bias_gate_enabled", True):
                bias = str(brief.get("tradeBias") or "").upper()
                side = getattr(candidate, "side", None)
                side_val = side.value if hasattr(side, "value") else str(side or "").upper()
                if bias in ("CALL", "PUT") and side_val in ("CALL", "PUT") and bias != side_val:
                    # Allow ELITE explosions to bypass soft bias; hard-block scalps/quick.
                    # ICT flat→vertical explosions also bypass (early ATM PE blocked as BUILDING).
                    mode = str(getattr(candidate, "mode", "") or "")
                    tier = str(getattr(candidate, "tier", "") or "").upper()
                    ict_bypass = False
                    if (
                        mode == "explosion"
                        and bool(getattr(settings, "composer_ict_flat_vertical_bias_bypass", True))
                    ):
                        alert = getattr(candidate, "alert", None) or {}
                        ict_flat = bool(
                            getattr(candidate, "ictFlatThenVertical", False)
                            or (alert.get("ictFlatThenVertical") if isinstance(alert, dict) else False)
                        )
                        if not ict_flat:
                            ict_obj = getattr(candidate, "ict", None)
                            ict_flat = bool(getattr(ict_obj, "flat_then_vertical", False))
                        if ict_flat:
                            ict_bypass = True
                            meta["composerBiasBypass"] = "ict_flat_vertical"
                        if not ict_bypass:
                            from app.engines.local_base_chart_bypass import (
                                is_top_explosion_local_base_bypass,
                            )

                            if is_top_explosion_local_base_bypass(candidate):
                                ict_bypass = True
                                meta["composerBiasBypass"] = "local_base_top_explosion"
                    if mode != "explosion" or (tier not in ("ELITE",) and not ict_bypass):
                        meta["composerBias"] = bias
                        return False, f"composer_bias_{bias.lower()}_blocks_{side_val.lower()}", meta
        except Exception:
            pass

    from app.engines.extreme_explosion_moment import (
        extreme_all_in_meta,
        is_extreme_explosion_all_in_bypass,
    )

    all_in = (
        getattr(candidate, "mode", "") == "explosion"
        and is_extreme_explosion_all_in_bypass(candidate=candidate)
    )
    from app.engines.extreme_explosion_moment import is_high_mover_elite_bypass

    high_mover = (
        getattr(candidate, "mode", "") == "explosion"
        and is_high_mover_elite_bypass(candidate=candidate)
    )
    if all_in:
        meta.update(extreme_all_in_meta(candidate=candidate))
    elif high_mover:
        meta["highMoverEliteBypass"] = True

    from app.engines.chop_day_guards import is_chop_session

    snap_map = snapshots or {candidate.symbol.upper(): candidate.snap}
    chop = is_chop_session(snap_map)

    ok, reason = check_min_entry_interval(
        state,
        chop=chop,
        quick_sideways=getattr(candidate, "mode", "") in ("quick_sideways", "slow_bounce", "worst_day_itm_fade"),
        candidate=candidate,
        snapshots=snap_map,
    )
    if not ok:
        return False, reason, meta

    if getattr(candidate, "mode", "") == "explosion":
        from app.engines.chop_rally_session_discipline import (
            chop_rally_same_strike_reentry_discipline_blocked,
            chop_rally_symbol_side_open_cap_blocked,
        )
        from app.engines.session_mode_feedback import (
            peak_fade_same_side_reentry_blocked,
            session_same_side_loss_reentry_blocked,
            session_same_strike_loss_reentry_blocked,
        )

        _snap = getattr(candidate, "snap", None)
        _alert = getattr(candidate, "alert", None)
        cr_open, cr_open_reason, cr_open_meta = chop_rally_symbol_side_open_cap_blocked(
            state,
            symbol=str(getattr(candidate, "symbol", "") or ""),
            side=getattr(candidate, "side", ""),
            snap=_snap,
        )
        if cr_open:
            meta.update({"chopRallyOpenCapBlocked": True, **cr_open_meta})
            return False, cr_open_reason, meta

        cr_strike, cr_strike_reason, cr_strike_meta = (
            chop_rally_same_strike_reentry_discipline_blocked(
                state,
                symbol=str(getattr(candidate, "symbol", "") or ""),
                side=getattr(candidate, "side", ""),
                strike=float(getattr(candidate, "strike", 0) or 0),
                premium=float(getattr(candidate, "premium", 0) or 0),
                velocity_3s=float(getattr(candidate, "velocity_3s", 0) or 0),
                alert=_alert if isinstance(_alert, dict) else None,
                snap=_snap,
            )
        )
        if cr_strike:
            meta.update({"chopRallySameStrikeBlocked": True, **cr_strike_meta})
            return False, cr_strike_reason, meta

        peak_fade_blocked, peak_fade_meta = peak_fade_same_side_reentry_blocked(
            state,
            symbol=str(getattr(candidate, "symbol", "") or ""),
            side=getattr(candidate, "side", ""),
        )
        if peak_fade_blocked:
            meta.update({"peakFadeSameSideReentryBlocked": True, **peak_fade_meta})
            return False, "peak_fade_same_side_reentry_cooldown", meta

        strike_loss_blocked, strike_loss_meta = session_same_strike_loss_reentry_blocked(
            state,
            symbol=str(getattr(candidate, "symbol", "") or ""),
            side=getattr(candidate, "side", ""),
            strike=float(getattr(candidate, "strike", 0) or 0),
        )
        if strike_loss_blocked:
            reason = strike_loss_meta.get("reason") or "session_same_strike_loss_reentry_blocked"
            meta.update({"sessionSameStrikeLossReentryBlocked": True, **strike_loss_meta})
            return False, reason, meta

        session_loss_blocked, session_loss_meta = session_same_side_loss_reentry_blocked(
            state,
            symbol=str(getattr(candidate, "symbol", "") or ""),
            side=getattr(candidate, "side", ""),
            candidate=candidate,
        )
        if session_loss_blocked:
            reason = session_loss_meta.get("reason") or "session_same_side_loss_reentry_cooldown"
            meta.update({"sessionSameSideLossReentryBlocked": True, **session_loss_meta})
            return False, reason, meta

    if getattr(candidate, "mode", "") == "explosion" and not all_in:
        from app.engines.aligned_side_guard import (
            breadth_hard_blocks_side,
            session_side_alignment_blocks,
        )
        from app.engines.morning_premium_capture import counter_trend_entry_allowed

        snap_pre = snap_map.get(candidate.symbol.upper()) or candidate.snap
        bias = (snap_pre.breadth.bias if snap_pre.breadth else "NEUTRAL") or "NEUTRAL"
        alert_d = (
            candidate.alert if isinstance(getattr(candidate, "alert", None), dict) else None
        )
        day_mode_pre = ""
        try:
            from app.engines.daily_18pct_strategy import get_session_limits

            limits_pre = get_session_limits()
            day_mode_pre = str(getattr(limits_pre, "dayMode", "") or "")
        except Exception:
            day_mode_pre = ""
        if not day_mode_pre:
            from app.engines.trade_ranking import resolve_policy_day_mode

            day_mode_pre = resolve_policy_day_mode(state)
        align_blocked, align_reason = session_side_alignment_blocks(
            candidate.side,
            snap_pre,
            day_mode=day_mode_pre,
            must_take=bool((getattr(candidate, "pretrade_meta", None) or {}).get("mustTake")),
            alert=alert_d,
            event=getattr(candidate, "explosion_event", None),
            state=state,
            candidate=candidate,
            settings=settings,
        )
        if align_blocked:
            return False, align_reason or "session_side_not_aligned", meta
        hard_blocked, hard_reason = breadth_hard_blocks_side(
            candidate.side,
            bias,
            candidate=candidate,
            snap=snap_pre,
            alert=alert_d,
        )
        if hard_blocked:
            return False, hard_reason, meta
        explosion_event = getattr(candidate, "explosion_event", None)
        if explosion_event is not None and not counter_trend_entry_allowed(
            candidate.side,
            snap_pre,
            explosion_event=explosion_event,
            alert=alert_d,
        ):
            return False, "counter_trend_requires_elite", meta

    cap_hit, cap_reason, cap_meta = resolve_controlled_daily_cap(state, snap_map)
    meta.update(cap_meta)
    if cap_hit:
        return False, cap_reason, meta
    if cap_meta.get("controlledCapEliteOnly"):
        from app.engines.top_signal_session_lift import candidate_qualifies_top_signal_session_lift

        if not candidate_qualifies_top_signal_session_lift(candidate):
            return False, "controlled_cap_elite_only", meta

    ln_ok, ln_reason, ln_meta = check_last_n_candidate_gate(candidate, state, trades)
    meta.update(ln_meta)
    if not all_in and not high_mover and not ln_ok:
        return False, ln_reason, meta

    from app.engines.winner_entry_guards import chop_weak_explosion_blocks_entry, session_winner_gate

    sym = candidate.symbol.upper()
    snap = snap_map.get(sym) or candidate.snap

    from app.engines.otm_call_block import otm_call_blocked

    _otm, _otm_reason = otm_call_blocked(sym, candidate.side, candidate.strike, snap)
    if _otm:
        meta["otmCallBlocked"] = True
        return False, _otm_reason, meta

    from app.engines.with_day_gate_shadow import check_candidate as _with_day_shadow_check

    # Shadow only (live gate off): records picks the with-day gate would block; never blocks.
    wd_shadow = _with_day_shadow_check(candidate, snap)
    if wd_shadow:
        meta["withDayShadow"] = {
            k: wd_shadow.get(k) for k in ("wouldBlock", "reason", "positionInDirection", "minPosition")
        }

    from app.engines.index_lift_turn_guards import index_lift_turn_blocks_side
    from app.engines.preorder_rejection_suppression import (
        symbol_opposite_side_preorder_blocked,
    )

    alert_lift = (
        candidate.alert if isinstance(getattr(candidate, "alert", None), dict) else None
    )
    turn_blocked, turn_reason, turn_meta = index_lift_turn_blocks_side(
        sym,
        candidate.side,
        snap,
        explosion_event=getattr(candidate, "explosion_event", None),
        alert=alert_lift,
    )
    try:
        from app.engines.index_turn_lift_shadow import lift_meta_waived, note_candidate

        note_candidate(
            "lift_turn",
            candidate,
            lifted=(not turn_blocked) and lift_meta_waived(turn_meta),
            would_lift=bool(turn_blocked and (turn_meta or {}).get("vRecoveryWouldWaive")),
            meta=turn_meta,
            blocked_reason=(
                turn_reason if turn_blocked
                else f"index_lift_turn_blocks_{str(getattr(candidate.side, 'value', candidate.side)).lower()}"
            ),
        )
    except Exception:  # pragma: no cover - shadow must never break trading
        pass
    if turn_blocked:
        meta["indexLiftTurn"] = turn_meta
        return False, turn_reason, meta

    opp_blocked, opp_reason = symbol_opposite_side_preorder_blocked(candidate)
    if opp_blocked:
        return False, opp_reason, meta

    if not all_in and not high_mover:
        trading_mode = "NORMAL"
        if settings.dual_mode_enabled:
            from app.engines.daily_18pct_strategy import get_session_limits
            from app.engines.dual_mode_strategy import resolve_trading_session_mode

            limits_dm = get_session_limits()
            trading_mode, _ = resolve_trading_session_mode(
                state,
                snap_map,
                day_mode=str(getattr(limits_dm, "dayMode", "") or "") if limits_dm else "",
                confidence_tier=str(getattr(limits_dm, "confidenceTier", "") or "MEDIUM") if limits_dm else "MEDIUM",
            )
        chop_blocked, chop_reason = chop_weak_explosion_blocks_entry(candidate, snap)
        if (
            chop_blocked
            and trading_mode == "AGGRESSIVE"
            and settings.aggressive_good_day_allow_building_tier
        ):
            chop_blocked = False
        if chop_blocked:
            return False, chop_reason, meta
        win_ok, win_reason, win_meta = session_winner_gate(candidate, state)
        meta.update(win_meta)
        if not win_ok:
            return False, win_reason, meta

    from app.engines.directional_lock import check_directional_side_lock

    tier = str(getattr(candidate, "tier", "") or "")

    premium_bypass = False
    explosion_event = getattr(candidate, "explosion_event", None)
    if getattr(candidate, "mode", "") == "explosion":
        from app.engines.explosion_entry_guards import (
            _post_session_win,
            armed_base_late_entry_blocked,
            check_explosion_macd_alignment,
            check_peak_chase_entry,
            detect_fake_explosion_trap,
            explosion_entry_window_blocked,
            post_peak_chase_blocked,
            tier_promotion_pad_chase_blocked,
        )
        from app.engines.ict_breakout_monitor import analyze_explosion_event_ict

        macd_ok, macd_reason = check_explosion_macd_alignment(
            candidate.side,
            snap,
            event=getattr(candidate, "explosion_event", None),
            candidate=candidate,
            alert=getattr(candidate, "alert", None)
            if isinstance(getattr(candidate, "alert", None), dict)
            else None,
        )
        if not macd_ok:
            return False, macd_reason, meta

        peak_ok, peak_reason = check_peak_chase_entry(candidate, explosion_event, snap)
        if not peak_ok:
            return False, peak_reason, meta

        from app.engines.sep09_intent_guards import (
            sep09_intent_blocks_must_take_bypass,
            sep09_intent_explosion_entry_blocked,
        )

        sep_blocked, sep_reason, sep_meta = sep09_intent_explosion_entry_blocked(
            state, candidate, snap, settings=settings,
        )
        meta["sep09IntentCheck"] = sep_meta
        if sep_blocked:
            if sep09_intent_blocks_must_take_bypass(settings):
                return False, sep_reason, meta
            from app.engines.elite_never_block import elite_must_take_bypass_allowed

            if not elite_must_take_bypass_allowed(candidate=candidate):
                return False, sep_reason, meta

        trap_ict = (
            analyze_explosion_event_ict(explosion_event, snap)
            if explosion_event is not None
            else None
        )
        from app.engines.ict_breakout_monitor import merge_alert_ict_stamps

        trap_ict = merge_alert_ict_stamps(
            trap_ict,
            getattr(candidate, "alert", None)
            if isinstance(getattr(candidate, "alert", None), dict)
            else None,
        )
        from app.engines.ict_breakout_monitor import first_lift_entry_ready

        strict_base_ready = first_lift_entry_ready(
            snap=snap,
            event=explosion_event,
            ict=trap_ict,
            alert=(
                getattr(candidate, "alert", None)
                if isinstance(getattr(candidate, "alert", None), dict)
                else None
            ),
        )
        from app.engines.elite_never_block import elite_must_take_bypass_allowed

        must_take = elite_must_take_bypass_allowed(
            event=explosion_event,
            candidate=candidate,
            alert=getattr(candidate, "alert", None)
            if isinstance(getattr(candidate, "alert", None), dict)
            else None,
            snap=snap,
            ict=trap_ict,
        )
        from app.engines.advanced_indicators import squeeze_early_base_active
        from app.engines.bullish_local_base import bullish_local_base_prediction

        bullish_base = bullish_local_base_prediction(
            snap,
            explosion_event,
            trap_ict,
            alert=(
                getattr(candidate, "alert", None)
                if isinstance(getattr(candidate, "alert", None), dict)
                else None
            ),
        )

        window_blocked, window_reason = explosion_entry_window_blocked(
            explosion_event, ict=trap_ict, top_must_take=must_take,
            squeeze_early_base=squeeze_early_base_active(explosion_event, snap),
            bullish_local_base=bool(bullish_base.get("active")),
        )
        if window_blocked and not strict_base_ready:
            return False, window_reason, meta

        post_session_win, _post_win_meta = _post_session_win(state)
        alert_dict = (
            getattr(candidate, "alert", None)
            if isinstance(getattr(candidate, "alert", None), dict)
            else None
        )

        pad_chase, pad_reason = tier_promotion_pad_chase_blocked(
            explosion_event,
            ict=trap_ict,
            alert=alert_dict,
        )
        if pad_chase and not (strict_base_ready and not post_session_win):
            return False, pad_reason, meta

        late_armed, late_reason = armed_base_late_entry_blocked(
            explosion_event,
            ict=trap_ict,
            alert=alert_dict,
        )
        if late_armed:
            return False, late_reason, meta

        peak_chase, peak_reason = post_peak_chase_blocked(explosion_event)
        if peak_chase:
            from app.engines.with_day_waivers import with_day_chase_waiver

            wd_ok, wd_meta = with_day_chase_waiver(
                sym, candidate.side, snap, reason=peak_reason or "",
            )
            if not wd_ok:
                from app.engines.trend_day_atm_call_waiver import apply_waiver as _trend_day_waiver

                _trend_day_selected = []
                if not _trend_day_waiver(
                    sym, candidate.side, candidate.strike, snap,
                    reason=peak_reason or "", stage="pretrade", event=explosion_event,
                    sink=_trend_day_selected,
                ):
                    return False, peak_reason, meta
                meta["trendDayAtmCallWaiver"] = _trend_day_selected[-1]
                from app.engines import trend_day_atm_call_waiver as _tdw
                from app.engines.shadow_context import quiet as _tdw_quiet

                if _tdw._attempt.get() is None and not _tdw_quiet():
                    candidate.pretrade_meta = {
                        **dict(getattr(candidate, "pretrade_meta", None) or {}),
                        _tdw.CONTEXT_KEY: _trend_day_selected[-1],
                    }
            else:
                meta["withDayChaseWaiver"] = wd_meta

        from app.engines.premium_spike_dump_guard import post_spike_premium_dump_blocked

        dump_blocked, dump_reason, dump_meta = post_spike_premium_dump_blocked(
            explosion_event,
            alert=alert_dict,
        )
        meta["premiumSpikeDump"] = dump_meta
        if dump_blocked:
            return False, dump_reason, meta

        from app.engines.live_entry_score import live_entry_score_blocks_entry

        live_blocked, live_reason, live_meta = live_entry_score_blocks_entry(
            candidate, snap,
        )
        meta["liveEntryScore"] = live_meta
        for _k in ("controlledChaseTier", "localMovePct", "premiumChaseBlock"):
            if _k in live_meta:
                meta[_k] = live_meta[_k]
        if live_blocked:
            return False, live_reason, meta

        trap_block, trap_reason, trap_meta = detect_fake_explosion_trap(
            candidate, snap, state=state, ict=trap_ict,
        )
        meta.update(trap_meta)
        if trap_block or trap_meta.get("action") == "block":
            from app.engines.building_ftv_gates import (
                building_rip_bypasses_fake_trap,
                top_must_take_bypasses_fake_trap,
            )
            from app.engines.elite_never_block import elite_must_take_bypass_allowed

            must_take = elite_must_take_bypass_allowed(
                event=explosion_event,
                candidate=candidate,
                alert=getattr(candidate, "alert", None),
                snap=snap,
                ict=trap_ict,
            )
            if not building_rip_bypasses_fake_trap(candidate=candidate) and not (
                top_must_take_bypasses_fake_trap(
                    must_take=must_take,
                    candidate=candidate,
                    snap=snap,
                )
            ):
                return False, trap_reason, meta

        from app.engines.chop_live_guards import armed_base_shallow_launch_blocked

        armed_blocked, armed_reason, armed_meta = armed_base_shallow_launch_blocked(
            candidate, snap,
        )
        if armed_blocked:
            meta.update(armed_meta)
            return False, armed_reason, meta

    if getattr(candidate, "mode", "") == "explosion" and explosion_event is not None:
        from app.engines.morning_premium_capture import premium_led_explosion_bypass

        premium_bypass = premium_led_explosion_bypass(
            explosion_event,
            snap.spotChart,
            (snap.breadth.bias if snap.breadth else "NEUTRAL"),
            snap=snap,
        )

    dir_blocked, dir_reason = check_directional_side_lock(
        sym, candidate.side, snap, tier=tier, premium_led_bypass=premium_bypass or all_in,
        candidate=candidate, state=state,
    )
    if not all_in and dir_blocked:
        return False, dir_reason, meta

    from app.engines.whipsaw_guards import check_whipsaw_candidate

    if settings.whipsaw_guards_enabled and not all_in:
        ws_ok, ws_reason, ws_meta = check_whipsaw_candidate(candidate, state, snap_map)
        meta.update(ws_meta)
        if not ws_ok:
            return False, ws_reason, meta

    from app.engines.confidence_hold import high_confidence_reentry_blocked

    hc_blocked, hc_reason = high_confidence_reentry_blocked(
        candidate.symbol,
        candidate.side,
        candidate.strike,
        float(getattr(candidate, "score", 0) or 0),
    )
    if not all_in and hc_blocked:
        return False, hc_reason, meta

    from app.engines.moneyness import atm_itm_entry_allows, moneyness_allows

    alert_d = (
        candidate.alert if isinstance(getattr(candidate, "alert", None), dict) else None
    )
    hard_mn_ok, hard_mn_reason, hard_mn_meta = atm_itm_entry_allows(
        candidate.side,
        candidate.strike,
        snap,
        alert=alert_d,
    )
    meta.update(hard_mn_meta)
    if not hard_mn_ok:
        return False, hard_mn_reason, meta

    if not all_in:
        mn_ok, mn_reason, mn_meta = moneyness_allows(
            candidate.side,
            candidate.strike,
            snap,
            mode=str(getattr(candidate, "mode", "scalp")),
            candidate_score=float(getattr(candidate, "score", 0) or 0),
            snapshots=snap_map,
            state=state,
            candidate=candidate,
        )
        meta.update(mn_meta)
        if not mn_ok:
            return False, mn_reason, meta

    from app.engines.expiry_day_guards import check_expiry_candidate, expiry_min_rank_score
    from app.engines.bad_day_routing import check_bad_day_candidate

    if not all_in:
        from app.engines.worst_day_itm_fade import (
            dead_zone_allows_candidate,
            worst_day_defensive_session_active,
        )

        if worst_day_defensive_session_active(state, snap_map):
            dz_ok, dz_reason = dead_zone_allows_candidate(candidate)
            if not dz_ok:
                return False, dz_reason, meta

        bd_ok, bd_reason, bd_meta = check_bad_day_candidate(candidate, state, snap_map)
        meta.update(bd_meta)
        if not bd_ok:
            return False, bd_reason, meta

        from app.engines.worst_day_guard import worst_day_allows_candidate

        wd_ok, wd_reason, wd_meta = worst_day_allows_candidate(candidate, state, snap_map)
        meta.update(wd_meta)
        if not wd_ok:
            return False, wd_reason, meta

        ex_ok, ex_reason, ex_meta = check_expiry_candidate(candidate, state, snap_map)
        meta.update(ex_meta)
        if not ex_ok:
            return False, ex_reason, meta
    elif all_in:
        meta["expiryCheckSkipped"] = "extreme_all_in"

    from app.engines.expiry_day_guards import (
        expiry_pm_itm_quick_active,
        is_symbol_expiry_day,
    )

    if not all_in:
        expiry_floor = expiry_min_rank_score(state, snap_map)
        min_rank = max(settings.pretrade_min_rank_score, expiry_floor)
        mode = getattr(candidate, "mode", "")
        from app.engines.aligned_explosion_bypass import expiry_aligned_explosion_trade_allowed

        expiry_aligned = (
            mode == "explosion"
            and expiry_aligned_explosion_trade_allowed(candidate, snap)[0]
        )
        if mode == "quick_sideways":
            if expiry_pm_itm_quick_active(snap, state, snap_map):
                min_rank = min(min_rank, settings.expiry_pm_itm_min_rank_score)
            elif not is_symbol_expiry_day(snap):
                min_rank = min(min_rank, settings.quick_sideways_min_rank_score)
        elif mode == "slow_bounce":
            min_rank = min(
                min_rank,
                settings.quick_sideways_slow_bounce_min_rank_score,
                settings.expiry_pm_itm_min_rank_score,
            )
        elif mode == "worst_day_itm_fade":
            min_rank = min(min_rank, settings.worst_day_itm_fade_min_rank)
        elif mode == "quick_sideways" and (getattr(candidate, "pretrade_meta", None) or {}).get("worstDayQuick"):
            min_rank = min(min_rank, settings.worst_day_quick_min_rank)
        from app.engines.early_catch_gates import early_catch_pretrade_min_rank

        early_rank = early_catch_pretrade_min_rank(candidate, settings=settings)
        if early_rank is not None:
            min_rank = min(min_rank, early_rank)
        if not expiry_aligned and candidate.score < min_rank:
            return False, f"pretrade_rank_below_{min_rank:.0f}", meta

    side_val = candidate.side.value if isinstance(candidate.side, Side) else str(candidate.side).upper()

    from app.engines.aligned_side_guard import breadth_hard_blocks_side
    from app.engines.symbol_cooldown import side_aligned_with_breadth

    bias = (snap.breadth.bias if snap.breadth else "NEUTRAL") or "NEUTRAL"
    if not all_in:
        hard_blocked, hard_reason = breadth_hard_blocks_side(
            candidate.side, bias, candidate=candidate, snap=snap,
        )
        if hard_blocked:
            return False, hard_reason, meta

    trade_score = candidate_trade_score(candidate)

    if not premium_bypass:
        explosion_event = getattr(candidate, "explosion_event", None)
        if getattr(candidate, "mode", "") == "explosion" and explosion_event is not None:
            from app.engines.morning_premium_capture import premium_led_explosion_bypass

            premium_bypass = premium_led_explosion_bypass(
                explosion_event,
                snap.spotChart,
                (snap.breadth.bias if snap.breadth else "NEUTRAL"),
                snap=snap,
            )

    if all_in or high_mover:
        if all_in:
            from app.engines.explosion_entry_guards import check_all_in_moneyness_cap

            cap_ok, cap_reason, cap_meta = check_all_in_moneyness_cap(
                candidate.side, float(candidate.strike), snap,
            )
            meta.update(cap_meta)
            if not cap_ok:
                return False, cap_reason, meta
        meta["pretradePassed"] = True
        if all_in:
            meta["extremeAllInBypass"] = True
        return True, "extreme_all_in_bypass" if all_in else "high_mover_elite_bypass", meta

    if not side_aligned_with_breadth(side_val, snap.breadth.bias) and not premium_bypass:
        counter_floor = settings.counter_breadth_min_score
        from app.engines.morning_premium_capture import premium_led_entry_allowed

        if premium_led_entry_allowed(candidate.side, snap):
            counter_floor = min(counter_floor, settings.premium_led_counter_breadth_min_score)
        if trade_score < counter_floor:
            return False, "pretrade_counter_breadth", meta

    from app.engines.expiry_day_guards import expiry_pm_itm_chart_bypass_allowed
    from app.engines.aligned_explosion_bypass import expiry_chart_bypass_for_candidate
    from app.engines.spot_direction import chart_blocks_side

    breadth_bypass = expiry_pm_itm_chart_bypass_allowed(
        candidate.side, snap,
        mode=str(getattr(candidate, "mode", "")),
        state=state, snapshots=snap_map,
    )
    expiry_chart_bypass = expiry_chart_bypass_for_candidate(candidate, snap)
    from app.engines.local_base_chart_bypass import local_base_ichimoku_bypass_for_snap

    local_ichi_bypass = local_base_ichimoku_bypass_for_snap(
        candidate.side,
        snap,
        explosion_event=getattr(candidate, "explosion_event", None),
    )
    if local_ichi_bypass:
        meta["localBaseIchimokuBypass"] = True
    from app.engines.pad_lane_capture import pad_lane_turnaround_chart_bypass_for_snap

    pad_lane_chart_bypass = pad_lane_turnaround_chart_bypass_for_snap(
        candidate.side,
        snap,
        explosion_event=getattr(candidate, "explosion_event", None),
        alert=(
            candidate.alert
            if isinstance(getattr(candidate, "alert", None), dict)
            else None
        ),
    )
    if pad_lane_chart_bypass:
        meta["padLaneChartBypass"] = True
    from app.engines.ftv_candlestick_confirm import ftv_candlestick_bypass_for_snap

    candlestick_bypass = ftv_candlestick_bypass_for_snap(
        candidate.side,
        snap,
        explosion_event=getattr(candidate, "explosion_event", None),
        alert=(
            candidate.alert
            if isinstance(getattr(candidate, "alert", None), dict)
            else None
        ),
    )
    if candlestick_bypass:
        meta["ftvCandlestickBypass"] = True
    armed_base_chart_bypass = False
    if (
        getattr(candidate, "mode", "") == "explosion"
        and getattr(candidate, "explosion_event", None) is not None
    ):
        from app.engines.ict_breakout_monitor import first_lift_entry_readiness

        armed_ready, armed_reason = first_lift_entry_readiness(
            snap=snap,
            event=candidate.explosion_event,
            alert=(
                candidate.alert
                if isinstance(getattr(candidate, "alert", None), dict)
                else None
            ),
        )
        armed_base_chart_bypass = bool(
            armed_ready
            and armed_reason in (
                "armed_base_option_led_ready",
                "elite_base_ready_s_preauthorized",
                "building_rip_bullish_ready",
                "building_local_base_lift_ready",
                "v_rip_session_low_ready",
                "fast_bullish_local_base_ready",
                "slow_grind_sudden_lift_ready",
                "slow_grind_armed_trough_ready",
                "slow_grind_consolidation_base_ready",
                "fast_bullish_local_base_ready",
                "squeeze_release_ready",
                "index_led_option_lag_ready",
                "stealth_cvd_coil_ready",
                "micro_pullback_retest_ready",
                "premium_fvg_pad_ready",
                "double_dip_vbase_ready",
                "early_radar_pad_ready",
            )
        )
        if armed_base_chart_bypass:
            meta["armedBaseChartBypass"] = True
    alert_d = (
        candidate.alert if isinstance(getattr(candidate, "alert", None), dict) else None
    )
    from app.engines.spot_direction import index_trough_momentum_turn

    index_trough_bypass = bool(
        alert_d
        and (
            alert_d.get("ictIndexConfirmedLocalBase")
            or alert_d.get("indexConfirmedLocalBase")
        )
    )
    if not index_trough_bypass and snap.spotChart is not None:
        index_trough_bypass = index_trough_momentum_turn(
            candidate.side, snap.spotChart,
        )
    if index_trough_bypass:
        meta["indexTroughChartBypass"] = True
    from app.engines.index_lift_turn_guards import index_v_recovery_for_side

    v_recovery_bypass, v_recovery_meta = index_v_recovery_for_side(
        getattr(candidate, "symbol", "") or getattr(snap, "symbol", ""),
        candidate.side,
        snap,
        enabled_key="chart_live_v_recovery_bypass_enabled",
    )
    if v_recovery_bypass:
        meta["indexVRecoveryChartBypass"] = v_recovery_meta
    chart_kwargs: dict[str, Any] = dict(
        trade_score=trade_score,
        breadth_aligned_bypass=breadth_bypass,
        premium_led_bypass=premium_bypass or local_ichi_bypass or pad_lane_chart_bypass or candlestick_bypass,
        expiry_explosion_bypass=expiry_chart_bypass,
        strict_first_lift_bypass=armed_base_chart_bypass or pad_lane_chart_bypass,
        index_trough_bypass=index_trough_bypass,
        index_turn_bypass=v_recovery_bypass,
    )
    blocked_chart, chart_reason = chart_blocks_side(
        candidate.side, snap.spotChart, **chart_kwargs,
    )
    try:
        from app.engines.index_turn_lift_shadow import enabled as _lift_shadow_on, note_candidate

        if _lift_shadow_on() and (
            (v_recovery_bypass and not blocked_chart)
            or (blocked_chart and (v_recovery_meta or {}).get("vRecoveryWouldWaive"))
        ):
            alt_blocked, alt_reason = chart_blocks_side(
                candidate.side, snap.spotChart,
                **{**chart_kwargs, "index_turn_bypass": not v_recovery_bypass},
            )
            note_candidate(
                "chart_pretrade",
                candidate,
                lifted=bool(v_recovery_bypass and alt_blocked),
                would_lift=bool(not v_recovery_bypass and not alt_blocked),
                meta=v_recovery_meta,
                blocked_reason=f"pretrade_{alt_reason if v_recovery_bypass else chart_reason}",
            )
    except Exception:  # pragma: no cover - shadow must never break trading
        pass
    if blocked_chart:
        meta["chartDirection"] = snap.spotChart.direction if snap.spotChart else "NEUTRAL"
        return False, f"pretrade_{chart_reason}", meta

    sym_stats = compute_symbol_stats(trades)
    meta["symbolStats"] = {k: asdict(v) for k, v in sym_stats.items()}

    from app.engines.aligned_explosion_bypass import expiry_aligned_pretrade_soft_bypass

    expiry_soft_bypass = expiry_aligned_pretrade_soft_bypass(candidate, snap)

    st = sym_stats.get(candidate.symbol.upper())
    if st and st.trades >= settings.pretrade_min_symbol_trades_for_stats:
        meta["symbolPf"] = st.profit_factor
        meta["symbolNetInr"] = st.net_pnl_inr
        if st.profit_factor < settings.pretrade_block_symbol_pf_below and not expiry_soft_bypass:
            return False, f"pretrade_symbol_pf_{st.profit_factor:.2f}", meta
        if st.net_pnl_inr <= settings.pretrade_block_symbol_net_inr_below and not expiry_soft_bypass:
            return False, f"pretrade_symbol_net_{st.net_pnl_inr:.0f}", meta

    similar = [
        t for t in trades
        if t.symbol == candidate.symbol.upper() and t.side == side_val
    ][-settings.pretrade_similar_side_lookback:]
    if len(similar) >= settings.pretrade_similar_side_min_trades:
        sim_pf = round(_profit_factor(similar), 2)
        meta["similarSidePf"] = sim_pf
        meta["similarSideTrades"] = len(similar)
        if sim_pf < settings.pretrade_block_similar_pf_below and not expiry_soft_bypass:
            return False, f"pretrade_similar_pf_{sim_pf:.2f}", meta

    meta["pretradePassed"] = True
    meta["indexRankBonus"] = index_rank_from_backtest(sym_stats).get(candidate.symbol.upper(), 0)
    return True, "ok", meta


def filter_candidates_pretrade(
    candidates: list[Any],
    state: AutoTraderState,
    snapshots: dict[str, SymbolSnapshot],
) -> list[Any]:
    """Drop candidates that fail session backtest / controlled gates."""
    _ = snapshots
    if not candidates:
        return []
    session_trades = collect_session_trades(state)
    viable: list[Any] = []
    for c in candidates:
        ok, reason, meta = validate_candidate(c, state, session_trades, snapshots)
        prior_meta = dict(getattr(c, "pretrade_meta", None) or {})
        if ok:
            c.pretrade_meta = {**prior_meta, **meta}
            viable.append(c)
        else:
            c.pretrade_meta = {
                **prior_meta,
                **meta,
                "pretradePassed": False,
                "pretradeBlock": reason,
            }
    return viable


def backtest_session_summary(trades: list[TradeRecord]) -> dict[str, Any]:
    """Summary for CLI / API — which index would be preferred today."""
    stats = compute_symbol_stats(trades)
    ranks = index_rank_from_backtest(stats)
    return {
        "tradeCount": len(trades),
        "symbolStats": {k: asdict(v) for k, v in stats.items()},
        "indexRankAdjustments": ranks,
        "recommendedIndex": max(ranks, key=ranks.get) if ranks else None,
    }
