"""Context-aware exit — SHADOW ONLY.

The live exit stack picks its exit style from the trade type (e.g. max-profit "mega" ladder
with a +727 pt projection), not from where the option is in its own day. Dec 02 NIFTY
25550 PE: bought 154.7 at 12:54 *inside* the afternoon 130–165 range after a 57→205 morning
run and an 11:45 double top; best print 166.75 = the range top; the mega ladder never
armed (best < +28) and the trade drifted for hours.

This module classifies each open trade at entry from the option's own day so far and,
for two contexts, adds one extra exit on top of the existing ones:

* RANGE — the day already ran ≥ +80 %, entry ≥ 15 % below the day high, ≥ 30 min after it:
  take profit near the top of the last hour's range (at least +5 %).
* LATE  — entry ≥ +80 % above the day low and within 15 % of the day high: +10 % target,
  trail keeping half the gain once +6 %.
* FRESH — anything else: no change (shadow exit == actual exit).

The trade's planned stop applies in every mode. The shadow exit is the FIRST of its own
trigger and the real exit, so it only ever adds exits — exactly what it would be if it were
switched on later. It never places orders and never writes trading state; it reads open /
closed trades and records SHADOW_EXIT_COMPARE rows (shadow vs actual) to its own file.

WIDE trail (lane ``wide_trail``, ``WideTrailShadow``) — a REPLACEMENT exit, not an extra one:
it keeps following the option after the real exit until its own exit fires. Dec 03 SENSEX
83500 PE ran 165 → 290 → 227 → 436; "keep half the gain" trails sell the 227 dip. Rules:
planned stop until +20 %; then exit when the premium falls below entry + ⅓ of the best gain;
90-min limit; 15:15 flat. Tape replay (45 trades, ₹18k each): Nov 02–20 +₹57.0k vs real
exits +₹21.5k, Nov 23–Dec 02 −₹9.1k vs −₹2.8k, Dec 03 +₹31.8k vs −₹6.4k — not proven in
both halves, so evidence only. Rows: SHADOW_WIDE_EXIT_COMPARE in the same file.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Iterable, Mapping, Optional
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")


@dataclass(frozen=True)
class ShadowExitParams:
    range_min_day_run: float = 1.8  # day high / day low before entry
    range_max_frac_of_high: float = 0.85  # entry at least 15 % below day high
    range_min_minutes_after_high: float = 30.0
    range_lookback_minutes: float = 60.0
    range_top_haircut: float = 0.99  # exit just under the range top
    range_min_target_pct: float = 5.0
    late_min_off_low: float = 1.8  # entry ≥ +80 % above day low
    late_min_frac_of_high: float = 0.85  # and within 15 % of the day high
    late_target_pct: float = 10.0
    late_trail_arm_pct: float = 6.0
    late_trail_keep: float = 0.5
    fallback_stop_frac: float = 0.18
    slippage_frac: float = 0.005
    sample_seconds: float = 15.0  # 60-min range needs no finer history (~1.3 ms/batch, ~7 MB)


@dataclass(frozen=True)
class WideTrailParams:
    arm_pct: float = 20.0  # trail arms once the premium is +20 % above entry
    keep_frac: float = 1.0 / 3.0  # then exit below entry + ⅓ of the best gain
    max_hold_seconds: float = 5400.0  # 90 min
    flat_hm: str = "15:15"
    min_stop_hold_seconds: float = 10.0
    fallback_stop_frac: float = 0.18
    slippage_frac: float = 0.005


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


def trade_key(trade: Mapping[str, Any]) -> str:
    side = trade.get("side")
    side = getattr(side, "value", side)
    return f"{str(trade.get('symbol') or '').upper()}:{str(side).upper()}:{int(_num(trade.get('strike')))}"


def trade_view(trade: Any) -> dict[str, Any]:
    """Plain-dict view of a PaperTrade (or dict) with only the fields this module reads."""
    get = trade.get if isinstance(trade, Mapping) else (lambda k, d=None: getattr(trade, k, d))
    ctx = get("entryContext") or {}
    plan = ctx.get("exitPlan") or {} if isinstance(ctx, Mapping) else {}
    side = get("side")
    return {
        "id": str(get("id") or ""),
        "symbol": get("symbol"),
        "side": getattr(side, "value", side),
        "strike": get("strike"),
        "entryPremium": _num(get("entryPremium")),
        "openedAt": get("openedAt"),
        "closedAt": get("closedAt"),
        "status": get("status"),
        "exitReason": get("exitReason"),
        "pnlPoints": _num(get("pnlPoints")),
        "currentPremium": _num(get("currentPremium")),
        "stopPoints": _num(plan.get("stopPoints")) if isinstance(plan, Mapping) else 0.0,
    }


class ShadowExit:
    """Feed tape batches plus the bot's open/closed trades; returns SHADOW_EXIT_COMPARE rows."""

    def __init__(self, params: Optional[ShadowExitParams] = None) -> None:
        self.p = params or ShadowExitParams()
        self._day: Optional[str] = None
        self._reset()

    def _reset(self) -> None:
        self._low: dict[str, float] = {}
        self._high: dict[str, tuple[float, float]] = {}  # key -> (high, ts)
        self._recent: dict[str, deque] = {}
        self._last_sample: dict[str, float] = {}
        self._tracked: dict[str, dict[str, Any]] = {}
        self._done: set[str] = set()

    # ------------------------------------------------------------- day stats
    def _update(self, key: str, t: float, prem: float) -> None:
        self._low[key] = min(self._low.get(key, prem), prem)
        hi = self._high.get(key)
        if hi is None or prem > hi[0]:
            self._high[key] = (prem, t)
        last = self._last_sample.get(key)
        if last is None or t - last >= self.p.sample_seconds:
            self._last_sample[key] = t
            dq = self._recent.setdefault(key, deque())
            dq.append((t, prem))
            horizon = self.p.range_lookback_minutes * 60 + 60
            while dq and t - dq[0][0] > horizon:
                dq.popleft()

    def classify(self, key: str, entry: float, t: float) -> dict[str, Any]:
        """Context at entry from the option's own day so far (causal)."""
        p = self.p
        low = self._low.get(key, entry)
        high, high_ts = self._high.get(key, (entry, t))
        mins_after_high = (t - high_ts) / 60.0
        feats = {
            "dayLow": round(low, 2),
            "dayHigh": round(high, 2),
            "minutesAfterDayHigh": round(mins_after_high, 1),
            "entryOffLowPct": round((entry / low - 1) * 100, 1) if low > 0 else None,
            "entryBelowHighPct": round((1 - entry / high) * 100, 1) if high > 0 else None,
        }
        if (
            low > 0
            and high / low >= p.range_min_day_run
            and entry <= high * p.range_max_frac_of_high
            and mins_after_high >= p.range_min_minutes_after_high
        ):
            look = [v for ts, v in self._recent.get(key, ()) if t - ts <= p.range_lookback_minutes * 60]
            top = max(look) if look else entry
            target = max(top * p.range_top_haircut, entry * (1 + p.range_min_target_pct / 100))
            return {"mode": "RANGE", "targetPremium": round(target, 2), "rangeTop": round(top, 2), **feats}
        if low > 0 and entry >= low * p.late_min_off_low and entry >= high * p.late_min_frac_of_high:
            return {
                "mode": "LATE",
                "targetPremium": round(entry * (1 + p.late_target_pct / 100), 2),
                **feats,
            }
        return {"mode": "FRESH", **feats}

    # ------------------------------------------------------------------ feed
    def observe(
        self,
        now: datetime,
        contracts: Iterable[Mapping[str, Any]],
        open_trades: Iterable[Mapping[str, Any]] = (),
        closed_trades: Iterable[Mapping[str, Any]] = (),
    ) -> list[dict[str, Any]]:
        current = now.astimezone(IST) if now.tzinfo else now.replace(tzinfo=IST)
        day = current.strftime("%Y-%m-%d")
        if day != self._day:
            self._day = day
            self._reset()
        t = current.timestamp()
        prices: dict[str, float] = {}
        for c in contracts:
            key = str(c.get("key") or "")
            prem = _num(c.get("premium"))
            if key and prem > 0:
                prices[key] = prem
                self._update(key, t, prem)

        # start tracking newly seen open trades (context = day so far, at first sight)
        for tr in open_trades:
            tid = str(tr.get("id") or "")
            if not tid or tid in self._tracked or tid in self._done:
                continue
            opened = _aware(tr.get("openedAt"))
            if opened is None or opened.strftime("%Y-%m-%d") != day or opened > current:
                continue
            entry = _num(tr.get("entryPremium"))
            if entry <= 0:
                continue
            key = trade_key(tr)
            stop = _num(tr.get("stopPoints")) or max(9.0, min(40.0, self.p.fallback_stop_frac * entry))
            ctx = self.classify(key, entry, opened.timestamp())
            self._tracked[tid] = {
                "tradeId": tid, "key": key, "entryPremium": entry,
                "openedAt": opened.isoformat(), "stopPoints": round(stop, 2),
                "context": ctx, "peak": entry, "shadow": None,
            }

        # simulate the extra exit for RANGE / LATE trades
        for tid, st in self._tracked.items():
            if st["shadow"] is not None or st["context"]["mode"] == "FRESH":
                continue
            prem = prices.get(st["key"])
            if prem is None:
                continue
            e = st["entryPremium"]
            st["peak"] = max(st["peak"], prem)
            ctx = st["context"]
            reason = None
            if prem >= ctx["targetPremium"]:
                reason = "range_top_tp" if ctx["mode"] == "RANGE" else "late_tp"
            elif ctx["mode"] == "LATE" and st["peak"] >= e * (1 + self.p.late_trail_arm_pct / 100):
                if prem <= e * (1 + self.p.late_trail_keep * (st["peak"] / e - 1)):
                    reason = "late_trail"
            if reason is None and prem <= e - st["stopPoints"]:
                reason = "planned_stop"
            # No session_flat here: the live book already force-flattens at 15:15, so the
            # shadow only adds its own mode exits (+ the planned stop) on top of it.
            if reason:
                px = prem * (1 - self.p.slippage_frac)
                st["shadow"] = {"reason": reason, "at": current.isoformat(), "premium": round(px, 2), "pts": round(px - e, 2)}

        # close out against the real exit
        events: list[dict[str, Any]] = []
        for tr in closed_trades:
            tid = str(tr.get("id") or "")
            st = self._tracked.get(tid)
            if st is None:
                continue
            events.append(self._compare(st, tr))
            self._done.add(tid)
            del self._tracked[tid]
        return events

    def _compare(self, st: dict[str, Any], tr: Mapping[str, Any]) -> dict[str, Any]:
        actual_pts = _num(tr.get("pnlPoints"))
        closed = _aware(tr.get("closedAt"))
        actual = {"reason": tr.get("exitReason"), "at": closed.isoformat() if closed else None, "pts": round(actual_pts, 2)}
        shadow = st["shadow"]
        # The shadow only ADDS exits: whichever came first wins.
        if shadow is None or (closed and _aware(shadow["at"]) and _aware(shadow["at"]) >= closed):
            shadow = {**actual, "reason": f"same_as_actual:{actual['reason']}"}
        return {
            "event": "SHADOW_EXIT_COMPARE", "lane": "context_exit",
            "tradeId": st["tradeId"], "key": st["key"], "entryPremium": st["entryPremium"],
            "openedAt": st["openedAt"], "stopPoints": st["stopPoints"],
            "mode": st["context"]["mode"], "context": st["context"],
            "shadow": shadow, "actual": actual,
            "deltaPts": round(_num(shadow.get("pts")) - actual_pts, 2),
        }

    def finish(self, closed_trades: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
        """Replay helper: compare any still-tracked trades against their recorded closes."""
        by_id = {str(t.get("id")): t for t in closed_trades}
        out = []
        for tid in list(self._tracked):
            if tid in by_id:
                out.append(self._compare(self._tracked.pop(tid), by_id[tid]))
                self._done.add(tid)
        return out


class WideTrailShadow:
    """Replacement-exit shadow: follows each real trade from its entry to the WIDE exit,
    even after the real trade has closed; emits SHADOW_WIDE_EXIT_COMPARE once both exist."""

    def __init__(self, params: Optional[WideTrailParams] = None) -> None:
        self.p = params or WideTrailParams()
        self._day: Optional[str] = None
        self._reset()

    def _reset(self) -> None:
        self._tracked: dict[str, dict[str, Any]] = {}
        self._done: set[str] = set()

    def _exit(self, st: dict[str, Any], reason: str, prem: float, current: datetime) -> None:
        px = prem * (1 - self.p.slippage_frac)
        e = st["entryPremium"]
        st["shadow"] = {
            "reason": reason, "at": current.isoformat(), "premium": round(px, 2),
            "pts": round(px - e, 2), "peakPremium": round(st["peak"], 2),
        }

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
        hm = current.strftime("%H:%M")
        prices = {str(c.get("key") or ""): _num(c.get("premium")) for c in contracts if _num(c.get("premium")) > 0}

        for tr in list(open_trades) + list(closed_trades):
            tid = str(tr.get("id") or "")
            if not tid or tid in self._tracked or tid in self._done:
                continue
            opened = _aware(tr.get("openedAt"))
            if opened is None or opened.strftime("%Y-%m-%d") != day or opened > current:
                continue
            e = _num(tr.get("entryPremium"))
            if e <= 0:
                continue
            stop = _num(tr.get("stopPoints")) or max(9.0, min(40.0, p.fallback_stop_frac * e))
            self._tracked[tid] = {
                "tradeId": tid, "key": trade_key(tr), "entryPremium": e,
                "openedAt": opened.isoformat(), "openedTs": opened.timestamp(),
                "stopPoints": round(stop, 2), "peak": e, "last": e, "shadow": None, "actual": None,
            }

        for tr in closed_trades:
            st = self._tracked.get(str(tr.get("id") or ""))
            if st is not None and st["actual"] is None and tr.get("closedAt"):
                closed = _aware(tr.get("closedAt"))
                st["actual"] = {
                    "reason": tr.get("exitReason"),
                    "at": closed.isoformat() if closed else None,
                    "pts": round(_num(tr.get("pnlPoints")), 2),
                }

        for st in self._tracked.values():
            if st["shadow"] is not None:
                continue
            prem = prices.get(st["key"])
            if prem is None:
                continue
            e = st["entryPremium"]
            st["last"] = prem
            st["peak"] = max(st["peak"], prem)
            held = t - st["openedTs"]
            armed = st["peak"] >= e * (1 + p.arm_pct / 100)
            if armed and prem <= e * (1 + p.keep_frac * (st["peak"] / e - 1)):
                self._exit(st, "wide_trail", prem, current)
            elif not armed and held >= p.min_stop_hold_seconds and prem <= e - st["stopPoints"]:
                self._exit(st, "planned_stop", prem, current)
            elif held >= p.max_hold_seconds:
                self._exit(st, "time_limit", prem, current)
            elif hm >= p.flat_hm:
                self._exit(st, "session_flat", prem, current)

        for tid in [k for k, st in self._tracked.items() if st["shadow"] and st["actual"]]:
            events.append(self._compare(self._tracked.pop(tid)))
            self._done.add(tid)
        return events

    def _compare(self, st: dict[str, Any]) -> dict[str, Any]:
        shadow, actual = st["shadow"], st["actual"] or {"reason": None, "at": None, "pts": 0.0}
        return {
            "event": "SHADOW_WIDE_EXIT_COMPARE", "lane": "wide_trail",
            "tradeId": st["tradeId"], "key": st["key"], "entryPremium": st["entryPremium"],
            "openedAt": st["openedAt"], "stopPoints": st["stopPoints"],
            "shadow": shadow, "actual": actual,
            "deltaPts": round(_num(shadow.get("pts")) - _num(actual.get("pts")), 2),
        }

    def flush(self) -> list[dict[str, Any]]:
        """Day end / replay end: close any open shadow at its last seen premium."""
        out = []
        for tid, st in list(self._tracked.items()):
            if st["actual"] is None:
                continue
            if st["shadow"] is None:
                px = st["last"] * (1 - self.p.slippage_frac)
                st["shadow"] = {"reason": "no_tape_last_price", "at": None, "premium": round(px, 2),
                                "pts": round(px - st["entryPremium"], 2), "peakPremium": round(st["peak"], 2)}
            out.append(self._compare(st))
            self._done.add(tid)
            del self._tracked[tid]
        return out


def summarize_wide(events: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    rows = [e for e in events if e.get("event") == "SHADOW_WIDE_EXIT_COMPARE"]
    return {
        "trades": len(rows),
        "shadowPts": round(sum(_num((r.get("shadow") or {}).get("pts")) for r in rows), 2),
        "actualPts": round(sum(_num((r.get("actual") or {}).get("pts")) for r in rows), 2),
        "deltaPtsTotal": round(sum(_num(r.get("deltaPts")) for r in rows), 2),
        "better": sum(1 for r in rows if _num(r.get("deltaPts")) > 0.05),
        "worse": sum(1 for r in rows if _num(r.get("deltaPts")) < -0.05),
        "exitReasons": dict(sorted(
            (k, sum(1 for r in rows if (r.get("shadow") or {}).get("reason") == k))
            for k in {str((r.get("shadow") or {}).get("reason")) for r in rows}
        )),
    }


def summarize(events: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    events = list(events)
    rows = [e for e in events if e.get("event") == "SHADOW_EXIT_COMPARE"]
    by_mode: dict[str, dict[str, Any]] = {}
    for mode in ("RANGE", "LATE", "FRESH"):
        sub = [r for r in rows if r.get("mode") == mode]
        by_mode[mode] = {
            "trades": len(sub),
            "changed": sum(1 for r in sub if abs(_num(r.get("deltaPts"))) > 0.05),
            "deltaPts": round(sum(_num(r.get("deltaPts")) for r in sub), 2),
            "better": sum(1 for r in sub if _num(r.get("deltaPts")) > 0.05),
            "worse": sum(1 for r in sub if _num(r.get("deltaPts")) < -0.05),
        }
    return {
        "trades": len(rows),
        "deltaPtsTotal": round(sum(_num(r.get("deltaPts")) for r in rows), 2),
        "byMode": by_mode,
        "wideTrail": summarize_wide(events),
    }


# ----------------------------------------------------------------- live wiring
_live: Optional[ShadowExit] = None
_live_wide: Optional[WideTrailShadow] = None


def observe_tape_batch(now: datetime, contracts: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Called after each archived premium-tape batch. Reads trader state; never writes it."""
    global _live, _live_wide
    from app.config import get_settings

    settings = get_settings()
    context_on = bool(getattr(settings, "shadow_exit_enabled", False))
    wide_on = bool(getattr(settings, "shadow_wide_exit_enabled", False))
    if not context_on and not wide_on:
        return []
    from app.engines.auto_trader import get_state

    state = get_state()
    open_trades = [trade_view(t) for t in list(state.openPaperTrades or [])]
    closed = [trade_view(t) for t in list(state.closedPaperTrades or [])]
    contracts = list(contracts)
    events: list[dict[str, Any]] = []
    if context_on:
        if _live is None:
            _live = ShadowExit()
        events += _live.observe(now, contracts, open_trades, closed)
    if wide_on:
        if _live_wide is None:
            _live_wide = WideTrailShadow()
        events += _live_wide.observe(now, contracts, open_trades, closed)
    return events
