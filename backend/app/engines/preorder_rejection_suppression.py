"""Short-lived exact-leg suppression after safe pre-order execution rejections.

Opposite-side block (#921): a premium-fade / exec-chase reject on one side of an index blocks
the other side of that index for ``preorder_reject_opposite_side_suppression_seconds`` (180 s).
Every new reject restarts the timer, so repeated rejects chain it: Nov 10–Dec 17, 365 of 697
blocks ran past 4 min, 91 past 10 min, longest 66 min (Dec 17 NIFTY CE locked 10:03–10:45 by
45 NIFTY PE fade rejects while NIFTY rallied).

Chain release (Dec 17, owner's call): once a chain is older than
``preorder_reject_opposite_side_chain_release_after_seconds`` (180 s — the block's own length),
a blocked side whose index is with the day (position in direction ≥ 0.70, same read as the
with-day waivers) is let through. Replay (one trade at a time per index, ₹18k, production
exit; index position read three ways — tick, close, minute average):
  CALL released, index ≥0.70   28–32 trades, +₹60.5k to +₹66.8k (Dec +₹17.7k to +₹22.1k),
                               +₹30k to +₹36k without the top 2 winners; quick exit +₹22k–25k
  CALL, index <0.70 (kept)     −₹8k to −₹15k
  PUT released, index ≥0.70    40–42 trades, −₹32k to −₹34k  → PUT not released by default
CALL only (``preorder_reject_opposite_side_chain_release_sides_csv``) — documented CE/PE
asymmetry; the PUT path is mirrored in code ("CALL,PUT" turns it on).
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from app.config import get_settings
from app.models.schemas import Side

IST = ZoneInfo("Asia/Kolkata")

PREORDER_PREMIUM_FADING_REASONS = frozenset({
    "exec_premium_fading_at_execution",
    "exec_premium_chart_fading",
    "exec_premium_fading_high_score",
    "exec_mtf_premium_1m_fading",
    "exec_mtf_premium_5m_fading",
})

PREORDER_EXEC_CHASE_REASONS = frozenset({
    "premium_extended_session_near_base_chase",
    "exec_mtf_premium_htf_opposes",
    "premium_vertical_chase_at_high",
})

_suppressed_until: dict[tuple[str, str, str, float, str, str], datetime] = {}
# After a CALL fade-reject at execution, block PUT on the same index (and mirror CE after PE).
_symbol_opposite_suppressed_until: dict[tuple[str, str], datetime] = {}
# When the current (unbroken) opposite-side block on (symbol, side) started.
_symbol_opposite_chain_start: dict[tuple[str, str], datetime] = {}
_chain_release_counts: dict[str, int] = {"CALL": 0, "PUT": 0}
_chain_release_last: dict[str, Any] = {}
_session_date: str | None = None


def _candidate_key(candidate: Any) -> tuple[str, str, str, float, str, str]:
    side = getattr(candidate, "side", "")
    side_value = side.value if isinstance(side, Side) else str(side).upper()
    strategy = getattr(candidate, "strategy_type", "")
    strategy_value = strategy.value if hasattr(strategy, "value") else str(strategy).upper()
    snap = getattr(candidate, "snap", None)
    expiry = str(getattr(snap, "optionExpiry", "") or "")
    return (
        str(getattr(candidate, "symbol", "") or "").upper(),
        expiry,
        side_value,
        float(getattr(candidate, "strike", 0) or 0),
        str(getattr(candidate, "mode", "") or "").lower(),
        strategy_value,
    )


def _roll_session(now: datetime) -> None:
    global _session_date
    today = now.astimezone(IST).strftime("%Y-%m-%d")
    if _session_date != today:
        _suppressed_until.clear()
        _symbol_opposite_suppressed_until.clear()
        _symbol_opposite_chain_start.clear()
        _chain_release_counts.update({"CALL": 0, "PUT": 0})
        _chain_release_last.clear()
        _session_date = today


def _opposite_side(side_value: str) -> str:
    return "PUT" if side_value == "CALL" else "CALL"


def suppress_after_preorder_rejection(
    candidate: Any,
    reason: str,
    *,
    now: datetime | None = None,
) -> bool:
    """Suppress only typed premium-fade failures known to happen before submission."""
    if reason not in PREORDER_PREMIUM_FADING_REASONS and reason not in PREORDER_EXEC_CHASE_REASONS:
        return False
    current = now or datetime.now(IST)
    _roll_session(current)
    settings = get_settings()
    recorded = False
    seconds = max(
        0,
        int(getattr(settings, "preorder_rejection_suppression_seconds", 30) or 0),
    )
    if seconds > 0:
        _suppressed_until[_candidate_key(candidate)] = current + timedelta(seconds=seconds)
        recorded = True

    if bool(getattr(settings, "preorder_reject_opposite_side_suppression_enabled", True)):
        opp_seconds = max(
            0,
            int(
                getattr(settings, "preorder_reject_opposite_side_suppression_seconds", 180)
                or 0
            ),
        )
        if opp_seconds > 0:
            side = getattr(candidate, "side", "")
            side_value = side.value if isinstance(side, Side) else str(side).upper()
            sym = str(getattr(candidate, "symbol", "") or "").upper()
            if side_value in {"CALL", "PUT"} and sym:
                opp = _opposite_side(side_value)
                prev_until = _symbol_opposite_suppressed_until.get((sym, opp))
                if prev_until is None or current >= prev_until:
                    # Block had lapsed (or never existed): a new chain starts here.
                    _symbol_opposite_chain_start[(sym, opp)] = current
                else:
                    _symbol_opposite_chain_start.setdefault((sym, opp), current)
                _symbol_opposite_suppressed_until[(sym, opp)] = current + timedelta(
                    seconds=opp_seconds,
                )
                recorded = True
    return recorded


def candidate_preorder_rejection_suppressed(
    candidate: Any,
    *,
    now: datetime | None = None,
) -> bool:
    current = now or datetime.now(IST)
    _roll_session(current)
    key = _candidate_key(candidate)
    until = _suppressed_until.get(key)
    if until is None:
        return False
    if current < until:
        return True
    _suppressed_until.pop(key, None)
    return False


def symbol_opposite_side_preorder_blocked(
    candidate: Any,
    *,
    now: datetime | None = None,
) -> tuple[bool, str]:
    """Block PUT after a recent CALL premium-fade reject on the same index (mirror for PE→CE)."""
    settings = get_settings()
    if not bool(getattr(settings, "preorder_reject_opposite_side_suppression_enabled", True)):
        return False, "ok"
    current = now or datetime.now(IST)
    _roll_session(current)
    side = getattr(candidate, "side", "")
    side_value = side.value if isinstance(side, Side) else str(side).upper()
    sym = str(getattr(candidate, "symbol", "") or "").upper()
    if side_value not in {"CALL", "PUT"} or not sym:
        return False, "ok"
    until = _symbol_opposite_suppressed_until.get((sym, side_value))
    if until is None:
        return False, "ok"
    if current < until:
        if side_value == "PUT":
            from app.engines.index_lift_turn_guards import (
                index_lift_turn_option_rip_waiver,
            )

            rip_ok, _, _ = index_lift_turn_option_rip_waiver(
                Side.PUT,
                explosion_event=getattr(candidate, "explosion_event", None),
                alert=(
                    candidate.alert
                    if isinstance(getattr(candidate, "alert", None), dict)
                    else None
                ),
            )
            if rip_ok:
                return False, "ok"
        elif side_value == "CALL":
            from app.engines.index_lift_turn_guards import (
                index_lift_turn_option_rip_waiver,
            )

            rip_ok, _, _ = index_lift_turn_option_rip_waiver(
                Side.CALL,
                explosion_event=getattr(candidate, "explosion_event", None),
                alert=(
                    candidate.alert
                    if isinstance(getattr(candidate, "alert", None), dict)
                    else None
                ),
            )
            if rip_ok:
                return False, "ok"
        released, _meta = opposite_side_chain_release(candidate, now=current, settings=settings)
        if released:
            return False, "ok"
        other = _opposite_side(side_value)
        return True, f"preorder_opposite_side_after_{other.lower()}_fade_reject"
    _symbol_opposite_suppressed_until.pop((sym, side_value), None)
    _symbol_opposite_chain_start.pop((sym, side_value), None)
    return False, "ok"


def _csv_upper(text: Any) -> set[str]:
    return {s.strip().upper() for s in str(text or "").split(",") if s.strip()}


def opposite_side_chain_release(
    candidate: Any,
    *,
    now: datetime | None = None,
    settings: Any = None,
    record: bool = True,
) -> tuple[bool, dict[str, Any]]:
    """Let a chained opposite-side block go once it is older than 3 min and the index is with the day.

    CALL: index position (spot − day low) / (day high − day low) ≥ min position.
    PUT mirror: (day high − spot) / range ≥ min position. Fails closed (no index read → blocked).
    """
    settings = settings or get_settings()
    if not bool(getattr(settings, "preorder_reject_opposite_side_chain_release_enabled", True)):
        return False, {}
    side = getattr(candidate, "side", "")
    side_value = side.value if isinstance(side, Side) else str(side).upper()
    if side_value not in _csv_upper(
        getattr(settings, "preorder_reject_opposite_side_chain_release_sides_csv", "CALL")
    ):
        return False, {}
    sym = str(getattr(candidate, "symbol", "") or "").upper()
    current = now or datetime.now(IST)
    start = _symbol_opposite_chain_start.get((sym, side_value))
    if start is None:
        return False, {}
    after = float(
        getattr(settings, "preorder_reject_opposite_side_chain_release_after_seconds", 180) or 0
    )
    chain_s = (current - start).total_seconds()
    meta: dict[str, Any] = {
        "mode": "opposite_side_chain_release",
        "symbol": sym,
        "side": side_value,
        "chainSeconds": round(chain_s, 1),
        "afterSeconds": after,
    }
    if chain_s + 1e-6 < after:
        return False, meta
    from app.engines.with_day_waivers import index_direction_read

    read = index_direction_read(sym, side_value, getattr(candidate, "snap", None))
    if read is None:
        meta["indexUnknown"] = True
        return False, meta
    min_pos = float(
        getattr(settings, "preorder_reject_opposite_side_chain_release_min_position", 0.70) or 0.0
    )
    pos = float(read.get("positionInDirection") or 0.0)
    meta.update({"positionInDirection": round(pos, 4), "minPosition": min_pos,
                 "spot": read.get("spot"), "dayLow": read.get("dayLow"), "dayHigh": read.get("dayHigh")})
    if pos + 1e-9 < min_pos:
        return False, meta
    if record:
        _chain_release_counts[side_value] = _chain_release_counts.get(side_value, 0) + 1
        _chain_release_last[side_value] = {
            **meta,
            "strike": getattr(candidate, "strike", None),
            "at": current.astimezone(IST).strftime("%H:%M:%S"),
        }
    return True, meta


def opposite_side_block_summary(settings: Any = None, *, now: datetime | None = None) -> dict[str, Any]:
    """HUD: opposite-side block settings, active chains and chain releases today."""
    settings = settings or get_settings()
    current = now or datetime.now(IST)
    _roll_session(current)
    active = {
        f"{sym}:{side}": {
            "until": until.astimezone(IST).strftime("%H:%M:%S"),
            "chainStart": (
                _symbol_opposite_chain_start[(sym, side)].astimezone(IST).strftime("%H:%M:%S")
                if (sym, side) in _symbol_opposite_chain_start else None
            ),
        }
        for (sym, side), until in _symbol_opposite_suppressed_until.items()
        if until > current
    }
    return {
        "enabled": bool(getattr(settings, "preorder_reject_opposite_side_suppression_enabled", True)),
        "seconds": int(getattr(settings, "preorder_reject_opposite_side_suppression_seconds", 180) or 0),
        "chainRelease": {
            "enabled": bool(getattr(settings, "preorder_reject_opposite_side_chain_release_enabled", True)),
            "sides": sorted(_csv_upper(
                getattr(settings, "preorder_reject_opposite_side_chain_release_sides_csv", "CALL")
            )),
            "afterSeconds": float(
                getattr(settings, "preorder_reject_opposite_side_chain_release_after_seconds", 180) or 0
            ),
            "minPosition": float(
                getattr(settings, "preorder_reject_opposite_side_chain_release_min_position", 0.70) or 0.0
            ),
            "releasedToday": dict(_chain_release_counts),
            "last": dict(_chain_release_last),
        },
        "activeBlocks": active,
    }


def reset_preorder_rejection_suppressions() -> None:
    global _session_date
    _suppressed_until.clear()
    _symbol_opposite_suppressed_until.clear()
    _symbol_opposite_chain_start.clear()
    _chain_release_counts.update({"CALL": 0, "PUT": 0})
    _chain_release_last.clear()
    _session_date = None
