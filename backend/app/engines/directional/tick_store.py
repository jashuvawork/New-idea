"""Directional tick store: synchronized rolling price history (doc 2: directional_tick_store).

Fixed-age rolling buffers with incremental volatility, so nothing is recalculated over the whole
session on each batch. One ``Series`` per index spot and per tracked option strike.
"""

from __future__ import annotations

import math
from bisect import bisect_right
from typing import Optional


class Series:
    """(epoch s, price) samples kept for ``max_age`` seconds, plus an EWMA of the per-second
    variance of log steps (half-life ``half_life`` s) and a per-minute volume tape."""

    __slots__ = (
        "ts", "px", "max_age", "half_life", "var", "n", "last_change_ts",
        "vol_last", "vol_min", "vol_minutes",
    )

    def __init__(self, max_age: float, half_life: float) -> None:
        self.ts: list[float] = []
        self.px: list[float] = []
        self.max_age = float(max_age)
        self.half_life = float(half_life)
        self.var = 0.0
        self.n = 0
        self.last_change_ts = 0.0
        self.vol_last: Optional[float] = None
        self.vol_min: Optional[int] = None
        self.vol_minutes: list[tuple[int, float]] = []   # (minute of day, volume traded in it)

    # ------------------------------------------------------------------ updates
    def add(self, t: float, px: float) -> None:
        if px <= 0:
            return
        if self.ts and t <= self.ts[-1]:
            return
        if self.px:
            prev, dt = self.px[-1], t - self.ts[-1]
            if px != prev:
                self.last_change_ts = t
            r = math.log(px / prev)
            v = r * r / max(dt, 1e-6)
            a = 1.0 - 0.5 ** (dt / self.half_life)
            self.var = v if self.n == 0 else (1.0 - a) * self.var + a * v
            self.n += 1
        else:
            self.last_change_ts = t
        self.ts.append(t)
        self.px.append(px)
        cut = bisect_right(self.ts, t - self.max_age)
        if cut > 64:                 # trim in chunks: amortised O(1)
            del self.ts[:cut]
            del self.px[:cut]

    def add_volume(self, t: float, cum: float, minute: int) -> None:
        """Cumulative day volume -> volume traded per minute (never negative)."""
        if cum is None or cum <= 0:
            return
        if self.vol_last is not None:
            d = max(0.0, cum - self.vol_last)
            if self.vol_minutes and self.vol_minutes[-1][0] == minute:
                self.vol_minutes[-1] = (minute, self.vol_minutes[-1][1] + d)
            else:
                self.vol_minutes.append((minute, d))
                if len(self.vol_minutes) > 60:
                    del self.vol_minutes[:-60]
        self.vol_last = cum

    # ------------------------------------------------------------------ reads
    @property
    def last(self) -> float:
        return self.px[-1] if self.px else 0.0

    @property
    def last_ts(self) -> float:
        return self.ts[-1] if self.ts else 0.0

    def ago(self, t: float, secs: float, slack: float = 30.0) -> float:
        """Price at or just before ``t - secs`` (0 when there is none within ``slack`` s)."""
        target = t - secs
        i = bisect_right(self.ts, target) - 1
        if i < 0 or target - self.ts[i] > slack:
            return 0.0
        return self.px[i]

    def ret(self, t: float, secs: float) -> Optional[float]:
        p0 = self.ago(t, secs)
        if p0 <= 0 or not self.px:
            return None
        return math.log(self.px[-1] / p0)

    def sigma(self, secs: float, eps: float) -> float:
        """Expected log-move over ``secs`` (sqrt-time scaling of the per-second variance)."""
        return max(math.sqrt(max(self.var, 0.0) * secs), eps * math.sqrt(secs))

    def z(self, t: float, secs: float, eps: float) -> Optional[float]:
        r = self.ret(t, secs)
        if r is None:
            return None
        return r / self.sigma(secs, eps)

    def window(self, t0: float, t1: float) -> tuple[list[float], list[float]]:
        i, j = bisect_right(self.ts, t0 - 1e-9), bisect_right(self.ts, t1)
        return self.ts[i:j], self.px[i:j]

    def high_since(self, t0: float) -> float:
        i = bisect_right(self.ts, t0 - 1e-9)
        return max(self.px[i:]) if i < len(self.px) else 0.0

    def low_since(self, t0: float) -> float:
        i = bisect_right(self.ts, t0 - 1e-9)
        return min(self.px[i:]) if i < len(self.px) else 0.0

    def minute_volumes(self, m0: int, m1: int) -> list[float]:
        return [v for m, v in self.vol_minutes if m0 <= m <= m1]
