"""Independent CE and PE detection (doc 2: ce_detection_engine / pe_detection_engine; doc 4).

``SideDetector("CALL")`` and ``SideDetector("PUT")`` are separate instances with separate state:
a rejected CE never erases the PE setup and vice versa. The rules are mirrors (AGENTS.md CE/PE
symmetry); per-side thresholds come from ``DirectionalParams.ce`` / ``.pe``.

Setups (premium-side view: both CE and PE premiums RISE when their trade works):
  breakout         base breaks up while the index trends this side's way
  continuation     a higher base low than this side's earlier signal (within 30 min); the pause may
                   have cooled the index read to neutral, so it only must not be against
  reversal         the base sits after a >= 25 % premium fall (selling exhausted) and the index
                   is turning this side's way
  failed_breakout  the other side's signal on this index failed (premium back under its base low)
                   and this side is now breaking out
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Optional

from app.engines.directional import direction as dr
from app.engines.directional.base import Base, detect_base
from app.engines.directional.params import DirectionalParams
from app.engines.directional.tick_store import Series

SETUPS = ("breakout", "continuation", "reversal", "failed_breakout")


@dataclass
class DirectionalSignal:
    symbol: str
    side: str
    strike: float
    key: str
    setup_type: str
    base_price: float
    base_high: float
    signal_price: float
    detected_at: float
    confirmed_at: float
    invalidation_price: float
    maximum_entry_price: float
    expires_at: float
    confidence: float
    base_quality: float
    direction_state: str
    direction_score: float
    parts: dict[str, float] = field(default_factory=dict)
    base: Optional[dict[str, Any]] = None
    otm_steps: float = 0.0             # strikes out of the money (negative = in the money)

    def view(self) -> dict[str, Any]:
        return {
            "symbol": self.symbol,
            "side": self.side,
            "strike": self.strike,
            "key": self.key,
            "setup": self.setup_type,
            "basePrice": round(self.base_price, 2),
            "baseHigh": round(self.base_high, 2),
            "signalPrice": round(self.signal_price, 2),
            "detectedAt": self.detected_at,
            "confirmedAt": self.confirmed_at,
            "invalidationPrice": round(self.invalidation_price, 2),
            "maxEntryPrice": round(self.maximum_entry_price, 2),
            "expiresAt": self.expires_at,
            "confidence": round(self.confidence, 1),
            "baseQuality": round(self.base_quality, 1),
            "directionState": self.direction_state,
            "directionScore": round(self.direction_score, 1),
            "base": self.base,
            "otmSteps": self.otm_steps,
        }


def in_band(p: DirectionalParams, symbol: str, premium: float) -> bool:
    for sym, lo, hi in p.bands:
        if sym == symbol:
            return lo <= premium <= hi
    return False


class SideDetector:
    def __init__(self, side: str, p: DirectionalParams) -> None:
        self.side = side
        self.p = p
        self.last_signal: dict[str, float] = {}           # key -> epoch of its last signal
        self.recent: list[DirectionalSignal] = []          # this side's signals, newest last

    def setup_for(
        self,
        symbol: str,
        s: Series,
        base: Base,
        t: float,
        opposite: list[DirectionalSignal],
        prices: dict[str, float],
    ) -> str:
        p = self.p
        if p.on("flip"):
            for o in reversed(opposite):
                if o.symbol != symbol or t - o.confirmed_at > p.failed_window_s:
                    continue
                now = prices.get(o.key, 0.0)
                if 0 < now < o.base_price:      # the other side's premium fell back under its base low
                    return "failed_breakout"
        if p.on("continuation"):
            for o in reversed(self.recent):
                if o.symbol == symbol and t - o.confirmed_at <= p.continuation_window_s:
                    if base.low > o.base_price and base.start > o.confirmed_at:
                        return "continuation"
                    break
        if p.on("flip"):
            hi30 = s.high_since(t - p.reversal_lookback_s)
            if hi30 > 0 and (1.0 - base.low / hi30) * 100.0 >= p.reversal_fall_pct:
                return "reversal"
        return "breakout"

    def direction_check(self, setup: str, d: dr.IndexDirection, t: float) -> Optional[str]:
        """None = direction agrees; else the rejection reason."""
        p, side, state = self.p, self.side, d.state
        if p.on("exhaustion") and dr.own_exhaustion(state, side):
            return "own_move_exhausted"
        if not p.on("direction"):
            return None
        if setup == "breakout":
            return None if dr.is_with(state, side) else "direction_not_with"
        if setup == "continuation":
            # The move paused (so the 3-min read may have cooled to neutral) and is resuming from
            # a higher base: it may not run against the index, and neutral needs +10 score.
            return "direction_against" if dr.is_against(state, side) else None
        # reversal / failed breakout: the index must not still trend against, and must be turning.
        if dr.is_against(state, side):
            return "direction_against"
        turning = (
            dr.is_with(state, side)
            or dr.other_exhaustion(state, side)
            or (p.on("flip") and d.flipped_to(side, t))
            or ((d.signed(side, p.short_s) or 0.0) >= p.reversal_short_d)
        )
        return None if turning else "not_turning"

    def evaluate(
        self,
        t: float,
        symbol: str,
        strikes: dict[str, Series],
        d: dr.IndexDirection,
        opposite: list[DirectionalSignal],
        prices: dict[str, float],
        stale: set[str],
        multi_strike: dict[str, float],
        minute_of: Any,
        atm: float = 0.0,
        step: float = 50.0,
    ) -> tuple[list[DirectionalSignal], list[dict[str, Any]]]:
        p, side = self.p, self.side
        cands: list[DirectionalSignal] = []
        rejects: list[dict[str, Any]] = []
        min_q = p.side_value(side, "min_base_quality")
        min_score = p.side_value(side, "min_score")
        for key, s in strikes.items():
            px = s.last
            if not in_band(p, symbol, px) or key in stale:
                continue
            if t - self.last_signal.get(key, -1e18) < p.rearm_s:
                continue
            base = detect_base(s, t, p, side, multi_strike.get(key), minute_of)
            if base is None:
                continue
            setup = self.setup_for(symbol, s, base, t, opposite, prices)
            dscore = d.score(side)
            reason = self.direction_check(setup, d, t)
            if reason is None and p.on("exhaustion") and px >= base.low * (1.0 + p.exhausted_run_pct / 100.0):
                reason = "premium_exhausted"
            if reason is None and p.on("base") and base.quality < min_q:
                reason = "base_quality"
            score = base.quality
            if p.on("base") and p.on("direction"):
                score = p.score_base_weight * base.quality + p.score_direction_weight * dscore
                need = min_score + (p.neutral_extra_score if d.state == "neutral" else 0.0)
                if reason is None and score < need:
                    reason = "score"
            strike = float(key.split(":")[-1]) if key.count(":") == 2 else 0.0
            otm = ((strike - atm) / step) * (1.0 if side == "CALL" else -1.0) if atm > 0 and step > 0 else 0.0
            sig = DirectionalSignal(
                symbol=symbol,
                side=side,
                strike=strike,
                key=key,
                setup_type=setup,
                base_price=base.low,
                base_high=base.high,
                signal_price=px,
                detected_at=base.end,
                confirmed_at=t,
                invalidation_price=base.low * (1.0 - base.range_pct),
                maximum_entry_price=px * (1.0 + p.max_chase_pct / 100.0),
                expires_at=t + p.signal_expiry_s,
                confidence=score,
                base_quality=base.quality,
                direction_state=d.state,
                direction_score=dscore,
                parts=dict(base.parts),
                base=base.view(),
                otm_steps=round(otm, 2),
            )
            if reason is not None:
                rejects.append({**sig.view(), "reason": reason})
                continue
            self.last_signal[key] = t
            cands.append(sig)
        for c in cands:
            self.recent.append(c)
        if len(self.recent) > 200:
            del self.recent[:-200]
        return cands, rejects
