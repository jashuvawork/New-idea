"""Underlying (index / futures) state and a causal session regime.

Spot comes from the premium tape (``spot`` on every contract). The index itself has no
traded volume, so any volume profile of the underlying is built ONLY from index FUTURES
rows (``futures_tape``), one profile per futures instrument key — a rollover starts a
new profile and the basis (futures − spot) is tracked. Without futures rows the spot
VWAP is a time-weighted average and is labelled ``TWAP_SPOT``.

``regime()`` uses only bars up to the call time; the final day type is never used.
"""
from __future__ import annotations

import math
import statistics
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, time
from typing import Any, Optional


@dataclass
class SpotBar:
    minute: datetime
    o: float
    h: float
    l: float
    c: float


@dataclass
class _Futures:
    instrument_key: str
    expiry: str = ""
    last_vol: Optional[float] = None
    pv: float = 0.0
    vol: float = 0.0
    levels: dict[float, float] = field(default_factory=dict)
    last_px: float = 0.0
    basis: Optional[float] = None
    bid_qty: float = 0.0
    ask_qty: float = 0.0


@dataclass
class UnderlyingState:
    symbol: str
    bars: deque = field(default_factory=lambda: deque(maxlen=400))
    cur: Optional[SpotBar] = None
    open: float = 0.0
    high: float = 0.0
    low: float = 0.0
    or_high: float = 0.0
    or_low: float = 0.0
    twap_sum: float = 0.0
    twap_n: int = 0
    prev_high: float = 0.0
    prev_low: float = 0.0
    prev_close: float = 0.0
    swing_highs: list = field(default_factory=list)   # (confirmed_at, price)
    swing_lows: list = field(default_factory=list)
    max_up_pct: float = 0.0
    max_down_pct: float = 0.0
    futures: dict[str, _Futures] = field(default_factory=dict)
    active_futures: str = ""
    expiry_day: bool = False

    # -- spot -------------------------------------------------------------------------------
    def on_spot(self, ts: datetime, spot: float) -> Optional[SpotBar]:
        if spot <= 0:
            return None
        m = ts.replace(second=0, microsecond=0)
        closed = None
        if self.cur is not None and self.cur.minute != m:
            if m < self.cur.minute:
                return None
            closed = self.cur
            self._close(closed)
            self.cur = None
        if self.cur is None:
            self.cur = SpotBar(m, spot, spot, spot, spot)
        self.cur.h, self.cur.l, self.cur.c = max(self.cur.h, spot), min(self.cur.l, spot), spot
        if self.open <= 0:
            self.open = self.high = self.low = spot
        self.high, self.low = max(self.high, spot), min(self.low, spot)
        if m.time() < time(9, 30):
            self.or_high = max(self.or_high, spot)
            self.or_low = min(self.or_low, spot) if self.or_low else spot
        self.twap_sum += spot
        self.twap_n += 1
        self.max_up_pct = max(self.max_up_pct, (self.high - self.open) / self.open * 100.0)
        self.max_down_pct = max(self.max_down_pct, (self.open - self.low) / self.open * 100.0)
        return closed

    def _close(self, bar: SpotBar) -> None:
        self.bars.append(bar)
        b5 = self.bars_n(5)
        if len(b5) >= 5:  # pivot confirmed two 5-min bars after it formed
            mid = b5[-3]
            if mid.h >= max(x.h for x in b5[-5:]):
                if not self.swing_highs or self.swing_highs[-1][1] != mid.h:
                    self.swing_highs.append((bar.minute, mid.h))
            if mid.l <= min(x.l for x in b5[-5:]):
                if not self.swing_lows or self.swing_lows[-1][1] != mid.l:
                    self.swing_lows.append((bar.minute, mid.l))
            self.swing_highs = self.swing_highs[-20:]
            self.swing_lows = self.swing_lows[-20:]

    def bars_n(self, n: int) -> list[SpotBar]:
        """Aggregate finished 1-min bars into n-minute bars (only complete buckets)."""
        out: list[SpotBar] = []
        cur: Optional[SpotBar] = None
        for b in self.bars:
            start = b.minute.replace(minute=(b.minute.minute // n) * n)
            if cur is None or cur.minute != start:
                if cur is not None:
                    out.append(cur)
                cur = SpotBar(start, b.o, b.h, b.l, b.c)
            else:
                cur.h, cur.l, cur.c = max(cur.h, b.h), min(cur.l, b.l), b.c
        if cur is not None and self.bars and (self.bars[-1].minute.minute % n) == n - 1:
            out.append(cur)
        return out

    @property
    def last(self) -> float:
        return self.cur.c if self.cur else (self.bars[-1].c if self.bars else 0.0)

    def vwap(self) -> tuple[float, str]:
        f = self.futures.get(self.active_futures)
        if f is not None and f.vol > 0 and f.basis is not None:
            return f.pv / f.vol - f.basis, "FUTURES_VWAP_LESS_BASIS"
        return (self.twap_sum / self.twap_n if self.twap_n else 0.0), "TWAP_SPOT"

    # -- futures ------------------------------------------------------------------------------
    def on_futures(self, row: dict[str, Any]) -> None:
        ik = str(row.get("instrumentKey") or "")
        px = float(row.get("ltp") or 0)
        if not ik or px <= 0:
            return
        f = self.futures.get(ik)
        if f is None:
            f = self.futures[ik] = _Futures(instrument_key=ik, expiry=str(row.get("expiry") or ""))
        self.active_futures = ik
        f.last_px = px
        f.bid_qty = float(row.get("totalBuyQty") or 0)
        f.ask_qty = float(row.get("totalSellQty") or 0)
        spot = float(row.get("spot") or self.last or 0)
        if spot > 0:
            f.basis = px - spot
        v = row.get("volume")
        if v is None:
            return
        v = float(v)
        if f.last_vol is None:
            f.last_vol = v
            return
        d = v - f.last_vol if v >= f.last_vol else v
        f.last_vol = v
        if d > 0:
            f.pv += px * d
            f.vol += d
            b = round(px / 5.0) * 5.0
            f.levels[b] = f.levels.get(b, 0.0) + d

    def futures_hvns(self) -> list[tuple[float, float]]:
        """Futures volume nodes mapped to SPOT price (minus basis): (price, volume)."""
        f = self.futures.get(self.active_futures)
        if f is None or not f.levels or f.basis is None:
            return []
        vals = list(f.levels.values())
        med = statistics.median(vals)
        return sorted((px - f.basis, v) for px, v in f.levels.items() if v >= 1.5 * med)

    # -- regime -------------------------------------------------------------------------------
    def regime(self) -> dict[str, Any]:
        bars = list(self.bars)
        if len(bars) < 15 or self.open <= 0:
            return {"label": "EARLY", "minutes": len(bars)}
        closes = [b.c for b in bars]
        last = closes[-1]
        path = sum(abs(b - a) for a, b in zip(closes, closes[1:])) or 1e-9
        eff = abs(last - self.open) / path
        move = (last - self.open) / self.open * 100.0
        rng = (self.high - self.low) / self.open * 100.0
        pos = (last - self.low) / (self.high - self.low) if self.high > self.low else 0.5
        rets = [math.log(b / a) for a, b in zip(closes, closes[1:]) if a > 0 and b > 0]
        rv = (statistics.pstdev(rets) * math.sqrt(375) * 100.0) if len(rets) > 5 else 0.0
        label = "RANGE"
        reversal = (self.max_up_pct >= 0.35 and move <= -0.05) or (self.max_down_pct >= 0.35 and move >= 0.05)
        if rng < 0.30 and eff < 0.35:
            label = "LOW_VOL_COMPRESSION"
        elif reversal:
            label = "REVERSAL"
        elif eff >= 0.5 and abs(move) >= 0.6:
            label = "MOMENTUM_RALLY" if move > 0 else "MOMENTUM_SELLOFF"
        elif eff >= 0.3 and abs(move) >= 0.3:
            label = "BULL_TREND" if move > 0 else "BEAR_TREND"
        elif rng >= 1.2 and eff < 0.3:
            label = "HIGH_VOL_EXPANSION"
        elif eff < 0.12:
            label = "CHOP"
        if self.expiry_day and label in ("CHOP", "REVERSAL", "HIGH_VOL_EXPANSION"):
            label = "EXPIRY_WORST"
        return {
            "label": label, "expiry": self.expiry_day, "movePct": round(move, 3),
            "rangePct": round(rng, 3), "efficiency": round(eff, 3), "position": round(pos, 3),
            "realizedVolPct": round(rv, 2), "minutes": len(bars),
        }

    def trend_side(self) -> str:
        r = self.regime()["label"]
        if r in ("BULL_TREND", "MOMENTUM_RALLY"):
            return "CALL"
        if r in ("BEAR_TREND", "MOMENTUM_SELLOFF"):
            return "PUT"
        return ""

    # -- alignment for a long CE / long PE ------------------------------------------------------
    def alignment(self, side: str) -> dict[str, Any]:
        """How well the underlying supports buying this side now (0..1) with evidence.

        CE wants the index reclaiming from support; PE wants it rejecting from resistance.
        Same code, mirrored sign.
        """
        bars = list(self.bars)[-6:]
        if len(bars) < 4 or self.open <= 0:
            return {"score": 0.5, "known": False}
        sgn = 1.0 if side == "CALL" else -1.0
        mom3 = sgn * (bars[-1].c - bars[-4].c) / bars[-4].c * 100.0
        last_bar_dir = sgn * (bars[-1].c - bars[-1].o)
        extreme = self.low if side == "CALL" else self.high
        near_extreme_pct = abs(self.last - extreme) / self.open * 100.0
        levels = self.key_levels()
        ref = levels["supports"] if side == "CALL" else levels["resistances"]
        near_level = min((abs(self.last - x) / self.open * 100.0 for x in ref), default=9.9)
        reclaim = sgn * (bars[-1].c - (bars[-2].h if side == "CALL" else bars[-2].l)) > 0
        trend = self.trend_side()
        score = 0.5
        score += 0.2 if mom3 > 0.03 else (-0.25 if mom3 < -0.08 else 0.0)
        score += 0.1 if last_bar_dir > 0 else -0.05
        score += 0.1 if reclaim else 0.0
        score += 0.1 if min(near_extreme_pct, near_level) <= 0.15 else 0.0
        if trend and trend != side:
            score -= 0.15
        elif trend == side:
            score += 0.05
        return {
            "score": round(min(max(score, 0.0), 1.0), 3), "known": True, "mom3Pct": round(mom3, 3),
            "reclaim": reclaim, "nearLevelPct": round(near_level, 3),
            "nearExtremePct": round(near_extreme_pct, 3), "trendSide": trend,
        }

    def key_levels(self) -> dict[str, list[float]]:
        vw, _ = self.vwap()
        sup = [x for x in (self.low, self.or_low, self.prev_low, self.prev_close, vw) if x > 0 and x <= self.last]
        res = [x for x in (self.high, self.or_high, self.prev_high, self.prev_close, vw) if x > 0 and x >= self.last]
        sup += [p for _, p in self.swing_lows if p <= self.last]
        res += [p for _, p in self.swing_highs if p >= self.last]
        for px, _v in self.futures_hvns():
            (sup if px <= self.last else res).append(px)
        return {"supports": sup, "resistances": res}
