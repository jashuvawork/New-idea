"""Never sell a profit-protection exit below entry — below entry only the stop loss sells.

Dec 21 NIFTY 25450 PE (LIVE): entry 35.95, peak 45.95. The 75% peak-keep line was
43.45, but the trail sold at 35.55 (-0.4 pt) after the price had already fallen back
through entry. A profit lock that sells at a loss locks no profit — it only turns a
live position into a scratch loss right where premium usually bounces.

When the exit price is under entry, profit-protection exits (peak keep, ladders,
TP rungs, trails, givebacks, breakeven scratches) are held. The stop-loss family
(planned/structural stop, emergency, never-green, failed launch, chop stops, session
close) is untouched, and once the price is back above entry the profit locks resume.

Side-agnostic: CALL and PUT both exit on their own option premium, so the same rule
covers CE and PE.
"""

from __future__ import annotations

from typing import Any, Optional

# Substrings that mark a profit-protection exit. Stop-loss reasons never match:
# explosion_stop_loss, explosion_planned_stop_hit, explosion_emergency_stop,
# explosion_never_green_*, explosion_barely_green_stop, explosion_failed_launch,
# explosion_no_progress, explosion_armed_base_expired, chop_*_stop_loss,
# adaptive_stop_loss, session close.
PROFIT_LOCK_MARKERS: tuple[str, ...] = (
    "peak_keep",
    "profit_ladder",
    "profit_lock",
    "tp_rung",
    "trail",
    "peak_capture",
    "peak_fade",
    "giveback",
    "profit_guard",
    "hole_take",
    "velocity_reversal",
    "breakeven",
    "target_hit",
    "peak_halve",
    "peak_protect",
)

# Reasons that contain a marker but are real stops.
_STOP_REASONS: frozenset[str] = frozenset(
    {
        "explosion_trail_sl_hard_stop",
    }
)


def is_profit_lock_exit(reason: Optional[str]) -> bool:
    r = str(reason or "").lower()
    if not r or r in _STOP_REASONS:
        return False
    if "stop_loss" in r or r.endswith("_stop") or "emergency" in r:
        return False
    return any(m in r for m in PROFIT_LOCK_MARKERS)


def _cfg(settings: Any, name: str, default: Any) -> Any:
    """Typed setting read; anything not of the default's type (e.g. a bare mock) -> default."""
    val = getattr(settings, name, default)
    if isinstance(default, bool):
        return val if isinstance(val, bool) else default
    if isinstance(default, (int, float)):
        if isinstance(val, bool) or not isinstance(val, (int, float)):
            return default
        return val
    return default if val is None else val


def hold_profit_lock_below_entry(
    trade: Any,
    reason: Optional[str],
    exit_premium: float,
    *,
    settings: Any,
) -> bool:
    """True when ``reason`` is a profit lock that would sell under entry — hold instead."""
    if not bool(_cfg(settings, "profit_lock_hold_below_entry_enabled", True)):
        return False
    if not is_profit_lock_exit(reason):
        return False
    try:
        entry = float(getattr(trade, "entryPremium", 0) or 0)
        px = float(exit_premium)
    except (TypeError, ValueError):
        return False
    if entry <= 0 or px <= 0:
        return False
    min_pts = float(_cfg(settings, "profit_lock_hold_below_entry_min_pnl_points", 0.0))
    if px - entry >= min_pts:
        return False
    ctx = dict(getattr(trade, "entryContext", None) or {})
    ctx["profitLockHeldBelowEntry"] = int(ctx.get("profitLockHeldBelowEntry") or 0) + 1
    ctx["profitLockHeldReason"] = str(reason)
    ctx["profitLockHeldPremium"] = round(px, 2)
    trade.entryContext = ctx
    return True


def peak_protect_floor(trade: Any, *, pnl_pts: float, settings: Any) -> Optional[float]:
    """65% peak-protect floor in P&L points, or None until the trade is up ``arm_pct``.

    Peak +10 pt -> floor +6.5 pt; peak +40 pt -> floor +26 pt. Uses the same marked
    P&L the exit stack sees (after modelled exit slippage), so best and now compare
    like for like.
    """
    if not bool(_cfg(settings, "peak_protect_enabled", True)):
        return None
    try:
        entry = float(getattr(trade, "entryPremium", 0) or 0)
        best = max(float(getattr(trade, "bestPnlPoints", 0) or 0), float(pnl_pts))
    except (TypeError, ValueError):
        return None
    if entry <= 0 or best <= 0:
        return None
    arm_pct = float(_cfg(settings, "peak_protect_arm_pct", 5.0))
    if best / entry * 100.0 + 1e-9 < arm_pct:
        return None
    keep = min(0.95, max(0.3, float(_cfg(settings, "peak_protect_keep_ratio", 0.65))))
    return round(best * keep, 4)


def peak_protect_floor_exit(
    trade: Any,
    *,
    pnl_pts: float,
    live_velocity_3s: float,
    settings: Any,
) -> bool:
    """True when price is at/under the 65% floor and not rising back through it.

    A falling or flat print at/under the floor sells. A rising print gets one
    ``peak_protect_rising_touch_points`` of room right at the line; deeper under
    the floor it sells even while bouncing.
    """
    floor = peak_protect_floor(trade, pnl_pts=pnl_pts, settings=settings)
    if floor is None or pnl_pts > floor + 1e-9:
        return False
    touch = max(0.0, float(_cfg(settings, "peak_protect_rising_touch_points", 1.0)))
    try:
        v3 = float(live_velocity_3s or 0.0)
    except (TypeError, ValueError):
        v3 = 0.0
    if v3 > 0 and pnl_pts >= floor - touch - 1e-9:
        return False
    ctx = dict(getattr(trade, "entryContext", None) or {})
    ctx["peakProtectFloorPts"] = round(floor, 2)
    trade.entryContext = ctx
    return True
