"""Fresh-base option for the elite chase gates (#604 explosive-chase-local, fvq chase
ceiling, chase-past-local-base window, perfect-score chase).  ON for CALL since Dec 26
(``chase_fresh_base_enabled`` + ``chase_fresh_base_sides_csv``); PUT off on evidence.

A "strong rally from a fresh base" is, precisely, all of:

1. Tier ELITE or EXPLODING on CALL/PUT.
2. A fresh ICT local base: ``ictBasePremium`` > 0 armed at ``ictBaseArmedAt`` no more
   than ``chase_fresh_base_max_age_minutes`` (60) before now.
3. Premium has lifted from that base by at least ``chase_fresh_base_min_lift_pct`` (8%)
   and at most ``chase_fresh_base_max_pad_pct`` (40%) — pad is measured from the fresh
   base, not the morning/session base.
4. The base is genuinely later than the session base: the session move
   (``dailyMovePct``) exceeds the fresh pad by ``chase_fresh_base_min_session_excess_pct``
   (10 points).
5. The lift is still live: ``velocity3s`` >= 0 and ``velocity9s`` > 0.
6. The index agrees: spot chart direction BULLISH (CALL) / BEARISH (PUT), or 5m index
   momentum with the same sign (``chase_fresh_base_require_index_agree``).

When true, the elite chase gates measure pad from the fresh base (the caller swaps the
local pad for the fresh pad) and the EXPLOSIVE-setup chase block is waived.  It never
touches #776 moneyness, #1026, #1018/#1037, #1011, the 10:00 start or the pre-order
fade checks.  No broker calls.

One rule decides the distance (Dec 26): a pass is noted per contract for
``chase_fresh_base_owner_ttl_seconds``. While noted, the later checks whose own caps sit
below this rule's 8 % floor (``chase_fresh_base_owns_rise_reasons_csv``: the 7 %/₹20
near-base wait, the 8 % promoted-pad cap) step aside — see :func:`fresh_base_owns_rise`.
Limits are measured from the radar archives (see the comment on the settings in config.py).
"""

from __future__ import annotations

import time
from datetime import datetime
from typing import Any, Mapping, Optional
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")

# (SYMBOL, strike, SIDE) -> {"ts": epoch seconds, **meta} of the last pass.
_grants: dict[tuple[str, str, str], dict[str, Any]] = {}
_owned_count = 0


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


def _settings(settings: Any = None) -> Any:
    if settings is None:
        from app.config import get_settings

        return get_settings()
    return settings


def _csv(value: Any) -> list[str]:
    return [x.strip() for x in str(value or "").split(",") if x.strip()]


def fresh_base_sides(settings: Any = None) -> set[str]:
    return {s.upper() for s in _csv(getattr(_settings(settings), "chase_fresh_base_sides_csv", "CALL"))}


def _side_u(side: Any) -> str:
    return str(getattr(side, "value", side) or "").upper()


def _key(symbol: Any, strike: Any, side: Any) -> tuple[str, str, str]:
    try:
        k = f"{float(strike or 0):g}"
    except (TypeError, ValueError):
        k = str(strike or "")
    return str(symbol or "").upper(), k, _side_u(side)


def _note(evidence: Mapping[str, Any], side_u: str, ok: bool, meta: Mapping[str, Any]) -> None:
    symbol = evidence.get("symbol")
    strike = evidence.get("strike")
    if not symbol or strike in (None, ""):
        return
    key = _key(symbol, strike, side_u)
    if ok:
        _grants[key] = {**meta, "ts": time.time()}
    else:
        _grants.pop(key, None)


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
    record: bool = True,
) -> tuple[bool, dict[str, Any]]:
    """Return (waive, meta). meta["freshBasePadPct"] is the pad from the fresh base.

    With ``record`` (default) and ``symbol``/``strike`` in ``evidence``, a pass is noted for
    :func:`fresh_base_owns_rise` and a failure clears that contract's note.
    """
    settings = _settings(settings)
    meta: dict[str, Any] = {"freshBaseChase": False}
    if not bool(getattr(settings, "chase_fresh_base_enabled", False)):
        meta["freshBaseReason"] = "disabled"
        return False, meta
    side_u = _side_u(side or evidence.get("side"))
    if side_u not in ("CALL", "PUT"):
        meta["freshBaseReason"] = "side"
        return False, meta
    if side_u not in fresh_base_sides(settings):
        meta["freshBaseReason"] = "side_off"
        return False, meta
    ok, meta = _evaluate(evidence, side_u, meta, snap=snap, now=now, settings=settings)
    if record:
        _note(evidence, side_u, ok, meta)
    return ok, meta


def _evaluate(
    evidence: Mapping[str, Any],
    side_u: str,
    meta: dict[str, Any],
    *,
    snap: Any,
    now: Optional[datetime],
    settings: Any,
) -> tuple[bool, dict[str, Any]]:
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
    max_age = _num(getattr(settings, "chase_fresh_base_max_age_minutes", 60.0)) or 60.0
    if age_min < 0 or age_min > max_age + 1e-9:
        meta["freshBaseReason"] = "base_stale"
        return False, meta
    min_lift = _num(getattr(settings, "chase_fresh_base_min_lift_pct", 8.0))
    max_pad = _num(getattr(settings, "chase_fresh_base_max_pad_pct", 40.0)) or 40.0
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


def note_fresh_base_rise(
    alert: Mapping[str, Any],
    *,
    symbol: Any,
    side: Any,
    strike: Any,
    snap: Any = None,
    settings: Any = None,
) -> bool:
    """Evaluate the rule for a radar alert (with the live index read) and note the result.

    Called once per alert by the selector before its entry checks, so the checks that run
    before the elite gate (the promoted-pad cap) see the same decision. Never raises.
    """
    try:
        ok, _meta = fresh_base_chase_waiver(
            {**dict(alert or {}), "symbol": symbol, "strike": strike, "side": _side_u(side)},
            side=_side_u(side), snap=snap, settings=settings,
        )
        return bool(ok)
    except Exception:  # pragma: no cover - a waiver must never break the selector
        return False


def fresh_base_owns_rise(
    symbol: Any,
    side: Any,
    strike: Any,
    *,
    reason: str,
    settings: Any = None,
    now: Optional[float] = None,
) -> tuple[bool, dict[str, Any]]:
    """True when the fresh-base rule accepted this contract's rise within the TTL and
    ``reason`` is one of the distance checks it owns (prefix match)."""
    global _owned_count
    settings = _settings(settings)
    if not bool(getattr(settings, "chase_fresh_base_enabled", False)):
        return False, {}
    if not bool(getattr(settings, "chase_fresh_base_owns_rise_enabled", True)):
        return False, {}
    r = str(reason or "")
    if not any(r.startswith(x) for x in _csv(getattr(settings, "chase_fresh_base_owns_rise_reasons_csv", ""))):
        return False, {}
    side_u = _side_u(side)
    if side_u not in fresh_base_sides(settings):
        return False, {}
    g = _grants.get(_key(symbol, strike, side_u))
    if not g:
        return False, {}
    ttl = _num(getattr(settings, "chase_fresh_base_owner_ttl_seconds", 90.0)) or 90.0
    ts = time.time() if now is None else float(now)
    if ts - float(g.get("ts") or 0) > ttl:
        return False, {}
    _owned_count += 1
    return True, {**{k: v for k, v in g.items() if k != "ts"}, "mode": "fresh_base_owns_rise", "ownedReason": r}


def fresh_base_owns_rise_for(obj: Any, reason: str) -> tuple[bool, dict[str, Any]]:
    """Same as :func:`fresh_base_owns_rise` for a candidate or explosion event; never raises."""
    if obj is None:
        return False, {}
    try:
        return fresh_base_owns_rise(
            getattr(obj, "symbol", ""), getattr(obj, "side", None), getattr(obj, "strike", 0),
            reason=reason,
        )
    except Exception:  # pragma: no cover
        return False, {}


def fresh_base_summary(settings: Any = None) -> dict[str, Any]:
    settings = _settings(settings)
    return {
        "enabled": bool(getattr(settings, "chase_fresh_base_enabled", False)),
        "sides": sorted(fresh_base_sides(settings)),
        "maxAgeMinutes": _num(getattr(settings, "chase_fresh_base_max_age_minutes", 60.0)),
        "liftPct": [
            _num(getattr(settings, "chase_fresh_base_min_lift_pct", 8.0)),
            _num(getattr(settings, "chase_fresh_base_max_pad_pct", 40.0)),
        ],
        "ownsRise": {
            "enabled": bool(getattr(settings, "chase_fresh_base_owns_rise_enabled", True)),
            "reasons": _csv(getattr(settings, "chase_fresh_base_owns_rise_reasons_csv", "")),
            "ttlSeconds": _num(getattr(settings, "chase_fresh_base_owner_ttl_seconds", 90.0)),
            "liveNotes": len(_grants),
            "ownedSinceStart": _owned_count,
        },
    }


def _reset_for_tests() -> None:
    global _owned_count
    _grants.clear()
    _owned_count = 0
