"""Strong-index lane — SHADOW ONLY (no orders, no trader state).

24-session study (Nov 02 – Dec 07 radar tape): no reading of the option's own lift
(speed, distance from base, radar moment type) told the lifts that run from the ones
that reverse — a learned detector scored worse than a coin flip out of sample on CALL.
What did matter for CALL was the INDEX: near its day high, up on the day, after 11:30.
Taking radar CALL moments only in that context (one position, all blocks waived):
35 trades, +₹49.9k, PF 3.14, still +₹16k without the 2 best days — but ≈ flat from
Nov 23 on. The PUT mirror (near day low, down on the day) lost (−₹26k). Not enough to
change live gates (AGENTS.md bar), so this lane only RECORDS what the rule would do,
CE and PE mirrored, to build forward evidence.

Rule, per index (NIFTY, SENSEX), entries ``entry_from_hm`` – ``entry_until_hm``:
  CALL: index in the top ``range_edge`` of its session range AND ≥ +``min_day_move_pct``
        from the session's first spot.
  PUT : mirror — bottom ``range_edge`` of the range AND ≤ −``min_day_move_pct``.
  Contract: ATM-to-1-ITM on that side, premium in band, option 5-min move < ``max_mom5_pct``
  (not buying a spike).
Each entry is followed with two exit plans on the same fill:
  quick  — +20 % target, −10 % stop, 30-min limit;
  letrun — −10 % stop until +20 %, then exit below entry + ⅓ of the best gain, 90-min limit;
both flat at 15:15, slippage each way. One open shadow position per (index, side), at most
``max_entries_per_side`` per day, no repeat contract, and a per-side ₹ daily stop on the
letrun result. Pure module: the live hook and the offline replay run the same code.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Iterable, Mapping, Optional
from zoneinfo import ZoneInfo

from app.engines.capital_allocator import lot_size_on

IST = ZoneInfo("Asia/Kolkata")
STRIKE_STEP = {"NIFTY": 50.0, "SENSEX": 100.0, "BANKNIFTY": 100.0}
LOT_SIZE = {"NIFTY": 65, "SENSEX": 20, "BANKNIFTY": 30}
LANE = "strong_index"


@dataclass(frozen=True)
class StrongIndexParams:
    open_hm: str = "09:15"
    entry_from_hm: str = "11:30"
    entry_until_hm: str = "15:05"
    flat_hm: str = "15:15"
    range_edge: float = 0.2  # CALL: top 20 % of the session range; PUT: bottom 20 %
    min_day_move_pct: float = 0.2
    min_range_pct: float = 0.15  # ignore a range too narrow to have a "top"
    max_mom5_pct: float = 10.0
    itm_min_steps: float = -0.6
    itm_max_steps: float = 1.4
    itm_target_steps: float = 0.4
    premium_min: float = 30.0
    premium_max: float = 900.0
    quick_target_pct: float = 20.0
    stop_pct: float = 10.0
    quick_hold_seconds: float = 1800.0
    letrun_arm_pct: float = 20.0
    letrun_keep_frac: float = 1.0 / 3.0
    letrun_hold_seconds: float = 5400.0
    slippage_frac: float = 0.0075
    budget_inr: float = 16200.0
    charges_inr: float = 100.0
    daily_stop_inr: float = 6300.0
    max_entries_per_side: int = 4
    cooldown_seconds: float = 60.0
    # Live premium caps: signals above them are still recorded, tagged withinLiveCap=False.
    live_cap_nifty: float = 350.0
    live_cap_sensex: float = 650.0


def params_from_settings(settings: Any) -> StrongIndexParams:
    base = StrongIndexParams()
    kw: dict[str, Any] = {}
    for field in base.__dataclass_fields__:
        attr = f"strong_index_shadow_{field}"
        if hasattr(settings, attr):
            kw[field] = type(getattr(base, field))(getattr(settings, attr))
    if hasattr(settings, "max_option_premium_inr"):
        kw["live_cap_nifty"] = float(getattr(settings, "max_option_premium_inr") or base.live_cap_nifty)
    if hasattr(settings, "sensex_max_option_premium_inr"):
        kw["live_cap_sensex"] = float(getattr(settings, "sensex_max_option_premium_inr") or base.live_cap_sensex)
    return StrongIndexParams(**kw)


def _num(v: Any) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def side_context(side: str, *, pos: float, day_move_pct: float, range_pct: float, p: StrongIndexParams) -> bool:
    """CALL: index near its session high and up on the day. PUT: the mirror."""
    if range_pct < p.min_range_pct:
        return False
    if side == "CALL":
        return pos >= 1.0 - p.range_edge and day_move_pct >= p.min_day_move_pct
    return pos <= p.range_edge and day_move_pct <= -p.min_day_move_pct


class StrongIndexShadow:
    """Feed tape batches in time order; returns SHADOW_SIGNAL / SHADOW_EXIT events."""

    def __init__(self, params: Optional[StrongIndexParams] = None) -> None:
        self.p = params or StrongIndexParams()
        self._day: Optional[str] = None
        self._reset()

    def _reset(self) -> None:
        self._open: dict[str, float] = {}
        self._hi: dict[str, float] = {}
        self._lo: dict[str, float] = {}
        self._hist: dict[str, deque] = {}
        self._pos: dict[tuple[str, str], dict[str, Any]] = {}
        self._side_state: dict[tuple[str, str], dict[str, Any]] = {}

    # --------------------------------------------------------------- helpers
    def _mom5(self, key: str, t: float, prem: float) -> Optional[float]:
        h = self._hist.get(key)
        if not h:
            return None
        ref = None
        for ts, px in h:
            if ts >= t - 300:
                ref = px
                break
        if ref is None or ref <= 0 or h[0][0] > t - 240:
            return None  # need ~5 min of history
        return (prem / ref - 1.0) * 100.0

    def _remember(self, key: str, t: float, prem: float) -> None:
        h = self._hist.setdefault(key, deque())
        h.append((t, prem))
        while h and h[0][0] < t - 420:
            h.popleft()

    def _pick(self, sym: str, side: str, spot: float, rows: list[Mapping[str, Any]], skip: set):
        p = self.p
        step = STRIKE_STEP.get(sym, 50.0)
        best = None
        for c in rows:
            if str(c.get("symbol") or "").upper() != sym or str(c.get("side") or "").upper() != side:
                continue
            if str(c.get("key") or "") in skip:
                continue  # each contract at most once per day
            prem, strike = _num(c.get("premium")), _num(c.get("strike"))
            if not (p.premium_min <= prem <= p.premium_max) or strike <= 0:
                continue
            itm = ((spot - strike) if side == "CALL" else (strike - spot)) / step
            if not (p.itm_min_steps <= itm <= p.itm_max_steps):
                continue
            score = abs(itm - p.itm_target_steps)
            if best is None or score < best[0]:
                best = (score, c, itm)
        return best

    # --------------------------------------------------------------- main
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
        if hm < p.open_hm:
            return events

        spots: dict[str, list[float]] = {}
        for c in rows:
            sym = str(c.get("symbol") or "").upper()
            s = _num(c.get("spot"))
            if sym and s > 0:
                spots.setdefault(sym, []).append(s)
        index: dict[str, float] = {}
        for sym, vals in spots.items():
            vals.sort()
            spot = vals[len(vals) // 2]  # median: one stale row must not move the index
            index[sym] = spot
            self._open.setdefault(sym, spot)
            self._hi[sym] = max(self._hi.get(sym, spot), spot)
            self._lo[sym] = min(self._lo.get(sym, spot), spot)

        prices: dict[str, float] = {}
        for c in rows:
            key = str(c.get("key") or "")
            if key:
                prices[key] = _num(c.get("premium"))

        events.extend(self._manage_exits(current, t, hm, prices))

        if p.entry_from_hm <= hm <= p.entry_until_hm:
            for sym, spot in index.items():
                o, hi, lo = self._open[sym], self._hi[sym], self._lo[sym]
                range_pct = (hi - lo) / o * 100.0 if o > 0 else 0.0
                pos = (spot - lo) / (hi - lo) if hi > lo else 0.5
                day_move = (spot / o - 1.0) * 100.0 if o > 0 else 0.0
                for side in ("CALL", "PUT"):
                    ev = self._maybe_enter(current, t, sym, side, spot, rows, pos, day_move, range_pct)
                    if ev:
                        events.append(ev)

        for key, prem in prices.items():
            self._remember(key, t, prem)
        return events

    def _maybe_enter(self, current, t, sym, side, spot, rows, pos, day_move, range_pct):
        p = self.p
        slot = (sym, side)
        if slot in self._pos:
            return None
        st = self._side_state.setdefault(slot, {"n": 0, "pnl": 0.0, "free": 0.0, "keys": set()})
        if st["n"] >= p.max_entries_per_side or st["pnl"] <= -p.daily_stop_inr or t < st["free"]:
            return None
        if not side_context(side, pos=pos, day_move_pct=day_move, range_pct=range_pct, p=p):
            return None
        best = self._pick(sym, side, spot, rows, st["keys"])
        if best is None:
            return None
        _, c, itm = best
        key = str(c.get("key") or f"{sym}:{side}:{int(_num(c.get('strike')))}")
        prem = _num(c.get("premium"))
        mom5 = self._mom5(key, t, prem)
        if mom5 is None or mom5 >= p.max_mom5_pct:
            return None
        entry = prem * (1 + p.slippage_frac)
        lots = int(p.budget_inr // (entry * lot_size_on(sym, LOT_SIZE.get(sym, 65))))
        cap = p.live_cap_sensex if sym == "SENSEX" else p.live_cap_nifty
        st["n"] += 1
        st["keys"].add(key)
        self._pos[slot] = {
            "key": key, "symbol": sym, "side": side, "entryAt": current.isoformat(), "entryTs": t,
            "entryPremium": entry, "lots": lots, "peak": entry, "withinLiveCap": prem <= cap,
            "open": {"quick", "letrun"},
        }
        return {
            "event": "SHADOW_SIGNAL", "lane": LANE, "key": key, "symbol": sym, "side": side,
            "strike": _num(c.get("strike")), "itmSteps": round(itm, 2), "at": current.isoformat(),
            "entryPremium": round(entry, 2), "lots": lots, "withinLiveCap": prem <= cap,
            "spot": round(spot, 2), "indexPos": round(pos, 3), "indexDayMovePct": round(day_move, 3),
            "indexRangePct": round(range_pct, 3), "optionMom5Pct": round(mom5, 2),
        }

    def _close(self, pos, variant, current, px_raw, reason):
        p = self.p
        e = pos["entryPremium"]
        px = px_raw * (1 - p.slippage_frac)
        qty = pos["lots"] * lot_size_on(pos["symbol"], LOT_SIZE.get(pos["symbol"], 65))
        pnl = (px - e) * qty - p.charges_inr if qty > 0 else 0.0
        pos["open"].discard(variant)
        return {
            "event": "SHADOW_EXIT", "lane": LANE, "exitPlan": variant, "key": pos["key"],
            "symbol": pos["symbol"], "side": pos["side"], "entryAt": pos["entryAt"],
            "exitAt": current.isoformat(), "entryPremium": round(e, 2), "exitPremium": round(px, 2),
            "peakPremium": round(pos["peak"], 2), "returnPct": round((px / e - 1) * 100, 2),
            "pnlInr": round(pnl), "lots": pos["lots"], "reason": reason,
            "withinLiveCap": pos.get("withinLiveCap", True),
        }

    def _manage_exits(self, current, t, hm, prices):
        p = self.p
        out: list[dict[str, Any]] = []
        for slot, pos in list(self._pos.items()):
            prem = prices.get(pos["key"])
            if prem is None:
                continue
            if t <= pos["entryTs"]:
                continue
            e = pos["entryPremium"]
            pos["peak"] = max(pos["peak"], prem)
            held = t - pos["entryTs"]
            flat = hm >= p.flat_hm
            if "quick" in pos["open"]:
                reason = None
                if prem >= e * (1 + p.quick_target_pct / 100):
                    reason, px = "target", e * (1 + p.quick_target_pct / 100) / (1 - p.slippage_frac)
                elif prem <= e * (1 - p.stop_pct / 100):
                    reason, px = "stop", prem
                elif held >= p.quick_hold_seconds:
                    reason, px = "time_limit", prem
                elif flat:
                    reason, px = "session_flat", prem
                if reason:
                    out.append(self._close(pos, "quick", current, px, reason))
            if "letrun" in pos["open"]:
                reason = None
                armed = pos["peak"] >= e * (1 + p.letrun_arm_pct / 100)
                if not armed and prem <= e * (1 - p.stop_pct / 100):
                    reason = "stop"
                elif armed and prem <= e + (pos["peak"] - e) * p.letrun_keep_frac:
                    reason = "trail"
                elif held >= p.letrun_hold_seconds:
                    reason = "time_limit"
                elif flat:
                    reason = "session_flat"
                if reason:
                    ev = self._close(pos, "letrun", current, prem, reason)
                    out.append(ev)
                    st = self._side_state.setdefault(slot, {"n": 0, "pnl": 0.0, "free": 0.0, "keys": set()})
                    st["pnl"] += ev["pnlInr"]
                    st["free"] = t + p.cooldown_seconds
            if not pos["open"]:
                del self._pos[slot]
        return out


def summarize(events: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    """Per side and exit plan: trades, wins, ₹ net (within live premium caps)."""
    ev = list(events)
    out: dict[str, Any] = {"signals": sum(1 for e in ev if e.get("event") == "SHADOW_SIGNAL")}
    for side in ("CALL", "PUT"):
        sd: dict[str, Any] = {"signals": sum(1 for e in ev if e.get("event") == "SHADOW_SIGNAL" and e.get("side") == side)}
        for plan in ("quick", "letrun"):
            ex = [
                e for e in ev
                if e.get("event") == "SHADOW_EXIT" and e.get("side") == side and e.get("exitPlan") == plan
                and e.get("withinLiveCap", True)
            ]
            pnl = [_num(e.get("pnlInr")) for e in ex]
            sd[plan] = {
                "closed": len(ex),
                "wins": sum(1 for v in pnl if v > 0),
                "netInr": round(sum(pnl)),
                "avgReturnPct": round(sum(_num(e.get("returnPct")) for e in ex) / len(ex), 2) if ex else 0.0,
            }
        out[side] = sd
    return out


# ----------------------------------------------------------------- live wiring
_live: Optional[StrongIndexShadow] = None


def observe_tape_batch(now: datetime, contracts: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Called after each archived premium-tape batch. Shadow only; never trades."""
    global _live
    from app.config import get_settings

    settings = get_settings()
    if not bool(getattr(settings, "strong_index_shadow_enabled", False)):
        return []
    if _live is None:
        _live = StrongIndexShadow(params_from_settings(settings))
    return _live.observe(now, contracts)
