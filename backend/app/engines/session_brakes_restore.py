"""Trade-close safety brakes — one recorder for live closes and restart replay.

The per-strike / per-index / CE<->PE / explosion-stop cooldowns, the per-strike daily
entry cap, the last-traded-side lock and the daily profit peak all live in process memory.
A mid-session restart used to wipe them, silently LOOSENING the brakes (e.g. the bot could
re-buy the strike that just stopped out). Today's trades are already persisted, so on
startup we replay them through the exact same recorders, stamped with their real
open/close times — a cooldown that already expired stays expired; one still running
resumes with only its remaining time. Replay can only re-arm brakes the live process
had; it never relaxes one.
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any, Iterable, Optional
from zoneinfo import ZoneInfo

from app.config import get_settings

logger = logging.getLogger(__name__)
IST = ZoneInfo("Asia/Kolkata")

EXPLOSION_STOP_EXITS = frozenset({
    "explosion_stop_loss",
    "explosion_emergency_stop",
    "explosion_time_stop",
    "explosion_trail_sl",
    "adaptive_stop_loss",
    "explosion_planned_stop_hit",
    "adaptive_trail_sl",
})


def _strategy_value(trade: Any) -> str:
    st = getattr(trade, "strategyType", None)
    return str(getattr(st, "value", None) or st or "")


def _aware(ts: Optional[datetime]) -> Optional[datetime]:
    if ts is None:
        return None
    if ts.tzinfo is None:
        return ts.replace(tzinfo=IST)
    return ts.astimezone(IST)


def explosion_stop_cooldown_for_close(
    trade: Any, exit_reason: str, pnl: float, settings: Any = None
) -> tuple[bool, Optional[int]]:
    """(record?, cooldown override) for the post-explosion-stop re-entry cooldown."""
    settings = settings or get_settings()
    if _strategy_value(trade).upper() != "EXPLOSIVE":
        return False, None
    if exit_reason not in EXPLOSION_STOP_EXITS or pnl >= 0:
        return False, None
    if exit_reason == "explosion_emergency_stop":
        return True, int(settings.explosion_emergency_cooldown_seconds)
    return True, None


def record_close_brakes(
    trade: Any,
    pnl: float,
    exit_reason: str,
    *,
    at: Optional[datetime] = None,
) -> None:
    """Arm every close-driven brake. Live closes pass at=None (now)."""
    from app.engines.chop_day_guards import record_session_trade_close
    from app.engines.confidence_hold import record_high_confidence_close, trade_entry_score
    from app.engines.instrument_cooldown import record_instrument_close
    from app.engines.symbol_cooldown import record_symbol_result
    from app.engines.whipsaw_guards import record_trade_close as record_whipsaw_close

    reason = exit_reason or ""
    ctx = getattr(trade, "entryContext", None) or {}
    record_symbol_result(trade.symbol, pnl, reason, at=at)
    record_instrument_close(
        trade.symbol,
        trade.side,
        trade.strike,
        pnl,
        reason,
        mode=str(ctx.get("selectionMode") or ""),
        strategy_type=_strategy_value(trade),
        at=at,
    )
    record_session_trade_close(pnl, at=at)
    record_whipsaw_close(trade.symbol, trade.side, pnl, reason, at=at)
    record_high_confidence_close(
        trade.symbol,
        trade.side,
        trade.strike,
        trade_entry_score(trade),
        pnl,
        reason,
        at=at,
    )


def _today_trades(trades: Iterable[Any], today: str, stamp: str) -> list[Any]:
    out = []
    for trade in trades:
        ts = _aware(getattr(trade, stamp, None))
        if ts is None or ts.strftime("%Y-%m-%d") != today:
            continue
        out.append(trade)
    return out


def restore_session_brakes(state: Any, *, now: Optional[datetime] = None) -> dict[str, Any]:
    """Replay today's persisted trades through the brake recorders (startup only)."""
    from app.engines.capital_allocator import restore_daily_profit_peak
    from app.engines.directional_lock import record_trade_side
    from app.engines.explosion_profit import record_explosion_stop
    from app.engines.instrument_cooldown import record_instrument_entry
    from app.engines.session_trade_integrity import real_session_closed_trades

    settings = get_settings()
    current = _aware(now) or datetime.now(IST)
    today = current.strftime("%Y-%m-%d")
    closed = _today_trades(real_session_closed_trades(state), today, "closedAt")
    open_trades = [
        t for t in (getattr(state, "openPaperTrades", None) or []) if t.status == "OPEN"
    ]
    opened = _today_trades([*closed, *open_trades], today, "openedAt")

    from app.engines.call_steady_climb import (
        entry_context_used_waiver,
        record_call_steady_climb_entry,
    )

    from app.engines.put_higher_low_rearm import (
        entry_context_used_rearm,
        record_put_higher_low_rearm_entry,
    )

    steady_climb_entries = 0
    rearm_entries = 0
    for trade in sorted(opened, key=lambda t: _aware(t.openedAt)):
        record_instrument_entry(trade.symbol, trade.side, trade.strike)
        record_trade_side(trade.symbol, trade.side, None)
        if entry_context_used_waiver(getattr(trade, "entryContext", None)):
            record_call_steady_climb_entry(
                trade.symbol, trade.strike, trade.side, at=_aware(trade.openedAt),
            )
            steady_climb_entries += 1
        if entry_context_used_rearm(getattr(trade, "entryContext", None)):
            record_put_higher_low_rearm_entry(
                trade.symbol, trade.strike, trade.side, at=_aware(trade.openedAt),
            )
            rearm_entries += 1

    explosion_stops = 0
    for trade in sorted(closed, key=lambda t: _aware(t.closedAt)):
        at = _aware(trade.closedAt)
        pnl = float(trade.pnlInr or 0)
        reason = str(trade.exitReason or "")
        record, cooldown = explosion_stop_cooldown_for_close(trade, reason, pnl, settings)
        if record:
            record_explosion_stop(trade.symbol, cooldown_seconds=cooldown, at=at)
            explosion_stops += 1
        record_close_brakes(trade, pnl, reason, at=at)

    profit = restore_daily_profit_peak(closed, open_trades, now=current)
    summary = {
        "date": today,
        "entriesReplayed": len(opened),
        "closesReplayed": len(closed),
        "explosionStops": explosion_stops,
        "callSteadyClimbEntries": steady_climb_entries,
        "putHigherLowRearmEntries": rearm_entries,
        "profitPeak": profit,
    }
    if opened or closed:
        logger.info("Session brakes restored from today's trades: %s", summary)
    return summary
