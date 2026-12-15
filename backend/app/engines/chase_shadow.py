"""Chase shadow — SHADOW ONLY, never orders.

Question it answers: "the chase gates blocked a top pick — would it have made money if only
those gates had been skipped and every other gate still applied?"

How it works (live loop, after the real attempt loop, never instead of it):

1. A live chase gate blocks a top-tier pick (``note_live_chase_block``) → the shadow is armed.
2. At most every ``chase_shadow_scan_interval_seconds`` while armed (10:00–15:00 by default),
   the selector is re-run inside ``shadow_context.shadow_run`` with only the configured chase
   gates skipped. Quiet mode keeps funnel rows and waiver memory untouched.
3. The pick counts only if it needed a chase bypass (same symbol + side) and was not one the
   live loop already tried this cycle. The open-setup / open-side checks apply as live.
4. Optional: the live exec chart check runs in the background (quiet, with a timeout). A
   rejection is logged as ``exec_rejected`` with its reason, so the downstream gates the chase
   block hid are visible.
5. A passing pick is followed on the premium tape by ``ShadowTapeBook`` (same exit model as
   the other shadows). Telemetry: ``telemetry/{date}.shadow_chase.jsonl``;
   API ``/api/ai/chase-shadow/{date}``.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime
from typing import Any, Iterable, Mapping, Optional

from app.engines.early_window_shadow import IST, _hm, _num, _side
from app.engines.shadow_tape_book import ShadowTapeBook, summarize_rows

logger = logging.getLogger(__name__)

EVENT = "CHASE_SHADOW"
LANE = "chase"
DEFAULT_REASONS = (
    "elite_chase_past_local_base_window",
    "elite_call_chase_past_local_base_window",
    "elite_put_chase_past_local_base_window",
    "elite_fvq_chase_above_ceiling",
    "elite_perfect_score_chase_blocked",
)

_book: Optional[ShadowTapeBook] = None
_armed_at: Optional[datetime] = None
_armed_reasons: dict[str, int] = {}
_last_scan_at: Optional[datetime] = None
_exec_task: Optional["asyncio.Task[Any]"] = None
_checked_at: dict[str, datetime] = {}


def _settings() -> Any:
    from app.config import get_settings

    return get_settings()


def _csv(raw: Any) -> list[str]:
    return [t.strip() for t in str(raw or "").split(",") if t.strip()]


def bypass_reasons(settings: Any = None) -> tuple[str, ...]:
    s = settings or _settings()
    raw = _csv(getattr(s, "chase_shadow_bypass_reasons_csv", ""))
    return tuple(raw) if raw else DEFAULT_REASONS


def enabled(settings: Any = None) -> bool:
    s = settings or _settings()
    return bool(getattr(s, "chase_shadow_enabled", True))


def _instance() -> ShadowTapeBook:
    global _book
    if _book is None:
        s = _settings()
        _book = ShadowTapeBook(
            EVENT,
            LANE,
            max_open=int(getattr(s, "chase_shadow_max_open", 4) or 4),
        )
    return _book


def reset_for_tests() -> None:
    global _book, _armed_at, _last_scan_at, _exec_task
    _book = None
    _armed_at = None
    _armed_reasons.clear()
    _last_scan_at = None
    _exec_task = None
    _checked_at.clear()


def note_live_chase_block(reason: str, symbol: str, side: Any, tier: str = "", *, now: Optional[datetime] = None) -> None:
    """A live chase gate blocked a pick: arm the shadow scan. Cheap; never raises."""
    global _armed_at
    try:
        from app.engines.shadow_context import quiet

        if quiet():
            return
        s = _settings()
        if not enabled(s) or reason not in bypass_reasons(s):
            return
        tiers = {t.upper() for t in _csv(getattr(s, "chase_shadow_tiers_csv", "ELITE,EXPLODING"))}
        tier_u = str(tier or "").upper()
        if tiers and tier_u and tier_u not in tiers:
            return
        current = now or datetime.now(IST)
        if _armed_at is None or current.date() != _armed_at.date():
            _armed_reasons.clear()
        _armed_at = current
        _armed_reasons[reason] = _armed_reasons.get(reason, 0) + 1
    except Exception as exc:  # pragma: no cover
        logger.debug("chase shadow arm skipped: %s", exc)


def want_scan(now: datetime, settings: Any = None) -> bool:
    """Armed recently, inside the window, and the scan interval elapsed."""
    global _last_scan_at
    s = settings or _settings()
    if not enabled(s) or _armed_at is None:
        return False
    now = now.astimezone(IST) if now.tzinfo else now.replace(tzinfo=IST)
    hm = _hm(now)
    start = str(getattr(s, "chase_shadow_start_hm", "10:00") or "10:00")
    end = str(getattr(s, "chase_shadow_end_hm", "15:00") or "15:00")
    if not (start <= hm < end):
        return False
    arm_s = float(getattr(s, "chase_shadow_arm_seconds", 60.0) or 60.0)
    if (now - _armed_at).total_seconds() > arm_s:
        return False
    interval = float(getattr(s, "chase_shadow_scan_interval_seconds", 30.0) or 30.0)
    if _last_scan_at is not None and (now - _last_scan_at).total_seconds() < interval:
        return False
    _last_scan_at = now
    return True


def _live_holds(state: Any, key: str) -> bool:
    for t in list(getattr(state, "openPaperTrades", None) or []):
        try:
            side = _side(getattr(t, "side", ""))
            k = f"{str(getattr(t, 'symbol', '')).upper()}:{side}:{float(getattr(t, 'strike', 0)):g}"
        except (TypeError, ValueError):
            continue
        if k == key:
            return True
    return False


def scan_pick(
    now: datetime,
    snapshots: Mapping[str, Any],
    state: Any,
    trading_limits: Any,
    *,
    excluded_keys: Iterable[str] = (),
) -> Optional[tuple[Any, dict[str, Any]]]:
    """Quiet selector re-run with the chase gates skipped. Returns (candidate, pick) or None."""
    from app.engines.early_window_shadow import _pick_from_candidate
    from app.engines.shadow_context import shadow_run
    from app.engines.trade_selector import find_best_entry

    s = _settings()
    with shadow_run(bypass_reasons(s)) as sink:
        best = find_best_entry(
            dict(snapshots or {}), state, trading_limits, excluded_keys=set(excluded_keys or ()),
        )
        if best is None:
            return None
        sym = str(best.symbol or "").upper()
        side = _side(best.side)
        reasons = sorted({r for k, r in sink if k == f"{sym}:{side}"})
        if not reasons:
            return None  # this pick did not need a chase bypass
        pick = _pick_from_candidate(best)
        if _instance().holding(pick["key"]) or _live_holds(state, pick["key"]):
            return None
        if _recently_checked(pick["key"], now, s):
            return None  # same contract already followed / rejected inside the dedupe window
        from app.engines.open_setup_guards import validate_open_setup_entry
        from app.engines.open_side_confirmation import open_side_confirmation

        ok, _r, _m = validate_open_setup_entry(best, settings=s, snapshots=snapshots)
        if not ok:
            return None
        blocked, _r2, _m2 = open_side_confirmation(
            best.symbol, best.side, (snapshots or {}).get(best.symbol), settings=s,
        )
        if blocked:
            return None
    pick["chaseReasons"] = reasons
    pick["armedReasons"] = dict(_armed_reasons)
    return best, pick


def _recently_checked(key: str, now: datetime, settings: Any) -> bool:
    """True when ``key`` was picked inside the dedupe window; else stamps it now."""
    window = float(getattr(settings, "chase_shadow_dedupe_minutes", 15.0) or 15.0) * 60
    last = _checked_at.get(key)
    if last is not None and last.date() == now.date() and (now - last).total_seconds() < window:
        return True
    _checked_at[key] = now
    return False


def _note(now: datetime, pick: Mapping[str, Any]) -> list[dict[str, Any]]:
    return _instance().note_pick(now, pick)


def _exec_rejected_row(pick: Mapping[str, Any], now: datetime, reason: str) -> dict[str, Any]:
    return {
        **{k: v for k, v in pick.items() if k != "premium"},
        "event": EVENT,
        "lane": LANE,
        "status": "exec_rejected",
        "pickedAt": now.isoformat(),
        "signalPremium": round(_num(pick.get("premium")), 2),
        "execReason": str(reason or ""),
        "lots": 0,
        "exit": None,
        "pnlPct": 0.0,
        "pnlInr": 0.0,
    }


def _record(rows: list[dict[str, Any]], now: datetime) -> None:
    if not rows:
        return
    from app.services.radar_learning import record_chase_shadow

    record_chase_shadow(now.astimezone(IST).strftime("%Y-%m-%d"), rows, now)


async def _exec_check_then_note(client: Any, best: Any, pick: dict[str, Any], snapshots: Mapping[str, Any], state: Any, now: datetime) -> None:
    """Background: run the live exec chart check quietly, then follow or log the rejection."""
    from app.engines.shadow_context import shadow_run

    s = _settings()
    timeout = float(getattr(s, "chase_shadow_exec_timeout_seconds", 8.0) or 8.0)
    try:
        with shadow_run(()):
            from app.engines.entry_context import alert_for_execution_chart
            from app.engines.execution_chart_monitor import monitor_trade_chart_before_execution
            from app.engines.pretrade_validator import candidate_trade_score
            from app.engines.snapshot_fast import _heatmap_instrument_key

            snap = (snapshots or {}).get(best.symbol) or getattr(best, "snap", None)
            ok, reason, _meta = await asyncio.wait_for(
                monitor_trade_chart_before_execution(
                    client,
                    best.symbol,
                    best.side,
                    best.strike,
                    snap,
                    trade_score=candidate_trade_score(best),
                    instrument_key=_heatmap_instrument_key(snap, best.strike, best.side),
                    mode=getattr(best, "mode", "") or "",
                    explosion_event=getattr(best, "explosion_event", None),
                    alert=alert_for_execution_chart(best),
                    state=state,
                ),
                timeout=timeout,
            )
    except asyncio.TimeoutError:
        ok, reason = False, "exec_check_timeout"
    except Exception as exc:  # pragma: no cover - shadow must never break trading
        logger.debug("chase shadow exec check failed: %s", exc)
        ok, reason = False, "exec_check_error"
    if ok:
        pick = {**pick, "execChecked": True}
        rows = _note(now, pick)
    else:
        rows = [_exec_rejected_row(pick, now, reason)]
    _record(rows, now)


async def scan_live(
    client: Any,
    snapshots: Mapping[str, Any],
    state: Any,
    trading_limits: Any,
    *,
    excluded_keys: Iterable[str] = (),
    entries_ok: bool = True,
    now: Optional[datetime] = None,
) -> None:
    """Live-loop hook (after the real attempt loop). Never raises, never orders."""
    global _exec_task
    try:
        current = now or datetime.now(IST)
        s = _settings()
        if not entries_ok or not want_scan(current, s):
            return
        got = scan_pick(current, snapshots, state, trading_limits, excluded_keys=excluded_keys)
        if got is None:
            return
        best, pick = got
        if bool(getattr(s, "chase_shadow_exec_check_enabled", True)) and client is not None:
            if _exec_task is not None and not _exec_task.done():
                return  # one background exec check at a time
            _exec_task = asyncio.create_task(
                _exec_check_then_note(client, best, pick, snapshots, state, current)
            )
            return
        _record(_note(current, {**pick, "execChecked": False}), current)
    except Exception as exc:  # shadow research must never disturb the live loop
        logger.debug("chase shadow scan skipped: %s", exc)


def observe_tape_batch(now: datetime, contracts: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    if not enabled():
        return []
    return _instance().observe(now, contracts)


def summarize(events: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    rows = list(events)
    out = summarize_rows(rows, EVENT, group_by="symbol")
    out["execRejected"] = sum(1 for r in rows if r.get("status") == "exec_rejected")
    reasons: dict[str, int] = {}
    for r in rows:
        if r.get("status") == "exec_rejected":
            k = str(r.get("execReason") or "unknown")
            reasons[k] = reasons.get(k, 0) + 1
    out["execRejectReasons"] = dict(sorted(reasons.items(), key=lambda kv: -kv[1]))
    by_gate: dict[str, list[Mapping[str, Any]]] = {}
    for r in rows:
        if r.get("status") != "closed":
            continue
        for g in r.get("chaseReasons") or ["unknown"]:
            by_gate.setdefault(str(g), []).append(r)
    out["byChaseGate"] = {
        g: {
            "traded": len(rs),
            "wins": sum(1 for x in rs if _num(x.get("pnlInr")) > 0),
            "pnlInr": round(sum(_num(x.get("pnlInr")) for x in rs), 2),
        }
        for g, rs in sorted(by_gate.items())
    }
    return out


def status_summary() -> dict[str, Any]:
    s = _settings()
    return {
        "enabled": enabled(s),
        "bypassReasons": list(bypass_reasons(s)),
        "window": [
            str(getattr(s, "chase_shadow_start_hm", "10:00") or "10:00"),
            str(getattr(s, "chase_shadow_end_hm", "15:00") or "15:00"),
        ],
        "execCheck": bool(getattr(s, "chase_shadow_exec_check_enabled", True)),
        "armedAt": _armed_at.isoformat() if _armed_at else None,
        "armedReasons": dict(_armed_reasons),
        "openPositions": _book.open_count if _book else 0,
    }
