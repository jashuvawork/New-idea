"""Chop-day guardrails — Jun 25 playbook for RANGE_BOUND / NEUTRAL sessions."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any, Optional
from zoneinfo import ZoneInfo

from app.config import get_settings
from app.models.schemas import AutoTraderState, SymbolSnapshot
from app.services.upstox import get_market_phase

IST = ZoneInfo("Asia/Kolkata")

_session_loss_streak: int = 0
_pause_until: Optional[datetime] = None
_large_loss_pause_until: Optional[datetime] = None
_session_date: Optional[str] = None


def _reset_session_if_new_day() -> None:
    global _session_loss_streak, _pause_until, _large_loss_pause_until, _session_date
    today = datetime.now(IST).strftime("%Y-%m-%d")
    if _session_date != today:
        _session_date = today
        _session_loss_streak = 0
        _pause_until = None
        _large_loss_pause_until = None


def record_session_trade_close(pnl_inr: float, *, at: Optional[datetime] = None) -> None:
    """Global loss streak — pause new entries after N consecutive losses or one large hit."""
    global _session_loss_streak, _pause_until, _large_loss_pause_until
    settings = get_settings()
    if not settings.chop_day_guards_enabled or not getattr(
        settings, "session_loss_pause_enabled", False
    ):
        return
    _reset_session_if_new_day()
    now = at or datetime.now(IST)
    if pnl_inr <= -settings.session_large_loss_pause_inr:
        _large_loss_pause_until = now + timedelta(seconds=settings.session_large_loss_pause_seconds)
    if pnl_inr < -50:
        _session_loss_streak += 1
        if _session_loss_streak >= settings.loss_streak_pause_count:
            _pause_until = now + timedelta(seconds=settings.loss_streak_pause_seconds)
    elif pnl_inr > 50:
        _session_loss_streak = 0


def session_pause_active() -> tuple[bool, str]:
    settings = get_settings()
    if not settings.chop_day_guards_enabled or not getattr(
        settings, "session_loss_pause_enabled", False
    ):
        return False, "ok"
    _reset_session_if_new_day()
    now = datetime.now(IST)
    if _large_loss_pause_until is not None:
        until = (
            _large_loss_pause_until
            if _large_loss_pause_until.tzinfo
            else _large_loss_pause_until.replace(tzinfo=IST)
        )
        if now < until.astimezone(IST):
            secs = int((until.astimezone(IST) - now).total_seconds())
            return True, f"large_loss_pause_{secs}s"
    if _pause_until is None:
        return False, "ok"
    until = _pause_until if _pause_until.tzinfo else _pause_until.replace(tzinfo=IST)
    if now < until.astimezone(IST):
        secs = int((until.astimezone(IST) - now).total_seconds())
        return True, f"loss_streak_pause_{secs}s"
    return False, "ok"


def loss_streak_elite_bypass_tiers() -> set[str]:
    settings = get_settings()
    raw = str(getattr(settings, "loss_streak_elite_bypass_tiers_csv", "ELITE,EXPLODING") or "ELITE")
    return {t.strip().upper() for t in raw.split(",") if t.strip()}


def _alert_session_move(alert: dict[str, Any]) -> float:
    return max(
        float(alert.get("dailyMovePct") or alert.get("openPremiumMove") or 0),
        float(alert.get("peakMovePct") or 0),
    )


def _loss_streak_move_ok(
    move: float,
    min_move: float,
    max_move: float,
    *,
    flat_then_vertical: bool = False,
    base_relative_move: float = 0.0,
) -> bool:
    if min_move <= move <= max_move:
        return True
    # Confirmed flat→vertical base rip: accept on base-relative move so a fast
    # rip past the off-low ceiling can still lift the loss-streak pause.
    if flat_then_vertical and min_move <= float(base_relative_move or 0) <= max_move:
        return True
    return False


def _loss_streak_confidence_ok(
    alert: dict[str, Any],
    snap: Optional[SymbolSnapshot],
    side: str,
    min_chart_conf: float,
) -> bool:
    """Chart confidence, or ICT structure signals that stand in for conviction."""
    if bool(alert.get("ictMegaRip")) or bool(alert.get("ictFlatThenVertical")):
        return True
    if float(alert.get("ictScore") or 0) >= 70.0 and bool(alert.get("ictBreakout")):
        return True
    if snap is None or side not in ("CALL", "PUT"):
        return False
    try:
        from app.engines.chart_exit_levels import chart_trade_confidence
        from app.models.schemas import Side

        conf, _ = chart_trade_confidence(snap, Side(side))
        return float(conf or 0) >= min_chart_conf
    except Exception:
        return False


def alert_is_loss_streak_elite_bypass(
    alert: dict[str, Any],
    snap: Optional[SymbolSnapshot] = None,
    *,
    min_score_override: Optional[float] = None,
    allowed_tiers_override: Optional[frozenset[str]] = None,
) -> bool:
    """True for high-confidence ELITE / top explosive worth lifting session pause."""
    settings = get_settings()
    if not getattr(settings, "loss_streak_elite_bypass_enabled", True):
        return False
    tier = str(alert.get("tier") or "").upper()
    allowed_tiers = allowed_tiers_override or loss_streak_elite_bypass_tiers()
    if tier not in allowed_tiers:
        return False
    score = float(alert.get("explosionScore") or 0)
    min_score = float(
        min_score_override
        if min_score_override is not None
        else getattr(settings, "loss_streak_elite_bypass_min_score", 90.0) or 90.0
    )
    if score < min_score:
        return False
    # EXPLODING needs ICT structure confirmation — bare EXPLODING is not "top explosive".
    if tier != "ELITE" and not (
        bool(alert.get("ictFlatThenVertical"))
        or bool(alert.get("ictMegaRip"))
        or (bool(alert.get("ictBreakout")) and float(alert.get("ictScore") or 0) >= 70.0)
    ):
        return False
    move = _alert_session_move(alert)
    min_move = float(getattr(settings, "loss_streak_elite_bypass_min_move_pct", 28.0) or 28.0)
    max_move = float(getattr(settings, "loss_streak_elite_bypass_max_move_pct", 70.0) or 70.0)
    if not _loss_streak_move_ok(
        move,
        min_move,
        max_move,
        flat_then_vertical=bool(alert.get("ictFlatThenVertical")),
        base_relative_move=float(alert.get("ictBaseRelativeMovePct") or 0),
    ):
        return False
    side = str(alert.get("side") or "").upper()
    min_conf = float(
        getattr(settings, "loss_streak_elite_bypass_min_chart_confidence", 56.9) or 56.9
    )
    if not _loss_streak_confidence_ok(alert, snap, side, min_conf):
        return False
    if snap is not None and snap.spotChart and side in ("CALL", "PUT"):
        from app.engines.spot_direction import side_aligned_with_chart

        if not side_aligned_with_chart(side, snap.spotChart):
            breadth = str(snap.breadth.bias if snap.breadth else "NEUTRAL").upper()
            if not (
                (side == "CALL" and breadth == "BULLISH")
                or (side == "PUT" and breadth == "BEARISH")
            ):
                return False
    return True


def snapshots_have_loss_streak_elite_bypass(
    snapshots: dict[str, SymbolSnapshot],
    *,
    min_score_override: Optional[float] = None,
    allowed_tiers_override: Optional[frozenset[str]] = None,
) -> bool:
    for snap in snapshots.values():
        if not snap.dataAvailable:
            continue
        for alert in snap.explosionAlerts or []:
            if alert_is_loss_streak_elite_bypass(
                alert,
                snap,
                min_score_override=min_score_override,
                allowed_tiers_override=allowed_tiers_override,
            ):
                return True
    return False


def is_loss_streak_elite_bypass_candidate(
    candidate: Any,
    *,
    snapshots: Optional[dict[str, SymbolSnapshot]] = None,
) -> bool:
    """Per-candidate gate when loss-streak pause is lifted for elite-only entries."""
    settings = get_settings()
    if not getattr(settings, "loss_streak_elite_bypass_enabled", True):
        return False
    if str(getattr(candidate, "mode", "") or "") != "explosion":
        return False
    if snapshots is not None:
        return is_session_pause_elite_candidate(candidate, snapshots)

    min_score_override: Optional[float] = None
    allowed_tiers_override: Optional[frozenset[str]] = None
    alert = getattr(candidate, "alert", None) if isinstance(getattr(candidate, "alert", None), dict) else {}
    snap = getattr(candidate, "snap", None)
    if alert:
        enriched = dict(alert)
        if not enriched.get("tier"):
            enriched["tier"] = getattr(candidate, "tier", None)
        if not enriched.get("explosionScore"):
            enriched["explosionScore"] = getattr(candidate, "confidence", None) or getattr(
                candidate, "score", None
            )
        if not enriched.get("side"):
            side = getattr(candidate, "side", None)
            enriched["side"] = side.value if hasattr(side, "value") else side
        return alert_is_loss_streak_elite_bypass(
            enriched,
            snap,
            min_score_override=min_score_override,
            allowed_tiers_override=allowed_tiers_override,
        )

    # Fallback when candidate has no alert payload.
    tier = str(getattr(candidate, "tier", "") or "").upper()
    tiers = allowed_tiers_override or loss_streak_elite_bypass_tiers()
    if tier not in tiers:
        return False
    score = float(getattr(candidate, "confidence", 0) or getattr(candidate, "score", 0) or 0)
    min_score = float(
        min_score_override
        if min_score_override is not None
        else getattr(settings, "loss_streak_elite_bypass_min_score", 90.0) or 90.0
    )
    if score < min_score:
        return False
    event = getattr(candidate, "explosion_event", None)
    move = 0.0
    flat = False
    base_rel = 0.0
    if event is not None:
        move = max(
            float(getattr(event, "daily_move_pct", 0) or 0),
            float(getattr(event, "peak_move_pct", 0) or 0),
        )
        try:
            from app.engines.ict_breakout_monitor import analyze_explosion_event_ict

            ict = analyze_explosion_event_ict(event, snap)
            flat = bool(ict.active and ict.flat_then_vertical)
            base_rel = float(ict.base_relative_move_pct or 0)
            if ict.mega_rip:
                flat = True
        except Exception:
            pass
    min_move = float(getattr(settings, "loss_streak_elite_bypass_min_move_pct", 28.0) or 28.0)
    max_move = float(getattr(settings, "loss_streak_elite_bypass_max_move_pct", 70.0) or 70.0)
    if not _loss_streak_move_ok(
        move, min_move, max_move, flat_then_vertical=flat, base_relative_move=base_rel,
    ):
        return False
    side_obj = getattr(candidate, "side", None)
    side = side_obj.value if hasattr(side_obj, "value") else str(side_obj or "").upper()
    min_conf = float(
        getattr(settings, "loss_streak_elite_bypass_min_chart_confidence", 56.9) or 56.9
    )
    synthetic = {
        "tier": tier,
        "explosionScore": score,
        "side": side,
        "ictFlatThenVertical": flat,
        "ictMegaRip": False,
        "ictBreakout": flat,
        "ictScore": 80.0 if flat else 0.0,
        "dailyMovePct": move,
        "ictBaseRelativeMovePct": base_rel,
    }
    return _loss_streak_confidence_ok(synthetic, snap, side, min_conf)


def _day_type_elite_bypass_from_snapshots(
    snapshots: dict[str, SymbolSnapshot],
) -> tuple[str, dict[str, Any]]:
    day_mode = resolve_session_day_mode(snapshots)
    from app.engines.day_type_grade_policy import large_loss_pause_bypass_for_day_mode

    policy = large_loss_pause_bypass_for_day_mode(day_mode)
    return day_mode, policy


def snapshots_have_day_type_elite_bypass(
    snapshots: dict[str, SymbolSnapshot],
) -> tuple[bool, str, dict[str, Any]]:
    """Day-type elite radar check shared by loss-streak and large-loss pause lifts."""
    day_mode, policy = _day_type_elite_bypass_from_snapshots(snapshots)
    meta: dict[str, Any] = {"dayMode": day_mode, **policy}
    if not policy.get("allowed"):
        return False, str(policy.get("reason") or "session_pause_day_blocked"), meta

    min_score = policy.get("minScore")
    tiers_raw = policy.get("tiersCsv") or "ELITE,EXPLODING"
    tiers = frozenset(t.strip().upper() for t in str(tiers_raw).split(",") if t.strip())
    if snapshots_have_loss_streak_elite_bypass(
        snapshots,
        min_score_override=float(min_score) if min_score is not None else None,
        allowed_tiers_override=tiers,
    ):
        return True, "session_pause_elite_bypass", meta
    return False, "session_pause_no_elite_on_radar", meta


def resolve_session_day_mode(snapshots: dict[str, SymbolSnapshot]) -> str:
    """Current session day mode from live snapshots (matches UI dayMode badge)."""
    from app.engines.expiry_day_guards import is_expiry_session, predict_worst_expiry_day

    chop = is_chop_session(snapshots)
    momentum = in_momentum_rally_window()
    before_primary = before_primary_window()
    breadth = _symbol_breadth_summary(snapshots)
    expiry_active = is_expiry_session(snapshots)
    expiry_worst = False
    if expiry_active:
        expiry_worst, _, _ = predict_worst_expiry_day(AutoTraderState(), snapshots)
    mode, _, _ = _day_mode_label(
        chop,
        momentum,
        breadth,
        before_primary,
        expiry=expiry_active,
        expiry_worst=expiry_worst,
    )
    return mode


def large_loss_pause_bypass_allowed(
    snapshots: dict[str, SymbolSnapshot],
) -> tuple[bool, str, dict[str, Any]]:
    """
    Day-type aware large-loss pause bypass — all sessions except blocked modes.

    Fast/directional days: ELITE/EXPLODING at standard elite-bypass bar.
    CHOP DAY / CHOP (PRE-10): stricter — ELITE only, higher min score.
    EXPIRY WORST: never bypass.
    """
    settings = get_settings()
    if not bool(getattr(settings, "session_large_loss_pause_bypass_enabled", True)):
        return False, "large_loss_pause_bypass_disabled", {}
    if not getattr(settings, "loss_streak_elite_bypass_enabled", True):
        return False, "loss_streak_elite_bypass_disabled", {}

    ok, reason, meta = snapshots_have_day_type_elite_bypass(snapshots)
    if ok:
        return True, "large_loss_pause_bypass", meta
    reject = (
        "large_loss_pause_no_elite_on_radar"
        if reason == "session_pause_no_elite_on_radar"
        else reason
    )
    return False, reject, meta


def is_session_pause_elite_candidate(
    candidate: Any,
    snapshots: dict[str, SymbolSnapshot],
) -> bool:
    """Per-candidate gate when session pause is lifted — day-type bar."""
    if str(getattr(candidate, "mode", "") or "") != "explosion":
        return False
    _, policy = _day_type_elite_bypass_from_snapshots(snapshots)
    if not policy.get("allowed"):
        return False
    min_score = policy.get("minScore")
    tiers_raw = policy.get("tiersCsv") or "ELITE,EXPLODING"
    tiers = frozenset(t.strip().upper() for t in str(tiers_raw).split(",") if t.strip())
    alert = getattr(candidate, "alert", None) if isinstance(getattr(candidate, "alert", None), dict) else {}
    snap = getattr(candidate, "snap", None)
    if alert:
        enriched = dict(alert)
        if not enriched.get("tier"):
            enriched["tier"] = getattr(candidate, "tier", None)
        if not enriched.get("explosionScore"):
            enriched["explosionScore"] = getattr(candidate, "confidence", None) or getattr(
                candidate, "score", None
            )
        if not enriched.get("side"):
            side = getattr(candidate, "side", None)
            enriched["side"] = side.value if hasattr(side, "value") else side
        return alert_is_loss_streak_elite_bypass(
            enriched,
            snap,
            min_score_override=float(min_score) if min_score is not None else None,
            allowed_tiers_override=tiers,
        )

    tier = str(getattr(candidate, "tier", "") or "").upper()
    if tier not in tiers:
        return False
    score = float(getattr(candidate, "confidence", 0) or getattr(candidate, "score", 0) or 0)
    if score < float(min_score or 90.0):
        return False
    event = getattr(candidate, "explosion_event", None)
    move = 0.0
    flat = False
    base_rel = 0.0
    if event is not None:
        move = max(
            float(getattr(event, "daily_move_pct", 0) or 0),
            float(getattr(event, "peak_move_pct", 0) or 0),
        )
        try:
            from app.engines.ict_breakout_monitor import analyze_explosion_event_ict

            ict = analyze_explosion_event_ict(event, snap)
            flat = bool(ict.active and ict.flat_then_vertical)
            base_rel = float(ict.base_relative_move_pct or 0)
            if ict.mega_rip:
                flat = True
        except Exception:
            pass
    settings = get_settings()
    min_move = float(getattr(settings, "loss_streak_elite_bypass_min_move_pct", 28.0) or 28.0)
    max_move = float(getattr(settings, "loss_streak_elite_bypass_max_move_pct", 70.0) or 70.0)
    if not _loss_streak_move_ok(
        move, min_move, max_move, flat_then_vertical=flat, base_relative_move=base_rel,
    ):
        return False
    side_obj = getattr(candidate, "side", None)
    side = side_obj.value if hasattr(side_obj, "value") else str(side_obj or "").upper()
    min_conf = float(
        getattr(settings, "loss_streak_elite_bypass_min_chart_confidence", 56.9) or 56.9
    )
    synthetic = {
        "tier": tier,
        "explosionScore": score,
        "side": side,
        "ictFlatThenVertical": flat,
        "ictMegaRip": False,
        "ictBreakout": flat,
        "ictScore": 80.0 if flat else 0.0,
        "dailyMovePct": move,
        "ictBaseRelativeMovePct": base_rel,
    }
    return _loss_streak_confidence_ok(synthetic, snap, side, min_conf)


def is_large_loss_pause_elite_candidate(
    candidate: Any,
    snapshots: dict[str, SymbolSnapshot],
) -> bool:
    """Per-candidate gate when large-loss pause is lifted — day-type bar."""
    return is_session_pause_elite_candidate(candidate, snapshots)


def resolve_session_entry_pause(
    snapshots: Optional[dict[str, SymbolSnapshot]] = None,
) -> tuple[bool, str, dict[str, Any]]:
    """
    Entry-gate pause resolver.

    large_loss_pause lifts for day-type-aware ELITE/EXPLODING top moments (all sessions).
    loss_streak_pause uses the same elite-only entry restriction.
    """
    paused, reason = session_pause_active()
    meta: dict[str, Any] = {"rawPaused": paused, "rawReason": reason if paused else None}
    if not paused:
        return False, "ok", meta
    if reason.startswith("large_loss_pause"):
        if snapshots is not None:
            ok, bypass_reason, bypass_meta = large_loss_pause_bypass_allowed(snapshots)
            meta.update(bypass_meta)
            if ok:
                meta["lossStreakEliteOnly"] = True
                meta["largeLossPauseBypass"] = True
                return False, bypass_reason, meta
            meta["largeLossBypassReject"] = bypass_reason
        return True, reason, meta
    if not reason.startswith("loss_streak_pause"):
        return True, reason, meta
    if snapshots is None:
        return True, reason, meta
    settings = get_settings()
    if not getattr(settings, "loss_streak_elite_bypass_enabled", True):
        return True, reason, meta
    ok, bypass_reason, bypass_meta = snapshots_have_day_type_elite_bypass(snapshots)
    meta.update(bypass_meta)
    if ok:
        meta["lossStreakEliteOnly"] = True
        meta["lossStreakEliteBypass"] = True
        return False, "loss_streak_elite_bypass", meta
    meta["lossStreakBypassReject"] = bypass_reason
    return True, reason, meta


def reset_session_guards() -> None:
    global _session_loss_streak, _pause_until, _large_loss_pause_until, _session_date
    _session_loss_streak = 0
    _pause_until = None
    _large_loss_pause_until = None
    _session_date = None


def is_chop_session(snapshots: dict[str, SymbolSnapshot]) -> bool:
    """Majority NEUTRAL breadth or RANGE_BOUND regime → chop day rules."""
    settings = get_settings()
    if not settings.chop_day_guards_enabled:
        return False
    live = [s for s in snapshots.values() if s.dataAvailable]
    if not live:
        return False
    neutral = sum(1 for s in live if (s.breadth.bias or "NEUTRAL").upper() == "NEUTRAL")
    range_bound = sum(
        1 for s in live
        if str(s.regime.value if hasattr(s.regime, "value") else s.regime) == "RANGE_BOUND"
    )
    n = len(live)
    return neutral >= max(1, n // 2) or range_bound >= max(1, (2 * n) // 3)


def _minutes_now() -> int:
    from app.engines.replay_clock import ist_minutes_now

    return ist_minutes_now()


def before_primary_window() -> bool:
    settings = get_settings()
    start = settings.primary_window_start_hour * 60 + settings.primary_window_start_minute
    return _minutes_now() < start


def _day_modes_from_csv(csv: str) -> frozenset[str]:
    return frozenset(
        part.strip().upper()
        for part in str(csv or "").split(",")
        if part.strip()
    )


def _plain_chop_day_modes(settings: Any = None) -> frozenset[str]:
    settings = settings or get_settings()
    return _day_modes_from_csv(
        getattr(settings, "plain_chop_day_modes_csv", "CHOP DAY,CHOP (PRE-10)")
    )


def _chop_rally_day_modes(settings: Any = None) -> frozenset[str]:
    settings = settings or get_settings()
    return _day_modes_from_csv(
        getattr(settings, "chop_rally_day_modes_csv", "CHOP + RALLY,MOMENTUM RALLY")
    )


def plain_chop_afternoon_standdown_active(
    snapshots: dict[str, SymbolSnapshot],
    *,
    settings: Any = None,
) -> tuple[bool, str, dict[str, Any]]:
    """Block new entries on plain chop after cutoff (keeps CHOP+RALLY / momentum active)."""
    settings = settings or get_settings()
    meta: dict[str, Any] = {}
    if not bool(getattr(settings, "plain_chop_afternoon_standdown_enabled", True)):
        return False, "ok", meta
    if not settings.chop_day_guards_enabled:
        return False, "ok", meta
    mode = resolve_session_day_mode(snapshots).strip().upper()
    meta["dayMode"] = mode
    if mode not in _plain_chop_day_modes(settings):
        return False, "ok", meta
    after = int(
        getattr(settings, "plain_chop_afternoon_standdown_after_minute", 810) or 810
    )
    if _minutes_now() < after:
        return False, "ok", meta
    meta["standdownAfterMinute"] = after
    return True, "plain_chop_afternoon_standdown", meta


def index_session_sideways_read(
    candles_5m: list[Any] | None,
    spot: float = 0.0,
    *,
    now: Any = None,
) -> dict[str, Any] | None:
    """How far the index got from today's open vs how much it travelled (5m closes).

    efficiency = |price − open| / sum of 5m close-to-close moves since 09:15. A trending
    day keeps it well above 0.2; an index that swings up and down around its open sits
    near 0. Returns None when today's bars are missing.
    """
    from app.engines.index_candle_rollover import _candle_ts, _row_close, cash_session_candles

    rows = cash_session_candles(candles_5m, now)
    if not rows:
        return None
    rows = sorted(rows, key=lambda r: _candle_ts(r))
    first = rows[0]
    try:
        if isinstance(first, (list, tuple)) and len(first) >= 5:
            day_open = float(first[1] or 0)
        elif isinstance(first, dict):
            day_open = float(first.get("open") or first.get("o") or 0)
        else:
            day_open = 0.0
    except (TypeError, ValueError):
        day_open = 0.0
    closes = [c for c in (_row_close(r) for r in rows) if c > 0]
    if day_open <= 0 or not closes:
        return None
    price = float(spot or 0) or closes[-1]
    points = [day_open, *closes[:-1], price]
    path = sum(abs(b - a) for a, b in zip(points, points[1:]))
    move_pct = (price - day_open) / day_open * 100.0
    efficiency = abs(price - day_open) / path if path > 0 else 0.0
    return {
        "open": round(day_open, 2),
        "price": round(price, 2),
        "movePct": round(move_pct, 3),
        "efficiency": round(efficiency, 3),
        "bars": len(rows),
    }


def sideways_afternoon_standdown_active(
    snapshots: dict[str, SymbolSnapshot],
    *,
    settings: Any = None,
    candles_for: Any = None,
    now: Any = None,
) -> tuple[bool, str, dict[str, Any]]:
    """Stop new entries after the cutoff when every live index is stuck sideways.

    The breadth / regime chop read missed the sideways index days of Nov 25–Dec 14 (they
    were stamped TREND_EXPANSION), so the plain-chop stand-down never fired. This reads
    the index path itself. Side-agnostic: it blocks CALL and PUT entries alike.
    """
    settings = settings or get_settings()
    meta: dict[str, Any] = {}
    if not bool(getattr(settings, "sideways_afternoon_standdown_enabled", True)):
        return False, "ok", meta
    after = int(getattr(settings, "sideways_afternoon_standdown_after_minute", 780) or 780)
    if _minutes_now() < after:
        return False, "ok", meta
    max_eff = float(getattr(settings, "sideways_afternoon_max_efficiency", 0.15) or 0.15)
    max_move = float(getattr(settings, "sideways_afternoon_max_move_pct", 0.5) or 0.5)
    if candles_for is None:
        from app.engines.index_chart_candles import cached_snapshot_index_candles

        def candles_for(sym: str) -> list[Any]:
            return cached_snapshot_index_candles(sym, settings=settings)[0]

    live = [s for s in snapshots.values() if getattr(s, "dataAvailable", False)]
    if not live:
        return False, "ok", meta
    reads: dict[str, Any] = {}
    for snap in live:
        sym = str(snap.symbol or "").upper()
        try:
            read = index_session_sideways_read(
                candles_for(sym), float(getattr(snap, "spot", 0) or 0), now=now,
            )
        except Exception:
            read = None
        if read is None:
            meta["sidewaysIndex"] = {sym: "no_candles"}
            return False, "ok", meta  # unknown → never block
        reads[sym] = read
        if read["efficiency"] >= max_eff or abs(read["movePct"]) >= max_move:
            meta["sidewaysIndex"] = reads
            return False, "ok", meta
    meta.update({
        "sidewaysIndex": reads,
        "standdownAfterMinute": after,
        "maxEfficiency": max_eff,
        "maxMovePct": max_move,
    })
    return True, "sideways_index_afternoon_standdown", meta


def sideways_standdown_released(
    symbol: str, side: Any, settings: Any = None,
) -> tuple[bool, dict[str, Any]]:
    """Has ``symbol``'s index started to move the trade's way (CALL: up, PUT: down)?

    The afternoon pause judges the whole day since 09:15; this lets one index's side through
    when the last ``sideways_afternoon_release_seconds`` say the sideways day is ending.
    An unknown recent move (restart, feed gap) does not release.
    """
    settings = settings or get_settings()
    side_v = str(getattr(side, "value", side) or "").strip().upper()
    if side_v not in ("CALL", "PUT"):
        return False, {}
    try:
        need = float(
            getattr(settings, f"sideways_afternoon_release_{side_v.lower()}_move_pct", 0.0) or 0.0
        )
        seconds = float(
            getattr(settings, "sideways_afternoon_release_seconds", 900.0) or 900.0
        )
    except (TypeError, ValueError):
        return False, {}
    if need <= 0:
        return False, {"releaseNeedPct": 0.0}
    from app.engines.index_tick_helpers import index_net_move_pct

    read = index_net_move_pct(str(symbol or "").upper(), seconds)
    net = None if not read else float(read.get("netPct") or 0.0)
    signed = None if net is None else (net if side_v == "CALL" else -net)
    return signed is not None and signed >= need, {
        "releaseNeedPct": need,
        "releaseMovePct": None if signed is None else round(signed, 3),
    }


def sideways_standdown_released_legs(
    snapshots: dict[str, SymbolSnapshot], settings: Any = None,
) -> list[str]:
    """Released "NIFTY:CALL"-style legs among the sides that may open a trade."""
    from app.engines.entry_side_pause import allowed_entry_sides

    settings = settings or get_settings()
    return [
        f"{str(snap.symbol or '').upper()}:{side}"
        for snap in snapshots.values()
        if getattr(snap, "dataAvailable", False)
        for side in allowed_entry_sides(settings)
        if sideways_standdown_released(snap.symbol, side, settings)[0]
    ]


def sideways_standdown_blocks_leg(
    symbol: str,
    side: Any,
    snapshots: Optional[dict[str, SymbolSnapshot]],
    settings: Any = None,
) -> tuple[bool, str]:
    """(True, reason) when the afternoon sideways pause is on and this leg is not released."""
    settings = settings or get_settings()
    active, reason, _ = sideways_afternoon_standdown_active(snapshots or {}, settings=settings)
    if not active or sideways_standdown_released(symbol, side, settings)[0]:
        return False, ""
    return True, reason


def sideways_standdown_summary(settings: Any = None) -> dict[str, Any]:
    """Deployment status: the pause's settings and what releases each side."""
    settings = settings or get_settings()
    return {
        "enabled": bool(getattr(settings, "sideways_afternoon_standdown_enabled", True)),
        "afterMinute": int(getattr(settings, "sideways_afternoon_standdown_after_minute", 780) or 780),
        "releaseMovePct": {
            "CALL": float(getattr(settings, "sideways_afternoon_release_call_move_pct", 0.0) or 0.0),
            "PUT": float(getattr(settings, "sideways_afternoon_release_put_move_pct", 0.0) or 0.0),
        },
        "releaseSeconds": float(
            getattr(settings, "sideways_afternoon_release_seconds", 900.0) or 900.0
        ),
        "rule": "from the cutoff no new trade while every index is stuck sideways; an index's "
        "side is free again once that index moves the trade's way (0 = never)",
    }


def daily_trade_cap(state: AutoTraderState, snapshots: dict[str, SymbolSnapshot]) -> tuple[int, str]:
    """Max closed trades allowed today under chop / expiry rules."""
    from app.engines.expiry_day_guards import expiry_trade_cap, is_expiry_session

    if is_expiry_session(snapshots):
        return expiry_trade_cap(state, snapshots)

    settings = get_settings()
    if not settings.chop_day_guards_enabled or not is_chop_session(snapshots):
        return 999, "normal"
    mode = resolve_session_day_mode(snapshots).strip().upper()
    if mode in _chop_rally_day_modes(settings):
        return int(getattr(settings, "daily_max_trades_chop_rally", 10) or 10), "chop_rally"
    if before_primary_window():
        return settings.daily_max_trades_pre10_chop, "pre10_chop"
    return settings.daily_max_trades_chop, "chop_day"


def trades_cap_reached(state: AutoTraderState, snapshots: dict[str, SymbolSnapshot]) -> tuple[bool, str]:
    from app.engines.session_trade_integrity import real_session_closed_count

    cap, label = daily_trade_cap(state, snapshots)
    closed = real_session_closed_count(state)
    if closed >= cap:
        return True, f"daily_trade_cap_{closed}>={cap}_{label}"
    return False, "ok"


def resolve_daily_trade_cap(
    state: AutoTraderState,
    snapshots: dict[str, SymbolSnapshot],
) -> tuple[bool, str, dict[str, Any]]:
    """
    Hard daily trade-cap gate with elite-top lift on expiry_worst.

    When closed trades hit expiry_worst max (e.g. 3>=3) but an early-window
    ELITE / top EXPLODING is on radar, do not block the session — caller must
    restrict entries to those candidates only (meta dailyCapEliteOnly).
    """
    meta: dict[str, Any] = {}
    hit, reason = trades_cap_reached(state, snapshots)
    if not hit:
        return False, "ok", meta

    if "expiry_worst" not in reason:
        return True, reason, meta

    settings = get_settings()
    if not getattr(settings, "expiry_worst_day_elite_top_bypass_enabled", True):
        return True, reason, meta
    if not getattr(settings, "expiry_worst_day_elite_top_bypasses_trade_cap", True):
        return True, reason, meta

    from app.engines.top_signal_session_lift import snapshots_have_top_signal_session_lift

    if not snapshots_have_top_signal_session_lift(snapshots):
        return True, reason, meta

    meta["dailyCapEliteOnly"] = True
    meta["dailyCapEliteBypass"] = True
    meta["rawCapReason"] = reason
    return False, "daily_trade_cap_elite_bypass", meta


def in_momentum_rally_window() -> bool:
    """11:00–13:45 IST — premium expansion window (chart-style rallies)."""
    if get_market_phase() != "LIVE_MARKET":
        return False
    settings = get_settings()
    current = _minutes_now()
    start = settings.momentum_rally_start_hour * 60 + settings.momentum_rally_start_minute
    end = settings.momentum_rally_end_hour * 60 + settings.momentum_rally_end_minute
    return start <= current < end


def is_momentum_surge(
    velocity_pct: float = 0.0,
    volume_surge: float = 1.0,
    explosion_score: float = 0.0,
) -> bool:
    """Strong premium velocity / volume — bypass neutral-chop blocks."""
    settings = get_settings()
    if not settings.chop_day_guards_enabled:
        return False
    return (
        velocity_pct >= settings.momentum_bypass_velocity_pct
        or volume_surge >= settings.momentum_bypass_volume_surge
        or explosion_score >= settings.momentum_bypass_explosion_score
    )


def neutral_breadth_blocks_entry(
    breadth_bias: str,
    trade_score: float,
    velocity_pct: float = 0.0,
    *,
    explosion: bool = False,
    volume_surge: float = 1.0,
) -> tuple[bool, str]:
    """Block NEUTRAL chop unless score/velocity prove edge."""
    settings = get_settings()
    if not settings.chop_day_guards_enabled:
        return False, "ok"
    if (breadth_bias or "NEUTRAL").upper() != "NEUTRAL":
        return False, "ok"
    if is_momentum_surge(velocity_pct, volume_surge, trade_score if explosion else 0):
        return False, "ok"
    min_score = settings.neutral_breadth_min_score
    if explosion and velocity_pct >= settings.explosion_early_velocity_3s:
        min_score = min(min_score, settings.neutral_breadth_explosion_min_score)
    if trade_score >= min_score:
        return False, "ok"
    return True, f"neutral_breadth_score_below_{min_score}"


def symbol_rank_adjustment(symbol: str, chop: bool) -> float:
    settings = get_settings()
    if not settings.chop_day_guards_enabled or not chop:
        return 0.0
    sym = symbol.upper()
    if sym == "SENSEX":
        return settings.sensex_rank_bonus
    if sym == "NIFTY":
        return -settings.nifty_rank_penalty_chop
    return 0.0


def min_rank_for_entry(chop: bool, snapshots: Optional[dict] = None) -> float:
    settings = get_settings()
    from app.engines.session_timing import in_open_caution_window

    if in_open_caution_window():
        if settings.index_momentum_enabled and snapshots:
            from app.engines.market_momentum import any_index_moment_active
            if any_index_moment_active(snapshots):
                return settings.open_caution_moment_min_rank
        return settings.open_caution_min_rank_score
    if chop and before_primary_window():
        return settings.pre10_chop_min_rank_score
    return 0.0


def apply_tiered_lot_cap(
    lots: int,
    rank_score: float,
    breadth_aligned: bool,
    symbol: str,
    *,
    velocity_pct: float = 0.0,
    volume_surge: float = 1.0,
) -> int:
    """Block weak setups; otherwise keep capital-max lots (85% cap sizing)."""
    settings = get_settings()
    if not settings.chop_day_guards_enabled:
        return lots

    min_rank = settings.chop_lots_min_rank
    momentum = is_momentum_surge(velocity_pct, volume_surge, 0.0)
    if rank_score < min_rank and not momentum:
        return 0

    return lots


def _symbol_breadth_summary(snapshots: dict[str, SymbolSnapshot]) -> dict[str, dict]:
    out: dict[str, dict] = {}
    for sym, snap in snapshots.items():
        if not snap.dataAvailable:
            continue
        regime = str(snap.regime.value if hasattr(snap.regime, "value") else snap.regime)
        out[sym.upper()] = {
            "bias": (snap.breadth.bias or "NEUTRAL").upper(),
            "score": round(float(snap.breadth.score or 50), 1),
            "aligned": bool(snap.breadth.aligned),
            "regime": regime,
        }
    return out


def _day_mode_label(
    chop: bool,
    momentum: bool,
    breadth: dict[str, dict],
    before_primary: bool,
    expiry: bool = False,
    expiry_worst: bool = False,
) -> tuple[str, str, str]:
    """Return (mode, badge tone key, short playbook hint)."""
    if expiry_worst:
        return (
            "EXPIRY WORST",
            "chop",
            "Expiry + chop/loss — max 3 trades, morning only, CE+PE scalp, hold high conf",
        )
    if expiry:
        return (
            "EXPIRY DAY",
            "warn",
            "Weekly expiry — fewer trades, morning focus, dual CE/PE scalp, no evening",
        )
    biases = [b.get("bias", "NEUTRAL") for b in breadth.values()]
    bullish = sum(1 for b in biases if b == "BULLISH")
    bearish = sum(1 for b in biases if b == "BEARISH")
    n = len(biases)

    if momentum and chop:
        return (
            "CHOP + RALLY",
            "rally",
            "Neutral chop — momentum bypass active; ride velocity surges",
        )
    if momentum:
        return (
            "MOMENTUM RALLY",
            "rally",
            "11:00–13:45 window — wider SL, longer holds, velocity entries",
        )
    if chop:
        if before_primary:
            return (
                "CHOP (PRE-10)",
                "chop",
                "Strict chop — max 5 trades, score ≥60, SENSEX preferred",
            )
        return (
            "CHOP DAY",
            "chop",
            "Neutral/range — capped trades, score ≥60, avoid midday noise",
        )
    if n > 0 and bullish == n:
        return ("BULLISH DAY", "bullish", "CALL-biased — full 40 lots on aligned setups")
    if n > 0 and bearish == n:
        return ("BEARISH DAY", "bearish", "PUT-biased — Jun 25 playbook, let runners run")
    if bullish > 0 and bearish > 0:
        return ("MIXED DAY", "mixed", "Index divergence — trade aligned side per symbol")
    if bullish > bearish:
        return ("LEAN BULLISH", "bullish", "CALL edge — counter-trend PUTs need high score")
    if bearish > bullish:
        return ("LEAN BEARISH", "bearish", "PUT edge — counter-trend CALLs need high score")
    return ("NORMAL", "normal", "Standard gates — adaptive SL + micro locks")


def _session_side_alignment_hud(
    state: AutoTraderState,
    snapshots: dict[str, SymbolSnapshot],
    day_mode: str,
) -> dict:
    from app.engines.aligned_side_guard import session_side_flip_alignment_summary

    return session_side_flip_alignment_summary(
        snapshots,
        state=state,
        day_mode=day_mode,
    )


def _open_side_confirmation_hud(snapshots: dict[str, SymbolSnapshot]) -> dict[str, Any]:
    from app.engines.open_side_confirmation import open_side_confirmation_summary

    try:
        return open_side_confirmation_summary(
            {s: snap for s, snap in snapshots.items() if snap.dataAvailable}
        )
    except Exception:
        return {"enabled": False, "symbols": {}}


def _index_dominant_trend_hud(
    state: AutoTraderState,
    snapshots: dict[str, SymbolSnapshot],
) -> dict:
    from app.engines.index_session_dominant_trend import index_session_dominant_trend_summary

    return index_session_dominant_trend_summary(snapshots, state=state)


def _index_session_monitoring_hud(
    state: AutoTraderState,
    snapshots: dict[str, SymbolSnapshot],
) -> dict:
    from app.engines.index_session_narrative import index_session_monitoring_summary

    try:
        return index_session_monitoring_summary(snapshots, state=state)
    except Exception:
        return {"enabled": False, "symbols": {}}


def chop_guard_summary(state: AutoTraderState, snapshots: dict[str, SymbolSnapshot]) -> dict:
    chop = is_chop_session(snapshots)
    cap, cap_label = daily_trade_cap(state, snapshots)
    paused, pause_reason = session_pause_active()
    entry_paused, entry_pause_reason, entry_pause_meta = resolve_session_entry_pause(snapshots)
    cap_hit, cap_msg = trades_cap_reached(state, snapshots)
    momentum = in_momentum_rally_window()
    before_primary = before_primary_window()
    breadth = _symbol_breadth_summary(snapshots)

    from app.engines.market_momentum import index_moment_summary
    from app.engines.session_timing import in_midday_chop_window, in_open_caution_window
    from app.engines.simple_profit import get_session_targets
    from app.engines.pretrade_validator import (
        check_last_n_trades_pause,
        last_n_trades_summary,
        resolve_effective_daily_trade_cap,
    )
    from app.engines.whipsaw_guards import whipsaw_guard_summary
    from app.engines.directional_lock import directional_lock_summary
    from app.engines.confidence_hold import high_confidence_close_summary
    from app.engines.moneyness import resolve_preferred_moneyness
    from app.engines.expiry_day_guards import expiry_guard_summary, is_expiry_session, predict_worst_expiry_day
    from app.engines.psychology_hold import psychology_hold_summary
    from app.engines.bad_day_routing import bad_day_routing_summary
    from app.engines.worst_day_guard import worst_day_guard_summary
    from app.engines.worst_day_itm_fade import worst_day_trades_summary
    from app.engines.dual_mode_strategy import dual_mode_summary
    from app.engines.ict_breakout_monitor import ict_monitor_summary
    from app.engines.daily_18pct_strategy import get_session_limits
    from app.engines.entry_day_adaptive import resolve_entry_day_policy

    session_limits = get_session_limits()
    conf_tier = str(getattr(session_limits, "confidenceTier", None) or "MEDIUM")
    session = get_session_targets()
    settings = get_settings()
    last_n = last_n_trades_summary(state)
    last_n_paused, last_n_reason, _ = check_last_n_trades_pause(state, snapshots)
    expiry_active = is_expiry_session(snapshots)
    expiry_worst, _, _ = predict_worst_expiry_day(state, snapshots) if expiry_active else (False, 0.0, [])
    mode, mode_tone, mode_hint = _day_mode_label(
        chop, momentum, breadth, before_primary, expiry=expiry_active, expiry_worst=expiry_worst,
    )

    effective_cap, cap_source = resolve_effective_daily_trade_cap(state, snapshots)
    from app.engines.session_trade_integrity import real_session_closed_count

    standdown, standdown_reason, standdown_meta = plain_chop_afternoon_standdown_active(
        snapshots,
    )

    return {
        "chopSession": chop,
        "dailyTradeCap": cap,
        "dailyTradeCapLabel": cap_label,
        "plainChopAfternoonStanddown": standdown,
        "plainChopAfternoonStanddownReason": (
            standdown_reason if standdown else None
        ),
        "plainChopAfternoonStanddownMeta": standdown_meta if standdown else {},
        "closedTrades": real_session_closed_count(state),
        "tradeCapReached": cap_hit,
        "tradeCapMessage": cap_msg if cap_hit else None,
        "lossStreak": _session_loss_streak,
        "sessionPaused": paused,
        "pauseReason": pause_reason if paused else None,
        "entriesBlockedByPause": entry_paused,
        "entryPauseReason": None if entry_pause_reason == "ok" else entry_pause_reason,
        "lossStreakEliteBypass": bool(entry_pause_meta.get("lossStreakEliteBypass")),
        "lossStreakEliteOnly": bool(entry_pause_meta.get("lossStreakEliteOnly")),
        "largeLossPauseBypass": bool(entry_pause_meta.get("largeLossPauseBypass")),
        "largeLossBypassReject": entry_pause_meta.get("largeLossBypassReject"),
        "largeLossBypassDayMode": entry_pause_meta.get("dayMode"),
        "lossStreakBypassReject": entry_pause_meta.get("lossStreakBypassReject"),
        "sessionPauseEliteDayMode": entry_pause_meta.get("dayMode"),
        "beforePrimaryWindow": before_primary,
        "momentumRallyWindow": momentum,
        "openCautionWindow": in_open_caution_window(),
        "middayChopWindow": in_midday_chop_window(),
        "sessionLabel": session.sessionLabel,
        "sessionTargetPoints": session.targetPoints,
        "guardsEnabled": settings.chop_day_guards_enabled,
        "dayMode": mode,
        "dayModeTone": mode_tone,
        "dayModeHint": mode_hint,
        "symbolBreadth": breadth,
        "indexMoments": {
            sym: index_moment_summary(snapshots[sym])
            for sym in snapshots
            if snapshots[sym].dataAvailable
        },
        "lastNTrades": last_n,
        "lastNTradesPaused": last_n_paused,
        "lastNTradesPauseReason": last_n_reason if last_n_paused else None,
        "controlledDailyCap": effective_cap,
        "controlledDailyCapBase": settings.controlled_max_trades_per_day,
        "controlledDailyCapSource": cap_source,
        "whipsawGuards": whipsaw_guard_summary(state, snapshots),
        "directionalLock": directional_lock_summary(snapshots),
        "openSideConfirmation": _open_side_confirmation_hud(snapshots),
        "indexSessionDominantTrend": _index_dominant_trend_hud(state, snapshots),
        "indexSessionMonitoring": _index_session_monitoring_hud(state, snapshots),
        "symmetricBestTradeCapture": bool(
            getattr(settings, "symmetric_best_trade_capture_enabled", True)
        ),
        "sessionSideAlignment": _session_side_alignment_hud(state, snapshots, mode),
        "confidenceHold": high_confidence_close_summary(),
        "moneynessPolicy": {
            "mode": settings.trade_moneyness_mode,
            "scalpPrefer": settings.moneyness_scalp_chop_prefer,
            "explosionPrefer": settings.moneyness_explosion_prefer,
            "highConfPrefer": settings.moneyness_high_conf_prefer,
            "autoScalpPrefer": resolve_preferred_moneyness(
                "scalp", next(iter(snapshots.values())),
                snapshots=snapshots,
            ) if snapshots else "ATM",
        },
        "expiryGuards": expiry_guard_summary(state, snapshots),
        "psychologyHold": psychology_hold_summary(),
        "badDayRouting": bad_day_routing_summary(state, snapshots),
        "worstDayGuard": worst_day_guard_summary(state, snapshots),
        "worstDayTrades": worst_day_trades_summary(state, snapshots),
        "dualMode": dual_mode_summary(
            state,
            snapshots,
            day_mode=mode,
            confidence_tier=conf_tier,
        ),
        "entryDayPolicy": resolve_entry_day_policy(
            day_mode=mode,
            confidence_tier=conf_tier,
            snapshots=snapshots,
            state=state,
        ).to_dict(),
        "ictBreakoutMonitor": ict_monitor_summary(snapshots),
        "eliteTradeBudget": __elite_trade_budget_summary(state),
        "sep917LiveChecklist": __sep917_live_checklist_summary(state, snapshots, mode),
    }


def __sep917_live_checklist_summary(
    state: AutoTraderState,
    snapshots: dict[str, SymbolSnapshot],
    day_mode: str,
) -> dict[str, Any]:
    from app.engines.sep917_live_checklist import sep917_live_checklist_session_summary

    return sep917_live_checklist_session_summary(
        state, snapshots, day_mode=day_mode,
    )


def __elite_trade_budget_summary(state: AutoTraderState) -> dict[str, Any]:
    from app.engines.elite_trade_budget import elite_trade_budget_summary

    return elite_trade_budget_summary(state)


_CHOP_POST_WIN_DAY_MODES = frozenset({
    "CHOP DAY",
    "CHOP (PRE-10)",
})


def resolve_chop_day_mode_from_state(state: Any = None) -> str:
    """Best-effort day mode for chop guardrails."""
    if state is None:
        return ""
    ds = getattr(state, "dailyStrategy", None)
    if isinstance(ds, dict):
        return str(ds.get("dayMode") or "")
    return str(getattr(ds, "dayMode", "") or "")


def chop_post_win_afternoon_fomo_risk(
    state: Any = None,
    *,
    day_mode: str = "",
    settings: Any = None,
) -> tuple[bool, list[str]]:
    """
    Sep21 afternoon giveback — meaningful morning win on chop day → afternoon FOMO risk.

    Uses session win (any green), not post-small-win only, so large trail wins still gate.
    """
    settings = settings or get_settings()
    if not bool(getattr(settings, "chop_post_win_afternoon_block_enabled", True)):
        return False, []
    if not bool(
        getattr(settings, "fake_explosion_trap_chop_post_win_afternoon_enabled", True)
    ):
        return False, []

    dm = str(day_mode or resolve_chop_day_mode_from_state(state)).strip().upper()
    if dm not in _CHOP_POST_WIN_DAY_MODES:
        return False, []

    from app.engines.explosion_entry_guards import _post_session_win

    post_win, meta = _post_session_win(state)
    if not post_win:
        return False, []

    min_win = float(
        getattr(settings, "chop_post_win_afternoon_min_win_inr", 2000.0) or 2000.0
    )
    last_pnl = float(meta.get("lastPnlInr") or 0)
    if last_pnl < min_win:
        return False, []

    reasons = [
        "chop_day",
        "post_session_win",
        f"last_pnl_{last_pnl:.0f}",
    ]
    return True, reasons


def _last_closed_same_side_win(
    state: Any,
    *,
    symbol: str,
    side: str,
    min_pnl_inr: float,
) -> tuple[Any | None, dict[str, Any]]:
    """Most recent closed green on this index + side (for post-win chop ladder guard)."""
    meta: dict[str, Any] = {}
    if state is None:
        return None, meta
    try:
        from app.engines.pretrade_validator import collect_session_trades
        from app.engines.session_mode_feedback import _side_key

        trades = list(collect_session_trades(state) or [])
    except Exception:
        return None, meta

    sym = str(symbol or "").upper()
    side_u = _side_key(side)
    for trade in reversed(trades):
        # collect_session_trades returns closed TradeRecords, which carry no status field —
        # requiring status == CLOSED skipped every real trade, so the guard never fired.
        status = str(
            getattr(trade, "status", trade.get("status") if isinstance(trade, dict) else "")
            or "CLOSED"
        ).upper()
        if status != "CLOSED":
            continue
        tsym = str(
            getattr(trade, "symbol", None)
            or (trade.get("symbol") if isinstance(trade, dict) else "")
            or ""
        ).upper()
        if tsym != sym:
            continue
        tside = _side_key(
            getattr(trade, "side", None)
            or (trade.get("side") if isinstance(trade, dict) else "")
        )
        if tside != side_u:
            continue
        pnl = float(
            getattr(trade, "pnl_inr", None)
            or (trade.get("pnlInr") if isinstance(trade, dict) else 0)
            or 0
        )
        if pnl < min_pnl_inr - 1e-6:
            continue
        strike = float(
            getattr(trade, "strike", None)
            or (trade.get("strike") if isinstance(trade, dict) else 0)
            or 0
        )
        meta["lastWinStrike"] = strike
        meta["lastWinPnlInr"] = round(pnl, 2)
        meta["lastWinClosedAt"] = str(
            getattr(trade, "closed_at", None)
            or getattr(trade, "closedAt", None)
            or (trade.get("closedAt") if isinstance(trade, dict) else "")
            or ""
        )
        return trade, meta
    return None, meta


def _chop_post_win_fresh_sudden_lift_ok(
    *,
    local_pad: float,
    velocity_3s: float,
    ict: Any = None,
    alert: Optional[dict[str, Any]] = None,
    settings: Any = None,
) -> tuple[bool, str, dict[str, Any]]:
    """Fresh near-base + real lift (V-rip / first-lift / armed launch), not slow coil chase."""
    settings = settings or get_settings()
    meta: dict[str, Any] = {"freshSuddenLift": False}
    max_pad = float(
        getattr(settings, "chop_midday_post_win_fresh_lift_max_base_rel_pct", 10.0) or 10.0
    )
    min_v = float(
        getattr(settings, "chop_midday_post_win_fresh_sudden_lift_min_velocity_3s", 0.65)
        or 0.65
    )
    if local_pad > max_pad + 1e-6:
        meta["reason"] = "local_pad_extended"
        return False, meta["reason"], meta

    from app.engines.explosion_entry_guards import fresh_near_local_base

    fresh, fresh_meta = fresh_near_local_base(
        local_pad=local_pad, ict=ict, alert=alert, settings=settings,
    )
    meta.update(fresh_meta)
    if not fresh:
        meta["reason"] = "not_fresh_near_base"
        return False, meta["reason"], meta

    al = alert if isinstance(alert, dict) else {}
    if getattr(ict, "first_lift", False) or al.get("firstLift") or al.get("armedBaseLaunch"):
        meta["freshSuddenLift"] = True
        meta["reason"] = "first_lift_or_armed_launch"
        return True, meta["reason"], meta

    moment = str(al.get("momentType") or al.get("moment_type") or "").lower()
    readiness = str(al.get("readinessReason") or al.get("ictBaseReadinessReason") or "").lower()
    lift_tokens = ("v_rip", "v_base", "first_lift", "armed_base", "building_rip")
    has_lift_story = any(tok in moment or tok in readiness for tok in lift_tokens)
    if has_lift_story and velocity_3s >= min_v - 1e-6:
        meta["freshSuddenLift"] = True
        meta["reason"] = "v_rip_sudden_lift"
        return True, meta["reason"], meta

    meta["reason"] = "no_sudden_lift_signal"
    return False, meta["reason"], meta


def _post_win_different_strike_block_window_active(
    settings: Any,
) -> tuple[bool, str]:
    from app.engines.session_timing import (
        in_midday_chop_window,
        in_regular_explosion_session_window,
    )

    all_day = bool(
        getattr(settings, "session_post_win_different_strike_block_enabled", True)
    )
    midday = bool(
        getattr(settings, "chop_midday_post_win_different_strike_block_enabled", True)
    )
    in_midday = in_midday_chop_window()
    in_session = in_regular_explosion_session_window()
    if all_day and in_session:
        return True, "session_post_win_window"
    if midday and in_midday:
        return True, "midday_chop_window"
    return False, "outside_post_win_block_windows"


def post_win_min_win_inr(settings: Any = None) -> float:
    """Smallest closed win that arms the post-win ladder guard — % of sizing book when set."""
    settings = settings or get_settings()
    pct = float(getattr(settings, "session_post_win_different_strike_min_win_capital_pct", 0) or 0)
    if pct > 0:
        base = float(
            getattr(settings, "max_sizing_capital_inr", 0)
            or getattr(settings, "fallback_capital_inr", 0)
            or 0
        )
        if base > 0:
            return round(base * pct, 2)
    return float(
        getattr(settings, "session_post_win_different_strike_min_win_inr", None)
        or getattr(settings, "chop_midday_post_win_min_win_inr", 2000.0)
        or 2000.0
    )


def _post_win_window_elapsed(
    closed_raw: Any,
    settings: Any,
    now: Optional[datetime] = None,
) -> tuple[bool, Optional[float]]:
    """(elapsed, minutes since the win closed). Unknown exit time counts as elapsed."""
    window = float(getattr(settings, "session_post_win_different_strike_window_minutes", 0) or 0)
    if window <= 0:
        return False, None
    if isinstance(closed_raw, datetime):
        closed = closed_raw
    else:
        try:
            closed = datetime.fromisoformat(str(closed_raw))
        except (TypeError, ValueError):
            return True, None
    if closed.tzinfo is None:
        closed = closed.replace(tzinfo=IST)
    current = now or datetime.now(IST)
    minutes = (current - closed).total_seconds() / 60.0
    return minutes >= window, round(minutes, 2)


def post_win_different_strike_explosion_blocked(
    candidate: Any,
    snap: SymbolSnapshot,
    state: Any = None,
    *,
    ict: Any = None,
    settings: Any = None,
) -> tuple[bool, str, dict[str, Any]]:
    """
    Block explosion entries on a new strike after a session win.

    Active in midday chop (11:30–13:30) and/or all regular session (09:20–15:30) per config.
    Waives: adjacent peak-keep continuation, same-strike fresh-base reentry, or fresh sudden lift.
    """
    settings = settings or get_settings()
    meta: dict[str, Any] = {"postWinDifferentStrikeGuard": True}
    window_ok, window_reason = _post_win_different_strike_block_window_active(settings)
    meta["blockWindow"] = window_reason
    if not window_ok:
        meta["postWinDifferentStrikeGuard"] = False
        meta["reason"] = window_reason
        return False, "", meta

    if str(getattr(candidate, "mode", "") or "") != "explosion":
        meta["reason"] = "not_explosion_mode"
        return False, "", meta

    from app.engines.explosion_entry_guards import _post_session_win

    post_win, post_meta = _post_session_win(state)
    meta.update(post_meta)
    if not post_win:
        meta["reason"] = "no_post_session_win"
        return False, "", meta

    min_win = post_win_min_win_inr(settings)
    meta["minWinInr"] = min_win
    if float(post_meta.get("lastPnlInr") or 0) < min_win - 1e-6:
        meta["reason"] = "win_below_min_inr"
        return False, "", meta

    sym = str(getattr(candidate, "symbol", "") or "").upper()
    side = getattr(candidate, "side", "")
    strike = float(getattr(candidate, "strike", 0) or 0)
    premium = float(getattr(candidate, "premium", 0) or 0)
    velocity_3s = float(getattr(candidate, "velocity_3s", 0) or 0)
    alert = getattr(candidate, "alert", None)
    if not isinstance(alert, dict):
        alert = {}

    _last, win_meta = _last_closed_same_side_win(
        state, symbol=sym, side=side, min_pnl_inr=min_win,
    )
    meta.update(win_meta)
    win_strike = float(win_meta.get("lastWinStrike") or 0)
    if win_strike <= 0 or strike <= 0:
        meta["reason"] = "missing_strike"
        return False, "", meta
    if abs(strike - win_strike) < 1e-6:
        meta["reason"] = "same_strike_as_last_win"
        return False, "", meta
    elapsed, since = _post_win_window_elapsed(win_meta.get("lastWinClosedAt"), settings)
    meta["minutesSinceWin"] = since
    if elapsed:
        meta["reason"] = "post_win_window_elapsed"
        return False, "", meta

    event = getattr(candidate, "explosion_event", None)
    from app.engines.explosion_entry_guards import effective_local_base_move_pct

    local_pad = float(effective_local_base_move_pct(event, ict) or 0.0)
    meta["localBaseMovePct"] = round(local_pad, 2)

    from app.engines.session_mode_feedback import (
        adjacent_strike_post_peak_keep_continuation,
        same_strike_post_win_fresh_base_reentry,
    )

    adj_ok, adj_meta = adjacent_strike_post_peak_keep_continuation(
        state,
        symbol=sym,
        side=side,
        strike=strike,
        premium=premium,
        velocity_3s=velocity_3s,
        alert=alert,
    )
    meta["adjacentPeakKeep"] = adj_meta
    if adj_ok:
        meta["waiver"] = "adjacent_strike_post_peak_keep_continuation"
        return False, "", meta

    fresh_ok, fresh_meta = same_strike_post_win_fresh_base_reentry(
        state,
        symbol=sym,
        side=side,
        strike=strike,
        premium=premium,
        velocity_3s=velocity_3s,
        alert=alert,
    )
    meta["sameStrikeFreshBase"] = fresh_meta
    if fresh_ok:
        meta["waiver"] = "same_strike_post_win_fresh_base_reentry"
        return False, "", meta

    lift_ok, lift_reason, lift_meta = _chop_post_win_fresh_sudden_lift_ok(
        local_pad=local_pad,
        velocity_3s=velocity_3s,
        ict=ict,
        alert=alert,
        settings=settings,
    )
    meta["freshSuddenLiftCheck"] = lift_meta
    if lift_ok:
        meta["waiver"] = lift_reason
        return False, "", meta

    reason = "post_win_different_strike_explosion_ladder"
    meta.update({
        "action": "block",
        "winStrike": win_strike,
        "candidateStrike": strike,
        "blockReason": reason,
    })
    return True, reason, meta


def chop_midday_post_win_different_strike_explosion_blocked(
    candidate: Any,
    snap: SymbolSnapshot,
    state: Any = None,
    *,
    ict: Any = None,
    settings: Any = None,
) -> tuple[bool, str, dict[str, Any]]:
    """Backward-compatible alias for post_win_different_strike_explosion_blocked."""
    blocked, reason, meta = post_win_different_strike_explosion_blocked(
        candidate, snap, state, ict=ict, settings=settings,
    )
    if blocked and reason == "post_win_different_strike_explosion_ladder":
        return True, "chop_midday_post_win_explosion_ladder", meta
    return blocked, reason, meta
