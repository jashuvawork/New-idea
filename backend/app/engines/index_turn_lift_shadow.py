"""Index-turn lift shadow — SHADOW ONLY, never orders.

Logs every pick that an "index already turned" (V-recovery) waiver let through a direction
filter that would otherwise have blocked it, and follows it on the premium tape with the
shared ``ShadowTapeBook`` exit model. One row per lifted pick, tagged with the filter that
lifted it:

* ``lift_turn``     — ``index_lift_turn_blocks_side`` (pretrade + exec);
* ``chart_live``    — exec live index chart (``validate_execution_charts``);
* ``chart_pretrade``— pretrade ``chart_blocks_side``;
* ``counter_trend`` — ``counter_trend_entry_allowed``.

``active=False`` rows are "would have lifted" moments seen while that filter's switch is off,
so a disabled waiver still collects evidence. Telemetry:
``telemetry/{date}.shadow_index_turn_lift.jsonl``; API ``/api/ai/index-turn-lift-shadow/{date}``.

Nothing is logged inside a quiet shadow run (``shadow_context.quiet()``).
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any, Iterable, Mapping, Optional

from app.engines.early_window_shadow import IST, _num, _side
from app.engines.shadow_tape_book import ShadowTapeBook, summarize_rows

logger = logging.getLogger(__name__)

EVENT = "INDEX_TURN_LIFT_SHADOW"
LANE = "index_turn_lift"
FILTERS = ("lift_turn", "chart_live", "chart_pretrade", "counter_trend")

_book: Optional[ShadowTapeBook] = None


def _settings() -> Any:
    from app.config import get_settings

    return get_settings()


def _instance() -> ShadowTapeBook:
    global _book
    if _book is None:
        s = _settings()
        _book = ShadowTapeBook(
            EVENT,
            LANE,
            max_open=int(getattr(s, "index_turn_lift_shadow_max_open", 4) or 4),
        )
    return _book


def reset_for_tests() -> None:
    global _book
    _book = None


def enabled(settings: Any = None) -> bool:
    s = settings or _settings()
    return bool(getattr(s, "index_turn_lift_shadow_enabled", True))


def note_lift(
    filter_name: str,
    symbol: str,
    side: Any,
    strike: Any,
    *,
    premium: Any = None,
    tier: Any = None,
    active: bool = True,
    blocked_reason: str = "",
    meta: Optional[Mapping[str, Any]] = None,
    now: Optional[datetime] = None,
) -> list[dict[str, Any]]:
    """Record one lifted pick (never raises). Returns any immediate rows (busy/unaffordable)."""
    try:
        from app.engines.shadow_context import quiet

        if quiet() or not enabled():
            return []
        sym = str(symbol or "").upper()
        side_v = _side(side)
        k = _num(strike)
        if not sym or side_v not in ("CALL", "PUT") or k <= 0:
            return []
        from app.engines.capital_allocator import get_capital_snapshot, lot_multiplier

        cap = get_capital_snapshot()
        m = dict(meta or {})
        pick = {
            "key": f"{sym}:{side_v}:{k:g}",
            "symbol": sym,
            "side": side_v,
            "strike": k,
            "premium": _num(premium),
            "tier": str(tier or "") or None,
            "filter": str(filter_name),
            "active": bool(active),
            "blockedReason": str(blocked_reason or "") or None,
            "vRecoveryFrac": m.get("vRecoveryFrac"),
            "vRecoveryPoints": m.get("vRecoveryPoints"),
            "lotUnits": lot_multiplier(sym),
            "budgetInr": _num(cap.perTradeCapitalInr),
        }
        rows = _instance().note_pick(now or datetime.now(IST), pick)
        if rows:
            _record(rows, now)
        return rows
    except Exception as exc:  # pragma: no cover - shadow must never break trading
        logger.debug("index-turn lift shadow note failed: %s", exc)
        return []


def lift_meta_waived(meta: Optional[Mapping[str, Any]]) -> bool:
    """True when ``index_lift_turn_blocks_side`` passed only because of the V-recovery waiver."""
    w = str((meta or {}).get("waiver") or "")
    return w in ("index_v_recovery_call_ok", "index_v_recovery_put_ok")


def note_filter_outcome(
    filter_name: str,
    symbol: str,
    side: Any,
    strike: Any,
    *,
    lifted: bool,
    would_lift: bool,
    meta: Optional[Mapping[str, Any]] = None,
    premium: Any = None,
    tier: Any = None,
    blocked_reason: str = "",
) -> list[dict[str, Any]]:
    """``lifted`` → active lift row; else ``would_lift`` (switch off) → active=False row."""
    if not lifted and not would_lift:
        return []
    return note_lift(
        filter_name, symbol, side, strike,
        premium=premium, tier=tier, active=bool(lifted),
        blocked_reason=blocked_reason, meta=meta,
    )


def note_candidate(
    filter_name: str,
    candidate: Any,
    *,
    lifted: bool,
    would_lift: bool,
    meta: Optional[Mapping[str, Any]] = None,
    blocked_reason: str = "",
) -> list[dict[str, Any]]:
    """Same as ``note_filter_outcome`` for a selector candidate / explosion event."""
    if not lifted and not would_lift:
        return []
    return note_filter_outcome(
        filter_name,
        getattr(candidate, "symbol", ""),
        getattr(candidate, "side", None),
        getattr(candidate, "strike", None),
        lifted=lifted,
        would_lift=would_lift,
        meta=meta,
        premium=getattr(candidate, "premium", None),
        tier=getattr(candidate, "tier", None),
        blocked_reason=blocked_reason,
    )


def observe_tape_batch(now: datetime, contracts: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    if not enabled():
        return []
    return _instance().observe(now, contracts)


def _record(rows: list[dict[str, Any]], now: Optional[datetime]) -> None:
    try:
        from app.engines.radar_learning import record_index_turn_lift_shadow

        day = (now or datetime.now(IST)).astimezone(IST).strftime("%Y-%m-%d")
        record_index_turn_lift_shadow(day, rows)
    except Exception as exc:  # pragma: no cover
        logger.debug("index-turn lift shadow record failed: %s", exc)


def summarize(events: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    rows = list(events)
    out = summarize_rows(rows, EVENT, group_by="filter")
    active = [r for r in rows if r.get("active") is not False]
    would = [r for r in rows if r.get("active") is False]
    out["activeLifts"] = summarize_rows(active, EVENT)
    out["wouldLiftWhileOff"] = summarize_rows(would, EVENT)
    return out
