"""Adaptive base detection (doc 2: adaptive_base_engine; doc 5).

A base is a recent stretch where the option premium stayed inside a band whose height adapts to
that strike's own volatility (``range_k`` x sigma over the base length, clipped to 3-12 %),
followed by a FRESH break above the band (``lift_k`` x the 60 s sigma, clipped to 3-10 %), not
a fixed 15-28 % expansion. Several base lengths (2 / 5 / 10 min) and gaps before now (30 / 60 /
120 s) are tried; the best-quality one wins.

Quality (0-100, doc 5 weights):
  compression      20  base range vs the range of the equal window before it
  acceptance       15  share of base prices in the upper three-quarters of the band
  defence          15  separate visits to the low zone (bottom 20 % of the band), 3 = full
  decline_slowing  15  how much the prior decline slowed inside the base
  volume           10  volume in the last 2 minutes vs the base minutes (0.5 when unknown)
  multi_strike     15  share of neighbouring same-side strikes also lifting (0.5 when unknown)
  breakout         10  speed of the break: 30 s return in sigma units (3 sigma = full)
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from statistics import median
from typing import Any, Optional

from app.engines.directional.params import DirectionalParams
from app.engines.directional.tick_store import Series

FRESH_S = 30.0          # the break must have happened within the last ~3 tape batches


def _clip(x: float, lo: float = 0.0, hi: float = 1.0) -> float:
    return max(lo, min(hi, x))


@dataclass
class Base:
    start: float
    end: float
    low: float
    high: float
    range_pct: float
    trigger: float
    lift_pct: float
    quality: float
    parts: dict[str, float] = field(default_factory=dict)

    def view(self) -> dict[str, Any]:
        return {
            "start": self.start,
            "end": self.end,
            "low": round(self.low, 2),
            "high": round(self.high, 2),
            "rangePct": round(self.range_pct * 100.0, 2),
            "trigger": round(self.trigger, 2),
            "liftPct": round(self.lift_pct * 100.0, 2),
            "quality": round(self.quality, 1),
            "parts": {k: round(v, 2) for k, v in self.parts.items()},
        }


def _visits(xs: list[float], lo: float, top: float) -> int:
    n, inside = 0, False
    for x in xs:
        now_in = x <= top
        if now_in and not inside:
            n += 1
        inside = now_in
    return n


def quality_parts(
    s: Series,
    t: float,
    ts: list[float],
    xs: list[float],
    lo: float,
    hi: float,
    length: float,
    p: DirectionalParams,
    multi_strike: Optional[float],
    minute_of: Any,
) -> dict[str, float]:
    rng = hi - lo
    parts: dict[str, float] = {}
    pts, pxs = s.window(ts[0] - length, ts[0])
    prior_rng = (max(pxs) - min(pxs)) if len(pxs) >= 3 else 0.0
    parts["compression"] = _clip(1.0 - rng / prior_rng) if prior_rng > 0 else 0.5
    parts["acceptance"] = (
        sum(1 for x in xs if x >= lo + 0.25 * rng) / len(xs) if rng > 0 else 1.0
    )
    parts["defence"] = _clip(_visits(xs, lo, lo + 0.2 * rng) / 3.0) if rng > 0 else 1.0
    if len(pxs) >= 3 and pxs[0] > 0 and pxs[-1] > 0:
        prior_drift = math.log(pxs[-1] / pxs[0])
        base_drift = math.log(xs[-1] / xs[0]) if xs[0] > 0 else 0.0
        if prior_drift < -0.02:
            parts["decline_slowing"] = 1.0 if base_drift >= 0 else _clip(1.0 - abs(base_drift) / abs(prior_drift))
        else:
            parts["decline_slowing"] = 0.5
    else:
        parts["decline_slowing"] = 0.5
    vol = 0.5
    if s.vol_minutes and minute_of is not None:
        m_now = minute_of(t)
        recent = s.minute_volumes(m_now - 1, m_now)
        base_v = s.minute_volumes(minute_of(ts[0]), minute_of(ts[-1]))
        base_v = [v for v in base_v if v > 0]
        if recent and base_v:
            r = (sum(recent) / len(recent)) / max(median(base_v), 1e-9)
            vol = _clip(r - 1.0)
    parts["volume"] = vol
    parts["multi_strike"] = 0.5 if multi_strike is None else _clip(multi_strike)
    z30 = s.z(t, 30.0, p.eps_option)
    parts["breakout"] = _clip((z30 or 0.0) / 3.0)
    return parts


def detect_base(
    s: Series,
    t: float,
    p: DirectionalParams,
    side: str,
    multi_strike: Optional[float] = None,
    minute_of: Any = None,
) -> Optional[Base]:
    """Best fresh base breakout on this strike at time t, or None."""
    px = s.last
    if px <= 0 or len(s.px) < 6:
        return None
    lift_min = p.side_value(side, "lift_min")
    lift = _clip(p.lift_k * s.sigma(60.0, p.eps_option), lift_min, max(lift_min, p.lift_max))
    # Cheap pre-check: no break is possible unless the price is lift above its recent low.
    if px < s.low_since(t - max(p.base_lengths_s) - max(p.base_gaps_s)) * (1.0 + lift):
        return None
    weights = dict(p.q_weights)
    best: Optional[Base] = None
    for length in p.base_lengths_s:
        max_rng = _clip(p.range_k * s.sigma(float(length), p.eps_option), p.range_min, p.range_max)
        for gap in p.base_gaps_s:
            end = t - gap
            ts, xs = s.window(end - length, end)
            if len(xs) < 3 or ts[-1] - ts[0] < p.base_min_coverage * length:
                continue
            lo, hi = min(xs), max(xs)
            if lo <= 0:
                continue
            rng = hi / lo - 1.0
            if rng > max_rng:
                continue
            trig = hi * (1.0 + lift)
            if px < trig:
                continue
            # Fresh: the first price at/above the trigger after the base is within FRESH_S.
            lts, lxs = s.window(end, t)
            first = next((a for a, x in zip(lts, lxs) if x >= trig), t)
            if t - first > FRESH_S:
                continue
            if lxs and min(lxs) < lo * (1.0 - rng):      # broke down below the base first
                continue
            parts = quality_parts(s, t, ts, xs, lo, hi, float(length), p, multi_strike, minute_of)
            q = sum(weights.get(k, 0.0) * v for k, v in parts.items())
            if best is None or q > best.quality:
                best = Base(ts[0], ts[-1], lo, hi, rng, trig, lift, q, parts)
    return best
