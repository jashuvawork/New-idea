"""Lift-confirm entry — wait for the premium to lift off its low before buying.

Dec 03 SENSEX 83500 PE: every confirmation passed at 11:19 while the premium was still
sliding (₹224 → ₹166 in 6 min); the 31-pt stop hit at 11:24 and the real leg came at
11:32 (₹260). Owner rule: when everything else confirms, do not buy yet — track the
premium's lowest print and buy only once it has lifted ``min_lift_pct`` off that low
(the low keeps moving down while the premium keeps falling). The other confirmations
re-run at the lift.

Evidence (radar tape Nov 02 – Dec 02; same exits on both arms: 18 % stop, +20 % trail
keeping half, 30-min limit, 0.5 % slippage):
  * 1,519 selector picks — per-signal average improves with the lift in both halves;
    12 %: −1.83 % vs −3.58 % (Nov 02–20) and −3.34 % vs −5.56 % (Nov 23–Dec 02).
  * Dec 03 83500 PE — 6 % / 10 % lifts still bought into the slide (₹183 / ₹190 → stop);
    12 % waited for the real low (₹143) and bought ₹162 at 11:28 → ₹436 by 12:09.
  * 46 executed trades alone: 12 % +₹17.8k vs enter-now +₹27.6k (6 % was +₹34.2k), so
    this is a judgement call favouring the larger sample and the owner's objective —
    review after a few sessions. Switch: ``lift_confirm_entry_enabled`` / min_lift_pct.

CE / PE symmetric: a premium lift is the same signal for either side.
"""

from __future__ import annotations

import dataclasses
import time
from typing import Any, Optional

_pending: dict[str, dict[str, Any]] = {}
_day: Optional[str] = None


def _key(candidate: Any) -> str:
    side = getattr(candidate.side, "value", candidate.side)
    return f"{str(candidate.symbol).upper()}:{side}:{float(candidate.strike):g}"


def _today() -> str:
    from datetime import datetime
    from zoneinfo import ZoneInfo

    return datetime.now(ZoneInfo("Asia/Kolkata")).strftime("%Y-%m-%d")


def _roll_day() -> None:
    global _day
    d = _today()
    if d != _day:
        _day = d
        _pending.clear()


def reset_lift_confirm() -> None:
    _pending.clear()


def _params(settings: Any) -> tuple[bool, float, float, float]:
    return (
        bool(getattr(settings, "lift_confirm_entry_enabled", False)),
        float(getattr(settings, "lift_confirm_entry_min_lift_pct", 12.0) or 12.0),
        float(getattr(settings, "lift_confirm_entry_max_wait_seconds", 1800.0) or 1800.0),
        float(getattr(settings, "lift_confirm_entry_retry_min_interval_seconds", 20.0) or 0.0),
    )


def _expire(max_wait: float, now: float) -> None:
    for k in [k for k, p in _pending.items() if now - p["armedTs"] > max_wait]:
        del _pending[k]


def lift_confirm_blocked(
    candidate: Any,
    *,
    settings: Any,
    now: Optional[float] = None,
) -> tuple[bool, str, dict[str, Any]]:
    """Called once every other confirmation has passed, right before the order.

    First pass arms the key (low = current premium) and blocks. Later passes update the
    low and allow the order only once premium ≥ low × (1 + min_lift_pct / 100).
    """
    enabled, min_lift, max_wait, _ = _params(settings)
    if not enabled or str(getattr(candidate, "mode", "") or "") != "explosion":
        return False, "ok", {}
    _roll_day()
    t = time.time() if now is None else now
    _expire(max_wait, t)
    prem = float(getattr(candidate, "premium", 0) or 0)
    if prem <= 0:
        return False, "ok", {}
    k = _key(candidate)
    p = _pending.get(k)
    if p is None:
        _pending[k] = {
            "key": k, "candidate": candidate, "armedTs": t, "armedPremium": prem,
            "low": prem, "lastPremium": prem, "lastRetryTs": 0.0,
        }
        return True, "lift_confirm_armed", {
            "liftConfirm": "armed", "armedPremium": round(prem, 2),
            "needPremium": round(prem * (1 + min_lift / 100), 2), "minLiftPct": min_lift,
        }
    p["candidate"] = candidate
    p["low"] = min(p["low"], prem)
    p["lastPremium"] = prem
    need = p["low"] * (1 + min_lift / 100)
    meta = {
        "armedPremium": round(p["armedPremium"], 2), "low": round(p["low"], 2),
        "needPremium": round(need, 2), "premium": round(prem, 2),
        "liftPct": round((prem / p["low"] - 1) * 100, 2) if p["low"] > 0 else 0.0,
        "waitedSeconds": round(t - p["armedTs"], 1), "minLiftPct": min_lift,
    }
    if prem >= need - 1e-9:
        del _pending[k]
        return False, "lift_confirm_ok", {"liftConfirm": "lifted", **meta}
    return True, "lift_confirm_waiting", {"liftConfirm": "waiting", **meta}


def observe_lift_confirm(snapshots: dict[str, Any], *, settings: Any, now: Optional[float] = None) -> None:
    """Every cycle: move each armed key's low down with the live premium (no orders)."""
    enabled, _, max_wait, _ = _params(settings)
    if not enabled or not _pending:
        return
    _roll_day()
    t = time.time() if now is None else now
    _expire(max_wait, t)
    from app.engines.snapshot_fast import resolve_trade_premium

    for p in _pending.values():
        c = p["candidate"]
        snap = (snapshots or {}).get(str(c.symbol).upper())
        if snap is None:
            continue
        try:
            prem = resolve_trade_premium(snap, float(c.strike), c.side)
        except Exception:
            prem = None
        if prem and prem > 0:
            p["low"] = min(p["low"], float(prem))
            p["lastPremium"] = float(prem)
            p["lastSnap"] = snap


def due_lift_candidates(*, settings: Any, now: Optional[float] = None) -> list[Any]:
    """Armed candidates whose live premium has lifted enough — re-run through the full
    entry path (all confirmations again) with a fresh snapshot and premium."""
    enabled, min_lift, max_wait, retry_gap = _params(settings)
    if not enabled or not _pending:
        return []
    t = time.time() if now is None else now
    _expire(max_wait, t)
    out = []
    for p in sorted(_pending.values(), key=lambda x: x["armedTs"]):
        if p["lastPremium"] < p["low"] * (1 + min_lift / 100) - 1e-9:
            continue
        if t - p["lastRetryTs"] < retry_gap:
            continue
        p["lastRetryTs"] = t
        c = p["candidate"]
        fresh = {"premium": p["lastPremium"]}
        if p.get("lastSnap") is not None:
            fresh["snap"] = p["lastSnap"]
        try:
            out.append(dataclasses.replace(c, **fresh))
        except TypeError:
            for name, value in fresh.items():
                setattr(c, name, value)
            out.append(c)
    return out


def lift_confirm_summary() -> list[dict[str, Any]]:
    return [
        {k: (round(v, 2) if isinstance(v, float) else v) for k, v in p.items()
         if k in ("key", "armedPremium", "low", "lastPremium", "armedTs")}
        for p in _pending.values()
    ]
