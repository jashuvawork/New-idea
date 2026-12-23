"""With-the-day waivers: when the index agrees with the trade, let chase / premium-fade blocks go.

The with-the-day gate (``index_with_day_entry_blocked``) only removes trades. These two
waivers do the other half: when the index is already positioned for the trade, two older
blocks that were *wrong* in that context step aside. Mirrored CE/PE by construction —
"position in direction" is (spot − low)/range for CALL and (high − spot)/range for PUT,
"index move from open" is signed by side.

1. Chase waiver (selector / pretrade / elite chase gates)
   Waive a chase block when ALL hold:
     * with-day position ≥ ``with_day_chase_waiver_min_position`` (0.70 — the gate's own bar);
     * the index has moved only ``min..max`` % from today's open in the trade's direction
       (0.0–0.30 %): the option has run, the index has not yet — early, not late;
     * 10:00–13:30 IST.
   Evidence (31 sessions Nov 02 – Dec 16, radar funnel + minute premium tape, wide-trail
   exit, moments where a chase check was the ONLY real blocker): Nov n=39 +₹66k PF 2.65,
   Dec n=32 +₹61k PF 2.92 (CE and PE both positive). The same chase blocks once the index
   had already moved ≥ 0.30 % lost −₹50k in December — those stay blocked.
   Which chase checks (Dec 17, owner's call): elite-lane checks (``with_day_chase_waiver_reasons_csv``)
   on every day type; explosion-lane checks (``with_day_chase_waiver_explosion_reasons_csv``) only
   when the session day type is GOOD or ELITE (trend / good day). WORST, CHOP, NORMAL or an unknown
   day type → explosion chase checks stay on. Side-neutral: CE and PE read the same day type.

2. Premium-fade waiver (execution chart: ``exec_premium_fading_*`` / ``exec_mtf_premium_*_fading``)
   Waive when with-day position ≥ ``with_day_fade_waiver_min_position`` (0.80), 10:00–15:05.
   Evidence (same 31 sessions, ORDER_REJECTED premium-fade picks, one open trade per index):
   Nov 02–24 +₹50k PF 2.41, Nov 25–Dec 16 +₹45k PF 2.14, Dec only +₹39k PF 1.99.
   Fade rejects with the index NOT with the day lost −₹63k in December — those stay blocked.
   ``premium_post_spike_dump`` and the premium HTF-oppose check are not waived.
   CALL only since Dec 17 (``with_day_fade_waiver_sides_csv``): split by side, CALL made
   +₹126k (21 trades) and PUT lost in every period (−₹20k, 27 trades, 6 winners); every pick
   it would have waived live on Dec 14–16 was a PUT (net −₹0.7k). Documented CE/PE
   asymmetry — see the config comment. The PUT path is still mirrored ("CALL,PUT" re-enables it).

   Momentum check (Dec 17, owner's call — tightens, never loosens): the index must also not
   be moving against the trade over the last 5 minutes (CALL: index now ≥ 5 min ago; PUT
   mirror: ≤). Same 31 sessions, one trade at a time per index: 19 trades +₹38.6k (Dec −₹1.4k)
   → 12 trades +₹47.3k (Dec +₹3.4k); removes 6 losers (−₹10.7k) and 2 winners (+₹6.3k).
   Read from a 1-second index buffer (``index_tick_helpers.index_net_move_pct``).

Both fail closed: unknown open/high/low/spot, or unknown 5-minute index move → no waiver.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Optional
from zoneinfo import ZoneInfo

from app.config import get_settings

IST = ZoneInfo("Asia/Kolkata")

_counts: dict[str, int] = {"chase": 0, "fade": 0, "chaseDayTypeHeld": 0}
_counts_day: Optional[str] = None
_last: dict[str, dict[str, Any]] = {}


def _now(now: Optional[datetime] = None) -> datetime:
    current = now or datetime.now(IST)
    if current.tzinfo is None:
        return current.replace(tzinfo=IST)
    return current.astimezone(IST)


def _side_val(side: Any) -> str:
    return str(getattr(side, "value", side) or "").upper()


def _hm(text: Any, default: int) -> int:
    try:
        h, m = str(text).strip().split(":")
        return int(h) * 60 + int(m)
    except Exception:
        return default


def _csv(text: Any) -> list[str]:
    return [s.strip() for s in str(text or "").split(",") if s.strip()]


def _roll(now: datetime) -> None:
    global _counts_day
    day = now.date().isoformat()
    if _counts_day != day:
        _counts_day = day
        for key in list(_counts):
            _counts[key] = 0
        _last.clear()


def _note(kind: str, meta: dict[str, Any], now: datetime) -> None:
    _roll(now)
    _counts[kind] = _counts.get(kind, 0) + 1
    _last[kind] = {**meta, "at": now.strftime("%H:%M:%S")}


def index_direction_read(
    symbol: str,
    side: Any,
    snap: Any,
) -> Optional[dict[str, Any]]:
    """Position in today's range + move from today's open, both in the trade's direction."""
    side_v = _side_val(side)
    if side_v not in ("CALL", "PUT"):
        return None
    from app.engines.index_tick_helpers import resolve_index_session

    sym = str(symbol or getattr(snap, "symbol", "") or "").upper()
    sess = resolve_index_session(sym, snap)
    hi = float(sess.get("hi") or 0)
    lo = float(sess.get("lo") or 0)
    spot = float(sess.get("last") or 0)
    day_open = float(sess.get("open") or 0)
    if spot <= 0 or hi <= lo or day_open <= 0:
        return None
    sign = 1.0 if side_v == "CALL" else -1.0
    pos = (spot - lo) / (hi - lo) if side_v == "CALL" else (hi - spot) / (hi - lo)
    return {
        "symbol": sym,
        "side": side_v,
        "positionInDirection": round(pos, 4),
        "indexMoveFromOpenPct": round(sign * (spot / day_open - 1.0) * 100.0, 4),
        "spot": round(spot, 2),
        "dayOpen": round(day_open, 2),
        "dayHigh": round(hi, 2),
        "dayLow": round(lo, 2),
    }


def _symbol_ok(sym: str, settings: Any) -> bool:
    allowed = {s.upper() for s in _csv(getattr(settings, "with_day_waiver_symbols_csv", "NIFTY,SENSEX"))}
    return not allowed or sym.upper() in allowed


def _fade_sides(settings: Any) -> set[str]:
    """Sides the premium-fade waiver may act on (CALL only by default; empty = none)."""
    return {s.upper() for s in _csv(getattr(settings, "with_day_fade_waiver_sides_csv", "CALL"))}


def _reason_ok(reason: str, csv_text: Any) -> bool:
    r = str(reason or "").lower()
    return bool(r) and any(r.startswith(p.lower()) for p in _csv(csv_text))


def with_day_chase_waiver(
    symbol: str,
    side: Any,
    snap: Any,
    *,
    reason: str,
    settings: Any = None,
    now: Optional[datetime] = None,
    record: bool = True,
) -> tuple[bool, dict[str, Any]]:
    """True when a chase block named ``reason`` should step aside (index with the day, early)."""
    settings = settings or get_settings()
    if not bool(getattr(settings, "with_day_chase_waiver_enabled", True)):
        return False, {}
    explosion_lane = False
    if not _reason_ok(reason, getattr(settings, "with_day_chase_waiver_reasons_csv", "")):
        # Explosion-lane chase checks: same waiver, but only on trend / good days (below).
        if not _reason_ok(reason, getattr(settings, "with_day_chase_waiver_explosion_reasons_csv", "")):
            return False, {}
        explosion_lane = True
    sym = str(symbol or getattr(snap, "symbol", "") or "").upper()
    if not _symbol_ok(sym, settings):
        return False, {}
    current = _now(now)
    minute = current.hour * 60 + current.minute
    start = _hm(getattr(settings, "with_day_chase_waiver_start_hm", "10:00"), 600)
    end = _hm(getattr(settings, "with_day_chase_waiver_end_hm", "13:30"), 810)
    if not (start <= minute < end):
        return False, {}
    read = index_direction_read(sym, side, snap)
    if read is None:
        return False, {}
    pos = float(read["positionInDirection"])
    move = float(read["indexMoveFromOpenPct"])
    min_pos = float(getattr(settings, "with_day_chase_waiver_min_position", 0.70) or 0.0)
    lo_mv = float(getattr(settings, "with_day_chase_waiver_min_index_move_pct", 0.0) or 0.0)
    hi_mv = float(getattr(settings, "with_day_chase_waiver_max_index_move_pct", 0.30) or 0.0)
    meta = {**read, "mode": "with_day_chase_waiver", "waivedReason": reason,
            "minPosition": min_pos, "indexMoveBand": [lo_mv, hi_mv]}
    if pos + 1e-9 < min_pos or not (lo_mv - 1e-9 <= move < hi_mv):
        return False, meta
    if bool(getattr(settings, "with_day_chase_waiver_momentum_enabled", True)):
        secs = _momentum_seconds(settings)
        min_mom = float(getattr(settings, "with_day_chase_waiver_min_index_momentum_pct", 0.0) or 0.0)
        mom = index_momentum_in_direction(sym, read["side"], secs)
        meta.update({"momentumSeconds": secs, "minIndexMomentumPct": min_mom,
                     "indexMomentumPct": None if mom is None else round(mom, 4)})
        if mom is None:
            meta["momentumUnknown"] = True
            return False, meta
        if mom + 1e-9 < min_mom:
            return False, meta
    if explosion_lane:
        allowed = _explosion_day_types(settings)
        day_type = session_day_type(sym, snap, settings=settings)
        meta.update({"lane": "explosion", "dayType": day_type or None,
                     "explosionDayTypes": sorted(allowed)})
        if day_type == "WORST" and bool(
            getattr(settings, "with_day_chase_waiver_sideways_worst_enabled", True)
        ):
            # WORST only from the sideways-session check: the side breadth is not against reads
            # the day type the session has without that check (CE/PE mirrored).
            side_dt, info = sideways_worst_side_day_type(sym, read["side"], snap, settings=settings)
            meta["sidewaysWorst"] = info
            if side_dt and side_dt in allowed:
                meta["dayTypeForSide"] = side_dt
                day_type = side_dt
                if record:
                    _note("chaseSidewaysWorst", meta, current)
        if not day_type or day_type not in allowed:
            # WORST / CHOP / NORMAL (or unknown) day: explosion chase checks stay on.
            meta["dayTypeHeld"] = True
            if record:
                _note("chaseDayTypeHeld", meta, current)
            return False, meta
    else:
        meta["lane"] = "elite"
    if record:
        _note("chase", meta, current)
    return True, meta


def sideways_worst_side_day_type(
    symbol: str,
    side: Any,
    snap: Any,
    *,
    settings: Any = None,
) -> tuple[str, dict[str, Any]]:
    """Day type for ``side`` when the session reads WORST only because of the sideways check.

    ``is_bearish_sideways_session`` (index range-bound / chop + bearish or neutral breadth) marks the
    session WORST for both sides — yet on a slow bearish drift the PE premiums are the ones that run.
    When that check is the only reason for WORST and breadth is **not against** the side (PUT:
    BEARISH or NEUTRAL; CALL mirror: BULLISH or NEUTRAL), the side reads the day type the session
    has without it (e.g. MOMENTUM RALLY → GOOD). A predicted worst expiry, an EXPIRY WORST /
    CHOP day mode, a low-confidence chop session, or breadth against the side keep WORST ('').
    Returns ('', info) when it does not apply or cannot be read (fails closed).
    """
    info: dict[str, Any] = {}
    try:
        from app.engines.auto_trader import get_state
        from app.engines.day_adaptive_engine import classify_day_type_with_cause
        from app.engines.entry_day_adaptive import resolve_entry_day_policy

        side_v = _side_val(side)
        sym = str(symbol or getattr(snap, "symbol", "") or "").upper()
        if side_v not in ("CALL", "PUT") or not sym or snap is None:
            return "", info
        settings = settings or get_settings()
        state = get_state()
        snaps = {sym: snap}
        policy = resolve_entry_day_policy(snapshots=snaps, state=state, settings=settings)
        dm = str(getattr(policy, "day_mode", "") or "")
        tier = str(getattr(policy, "confidence_tier", "") or "")
        day_type, cause = classify_day_type_with_cause(dm, tier, snaps, state)
        bias = str(getattr(getattr(snap, "breadth", None), "bias", "") or "NEUTRAL").upper()
        against = (side_v == "CALL" and bias == "BEARISH") or (side_v == "PUT" and bias == "BULLISH")
        info = {"dayType": day_type, "cause": cause, "dayMode": dm, "confidenceTier": tier,
                "breadthBias": bias, "breadthAgainstSide": against}
        if day_type != "WORST" or cause != "bearish_sideways" or against:
            return "", info
        without, why = classify_day_type_with_cause(dm, tier, snaps, state, skip_sideways=True)
        info.update({"dayTypeWithoutSideways": without, "causeWithoutSideways": why})
        return str(without or "").upper(), info
    except Exception as exc:  # fail closed: WORST hold stays on
        info["error"] = str(exc)[:120]
        return "", info


def _explosion_day_types(settings: Any) -> set[str]:
    """Day types on which explosion-lane chase checks may be waived (GOOD, ELITE by default)."""
    return {s.upper() for s in _csv(getattr(settings, "with_day_chase_waiver_explosion_day_types_csv", "GOOD,ELITE"))}


def session_day_type(symbol: str, snap: Any, *, settings: Any = None) -> str:
    """Session day type (WORST | CHOP | NORMAL | GOOD | ELITE) as the entry day policy reads it.

    Same classifier the trade journal stamps as ``entryDayPolicy.dayType``, read with the live
    auto-trader state (adds the predicted-worst-expiry check, so it can only be stricter) and this
    index's snapshot. '' when it cannot be read — callers treat that as "not a good day".
    """
    try:
        from app.engines.auto_trader import get_state
        from app.engines.entry_day_adaptive import resolve_entry_day_policy

        sym = str(symbol or getattr(snap, "symbol", "") or "").upper()
        policy = resolve_entry_day_policy(
            snapshots={sym: snap} if snap is not None and sym else {},
            state=get_state(),
            settings=settings or get_settings(),
        )
        return str(getattr(policy, "day_type", "") or "").upper()
    except Exception:
        return ""


def _momentum_seconds(settings: Any) -> float:
    return float(getattr(settings, "with_day_chase_waiver_momentum_seconds", 300.0) or 300.0)


def index_momentum_in_direction(symbol: str, side: Any, seconds: float) -> Optional[float]:
    """Index % move over ``seconds`` signed for the trade (CALL: up is +, PUT: down is +).

    None when the live index tape cannot say (restart < ``seconds`` ago, feed gap/stale).
    """
    side_v = _side_val(side)
    if side_v not in ("CALL", "PUT"):
        return None
    from app.engines import index_tick_helpers

    read = index_tick_helpers.index_net_move_pct(symbol, seconds)
    if not read:
        return None
    net = float(read.get("netPct") or 0.0)
    return net if side_v == "CALL" else -net


def with_day_premium_fade_waiver(
    symbol: str,
    side: Any,
    snap: Any,
    *,
    settings: Any = None,
    now: Optional[datetime] = None,
) -> tuple[bool, dict[str, Any]]:
    """True when execution premium-fade checks should step aside (index strongly with the day)."""
    settings = settings or get_settings()
    if not bool(getattr(settings, "with_day_fade_waiver_enabled", True)):
        return False, {}
    if _side_val(side) not in _fade_sides(settings):
        return False, {}
    sym = str(symbol or getattr(snap, "symbol", "") or "").upper()
    if not _symbol_ok(sym, settings):
        return False, {}
    current = _now(now)
    minute = current.hour * 60 + current.minute
    start = _hm(getattr(settings, "with_day_fade_waiver_start_hm", "10:00"), 600)
    end = _hm(getattr(settings, "with_day_fade_waiver_end_hm", "15:05"), 905)
    if not (start <= minute < end):
        return False, {}
    read = index_direction_read(sym, side, snap)
    if read is None:
        return False, {}
    min_pos = float(getattr(settings, "with_day_fade_waiver_min_position", 0.80) or 0.0)
    meta = {**read, "mode": "with_day_fade_waiver", "minPosition": min_pos}
    if float(read["positionInDirection"]) + 1e-9 < min_pos:
        return False, meta
    return True, meta


def note_fade_waiver_used(meta: dict[str, Any], *, now: Optional[datetime] = None) -> None:
    """Count a fill-stage fade waiver that actually let a fading premium through."""
    _note("fade", dict(meta or {}), _now(now))


def with_day_waivers_summary(settings: Any = None, *, now: Optional[datetime] = None) -> dict[str, Any]:
    settings = settings or get_settings()
    _roll(_now(now))
    return {
        "chase": {
            "enabled": bool(getattr(settings, "with_day_chase_waiver_enabled", True)),
            "minPosition": float(getattr(settings, "with_day_chase_waiver_min_position", 0.70) or 0.0),
            "indexMoveFromOpenPct": [
                float(getattr(settings, "with_day_chase_waiver_min_index_move_pct", 0.0) or 0.0),
                float(getattr(settings, "with_day_chase_waiver_max_index_move_pct", 0.30) or 0.0),
            ],
            "window": f"{getattr(settings, 'with_day_chase_waiver_start_hm', '10:00')}–"
                      f"{getattr(settings, 'with_day_chase_waiver_end_hm', '13:30')} IST",
            "reasons": _csv(getattr(settings, "with_day_chase_waiver_reasons_csv", "")),
            "explosionReasons": _csv(getattr(settings, "with_day_chase_waiver_explosion_reasons_csv", "")),
            "explosionDayTypes": sorted(_explosion_day_types(settings)),
            "momentum": _momentum_summary(settings),
            "waivedToday": _counts.get("chase", 0),
            "last": _last.get("chase"),
            "explosionHeldByDayTypeToday": _counts.get("chaseDayTypeHeld", 0),
            "lastExplosionHeldByDayType": _last.get("chaseDayTypeHeld"),
            "sidewaysWorstForSide": bool(
                getattr(settings, "with_day_chase_waiver_sideways_worst_enabled", True)
            ),
            "explosionSidewaysWorstWaivedToday": _counts.get("chaseSidewaysWorst", 0),
            "lastExplosionSidewaysWorst": _last.get("chaseSidewaysWorst"),
        },
        "premiumFade": {
            "enabled": bool(getattr(settings, "with_day_fade_waiver_enabled", True)),
            "minPosition": float(getattr(settings, "with_day_fade_waiver_min_position", 0.80) or 0.0),
            "sides": sorted(_fade_sides(settings)),
            "window": f"{getattr(settings, 'with_day_fade_waiver_start_hm', '10:00')}–"
                      f"{getattr(settings, 'with_day_fade_waiver_end_hm', '15:05')} IST",
            "waivedToday": _counts.get("fade", 0),
            "last": _last.get("fade"),
        },
        "symbols": _csv(getattr(settings, "with_day_waiver_symbols_csv", "NIFTY,SENSEX")),
    }


def _momentum_summary(settings: Any) -> dict[str, Any]:
    secs = _momentum_seconds(settings)
    out: dict[str, Any] = {
        "enabled": bool(getattr(settings, "with_day_chase_waiver_momentum_enabled", True)),
        "seconds": secs,
        "minIndexMomentumPct": float(getattr(settings, "with_day_chase_waiver_min_index_momentum_pct", 0.0) or 0.0),
    }
    try:
        from app.engines import index_tick_helpers

        # Raw index move (+ = up). None = not enough live ticks yet (e.g. < 5 min after a restart).
        out["indexMoveNow"] = index_tick_helpers.index_net_move_status(
            secs, tuple(_csv(getattr(settings, "with_day_waiver_symbols_csv", "NIFTY,SENSEX"))),
        )
    except Exception:
        out["indexMoveNow"] = None
    return out


def reset_with_day_waivers_state() -> None:
    global _counts_day
    _counts_day = None
    for key in list(_counts):
        _counts[key] = 0
    _last.clear()
