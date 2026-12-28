"""Directional V2 shadow engine (doc 2: directional_shadow; doc 11). Paper only: no order path.

Per premium-tape batch (~10 s):
  1. tick store       index spot + tracked strikes (ATM +- track_steps) -> rolling series
  2. direction        per index: pressure D (spot + CE - PE), seven states, flips, exhaustion
  3. exits            open paper trades: 25 % stop; half at +75 %, then the rest at 2x with its
                      stop moved to the entry price; flat at 15:15
  4. fills            last batch's chosen signal is filled at THIS batch's price + slippage,
                      if still valid (validator)
  5. detection        CE and PE detectors (independent), arbiter per index, one paper book per
                      side (one trade at a time across NIFTY + SENSEX, own daily stop)

Every candidate (taken or not) is also followed to 15:15 so signal quality is measured apart
from book contention. Rows are written to ``{date}.directional_v2.jsonl`` and the day's ZIP.
"""

from __future__ import annotations

import logging
import threading
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable, Iterable, Mapping, Optional
from zoneinfo import ZoneInfo

from app.engines.directional import arbiter as arb
from app.engines.directional import direction as dr
from app.engines.directional.detector import DirectionalSignal, SideDetector
from app.engines.directional.params import DirectionalParams, params_from_settings
from app.engines.directional.tick_store import Series
from app.engines.directional.validator import validate

logger = logging.getLogger(__name__)

IST = ZoneInfo("Asia/Kolkata")
EVENT = "DIRECTIONAL_V2"
SIDES = ("CALL", "PUT")
STEP = {"NIFTY": 50.0, "SENSEX": 100.0}
LOT = {"NIFTY": 65.0, "SENSEX": 20.0}
# Signal follow-up ladder (premium from the signal price): +20 % before -10 %, +50 / +75 / +100 %
# before -25 % (the paper stop).
TARGETS = (("20", 1.20, 0.90), ("50", 1.50, 0.75), ("75", 1.75, 0.75), ("100", 2.00, 0.75))


def _hm(now: datetime) -> str:
    return now.astimezone(IST).strftime("%H:%M")


def _num(v: Any) -> float:
    try:
        return float(v or 0.0)
    except (TypeError, ValueError):
        return 0.0


def _minute_of(t: float) -> int:
    d = datetime.fromtimestamp(t, IST)
    return d.hour * 60 + d.minute


def _charges(fill: float, exit_px: float, lots: int, lot: float) -> float:
    try:
        from app.engines.paper_slippage import compute_charges_inr

        return float(compute_charges_inr(fill, exit_px, lots, int(lot)))
    except Exception:
        return 60.0


def default_lot_and_budget(symbol: str, p: DirectionalParams) -> tuple[float, float]:
    """Units per lot and per-trade budget from the live capital book (85 %), else defaults."""
    lot, budget = LOT.get(symbol, 65.0), p.budget_inr
    try:
        from app.engines.capital_allocator import get_capital_snapshot, lot_multiplier

        lot = float(lot_multiplier(symbol) or lot)
        budget = float(get_capital_snapshot().perTradeCapitalInr or budget)
    except Exception:
        pass
    return lot, budget


@dataclass
class Trade:
    sig: DirectionalSignal
    entry_ts: float
    fill: float
    stop: float
    lots: int
    lot: float
    half_lots: int
    half_done: bool = False
    lots_left: int = 0
    gross: float = 0.0
    peak: float = 0.0
    low: float = 0.0
    exits: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class Follow:
    sig: DirectionalSignal
    peak: float
    low: float
    hit: dict[str, Optional[str]] = field(default_factory=dict)   # level -> "up" / "stop" / None


class DirectionalEngine:
    def __init__(
        self,
        p: Optional[DirectionalParams] = None,
        lot_budget: Optional[Callable[[str, DirectionalParams], tuple[float, float]]] = None,
    ) -> None:
        self.p = p or DirectionalParams()
        self.lot_budget = lot_budget or default_lot_and_budget
        self._day: Optional[str] = None
        self._reset()

    def _reset(self) -> None:
        p = self.p
        self.dirs: dict[str, dr.IndexDirection] = {}
        self.strikes: dict[str, Series] = {}
        self.detectors = {s: SideDetector(s, p) for s in SIDES}
        self.pending: dict[str, DirectionalSignal] = {}
        self.open: dict[str, Trade] = {}
        self.books = {s: {"dayPnl": 0.0, "trades": 0, "wins": 0} for s in SIDES}
        self.closed: list[dict[str, Any]] = []
        self.follows: list[Follow] = []
        self.counts: Counter = Counter()
        self.recent_signals: list[dict[str, Any]] = []
        self._reject_seen: dict[tuple[str, str], float] = {}
        self._flat_done = False
        self.last_ts = 0.0

    # ------------------------------------------------------------------ helpers
    def _row(self, status: str, now: datetime, **kw: Any) -> dict[str, Any]:
        return {"event": EVENT, "status": status, "ts": now.isoformat(), **kw}

    def _direction(self, sym: str) -> dr.IndexDirection:
        d = self.dirs.get(sym)
        if d is None:
            d = self.dirs[sym] = dr.IndexDirection(sym, self.p)
        return d

    def _pressure_series(self, sym: str, side: str, atm: float) -> list[Series]:
        p, step = self.p, STEP.get(sym, 50.0)
        sgn = 1.0 if side == "CALL" else -1.0
        out = []
        for k in range(-p.pressure_itm, p.pressure_otm + 1):
            s = self.strikes.get(f"{sym}:{side}:{atm + sgn * k * step:g}")
            if s is not None and s.last >= p.pressure_min_premium:
                out.append(s)
        return out

    def _multi_strike(self, sym: str, side: str, keys: list[str], t: float) -> dict[str, float]:
        p, step = self.p, STEP.get(sym, 50.0)
        need = 0.5 * p.lift_min
        up = {}
        for k in keys:
            r = self.strikes[k].ret(t, 60.0)
            up[k] = r is not None and r >= need
        out = {}
        for k in keys:
            try:
                strike = float(k.split(":")[-1])
            except ValueError:
                continue
            nb = [f"{sym}:{side}:{strike + j * step:g}" for j in (-2, -1, 1, 2)]
            vals = [up[n] for n in nb if n in up]
            out[k] = (sum(vals) / len(vals)) if vals else None
        return out

    # ------------------------------------------------------------------ main
    def observe(self, now: datetime, contracts: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
        p = self.p
        ist = now.astimezone(IST)
        day = ist.strftime("%Y-%m-%d")
        if day != self._day:
            self._day = day
            self._reset()
        t = now.timestamp()
        if t <= self.last_ts:
            return []
        self.last_ts = t
        hm = _hm(now)
        rows: list[dict[str, Any]] = []
        prices: dict[str, float] = {}
        spot: dict[str, float] = {}
        atm: dict[str, float] = {}
        stale: set[str] = set()
        by_side: dict[tuple[str, str], list[str]] = {}
        minute = ist.hour * 60 + ist.minute
        for c in contracts:
            if c.get("archivedTickFallback"):
                continue
            key = str(c.get("key") or "")
            parts = key.split(":")
            if len(parts) != 3:
                continue
            sym, side = parts[0], parts[1]
            px = _num(c.get("premium") if c.get("premium") is not None else c.get("ltp"))
            if px <= 0:
                continue
            prices[key] = px
            sp = _num(c.get("spot"))
            if sp > 0 and sym not in spot:
                spot[sym] = sp
            a = _num(c.get("atmStrike"))
            if a > 0 and sym not in atm:
                atm[sym] = a
        for key, px in prices.items():
            sym, side, k = key.split(":")
            a = atm.get(sym)
            try:
                strike = float(k)
            except ValueError:
                continue
            step = STEP.get(sym, 50.0)
            if a is None or abs(strike - a) > p.track_steps * step or px < p.min_premium:
                if key not in self.strikes:
                    continue
            s = self.strikes.get(key)
            if s is None:
                s = self.strikes[key] = Series(p.strike_history_s, p.vol_half_life_s)
            prev_change = s.last_change_ts
            s.add(t, px)
            if prev_change > 0 and s.last_change_ts == t and t - prev_change > p.data_gap_s:
                stale.add(key)        # first price after a frozen feed: never a signal
            by_side.setdefault((sym, side), []).append(key)
        for c in contracts:
            key = str(c.get("key") or "")
            s = self.strikes.get(key)
            if s is not None and c.get("volume") is not None and not c.get("archivedTickFallback"):
                s.add_volume(t, _num(c.get("volume")), minute)
        # 2. direction per index
        for sym, sp in spot.items():
            a = atm.get(sym)
            if a is None:
                continue
            d = self._direction(sym)
            before = d.state
            d.update(t, sp, self._pressure_series(sym, "CALL", a), self._pressure_series(sym, "PUT", a))
            if d.state != before and p.start_hm <= hm <= p.flat_hm:
                rows.append(self._row("direction", now, symbol=sym, spot=sp, **d.view()))
        # 3. exits
        for side in list(self.open):
            tr = self.open[side]
            px = prices.get(tr.sig.key)
            if px:
                rows += self._follow_trade(tr, px, t, hm, now)
        # signal follow-ups (every candidate, taken or not)
        for f in self.follows:
            px = prices.get(f.sig.key)
            if px:
                self._follow_signal(f, px, hm)
        if hm >= p.flat_hm and not self._flat_done:
            self._flat_done = True
            rows += self._followup_rows(now)
        # 4. fills from the previous batch's decision
        for side in list(self.pending):
            sig = self.pending.pop(side)
            if side in self.open:
                continue
            lot, budget = self.lot_budget(sig.symbol, p)
            d = self._direction(sig.symbol)
            chk = validate(sig, t, prices.get(sig.key, 0.0), d.state, p, lot, budget)
            if not chk.ok:
                self.counts[f"entry_rejected:{chk.reason}"] += 1
                rows.append(self._row("entry_rejected", now, reason=chk.reason, market=prices.get(sig.key), **sig.view()))
                continue
            half = chk.lots // 2 if chk.lots >= 2 else chk.lots
            tr = Trade(sig, t, chk.fill, chk.stop, chk.lots, lot, half, lots_left=chk.lots, peak=chk.fill, low=chk.fill)
            self.open[side] = tr
            self.books[side]["trades"] += 1
            rows.append(self._row(
                "entry", now, fill=round(chk.fill, 2), stop=round(chk.stop, 2), lots=chk.lots, lotUnits=lot,
                budgetInr=budget, signalLagS=round(t - sig.confirmed_at, 1),
                slipFromSignalPct=round((chk.fill / sig.signal_price - 1.0) * 100.0, 2), **sig.view(),
            ))
        # 5. detection
        if not (p.start_hm <= hm <= p.end_hm):
            return rows
        decisions: dict[str, list[tuple[str, arb.Decision]]] = {s: [] for s in SIDES}
        for sym in sorted(spot):
            if sym not in self.dirs:
                continue
            d = self.dirs[sym]
            got: dict[str, list[DirectionalSignal]] = {}
            for side in SIDES:
                enabled = p.ce_enabled if side == "CALL" else p.pe_enabled
                keys = by_side.get((sym, side), [])
                if not enabled or not keys:
                    got[side] = []
                    continue
                other = self.detectors["PUT" if side == "CALL" else "CALL"].recent
                ms = self._multi_strike(sym, side, keys, t)
                cands, rejects = self.detectors[side].evaluate(
                    t, sym, {k: self.strikes[k] for k in keys}, d, other, prices, stale, ms, _minute_of,
                    atm.get(sym, 0.0), STEP.get(sym, 50.0),
                )
                got[side] = cands
                for r in rejects:
                    k = (r["key"], r["reason"])
                    if t - self._reject_seen.get(k, -1e18) >= 60.0:
                        self._reject_seen[k] = t
                        self.counts[f"rejected:{r['reason']}"] += 1
                        rows.append(self._row("rejected", now, **r))
            dec = arb.resolve(d.state, got["CALL"], got["PUT"], p)
            for side in SIDES:
                for c in got[side]:
                    self.follows.append(Follow(c, c.signal_price, c.signal_price))
                    chosen = dec.signal is c
                    self.counts[f"signal:{side}"] += 1
                    self.recent_signals.append({
                        "ts": now.isoformat(), "key": c.key, "side": side, "setup": c.setup_type,
                        "signalPrice": round(c.signal_price, 2), "baseQuality": round(c.base_quality, 1),
                        "confidence": round(c.confidence, 1), "directionState": c.direction_state,
                        "arbiter": dec.action if chosen else "not_chosen",
                    })
                    del self.recent_signals[:-12]
                    rows.append(self._row(
                        "signal", now, arbiter=dec.action if chosen else "not_chosen",
                        arbiterReason=dec.reason, **c.view(),
                    ))
            if dec.signal is not None:
                decisions[dec.action].append((sym, dec))
        for side in SIDES:
            if not decisions[side]:
                continue
            sym, dec = sorted(
                decisions[side], key=lambda x: (-round(x[1].signal.confidence, 6), abs(x[1].signal.otm_steps), x[0])
            )[0]
            book = self.books[side]
            if side in self.open or side in self.pending:
                why = "book_busy"
            elif p.daily_stop_inr > 0 and book["dayPnl"] <= -p.daily_stop_inr:
                why = "daily_stop"
            else:
                self.pending[side] = dec.signal
                why = "queued"
            self.counts[f"book:{why}"] += 1
            rows.append(self._row("decision", now, book=side, outcome=why, **dec.signal.view()))
        return rows

    # ------------------------------------------------------------------ trades
    def _exit(self, tr: Trade, lots: int, px: float, reason: str, t: float) -> None:
        tr.gross += (px - tr.fill) * lots * tr.lot
        tr.lots_left -= lots
        tr.exits.append({"lots": lots, "price": round(px, 2), "reason": reason, "at": t})

    def _follow_trade(self, tr: Trade, px: float, t: float, hm: str, now: datetime) -> list[dict[str, Any]]:
        p = self.p
        tr.peak, tr.low = max(tr.peak, px), min(tr.low, px)
        half_px = tr.fill * (1.0 + p.half_pct / 100.0)
        run_px = tr.fill * (1.0 + p.runner_pct / 100.0)
        if hm >= p.flat_hm:
            self._exit(tr, tr.lots_left, px, "flat_15_15", t)
        elif not tr.half_done:
            if px <= tr.stop:
                self._exit(tr, tr.lots_left, px, "stop", t)
            elif px >= half_px:
                tr.half_done = True
                self._exit(tr, tr.half_lots, half_px, "half_target", t)
                if tr.lots_left > 0 and px >= run_px:
                    self._exit(tr, tr.lots_left, run_px, "runner_target", t)
        else:
            if px <= tr.fill:
                self._exit(tr, tr.lots_left, px, "runner_stop_at_entry", t)
            elif px >= run_px:
                self._exit(tr, tr.lots_left, run_px, "runner_target", t)
        if tr.lots_left > 0:
            return []
        side = tr.sig.side
        self.open.pop(side, None)
        avg_exit = tr.fill + tr.gross / (tr.lots * tr.lot) if tr.lots else tr.fill
        charges = _charges(tr.fill, avg_exit, tr.lots, tr.lot)
        pnl = tr.gross - charges
        book = self.books[side]
        book["dayPnl"] += pnl
        book["wins"] += pnl > 0
        row = self._row(
            "closed", now, fill=round(tr.fill, 2), lots=tr.lots, lotUnits=tr.lot, exits=tr.exits,
            grossInr=round(tr.gross, 2), chargesInr=round(charges, 2), pnlInr=round(pnl, 2),
            resultPct=round((avg_exit / tr.fill - 1.0) * 100.0, 2), holdMin=round((t - tr.entry_ts) / 60.0, 1),
            mfePct=round((tr.peak / tr.fill - 1.0) * 100.0, 2), maePct=round((tr.low / tr.fill - 1.0) * 100.0, 2),
            entryAt=tr.entry_ts, **tr.sig.view(),
        )
        self.closed.append(row)
        return [row]

    def _follow_signal(self, f: Follow, px: float, hm: str) -> None:
        if hm > self.p.flat_hm:
            return
        f.peak, f.low = max(f.peak, px), min(f.low, px)
        base = f.sig.signal_price
        for k, mult, stop_mult in TARGETS:
            if f.hit.get(k):
                continue
            if px <= base * stop_mult:
                f.hit[k] = "stop"
            elif px >= base * mult:
                f.hit[k] = "up"

    def _followup_rows(self, now: datetime) -> list[dict[str, Any]]:
        out = []
        for f in self.follows:
            b = f.sig.signal_price
            out.append(self._row(
                "followup", now, peakPct=round((f.peak / b - 1.0) * 100.0, 2),
                lowPct=round((f.low / b - 1.0) * 100.0, 2),
                outcome={k: f.hit.get(k) or "none" for k, _m, _s in TARGETS}, **f.sig.view(),
            ))
        return out

    # ------------------------------------------------------------------ views
    def status(self) -> dict[str, Any]:
        return {
            "day": self._day,
            "direction": {s: d.view() for s, d in sorted(self.dirs.items())},
            "open": {s: {"fill": round(tr.fill, 2), "lots": tr.lots, "halfDone": tr.half_done, **tr.sig.view()} for s, tr in self.open.items()},
            "books": {s: {**b, "dayPnl": round(b["dayPnl"], 2)} for s, b in self.books.items()},
            "counts": dict(self.counts),
            "trackedStrikes": len(self.strikes),
            "closed": [
                {k: r.get(k) for k in ("ts", "key", "side", "setup", "fill", "lots", "exits", "pnlInr", "resultPct", "mfePct", "holdMin")}
                for r in self.closed[-20:]
            ],
            "recentSignals": list(self.recent_signals),
        }


# ------------------------------------------------------------------ summaries
def _book_stats(rows: list[Mapping[str, Any]]) -> dict[str, Any]:
    pnl = [float(r.get("pnlInr") or 0.0) for r in rows]
    wins = [x for x in pnl if x > 0]
    losses = [x for x in pnl if x <= 0]
    gl = -sum(losses)
    return {
        "trades": len(pnl),
        "wins": len(wins),
        "winPct": round(len(wins) / len(pnl) * 100.0, 1) if pnl else None,
        "pnlInr": round(sum(pnl), 2),
        "profitFactor": round(sum(wins) / gl, 2) if gl > 0 else None,
    }


def summarize(events: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    ev = [e for e in events if e.get("event") == EVENT]
    closed = [e for e in ev if e.get("status") == "closed"]
    fol = [e for e in ev if e.get("status") == "followup"]
    out: dict[str, Any] = {
        "books": {s: _book_stats([r for r in closed if r.get("side") == s]) for s in SIDES},
        "bySetup": {},
        "rejected": dict(Counter(e.get("reason") for e in ev if e.get("status") == "rejected")),
        "entryRejected": dict(Counter(e.get("reason") for e in ev if e.get("status") == "entry_rejected")),
        "signals": {s: sum(1 for e in ev if e.get("status") == "signal" and e.get("side") == s) for s in SIDES},
        "signalOutcomes": {},
    }
    for r in closed:
        out["bySetup"].setdefault(f"{r.get('side')}:{r.get('setup')}", []).append(r)
    out["bySetup"] = {k: _book_stats(v) for k, v in out["bySetup"].items()}
    for s in SIDES:
        x = [f for f in fol if f.get("side") == s]
        out["signalOutcomes"][s] = {
            "n": len(x),
            **{f"hit{k}": sum(1 for f in x if (f.get("outcome") or {}).get(k) == "up") for k, _m, _s in TARGETS},
        }
    return out


# ------------------------------------------------------------------ module API (live loop)
_lock = threading.Lock()
_engine: Optional[DirectionalEngine] = None


def enabled(settings: Any = None) -> bool:
    if settings is None:
        try:
            from app.config import get_settings

            settings = get_settings()
        except Exception:
            return False
    return bool(getattr(settings, "directional_v2_enabled", True))


def _instance() -> DirectionalEngine:
    global _engine
    if _engine is None:
        _engine = DirectionalEngine(params_from_settings())
    return _engine


def observe_tape_batch(now: datetime, contracts: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Feed one premium-tape batch. Returns rows to log. Never orders, never raises."""
    try:
        from app.engines.shadow_context import quiet

        if quiet() or not enabled():
            return []
        with _lock:
            eng = _instance()
            if eng._day != now.astimezone(IST).strftime("%Y-%m-%d"):
                eng.p = params_from_settings()        # new session: today's settings
            return eng.observe(now, list(contracts))
    except Exception as exc:  # pragma: no cover - must never disturb the live loop
        logger.debug("directional v2 skipped: %s", exc)
        return []


def status_summary() -> dict[str, Any]:
    got = _lock.acquire(timeout=0.5)
    try:
        eng = _engine
        if eng is None:
            return {"enabled": enabled(), "running": False, "shadowOnly": True}
        return {"enabled": enabled(), "running": True, "shadowOnly": True, **eng.status()}
    finally:
        if got:
            _lock.release()


def reset_for_tests() -> None:
    global _engine
    with _lock:
        _engine = None
