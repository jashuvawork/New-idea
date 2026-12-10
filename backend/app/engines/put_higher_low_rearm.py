"""PUT higher-low re-arm — buy the turn after a "still falling" pre-order cancel.

Problem (Dec 10 SENSEX 84500 PE): at 12:16:35 the selector picked the leg at ₹164 — the
exact bottom of a ₹250 → ₹164 pullback — and the execution chart gate cancelled it three
seconds later (``exec_mtf_premium_1m_fading``). Lift-confirm (wait for a lift off the low,
then buy) never saw it: it runs as the LAST pre-order gate, after the fade check had already
thrown the candidate away. Once the premium turned (₹190 → ₹245 in 4 minutes) the selector's
chase / post-peak / chop guards measured it against the morning low and peak and blocked
every retry. The leg ran to ₹589.

Fix: a PUT candidate cancelled for premium fading is remembered here. Each cycle the low is
tracked; the candidate is handed back to the normal pre-order path (all execution gates,
risk caps and stops re-run — only the selector's chase/score gates are not repeated, as with
lift-confirm) when ALL hold:

* premium lifted ≥ ``min_lift_pct`` (10 %) off its low since the cancel;
* that low is a HIGHER LOW: ≥ ``min_session_lift_pct`` (20 %) above the session low;
* the pullback was deep: the low is ≥ ``min_pullback_pct`` (30 %) below the 30-min high;
* not chased: premium ≤ cancel price × (1 + ``max_above_armed_pct``) and the low never
  fell more than ``max_drop_below_armed_pct`` below the cancel price;
* within ``watch_seconds`` (20 min) of the cancel, 10:00–14:45 IST, ≤ 2 entries/day,
  ≥ 15 min apart.

Evidence — 27 sessions (Nov 02 – Dec 10): replay of THIS module minute-by-minute on every
fade-cancelled leg (radar funnel + premium tape), max 2/day:

* PUT: 17 trades / 10 days, 10 winners. With an 18 % stop + trailing lock (≈ the bot's
  explosion stop band) PF 1.6 (Nov 02–20: 1.8, Nov 23–Dec 10: 1.4); 20 %/+40 % exits
  PF 1.9; a tight 12–15 % stop is ≈ breakeven (PF 0.9) — the edge needs room to breathe.
  Dec 10: 84500 PE ₹176 at 10:09 (+33–39 %), 84300 PE ₹138 at 10:58 (stopped).
* CALL, same code: 19 trades PF 0.36–0.46 (loses) → PUT only by default (documented CE/PE
  asymmetry; ``put_higher_low_rearm_sides_csv`` can add CALL if evidence changes).
* Re-buying every lift without the higher-low / deep-pullback filter loses on both sides
  (CALL PF 0.6–0.95, PUT 0.74–0.87) — the filter is the edge, not the retry.
* The first lift after the latest cancel is the decision: measuring from an older, lower
  low, or waiting for a later qualifying print, turns the same rule into breakeven.
"""

from __future__ import annotations

import dataclasses
import time
from datetime import datetime
from typing import Any, Optional
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")

_pending: dict[str, dict[str, Any]] = {}
_entries: list[tuple[float, str]] = []
_day: Optional[str] = None

META_KEY = "putHigherLowRearm"


def _side_u(side: Any) -> str:
    raw = str(getattr(side, "value", side) or "").upper()
    if raw in {"CALL", "CE", "C"}:
        return "CALL"
    if raw in {"PUT", "PE", "P"}:
        return "PUT"
    return raw


def _key(symbol: Any, strike: Any, side: Any) -> str:
    return f"{str(symbol).upper()}:{_side_u(side)}:{float(strike):g}"


def _cand_key(candidate: Any) -> str:
    return _key(candidate.symbol, candidate.strike, candidate.side)


def _roll_day(now: float) -> None:
    global _day
    d = datetime.fromtimestamp(now, IST).strftime("%Y-%m-%d")
    if d != _day:
        _day = d
        _pending.clear()
        _entries.clear()


def reset_put_higher_low_rearm() -> None:
    global _day
    _pending.clear()
    _entries.clear()
    _day = None


def _csv(settings: Any, name: str, default: str) -> set[str]:
    raw = str(getattr(settings, name, default) or "")
    return {s.strip().upper() for s in raw.split(",") if s.strip()}


def _hm(raw: str, default: int) -> int:
    try:
        h, m = str(raw).split(":")
        return int(h) * 60 + int(m)
    except Exception:
        return default


def _in_window(now: float, settings: Any) -> bool:
    local = datetime.fromtimestamp(now, IST)
    cur = local.hour * 60 + local.minute
    start = _hm(getattr(settings, "put_higher_low_rearm_start_hm", "10:00"), 600)
    end = _hm(getattr(settings, "put_higher_low_rearm_end_hm", "14:45"), 885)
    return start <= cur <= end


def _f(settings: Any, name: str, default: float) -> float:
    try:
        return float(getattr(settings, name, default))
    except (TypeError, ValueError):
        return default


def _enabled(settings: Any) -> bool:
    return bool(getattr(settings, "put_higher_low_rearm_enabled", False))


def arm_on_fade_reject(
    candidate: Any, reason: str, *, settings: Any, now: Optional[float] = None,
) -> bool:
    """Remember a candidate the pre-order path cancelled for premium fading."""
    if not _enabled(settings) or candidate is None:
        return False
    t = time.time() if now is None else now
    _roll_day(t)
    if str(reason or "").upper() not in _csv(
        settings,
        "put_higher_low_rearm_reasons_csv",
        "exec_mtf_premium_1m_fading,exec_mtf_premium_5m_fading,exec_premium_fading_at_execution",
    ):
        return False
    if _side_u(candidate.side) not in _csv(settings, "put_higher_low_rearm_sides_csv", "PUT"):
        return False
    if not _in_window(t, settings):
        return False
    prem = float(getattr(candidate, "premium", 0) or 0)
    if prem <= 0:
        return False
    k = _cand_key(candidate)
    p = _pending.get(k)
    if p is None:
        _pending[k] = {
            "key": k, "candidate": candidate, "armedTs": t, "armedPremium": prem,
            "low": prem, "lastPremium": prem, "lastRetryTs": 0.0, "lastSnap": None,
        }
    else:
        # A fresh cancel restarts the watch from this price: the lift is measured off the
        # low made AFTER the latest cancel (an older, lower low would count plain bounces).
        p.update(candidate=candidate, armedTs=t, armedPremium=prem,
                 low=prem, lastPremium=prem)
    return True


def _expire(settings: Any, now: float) -> None:
    watch = _f(settings, "put_higher_low_rearm_watch_seconds", 1200.0)
    max_drop = _f(settings, "put_higher_low_rearm_max_drop_below_armed_pct", 30.0) / 100.0
    for k in list(_pending):
        p = _pending[k]
        if now - p["armedTs"] > watch or p["low"] < p["armedPremium"] * (1 - max_drop):
            del _pending[k]


def observe_put_higher_low_rearm(
    snapshots: dict[str, Any], *, settings: Any, now: Optional[float] = None,
) -> None:
    """Every cycle: track each armed leg's low with the live premium (no orders)."""
    if not _enabled(settings) or not _pending:
        return
    t = time.time() if now is None else now
    _roll_day(t)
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
    _expire(settings, t)


def _window_high(symbol: str, strike: float, side: Any, lookback: float) -> Optional[float]:
    try:
        from app.engines.explosion_detector import option_premium_series

        series = option_premium_series(symbol, strike, side, lookback_seconds=lookback)
    except Exception:
        return None
    vals = [float(px) for _, px in series or [] if px and px > 0]
    return max(vals) if vals else None


def _session_low(symbol: str, strike: float, side: Any) -> Optional[float]:
    try:
        from app.engines.explosion_detector import get_session_low_premium

        low = float(get_session_low_premium(symbol, strike, side) or 0)
    except Exception:
        return None
    return low if low > 0 else None


def evaluate_rearm(
    p: dict[str, Any],
    *,
    settings: Any,
    now: float,
    session_low: Optional[float] = None,
    window_high: Optional[float] = None,
) -> tuple[bool, str, dict[str, Any]]:
    """Trigger check for one armed leg (pure given session_low / window_high)."""
    armed = float(p["armedPremium"])
    low = float(p["low"])
    prem = float(p["lastPremium"])
    min_lift = _f(settings, "put_higher_low_rearm_min_lift_pct", 10.0)
    max_above = _f(settings, "put_higher_low_rearm_max_above_armed_pct", 30.0)
    min_sess = _f(settings, "put_higher_low_rearm_min_session_lift_pct", 20.0)
    min_pull = _f(settings, "put_higher_low_rearm_min_pullback_pct", 30.0)
    meta: dict[str, Any] = {
        "active": False, "key": p["key"], "armedPremium": round(armed, 2),
        "low": round(low, 2), "premium": round(prem, 2),
        "liftPct": round((prem / low - 1) * 100, 2) if low > 0 else 0.0,
        "waitedSeconds": round(now - p["armedTs"], 1),
    }
    if low <= 0 or prem < low * (1 + min_lift / 100) - 1e-9:
        return False, "no_lift", meta
    if prem > armed * (1 + max_above / 100) + 1e-9:
        return False, "chased_above_armed", meta
    c = p["candidate"]
    if session_low is None:
        session_low = _session_low(c.symbol, float(c.strike), c.side)
    if window_high is None:
        window_high = _window_high(
            c.symbol, float(c.strike), c.side,
            _f(settings, "put_higher_low_rearm_pullback_lookback_seconds", 1800.0),
        )
    if not session_low or not window_high:
        return False, "no_history", meta
    sess_lift = (low / session_low - 1) * 100
    pullback = (1 - low / window_high) * 100
    meta.update(sessionLow=round(session_low, 2), sessionLiftPct=round(sess_lift, 2),
                windowHigh=round(window_high, 2), pullbackPct=round(pullback, 2))
    if sess_lift < min_sess:
        return False, "not_higher_low", meta
    if pullback < min_pull:
        return False, "shallow_pullback", meta
    meta["active"] = True
    return True, "ok", meta


def _cap_ok(settings: Any, now: float) -> tuple[bool, str]:
    cap = int(_f(settings, "put_higher_low_rearm_max_entries_per_day", 2))
    gap = _f(settings, "put_higher_low_rearm_min_gap_minutes", 15.0) * 60
    if len(_entries) >= cap:
        return False, "daily_cap"
    if _entries and now - max(t for t, _ in _entries) < gap:
        return False, "min_gap"
    return True, "ok"


def due_put_higher_low_rearm_candidates(
    *, settings: Any, now: Optional[float] = None,
) -> list[Any]:
    """Armed legs that lifted off a higher low after a deep pullback — re-run them through
    the full pre-order path. Each returned candidate carries ``pretrade_meta[META_KEY]``."""
    if not _enabled(settings) or not _pending:
        return []
    t = time.time() if now is None else now
    _roll_day(t)
    _expire(settings, t)
    if not _in_window(t, settings):
        return []
    ok, _ = _cap_ok(settings, t)
    if not ok:
        return []
    retry_gap = _f(settings, "put_higher_low_rearm_retry_min_interval_seconds", 20.0)
    out = []
    for p in sorted(_pending.values(), key=lambda x: x["armedTs"]):
        if t - p["lastRetryTs"] < retry_gap:
            continue
        fire, reason, meta = evaluate_rearm(p, settings=settings, now=t)
        if not fire:
            if reason in {"not_higher_low", "shallow_pullback", "chased_above_armed"}:
                # The first lift off the low is the decision: if it is not a higher low
                # after a deep pullback, it is a bounce — stop watching (no fishing for a
                # later qualifying print). A fresh fade cancel re-arms.
                _pending.pop(p["key"], None)
            continue
        p["lastRetryTs"] = t
        c = p["candidate"]
        pre = dict(getattr(c, "pretrade_meta", None) or {})
        pre[META_KEY] = meta
        fresh: dict[str, Any] = {"premium": p["lastPremium"], "pretrade_meta": pre}
        if p.get("lastSnap") is not None:
            fresh["snap"] = p["lastSnap"]
        try:
            out.append(dataclasses.replace(c, **fresh))
        except TypeError:
            for name, value in fresh.items():
                setattr(c, name, value)
            out.append(c)
    return out


def candidate_is_rearm(candidate: Any) -> bool:
    pre = getattr(candidate, "pretrade_meta", None) or {}
    return bool((pre.get(META_KEY) or {}).get("active"))


def record_put_higher_low_rearm_entry(
    symbol: Any, strike: Any, side: Any, at: Any = None,
) -> None:
    """Count an opened re-arm entry toward the daily cap and drop its pending record."""
    if isinstance(at, datetime):
        ts = at.timestamp()
    elif isinstance(at, str):
        try:
            ts = datetime.fromisoformat(at).timestamp()
        except ValueError:
            ts = time.time()
    elif isinstance(at, (int, float)):
        ts = float(at)
    else:
        ts = time.time()
    _roll_day(ts)
    k = _key(symbol, strike, side)
    _entries.append((ts, k))
    _pending.pop(k, None)


def entry_context_used_rearm(ctx: Any) -> bool:
    if not isinstance(ctx, dict):
        return False
    return bool((ctx.get(META_KEY) or {}).get("active"))


def put_higher_low_rearm_summary(settings: Any, now: Optional[float] = None) -> dict[str, Any]:
    t = time.time() if now is None else now
    _roll_day(t)
    return {
        "enabled": _enabled(settings),
        "sides": sorted(_csv(settings, "put_higher_low_rearm_sides_csv", "PUT")),
        "window": [
            str(getattr(settings, "put_higher_low_rearm_start_hm", "10:00")),
            str(getattr(settings, "put_higher_low_rearm_end_hm", "14:45")),
        ],
        "minLiftPct": _f(settings, "put_higher_low_rearm_min_lift_pct", 10.0),
        "minSessionLiftPct": _f(settings, "put_higher_low_rearm_min_session_lift_pct", 20.0),
        "minPullbackPct": _f(settings, "put_higher_low_rearm_min_pullback_pct", 30.0),
        "maxEntriesPerDay": int(_f(settings, "put_higher_low_rearm_max_entries_per_day", 2)),
        "entriesToday": len(_entries),
        "entryKeys": [k for _, k in _entries],
        "armed": [
            {"key": p["key"], "armedPremium": round(p["armedPremium"], 2),
             "low": round(p["low"], 2), "lastPremium": round(p["lastPremium"], 2)}
            for p in _pending.values()
        ],
    }
