"""Heavy-absorption detection on an option premium (both CE and PE are bought, so the
bullish case — sellers absorbed at the premium's support — is the entry signal for both
sides; the bearish case — buyers absorbed at the premium's high — is used for exits).

Evidence tiers (never presented as exchange-confirmed aggressor data — Upstox does not
publish the aggressor side):

* ``TICK_RULE_WITH_DEPTH_ESTIMATE`` footprint (tick-rule buy/sell) + sampled book depth
* ``TICK_RULE_ESTIMATE``            footprint only
* ``PRICE_VOLUME_PROXY``            tape price + aggregate volume (weak proxy)

All measurements are normalised per contract with rolling robust statistics: volume as
a percentile of this contract's own recent windows (tape volume uses 3-bar windows
because it updates every ~1–2 min), displacement in units of this contract's 1-min ATR.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Optional, Sequence

from app.engines.hare.bars import Bar

TIER_DEPTH = "TICK_RULE_WITH_DEPTH_ESTIMATE"
TIER_TICK = "TICK_RULE_ESTIMATE"
TIER_PROXY = "PRICE_VOLUME_PROXY"
TIER_RANK = {TIER_PROXY: 1, TIER_TICK: 2, TIER_DEPTH: 3}


@dataclass
class AbsorptionRead:
    direction: str                  # BULLISH (sellers absorbed) | BEARISH (buyers absorbed)
    tier: str
    strength: float                 # 0..1
    at: Any
    price: float
    features: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {"direction": self.direction, "tier": self.tier, "strength": round(self.strength, 3),
                "at": self.at.isoformat() if hasattr(self.at, "isoformat") else self.at,
                "price": round(self.price, 2), "aggressorSource": (
                    "tick_rule_estimate" if self.tier != TIER_PROXY else "none"),
                **self.features}


def atr(bars: Sequence[Bar], n: int = 14) -> float:
    recent = list(bars)[-n:]
    if len(recent) < 2:
        return max((recent[-1].rng if recent else 0.0), 0.05)
    trs = []
    for prev, b in zip(recent, recent[1:]):
        trs.append(max(b.h - b.l, abs(b.h - prev.c), abs(b.l - prev.c)))
    return max(sum(trs) / len(trs), 0.05)


def _window(bars: Sequence[Bar], footprint: bool) -> int:
    return 1 if footprint else 3


def _pct_rank(value: float, sample: Sequence[float]) -> float:
    if not sample:
        return 0.0
    return sum(1 for v in sample if v <= value) / len(sample)


def window_volumes(history: Sequence[Bar], k: int) -> list[float]:
    vols = [b.volume for b in history]
    return [sum(vols[i - k + 1:i + 1]) for i in range(k - 1, len(vols))]


def _replenishment(bar: Bar, prior: Sequence[Bar], bullish: bool) -> Optional[float]:
    """Book depth on the defended side at the price extreme vs the recent norm (sampled)."""
    snaps = [d for d in bar.depth if d.get("ltp")]
    if not snaps:
        return None
    pick = min if bullish else max
    at_ext = pick(snaps, key=lambda d: float(d.get("ltp") or 0))
    qty_key = "bidQty5" if bullish else "askQty5"
    ref = [float(d.get(qty_key) or 0) for b in list(prior)[-5:] for d in b.depth if d.get(qty_key) is not None]
    ref += [float(d.get(qty_key) or 0) for d in snaps if d is not at_ext]
    ref = [r for r in ref if r > 0]
    if not ref:
        return None
    ref.sort()
    med = ref[len(ref) // 2]
    return float(at_ext.get(qty_key) or 0) / med if med > 0 else None


def evaluate(
    bar: Bar,
    history: Sequence[Bar],
    p: Any,
    *,
    bullish: bool = True,
    zone_lo: Optional[float] = None,
    zone_hi: Optional[float] = None,
) -> Optional[AbsorptionRead]:
    """Return an absorption read for this finished bar, or None.

    bullish=True : heavy selling into support that fails to push price lower.
    bullish=False: heavy buying into resistance that fails to push price higher.
    """
    hist = [b for b in history if b.volume_known]
    if len(hist) < p.min_rolling_bars or not bar.volume_known:
        return None
    k = _window(hist, bar.footprint)
    seq = hist[-p.rolling_bars:] + [bar]
    wins = window_volumes(seq, k)
    if not wins:
        return None
    cur = wins[-1]
    vol_pct = _pct_rank(cur, wins[:-1])
    if vol_pct < p.volume_percentile or cur <= 0:
        return None
    a = atr(hist)
    prev_c = hist[-1].c
    rng = bar.rng
    if bullish:
        progress = max(0.0, prev_c - bar.c) / a               # net downside progress (ATR)
        off_extreme = (bar.c - bar.l) / rng if rng > 0 else 1.0
        extreme = bar.l
    else:
        progress = max(0.0, bar.c - prev_c) / a
        off_extreme = (bar.h - bar.c) / rng if rng > 0 else 1.0
        extreme = bar.h
    if off_extreme < p.min_close_off_low or progress > p.max_displacement_atr:
        return None
    rel_vol = cur / (sorted(wins[:-1])[len(wins[:-1]) // 2] or 1.0)
    features: dict[str, Any] = {
        "volumePercentile": round(vol_pct, 3), "relativeVolume": round(rel_vol, 2),
        "netProgressAtr": round(progress, 3), "closeOffExtreme": round(off_extreme, 3),
        "displacementPerVolume": round(progress / rel_vol, 4) if rel_vol > 0 else None,
        "volumeToRange": round(cur / (rng / a if rng > 0 else 0.1), 1),
        "atr": round(a, 3), "volumeWindowBars": k,
    }
    if zone_lo is not None and zone_hi is not None:
        buf = p.break_buffer_atr * a
        if bullish:
            near = zone_lo - buf <= extreme <= zone_hi + (zone_hi - zone_lo)
        else:
            near = zone_lo - (zone_hi - zone_lo) <= extreme <= zone_hi + buf
        if not near:
            return None
        features["zoneLo"], features["zoneHi"] = round(zone_lo, 2), round(zone_hi, 2)
    parts = [min((vol_pct - 0.8) / 0.2, 1.0), off_extreme, max(0.0, 1.0 - progress / max(p.max_displacement_atr, 1e-9))]
    tier = TIER_PROXY
    if bar.footprint and bar.buy is not None and bar.sell is not None:
        aggressive = bar.buy + bar.sell
        pressure = (bar.sell if bullish else bar.buy) / aggressive if aggressive > 0 else 0.0
        features["pressureShare"] = round(pressure, 3)
        if pressure < p.min_seller_share:
            return None
        deltas = [abs(b.delta) for b in hist[-p.rolling_bars:] if b.delta is not None]
        features["deltaPercentile"] = round(_pct_rank(abs(bar.delta or 0), deltas), 3) if deltas else None
        parts.append(min((pressure - 0.5) / 0.3, 1.0))
        tier = TIER_TICK
    rep = _replenishment(bar, hist, bullish)
    if rep is not None:
        features["replenishmentRatio"] = round(rep, 3)
        features["replenished"] = rep >= p.depth_replenish_ratio
        parts.append(1.0 if rep >= p.depth_replenish_ratio else 0.0)
        if tier == TIER_TICK:
            tier = TIER_DEPTH
    strength = max(0.0, min(1.0, sum(parts) / len(parts)))
    return AbsorptionRead("BULLISH" if bullish else "BEARISH", tier, strength, bar.minute, extreme, features)


def cvd_divergence(bars: Sequence[Bar], lookback: int = 15) -> Optional[bool]:
    """Bullish divergence: price at/below an earlier low while cumulative delta is higher."""
    recent = [b for b in list(bars)[-lookback:]]
    if len(recent) < 4 or any(b.delta is None for b in recent):
        return None
    cvd, acc = [], 0.0
    for b in recent:
        acc += b.delta or 0.0
        cvd.append(acc)
    i_low = min(range(len(recent) - 1), key=lambda i: recent[i].l)
    return recent[-1].l <= recent[i_low].l * 1.002 and cvd[-1] > cvd[i_low]
