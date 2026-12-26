"""Dip-recovery chase waiver — buy the first rise after a dip-stop (CALL by default).

Owner's ask (Dec 25): "after dipping it will start rising … when it stops dipping and continues
to rise, it should take the trade … after some time the dip is over, it should be picked again.
Why is it not picking again?"

What happens today: a top pick is cancelled at the order step because its premium is still
dipping (``exec_*premium*fading*``). Minutes later the dip ends and the selector picks the same
contract again, but the elite chase checks (FVQ ceiling, past-local-base window, explosive chase
local, perfect-score chase) now read the rise off the dip as a chase and block every re-pick.

Waiver — an elite-lane chase block steps aside for one contract when ALL hold:

* the same contract was cancelled at the order step for premium fading within the last
  ``dip_recovery_waiver_window_minutes`` (40), the cancel itself at 10:00–14:45 IST;
* its premium is now ``min_lift_pct``–``max_lift_pct`` (8–25 %) above the lowest premium seen
  since that cancel: the dip is over and the rise is still young;
* the side is in ``dip_recovery_waiver_sides_csv`` (CALL);
* 10:00–15:05 IST, and fewer than ``max_entries_per_day`` (1) trades opened through it today.

Only the elite chase checks in ``dip_recovery_waiver_reasons_csv`` are waived. Explosion-lane
chase checks, every order-step check (premium fading, chart, risk caps), stops and sizing still
apply unchanged.

Evidence (37 sessions Nov 02 – Dec 24, radar funnel + minute premium tape; buy at the minute the
chase check blocked the re-pick; 20 % stop, keep 65 % of the gain after +20 %, ≈1 % costs; first
such re-pick per day):

* CALL, elite chase checks, 8–25 % above the low, ≤ 40 min: 26 days, 16 wins, PF 2.06
  (Nov 02–Dec 10: 1.52; Dec 11–24: 3.97); without the two best days PF 1.36.
* CALL, explosion-lane chase checks: PF 0.77 over every case, 0.61 without the two best days →
  not waived.
* CALL more than 25 % above the low: PF 0.65 → the upper bound.
* PUT, same rule: PF 0.70 over 503 cases; first per day 1.08, 0.88 without the two best days →
  PUT off by default (documented CE/PE asymmetry). The rule is mirrored by construction:
  adding "PUT" to the sides CSV enables it, and the ownership below, for puts.

One rule decides the rise (Dec 26, owner: "any one thing should run, not both"). The replay
above bought the re-pick outright, but live, five older checks then stopped the same rise,
each by its own threshold: the 7 %/₹20 near-base cap (an 8 % lift is above 7 %), the 8 %
promoted-pad cap, post-peak chase (a rise off the dip low is "near the top of a run"), the
5-min premium candle still printing the dip, and lift-confirm re-arming on the pre-dip 5-min
high and waiting for a second 12 % lift. Dec 02–23, 9 of the 12 re-picks with a logged pad sat
above the 8 % pad cap. While the contract is in the band, :func:`dip_recovery_owns_rise` makes
those checks (``dip_recovery_owns_rise_reasons_csv``) step aside; the 1-a-day cap counts it.

Best case: index-direction and selection-quality checks still stop some of these buys, and
live prices can sit slightly above minute prices.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Mapping, Optional
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")

META_KEY = "dipRecoveryChaseWaiver"

_dips: dict[str, dict[str, Any]] = {}
_grants: dict[str, dict[str, Any]] = {}
_entries: list[tuple[float, str]] = []
_counts: dict[str, int] = {"dipsNoted": 0, "waived": 0, "ownedRise": 0}
_last: dict[str, Any] = {}
_day: Optional[str] = None


def _settings(settings: Any = None) -> Any:
    if settings is not None:
        return settings
    from app.config import get_settings

    return get_settings()


def _side_u(side: Any) -> str:
    raw = str(getattr(side, "value", side) or "").upper()
    if raw in {"CALL", "CE", "C"}:
        return "CALL"
    if raw in {"PUT", "PE", "P"}:
        return "PUT"
    return raw


def _key(symbol: Any, strike: Any, side: Any) -> str:
    try:
        k = f"{float(strike):g}"
    except (TypeError, ValueError):
        k = str(strike)
    return f"{str(symbol or '').upper()}:{_side_u(side)}:{k}"


def _csv(text: Any) -> list[str]:
    return [s.strip() for s in str(text or "").split(",") if s.strip()]


def _hm(text: Any, default: int) -> int:
    try:
        h, m = str(text).strip().split(":")
        return int(h) * 60 + int(m)
    except Exception:
        return default


def _f(settings: Any, name: str, default: float) -> float:
    try:
        return float(getattr(settings, name, default))
    except (TypeError, ValueError):
        return default


def _ts(now: Optional[float]) -> float:
    return datetime.now(IST).timestamp() if now is None else float(now)


def _minute(ts: float) -> int:
    local = datetime.fromtimestamp(ts, IST)
    return local.hour * 60 + local.minute


def _roll_day(ts: float) -> None:
    global _day
    day = datetime.fromtimestamp(ts, IST).date().isoformat()
    if _day != day:
        _day = day
        _dips.clear()
        _grants.clear()
        _entries.clear()
        _last.clear()
        for k in list(_counts):
            _counts[k] = 0


def _enabled(settings: Any) -> bool:
    return bool(getattr(settings, "dip_recovery_waiver_enabled", False))


def _sides(settings: Any) -> set[str]:
    return {_side_u(s) for s in _csv(getattr(settings, "dip_recovery_waiver_sides_csv", "CALL"))}


def _prefix_match(reason: str, csv_text: Any) -> bool:
    r = str(reason or "").strip().lower()
    return bool(r) and any(r.startswith(p.lower()) for p in _csv(csv_text))


def _window_seconds(settings: Any) -> float:
    return _f(settings, "dip_recovery_waiver_window_minutes", 40.0) * 60.0


def _expire(settings: Any, ts: float) -> None:
    window = _window_seconds(settings)
    for k in [k for k, d in _dips.items() if ts - d["dipTs"] > window]:
        del _dips[k]


def reset_dip_recovery_waiver() -> None:
    global _day
    _dips.clear()
    _grants.clear()
    _entries.clear()
    _last.clear()
    for k in list(_counts):
        _counts[k] = 0
    _day = None


def note_fade_reject(
    candidate: Any, reason: str, *, settings: Any = None, now: Optional[float] = None,
) -> bool:
    """Remember a contract the order step cancelled because its premium was still dipping."""
    settings = _settings(settings)
    if not _enabled(settings) or candidate is None:
        return False
    if not _prefix_match(reason, getattr(settings, "dip_recovery_waiver_fade_reasons_csv", "")):
        return False
    side = _side_u(getattr(candidate, "side", None))
    if side not in _sides(settings):
        return False
    ts = _ts(now)
    _roll_day(ts)
    minute = _minute(ts)
    start = _hm(getattr(settings, "dip_recovery_waiver_start_hm", "10:00"), 600)
    dip_end = _hm(getattr(settings, "dip_recovery_waiver_dip_end_hm", "14:45"), 885)
    if not (start <= minute <= dip_end):
        return False
    try:
        prem = float(getattr(candidate, "premium", 0) or 0)
    except (TypeError, ValueError):
        prem = 0.0
    if prem <= 0:
        return False
    _expire(settings, ts)
    k = _key(getattr(candidate, "symbol", ""), getattr(candidate, "strike", 0), side)
    d = _dips.get(k)
    if d is None:
        # The first cancel of a dip anchors the window; later cancels while it is still
        # dipping only lower the tracked low (the window does not slide forward).
        _dips[k] = {
            "key": k, "dipTs": ts, "dipPremium": prem, "low": prem, "lastPremium": prem,
            "dipReason": str(reason or ""),
        }
        _counts["dipsNoted"] = _counts.get("dipsNoted", 0) + 1
    else:
        d["low"] = min(float(d["low"]), prem)
        d["lastPremium"] = prem
    return True


def observe_dip_recovery(
    snapshots: Mapping[str, Any], *, settings: Any = None, now: Optional[float] = None,
) -> None:
    """Every cycle: track the live premium and post-cancel low of each noted dip (no orders)."""
    settings = _settings(settings)
    if not _enabled(settings) or not _dips:
        return
    ts = _ts(now)
    _roll_day(ts)
    from app.engines.snapshot_fast import resolve_trade_premium
    from app.models.schemas import Side

    for d in list(_dips.values()):
        sym, side, strike = d["key"].split(":")
        snap = (snapshots or {}).get(sym)
        if snap is None:
            continue
        try:
            prem = resolve_trade_premium(snap, float(strike), Side(side))
        except Exception:
            prem = None
        if prem and prem > 0:
            d["low"] = min(float(d["low"]), float(prem))
            d["lastPremium"] = float(prem)
    _expire(settings, ts)


def _entries_today() -> int:
    return len(_entries)


def _evaluate(
    symbol: Any,
    side_u: str,
    strike: Any,
    *,
    reason: str,
    premium: Any,
    settings: Any,
    ts: float,
) -> tuple[bool, dict[str, Any]]:
    """The dip-then-rise band for one contract: noted dip, in hours, under the cap, 8–25 % up."""
    _roll_day(ts)
    _expire(settings, ts)
    k = _key(symbol, strike, side_u)
    d = _dips.get(k)
    if d is None:
        return False, {}
    minute = _minute(ts)
    start = _hm(getattr(settings, "dip_recovery_waiver_start_hm", "10:00"), 600)
    end = _hm(getattr(settings, "dip_recovery_waiver_end_hm", "15:05"), 905)
    cap = int(_f(settings, "dip_recovery_waiver_max_entries_per_day", 1))
    try:
        prem = float(d.get("lastPremium") or 0) or float(premium or 0)
    except (TypeError, ValueError):
        prem = 0.0
    low = float(d.get("low") or 0)
    lift = (prem / low - 1.0) * 100.0 if low > 0 and prem > 0 else 0.0
    min_lift = _f(settings, "dip_recovery_waiver_min_lift_pct", 8.0)
    max_lift = _f(settings, "dip_recovery_waiver_max_lift_pct", 25.0)
    meta: dict[str, Any] = {
        "mode": "dip_recovery_chase_waiver",
        "key": k,
        "waivedReason": str(reason or ""),
        "dipReason": d.get("dipReason"),
        "dipAt": datetime.fromtimestamp(d["dipTs"], IST).strftime("%H:%M:%S"),
        "dipPremium": round(float(d["dipPremium"]), 2),
        "lowSinceDip": round(low, 2),
        "premium": round(prem, 2),
        "liftPct": round(lift, 2),
        "liftBandPct": [min_lift, max_lift],
        "minutesSinceDip": round((ts - d["dipTs"]) / 60.0, 1),
        "entriesToday": _entries_today(),
        "maxEntriesPerDay": cap,
    }
    if not (start <= minute <= end):
        return False, {**meta, "held": "outside_window"}
    if _entries_today() >= cap:
        return False, {**meta, "held": "daily_cap"}
    if low <= 0 or prem <= 0:
        return False, {**meta, "held": "no_price"}
    if lift + 1e-9 < min_lift:
        return False, {**meta, "held": "still_near_low"}
    if lift + 1e-9 >= max_lift:
        return False, {**meta, "held": "ran_too_far"}
    return True, meta


def _grant(meta: dict[str, Any], ts: float, counter: str) -> None:
    k = str(meta.get("key") or "")
    prev = _grants.get(k) or {}
    waived = list(prev.get("waivedReasons") or [])
    if prev.get("waivedReason") and prev["waivedReason"] not in waived:
        waived.append(prev["waivedReason"])
    if meta.get("waivedReason") and meta["waivedReason"] not in waived:
        waived.append(meta["waivedReason"])
    _grants[k] = {**meta, "waivedReasons": waived, "grantTs": ts}
    _counts[counter] = _counts.get(counter, 0) + 1
    _last.clear()
    _last.update({**meta, "at": datetime.fromtimestamp(ts, IST).strftime("%H:%M:%S")})


def dip_recovery_chase_waiver(
    symbol: Any,
    side: Any,
    strike: Any,
    *,
    reason: str,
    premium: Any = None,
    settings: Any = None,
    now: Optional[float] = None,
    record: bool = True,
) -> tuple[bool, dict[str, Any]]:
    """True when the elite chase block ``reason`` should step aside for this re-pick."""
    settings = _settings(settings)
    if not _enabled(settings):
        return False, {}
    if not _prefix_match(reason, getattr(settings, "dip_recovery_waiver_reasons_csv", "")):
        return False, {}
    side_u = _side_u(side)
    if side_u not in _sides(settings):
        return False, {}
    ts = _ts(now)
    ok, meta = _evaluate(
        symbol, side_u, strike, reason=reason, premium=premium, settings=settings, ts=ts,
    )
    if ok and record:
        _grant(meta, ts, "waived")
    return ok, meta


def _owns_enabled(settings: Any) -> bool:
    return _enabled(settings) and bool(getattr(settings, "dip_recovery_owns_rise_enabled", True))


def dip_recovery_owns_rise(
    symbol: Any,
    side: Any,
    strike: Any,
    *,
    reason: str,
    premium: Any = None,
    settings: Any = None,
    now: Optional[float] = None,
    record: bool = True,
) -> tuple[bool, dict[str, Any]]:
    """One rule decides the rise after a dip (owner, Dec 26: "any one thing should run").

    While this contract sits in its dip-recovery band (fade-cancelled, now 8–25 % off the
    post-cancel low), the older checks whose own thresholds read that very rise as a chase
    or as still fading (``dip_recovery_owns_rise_reasons_csv``) step aside: the 7 %/₹20
    near-base cap, the 8 % promoted-pad cap, post-peak chase, the 5-min fade still printing
    the dip, and the second lift-confirm wait. Same band, hours and 1-a-day cap as the elite
    chase waiver; stops, sizing, index-direction and every other check are unchanged.
    """
    settings = _settings(settings)
    if not _owns_enabled(settings):
        return False, {}
    if not _prefix_match(reason, getattr(settings, "dip_recovery_owns_rise_reasons_csv", "")):
        return False, {}
    side_u = _side_u(side)
    if side_u not in _sides(settings):
        return False, {}
    ts = _ts(now)
    ok, meta = _evaluate(
        symbol, side_u, strike, reason=reason, premium=premium, settings=settings, ts=ts,
    )
    if ok:
        meta = {**meta, "mode": "dip_recovery_owns_rise"}
        if record:
            _grant(meta, ts, "ownedRise")
    return ok, meta


def dip_recovery_owns_rise_for(obj: Any, reason: str) -> tuple[bool, dict[str, Any]]:
    """Same as :func:`dip_recovery_owns_rise` for a candidate or explosion event; never raises."""
    if obj is None:
        return False, {}
    try:
        return dip_recovery_owns_rise(
            getattr(obj, "symbol", ""),
            getattr(obj, "side", None),
            getattr(obj, "strike", 0),
            reason=reason,
            premium=getattr(obj, "premium", None),
        )
    except Exception:  # pragma: no cover - a waiver must never break an entry check
        return False, {}


def recent_grant(
    symbol: Any, strike: Any, side: Any, *, now: Optional[float] = None,
    within_seconds: float = 300.0,
) -> Optional[dict[str, Any]]:
    """The waiver meta if it let this contract through within the last few minutes."""
    ts = _ts(now)
    g = _grants.get(_key(symbol, strike, side))
    if not g or ts - float(g.get("grantTs") or 0) > within_seconds:
        return None
    return {k: v for k, v in g.items() if k != "grantTs"}


def record_dip_recovery_entry(symbol: Any, strike: Any, side: Any, at: Any = None) -> None:
    """Count a trade opened through this waiver toward the daily cap; stop watching that dip."""
    if isinstance(at, datetime):
        ts = at.timestamp()
    elif isinstance(at, (int, float)):
        ts = float(at)
    else:
        ts = _ts(None)
    _roll_day(ts)
    k = _key(symbol, strike, side)
    _entries.append((ts, k))
    _dips.pop(k, None)
    _grants.pop(k, None)


def dip_recovery_waiver_summary(settings: Any = None, now: Optional[float] = None) -> dict[str, Any]:
    settings = _settings(settings)
    ts = _ts(now)
    _roll_day(ts)
    return {
        "enabled": _enabled(settings),
        "sides": sorted(_sides(settings)),
        "windowMinutes": _f(settings, "dip_recovery_waiver_window_minutes", 40.0),
        "liftBandPct": [
            _f(settings, "dip_recovery_waiver_min_lift_pct", 8.0),
            _f(settings, "dip_recovery_waiver_max_lift_pct", 25.0),
        ],
        "hours": [
            str(getattr(settings, "dip_recovery_waiver_start_hm", "10:00")),
            str(getattr(settings, "dip_recovery_waiver_end_hm", "15:05")),
        ],
        "dipCancelUntil": str(getattr(settings, "dip_recovery_waiver_dip_end_hm", "14:45")),
        "maxEntriesPerDay": int(_f(settings, "dip_recovery_waiver_max_entries_per_day", 1)),
        "reasons": _csv(getattr(settings, "dip_recovery_waiver_reasons_csv", "")),
        "ownsRise": {
            "enabled": _owns_enabled(settings),
            "reasons": _csv(getattr(settings, "dip_recovery_owns_rise_reasons_csv", "")),
            "ownedToday": _counts.get("ownedRise", 0),
        },
        "watching": sorted(_dips),
        "entriesToday": _entries_today(),
        "dipsNotedToday": _counts.get("dipsNoted", 0),
        "waivedToday": _counts.get("waived", 0),
        "last": dict(_last) or None,
    }
