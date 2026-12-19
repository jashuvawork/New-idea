"""Auto-trader status and reporting API."""

import asyncio
from typing import Any

from fastapi import APIRouter

from fastapi import HTTPException

from app.config import get_settings
from app.engines.auto_trader import (
    entries_execution_active,
    get_performance_analysis,
    get_readiness,
    get_state,
    reset_session,
    set_capital,
)
from app.engines.capital_allocator import get_capital_snapshot, resolve_daily_loss_stop_inr
from app.models.schemas import CapitalConfig
from app.services import trade_store

router = APIRouter(prefix="/api/auto-trader", tags=["auto-trader"])

@router.get("/status")
async def auto_trader_status():
    state = get_state()
    try:
        from app.routers import market as market_router

        cache = getattr(market_router, "_cache", None)
        snaps = dict(cache.snapshots) if cache and cache.snapshots else {}
    except Exception:
        snaps = {}
    from app.engines.sep917_live_checklist import attach_sep917_checklist_to_chop_guards

    attach_sep917_checklist_to_chop_guards(state, snaps)
    payload = state.model_dump(mode="json")
    payload["running"] = entries_execution_active(state)
    return payload


@router.get("/daily-report")
async def daily_report():
    return get_state().dailyReport


@router.get("/performance-analysis")
async def performance_analysis():
    return get_performance_analysis()


@router.get("/milestone")
async def performance_milestone():
    """50-trade live readiness per rolling batch: PF 3+, WR 50%+, max DD 5%."""
    from app.engines.performance_milestone import compute_milestone_stats

    return await asyncio.to_thread(compute_milestone_stats)  # reads every closed trade from disk


@router.get("/batches")
async def milestone_batches(limit: int = 20):
    """Archived 50-trade batch summaries (batch 1, 2, 3…)."""
    return {
        "batchSize": trade_store.MILESTONE_BATCH_SIZE,
        "batches": trade_store.list_milestone_batches(limit=min(limit, 50)),
    }


@router.post("/milestone/reset")
async def reset_milestone_batch(reason: str = "manual_reset"):
    """Archive current milestone window and start fresh 0/50 batch (keeps trade logs)."""
    from app.engines.auto_trader import reset_session_calibration

    result = trade_store.reset_milestone_batch(reason=reason)
    reset_session_calibration()
    from app.engines.performance_milestone import compute_milestone_stats

    return {
        "status": "reset",
        "message": "Milestone batch reset — new 50-trade window started",
        "reset": result,
        "milestone": compute_milestone_stats(),
    }


@router.post("/reset")
async def reset_paper_session():
    reset_session()
    return {
        "status": "reset",
        "message": "Calibration blocks cleared; open trades preserved",
    }


def _leg_may_be_at_broker(trade: Any) -> bool:
    """Open leg that was (or may have been) sent to Upstox: a LIVE leg with an instrument."""
    ctx = trade.entryContext or {}
    if not ctx.get("instrumentKey") or ctx.get("brokerSimulated"):
        return False
    mode = str(ctx.get("executionMode") or getattr(trade, "executionMode", "") or "").upper()
    return mode == "LIVE" or bool(ctx.get("brokerOrderId"))


async def _broker_open_exposure(trades: list[Any]) -> dict[str, Any]:
    """Broker positions / working orders for the instruments of open strategy legs."""
    from app.services.order_executor import _exit_broker_call, broker_long_quantity
    from app.services.upstox import UpstoxClient, UpstoxError

    keys = sorted({
        str((t.entryContext or {}).get("instrumentKey") or "")
        for t in trades
        if (t.entryContext or {}).get("instrumentKey")
    })
    out: dict[str, Any] = {"blocking": False, "held": {}, "workingOrders": [], "error": ""}
    if not keys:
        return out
    client = UpstoxClient()
    norm = {k.replace(":", "|").upper() for k in keys}
    try:
        for key in keys:
            held = await broker_long_quantity(client, key)
            if held > 0:
                out["held"][key] = held
        for order in await _exit_broker_call(client, "get_order_book"):
            if not isinstance(order, dict):
                continue
            ok = str(order.get("instrument_token") or order.get("instrument_key") or "")
            if ok.replace(":", "|").upper() not in norm:
                continue
            status = str(order.get("status") or "").lower()
            if status in {"complete", "completed", "filled", "rejected", "cancelled", "canceled"}:
                continue
            out["workingOrders"].append({
                "orderId": order.get("order_id"),
                "instrument": ok,
                "side": order.get("transaction_type"),
                "status": status,
            })
    except (UpstoxError, Exception) as e:  # unreadable broker = not proven flat
        out["error"] = str(e)[:200]
    out["blocking"] = bool(out["held"] or out["workingOrders"] or out["error"])
    return out


@router.post("/flatten-strategy")
async def flatten_strategy_opens(reason: str = "broker_reconcile_flat"):
    """
  Mark all OPEN strategy legs closed without sending broker exit orders.
  Use when Upstox is already flat but the bot still tracks reconciliation orphans.
  Does not delete trade archives (unlike purge-logs).
    """
    from app.services import trade_store

    live_legs = [t for t in get_state().openPaperTrades if _leg_may_be_at_broker(t)]
    if live_legs:
        # Never drop local tracking of a position Upstox still holds (or an order that
        # can still fill): check the broker first, and refuse if it can't be read.
        broker_check = await _broker_open_exposure(live_legs)
        if broker_check["blocking"]:
            raise HTTPException(
                status_code=409,
                detail={
                    "message": (
                        "Flatten refused: Upstox still holds a position or has a working "
                        "order for a strategy leg (or could not be read). Close it at the "
                        "broker first."
                    ),
                    **broker_check,
                },
            )

    closed_ids = trade_store.close_open_trades_on_reset(reason=reason)
    reset_session(preserve_open_trades=False)
    state = get_state()
    return {
        "status": "ok",
        "message": "Strategy opens flattened — broker orders not sent",
        "exitReason": reason,
        "closedIds": closed_ids,
        "openTradesRemaining": len(state.openPaperTrades),
    }


@router.post("/purge-logs")
async def purge_trade_logs():
    """Wipe all trade archives + log, reset session and milestone — unblocks stale gates."""
    from app.engines.auto_trader import reset_session_calibration
    from app.engines.performance_milestone import compute_milestone_stats

    purge = trade_store.purge_all_trade_data()
    reset_session(preserve_open_trades=False)
    reset_session_calibration()
    return {
        "status": "purged",
        "message": "All trade logs removed; session and gates cleared",
        "purge": purge,
        "milestone": compute_milestone_stats(),
    }


@router.get("/capital")
async def get_trading_capital():
    """Runtime sizing book + env fallbacks (for daily capital checks)."""
    settings = get_settings()
    snap = get_capital_snapshot()
    env_book = float(
        settings.max_sizing_capital_inr or settings.fallback_capital_inr or 0
    )
    runtime_book = float(snap.availableMarginInr or snap.totalEquityInr or 0)
    aligned = env_book <= 0 or abs(runtime_book - env_book) <= 1.0
    return {
        "status": "ok",
        "runtime": snap.to_dict(),
        "env": {
            "fallbackCapitalInr": settings.fallback_capital_inr,
            "maxSizingCapitalInr": settings.max_sizing_capital_inr,
            "perTradeCapitalPct": settings.per_trade_capital_pct,
            "dailyLossStopCapitalPct": settings.daily_loss_stop_capital_pct,
            "dailyLossStopInr": resolve_daily_loss_stop_inr(env_book),
        },
        "aligned": aligned,
    }


@router.post("/capital")
async def set_trading_capital(config: CapitalConfig):
    requested = float(config.allocatedInr)
    set_capital(requested)
    snap = get_capital_snapshot()
    effective = float(snap.availableMarginInr or snap.totalEquityInr or 0)
    return {
        "status": "ok",
        "requestedInr": requested,
        "allocatedInr": effective,
        "cappedByEnvBook": effective + 0.5 < requested,
        "runtime": snap.to_dict(),
    }


@router.get("/history")
async def trade_history(days: int = 30):
    """Daily paper trade summaries for learning and review."""
    store_health = trade_store.check_store_health()
    return {
        "days": trade_store.get_history(days=min(days, 90)),
        "storeDir": store_health["storeDir"],
        "logFile": store_health["logFile"],
        "logSizeBytes": store_health["logSizeBytes"],
    }


@router.get("/log")
async def trade_log_tail(limit: int = 50):
    """Recent append-only trade log entries (paper + live)."""
    return {
        "logFile": str(trade_store.get_log_path()),
        "entries": await asyncio.to_thread(trade_store.get_recent_log_lines, limit=min(limit, 500)),
    }


@router.get("/weekly-dashboard")
async def weekly_dashboard(days: int = 5):
    """Weekly review (Mon–Fri trading week) — trades, skips, expectancy, goals."""
    from app.engines.auto_trader import get_state
    from app.engines.weekly_dashboard import build_weekly_dashboard
    from app.routers.market import get_multi_snapshot

    state = get_state()
    snapshots: dict = {}
    try:
        payload = await get_multi_snapshot()
        snapshots = payload.snapshots or {}
    except Exception:
        snapshots = {}

    return build_weekly_dashboard(days=min(max(days, 1), 30), state=state, snapshots=snapshots)


@router.get("/history/{date}")
async def trade_history_day(date: str):
    """Full trade + event log for a specific IST session date (YYYY-MM-DD)."""
    if len(date) != 10 or date[4] != "-" or date[7] != "-":
        raise HTTPException(status_code=400, detail="Date must be YYYY-MM-DD")
    return trade_store.get_day_detail(date)


@router.get("/history/trades/closed")
async def closed_trades_archive(limit: int = 100):
    """All closed paper trades across days, newest first."""
    return {"trades": trade_store.get_all_closed_trades(limit=min(limit, 500))}
