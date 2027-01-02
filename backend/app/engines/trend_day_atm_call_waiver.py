"""Trend-day waiver for ATM NIFTY/SENSEX calls (live and paper).

Waives only session_trough_late_chase and post_peak_chase_session. Every other
entry guard remains unchanged. Missing or invalid market data fails closed.
"""
from __future__ import annotations

import functools
import json
import logging
import math
import re
import threading
from contextvars import ContextVar
from datetime import datetime
from pathlib import Path
from typing import Any, Optional
from zoneinfo import ZoneInfo


def get_settings():
    # Resolve the current config module, which tests or reloads may replace.
    from app.config import get_settings as current_settings

    return current_settings()


logger = logging.getLogger(__name__)
IST = ZoneInfo("Asia/Kolkata")
TAG = "trend_day_atm_call_waiver"
CONTEXT_KEY = "trendDayAtmCallWaiver"

_lock = threading.RLock()
_attempt: ContextVar[Optional[dict[str, Any]]] = ContextVar("trend_day_atm_call_attempt", default=None)
_last_logged: dict[tuple, datetime] = {}


def _now(now: Optional[datetime] = None) -> datetime:
    current = now or datetime.now(IST)
    if current.tzinfo is None:
        return current.replace(tzinfo=IST)
    return current.astimezone(IST)


def _val(v: Any) -> str:
    return str(getattr(v, "value", v) or "").upper()


def _num(v: Any) -> Optional[float]:
    try:
        if v is None or isinstance(v, bool):
            return None
        n = float(v)
        return n if math.isfinite(n) else None
    except (TypeError, ValueError):
        return None


def active(settings: Any = None) -> bool:
    s = settings or get_settings()
    return getattr(s, "trend_day_atm_call_chase_waiver_enabled", False) is True


def waivable(reason: Any) -> Optional[str]:
    r = str(reason or "")
    if r in ("session_trough_late_chase", "explosion_session_trough_late_chase") or re.fullmatch(
        r"(?:explosion_)?session_trough_late_chase_\d+(?:\.\d+)?%", r
    ):
        return "session_trough_late_chase"
    if r in ("post_peak_chase_session", "explosion_post_peak_chase_session"):
        return "post_peak_chase_session"
    return None


def _minutes(value: Any) -> int:
    h, m = str(value).split(":")
    return int(h) * 60 + int(m)


def evaluate_conditions(
    *,
    symbol: Any,
    side: Any,
    moneyness: Any,
    index_move_pct: Any,
    range_pos: Any,
    chart_conf: Any,
    now: Optional[datetime] = None,
    settings: Any = None,
) -> tuple[bool, str]:
    """Pure condition check shared by the live decision path."""
    s = settings or get_settings()
    if not active(s):
        return False, "disabled"
    sym = _val(symbol)
    allowed = {
        x.strip().upper()
        for x in str(s.trend_day_atm_call_waiver_symbols_csv or "").split(",")
        if x.strip()
    } & {"NIFTY", "SENSEX"}
    if sym not in allowed:
        return False, "symbol"
    if _val(side) != "CALL":
        return False, "not_call"
    if _val(moneyness) != "ATM":
        return False, "not_atm"
    t = _now(now)
    minute = t.hour * 60 + t.minute
    try:
        start = _minutes(s.trend_day_atm_call_waiver_start_hm)
        end = _minutes(s.trend_day_atm_call_waiver_end_hm)
    except Exception:
        return False, "invalid_time_settings"
    if not (start <= minute < end):
        return False, "outside_time_window"
    checks = (
        (index_move_pct, s.trend_day_atm_call_waiver_min_index_move_pct, "index_move"),
        (range_pos, s.trend_day_atm_call_waiver_min_range_pos, "range_pos"),
        (chart_conf, s.trend_day_atm_call_waiver_min_chart_conf, "chart_conf"),
    )
    for value, threshold, name in checks:
        v = _num(value)
        if v is None:
            return False, f"{name}_unknown"
        if v + 1e-9 < float(threshold):
            return False, name
    return True, TAG


def evaluate_snapshot(
    symbol: Any,
    side: Any,
    strike: Any,
    snap: Any,
    *,
    now: Optional[datetime] = None,
    settings: Any = None,
    chart_conf: Optional[float] = None,
    use_chart_conf: bool = False,
) -> tuple[bool, dict[str, Any]]:
    """Evaluate current index, moneyness and chart data without extra API calls."""
    s = settings or get_settings()
    if not active(s) or snap is None:
        return False, {}
    try:
        from app.engines.chart_exit_levels import chart_trade_confidence
        from app.engines.index_tick_helpers import resolve_index_session
        from app.engines.moneyness import classify_moneyness

        sym = _val(symbol or getattr(snap, "symbol", ""))
        spot = _num(getattr(snap, "spot", None))
        k = _num(strike)
        if spot is None or spot <= 0 or k is None or k <= 0:
            return False, {"denied": "unknown_price"}
        atm = _num(getattr(snap, "atmStrike", None))
        money = classify_moneyness(side, k, spot, symbol=sym, atm=atm if atm else None)
        sess = resolve_index_session(sym, snap)
        hi, lo = _num(sess.get("hi")), _num(sess.get("lo"))
        op, last = _num(sess.get("open")), _num(sess.get("last"))
        if None in (hi, lo, op, last) or op <= 0 or last <= 0 or hi <= lo:
            return False, {"denied": "unknown_index_session"}
        move = (last / op - 1.0) * 100.0
        pos = (last - lo) / (hi - lo)
        conf = chart_conf if use_chart_conf else chart_trade_confidence(snap, side)[0]
        ok, why = evaluate_conditions(
            symbol=sym, side=side, moneyness=money, index_move_pct=move,
            range_pos=pos, chart_conf=conf, now=now, settings=s,
        )
        meta = {
            "active": bool(ok),
            "mode": TAG,
            "symbol": sym,
            "side": _val(side),
            "strike": k,
            "moneyness": money,
            "indexMovePct": round(move, 4),
            "rangePos": round(pos, 4),
            "chartConf": _num(conf),
            "at": _now(now).isoformat(),
        }
        if not ok:
            meta["denied"] = why
        return ok, meta
    except Exception as exc:
        logger.warning("trend_day_atm_call_waiver evaluation failed: %s", type(exc).__name__)
        return False, {}


def log_path(day: str, root: Optional[str | Path] = None) -> Path:
    if root is None:
        from app.services.trade_store import get_store_dir

        root = get_store_dir()
    return Path(root) / "trend_day_atm_call_waiver" / f"{day}.jsonl"


def append_event(event: str, data: dict[str, Any], *, day: Optional[str] = None) -> None:
    try:
        current = _now()
        path = log_path(day or current.strftime("%Y-%m-%d"))
        row = {"ts": current.isoformat(), "event": event, "tag": TAG, **data}
        line = json.dumps(row, default=str, separators=(",", ":"))
        with _lock:
            path.parent.mkdir(parents=True, exist_ok=True)
            with open(path, "a", encoding="utf-8") as fh:
                fh.write(line + "\n")
    except Exception as exc:
        logger.warning("trend_day_atm_call_waiver log failed: %s", type(exc).__name__)


def _merge(prev: Optional[dict[str, Any]], meta: dict[str, Any], reason: str) -> dict[str, Any]:
    guards = list((prev or {}).get("waivedGuards") or [])
    g = waivable(reason)
    if g and g not in guards:
        guards.append(g)
    return {**meta, "active": True, "mode": TAG, "waivedGuards": guards}


def apply_waiver(
    symbol: Any,
    side: Any,
    strike: Any,
    snap: Any,
    *,
    reason: str,
    stage: str,
    event: Any = None,
    sink: Optional[list] = None,
    settings: Any = None,
    now: Optional[datetime] = None,
) -> bool:
    """Return True only when this exact chase reason can be waived."""
    s = settings or get_settings()
    if not active(s) or not waivable(reason):
        return False
    ok, meta = evaluate_snapshot(symbol, side, strike, snap, settings=s, now=now)
    if not ok:
        return False
    if event is not None:
        # The executed candidate and its explosion event must describe the same contract.
        if (
            _val(getattr(event, "side", side)) != _val(side)
            or _val(getattr(event, "symbol", symbol)) != _val(symbol)
            or _num(getattr(event, "strike", strike)) != _num(strike)
        ):
            return False
    meta = {**meta, "reason": str(reason), "stage": stage,
            "premium": _num(getattr(event, "premium", None))}
    from app.engines.shadow_context import quiet

    if sink is not None:
        prev = sink[-1] if sink else None
        sink.append(_merge(prev, meta, reason))
    if quiet():
        return True

    attempt = _attempt.get()
    if attempt is not None and stage != "selector":
        prev = attempt.get("marker") or None
        attempt["marker"] = _merge(prev, meta, reason)

    if s.trend_day_atm_call_waiver_log_enabled:
        append_event("waiver_fired", meta, day=_now(now).strftime("%Y-%m-%d"))
        key = (_val(symbol), _num(strike), _val(side), waivable(reason), stage)
        current = _now(now)
        with _lock:
            previous = _last_logged.get(key)
            emit = previous is None or (current - previous).total_seconds() >= 60
            if emit:
                _last_logged[key] = current
        if emit:
            from app.engines.live_paper_parity import is_live_execution

            logger.info(
                "trend_day_atm_call_waiver %s %s %s stage=%s waived=%s "
                "indexMove=%.3f%% rangePos=%.2f chartConf=%s",
                "LIVE" if is_live_execution(s) else "PAPER",
                _val(symbol), strike, _val(side), stage, reason,
                meta["indexMovePct"], meta["rangePos"], meta["chartConf"],
            )
    return True


def track_entry_attempt(fn):
    """Keep waiver markers separate for each asynchronous entry attempt."""
    @functools.wraps(fn)
    async def wrapper(candidate, *args, **kwargs):
        if not active():
            return await fn(candidate, *args, **kwargs)
        initial = (getattr(candidate, "pretrade_meta", None) or {}).get(CONTEXT_KEY)
        state: dict[str, Any] = {
            "marker": dict(initial) if isinstance(initial, dict) and initial.get("active") else None
        }
        if state["marker"]:
            m = state["marker"]
            if (
                _val(m.get("symbol")) != _val(candidate.symbol)
                or _val(m.get("side")) != _val(candidate.side)
                or _num(m.get("strike")) != _num(candidate.strike)
            ):
                state["marker"] = None
        token = _attempt.set(state)
        try:
            return await fn(candidate, *args, **kwargs)
        finally:
            _attempt.reset(token)
    return wrapper


def current_marker() -> Optional[dict[str, Any]]:
    attempt = _attempt.get()
    if attempt and attempt.get("marker"):
        return dict(attempt["marker"])
    return None


def final_check(candidate: Any, snap: Any, chart_conf: float) -> tuple[bool, str]:
    """Recheck a waived candidate against the final recorded entry chart confidence."""
    attempt = _attempt.get()
    if not attempt or not attempt.get("marker"):
        return True, ""
    marker = attempt["marker"]
    ok, meta = evaluate_snapshot(
        candidate.symbol, candidate.side, candidate.strike, snap,
        chart_conf=chart_conf, use_chart_conf=True,
    )
    if ok:
        marker.update({k: meta[k] for k in ("indexMovePct", "rangePos", "chartConf", "moneyness", "at")})
        return True, ""

    # Conditions changed after an earlier waiver: remain allowed only if the
    # original guards no longer block, or an existing waiver independently allows it.
    try:
        from app.engines.explosion_entry_guards import (
            post_peak_chase_blocked,
            session_trough_late_chase_blocked,
        )
        from app.engines.call_steady_climb import call_steady_climb_chase_waiver
        from app.engines.with_day_waivers import with_day_chase_waiver

        event = getattr(candidate, "explosion_event", None)
        guards = set(marker.get("waivedGuards") or [])
        blocks = []
        if "session_trough_late_chase" in guards:
            blocked, reason = session_trough_late_chase_blocked(
                event,
                alert=candidate.alert if isinstance(getattr(candidate, "alert", None), dict) else None,
            )
            if blocked and not call_steady_climb_chase_waiver(event, snap)[0]:
                blocks.append(reason)
        if "post_peak_chase_session" in guards:
            blocked, reason = post_peak_chase_blocked(event)
            if blocked:
                blocks.append(reason)
        for reason in blocks:
            if not with_day_chase_waiver(candidate.symbol, candidate.side, snap, reason=reason or "")[0]:
                append_event("waiver_rejected", {
                    "symbol": candidate.symbol,
                    "side": _val(candidate.side),
                    "strike": candidate.strike,
                    "reason": reason,
                    "denied": meta.get("denied", "conditions_changed"),
                    "chartConf": _num(chart_conf),
                })
                return False, reason or "trend_day_atm_call_waiver_expired"
    except Exception as exc:
        logger.warning("trend_day_atm_call_waiver final check failed: %s", type(exc).__name__)
        return False, "trend_day_atm_call_waiver_final_check_failed"
    return True, ""


def _live_enabled(s: Any) -> bool:
    from app.engines.live_paper_parity import is_live_execution

    return is_live_execution(s) or not bool(s.paper_trading)


def status() -> dict[str, Any]:
    s = get_settings()
    return {
        "enabled": active(s),
        "configured": bool(s.trend_day_atm_call_chase_waiver_enabled),
        "paperOnly": False,
        "otmCallBlockEnabled": bool(s.otm_call_block_enabled),
        "symbols": s.trend_day_atm_call_waiver_symbols_csv,
        "startIst": s.trend_day_atm_call_waiver_start_hm,
        "endIst": s.trend_day_atm_call_waiver_end_hm,
        "minIndexMovePct": s.trend_day_atm_call_waiver_min_index_move_pct,
        "minRangePos": s.trend_day_atm_call_waiver_min_range_pos,
        "minChartConf": s.trend_day_atm_call_waiver_min_chart_conf,
        "notificationsEnabled": bool(s.trend_day_atm_call_notifications_enabled and not _live_enabled(s)),
    }


def reset_for_tests() -> None:
    with _lock:
        _last_logged.clear()


def marker_for_trade(trade: Any, context: Optional[dict] = None, previous: Optional[dict] = None) -> Optional[dict]:
    for source in (
        getattr(trade, "entryContext", None),
        context,
        (previous or {}).get("entryContext"),
        (previous or {}).get("context"),
    ):
        if isinstance(source, dict):
            marker = source.get(CONTEXT_KEY)
            if isinstance(marker, dict) and marker.get("active"):
                return marker
    return None


def on_trade_recorded(
    trade: Any,
    event: str,
    context: Optional[dict] = None,
    previous: Optional[dict] = None,
) -> None:
    """Audit actual waived entries and exits without affecting trade recording."""
    try:
        marker = marker_for_trade(trade, context, previous)
        if not marker:
            return
        opened = _now(trade.openedAt)
        closing = event == "waiver_exit"
        when = _now(trade.closedAt) if closing and trade.closedAt else opened
        data = {
            "tradeId": str(trade.id),
            "symbol": trade.symbol,
            "strike": trade.strike,
            "side": _val(trade.side),
            "timeIst": when.isoformat(),
            "premium": trade.currentPremium if closing else trade.entryPremium,
            "lots": trade.lots,
            "indexMovePct": marker.get("indexMovePct"),
            "rangePos": marker.get("rangePos"),
            "chartConf": marker.get("chartConf"),
            "executionMode": (context or trade.entryContext or {}).get("executionMode"),
        }
        if closing:
            data.update({"pnlInr": trade.pnlInr, "exitReason": trade.exitReason})
        append_event(event, data, day=opened.strftime("%Y-%m-%d"))
        logger.info(
            "trend_day_atm_call_waiver %s trade=%s %s %s %s premium=%s lots=%s",
            event, trade.id, trade.symbol, trade.strike, data["side"], data["premium"], trade.lots,
        )
    except Exception as exc:
        logger.warning("trend_day_atm_call_waiver trade audit failed: %s", type(exc).__name__)
