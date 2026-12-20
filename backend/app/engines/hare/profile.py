"""Volume-at-price profiles and zones for ONE contract (never mixed across contracts).

The profile only ever grows from finished bars, so a zone read at time t is built
from volume traded before t. Every decision logs a frozen copy of the zones it used
(``Zone.snapshot``), so later volume can never rewrite the evidence of an earlier
decision.

Bins are volatility-adjusted: width = max(bin_atr_mult × 1-min ATR, min_bin_pct % of
price). Nodes:

* HVN — local peaks whose robust z-score (median / MAD) ≥ ``hvn_z``; adjacent
  above-median bins merge into one zone.
* LVN — local minima below ``lvn_share`` × median between two heavier bins.
* POC / VAH / VAL — 70 % value area grown outward from the POC (configurable).
"""
from __future__ import annotations

import statistics
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Iterable, Optional

from app.engines.hare.bars import Bar


@dataclass
class Zone:
    kind: str                     # HVN | LVN
    lo: float
    hi: float
    volume: float
    buy: float = 0.0
    sell: float = 0.0
    prominence: float = 0.0       # robust z of the peak bin
    share: float = 0.0            # share of profile volume
    formed_at: Optional[datetime] = None
    last_interaction: Optional[datetime] = None
    tests: int = 0
    reaction_pct: float = 0.0     # best move away after a test, % of zone centre
    outcome: str = "untested"     # untested | acceptance | rejection | breakdown | failed_breakdown_reclaim
    valid: bool = True
    data_quality: str = ""
    _inside_run: int = 0
    _was_inside: bool = False
    _broken_at: Optional[datetime] = None
    _test_px: float = 0.0
    _bars_since_test: int = 99

    @property
    def center(self) -> float:
        return (self.lo + self.hi) / 2.0

    @property
    def width(self) -> float:
        return max(self.hi - self.lo, 1e-9)

    @property
    def delta(self) -> float:
        return self.buy - self.sell

    def quality(self) -> float:
        """0..1 zone quality: prominence, concentration, reaction, tests, data quality."""
        prom = min(max(self.prominence, 0.0), 3.0) / 3.0
        share = min(self.share / 0.25, 1.0)
        react = min(self.reaction_pct / 15.0, 1.0)
        tests = {0: 0.5, 1: 1.0, 2: 1.0, 3: 0.8}.get(self.tests, 0.5)
        dq = {"footprint": 1.0, "tape_volume": 0.6}.get(self.data_quality, 0.3)
        q = 0.35 * prom + 0.2 * share + 0.25 * react + 0.1 * tests + 0.1 * dq
        return round(q if self.valid else q * 0.3, 3)

    def snapshot(self) -> dict[str, Any]:
        return {
            "kind": self.kind, "lo": round(self.lo, 2), "hi": round(self.hi, 2),
            "center": round(self.center, 2), "volume": round(self.volume, 0),
            "buy": round(self.buy, 0), "sell": round(self.sell, 0), "delta": round(self.delta, 0),
            "prominence": round(self.prominence, 2), "share": round(self.share, 3),
            "tests": self.tests, "formedAt": self.formed_at.isoformat() if self.formed_at else None,
            "lastInteraction": self.last_interaction.isoformat() if self.last_interaction else None,
            "reactionPct": round(self.reaction_pct, 2), "outcome": self.outcome,
            "valid": self.valid, "dataQuality": self.data_quality, "quality": self.quality(),
        }


@dataclass
class ProfileStats:
    poc: float
    vah: float
    val: float
    bin_width: float
    total: float
    zones: list[Zone]


def _robust_z(values: list[float]) -> tuple[float, float]:
    med = statistics.median(values)
    mad = statistics.median([abs(v - med) for v in values]) or 0.0
    return med, (1.4826 * mad) or (med * 0.5 or 1.0)


class ContractProfile:
    def __init__(self, rolling_minutes: int = 60) -> None:
        self.levels: dict[float, list[float]] = {}          # price -> [buy, sell, unknown]
        self.bars: deque = deque(maxlen=400)                # finished bars, oldest first
        self.rolling_minutes = rolling_minutes
        self.zones: list[Zone] = []                         # persistent tracked zones
        self.footprint_bars = 0
        self.volume_bars = 0

    # -- building ---------------------------------------------------------------------------
    def add_bar(self, bar: Bar) -> None:
        for px, (b, s, u) in bar.levels.items():
            lv = self.levels.setdefault(px, [0.0, 0.0, 0.0])
            lv[0] += b
            lv[1] += s
            lv[2] += u
        self.bars.append(bar)
        if bar.footprint:
            self.footprint_bars += 1
        elif bar.volume_known:
            self.volume_bars += 1

    @property
    def data_quality(self) -> str:
        if self.footprint_bars and self.footprint_bars >= self.volume_bars:
            return "footprint"
        if self.volume_bars:
            return "tape_volume"
        return "price_only"

    def total_volume(self) -> float:
        return sum(sum(v) for v in self.levels.values())

    # -- statistics ---------------------------------------------------------------------------
    @staticmethod
    def _binned(levels: dict[float, list[float]], width: float) -> list[tuple[float, float, float, float]]:
        bins: dict[int, list[float]] = {}
        for px, (b, s, u) in levels.items():
            i = int(px // width)
            agg = bins.setdefault(i, [0.0, 0.0, 0.0])
            agg[0] += b
            agg[1] += s
            agg[2] += b + s + u
        if not bins:
            return []
        lo_i, hi_i = min(bins), max(bins)
        return [(i * width, bins.get(i, [0, 0, 0])[2], bins.get(i, [0, 0, 0])[0], bins.get(i, [0, 0, 0])[1])
                for i in range(lo_i, hi_i + 1)]

    def bin_width(self, atr: float, price: float, p: Any) -> float:
        return max(p.bin_atr_mult * max(atr, 0.0), price * p.min_bin_pct / 100.0, 0.05)

    def stats(self, atr: float, price: float, p: Any, levels: Optional[dict] = None) -> Optional[ProfileStats]:
        lv = self.levels if levels is None else levels
        width = self.bin_width(atr, price, p)
        rows = self._binned(lv, width)
        vols = [r[1] for r in rows]
        total = sum(vols)
        if total <= 0 or len(rows) < 3:
            return None
        poc_i = max(range(len(rows)), key=lambda i: vols[i])
        lo_i = hi_i = poc_i
        acc = vols[poc_i]
        while acc < p.value_area_pct * total and (lo_i > 0 or hi_i < len(rows) - 1):
            down = vols[lo_i - 1] if lo_i > 0 else -1.0
            up = vols[hi_i + 1] if hi_i < len(rows) - 1 else -1.0
            if up >= down:
                hi_i += 1
                acc += up
            else:
                lo_i -= 1
                acc += down
        nonzero = [v for v in vols if v > 0]
        med, scale = _robust_z(nonzero)
        zones: list[Zone] = []
        i = 0
        while i < len(rows):
            if vols[i] > med:
                j = i
                while j + 1 < len(rows) and vols[j + 1] > med:
                    j += 1
                seg = range(i, j + 1)
                peak = max(seg, key=lambda k: vols[k])
                z = (vols[peak] - med) / scale
                if z >= p.hvn_z:
                    zones.append(Zone(
                        kind="HVN", lo=rows[i][0], hi=rows[j][0] + width,
                        volume=sum(vols[k] for k in seg), buy=sum(rows[k][2] for k in seg),
                        sell=sum(rows[k][3] for k in seg), prominence=z,
                        share=sum(vols[k] for k in seg) / total, data_quality=self.data_quality,
                    ))
                i = j + 1
            else:
                i += 1
        for k in range(1, len(rows) - 1):
            if vols[k] < p.lvn_share * med and vols[k - 1] > vols[k] and vols[k + 1] > vols[k]:
                zones.append(Zone(kind="LVN", lo=rows[k][0], hi=rows[k][0] + width, volume=vols[k],
                                  share=vols[k] / total, data_quality=self.data_quality))
        return ProfileStats(
            poc=rows[poc_i][0] + width / 2.0, vah=rows[hi_i][0] + width, val=rows[lo_i][0],
            bin_width=width, total=total, zones=zones,
        )

    def rolling_levels(self, now: datetime) -> dict[float, list[float]]:
        out: dict[float, list[float]] = {}
        for bar in self.bars:
            if (now - bar.minute).total_seconds() <= self.rolling_minutes * 60:
                for px, v in bar.levels.items():
                    agg = out.setdefault(px, [0.0, 0.0, 0.0])
                    agg[0] += v[0]
                    agg[1] += v[1]
                    agg[2] += v[2]
        return out

    def anchored_levels(self, anchor: datetime) -> dict[float, list[float]]:
        out: dict[float, list[float]] = {}
        for bar in self.bars:
            if bar.minute >= anchor:
                for px, v in bar.levels.items():
                    agg = out.setdefault(px, [0.0, 0.0, 0.0])
                    agg[0] += v[0]
                    agg[1] += v[1]
                    agg[2] += v[2]
        return out

    # -- persistent zones -----------------------------------------------------------------------
    def refresh_zones(self, now: datetime, atr: float, price: float, p: Any) -> Optional[ProfileStats]:
        """Recompute HVN zones from volume so far and merge into the tracked set."""
        st = self.stats(atr, price, p)
        if st is None:
            return None
        for z in st.zones:
            if z.kind != "HVN":
                continue
            match = next((t for t in self.zones if t.valid and t.lo <= z.hi and z.lo <= t.hi), None)
            if match is None:
                z.formed_at = now
                self.zones.append(z)
            else:  # same node: update volume, keep identity / history
                match.lo, match.hi = min(match.lo, z.lo), max(match.hi, z.hi)
                if match.hi - match.lo > 3 * st.bin_width * (p.zone_merge_bins + 1):
                    match.lo, match.hi = z.lo, z.hi
                match.volume, match.buy, match.sell = z.volume, z.buy, z.sell
                match.prominence, match.share, match.data_quality = z.prominence, z.share, z.data_quality
        live = [z for z in self.zones if z.valid]
        self.zones = sorted(live, key=lambda z: z.lo)[-40:]
        return st

    def track(self, bar: Bar, buffer: float) -> None:
        """Update zone tests / outcomes with a finished bar (support view: below price)."""
        for z in self.zones:
            inside = bar.l <= z.hi and bar.h >= z.lo
            if inside and not z._was_inside:
                z.tests += 1
                z.last_interaction = bar.minute
                z._test_px = z.center
                z._bars_since_test = 0
            z._was_inside = inside
            if z._bars_since_test < 15:
                z._bars_since_test += 1
                if z._test_px > 0:
                    z.reaction_pct = max(z.reaction_pct, (bar.h - z.hi) / z._test_px * 100.0)
            if z.lo <= bar.c <= z.hi:
                z._inside_run += 1
                if z._inside_run >= 3:
                    z.outcome = "acceptance"
            else:
                z._inside_run = 0
            if bar.c < z.lo - buffer:
                if z.outcome != "breakdown":
                    z._broken_at = bar.minute
                z.outcome = "breakdown"
            elif z.outcome == "breakdown" and bar.c > z.lo and z._broken_at is not None:
                if (bar.minute - z._broken_at).total_seconds() <= 180:
                    z.outcome = "failed_breakdown_reclaim"
                else:
                    z.valid = False
            elif inside and bar.c > z.hi:
                z.outcome = "rejection"
            if z.outcome == "breakdown" and z._broken_at is not None and (bar.minute - z._broken_at).total_seconds() > 180:
                z.valid = False

    def support_zones(self, price: float) -> list[Zone]:
        return sorted([z for z in self.zones if z.valid and z.kind == "HVN" and z.lo <= price * 1.02],
                      key=lambda z: -z.hi)

    def zones_above(self, price: float) -> list[Zone]:
        return sorted([z for z in self.zones if z.valid and z.kind == "HVN" and z.lo > price], key=lambda z: z.lo)


def frozen(zones: Iterable[Zone]) -> list[dict[str, Any]]:
    return [z.snapshot() for z in zones]
