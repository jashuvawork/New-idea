"""2x signal — live premium-launch detector and outcome tracker. NEVER places orders.

Every strike on the premium tape is watched for a *launch*: the premium touches
``launch_pct`` % above its own lowest price of the last ``low_window_minutes``
minutes. Each launch is labelled by the shape that came before it, using only
data seen before the trigger:

* ``breakout``  — the launch pushes the premium above its own day high (the 2x signal)
* ``dip``       — higher low in an uptrend: the low is >15 % above the day low and a
                  high >=25 % above the low was made in the hour before
* ``v``         — sharp fall (>=30 % in 20 min) into the low, then the launch within 5 min
* ``flat_vertical`` — flat 30 min before the low (range <=15 %), launch within 3 min
* ``fast``      — launch within 2 minutes of the low
* ``day_low``   — launch straight off the day low
* ``other``

Only ``breakout`` is graded ``2X``. On a look-ahead-free replay of the 37 sessions
Nov 2 - Dec 24 2026 (buy = first tape price at/after the trigger, no knowledge of the
minute close, re-entry after a stop allowed, one position at a time, Rs 2,000 risk per
trade, daily loss stop Rs 4,250) it was the only shape that made money:
+Rs 30,133 with fills within 2 % of the trigger (63 trades, 56 % wins, positive in all
three periods), +Rs 10,002 when fills are 5 % late, and a loss when 8 % late. Every
other shape lost money once fills were honest.

This module itself, run over the recorded 10-second premium tape of the same 37 days
(contracts the budget cannot buy one lot of are skipped): 221 on-time 2X signals averaged
+19.4 % each (32 % reached 1.5x, 9.5 % reached 2x); 71 late ones averaged -3.3 %. The
one-at-a-time 2X book made +Rs 23,427 (33 trades, 19 wins, PF 2.04, all three periods
positive, 6 of 8 weeks up, worst day -Rs 2,353): CALL +Rs 20,090, PUT +Rs 3,337. Dip
(-1.9 %), V (-2.1 %), day-low (-3.7 %), fast (-8.4 %) and flat-to-vertical (-3.7 %)
launches all averaged a loss per signal. Both sides are tracked and reported separately
before any trading decision.

The exit plan followed for every signal (paper only):

* stop ``stop_pct`` % under the fill (25 %: half of all winners dip 13-14 % first and an
  18 % stop cut a third of the trades that later ran +50 %);
* from +15 % keep 40 % of the gain;
* from +50 % the owner's ratchet: lock +30 % at +50 %, rising to +90 % at 2x, then the
  peak minus 10 % of the buy price;
* flat at ``flat_hm``.

The tracker also records how far the index must move for the premium to double, using
the system's own per-strike delta/gamma (``peak_prediction.resolve_strike_greeks``), and
how late the observed price was versus the trigger level (``fillGapPct``): fills more
than ``max_fill_gap_pct`` % late are marked ``late`` because the replay shows they lose.

Telemetry ``telemetry/{date}.twox_signal.jsonl``; API ``/api/ai/twox-signal`` (live) and
``/api/ai/twox-signal/{date}``; HUD ``/api/deployment/status`` -> ``flags.twoXSignal``.
State is in memory: after a restart each strike needs ``low_window_minutes`` of tape
before it can signal again.
"""

from __future__ import annotations

import logging
import math
from collections import deque
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Iterable, Mapping, Optional
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)

IST = ZoneInfo("Asia/Kolkata")
EVENT = "TWOX_SIGNAL"
SHAPES = ("breakout", "dip", "v", "flat_vertical", "fast", "day_low", "other")


@dataclass(frozen=True)
class TwoXParams:
    launch_pct: float = 15.0
    low_window_minutes: float = 15.0
    min_premium: float = 8.0
    start_hm: str = "10:00"
    end_hm: str = "15:00"
    flat_hm: str = "15:15"
    stop_pct: float = 25.0
    sensex_stop_cap_pts: float = 55.0
    trail_arm_pct: float = 15.0
    trail_keep: float = 0.40
    ratchet_from_pct: float = 50.0
    entry_slip_pct: float = 0.5
    max_fill_gap_pct: float = 5.0
    risk_per_trade_inr: float = 2000.0
    budget_inr: float = 14450.0


def _num(v: Any) -> float:
    try:
        x = float(v)
    except (TypeError, ValueError):
        return 0.0
    return x if math.isfinite(x) else 0.0


def _ist(now: datetime) -> datetime:
    return now.astimezone(IST) if now.tzinfo else now.replace(tzinfo=IST)


def _hm(now: datetime) -> str:
    return _ist(now).strftime("%H:%M")


def _settings() -> Any:
    from app.config import get_settings

    return get_settings()


def params_from_settings(settings: Any = None) -> TwoXParams:
    s = settings or _settings()
    d = TwoXParams()
    return TwoXParams(
        launch_pct=float(getattr(s, "twox_signal_launch_pct", d.launch_pct)),
        low_window_minutes=float(getattr(s, "twox_signal_low_window_minutes", d.low_window_minutes)),
        min_premium=float(getattr(s, "twox_signal_min_premium", d.min_premium)),
        start_hm=str(getattr(s, "twox_signal_start_hm", d.start_hm)),
        end_hm=str(getattr(s, "twox_signal_end_hm", d.end_hm)),
        stop_pct=float(getattr(s, "twox_signal_stop_pct", d.stop_pct)),
        max_fill_gap_pct=float(getattr(s, "twox_signal_max_fill_gap_pct", d.max_fill_gap_pct)),
        risk_per_trade_inr=float(getattr(s, "twox_signal_risk_per_trade_inr", d.risk_per_trade_inr)),
    )


def enabled(settings: Any = None) -> bool:
    s = settings or _settings()
    return bool(getattr(s, "twox_signal_enabled", True))


def owner_ratchet_lock(gain: float) -> Optional[float]:
    """Locked gain (fraction of buy) for a peak gain: 150 -> 130, 200 -> 190, then peak - 10."""
    if gain < 0.5:
        return None
    if gain <= 1.0:
        return 0.30 + 1.2 * (gain - 0.5)
    return gain - 0.10


def exit_floor(p: TwoXParams, buy: float, peak: float) -> Optional[float]:
    """Profit floor (premium) for the paper exit plan, or None before +trail_arm_pct %."""
    if buy <= 0:
        return None
    gain = peak / buy - 1.0
    floor: Optional[float] = None
    if gain >= p.trail_arm_pct / 100.0:
        floor = buy * (1.0 + p.trail_keep * gain)
    if gain >= p.ratchet_from_pct / 100.0:
        lock = owner_ratchet_lock(gain)
        if lock is not None:
            floor = max(floor or 0.0, buy * (1.0 + lock))
    return floor


def stop_premium(p: TwoXParams, symbol: str, buy: float) -> float:
    stop = buy * (1.0 - p.stop_pct / 100.0)
    if symbol == "SENSEX":
        stop = max(stop, buy - p.sensex_stop_cap_pts)
    return stop


def index_points_to_double(premium: float, delta: float, gamma: float) -> Optional[float]:
    """Index points for the premium to double: |delta|*x + 0.5*gamma*x^2 = premium."""
    d = abs(_num(delta))
    g = max(_num(gamma), 0.0)
    prem = _num(premium)
    if prem <= 0 or (d <= 0 and g <= 0):
        return None
    if g <= 1e-9:
        return prem / d
    return (-d + math.sqrt(d * d + 2.0 * g * prem)) / g


def classify_shape(
    *,
    base: float,
    base_age_min: float,
    day_low: float,
    day_high_before: float,
    level: float,
    fell_pct: float,
    pre_range_pct: Optional[float],
    high_hour_before: float,
) -> str:
    """Shape of the launch from data before the trigger (see module docstring)."""
    if day_high_before > 0 and level > day_high_before:
        return "breakout"
    if base > day_low * 1.15 and high_hour_before >= base * 1.25:
        return "dip"
    if fell_pct >= 30.0 and base_age_min <= 5.0:
        return "v"
    if pre_range_pct is not None and pre_range_pct <= 15.0 and base_age_min <= 3.0:
        return "flat_vertical"
    if base_age_min <= 2.0:
        return "fast"
    if base <= day_low * 1.0001:
        return "day_low"
    return "other"


def _lot_and_budget(symbol: str, p: TwoXParams) -> tuple[float, float]:
    """Units per lot and per-trade budget from the live capital book (defaults if unavailable)."""
    lot = 20.0 if symbol == "SENSEX" else 65.0
    budget = p.budget_inr
    try:
        from app.engines.capital_allocator import get_capital_snapshot, lot_multiplier

        lot = float(lot_multiplier(symbol) or lot)
        budget = float(get_capital_snapshot().perTradeCapitalInr or budget)
    except Exception:
        pass
    return lot, budget


class _Strike:
    __slots__ = ("hist", "mins", "day_high", "day_low", "first_ts", "prev", "armed_below")

    def __init__(self) -> None:
        self.hist: deque[tuple[float, float]] = deque()   # (epoch s, premium), ~90 min kept
        self.mins: deque[tuple[float, float]] = deque()   # rolling-low window, rising prices
        self.day_high = 0.0
        self.day_low = 0.0
        self.first_ts = 0.0
        self.prev = 0.0
        self.armed_below = True


class TwoXTracker:
    """Detect launches on the tape, label them, follow each to its paper outcome."""

    def __init__(self, params: Optional[TwoXParams] = None) -> None:
        self.p = params or TwoXParams()
        self._day: Optional[str] = None
        self._reset()

    def _reset(self) -> None:
        self._strikes: dict[str, _Strike] = {}
        self._open: dict[str, dict[str, Any]] = {}
        self._solo_busy_until = 0.0
        self.signals: list[dict[str, Any]] = []
        self.closed: list[dict[str, Any]] = []

    def _roll(self, now: datetime) -> None:
        day = now.strftime("%Y-%m-%d")
        if day != self._day:
            self._day = day
            self._reset()

    # ----------------------------------------------------------------- tape
    def observe(
        self,
        now: datetime,
        contracts: Iterable[Mapping[str, Any]],
        greeks_for: Any = None,
    ) -> list[dict[str, Any]]:
        now = _ist(now)
        self._roll(now)
        ts = now.timestamp()
        hm = _hm(now)
        out: list[dict[str, Any]] = []
        prices: dict[str, float] = {}
        meta: dict[str, Mapping[str, Any]] = {}
        for c in contracts or []:
            key = str(c.get("key") or "")
            px = _num(c.get("premium"))
            if not key or px <= 0:
                continue
            prices[key] = px
            meta[key] = c
        # 1) follow open signals first (a strike can re-signal only after its last one closes)
        for key in list(self._open):
            row = self._open[key]
            px = prices.get(key)
            closed = self._follow(row, px, now, hm)
            if closed is not None:
                out.append(closed)
                del self._open[key]
        # 2) update every strike and look for fresh launches. Contracts the budget cannot buy
        #    even one lot of (deep ITM, often stale prices) are tracked but never signal.
        sizing: dict[str, tuple[float, float]] = {}
        for key, px in prices.items():
            st = self._strikes.get(key)
            if st is None:
                st = self._strikes[key] = _Strike()
                st.first_ts = ts
                c = meta[key]
                st.day_low = _num(c.get("sessionLow")) or px
                st.day_high = _num(c.get("sessionPeak"))
            row = None
            if key not in self._open and self.p.start_hm <= hm <= self.p.end_hm:
                sym = key.split(":", 1)[0]
                if sym not in sizing:
                    sizing[sym] = _lot_and_budget(sym, self.p)
                lot, budget = sizing[sym]
                if px * lot <= budget:
                    row = self._check_launch(key, st, px, ts, now, meta[key], greeks_for, lot, budget)
            st.hist.append((ts, px))
            while st.hist and ts - st.hist[0][0] > 95 * 60:
                st.hist.popleft()
            while st.mins and st.mins[-1][1] >= px:
                st.mins.pop()
            st.mins.append((ts, px))
            st.day_high = max(st.day_high, px)
            st.day_low = min(st.day_low, px) if st.day_low > 0 else px
            st.prev = px
            if row is not None:
                self._open[key] = row
                self.signals.append(row)
                out.append(self._public(row, "signal"))
        return out

    def _check_launch(
        self,
        key: str,
        st: _Strike,
        px: float,
        ts: float,
        now: datetime,
        c: Mapping[str, Any],
        greeks_for: Any,
        lot: float,
        budget: float,
    ) -> Optional[dict[str, Any]]:
        p = self.p
        if ts - st.first_ts < p.low_window_minutes * 60.0 or not st.hist:
            return None
        lo_ts = ts - p.low_window_minutes * 60.0
        while st.mins and st.mins[0][0] < lo_ts:
            st.mins.popleft()
        if not st.mins:
            return None
        base_ts, base = st.mins[0]
        if base < p.min_premium:
            return None
        trig = base * (1.0 + p.launch_pct / 100.0)
        if px < trig:
            st.armed_below = True
            return None
        if not st.armed_below or st.prev >= trig:
            return None          # not a fresh touch: already above the launch level
        st.armed_below = False
        day_high_before = st.day_high
        level = max(trig, day_high_before) if px > day_high_before > 0 else trig
        base_age = (ts - base_ts) / 60.0
        before_base = [x for x in st.hist if base_ts - 20 * 60 <= x[0] <= base_ts]
        fell = (max(x[1] for x in before_base) / base - 1.0) * 100.0 if before_base else 0.0
        pre = [x[1] for x in st.hist if base_ts - 30 * 60 <= x[0] <= base_ts]
        pre_rng = (max(pre) / min(pre) - 1.0) * 100.0 if len(pre) >= 5 and min(pre) > 0 else None
        hour = [x[1] for x in st.hist if base_ts - 60 * 60 <= x[0] < base_ts]
        shape = classify_shape(
            base=base,
            base_age_min=base_age,
            day_low=st.day_low or base,
            day_high_before=day_high_before,
            level=px,
            fell_pct=fell,
            pre_range_pct=pre_rng,
            high_hour_before=max(hour) if hour else base,
        )
        sym, side, strike = (key.split(":") + ["", "", ""])[:3]
        fill = px * (1.0 + p.entry_slip_pct / 100.0)
        gap = (px / level - 1.0) * 100.0 if level > 0 else 0.0
        stop = stop_premium(p, sym, fill)
        greeks = {}
        if callable(greeks_for):
            try:
                greeks = greeks_for(sym, side, _num(strike)) or {}
            except Exception:
                greeks = {}
        pts2x = index_points_to_double(fill, greeks.get("delta", 0.0), greeks.get("gamma", 0.0))
        spot = _num(c.get("spot"))
        late = gap > p.max_fill_gap_pct
        risk_lot = max(fill - stop, 1e-6) * lot
        lots = int(min(p.risk_per_trade_inr // risk_lot, budget // (fill * lot))) if fill > 0 else 0
        # 2X = a breakout the book can actually buy (>= 1 lot inside the risk and budget limits).
        grade = "2X" if shape == "breakout" and lots >= 1 else "WATCH"
        # One-at-a-time book: on-time 2X signals only, one open at a time.
        solo = grade == "2X" and not late and ts >= self._solo_busy_until
        if solo:
            self._solo_busy_until = float("inf")
        return {
            "event": EVENT,
            "key": key,
            "symbol": sym,
            "side": side,
            "strike": _num(strike),
            "shape": shape,
            "grade": grade,
            "signalAt": now.isoformat(),
            "basePremium": round(base, 2),
            "baseAgeMin": round(base_age, 1),
            "launchLevel": round(level, 2),
            "observedPremium": round(px, 2),
            "fillPremium": round(fill, 2),
            "fillGapPct": round(gap, 2),
            "late": late,
            "solo": solo,
            "stopPremium": round(stop, 2),
            "dayHighBefore": round(day_high_before, 2),
            "dayLow": round(st.day_low, 2),
            "fellPct": round(fell, 1),
            "indexSpot": round(spot, 2),
            "delta": round(_num(greeks.get("delta")), 4) if greeks else None,
            "gamma": round(_num(greeks.get("gamma")), 6) if greeks else None,
            "greeksSource": greeks.get("source") if greeks else None,
            "indexPtsTo2x": round(pts2x, 1) if pts2x is not None else None,
            "indexPctTo2x": round(pts2x / spot * 100.0, 3) if pts2x is not None and spot > 0 else None,
            "lotUnits": int(lot),
            "lots": lots,
            "peak": fill,
            "last": px,
        }

    def _follow(self, row: dict[str, Any], px: Optional[float], now: datetime, hm: str) -> Optional[dict[str, Any]]:
        flat = hm >= self.p.flat_hm
        if px is None:
            if not flat:
                return None
            px = _num(row.get("last")) or row["fillPremium"]
        row["last"] = px
        fill = row["fillPremium"]
        floor = exit_floor(self.p, fill, row["peak"])
        reason = None
        exit_px = px
        if floor is not None and floor > row["stopPremium"] and px <= floor:
            reason, exit_px = "profit_lock", px
        elif px <= row["stopPremium"]:
            reason = "stop"
        elif flat:
            reason = "flat_15_15"
        row["peak"] = max(row["peak"], px)
        if reason is None:
            return None
        if row.get("solo"):
            self._solo_busy_until = now.timestamp()
        peak_x = row["peak"] / fill if fill > 0 else 0.0
        res = exit_px / fill - 1.0 if fill > 0 else 0.0
        units = int(row.get("lotUnits") or 0)
        lots = int(row.get("lots") or 0)
        out = self._public(row, "closed")
        out.update({
            "exit": {"reason": reason, "at": now.isoformat(), "premium": round(exit_px, 2)},
            "peakPremium": round(row["peak"], 2),
            "peakMultiple": round(peak_x, 3),
            "hit1_5x": peak_x >= 1.5,
            "hit2x": peak_x >= 2.0,
            "hit3x": peak_x >= 3.0,
            "resultPct": round(res * 100.0, 2),
            "pnlOneLotInr": round(res * fill * units, 2),
            "pnlSizedInr": round(res * fill * units * lots, 2),
        })
        self.closed.append(out)
        return out

    @staticmethod
    def _public(row: Mapping[str, Any], status: str) -> dict[str, Any]:
        out = {k: v for k, v in row.items() if k not in ("peak", "last")}
        out["status"] = status
        return out

    def status(self) -> dict[str, Any]:
        return {
            "date": self._day,
            "strikesWatched": len(self._strikes),
            "signals": len(self.signals),
            "byShape": _count(self.signals, "shape"),
            "open": [
                {
                    "key": r["key"], "shape": r["shape"], "grade": r["grade"], "fill": r["fillPremium"],
                    "stop": r["stopPremium"], "last": r.get("last"),
                    "peakMultiple": round(r["peak"] / r["fillPremium"], 3) if r["fillPremium"] else None,
                    "solo": r.get("solo"), "late": r.get("late"), "signalAt": r["signalAt"],
                }
                for r in self._open.values()
            ],
            "summary": summarize([*self.signals_public(), *self.closed]),
        }

    def signals_public(self) -> list[dict[str, Any]]:
        return [self._public(r, "signal") for r in self.signals]


def _count(rows: Iterable[Mapping[str, Any]], field: str) -> dict[str, int]:
    out: dict[str, int] = {}
    for r in rows:
        k = str(r.get(field) or "")
        out[k] = out.get(k, 0) + 1
    return out


def _book(closed: list[Mapping[str, Any]]) -> dict[str, Any]:
    pnl = [_num(r.get("pnlSizedInr")) for r in closed]
    return {
        "closed": len(closed),
        "wins": sum(1 for v in pnl if v > 0),
        "hit1_5x": sum(1 for r in closed if r.get("hit1_5x")),
        "hit2x": sum(1 for r in closed if r.get("hit2x")),
        "hit3x": sum(1 for r in closed if r.get("hit3x")),
        "pnlSizedInr": round(sum(pnl), 2),
        "avgResultPct": round(sum(_num(r.get("resultPct")) for r in closed) / len(closed), 2) if closed else 0.0,
    }


def summarize(events: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    """Signals by shape, and the paper outcome of each shape / side / the one-at-a-time 2X book."""
    rows = [e for e in events if e.get("event") == EVENT]
    sig = [r for r in rows if r.get("status") == "signal"]
    closed = [r for r in rows if r.get("status") == "closed"]
    by_shape = {}
    for shape in SHAPES:
        c = [r for r in closed if r.get("shape") == shape]
        if c or any(r.get("shape") == shape for r in sig):
            by_shape[shape] = {"signals": sum(1 for r in sig if r.get("shape") == shape), **_book(c)}
    twox = [r for r in closed if r.get("grade") == "2X"]
    solo = [r for r in twox if r.get("solo")]
    return {
        "signals": len(sig),
        "twoXSignals": sum(1 for r in sig if r.get("grade") == "2X"),
        "lateFills": sum(1 for r in sig if r.get("late")),
        "byShape": by_shape,
        "twoX": {
            "oneAtATime": _book(solo),
            "oneAtATimeCall": _book([r for r in solo if r.get("side") == "CALL"]),
            "oneAtATimePut": _book([r for r in solo if r.get("side") == "PUT"]),
            # every 2X signal followed on its own (overlapping, not a tradeable total)
            "everySignal": _book(twox),
        },
    }


# ------------------------------------------------------------------ module API
_tracker: Optional[TwoXTracker] = None


def _instance() -> TwoXTracker:
    global _tracker
    if _tracker is None:
        _tracker = TwoXTracker(params_from_settings())
    return _tracker


def reset_for_tests() -> None:
    global _tracker
    _tracker = None


def _greeks_lookup(snapshots: Optional[Mapping[str, Any]]):
    if not snapshots:
        return None

    def lookup(symbol: str, side: str, strike: float) -> dict[str, Any]:
        from app.engines.peak_prediction import resolve_strike_greeks

        return resolve_strike_greeks(symbol, side, strike, snapshots.get(symbol))

    return lookup


def observe_tape_batch(
    now: datetime,
    contracts: Iterable[Mapping[str, Any]],
    snapshots: Optional[Mapping[str, Any]] = None,
) -> list[dict[str, Any]]:
    """Feed one premium-tape batch. Returns signal / closed rows. Never orders, never raises."""
    try:
        from app.engines.shadow_context import quiet

        if quiet() or not enabled():
            return []
        return _instance().observe(now, contracts, _greeks_lookup(snapshots))
    except Exception as exc:  # pragma: no cover - must never disturb the live loop
        logger.debug("2x signal skipped: %s", exc)
        return []


def live_view(limit: int = 40) -> dict[str, Any]:
    """Today's 2X signals and the latest launches of every shape (newest first), with outcomes."""
    t = _tracker
    if t is None:
        return {"date": None, "twoXRows": [], "recentRows": [], "status": None}
    closed_by_sig = {(r["key"], r["signalAt"]): r for r in t.closed}

    def view(r: Mapping[str, Any]) -> dict[str, Any]:
        done = closed_by_sig.get((r["key"], r["signalAt"]))
        if done is not None:
            return done
        live = TwoXTracker._public(r, "open")
        live["last"] = r.get("last")
        live["peakMultiple"] = round(r["peak"] / r["fillPremium"], 3) if r["fillPremium"] else None
        return live

    newest = list(reversed(t.signals))
    return {
        "date": t._day,
        "twoXRows": [view(r) for r in newest if r.get("grade") == "2X"][:limit],
        "recentRows": [view(r) for r in newest[:limit]],
        "status": t.status(),
    }


def status_summary(settings: Any = None) -> dict[str, Any]:
    s = settings or _settings()
    p = params_from_settings(s)
    out: dict[str, Any] = {
        "enabled": enabled(s),
        "ordersPlaced": False,
        "rule": {
            "launchPct": p.launch_pct,
            "lowWindowMinutes": p.low_window_minutes,
            "window": f"{p.start_hm}-{p.end_hm}",
            "twoXShape": "breakout (launch through the premium's own day high)",
            "stopPct": p.stop_pct,
            "exit": f"keep {int(p.trail_keep * 100)}% of the gain from +{p.trail_arm_pct:g}%, "
                    f"owner ratchet from +{p.ratchet_from_pct:g}%, flat {p.flat_hm}",
            "maxFillGapPct": p.max_fill_gap_pct,
        },
    }
    if _tracker is not None:
        st = _tracker.status()
        out["today"] = {k: st[k] for k in ("date", "strikesWatched", "signals", "byShape")}
        out["today"]["open"] = len(st["open"])
        out["today"]["twoX"] = st["summary"]["twoX"]
    return out
