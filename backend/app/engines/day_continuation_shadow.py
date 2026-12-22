"""Day-continuation lane — SHADOW ONLY (no orders, no trader state).

Opening-strategy research (Nov 02 – Dec 21 premium tape, one lot, costs included) found
that the time that reads the DAY's direction best is not the time to buy it:

* 09:45 — index ≥ 0.25 % from its open called the 15:15 direction on 16/21 days, yet
  buying straight away (30-min hold) lost money: pullbacks stop it out.
* 12:00 — buying a fresh ATM option only when the noon move AGREES with the 09:45
  direction was the best continuation slot found (15 trades, 9 wins); noon moves that
  did NOT agree with the morning lost (6 trades, 1 win).
* 13:30 — positive overall but fragile (negative after Nov 15 and after removing feed-gap
  sessions), so it is logged here only as a research checkpoint.

That evidence comes from one study that compared many timings (selection bias), so this
lane only RECORDS forward evidence next to the real book before anyone considers trading it:

0. Opening profiles (corrected opening study): 09:18 early momentum (≥ 0.20 %) and the
   09:25 drive at 0.20 / 0.25 / 0.30 %, all with a 15-min hold variant — the study found
   15 min kept the opening gain that 30/60 min gave back. Each index needs its own open
   reference within 45 s of the session's first batch (``OPEN_REF_MISSING`` otherwise).
1. ``DAY_BIAS`` at 09:45 (per index): direction memory + 09:15–09:45 opening range.
2. At each later profile (default 12:00 and 13:30) the strongest index whose move from the
   open is ≥ threshold is followed on the tape with an ATM / slightly-ITM option:
   ``biasAgrees=True`` rows are the candidate strategy, ``biasAgrees=False`` rows are the
   control group (the losing "morning confirmation absent" case), so both stay measured.
3. Each entry is exited per hold variant (15 / 30 / 60 min), independently, same planned
   stop (18 % of premium, 9–40 pts, capped by the ₹ risk budget) and trail (+20 % arms,
   keeps half the peak gain), flat 15:15, slippage each way, real Indian F&O charges.

CALL and PUT are mirrored throughout. Pure module: the live hook and the offline replay
(scripts/day_continuation_shadow_replay.py) run the same code.
"""

from __future__ import annotations

from dataclasses import dataclass, fields
from datetime import datetime
from typing import Any, Iterable, Mapping, Optional
from zoneinfo import ZoneInfo

from app.engines.opening_drive_shadow import STRIKE_STEP

IST = ZoneInfo("Asia/Kolkata")
LOT_SIZE = {"NIFTY": 65, "SENSEX": 20, "BANKNIFTY": 30}
LANE = "day_continuation"


@dataclass(frozen=True)
class DayContinuationParams:
    open_hm: str = "09:15"
    bias_hm: str = "09:45"
    bias_min_pct: float = 0.25
    # "HH:MM@min_move_pct" list; each profile is decided once per day and simulated on its
    # own (research, not a position limit). Before bias_hm a profile is an OPENING entry
    # (09:18 early momentum, 09:25 drive at three thresholds); after it, entries are split
    # into biasAgrees (candidate) vs control.
    profiles: str = "09:18@0.20,09:25@0.20,09:25@0.25,09:25@0.30,12:00@0.25,13:30@0.25"
    decision_window_minutes: float = 5.0  # first tape batch in [hm, hm + window]
    # An index's open reference must arrive within this many seconds of the session's first
    # batch, else that index is excluded for the day (never a late, wrong "open").
    open_ref_max_seconds: float = 45.0
    itm_min_steps: float = -0.6
    itm_max_steps: float = 1.4
    itm_target_steps: float = 0.4
    premium_min: float = 30.0
    premium_max: float = 900.0
    budget_inr: float = 16200.0  # one-lot premium cap (₹18k capital × 0.9)
    risk_budget_inr: float = 1440.0
    stop_frac: float = 0.18
    stop_floor_points: float = 9.0
    stop_cap_points: float = 40.0
    trail_arm_pct: float = 20.0
    trail_keep: float = 0.5
    hold_minutes: str = "15,30,60"  # independent exit variants per entry
    flat_hm: str = "15:15"
    slippage_frac: float = 0.005
    feed_gap_seconds: float = 120.0


def params_from_settings(settings: Any) -> DayContinuationParams:
    base = DayContinuationParams()
    kw: dict[str, Any] = {}
    for f in fields(base):
        attr = f"day_continuation_shadow_{f.name}"
        if hasattr(settings, attr):
            raw = getattr(settings, attr)
            try:
                kw[f.name] = type(getattr(base, f.name))(raw)
            except (TypeError, ValueError):
                continue
    return DayContinuationParams(**kw)


def _num(v: Any) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def parse_profiles(raw: str) -> list[tuple[str, float]]:
    """'09:25@0.25,12:00@0.25' -> [('09:25', 0.25), ('12:00', 0.25)] (bad parts skipped)."""
    out = set()
    for part in str(raw or "").split(","):
        hm, _, pct = part.strip().partition("@")
        if len(hm) != 5 or hm[2] != ":":
            continue
        try:
            th = float(pct)
        except ValueError:
            continue
        if th > 0:
            out.add((hm, th))
    return sorted(out)


def profile_name(hm: str, threshold: float) -> str:
    return f"{hm}@{threshold:.2f}"


def _plus_minutes(hm: str, minutes: float) -> str:
    h, m = (int(x) for x in hm.split(":"))
    total = h * 60 + m + int(minutes)
    return f"{total // 60:02d}:{total % 60:02d}"


def side_for_move(move_pct: float, threshold: float) -> Optional[str]:
    if move_pct >= threshold:
        return "CALL"
    if move_pct <= -threshold:
        return "PUT"
    return None


def pick_contract(
    sym: str, side: str, spot: float, contracts: Iterable[Mapping[str, Any]], p: DayContinuationParams,
) -> Optional[dict[str, Any]]:
    """ATM-to-slightly-ITM option nearest ``itm_target_steps`` (CALL/PUT mirrored)."""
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


def size_one_lot(sym: str, entry: float, p: DayContinuationParams) -> tuple[int, float, str]:
    """(lot units, stop points, reason); units == 0 means skip. Never widens a stop."""
    lot = LOT_SIZE.get(sym, 65)
    cost = entry * lot
    if cost > p.budget_inr:
        return 0, 0.0, f"unaffordable_one_lot:{cost:.0f}>{p.budget_inr:.0f}"
    stop = max(p.stop_floor_points, min(p.stop_cap_points, p.stop_frac * entry))
    if stop * lot > p.risk_budget_inr:
        tightened = p.risk_budget_inr / lot
        if tightened < p.stop_floor_points:
            return 0, 0.0, f"risk_over_budget:{stop * lot:.0f}>{p.risk_budget_inr:.0f}"
        stop = tightened
    return lot, round(stop, 2), "ok"


def _charges(entry: float, exit_px: float, qty: int) -> float:
    try:
        from app.engines.paper_slippage import compute_charges_inr

        return float(compute_charges_inr(entry, exit_px, 1, qty))
    except Exception:  # charges are best-effort research numbers
        return round(40.0 + 0.0011 * (entry + exit_px) * qty, 2)


class DayContinuationShadow:
    """Feed tape batches in time order; returns DAY_BIAS / CONT_SKIP / CONT_ENTRY / CONT_EXIT."""

    def __init__(self, params: Optional[DayContinuationParams] = None) -> None:
        self.p = params or DayContinuationParams()
        self._profiles = parse_profiles(self.p.profiles)
        self._holds = sorted({int(x) for x in _hm_list_ints(self.p.hold_minutes)}) or [30]
        self._day: Optional[str] = None
        self._reset()

    def _reset(self) -> None:
        self._open: dict[str, float] = {}
        self._range: dict[str, list[float]] = {}  # sym -> [high, low] during 09:15–bias
        self.bias: dict[str, dict[str, Any]] = {}
        self._done: set[str] = set()  # "bias" and profiles already decided
        self._pos: list[dict[str, Any]] = []
        self._last_t: Optional[float] = None
        self._session_t0: Optional[float] = None
        self._missing_ref: set[str] = set()

    # ------------------------------------------------------------------ helpers
    @staticmethod
    def _spots(rows: list[Mapping[str, Any]]) -> dict[str, float]:
        spots: dict[str, float] = {}
        for c in rows:
            sym = str(c.get("symbol") or "").upper()
            s = _num(c.get("spot"))
            if sym and s > 0 and sym not in spots:
                spots[sym] = s
        return spots

    def _move(self, sym: str, spot: float) -> float:
        return (spot / self._open[sym] - 1.0) * 100.0

    def _record_bias(self, now: datetime, spots: dict[str, float]) -> list[dict[str, Any]]:
        events = []
        for sym, spot in sorted(spots.items()):
            if sym not in self._open:
                continue
            move = self._move(sym, spot)
            side = side_for_move(move, self.p.bias_min_pct)
            hi, lo = self._range.get(sym, [spot, spot])
            span = hi - lo
            snap = {
                "symbol": sym,
                "side": side or "NONE",
                "direction": {"CALL": "BULLISH", "PUT": "BEARISH"}.get(side or "", "NEUTRAL"),
                "movePct": round(move, 3),
                "openSpot": round(self._open[sym], 2),
                "spot": round(spot, 2),
                "rangeHigh": round(hi, 2),
                "rangeLow": round(lo, 2),
                "rangeMid": round((hi + lo) / 2, 2),
                "positionInRange": round((spot - lo) / span, 3) if span > 0 else 0.5,
                "at": now.isoformat(),
            }
            self.bias[sym] = snap
            events.append({"event": "DAY_BIAS", "lane": LANE, **snap})
        return events

    def _checkpoint(self, hm: str, threshold: float, now: datetime, t: float, spots: dict[str, float],
                    rows: list[Mapping[str, Any]]) -> list[dict[str, Any]]:
        p = self.p
        opening = hm < p.bias_hm
        prof = profile_name(hm, threshold)
        base = {"lane": LANE, "checkpoint": hm, "profile": prof, "minMovePct": threshold,
                "phase": "opening" if opening else "continuation", "at": now.isoformat()}
        cands = []
        for sym, spot in spots.items():
            if sym not in self._open:
                continue
            move = self._move(sym, spot)
            side = side_for_move(move, threshold)
            if side is None:
                continue
            bias_side = (self.bias.get(sym) or {}).get("side", "NONE")
            cands.append((bias_side == side, abs(move), sym, side, move, bias_side, spot))
        if not cands:
            moves = {s: round(self._move(s, v), 3) for s, v in spots.items() if s in self._open}
            return [{"event": "CONT_SKIP", "reason": "move_below_threshold", "moves": moves, **base}]
        # prefer an index that agrees with its own 09:45 direction, then the stronger move
        # (before 09:45 there is no direction yet: simply the stronger move)
        cands.sort(key=lambda c: (c[0], c[1]), reverse=True)
        agrees, _, sym, side, move, bias_side, spot = cands[0]
        group = "opening" if opening else ("confirmed" if agrees else "control")
        info = {"symbol": sym, "side": side, "movePct": round(move, 3), "biasSide": bias_side,
                "biasAgrees": agrees, "group": group, **base}
        c = pick_contract(sym, side, spot, rows, p)
        if c is None:
            return [{"event": "CONT_SKIP", "reason": "no_atm_itm_contract", **info}]
        entry = _num(c.get("premium")) * (1 + p.slippage_frac)
        qty, stop, why = size_one_lot(sym, entry, p)
        key = str(c.get("key") or f"{sym}:{side}:{int(_num(c.get('strike')))}")
        if qty <= 0:
            return [{"event": "CONT_SKIP", "reason": why, "key": key, "entryPremium": round(entry, 2), **info}]
        for hold in self._holds:
            self._pos.append({
                "key": key, "symbol": sym, "side": side, "checkpoint": hm, "profile": prof, "hold": hold,
                "biasAgrees": agrees, "group": info["group"], "entryAt": now.isoformat(), "entryTs": t,
                "entryPremium": round(entry, 2), "stopPoints": stop, "qty": qty, "peak": entry,
                "feedGap": False,
            })
        return [{"event": "CONT_ENTRY", "key": key, "strike": _num(c.get("strike")), "itmSteps": c.get("_itm"),
                 "entryPremium": round(entry, 2), "stopPoints": stop, "qty": qty, "lots": 1,
                 "spot": round(spot, 2), "holdVariants": self._holds, **info}]

    # ------------------------------------------------------------------ main
    def observe(self, now: datetime, contracts: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
        p = self.p
        current = now.astimezone(IST) if now.tzinfo else now.replace(tzinfo=IST)
        day = current.strftime("%Y-%m-%d")
        if day != self._day:
            self._day = day
            self._reset()
        hm = current.strftime("%H:%M")
        t = current.timestamp()
        gap = self._last_t is not None and (t - self._last_t) > p.feed_gap_seconds
        self._last_t = t
        rows = [c for c in contracts if _num(c.get("premium")) > 0]
        spots = self._spots(rows)
        events: list[dict[str, Any]] = []

        if hm >= p.open_hm and spots and self._session_t0 is None:
            self._session_t0 = t
        for sym, s in spots.items():
            if hm < p.open_hm or sym in self._missing_ref:
                continue
            if sym not in self._open:
                if self._session_t0 is not None and t - self._session_t0 > p.open_ref_max_seconds:
                    self._missing_ref.add(sym)
                    events.append({"event": "OPEN_REF_MISSING", "lane": LANE, "symbol": sym,
                                   "firstSeenAt": current.isoformat(),
                                   "secondsAfterSessionStart": round(t - self._session_t0, 1)})
                    continue
                self._open[sym] = s
                self._range[sym] = [s, s]
            elif hm < p.bias_hm:
                hi, lo = self._range[sym]
                self._range[sym] = [max(hi, s), min(lo, s)]

        if "bias" not in self._done and p.bias_hm <= hm <= _plus_minutes(p.bias_hm, p.decision_window_minutes):
            self._done.add("bias")
            events += self._record_bias(current, spots)

        for cp, th in self._profiles:
            name = profile_name(cp, th)
            if name in self._done or not (cp <= hm <= _plus_minutes(cp, p.decision_window_minutes)):
                continue
            self._done.add(name)
            events += self._checkpoint(cp, th, current, t, spots, rows)

        if self._pos:
            events += self._exits(current, hm, t, rows, gap)
        return events

    def _exits(self, now: datetime, hm: str, t: float, rows: list[Mapping[str, Any]], gap: bool) -> list[dict[str, Any]]:
        p = self.p
        prices = {str(c.get("key") or ""): _num(c.get("premium")) for c in rows}
        events = []
        keep = []
        for pos in self._pos:
            if gap:
                pos["feedGap"] = True
            prem = prices.get(pos["key"])
            if prem is None:
                keep.append(pos)
                continue
            e = pos["entryPremium"]
            pos["peak"] = max(pos["peak"], prem)
            reason = None
            if pos["peak"] >= e * (1 + p.trail_arm_pct / 100) and prem <= e * (1 + p.trail_keep * (pos["peak"] / e - 1)):
                reason = "trail"
            elif t - pos["entryTs"] >= 10 and prem <= e - pos["stopPoints"]:
                reason = "planned_stop"
            elif t - pos["entryTs"] >= pos["hold"] * 60:
                reason = "time_limit"
            elif hm >= p.flat_hm:
                reason = "session_flat"
            if reason is None:
                keep.append(pos)
                continue
            px = prem * (1 - p.slippage_frac)
            gross = (px - e) * pos["qty"]
            charges = _charges(e, px, pos["qty"])
            events.append({
                "event": "CONT_EXIT", "lane": LANE, "key": pos["key"], "symbol": pos["symbol"],
                "side": pos["side"], "checkpoint": pos["checkpoint"], "profile": pos["profile"],
                "hold": pos["hold"],
                "biasAgrees": pos["biasAgrees"], "group": pos["group"],
                "entryAt": pos["entryAt"], "exitAt": now.isoformat(), "reason": reason,
                "entryPremium": e, "exitPremium": round(px, 2), "peakPremium": round(pos["peak"], 2),
                "returnPct": round((px / e - 1) * 100, 2), "qty": pos["qty"],
                "grossInr": round(gross, 2), "chargesInr": round(charges, 2),
                "netInr": round(gross - charges, 2), "feedGap": pos["feedGap"],
            })
        self._pos = keep
        return events


def _hm_list_ints(raw: str) -> list[int]:
    out = []
    for part in str(raw or "").split(","):
        try:
            v = int(float(part.strip()))
        except ValueError:
            continue
        if v > 0:
            out.append(v)
    return out


def summarize(events: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    ev = list(events)
    exits = [e for e in ev if e.get("event") == "CONT_EXIT"]
    groups: dict[str, dict[str, Any]] = {}
    for e in exits:
        name = f"{e.get('profile')}|{e.get('group')}|{e.get('hold')}m"
        g = groups.setdefault(name, {"trades": 0, "wins": 0, "netInr": 0.0, "feedGapTrades": 0})
        g["trades"] += 1
        g["wins"] += 1 if _num(e.get("netInr")) > 0 else 0
        g["netInr"] = round(g["netInr"] + _num(e.get("netInr")), 2)
        g["feedGapTrades"] += 1 if e.get("feedGap") else 0
    bias = [e for e in ev if e.get("event") == "DAY_BIAS"]
    return {
        "bias": {e.get("symbol"): e.get("direction") for e in bias},
        "entries": sum(1 for e in ev if e.get("event") == "CONT_ENTRY"),
        "skips": sum(1 for e in ev if e.get("event") == "CONT_SKIP"),
        "closed": len(exits),
        "groups": dict(sorted(groups.items())),
    }


# ----------------------------------------------------------------- live wiring
_live: Optional[DayContinuationShadow] = None


def observe_tape_batch(now: datetime, contracts: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Called after each archived premium-tape batch. Shadow only; never trades."""
    global _live
    from app.config import get_settings

    settings = get_settings()
    if not bool(getattr(settings, "day_continuation_shadow_enabled", False)):
        return []
    if _live is None:
        _live = DayContinuationShadow(params_from_settings(settings))
    return _live.observe(now, contracts)


def status_summary() -> dict[str, Any]:
    """HUD view: params + today's 09:45 direction memory (empty until 09:45)."""
    from app.config import get_settings

    settings = get_settings()
    p = _live.p if _live is not None else params_from_settings(settings)
    return {
        "enabled": bool(getattr(settings, "day_continuation_shadow_enabled", False)),
        "shadowOnly": True,
        "biasAt": p.bias_hm,
        "biasMinPct": p.bias_min_pct,
        "profiles": [profile_name(h, th) for h, th in parse_profiles(p.profiles)],
        "openRefMaxSeconds": p.open_ref_max_seconds,
        "holdVariantsMin": _hm_list_ints(p.hold_minutes),
        "budgetInr": p.budget_inr,
        "riskBudgetInr": p.risk_budget_inr,
        "todayBias": dict(_live.bias) if _live is not None else {},
        "openPositions": len(_live._pos) if _live is not None else 0,
        "rule": "Each HH:MM@min% profile follows the strongest index ≥ min% from its own open "
                "(ATM/slightly ITM, 1 lot, 15/30/60-min exit variants). Before 09:45 = opening "
                "entries; 09:45 sets the day direction; later entries are biasAgrees (candidate) "
                "vs control. CALL/PUT mirrored. No orders.",
    }
