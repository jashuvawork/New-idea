"""Wide trailing exit for post-open explosion trades (CE + PE alike — premium based).

OFF by default since Dec 17 (``wide_trail_exit_enabled``); see config for the real-trade replay.

Study (Nov 02–Dec 15, picks kept by the with-the-day gate, ₹18k each): the live profit-taking
exits keep ~7% of moves that later go +50%+ (avg peak +123%); "arm at +30%, then sell 25% off
the peak" keeps ~48%. Kept picks: −₹17k → +₹310k; better in Nov and Dec, CE and PE.

What it does, for EXPLOSIVE trades opened from ``start_hm`` (09:45, after the open book):

* Before the trade's peak reaches entry × (1 + arm_pct): profit-taking exits (profit ladder,
  TP rungs, runner guards, trail-SL, peak-keep, profit locks, edge exits …) are held back while
  the trade is in profit. Losing / at-entry exits are never held back.
* Once armed: the same exits are held back while the LTP is above peak × (1 − giveback_pct);
  at or below it the trade exits as ``wide_trail_peak_giveback``.

Never touched: planned / adaptive stop loss, never-green and failed-launch cuts, emergency
stop, the 15:15 session close, broker reconcile, user stops — any exit while the trade is not
in profit.
"""
from __future__ import annotations

from datetime import datetime
from typing import Any, Optional
from zoneinfo import ZoneInfo

from app.config import get_settings
from app.engines.paper_slippage import mark_to_market

IST = ZoneInfo("Asia/Kolkata")

WIDE_TRAIL_REASON = "wide_trail_peak_giveback"

# Exit families that take profit. Held back only while the trade is in profit.
_PROFIT_TAKING_MARKERS = (
    "profit_ladder",
    "tp_rung",
    "runner",
    "trail_sl",
    "trail_lock",
    "peak_keep",
    "peak_capture",
    "peak_fade",
    "peak_velocity",
    "profit_lock",
    "micro_profit",
    "half_tp",
    "target_hit",
    "time_profit",
    "breakeven",
    "giveback",
    "edge_",
    "afternoon_capture_peak",
)
# Risk exits — never held back, even if a profit marker also matches.
_PROTECTED_MARKERS = (
    "stop_loss",
    "planned_stop",
    "emergency",
    "never_green",
    "failed_launch",
    "barely_green_stop",
    "session",
    "market_close",
    "reconcile",
    "ghost",
    "user_",
    "kill",
    "daily_loss",
    "expir",
    "entry_never_filled",
)


def _now() -> datetime:
    return datetime.now(IST)


def _hm(raw: Any, default: int) -> int:
    try:
        h, m = str(raw).split(":", 1)
        return int(h) * 60 + int(m)
    except (TypeError, ValueError):
        return default


def is_profit_taking_reason(reason: Optional[str]) -> bool:
    r = str(reason or "").lower()
    if not r or any(p in r for p in _PROTECTED_MARKERS):
        return False
    return any(p in r for p in _PROFIT_TAKING_MARKERS)


def _opened_minute(trade: Any) -> Optional[int]:
    opened = getattr(trade, "openedAt", None)
    if opened is None:
        return None
    if not isinstance(opened, datetime):
        try:
            opened = datetime.fromisoformat(str(opened))
        except (TypeError, ValueError):
            return None
    opened = opened.astimezone(IST) if opened.tzinfo else opened.replace(tzinfo=IST)
    return opened.hour * 60 + opened.minute


def wide_trail_applies(trade: Any, settings: Any = None) -> bool:
    settings = settings or get_settings()
    if not bool(getattr(settings, "wide_trail_exit_enabled", False)):
        return False
    st = getattr(trade, "strategyType", None)
    if str(getattr(st, "value", st) or "").upper() != "EXPLOSIVE":
        return False
    opened = _opened_minute(trade)
    if opened is None:
        return False
    return opened >= _hm(getattr(settings, "wide_trail_exit_start_hm", "09:45"), 585)


def _apply(
    trade: Any,
    *,
    market_ltp: float,
    eval_premium: float,
    exit_reason: Optional[str],
    pnl: float,
    lot_mult: int,
    settings: Any = None,
    now: Optional[datetime] = None,
) -> tuple[Optional[str], float]:
    settings = settings or get_settings()
    if not wide_trail_applies(trade, settings):
        return exit_reason, pnl
    try:
        entry = float(trade.entryPremium or 0)
        ltp = float(market_ltp or 0)
        evp = float(eval_premium or 0)
    except (TypeError, ValueError):
        return exit_reason, pnl
    if entry <= 0 or ltp <= 0:
        return exit_reason, pnl

    arm_pct = float(getattr(settings, "wide_trail_exit_arm_pct", 30.0) or 30.0)
    give_pct = float(getattr(settings, "wide_trail_exit_giveback_pct", 25.0) or 25.0)
    peak = max(entry, ltp, float(getattr(trade, "maxLtp", 0) or 0))
    armed = peak >= entry * (1.0 + arm_pct / 100.0) - 1e-9
    floor = round(peak * (1.0 - give_pct / 100.0), 2) if armed else None
    in_profit = evp > entry
    local = (now or _now()).astimezone(IST)

    ctx = trade.entryContext if isinstance(trade.entryContext, dict) else {}
    meta = dict(ctx.get("wideTrail") or {})
    meta.update({
        "armPct": arm_pct,
        "givebackPct": give_pct,
        "peak": round(peak, 2),
        "armed": armed,
        "floor": floor,
    })
    if armed and not meta.get("armedAt"):
        meta["armedAt"] = local.isoformat()

    def _close(reason: str) -> tuple[str, float]:
        _pts, inr = mark_to_market(entry, evp, int(trade.lots or 0), int(lot_mult or 0))
        meta["exit"] = reason
        return reason, inr

    out: tuple[Optional[str], float] = (exit_reason, pnl)
    protected = bool(exit_reason) and not is_profit_taking_reason(exit_reason)
    if not protected:
        if armed and ltp <= floor + 1e-9:
            out = _close(WIDE_TRAIL_REASON)
        elif exit_reason and in_profit:
            # Profit-taking exit while the wide trail still holds → keep the trade.
            meta["heldBack"] = int(meta.get("heldBack") or 0) + 1
            meta["lastHeldBack"] = {"reason": exit_reason, "at": local.isoformat(), "ltp": round(ltp, 2)}
            out = (None, 0.0)
    ctx["wideTrail"] = meta
    trade.entryContext = ctx
    return out


def apply_wide_trail_exit(
    trade: Any,
    *,
    market_ltp: float,
    eval_premium: float,
    exit_reason: Optional[str],
    pnl: float,
    lot_mult: int,
    settings: Any = None,
    now: Optional[datetime] = None,
) -> tuple[Optional[str], float]:
    """Return the (exit_reason, pnl_inr) to act on after the wide-trail rules. Never raises."""
    try:
        return _apply(
            trade,
            market_ltp=market_ltp,
            eval_premium=eval_premium,
            exit_reason=exit_reason,
            pnl=pnl,
            lot_mult=lot_mult,
            settings=settings,
            now=now,
        )
    except Exception:  # pragma: no cover - an exit filter must never break exits
        return exit_reason, pnl


def wide_trail_exit_summary(settings: Any = None) -> dict[str, Any]:
    settings = settings or get_settings()
    return {
        "enabled": bool(getattr(settings, "wide_trail_exit_enabled", False)),
        "armPct": float(getattr(settings, "wide_trail_exit_arm_pct", 30.0) or 30.0),
        "givebackPct": float(getattr(settings, "wide_trail_exit_giveback_pct", 25.0) or 25.0),
        "appliesFrom": str(getattr(settings, "wide_trail_exit_start_hm", "09:45")),
        "strategy": "EXPLOSIVE",
        "reasons": [WIDE_TRAIL_REASON],
    }
