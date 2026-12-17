"""With-the-day gate shadow — SHADOW ONLY, never blocks, never orders.

The live with-the-day entry gate is off (owner's call, Dec 17). This keeps the same check
running at the pre-trade step and records every pick it WOULD have blocked:

- ``telemetry/{date}.shadow_with_day_gate.jsonl`` (one row per contract per minute), kept in
  the daily radar ZIP; API ``/api/ai/with-day-gate-shadow/{date}``.
- Real trades carry ``entryContext.pretrade.withDayShadow`` (wouldBlock true/false), so EOD
  can say which real trades the rule would have stopped and how they did.

CE and PE are mirrored: CALL position = (spot − day low) / range, PUT = (day high − spot) / range.
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any, Iterable, Mapping, Optional
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)

IST = ZoneInfo("Asia/Kolkata")
EVENT = "WITH_DAY_GATE_SHADOW"

_day: str = ""
_seen: dict[str, str] = {}
_counts: dict[str, int] = {"CALL": 0, "PUT": 0}
_last: Optional[dict[str, Any]] = None


def reset_for_tests() -> None:
    global _day, _last
    _day = ""
    _seen.clear()
    _counts.update({"CALL": 0, "PUT": 0})
    _last = None


def _roll(date: str) -> None:
    global _day, _last
    if date != _day:
        _day = date
        _seen.clear()
        _counts.update({"CALL": 0, "PUT": 0})
        _last = None


def _side(side: Any) -> str:
    return str(getattr(side, "value", side) or "").upper()


def _num(v: Any) -> Optional[float]:
    try:
        return round(float(v), 2) if v is not None else None
    except (TypeError, ValueError):
        return None


def check_candidate(
    candidate: Any,
    snap: Any,
    *,
    settings: Any = None,
    now: Optional[datetime] = None,
    record: bool = True,
) -> dict[str, Any]:
    """Run the gate check in shadow for one pre-trade candidate. Never raises, never blocks.

    Returns the shadow meta (``{}`` when it does not apply). Would-block picks are written to
    telemetry once per contract per minute.
    """
    try:
        from app.engines.index_lift_turn_guards import index_with_day_entry_shadow

        local = (now or datetime.now(IST)).astimezone(IST)
        meta = index_with_day_entry_shadow(
            str(getattr(candidate, "symbol", "") or ""),
            getattr(candidate, "side", ""),
            snap,
            settings=settings,
            now=local,
        )
        if not meta or not meta.get("wouldBlock") or not record:
            return meta
        note_would_block(candidate, meta, now=local)
        return meta
    except Exception as exc:  # pragma: no cover - shadow must never break trading
        logger.debug("with-day gate shadow skipped: %s", exc)
        return {}


def note_would_block(candidate: Any, meta: Mapping[str, Any], *, now: datetime) -> bool:
    """Record one would-block pick (deduped per contract per minute). Returns True if written."""
    global _last
    local = now.astimezone(IST)
    date = local.strftime("%Y-%m-%d")
    _roll(date)
    sym = str(getattr(candidate, "symbol", "") or meta.get("symbol") or "").upper()
    side = _side(getattr(candidate, "side", "") or meta.get("side"))
    strike = _num(getattr(candidate, "strike", None))
    key = f"{sym}:{side}:{int(strike) if strike is not None else '?'}"
    minute = local.strftime("%H:%M")
    if _seen.get(key) == minute:
        return False
    _seen[key] = minute
    row = {
        "event": EVENT,
        "shadowOnly": True,
        "key": key,
        "symbol": sym,
        "side": side,
        "strike": strike,
        "premium": _num(getattr(candidate, "premium", None)),
        "tier": str(getattr(candidate, "tier", "") or ""),
        "mode": str(getattr(candidate, "mode", "") or ""),
        "score": _num(getattr(candidate, "score", None) or getattr(candidate, "confidence", None)),
        "reason": meta.get("reason"),
        "positionInDirection": meta.get("positionInDirection"),
        "minPosition": meta.get("minPosition"),
        "spot": meta.get("spot"),
        "dayHigh": meta.get("dayHigh"),
        "dayLow": meta.get("dayLow"),
    }
    if side in _counts:
        _counts[side] += 1
    _last = {"at": local.isoformat(), "key": key, "positionInDirection": row["positionInDirection"]}
    try:
        from app.services.radar_learning import record_with_day_gate_shadow

        record_with_day_gate_shadow(date, [row], local)
    except Exception as exc:  # pragma: no cover - telemetry must never break trading
        logger.debug("with-day gate shadow write failed: %s", exc)
    return True


def status_summary(settings: Any = None, now: Optional[datetime] = None) -> dict[str, Any]:
    from app.engines.index_lift_turn_guards import index_with_day_entry_gate_summary

    local = (now or datetime.now(IST)).astimezone(IST)
    _roll(local.strftime("%Y-%m-%d"))
    base = index_with_day_entry_gate_summary(settings)
    return {
        "liveGate": base.get("enabled"),
        "shadowEnabled": base.get("shadowEnabled"),
        "minPosition": base.get("minPosition"),
        "window": base.get("window"),
        "wouldBlockToday": dict(_counts),
        "last": _last,
    }


def summarize(events: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    rows = [e for e in events if e.get("event") == EVENT]
    by_side: dict[str, int] = {"CALL": 0, "PUT": 0}
    keys: dict[str, dict[str, Any]] = {}
    for r in rows:
        side = str(r.get("side") or "")
        if side in by_side:
            by_side[side] += 1
        k = str(r.get("key") or "")
        ts = str(r.get("ts") or "")
        cur = keys.setdefault(k, {"key": k, "first": ts, "last": ts, "minutes": 0})
        cur["minutes"] += 1
        cur["last"] = ts or cur["last"]
    return {
        "rows": len(rows),
        "bySide": by_side,
        "contracts": len(keys),
        "byContract": sorted(keys.values(), key=lambda x: x["first"]),
    }
