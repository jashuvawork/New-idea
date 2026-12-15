"""CALL steady-climb chase waiver.

A CALL premium that has been climbing *steadily* for 20 minutes, with the index rising
behind it, is a trend, not a chase. The chase guards measure distance from an earlier
low (session trough, local base, FVQ ceiling) and so block exactly these grinds.

Evidence (27 sessions, Nov 02 – Dec 10 radar tape; replay of THIS module on every
chase-blocked moment at its exact timestamp, one lot, max 2/day, 15 min apart):

* CALL: 27 trades / 17 days, PF 1.34–1.95 across four exit styles (+₹7k to +₹17k per
  lot), positive in both halves of the sample, leave-one-day-out PF ≥ 1.3.
* PUT, same code with ``call_steady_climb_sides_csv=PUT``: 30 trades, PF 0.06–0.37
  (−₹18k to −₹33k per lot). Steady PUT climbs in this sample mostly reversed, so the
  waiver is CALL-only on purpose (documented CE/PE asymmetry — see AGENTS.md).
* Post-peak exhaustion (``explosion_post_peak_chase*``) is NOT waived: every steady CALL
  climb it blocked lost.

The check reads the detector's own premium history (~3 s samples), buckets it into
30 s bars, and requires all of:

* premium up ≥ ``min_rise_pct`` over the last ``window_seconds``;
* ≥ ``min_up_bar_share`` of 30 s bars rising, and no single bar doing more than
  ``max_jump_share`` of the rise (a grind, not one spike);
* premium within ``max_off_recent_high_pct`` of its 15-min high (still climbing);
* premium ≥ ``min_session_lift_pct`` above its session low (the chase guards' own zone);
* index 15-min momentum ≥ ``min_index_mom15_pct`` in the CALL direction;
* 10:00–14:45 IST, at most ``max_entries_per_day`` waived entries, ``min_gap_minutes`` apart.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any, Mapping, Optional, Sequence
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")

# Recent grants (contract key -> (granted_at, meta)) so the entry path can tag the trade.
_grants: dict[str, tuple[datetime, dict[str, Any]]] = {}
# Entries opened under the waiver today: [(opened_at, key)].
_entries: list[tuple[datetime, str]] = []
_entries_day: Optional[str] = None

_GRANT_TTL_SECONDS = 180.0


def _now(now: Optional[datetime] = None) -> datetime:
    current = now or datetime.now(IST)
    if current.tzinfo is None:
        return current.replace(tzinfo=IST)
    return current.astimezone(IST)


def _side_val(side: Any) -> str:
    return str(getattr(side, "value", side) or "").upper()


def _num(value: Any) -> float:
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def _key(symbol: str, strike: float, side: Any) -> str:
    return f"{str(symbol or '').upper()}:{_side_val(side)}:{float(strike or 0):g}"


def _hm_minutes(text: str, default: int) -> int:
    try:
        h, m = str(text).split(":")
        return int(h) * 60 + int(m)
    except (ValueError, AttributeError):
        return default


def _sides(settings: Any) -> set[str]:
    csv = str(getattr(settings, "call_steady_climb_sides_csv", "CALL") or "CALL")
    return {s.strip().upper() for s in csv.split(",") if s.strip()}


def _roll(now: datetime) -> None:
    global _entries_day
    day = now.strftime("%Y-%m-%d")
    if day != _entries_day:
        _entries_day = day
        _entries.clear()
        _grants.clear()


def steady_climb_features(
    samples: Sequence[tuple[float, float]],
    *,
    now_ts: float,
    window_seconds: float = 1200.0,
    bar_seconds: float = 30.0,
    recent_high_seconds: float = 900.0,
) -> dict[str, float]:
    """Pure: climb metrics from (epoch_seconds, premium) samples. Empty dict = not enough data."""
    if not samples:
        return {}
    start = now_ts - window_seconds
    window = [(t, p) for t, p in samples if t >= start - 1e-6 and p > 0]
    if len(window) < 6:
        return {}
    span = window[-1][0] - window[0][0]
    if span < window_seconds * 0.85:
        return {}
    bars: dict[int, float] = {}
    for t, p in window:
        bars[int((t - start) // bar_seconds)] = p  # last price per bar
    series = [bars[i] for i in sorted(bars)]
    if len(series) < 6 or series[0] <= 0:
        return {}
    steps = [b - a for a, b in zip(series, series[1:])]
    net = series[-1] - series[0]
    up_share = sum(1 for x in steps if x > 0) / len(steps)
    jump_share = (max(steps) / net) if net > 0 else 9.0
    current = window[-1][1]
    recent = [p for t, p in window if t >= now_ts - recent_high_seconds]
    recent_high = max(recent) if recent else current
    return {
        "risePct": round((series[-1] / series[0] - 1.0) * 100.0, 2),
        "upBarShare": round(up_share, 3),
        "maxJumpShare": round(jump_share, 3),
        "offRecentHighPct": round((current / recent_high - 1.0) * 100.0, 2) if recent_high > 0 else 0.0,
        "bars": float(len(series)),
    }


def _entry_cap_ok(now: datetime, settings: Any) -> tuple[bool, str]:
    cap = int(getattr(settings, "call_steady_climb_max_entries_per_day", 2) or 0)
    if cap <= 0:
        return False, "cap_zero"
    if len(_entries) >= cap:
        return False, "daily_cap"
    gap = float(getattr(settings, "call_steady_climb_min_gap_minutes", 15.0) or 0.0)
    if _entries and (now - _entries[-1][0]) < timedelta(minutes=gap):
        return False, "min_gap"
    return True, ""


def evaluate_call_steady_climb(
    symbol: str,
    strike: float,
    side: Any,
    premium: float,
    snap: Any,
    *,
    samples: Optional[Sequence[tuple[float, float]]] = None,
    session_low: Optional[float] = None,
    now: Optional[datetime] = None,
    settings: Any = None,
) -> tuple[bool, dict[str, Any]]:
    """True when the contract is in a steady CALL climb that should not be called a chase."""
    from app.config import get_settings

    settings = settings or get_settings()
    meta: dict[str, Any] = {"lane": "call_steady_climb"}
    if not bool(getattr(settings, "call_steady_climb_chase_waiver_enabled", False)):
        return False, {**meta, "skip": "disabled"}
    side_v = _side_val(side)
    if side_v not in _sides(settings):
        return False, {**meta, "skip": "side"}
    if snap is None or not symbol or _num(strike) <= 0 or _num(premium) <= 0:
        return False, {**meta, "skip": "no_context"}
    current = _now(now)
    _roll(current)
    minutes = current.hour * 60 + current.minute
    start = _hm_minutes(getattr(settings, "call_steady_climb_start_hm", "10:00"), 600)
    end = _hm_minutes(getattr(settings, "call_steady_climb_end_hm", "14:45"), 885)
    if not (start <= minutes <= end):
        return False, {**meta, "skip": "window"}
    cap_ok, cap_reason = _entry_cap_ok(current, settings)
    if not cap_ok:
        return False, {**meta, "skip": cap_reason}

    chart = getattr(snap, "spotChart", None)
    mom15 = _num(getattr(chart, "momentum15Pct", 0)) * (1.0 if side_v == "CALL" else -1.0)
    min_idx = float(getattr(settings, "call_steady_climb_min_index_mom15_pct", 0.05) or 0.0)
    meta["indexMom15Pct"] = round(mom15, 3)
    if mom15 < min_idx - 1e-9:
        return False, {**meta, "skip": "index"}

    if samples is None or session_low is None:
        from app.engines.explosion_detector import (
            get_session_low_premium,
            option_premium_series,
        )

        window_s = float(getattr(settings, "call_steady_climb_window_seconds", 1200.0) or 1200.0)
        if samples is None:
            samples = option_premium_series(symbol, strike, side_v, lookback_seconds=window_s + 60)
        if session_low is None:
            session_low = get_session_low_premium(symbol, strike, side_v)
    low = _num(session_low)
    lift = ((float(premium) / low) - 1.0) * 100.0 if low > 0 else 0.0
    meta["sessionLiftPct"] = round(lift, 1)
    if lift < float(getattr(settings, "call_steady_climb_min_session_lift_pct", 50.0) or 0.0) - 1e-9:
        return False, {**meta, "skip": "session_lift"}

    feats = steady_climb_features(
        samples or [],
        now_ts=current.timestamp(),
        window_seconds=float(getattr(settings, "call_steady_climb_window_seconds", 1200.0) or 1200.0),
        bar_seconds=float(getattr(settings, "call_steady_climb_bar_seconds", 30.0) or 30.0),
    )
    if not feats:
        return False, {**meta, "skip": "history"}
    meta.update(feats)
    if feats["risePct"] < float(getattr(settings, "call_steady_climb_min_rise_pct", 15.0) or 0.0):
        return False, {**meta, "skip": "rise"}
    if feats["upBarShare"] < float(getattr(settings, "call_steady_climb_min_up_bar_share", 0.55) or 0.0):
        return False, {**meta, "skip": "up_bars"}
    if feats["maxJumpShare"] > float(getattr(settings, "call_steady_climb_max_jump_share", 0.35) or 1.0):
        return False, {**meta, "skip": "jump"}
    max_off = float(getattr(settings, "call_steady_climb_max_off_recent_high_pct", 5.0) or 0.0)
    if feats["offRecentHighPct"] < -max_off - 1e-9:
        return False, {**meta, "skip": "off_high"}
    meta["active"] = True
    return True, meta


def call_steady_climb_chase_waiver(
    event: Any,
    snap: Any,
    *,
    now: Optional[datetime] = None,
    settings: Any = None,
) -> tuple[bool, dict[str, Any]]:
    """Convenience wrapper for explosion events / candidates (symbol, strike, side, premium)."""
    if event is None:
        return False, {}
    return evaluate_call_steady_climb(
        str(getattr(event, "symbol", "") or getattr(snap, "symbol", "") or ""),
        _num(getattr(event, "strike", 0)),
        getattr(event, "side", ""),
        _num(getattr(event, "premium", 0)),
        snap,
        now=now,
        settings=settings,
    )


def mark_chase_waived(
    symbol: str,
    strike: float,
    side: Any,
    meta: Mapping[str, Any] | None,
    reason: str,
    *,
    now: Optional[datetime] = None,
) -> None:
    """Record that a chase guard was actually skipped for this contract (tags the entry)."""
    from app.engines.shadow_context import quiet

    if quiet():  # shadow re-runs must not grant live waiver memory
        return
    current = _now(now)
    _roll(current)
    key = _key(symbol, strike, side)
    prev = _grants.get(key)
    waived = list((prev[1].get("waivedGuards") or []) if prev else [])
    if reason and reason not in waived:
        waived.append(str(reason))
    _grants[key] = (current, {**dict(meta or {}), "waivedGuards": waived})


def mark_event_chase_waived(event: Any, meta: Mapping[str, Any] | None, reason: str) -> None:
    mark_chase_waived(
        str(getattr(event, "symbol", "") or ""),
        _num(getattr(event, "strike", 0)),
        getattr(event, "side", ""),
        meta,
        reason,
    )


def recent_grant(symbol: str, strike: float, side: Any, *, now: Optional[datetime] = None) -> dict[str, Any]:
    """Waiver meta granted for this contract in the last few minutes, else {}."""
    current = _now(now)
    hit = _grants.get(_key(symbol, strike, side))
    if not hit:
        return {}
    at, meta = hit
    if (current - at).total_seconds() > _GRANT_TTL_SECONDS:
        return {}
    return dict(meta)


def record_call_steady_climb_entry(
    symbol: str,
    strike: float,
    side: Any,
    *,
    at: Optional[datetime] = None,
) -> None:
    """Count one entry opened under the waiver (daily cap / spacing)."""
    when = _now(at)
    _roll(when)
    _entries.append((when, _key(symbol, strike, side)))
    _entries.sort(key=lambda e: e[0])


def entry_context_used_waiver(ctx: Mapping[str, Any] | None) -> bool:
    return isinstance(ctx, Mapping) and bool((ctx.get("callSteadyClimbWaiver") or {}).get("active"))


def call_steady_climb_summary(settings: Any = None, *, now: Optional[datetime] = None) -> dict[str, Any]:
    from app.config import get_settings

    settings = settings or get_settings()
    current = _now(now)
    _roll(current)
    return {
        "enabled": bool(getattr(settings, "call_steady_climb_chase_waiver_enabled", False)),
        "sides": sorted(_sides(settings)),
        "window": f"{getattr(settings, 'call_steady_climb_start_hm', '10:00')}-"
        f"{getattr(settings, 'call_steady_climb_end_hm', '14:45')}",
        "minRisePct": float(getattr(settings, "call_steady_climb_min_rise_pct", 15.0)),
        "minUpBarShare": float(getattr(settings, "call_steady_climb_min_up_bar_share", 0.55)),
        "maxJumpShare": float(getattr(settings, "call_steady_climb_max_jump_share", 0.35)),
        "minSessionLiftPct": float(getattr(settings, "call_steady_climb_min_session_lift_pct", 50.0)),
        "minIndexMom15Pct": float(getattr(settings, "call_steady_climb_min_index_mom15_pct", 0.05)),
        "maxEntriesPerDay": int(getattr(settings, "call_steady_climb_max_entries_per_day", 2)),
        "entriesToday": len(_entries),
        "entryKeys": [k for _, k in _entries],
    }


def reset_call_steady_climb_state() -> None:
    """Tests only."""
    global _entries_day
    _grants.clear()
    _entries.clear()
    _entries_day = None
