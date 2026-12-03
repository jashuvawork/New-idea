"""Opening-drive lane — SHADOW ONLY (no orders).

Live entries start at 10:00 and the open book is frozen (AGENTS.md). Of the open rules
tested on Nov 02 – Dec 02 radar tape, only one stayed positive in both halves: a strong
opening drive confirmed at 09:25 (index ≥ 0.25 % from the open → buy ATM/1-ITM in that
direction). But it was only 15 trades, and on 5 years of index data the follow-through
after such drives has weakened (2024–25: 3–6 continuations vs 13–14 reversals per year).

So this lane only RECORDS what that rule would do each day, next to the real book, to
build forward evidence on the 90-day tape before anyone considers trading the open.

Per index (NIFTY, SENSEX): opening price = first spot at/after 09:15. At the decision
time (default 09:25) — once per day — if |move from open| ≥ threshold, simulate a buy of
the ATM-to-1-ITM option in the drive's direction at that batch's premium; exits: planned
stop (18 % of premium, 9–40 pts), trail at +20 % keeping half, 30-min limit, 15:15 flat,
slippage each way. Pure module: the live hook and the offline replay run the same code.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Iterable, Mapping, Optional
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")
STRIKE_STEP = {"NIFTY": 50.0, "SENSEX": 100.0, "BANKNIFTY": 100.0}


@dataclass(frozen=True)
class OpeningDriveParams:
    open_hm: str = "09:15"
    decision_hm: str = "09:25"
    decision_window_minutes: float = 5.0  # first batch in [decision, decision + window]
    min_drive_pct: float = 0.25
    itm_min_steps: float = -0.6
    itm_max_steps: float = 1.4
    itm_target_steps: float = 0.4  # prefer slightly ITM
    premium_min: float = 30.0
    premium_max: float = 900.0
    stop_frac: float = 0.18
    stop_floor_points: float = 9.0
    stop_cap_points: float = 40.0
    trail_arm_pct: float = 20.0
    trail_keep: float = 0.5
    max_hold_seconds: float = 1800.0
    flat_hm: str = "15:15"
    slippage_frac: float = 0.005
    # Live premium caps (settings max_option_premium_inr / sensex_max_option_premium_inr):
    # signals are still recorded above them, tagged withinLiveCap=False.
    live_cap_nifty: float = 350.0
    live_cap_sensex: float = 650.0


def params_from_settings(settings: Any) -> OpeningDriveParams:
    base = OpeningDriveParams()
    kw = {}
    for field in base.__dataclass_fields__:
        attr = f"opening_drive_shadow_{field}"
        if hasattr(settings, attr):
            kw[field] = type(getattr(base, field))(getattr(settings, attr))
    if hasattr(settings, "max_option_premium_inr"):
        kw["live_cap_nifty"] = float(getattr(settings, "max_option_premium_inr") or base.live_cap_nifty)
    if hasattr(settings, "sensex_max_option_premium_inr"):
        kw["live_cap_sensex"] = float(getattr(settings, "sensex_max_option_premium_inr") or base.live_cap_sensex)
    return OpeningDriveParams(**kw)


def _num(v: Any) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def _plus_minutes(hm: str, minutes: float) -> str:
    h, m = (int(x) for x in hm.split(":"))
    total = h * 60 + m + int(minutes)
    return f"{total // 60:02d}:{total % 60:02d}"


class OpeningDriveShadow:
    """Feed tape batches in time order; returns SHADOW_SIGNAL / SHADOW_SKIP / SHADOW_EXIT."""

    def __init__(self, params: Optional[OpeningDriveParams] = None) -> None:
        self.p = params or OpeningDriveParams()
        self._day: Optional[str] = None
        self._reset()

    def _reset(self) -> None:
        self._open: dict[str, float] = {}
        self._decided: set[str] = set()
        self._pos: dict[str, dict[str, Any]] = {}

    def _pick(self, sym: str, side: str, spot: float, contracts: list[Mapping[str, Any]]) -> Optional[Mapping[str, Any]]:
        p = self.p
        step = STRIKE_STEP.get(sym, 50.0)
        best = None
        for c in contracts:
            if str(c.get("symbol") or "").upper() != sym or str(c.get("side") or "").upper() != side:
                continue
            prem, strike = _num(c.get("premium")), _num(c.get("strike"))
            if not (p.premium_min <= prem <= p.premium_max) or strike <= 0:
                continue
            itm = ((spot - strike) if side == "CALL" else (strike - spot)) / step
            if not (p.itm_min_steps <= itm <= p.itm_max_steps):
                continue
            score = abs(itm - p.itm_target_steps)
            if best is None or score < best[0]:
                best = (score, c, itm)
        if best is None:
            return None
        return {**best[1], "_itm": round(best[2], 2)}

    def observe(self, now: datetime, contracts: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
        p = self.p
        current = now.astimezone(IST) if now.tzinfo else now.replace(tzinfo=IST)
        day = current.strftime("%Y-%m-%d")
        if day != self._day:
            self._day = day
            self._reset()
        hm = current.strftime("%H:%M")
        t = current.timestamp()
        rows = [c for c in contracts if _num(c.get("premium")) > 0]
        events: list[dict[str, Any]] = []

        spots: dict[str, float] = {}
        for c in rows:
            sym = str(c.get("symbol") or "").upper()
            s = _num(c.get("spot"))
            if sym and s > 0 and sym not in spots:
                spots[sym] = s
        for sym, s in spots.items():
            if sym not in self._open and hm >= p.open_hm:
                self._open[sym] = s

        # one decision per index per day
        end_hm = _plus_minutes(p.decision_hm, p.decision_window_minutes)
        if p.decision_hm <= hm <= end_hm:
            for sym, spot in spots.items():
                if sym in self._decided or sym not in self._open:
                    continue
                self._decided.add(sym)
                o = self._open[sym]
                move = (spot / o - 1.0) * 100.0
                base = {"lane": "opening_drive", "symbol": sym, "openSpot": round(o, 2),
                        "spot": round(spot, 2), "drivePct": round(move, 3), "at": current.isoformat()}
                if abs(move) < p.min_drive_pct:
                    events.append({"event": "SHADOW_SKIP", "reason": "drive_below_threshold", **base})
                    continue
                side = "CALL" if move > 0 else "PUT"
                c = self._pick(sym, side, spot, rows)
                if c is None:
                    events.append({"event": "SHADOW_SKIP", "reason": "no_atm_itm_contract", "side": side, **base})
                    continue
                entry = _num(c.get("premium")) * (1 + p.slippage_frac)
                stop = max(p.stop_floor_points, min(p.stop_cap_points, p.stop_frac * entry))
                key = str(c.get("key") or f"{sym}:{side}:{int(_num(c.get('strike')))}")
                self._pos[key] = {"key": key, "symbol": sym, "side": side, "strike": _num(c.get("strike")),
                                  "entryAt": current.isoformat(), "entryTs": t, "entryPremium": round(entry, 2),
                                  "stopPoints": round(stop, 2), "peak": entry}
                cap = p.live_cap_sensex if sym == "SENSEX" else p.live_cap_nifty
                self._pos[key]["withinLiveCap"] = _num(c.get("premium")) <= cap
                events.append({"event": "SHADOW_SIGNAL", "key": key, "side": side, "strike": _num(c.get("strike")),
                               "itmSteps": c.get("_itm"), "entryPremium": round(entry, 2),
                               "stopPoints": round(stop, 2), "withinLiveCap": _num(c.get("premium")) <= cap,
                               **base})

        # simulated exits (price lookup only while a shadow position is open)
        if not self._pos:
            return events
        prices = {str(c.get("key") or ""): _num(c.get("premium")) for c in rows}
        for key, pos in list(self._pos.items()):
            prem = prices.get(key)
            if prem is None:
                continue
            e = pos["entryPremium"]
            pos["peak"] = max(pos["peak"], prem)
            reason = None
            if pos["peak"] >= e * (1 + p.trail_arm_pct / 100) and prem <= e * (1 + p.trail_keep * (pos["peak"] / e - 1)):
                reason = "trail"
            elif t - pos["entryTs"] >= 10 and prem <= e - pos["stopPoints"]:
                reason = "planned_stop"
            elif t - pos["entryTs"] >= p.max_hold_seconds:
                reason = "time_limit"
            elif hm >= p.flat_hm:
                reason = "session_flat"
            if reason is None:
                continue
            px = prem * (1 - p.slippage_frac)
            del self._pos[key]
            events.append({"event": "SHADOW_EXIT", "lane": "opening_drive", "key": key, "symbol": pos["symbol"],
                           "side": pos["side"], "entryAt": pos["entryAt"], "exitAt": current.isoformat(),
                           "entryPremium": e, "exitPremium": round(px, 2), "peakPremium": round(pos["peak"], 2),
                           "returnPct": round((px / e - 1) * 100, 2), "reason": reason,
                           "withinLiveCap": pos.get("withinLiveCap", True)})
        return events


def summarize(events: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    ev = list(events)
    exits = [e for e in ev if e.get("event") == "SHADOW_EXIT"]
    rets = [_num(e.get("returnPct")) for e in exits]
    in_cap = [_num(e.get("returnPct")) for e in exits if e.get("withinLiveCap", True)]
    return {
        "withinLiveCap": {
            "closed": len(in_cap),
            "wins": sum(1 for r in in_cap if r > 0),
            "avgReturnPct": round(sum(in_cap) / len(in_cap), 2) if in_cap else 0.0,
        },
        "signals": sum(1 for e in ev if e.get("event") == "SHADOW_SIGNAL"),
        "skips": sum(1 for e in ev if e.get("event") == "SHADOW_SKIP"),
        "closed": len(exits),
        "wins": sum(1 for r in rets if r > 0),
        "avgReturnPct": round(sum(rets) / len(rets), 2) if rets else 0.0,
        "sumReturnPct": round(sum(rets), 2),
        "exitReasons": {r: sum(1 for e in exits if e.get("reason") == r) for r in sorted({str(e.get("reason")) for e in exits})},
    }


# ----------------------------------------------------------------- live wiring
_live: Optional[OpeningDriveShadow] = None


def observe_tape_batch(now: datetime, contracts: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Called after each archived premium-tape batch. Shadow only; never trades."""
    global _live
    from app.config import get_settings

    settings = get_settings()
    if not bool(getattr(settings, "opening_drive_shadow_enabled", False)):
        return []
    if _live is None:
        _live = OpeningDriveShadow(params_from_settings(settings))
    return _live.observe(now, contracts)
