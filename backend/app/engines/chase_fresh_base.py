"""Fresh-base option for the elite chase gates (#604 explosive-chase-local, fvq chase
ceiling, chase-past-local-base window).  DEFAULT OFF (``chase_fresh_base_enabled``).

A "strong rally from a fresh base" is, precisely, all of:

1. Tier ELITE or EXPLODING on CALL/PUT.
2. A fresh ICT local base: ``ictBasePremium`` > 0 armed at ``ictBaseArmedAt`` no more
   than ``chase_fresh_base_max_age_minutes`` (30) before now.
3. Premium has lifted from that base by at least ``chase_fresh_base_min_lift_pct`` (8%)
   and at most ``chase_fresh_base_max_pad_pct`` (25%) — pad is measured from the fresh
   base, not the morning/session base.
4. The base is genuinely later than the session base: the session move
   (``dailyMovePct``) exceeds the fresh pad by ``chase_fresh_base_min_session_excess_pct``
   (10 points).
5. The lift is still live: ``velocity3s`` >= 0 and ``velocity9s`` > 0.
6. The index agrees: spot chart direction BULLISH (CALL) / BEARISH (PUT), or 5m index
   momentum with the same sign (``chase_fresh_base_require_index_agree``).

When true, the three chase gates measure pad from the fresh base (the caller swaps the
local pad for the fresh pad) and the EXPLOSIVE-setup chase block is waived.  It never
touches #776 moneyness, #1026, #1018/#1037, #1011, the 10:00 start or the pre-order
fade checks.  No broker calls.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Mapping, Optional
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")


def _num(v: Any) -> float:
    try:
        return float(v or 0)
    except (TypeError, ValueError):
        return 0.0


def _parse(ts: Any) -> Optional[datetime]:
    if not ts:
        return None
    if isinstance(ts, datetime):
        return ts if ts.tzinfo else ts.replace(tzinfo=IST)
    try:
        dt = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=IST)


def _index_agrees(side: str, snap: Any) -> tuple[bool, dict[str, Any]]:
    chart = getattr(snap, "spotChart", None) if snap is not None else None
    if chart is None:
        return False, {"indexAgree": False, "indexReason": "no_spot_chart"}
    direction = str(getattr(chart, "direction", "") or "").upper()
    mom5 = _num(getattr(chart, "momentum5Pct", 0))
    if side == "CALL":
        ok = direction == "BULLISH" or mom5 > 0
    else:
        ok = direction == "BEARISH" or mom5 < 0
    return ok, {"indexAgree": ok, "indexDirection": direction, "indexMomentum5Pct": mom5}


def fresh_base_chase_waiver(
    evidence: Mapping[str, Any],
    *,
    side: str,
    snap: Any = None,
    now: Optional[datetime] = None,
    settings: Any = None,
) -> tuple[bool, dict[str, Any]]:
    """Return (waive, meta). meta["freshBasePadPct"] is the pad from the fresh base."""
    if settings is None:
        from app.config import get_settings

        settings = get_settings()
    meta: dict[str, Any] = {"freshBaseChase": False}
    if not bool(getattr(settings, "chase_fresh_base_enabled", False)):
        meta["freshBaseReason"] = "disabled"
        return False, meta
    side_u = str(side or evidence.get("side") or "").upper()
    if side_u not in ("CALL", "PUT"):
        meta["freshBaseReason"] = "side"
        return False, meta
    tier = str(evidence.get("tier") or "").upper()
    if tier not in ("ELITE", "EXPLODING"):
        meta["freshBaseReason"] = "tier"
        return False, meta
    base = _num(evidence.get("ictBasePremium"))
    prem = _num(evidence.get("premium"))
    armed_at = _parse(evidence.get("ictBaseArmedAt"))
    if base <= 0 or prem <= 0 or armed_at is None:
        meta["freshBaseReason"] = "no_fresh_base"
        return False, meta
    current = now or datetime.now(IST)
    if current.tzinfo is None:
        current = current.replace(tzinfo=IST)
    age_min = (current - armed_at).total_seconds() / 60.0
    pad = (prem / base - 1.0) * 100.0
    meta.update(
        {
            "freshBasePremium": round(base, 2),
            "freshBaseArmedAt": armed_at.isoformat(),
            "freshBaseAgeMinutes": round(age_min, 1),
            "freshBasePadPct": round(pad, 2),
        }
    )
    max_age = _num(getattr(settings, "chase_fresh_base_max_age_minutes", 30.0)) or 30.0
    if age_min < 0 or age_min > max_age + 1e-9:
        meta["freshBaseReason"] = "base_stale"
        return False, meta
    min_lift = _num(getattr(settings, "chase_fresh_base_min_lift_pct", 8.0))
    max_pad = _num(getattr(settings, "chase_fresh_base_max_pad_pct", 25.0)) or 25.0
    if pad < min_lift - 1e-9:
        meta["freshBaseReason"] = "lift_too_small"
        return False, meta
    if pad > max_pad + 1e-9:
        meta["freshBaseReason"] = "pad_above_max"
        return False, meta
    excess = _num(getattr(settings, "chase_fresh_base_min_session_excess_pct", 10.0))
    session_move = _num(evidence.get("dailyMovePct"))
    meta["sessionMovePct"] = round(session_move, 2)
    if session_move < pad + excess - 1e-9:
        meta["freshBaseReason"] = "not_fresher_than_session_base"
        return False, meta
    v3 = _num(evidence.get("velocity3s"))
    v9 = _num(evidence.get("velocity9s"))
    if v3 < 0 or v9 <= 0:
        meta["freshBaseReason"] = "lift_not_live"
        return False, meta
    if bool(getattr(settings, "chase_fresh_base_require_index_agree", True)):
        agree, imeta = _index_agrees(side_u, snap)
        meta.update(imeta)
        if not agree:
            meta["freshBaseReason"] = "index_disagrees"
            return False, meta
    meta["freshBaseChase"] = True
    meta["freshBaseReason"] = "ok"
    return True, meta
