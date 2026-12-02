"""Steady-climb detector — SHADOW ONLY.

The explosion detector keys on 3–15 s premium velocity, so slow grinds (+40–60 % over
10–20 min, ~3 %/min) never register. Nov 25 – Dec 02 radar tape: 32 of 88 "perfect
moments" were never detected on any nearby strike, mostly SENSEX grinds.

This module watches the same premium-tape batches that ``record_market_observations``
archives and flags a contract when its premium has climbed steadily (efficient path,
higher lows, no single jump doing the work) while the index moves the same way.

It never places orders and never touches trading state. Each signal opens a *simulated*
position with fixed exits (planned-stop-style stop, trailing take-profit, time limit,
15:15 flat) so the daily shadow file shows what the lane would have done. The module is
pure: the same code runs live (fed per tape batch) and offline (fed from radar ZIPs).
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Iterable, Mapping, Optional
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")
STRIKE_STEP = {"NIFTY": 50.0, "SENSEX": 100.0, "BANKNIFTY": 100.0}


@dataclass(frozen=True)
class ClimbParams:
    # Detection
    window_seconds: float = 300.0
    min_rise_pct: float = 12.0
    bar_seconds: float = 30.0  # tape mixes REST/WS/tick sources; judge the climb on bars
    min_up_bar_share: float = 0.6  # share of rising bars inside the window
    max_jump_share: float = 0.5  # largest single bar may not do more than this share of the rise
    min_index_move_pct: float = 0.05  # index move in the trade's direction over the window
    max_off_session_low_pct: float = 80.0  # skip premiums already far above their day low
    itm_min_steps: float = -3.0
    itm_max_steps: float = 2.0
    premium_min: float = 15.0
    premium_max: float = 700.0
    start_hm: str = "09:15"  # shadow records the open too (live orders still start 10:00)
    end_hm: str = "14:45"
    cooldown_seconds: float = 600.0
    sample_seconds: float = 2.0
    # Simulated exits (shadow book only)
    stop_frac: float = 0.18
    stop_cap_points: float = 40.0
    stop_floor_points: float = 9.0
    trail_arm_pct: float = 20.0
    trail_keep: float = 0.5
    max_hold_seconds: float = 1800.0
    flat_hm: str = "15:15"
    slippage_frac: float = 0.005


def params_from_settings(settings: Any) -> ClimbParams:
    base = ClimbParams()
    kw = {}
    for field in base.__dataclass_fields__:
        attr = f"steady_climb_shadow_{field}"
        if hasattr(settings, attr):
            kw[field] = type(getattr(base, field))(getattr(settings, attr))
    return ClimbParams(**kw)


def _hm(ts: float) -> str:
    return datetime.fromtimestamp(ts, IST).strftime("%H:%M")


def _num(v: Any) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


class SteadyClimbShadow:
    """Feed tape batches in time order; returns SIGNAL / EXIT events (dicts)."""

    def __init__(self, params: Optional[ClimbParams] = None) -> None:
        self.p = params or ClimbParams()
        self._day: Optional[str] = None
        self._reset()

    def _reset(self) -> None:
        self._series: dict[str, deque] = {}
        self._session_low: dict[str, float] = {}
        self._spot: dict[str, deque] = {}
        self._last_sample: dict[str, float] = {}
        self._cooldown: dict[tuple[str, str], float] = {}
        self._open: dict[str, dict[str, Any]] = {}

    # ------------------------------------------------------------------ helpers
    def _price_at(self, dq: deque, t: float, tolerance: float = 90.0) -> Optional[float]:
        best = None
        for ts, v in dq:
            if ts <= t:
                best = (ts, v)
            else:
                break
        if best is None or t - best[0] > tolerance:
            return None
        return best[1]

    def _signal(self, key: str, sym: str, side: str, t: float, p: float) -> Optional[dict]:
        pr = self.p
        dq = self._series[key]
        p0 = self._price_at(dq, t - pr.window_seconds)
        if not p0 or p0 <= 0:
            return None
        rise = (p / p0 - 1.0) * 100.0
        if rise < pr.min_rise_pct:
            return None
        start = t - pr.window_seconds
        bars: dict[int, float] = {}
        for ts, v in dq:
            if ts >= start - 1e-6:
                bars[int((ts - start) // pr.bar_seconds)] = v  # last price per bar
        series = [p0] + [bars[i] for i in sorted(bars)]
        if len(series) < 5:
            return None
        steps = [b - a for a, b in zip(series, series[1:])]
        net = p - p0
        if net <= 0:
            return None
        up_share = sum(1 for x in steps if x > 0) / len(steps)
        if up_share < pr.min_up_bar_share:
            return None
        if max(steps) > pr.max_jump_share * net:
            return None
        half = len(series) // 2
        if not (min(series[half:]) > min(series[:half])):
            return None  # higher lows
        low = self._session_low.get(key, p)
        off_low = (p / low - 1.0) * 100.0 if low > 0 else 0.0
        if off_low > pr.max_off_session_low_pct:
            return None
        sdq = self._spot.get(sym)
        s1 = sdq[-1][1] if sdq else None
        s0 = self._price_at(sdq, t - pr.window_seconds) if sdq else None
        if not s0 or not s1:
            return None
        sign = 1.0 if side == "CALL" else -1.0
        idx_move = (s1 / s0 - 1.0) * 100.0 * sign
        if idx_move < pr.min_index_move_pct:
            return None
        return {
            "risePct": round(rise, 2),
            "upBarShare": round(up_share, 3),
            "maxStepShare": round(max(steps) / net, 3),
            "indexMovePct": round(idx_move, 3),
            "offSessionLowPct": round(off_low, 1),
        }

    def _stop_points(self, entry: float) -> float:
        pr = self.p
        return max(pr.stop_floor_points, min(pr.stop_cap_points, pr.stop_frac * entry))

    # --------------------------------------------------------------------- feed
    def observe(self, now: datetime, contracts: Iterable[Mapping[str, Any]]) -> list[dict]:
        pr = self.p
        current = now.astimezone(IST) if now.tzinfo else now.replace(tzinfo=IST)
        day = current.strftime("%Y-%m-%d")
        if day != self._day:
            self._day = day
            self._reset()
        t = current.timestamp()
        hm = current.strftime("%H:%M")
        events: list[dict] = []
        prices: dict[str, float] = {}

        for c in contracts:
            key = str(c.get("key") or "")
            sym = str(c.get("symbol") or "").upper()
            side = str(c.get("side") or "").upper()
            prem = _num(c.get("premium"))
            spot = _num(c.get("spot"))
            strike = _num(c.get("strike"))
            if not key or side not in ("CALL", "PUT") or prem <= 0:
                continue
            prices[key] = prem
            if spot > 0:
                sdq = self._spot.setdefault(sym, deque())
                if not sdq or t - sdq[-1][0] >= pr.sample_seconds:
                    sdq.append((t, spot))
                    while sdq and t - sdq[0][0] > pr.window_seconds + 600:
                        sdq.popleft()
            self._session_low[key] = min(self._session_low.get(key, prem), prem)
            last = self._last_sample.get(key)
            if last is not None and t - last < pr.sample_seconds:
                continue
            self._last_sample[key] = t
            dq = self._series.setdefault(key, deque())
            dq.append((t, prem))
            while dq and t - dq[0][0] > pr.window_seconds + 120:
                dq.popleft()

            # ---- detection
            if not (pr.start_hm <= hm <= pr.end_hm):
                continue
            if not (pr.premium_min <= prem <= pr.premium_max) or spot <= 0 or strike <= 0:
                continue
            step = STRIKE_STEP.get(sym, 50.0)
            itm = ((spot - strike) if side == "CALL" else (strike - spot)) / step
            if not (pr.itm_min_steps <= itm <= pr.itm_max_steps):
                continue
            if self._cooldown.get((sym, side), 0.0) > t or key in self._open:
                continue
            feats = self._signal(key, sym, side, t, prem)
            if not feats:
                continue
            entry = prem * (1.0 + pr.slippage_frac)
            stop = self._stop_points(entry)
            pos = {
                "key": key, "symbol": sym, "side": side, "strike": strike,
                "entryAt": current.isoformat(), "entryTs": t, "entryPremium": round(entry, 2),
                "stopPoints": round(stop, 2), "peak": entry, "itmSteps": round(itm, 2),
                **feats,
            }
            self._open[key] = pos
            self._cooldown[(sym, side)] = t + pr.max_hold_seconds + pr.cooldown_seconds
            events.append({"event": "SHADOW_SIGNAL", "lane": "steady_climb", **{
                k: v for k, v in pos.items() if k not in ("entryTs", "peak")
            }})

        # ---- simulated exits
        for key, pos in list(self._open.items()):
            prem = prices.get(key)
            if prem is None:
                if hm >= pr.flat_hm:
                    prem = pos.get("lastPremium")
                if prem is None:
                    continue
            pos["lastPremium"] = prem
            entry = pos["entryPremium"]
            pos["peak"] = max(pos["peak"], prem)
            reason = None
            if pos["peak"] >= entry * (1 + pr.trail_arm_pct / 100.0):
                floor = entry * (1 + pr.trail_keep * (pos["peak"] / entry - 1))
                if prem <= floor:
                    reason = "trail"
            if reason is None and t - pos["entryTs"] >= 10 and prem <= entry - pos["stopPoints"]:
                reason = "planned_stop"
            if reason is None and t - pos["entryTs"] >= pr.max_hold_seconds:
                reason = "time_limit"
            if reason is None and hm >= pr.flat_hm:
                reason = "session_flat"
            if reason is None:
                continue
            exit_px = prem * (1.0 - pr.slippage_frac)
            ret = exit_px / entry - 1.0
            # cooldown runs from the exit, not the entry
            self._cooldown[(pos["symbol"], pos["side"])] = t + pr.cooldown_seconds
            del self._open[key]
            events.append({
                "event": "SHADOW_EXIT", "lane": "steady_climb", "key": key,
                "symbol": pos["symbol"], "side": pos["side"], "strike": pos["strike"],
                "entryAt": pos["entryAt"], "exitAt": current.isoformat(),
                "entryPremium": entry, "exitPremium": round(exit_px, 2),
                "peakPremium": round(pos["peak"], 2), "returnPct": round(ret * 100.0, 2),
                "reason": reason,
            })
        return events


# ----------------------------------------------------------------- live wiring
_live: Optional[SteadyClimbShadow] = None


def observe_tape_batch(now: datetime, contracts: Iterable[Mapping[str, Any]]) -> list[dict]:
    """Called after each archived premium-tape batch. Shadow only; never raises upward."""
    global _live
    from app.config import get_settings

    settings = get_settings()
    if not bool(getattr(settings, "steady_climb_shadow_enabled", False)):
        return []
    if _live is None:
        _live = SteadyClimbShadow(params_from_settings(settings))
    return _live.observe(now, contracts)


def summarize(events: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    exits = [e for e in events if e.get("event") == "SHADOW_EXIT"]
    signals = [e for e in events if e.get("event") == "SHADOW_SIGNAL"]
    rets = [float(e.get("returnPct") or 0) for e in exits]
    wins = [r for r in rets if r > 0]
    losses = [r for r in rets if r <= 0]
    return {
        "signals": len(signals),
        "closed": len(exits),
        "wins": len(wins),
        "losses": len(losses),
        "winRatePct": round(len(wins) / len(exits) * 100.0, 1) if exits else 0.0,
        "avgReturnPct": round(sum(rets) / len(rets), 2) if rets else 0.0,
        "sumReturnPct": round(sum(rets), 2),
        "avgWinPct": round(sum(wins) / len(wins), 2) if wins else 0.0,
        "avgLossPct": round(sum(losses) / len(losses), 2) if losses else 0.0,
        "exitReasons": {
            r: sum(1 for e in exits if e.get("reason") == r)
            for r in sorted({str(e.get("reason")) for e in exits})
        },
    }
