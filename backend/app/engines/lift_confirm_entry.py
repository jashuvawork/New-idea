"""Lift-confirm entry — wait for the premium to lift off its low before buying.

Dec 03 SENSEX 83500 PE: every confirmation passed at 11:19 while the premium was still
sliding (₹224 → ₹166 in 6 min); the 31-pt stop hit at 11:24 and the real leg came at
11:32 (₹260). Owner rule: when everything else confirms, do not buy yet — track the
premium's lowest print and buy only once it has lifted ``min_lift_pct`` off that low
(the low keeps moving down while the premium keeps falling). The other confirmations
re-run at the lift.

Only a FALLING premium waits: the lift is required when, at the moment every other
confirmation passes, the premium is ≥ ``falling_off_high_pct`` (10 %) below its 5-minute
high. A premium that is already rising is bought immediately, as before.

Evidence — 47 real trades (Nov 02 – Dec 03) on the radar / live tape, same exits on both
arms (18 % stop, +20 % trail keeping half, 30-min limit, 0.5 % slippage, ₹18k/trade):
  enter now always            +₹24.3k   (Nov 02–20 +₹28.2k, Nov 23–Dec 03 −₹3.9k)
  wait 12 % on every trade    +₹41.9k   (+₹20.2k / +₹21.7k) — 27 trades worse, 15 better
  wait 12 % only if ≥10 % off the 5-min high (13 of 47 trades)
                              +₹62.5k   (+₹36.1k / +₹26.4k) — better in both halves
  (−5 % / −15 % falling cut-offs: +₹43.8k / +₹61.2k; 6–10 % lifts still bought the Dec 03
  83500 PE into its slide — 12 % waited for the ₹143 low, bought ₹162 → ₹436.)
1,519 selector picks: a 12 % lift improves the per-signal average in both halves.

CE / PE symmetric: a premium lift is the same signal for either side.
"""

from __future__ import annotations

import dataclasses
import time
from collections import deque
from typing import Any, Optional

_pending: dict[str, dict[str, Any]] = {}
# Rolling premium history per contract (all heatmap strikes), for the 5-min high.
_hist: dict[str, deque] = {}
_HIST_SECONDS = 330.0
_day: Optional[str] = None


def _key(candidate: Any) -> str:
    side = getattr(candidate.side, "value", candidate.side)
    return f"{str(candidate.symbol).upper()}:{side}:{float(candidate.strike):g}"


def _today() -> str:
    from datetime import datetime
    from zoneinfo import ZoneInfo

    return datetime.now(ZoneInfo("Asia/Kolkata")).strftime("%Y-%m-%d")


def _roll_day() -> None:
    global _day
    d = _today()
    if d != _day:
        _day = d
        _pending.clear()
        _hist.clear()


def reset_lift_confirm() -> None:
    _pending.clear()
    _hist.clear()


def clear_lift_confirm_key(candidate: Any) -> None:
    """Drop this contract's armed wait (another rule already confirmed the lift)."""
    try:
        _pending.pop(_key(candidate), None)
    except Exception:
        pass


def _falling_params(settings: Any) -> tuple[float, float, float]:
    return (
        float(getattr(settings, "lift_confirm_entry_falling_off_high_pct", 10.0) or 0.0),
        float(getattr(settings, "lift_confirm_entry_falling_lookback_seconds", 300.0) or 300.0),
        float(getattr(settings, "lift_confirm_entry_min_history_seconds", 120.0) or 0.0),
    )


def record_premium(key: str, premium: float, now: float) -> None:
    dq = _hist.setdefault(key, deque())
    dq.append((now, float(premium)))
    while dq and now - dq[0][0] > _HIST_SECONDS:
        dq.popleft()


def premium_off_recent_high(key: str, premium: float, now: float, lookback: float) -> tuple[Optional[float], float]:
    """(% below the lookback-window high, seconds of history) — None when no history."""
    dq = _hist.get(key)
    if not dq:
        return None, 0.0
    w = [p for t, p in dq if now - t <= lookback]
    if not w:
        return None, 0.0
    hi = max(max(w), premium)
    span = now - dq[0][0]
    return ((premium / hi - 1.0) * 100.0 if hi > 0 else 0.0), span


def _params(settings: Any) -> tuple[bool, float, float, float]:
    return (
        bool(getattr(settings, "lift_confirm_entry_enabled", False)),
        float(getattr(settings, "lift_confirm_entry_min_lift_pct", 12.0) or 12.0),
        float(getattr(settings, "lift_confirm_entry_max_wait_seconds", 1800.0) or 1800.0),
        float(getattr(settings, "lift_confirm_entry_retry_min_interval_seconds", 20.0) or 0.0),
    )


def _index_day_move_with_side(candidate: Any) -> Optional[float]:
    """Index move since today's open, signed for the trade (CALL: up = +, PUT: down = +)."""
    snap = getattr(candidate, "snap", None)
    sym = str(getattr(candidate, "symbol", "") or "").upper()
    if snap is None or not sym:
        return None
    try:
        from app.engines.index_tick_helpers import resolve_index_session

        ext = resolve_index_session(sym, snap)
    except Exception:
        return None
    op = float(ext.get("open") or 0)
    last = float(ext.get("last") or 0)
    if op <= 0 or last <= 0:
        return None
    move = (last / op - 1.0) * 100.0
    side = str(getattr(candidate.side, "value", candidate.side) or "").upper()
    return move if side == "CALL" else -move


def falling_weak_index_blocked(
    candidate: Any, off_high_pct: Optional[float], *, settings: Any,
) -> tuple[bool, dict[str, Any]]:
    """Falling premium + index not moving with the trade → no entry (CE/PE symmetric).

    Nov 25–26 losers: SENSEX 83600 PE (−₹18.4k), 84400 CE (−₹15.9k), 83900 CE (−₹5.2k) and
    Nov 12 SENSEX PE (−₹9.1k) were all bought 10–20 % below the 5-min premium high while the
    index had moved < 0.35 % in the trade's direction. The falling-premium winners (Nov 05
    SENSEX CE +₹23k/+₹29k, Nov 06 NIFTY CE +₹36.5k, Nov 23 NIFTY PE +₹25.5k) came with the
    index already 0.8–2.0 % in their direction — those stay on the lift-confirm path.
    Tape grid (Nov 02–Dec 07): the blocked group averaged −0.4 % … −3.9 %/trade in 3 of 4
    side-halves; Nov 02–20 CALL +0.8 % vs +2.8 % for untouched entries.
    """
    meta: dict[str, Any] = {}
    if not bool(getattr(settings, "falling_weak_index_block_enabled", False)):
        return False, meta
    if off_high_pct is None:
        return False, meta
    raw = str(getattr(settings, "falling_weak_index_symbols_csv", "NIFTY,SENSEX") or "")
    symbols = {s.strip().upper() for s in raw.split(",") if s.strip()}
    sym = str(getattr(candidate, "symbol", "") or "").upper()
    if "*" not in symbols and sym not in symbols:
        return False, meta
    min_off = float(getattr(settings, "falling_weak_index_min_off_high_pct", 10.0) or 10.0)
    if off_high_pct > -min_off:
        return False, meta
    day = _index_day_move_with_side(candidate)
    need = float(getattr(settings, "falling_weak_index_min_index_day_move_pct", 0.5) or 0.0)
    meta.update(
        fallingWeakIndex=True,
        offRecentHighPct=round(off_high_pct, 2),
        indexDayMoveWithSidePct=None if day is None else round(day, 3),
        minIndexDayMovePct=need,
    )
    if day is None:
        meta["fallingWeakIndex"] = "no_index_data"
        return False, meta  # fail open: no index read → lift-confirm decides
    if day < need:
        return True, meta
    meta["fallingWeakIndex"] = "index_strong_keep"
    return False, meta


def _index_trend_against(side: str, chart: Any) -> Optional[bool]:
    """5m index trend against the trade: EMA9/EMA21 and MACD histogram both opposite.

    CALL: ema9 < ema21 and macdHistogram < 0.  PUT: ema9 > ema21 and macdHistogram > 0.
    None when the chart has no EMA read (fail open).
    """
    e9 = float(getattr(chart, "ema9", 0) or 0)
    e21 = float(getattr(chart, "ema21", 0) or 0)
    if e9 <= 0 or e21 <= 0:
        return None
    hist = float(getattr(chart, "macdHistogram", 0) or 0)
    if side == "CALL":
        return e9 < e21 and hist < 0
    return e9 > e21 and hist > 0


def expiry_counter_trend_blocked(
    candidate: Any,
    *,
    settings: Any,
    now: Optional[float] = None,
) -> tuple[bool, str, dict[str, Any]]:
    """Expiry day + index trend against the trade → enter only on a breakout or confirmation.

    Dec 08 NIFTY 25800 CE (0 DTE, −₹2,168): bought a 3 % bounce at 14:41 while NIFTY's 5m
    trend was down (EMA9 25,966 < EMA21 25,999, MACD hist −6.9) and spot 25,976 was still
    below EMA21; the premium was 4 % under its 5-min high and slid into the stop.

    When the trend is against the side, the entry needs ONE of:
      confirmation — index reclaims EMA21 in the trade's direction
                     (CALL: spot ≥ EMA21, PUT: spot ≤ EMA21);
      breakout     — premium at a new 5-min high (within tolerance of the window high,
                     with enough history to know the high).
    Otherwise skip. CE / PE mirror. With-trend and neutral entries are untouched; of 19
    expiry-day trades Nov 02 – Dec 08 only this one was counter-trend.
    """
    meta: dict[str, Any] = {}
    if not bool(getattr(settings, "expiry_counter_trend_breakout_enabled", False)):
        return False, "ok", meta
    snap = getattr(candidate, "snap", None)
    if snap is None:
        return False, "ok", meta
    try:
        from app.engines.expiry_day_guards import is_symbol_expiry_day

        if not is_symbol_expiry_day(snap):
            return False, "ok", meta
    except Exception:
        return False, "ok", meta
    chart = getattr(snap, "spotChart", None)
    side = str(getattr(candidate.side, "value", candidate.side) or "").upper()
    against = _index_trend_against(side, chart) if chart is not None else None
    if not against:
        return False, "ok", meta

    e21 = float(getattr(chart, "ema21", 0) or 0)
    spot = float(getattr(chart, "spot", 0) or 0) or float(getattr(snap, "spot", 0) or 0)
    confirmed = spot > 0 and (spot >= e21 if side == "CALL" else spot <= e21)

    prem = float(getattr(candidate, "premium", 0) or 0)
    lookback = float(getattr(settings, "expiry_counter_trend_breakout_lookback_seconds", 300.0) or 300.0)
    min_hist = float(getattr(settings, "expiry_counter_trend_breakout_min_history_seconds", 240.0) or 0.0)
    tol = float(getattr(settings, "expiry_counter_trend_breakout_tolerance_pct", 0.5) or 0.0)
    _roll_day()
    t = time.time() if now is None else now
    off, span = premium_off_recent_high(_key(candidate), prem, t, lookback) if prem > 0 else (None, 0.0)
    breakout = off is not None and span >= min_hist and off >= -tol

    meta.update(
        expiryCounterTrend=True,
        indexEma9=round(float(getattr(chart, "ema9", 0) or 0), 2),
        indexEma21=round(e21, 2),
        indexMacdHistogram=round(float(getattr(chart, "macdHistogram", 0) or 0), 3),
        indexSpot=round(spot, 2),
        indexReclaimedEma21=confirmed,
        offRecentHighPct=None if off is None else round(off, 2),
        historySeconds=round(span, 1),
        premiumBreakout=breakout,
    )
    if confirmed or breakout:
        meta["expiryCounterTrend"] = "confirmed" if confirmed else "breakout"
        return False, "ok", meta
    return True, "expiry_counter_trend_no_breakout", meta


def _expire(max_wait: float, now: float) -> None:
    for k in [k for k, p in _pending.items() if now - p["armedTs"] > max_wait]:
        del _pending[k]


# Lift-confirm reasons that are only a *wait for the lift* off the low. The dip-recovery rule
# (dip_recovery_owns_rise) has already waited for that lift, so it may step over these two.
# ``falling_premium_weak_index`` is not a wait: it is the Nov 25–26 block (falling premium and an
# index not moving with the trade) and stays in force for every side (Dec 29).
LIFT_WAIT_REASONS = frozenset({"lift_confirm_armed", "lift_confirm_waiting"})


def dip_recovery_may_own_lift_block(blocked: bool, reason: str) -> bool:
    """True only for a lift-confirm *wait*; never for the falling-premium weak-index block."""
    return bool(blocked) and str(reason or "") in LIFT_WAIT_REASONS


def lift_confirm_blocked(
    candidate: Any,
    *,
    settings: Any,
    now: Optional[float] = None,
) -> tuple[bool, str, dict[str, Any]]:
    """Called once every other confirmation has passed, right before the order.

    First pass arms the key (low = current premium) and blocks. Later passes update the
    low and allow the order only once premium ≥ low × (1 + min_lift_pct / 100).
    """
    enabled, min_lift, max_wait, _ = _params(settings)
    if not enabled or str(getattr(candidate, "mode", "") or "") != "explosion":
        return False, "ok", {}
    _roll_day()
    t = time.time() if now is None else now
    _expire(max_wait, t)
    prem = float(getattr(candidate, "premium", 0) or 0)
    if prem <= 0:
        return False, "ok", {}
    k = _key(candidate)
    p = _pending.get(k)
    if p is None:
        cut, lookback, min_hist = _falling_params(settings)
        off, span = premium_off_recent_high(k, prem, t, lookback)
        if cut > 0:
            # Only a falling premium waits; no / too-short history → enter now (old book).
            if off is None or span < min_hist or off > -cut:
                return False, "lift_confirm_not_falling", {
                    "liftConfirm": "not_falling",
                    "offRecentHighPct": None if off is None else round(off, 2),
                    "historySeconds": round(span, 1), "fallingCutPct": cut,
                }
        off_pct = off
        weak, weak_meta = falling_weak_index_blocked(candidate, off, settings=settings)
        if weak:
            return True, "falling_premium_weak_index", {"liftConfirm": "falling_weak_index", **weak_meta}
        _pending[k] = {
            "key": k, "candidate": candidate, "armedTs": t, "armedPremium": prem,
            "low": prem, "lastPremium": prem, "lastRetryTs": 0.0,
        }
        return True, "lift_confirm_armed", {
            "liftConfirm": "armed", "armedPremium": round(prem, 2),
            "offRecentHighPct": None if off_pct is None else round(off_pct, 2),
            "needPremium": round(prem * (1 + min_lift / 100), 2), "minLiftPct": min_lift,
        }
    p["candidate"] = candidate
    p["low"] = min(p["low"], prem)
    p["lastPremium"] = prem
    need = p["low"] * (1 + min_lift / 100)
    meta = {
        "armedPremium": round(p["armedPremium"], 2), "low": round(p["low"], 2),
        "needPremium": round(need, 2), "premium": round(prem, 2),
        "liftPct": round((prem / p["low"] - 1) * 100, 2) if p["low"] > 0 else 0.0,
        "waitedSeconds": round(t - p["armedTs"], 1), "minLiftPct": min_lift,
    }
    if prem >= need - 1e-9:
        del _pending[k]
        return False, "lift_confirm_ok", {"liftConfirm": "lifted", **meta}
    return True, "lift_confirm_waiting", {"liftConfirm": "waiting", **meta}


def observe_lift_confirm(snapshots: dict[str, Any], *, settings: Any, now: Optional[float] = None) -> None:
    """Every cycle: move each armed key's low down with the live premium (no orders)."""
    enabled, _, max_wait, _ = _params(settings)
    if not enabled:
        return
    _roll_day()
    t = time.time() if now is None else now
    for sym, snap in (snapshots or {}).items():
        for row in getattr(snap, "heatmap", None) or []:
            strike = float(getattr(row, "strike", 0) or 0)
            for side, px in (("CALL", getattr(row, "callLtp", None)), ("PUT", getattr(row, "putLtp", None))):
                if px and px > 0 and strike > 0:
                    record_premium(f"{str(sym).upper()}:{side}:{strike:g}", float(px), t)
    if not _pending:
        return
    _expire(max_wait, t)
    from app.engines.snapshot_fast import resolve_trade_premium

    for p in _pending.values():
        c = p["candidate"]
        snap = (snapshots or {}).get(str(c.symbol).upper())
        if snap is None:
            continue
        try:
            prem = resolve_trade_premium(snap, float(c.strike), c.side)
        except Exception:
            prem = None
        if prem and prem > 0:
            p["low"] = min(p["low"], float(prem))
            p["lastPremium"] = float(prem)
            p["lastSnap"] = snap


def due_lift_candidates(*, settings: Any, now: Optional[float] = None) -> list[Any]:
    """Armed candidates whose live premium has lifted enough — re-run through the full
    entry path (all confirmations again) with a fresh snapshot and premium."""
    enabled, min_lift, max_wait, retry_gap = _params(settings)
    if not enabled or not _pending:
        return []
    t = time.time() if now is None else now
    _expire(max_wait, t)
    out = []
    for p in sorted(_pending.values(), key=lambda x: x["armedTs"]):
        if p["lastPremium"] < p["low"] * (1 + min_lift / 100) - 1e-9:
            continue
        if t - p["lastRetryTs"] < retry_gap:
            continue
        p["lastRetryTs"] = t
        c = p["candidate"]
        fresh = {"premium": p["lastPremium"]}
        if p.get("lastSnap") is not None:
            fresh["snap"] = p["lastSnap"]
        try:
            out.append(dataclasses.replace(c, **fresh))
        except TypeError:
            for name, value in fresh.items():
                setattr(c, name, value)
            out.append(c)
    return out


def lift_confirm_summary() -> list[dict[str, Any]]:
    return [
        {k: (round(v, 2) if isinstance(v, float) else v) for k, v in p.items()
         if k in ("key", "armedPremium", "low", "lastPremium", "armedTs")}
        for p in _pending.values()
    ]
