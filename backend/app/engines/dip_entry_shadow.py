"""Dip entry after a spike on a choppy index — SHADOW ONLY.

Dec 14 NIFTY 25750 CE: bought 180.05 at 13:37 right after a +14.7 % premium jump in 5 min,
with NIFTY going sideways. Stop 28.7 pts (~151) hit at 13:57; the option then bounced to 168.
A 5 % dip entry (~172) would have put the same stop near 143.

Tape study (257 picks passing current rules, Nov 02–Dec 11, one trade at a time, Rs 20k):
for picks bought after a >=10 % spike in 5 min while the index was choppy (60-min efficiency
< 0.10), waiting up to 10 min for a 5 % dip (skip if none) turned those picks from -Rs 25k
into +Rs 5k, but moved the whole book only +Rs 5k (67.5k -> 72.2k, 9 days better / 4 worse).
Too small to change live entries — this module collects forward evidence.

For every real trade (CALL and PUT alike — the rule reads the option premium, not the side):

* ``spikePct``   — signal premium vs the option's lowest tape price in the 5 min before entry.
* ``indexEfficiency`` — |net index move| / path length over the prior 60 one-minute closes
  (0 = pure back-and-forth, 1 = straight line).
* eligible when spike >= 10 % and efficiency < 0.10.

For eligible trades two simulations follow the option on the premium tape with the SAME
planned stop points and lots as the real trade, past the real exit:

* ``atSignal`` — entry at the real fill;
* ``dip``      — entry at the first tape print <= signal x 0.95 within 10 min of the real
  entry (same fill/signal slippage ratio as the real fill); no dip -> trade skipped (Rs 0).

Both use the study's exit: planned stop until +20 %, then exit below
min(entry + 1/3 of the best gain, 75 % of the peak); flat 15:15. One DIP_ENTRY_SHADOW row per
trade once the real trade has closed and both simulations are done. Never places orders and
never writes trading state.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Iterable, Mapping, Optional
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")


@dataclass(frozen=True)
class DipEntryParams:
    min_spike_pct: float = 10.0
    spike_lookback_seconds: float = 300.0
    max_index_efficiency: float = 0.10
    efficiency_lookback_minutes: int = 60
    min_efficiency_minutes: int = 20
    dip_pct: float = 5.0
    dip_window_seconds: float = 600.0
    trail_arm_pct: float = 20.0
    trail_keep_frac: float = 1.0 / 3.0
    trail_peak_frac: float = 0.75
    min_stop_hold_seconds: float = 10.0
    fallback_stop_frac: float = 0.18
    flat_hm: str = "15:15"
    exit_slippage_frac: float = 0.005


def _num(v: Any) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def _aware(ts: Any) -> Optional[datetime]:
    if isinstance(ts, datetime):
        return ts if ts.tzinfo else ts.replace(tzinfo=IST)
    try:
        dt = datetime.fromisoformat(str(ts))
    except (TypeError, ValueError):
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=IST)


def trade_view(trade: Any, lot_sizes: Optional[Mapping[str, int]] = None) -> dict[str, Any]:
    """Plain-dict view of a PaperTrade (or dict) with only the fields this module reads."""
    get = trade.get if isinstance(trade, Mapping) else (lambda k, d=None: getattr(trade, k, d))
    ctx = get("entryContext") or {}
    ctx = ctx if isinstance(ctx, Mapping) else {}
    plan = ctx.get("exitPlan") or {}
    plan = plan if isinstance(plan, Mapping) else {}
    slip = ctx.get("slippage") or {}
    slip = slip if isinstance(slip, Mapping) else {}
    side = get("side")
    symbol = str(get("symbol") or "").upper()
    lots = int(_num(get("lots")) or 1)
    lot_size = int(_num(get("lotSize")) or (lot_sizes or {}).get(symbol) or 0)
    return {
        "id": str(get("id") or ""),
        "symbol": symbol,
        "side": str(getattr(side, "value", side) or "").upper(),
        "strike": _num(get("strike")),
        "entryPremium": _num(get("entryPremium")),
        "signalPremium": _num(ctx.get("signalPremium") or slip.get("signalPremium")),
        "openedAt": get("openedAt"),
        "closedAt": get("closedAt"),
        "exitReason": get("exitReason"),
        "pnlPoints": _num(get("pnlPoints")),
        "pnlInr": _num(get("pnlInr")),
        "stopPoints": _num(plan.get("stopPoints") or get("stopPoints")),
        "lots": lots,
        "qty": lots * lot_size if lot_size else 0,
    }


def _key(tr: Mapping[str, Any]) -> str:
    return f"{tr['symbol']}:{tr['side']}:{int(_num(tr['strike']))}"


class _Sim:
    """One simulated position: planned stop until armed, then the hybrid trail; 15:15 flat."""

    def __init__(self, entry: float, t0: float, stop_pts: float, p: DipEntryParams) -> None:
        self.e, self.t0, self.stop, self.p = entry, t0, stop_pts, p
        self.peak = entry
        self.armed = False
        self.exit: Optional[dict[str, Any]] = None

    def step(self, t: float, prem: float, current: datetime) -> None:
        if self.exit is not None or t <= self.t0:
            return
        p, e = self.p, self.e
        self.peak = max(self.peak, prem)
        if not self.armed and self.peak >= e * (1 + p.trail_arm_pct / 100):
            self.armed = True
        reason = None
        if self.armed:
            floor = min(e + p.trail_keep_frac * (self.peak - e), self.peak * p.trail_peak_frac)
            if prem <= floor:
                reason = "trail"
        elif t - self.t0 >= p.min_stop_hold_seconds and prem <= e - self.stop:
            reason = "stop"
        if reason is None and current.strftime("%H:%M") >= p.flat_hm:
            reason = "session_flat"
        if reason:
            self.close(reason, prem, current)

    def close(self, reason: str, prem: float, current: Optional[datetime]) -> None:
        px = prem * (1 - self.p.exit_slippage_frac)
        self.exit = {
            "reason": reason,
            "at": current.isoformat() if current else None,
            "entry": round(self.e, 2),
            "exit": round(px, 2),
            "pts": round(px - self.e, 2),
            "peak": round(self.peak, 2),
        }


class DipEntryShadow:
    """Feed premium-tape batches plus the bot's trades; returns DIP_ENTRY_SHADOW rows."""

    def __init__(self, params: Optional[DipEntryParams] = None) -> None:
        self.p = params or DipEntryParams()
        self._day: Optional[str] = None
        self._reset()

    def _reset(self) -> None:
        self._prem: dict[str, deque] = {}
        self._spot: dict[str, dict[int, float]] = {}
        self._last: dict[str, float] = {}
        self._tracked: dict[str, dict[str, Any]] = {}
        self._done: set[str] = set()

    # ---------------------------------------------------------------- features
    def _spike_pct(self, key: str, signal: float, t: float) -> Optional[float]:
        lo = [v for ts, v in self._prem.get(key, ()) if t - self.p.spike_lookback_seconds <= ts <= t]
        if not lo or min(lo) <= 0 or signal <= 0:
            return None
        return round((signal / min(lo) - 1) * 100, 1)

    def _efficiency(self, symbol: str, t: float) -> Optional[float]:
        minute = int(t // 60)
        sp = self._spot.get(symbol, {})
        ks = [m for m in sorted(sp) if minute - self.p.efficiency_lookback_minutes <= m <= minute]
        if len(ks) < self.p.min_efficiency_minutes:
            return None
        path = sum(abs(sp[b] - sp[a]) for a, b in zip(ks, ks[1:]))
        if path <= 0:
            return 0.0
        return round(abs(sp[ks[-1]] - sp[ks[0]]) / path, 3)

    def _start(self, tr: Mapping[str, Any], opened: datetime) -> dict[str, Any]:
        p = self.p
        t0 = opened.timestamp()
        e = tr["entryPremium"]
        signal = tr["signalPremium"] or e
        key = _key(tr)
        stop = tr["stopPoints"] or max(9.0, min(40.0, p.fallback_stop_frac * e))
        spike = self._spike_pct(key, signal, t0)
        eff = self._efficiency(tr["symbol"], t0)
        why = None
        if spike is None:
            why = "no_premium_history"
        elif eff is None:
            why = "no_index_history"
        elif spike < p.min_spike_pct:
            why = "no_spike"
        elif eff >= p.max_index_efficiency:
            why = "index_trending"
        st = {
            "tradeId": tr["id"], "key": key, "symbol": tr["symbol"], "side": tr["side"],
            "openedAt": opened.isoformat(), "openedTs": t0, "entryPremium": e,
            "signalPremium": round(signal, 2), "stopPoints": round(stop, 2),
            "lots": tr["lots"], "qty": tr["qty"], "spikePct": spike, "indexEfficiency": eff,
            "eligible": why is None, "notEligibleReason": why, "actual": None,
            "atSignal": None, "dip": None, "dipTarget": None, "dipWaitDone": False,
        }
        if why is None:
            st["atSignal"] = _Sim(e, t0, stop, p)
            st["dipTarget"] = round(signal * (1 - p.dip_pct / 100), 2)
            st["fillRatio"] = e / signal if signal > 0 else 1.0
        return st

    # --------------------------------------------------------------------- feed
    def observe(
        self,
        now: datetime,
        contracts: Iterable[Mapping[str, Any]],
        open_trades: Iterable[Mapping[str, Any]] = (),
        closed_trades: Iterable[Mapping[str, Any]] = (),
    ) -> list[dict[str, Any]]:
        p = self.p
        current = now.astimezone(IST) if now.tzinfo else now.replace(tzinfo=IST)
        day = current.strftime("%Y-%m-%d")
        events: list[dict[str, Any]] = []
        if day != self._day:
            if self._day is not None:
                events += self.flush()
            self._day = day
            self._reset()
        t = current.timestamp()
        minute = int(t // 60)
        prices: dict[str, float] = {}
        for c in contracts:
            key = str(c.get("key") or "")
            prem = _num(c.get("premium"))
            if key and prem > 0:
                prices[key] = prem
                self._last[key] = prem
                dq = self._prem.setdefault(key, deque())
                dq.append((t, prem))
                while dq and t - dq[0][0] > p.spike_lookback_seconds + 60:
                    dq.popleft()
            sym = str(c.get("symbol") or "").upper()
            spot = _num(c.get("spot"))
            if sym and spot > 0:
                sp = self._spot.setdefault(sym, {})
                sp[minute] = spot
                for old in [m for m in sp if m < minute - p.efficiency_lookback_minutes - 1]:
                    del sp[old]

        trades = list(open_trades) + list(closed_trades)
        for tr in trades:
            tid = str(tr.get("id") or "")
            if not tid or tid in self._tracked or tid in self._done:
                continue
            opened = _aware(tr.get("openedAt"))
            if opened is None or opened.strftime("%Y-%m-%d") != day or opened > current:
                continue
            if _num(tr.get("entryPremium")) <= 0:
                continue
            self._tracked[tid] = self._start(tr, opened)

        for tr in closed_trades:
            st = self._tracked.get(str(tr.get("id") or ""))
            if st is not None and st["actual"] is None and tr.get("closedAt"):
                closed = _aware(tr.get("closedAt"))
                st["actual"] = {
                    "reason": tr.get("exitReason"),
                    "at": closed.isoformat() if closed else None,
                    "pts": round(_num(tr.get("pnlPoints")), 2),
                    "inr": round(_num(tr.get("pnlInr")), 2),
                }

        for st in self._tracked.values():
            if not st["eligible"]:
                continue
            prem = prices.get(st["key"])
            if prem is None:
                continue
            st["atSignal"].step(t, prem, current)
            if st["dip"] is None and not st["dipWaitDone"]:
                if t - st["openedTs"] > p.dip_window_seconds:
                    st["dipWaitDone"] = True
                elif t > st["openedTs"] and prem <= st["dipTarget"]:
                    st["dip"] = _Sim(prem * st["fillRatio"], t, st["stopPoints"], p)
                    st["dipFilledAt"] = current.isoformat()
                    st["dipWaitDone"] = True
            elif st["dip"] is not None:
                st["dip"].step(t, prem, current)

        for tid in [k for k, st in self._tracked.items() if self._ready(st)]:
            events.append(self._row(self._tracked.pop(tid)))
            self._done.add(tid)
        return events

    @staticmethod
    def _ready(st: Mapping[str, Any]) -> bool:
        if st["actual"] is None:
            return False
        if not st["eligible"]:
            return True
        dip_done = st["dipWaitDone"] and (st["dip"] is None or st["dip"].exit is not None)
        return st["atSignal"].exit is not None and dip_done

    def _inr(self, st: Mapping[str, Any], pts: float) -> float:
        return round(pts * st["qty"], 2) if st["qty"] else 0.0

    def _row(self, st: dict[str, Any]) -> dict[str, Any]:
        row = {
            "event": "DIP_ENTRY_SHADOW", "lane": "dip_entry",
            "tradeId": st["tradeId"], "key": st["key"], "side": st["side"],
            "openedAt": st["openedAt"], "entryPremium": st["entryPremium"],
            "signalPremium": st["signalPremium"], "stopPoints": st["stopPoints"],
            "lots": st["lots"], "qty": st["qty"],
            "spikePct": st["spikePct"], "indexEfficiency": st["indexEfficiency"],
            "eligible": st["eligible"], "notEligibleReason": st["notEligibleReason"],
            "actual": st["actual"],
        }
        if not st["eligible"]:
            return row
        at_sig = dict(st["atSignal"].exit or {})
        at_sig["inr"] = self._inr(st, _num(at_sig.get("pts")))
        if st["dip"] is None:
            dip = {"reason": "no_dip_skipped", "pts": 0.0, "inr": 0.0}
        else:
            dip = {**(st["dip"].exit or {}), "filledAt": st.get("dipFilledAt")}
            dip["inr"] = self._inr(st, _num(dip.get("pts")))
        row.update({
            "dipTarget": st["dipTarget"], "atSignal": at_sig, "dip": dip,
            "deltaInr": round(_num(dip.get("inr")) - _num(at_sig.get("inr")), 2),
        })
        return row

    def flush(self) -> list[dict[str, Any]]:
        """Day end / replay end: close any open simulation at its last seen premium."""
        out = []
        for tid, st in list(self._tracked.items()):
            if st["actual"] is None:
                continue
            last = self._last.get(st["key"])
            if st["eligible"]:
                for sim in (st["atSignal"], st["dip"]):
                    if sim is not None and sim.exit is None:
                        sim.close("no_tape_last_price", last or sim.e, None)
                st["dipWaitDone"] = True
            out.append(self._row(st))
            self._done.add(tid)
            del self._tracked[tid]
        return out


def summarize(events: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    rows: list[Mapping[str, Any]] = []
    seen: set[str] = set()
    for e in events:  # first row per trade (a restart can re-log a trade without history)
        if e.get("event") != "DIP_ENTRY_SHADOW" or str(e.get("tradeId")) in seen:
            continue
        seen.add(str(e.get("tradeId")))
        rows.append(e)
    elig = [r for r in rows if r.get("eligible")]
    filled = [r for r in elig if (r.get("dip") or {}).get("reason") != "no_dip_skipped"]
    not_elig: dict[str, int] = {}
    for r in rows:
        if not r.get("eligible"):
            k = str(r.get("notEligibleReason"))
            not_elig[k] = not_elig.get(k, 0) + 1
    return {
        "trades": len(rows),
        "eligible": len(elig),
        "dipFilled": len(filled),
        "dipSkipped": len(elig) - len(filled),
        "actualInr": round(sum(_num((r.get("actual") or {}).get("inr")) for r in elig), 2),
        "atSignalInr": round(sum(_num((r.get("atSignal") or {}).get("inr")) for r in elig), 2),
        "dipInr": round(sum(_num((r.get("dip") or {}).get("inr")) for r in elig), 2),
        "deltaInr": round(sum(_num(r.get("deltaInr")) for r in elig), 2),
        "better": sum(1 for r in elig if _num(r.get("deltaInr")) > 0.5),
        "worse": sum(1 for r in elig if _num(r.get("deltaInr")) < -0.5),
        "notEligible": dict(sorted(not_elig.items())),
    }


def params_summary() -> dict[str, Any]:
    from app.config import get_settings

    p = DipEntryParams()
    return {
        "enabled": bool(getattr(get_settings(), "dip_entry_shadow_enabled", False)),
        "shadowOnly": True,
        "minSpikePct": p.min_spike_pct,
        "maxIndexEfficiency": p.max_index_efficiency,
        "dipPct": p.dip_pct,
        "dipWindowSeconds": p.dip_window_seconds,
    }


# ----------------------------------------------------------------- live wiring
_live: Optional[DipEntryShadow] = None


def observe_tape_batch(now: datetime, contracts: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Called after each archived premium-tape batch. Reads trader state; never writes it."""
    global _live
    from app.config import get_settings

    if not bool(getattr(get_settings(), "dip_entry_shadow_enabled", False)):
        return []
    from app.engines.auto_trader import get_state
    from app.engines.capital_allocator import get_lot_sizes

    lot_sizes = get_lot_sizes()
    state = get_state()
    open_trades = [trade_view(t, lot_sizes) for t in list(state.openPaperTrades or [])]
    closed = [trade_view(t, lot_sizes) for t in list(state.closedPaperTrades or [])]
    if _live is None:
        _live = DipEntryShadow()
    return _live.observe(now, list(contracts), open_trades, closed)
