"""Base lifecycle shadow — SHADOW ONLY, never orders, never trader state.

Follows every near-the-money option premium (CALL and PUT alike) through a staged base
lifecycle on the premium tape and logs each base from start to launch or failure, with
what happened next:

  POTENTIAL  premium falls ≥ min_drop % off its 15-min high into a new low
  FORMING    the low has held ``hold_seconds`` with no new low
  DEFENDED   after a bounce, a retest held above the low (higher low)
  LAUNCH     breaks the range high after forming, or V-rips ≥ v_launch % within v_window
  FAILED     a print more than ``break_pct`` under the low — the base is dead; a new one
             must start from scratch

Each launch is typed:
  CONTINUATION  the low sits well above the contract's session low (pullback in a rise)
  V_REVERSAL    fast rip off the low with no retest
  ACCUMULATION  long, tight formation before the break
  RANGE_BREAK   anything else that broke out after forming

The live detector's verdict at the same moment (armed base, its level) is logged next to
each event so the two can be compared on identical data. Footprint and depth rows can be
joined offline on ``instrumentKey`` + time.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Iterable, Mapping, Optional

from app.config import get_settings


@dataclass
class _Base:
    stage: str
    low: float
    low_at: datetime
    started_at: datetime
    start_high: float
    drop_pct: float
    spot_at_low: float
    live_armed_at_low: bool
    touches: int = 1
    range_high: float = 0.0  # highest print since the low (before the current one)
    bounce_high: float = 0.0
    retest_low: float = 0.0
    retested: bool = False
    higher_low: bool = False
    stages: list[str] = field(default_factory=list)


@dataclass
class _Pending:
    launch: dict[str, Any]
    at: datetime
    premium: float
    low: float
    hi: float
    lo: float
    first: str = ""
    at5: Optional[float] = None
    at5_stale: bool = False
    last_px: float = 0.0
    last_at: Optional[datetime] = None


@dataclass
class _Contract:
    window: deque = field(default_factory=deque)  # (ts, premium) last 15 min
    session_low: float = 0.0
    base: Optional[_Base] = None
    pending: list[_Pending] = field(default_factory=list)


_state: dict[str, _Contract] = {}
_state_day: dict[str, str] = {"day": ""}


def reset_for_tests() -> None:
    _state.clear()
    _state_day["day"] = ""


def _cfg(settings: Any, name: str, default: float) -> float:
    try:
        return float(getattr(settings, name, default) or default)
    except (TypeError, ValueError):
        return float(default)


def _watched(contracts: Iterable[Mapping[str, Any]], each_side: int) -> list[Mapping[str, Any]]:
    by_symbol: dict[str, list[Mapping[str, Any]]] = {}
    for c in contracts or ():
        if str(c.get("side") or "").upper() in ("CALL", "PUT") and float(c.get("premium") or 0) > 0:
            by_symbol.setdefault(str(c.get("symbol") or "").upper(), []).append(c)
    out: list[Mapping[str, Any]] = []
    for rows in by_symbol.values():
        strikes = sorted({float(r.get("strike") or 0) for r in rows if r.get("strike")})
        if len(strikes) < 2:
            continue
        step = min((b - a for a, b in zip(strikes, strikes[1:]) if b > a), default=0.0)
        atm = float(rows[0].get("atmStrike") or 0)
        if step <= 0 or atm <= 0:
            continue
        lo, hi = atm - each_side * step, atm + each_side * step
        out.extend(r for r in rows if lo - 1e-6 <= float(r.get("strike") or 0) <= hi + 1e-6)
    return out


def _live_armed(contract: Mapping[str, Any]) -> tuple[bool, float]:
    """Peek at the live detector's armed base for this contract (read-only)."""
    try:
        from app.engines.explosion_detector import _armed_base_anchors, _open_key
        from app.models.schemas import Side

        key = _open_key(
            str(contract.get("symbol") or "").upper(),
            float(contract.get("strike") or 0),
            Side(str(contract.get("side") or "").upper()),
        )
        anchor = _armed_base_anchors.get(key)
        if anchor is None:
            return False, 0.0
        return True, round(float(anchor.premium), 2)
    except Exception:
        return False, 0.0


def _side_sign(side: str) -> int:
    return 1 if str(side).upper() == "CALL" else -1


def _ident(c: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "key": str(c.get("key") or ""),
        "symbol": str(c.get("symbol") or "").upper(),
        "side": str(c.get("side") or "").upper(),
        "strike": float(c.get("strike") or 0),
        "instrumentKey": str(c.get("instrumentKey") or ""),
    }


def _base_features(b: _Base, now: datetime, premium: float, spot: float, side: str) -> dict[str, Any]:
    idx = 0.0
    if b.spot_at_low > 0 and spot > 0:
        idx = _side_sign(side) * (spot - b.spot_at_low) / b.spot_at_low * 100.0
    return {
        "low": round(b.low, 2),
        "lowAt": b.low_at.isoformat(),
        "secondsSinceLow": round((now - b.low_at).total_seconds(), 1),
        "baseAgeSeconds": round((now - b.started_at).total_seconds(), 1),
        "dropIntoLowPct": round(b.drop_pct, 2),
        "offLowPct": round((premium - b.low) / b.low * 100.0, 2) if b.low > 0 else 0.0,
        "rangeHigh": round(b.range_high, 2),
        "rangePct": round((b.range_high - b.low) / b.low * 100.0, 2) if b.low > 0 else 0.0,
        "touches": b.touches,
        "retested": b.retested,
        "higherLow": b.higher_low,
        "stagesReached": list(b.stages),
        "indexWithSidePct": round(idx, 3),
        "liveArmedAtLow": b.live_armed_at_low,
    }


def _classify(b: _Base, now: datetime, session_low: float, settings: Any) -> str:
    cont_pct = _cfg(settings, "base_lifecycle_continuation_above_session_low_pct", 10.0)
    v_window = _cfg(settings, "base_lifecycle_v_window_seconds", 120.0)
    acc_min = _cfg(settings, "base_lifecycle_accumulation_min_seconds", 300.0)
    acc_range = _cfg(settings, "base_lifecycle_accumulation_max_range_pct", 6.0)
    if session_low > 0 and b.low >= session_low * (1.0 + cont_pct / 100.0):
        return "CONTINUATION"
    if (now - b.low_at).total_seconds() <= v_window and not b.retested:
        return "V_REVERSAL"
    rng = (b.range_high - b.low) / b.low * 100.0 if b.low > 0 else 999.0
    if (now - b.low_at).total_seconds() >= acc_min and rng <= acc_range:
        return "ACCUMULATION"
    return "RANGE_BREAK"


def _step_pending(st: _Contract, now: datetime, premium: float, settings: Any) -> list[dict[str, Any]]:
    """Advance pending launch outcomes by one quote.

    Only quotes inside the horizon move the max-up / max-down / first-hit result, and
    the 5 / 15 min changes use the last quote at or before each mark. A quote that
    arrives after a long gap is never read as the price at the mark (flagged stale).
    """
    out: list[dict[str, Any]] = []
    horizon = _cfg(settings, "base_lifecycle_outcome_minutes", 15.0) * 60.0
    win = _cfg(settings, "base_lifecycle_win_pct", 10.0)
    brk = _cfg(settings, "base_lifecycle_break_pct", 2.0)
    max_gap = _cfg(settings, "base_lifecycle_max_quote_gap_seconds", 30.0)
    mark5 = min(300.0, horizon)
    keep: list[_Pending] = []
    for p in st.pending:
        age = (now - p.at).total_seconds()
        if age <= 0:
            keep.append(p)
            continue
        last_at = p.last_at or p.at
        last_px = p.last_px or p.premium
        last_age = (last_at - p.at).total_seconds()
        if p.at5 is None and age >= mark5:
            if age <= mark5 + 1e-9:
                p.at5 = premium
            else:
                # This quote is after the 5-min mark: the price at the mark is the last one before it.
                p.at5 = last_px
                p.at5_stale = (mark5 - last_age) > max_gap
        if age <= horizon + 1e-9:
            p.hi = max(p.hi, premium)
            p.lo = min(p.lo, premium)
            if not p.first:
                if premium <= p.low * (1.0 - brk / 100.0):
                    p.first = "broke_low"
                elif premium >= p.premium * (1.0 + win / 100.0):
                    p.first = f"up_{win:g}pct"
            p.last_px, p.last_at = premium, now
        if age >= horizon:
            at15 = premium if age <= horizon + 1e-9 else (p.last_px or p.premium)
            at15_age = horizon if age <= horizon + 1e-9 else (
                ((p.last_at or p.at) - p.at).total_seconds()
            )
            stale15 = (horizon - at15_age) > max_gap
            row = {
                "event": "BASE_RESULT",
                **{k: p.launch[k] for k in ("baseId", "key", "symbol", "side", "strike", "instrumentKey", "type")},
                "launchPremium": round(p.premium, 2),
                "chg5mPct": round(((p.at5 if p.at5 is not None else at15) - p.premium) / p.premium * 100.0, 2),
                "chg15mPct": round((at15 - p.premium) / p.premium * 100.0, 2),
                "maxUpPct": round((p.hi - p.premium) / p.premium * 100.0, 2),
                "maxDownPct": round((p.lo - p.premium) / p.premium * 100.0, 2),
                "first": p.first or "neither",
            }
            if p.at5_stale or stale15:
                row["staleQuoteGap"] = True
            out.append(row)
        else:
            keep.append(p)
    st.pending = keep
    return out


def observe_tape_batch(
    current: datetime,
    contracts: list[dict[str, Any]],
    snapshots: Mapping[str, Any] | None = None,
    *,
    settings: Any = None,
) -> list[dict[str, Any]]:
    """Advance every watched contract one tape sample; return shadow events to log."""
    settings = settings or get_settings()
    if not bool(getattr(settings, "base_lifecycle_shadow_enabled", True)):
        return []
    day = current.strftime("%Y-%m-%d")
    if _state_day["day"] != day:
        _state.clear()
        _state_day["day"] = day

    each_side = int(_cfg(settings, "base_lifecycle_strikes_each_side", 2))
    min_drop = _cfg(settings, "base_lifecycle_min_drop_pct", 8.0)
    hold = _cfg(settings, "base_lifecycle_hold_seconds", 60.0)
    brk = _cfg(settings, "base_lifecycle_break_pct", 2.0)
    retest_bounce = _cfg(settings, "base_lifecycle_retest_bounce_pct", 3.0)
    v_launch = _cfg(settings, "base_lifecycle_v_launch_pct", 8.0)
    v_window = _cfg(settings, "base_lifecycle_v_window_seconds", 120.0)
    breakout = _cfg(settings, "base_lifecycle_breakout_pct", 1.0)
    max_age = _cfg(settings, "base_lifecycle_max_age_minutes", 45.0) * 60.0
    window_s = 900.0

    events: list[dict[str, Any]] = []
    for c in _watched(contracts, each_side):
        ident = _ident(c)
        if not ident["key"]:
            continue
        premium = float(c.get("premium") or 0)
        spot = float(c.get("spot") or 0)
        st = _state.setdefault(ident["key"], _Contract())
        events.extend(_step_pending(st, current, premium, settings))

        st.window.append((current, premium))
        while st.window and (current - st.window[0][0]).total_seconds() > window_s:
            st.window.popleft()
        st.session_low = premium if st.session_low <= 0 else min(st.session_low, premium)
        win_high = max(p for _, p in st.window)
        # a base starts at a new LOCAL low (last few minutes), so pullbacks inside a rise
        # (continuation bases) count, not only fresh 15-minute lows
        local_s = _cfg(settings, "base_lifecycle_local_low_seconds", 180.0)
        win_low = min(p for t, p in st.window if (current - t).total_seconds() <= local_s)

        b = st.base
        if b is not None and (current - b.started_at).total_seconds() > max_age:
            events.append({"event": "BASE_EXPIRED", **ident, **_base_features(b, current, premium, spot, ident["side"])})
            st.base = b = None

        if b is not None and premium < b.low * (1.0 - brk / 100.0):
            armed, level = _live_armed(c)
            events.append({
                "event": "BASE_FAILED",
                **ident,
                "premium": round(premium, 2),
                "liveArmedNow": armed,
                "liveArmedBase": level,
                **_base_features(b, current, premium, spot, ident["side"]),
            })
            st.base = b = None

        if b is None:
            if win_high > 0 and premium <= win_low + 1e-9 and premium <= win_high * (1.0 - min_drop / 100.0):
                armed, _ = _live_armed(c)
                st.base = _Base(
                    stage="POTENTIAL",
                    low=premium,
                    low_at=current,
                    started_at=current,
                    start_high=win_high,
                    drop_pct=(win_high - premium) / win_high * 100.0,
                    spot_at_low=spot,
                    live_armed_at_low=armed,
                    range_high=premium,
                    stages=["POTENTIAL"],
                )
            continue

        if premium < b.low:  # small undercut: new low, formation evidence restarts
            b.low, b.low_at, b.spot_at_low = premium, current, spot
            b.range_high = b.bounce_high = premium
            b.retested = b.higher_low = False
            b.retest_low = 0.0
            b.touches += 1
            b.stage = "POTENTIAL"
            continue

        since_low = (current - b.low_at).total_seconds()
        launch_type = ""
        if premium >= b.low * (1.0 + v_launch / 100.0) and since_low <= v_window and not b.retested:
            launch_type = "V"
        elif since_low >= hold and b.range_high > 0 and premium >= b.range_high * (1.0 + breakout / 100.0):
            launch_type = "BREAK"

        if launch_type:
            armed, level = _live_armed(c)
            if b.stage not in b.stages:
                b.stages.append(b.stage)
            base_id = f"{ident['key']}@{b.low_at.strftime('%H:%M:%S')}"
            launch = {
                "event": "BASE_LAUNCH",
                "baseId": base_id,
                **ident,
                "type": _classify(b, current, st.session_low, settings),
                "trigger": launch_type,
                "premium": round(premium, 2),
                "sessionLow": round(st.session_low, 2),
                "liveArmedNow": armed,
                "liveArmedBase": level,
                **_base_features(b, current, premium, spot, ident["side"]),
            }
            events.append(launch)
            st.pending.append(_Pending(launch=launch, at=current, premium=premium, low=b.low, hi=premium, lo=premium))
            st.base = None
            continue

        # evidence while the low holds
        if premium <= b.low * 1.02:
            b.touches += 1
        if since_low >= hold and b.stage == "POTENTIAL":
            b.stage = "FORMING"
            b.stages.append("FORMING")
        if premium > b.bounce_high:
            b.bounce_high = premium
        if b.bounce_high >= b.low * (1.0 + retest_bounce / 100.0) and premium <= b.low * (1.0 + retest_bounce / 100.0):
            b.retested = True
            b.retest_low = premium if b.retest_low <= 0 else min(b.retest_low, premium)
        if b.retested and not b.higher_low and b.retest_low > b.low * 1.005 and premium > b.retest_low * 1.01:
            b.higher_low = True
            b.stage = "DEFENDED"
            b.stages.append("DEFENDED")
        b.range_high = max(b.range_high, premium)
    return events
