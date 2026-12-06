"""Open-trade exit health — make silent exit-evaluation gaps visible.

The exit loop skips a trade (``continue``) when the symbol snapshot is unavailable,
when no premium resolves for the contract, or while a broker exit order is not yet
filled. Each skip is correct for one tick, but nothing measured how long a trade
stayed un-evaluated: Nov 26 NIFTY 25850 CE crossed its planned stop at 13:53 and
was closed by hand at 14:16 (−₹11.6k vs −₹9.9k at the stop).

This module only records and reports; it never places or cancels orders. Same for
CALL and PUT, paper and live.
"""

from __future__ import annotations

import logging
import time
from typing import Any, Iterable, Optional

logger = logging.getLogger(__name__)

GAP_KEY = "exitEvalGap"
PENDING_KEY = "exitOrderPendingSince"


def _cfg(settings: Any, name: str, default: float) -> float:
    try:
        return float(getattr(settings, name, default))
    except (TypeError, ValueError):
        return default


def note_exit_eval_gap(trade: Any, reason: str, settings: Any, *, now: Optional[float] = None) -> float:
    """Record that this tick could not evaluate exits for ``trade``. Returns gap age (s)."""
    now = time.time() if now is None else now
    ctx = dict(getattr(trade, "entryContext", None) or {})
    gap = dict(ctx.get(GAP_KEY) or {})
    if gap.get("since") is None:
        gap["since"] = now
    gap["reason"] = reason
    gap["lastAt"] = now
    age = now - float(gap["since"])
    alert = _cfg(settings, "open_trade_exit_eval_gap_alert_seconds", 30.0)
    logged = gap.get("loggedAt")
    if age >= alert and (logged is None or now - float(logged) >= 60.0):
        logger.error(
            "EXIT_EVAL_GAP trade=%s %s %s %s reason=%s for %.0fs — stops are NOT being checked",
            getattr(trade, "id", "?"), getattr(trade, "symbol", "?"),
            getattr(getattr(trade, "side", None), "value", getattr(trade, "side", "?")),
            getattr(trade, "strike", "?"), reason, age,
        )
        gap["loggedAt"] = now
    ctx[GAP_KEY] = gap
    trade.entryContext = ctx
    return age


def clear_exit_eval_gap(trade: Any) -> None:
    """A fresh price was evaluated — the trade is being watched again."""
    ctx = getattr(trade, "entryContext", None) or {}
    if GAP_KEY in ctx:
        ctx = dict(ctx)
        ctx.pop(GAP_KEY, None)
        trade.entryContext = ctx


def note_exit_order_pending(broker_ctx: dict, trade: Any, settings: Any, *, now: Optional[float] = None) -> float:
    """Track how long a placed broker exit order has stayed unfilled. Mutates ``broker_ctx``."""
    now = time.time() if now is None else now
    since = broker_ctx.get(PENDING_KEY)
    since = now if since is None else float(since)
    broker_ctx[PENDING_KEY] = since
    age = now - since
    alert = _cfg(settings, "open_trade_exit_eval_gap_alert_seconds", 30.0)
    last = broker_ctx.get("exitOrderPendingLoggedAt")
    if age >= alert and (last is None or now - float(last) >= 60.0):
        logger.error(
            "EXIT_ORDER_PENDING trade=%s %s %s order=%s unfilled for %.0fs",
            getattr(trade, "id", "?"), getattr(trade, "symbol", "?"), getattr(trade, "strike", "?"),
            broker_ctx.get("brokerExitOrderId"), age,
        )
        broker_ctx["exitOrderPendingLoggedAt"] = now
    return age


def exit_health_summary(trades: Iterable[Any], settings: Any, *, now: Optional[float] = None) -> dict:
    """HUD block: open trades whose exits have not been evaluated recently."""
    now = time.time() if now is None else now
    alert = _cfg(settings, "open_trade_exit_eval_gap_alert_seconds", 30.0)
    stale = []
    for t in trades:
        if getattr(t, "status", "OPEN") != "OPEN":
            continue
        ctx = getattr(t, "entryContext", None) or {}
        gap = ctx.get(GAP_KEY) or {}
        pending = ctx.get(PENDING_KEY)
        gap_age = now - float(gap["since"]) if gap.get("since") is not None else 0.0
        pend_age = now - float(pending) if pending is not None else 0.0
        if gap_age >= alert or pend_age >= alert:
            stale.append({
                "tradeId": getattr(t, "id", None),
                "symbol": getattr(t, "symbol", None),
                "strike": getattr(t, "strike", None),
                "reason": gap.get("reason") if gap_age >= alert else "exit_order_pending",
                "seconds": round(max(gap_age, pend_age)),
            })
    return {"alertSeconds": alert, "staleOpenTrades": stale, "healthy": not stale}
