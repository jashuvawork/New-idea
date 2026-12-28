"""Market direction intelligence (doc 2: market_direction_engine, option_pressure_engine,
direction_flip_engine, momentum_exhaustion_engine).

Per index and window w:

    R = ln(P_t / P_{t-w}),   Z = R / max(sigma_w, eps)
    D_w = w_spot * Z_spot + w_ce * Z_CE - w_pe * Z_PE

Z_CE / Z_PE are the median Z of matched liquid strikes around the money (ATM, ``pressure_otm``
out, ``pressure_itm`` in), so one illiquid print cannot move the read. Positive D = bullish.

The session label (WORST / CHOP ...) is NOT used here: the direction state is recomputed on every
batch from the last 1 / 3 / 15 minutes, so a WORST session can turn bullish at 12:33 and the CE
detector sees it at 12:33 (doc 6).
"""

from __future__ import annotations

from statistics import median
from typing import Any, Optional

from app.engines.directional.params import DirectionalParams
from app.engines.directional.tick_store import Series

STATES = (
    "strong_bearish",
    "developing_bearish",
    "bearish_exhaustion",
    "neutral",
    "bullish_exhaustion",
    "developing_bullish",
    "strong_bullish",
)
BULL = "bullish"
BEAR = "bearish"


def side_trend(side: str) -> str:
    """The index trend that pays this option side (CALL: bullish, PUT: bearish)."""
    return BULL if side == "CALL" else BEAR


def is_with(state: str, side: str) -> bool:
    """Developing / strong trend this option side profits from."""
    t = side_trend(side)
    return state in (f"developing_{t}", f"strong_{t}")


def is_against(state: str, side: str) -> bool:
    t = BEAR if side == "CALL" else BULL
    return state in (f"developing_{t}", f"strong_{t}")


def own_exhaustion(state: str, side: str) -> bool:
    """The move this side rides is tiring (CALL: bullish_exhaustion; PUT: bearish_exhaustion)."""
    return state == f"{side_trend(side)}_exhaustion"


def other_exhaustion(state: str, side: str) -> bool:
    """The opposite move is tiring: the setup for this side's reversal."""
    t = BEAR if side == "CALL" else BULL
    return state == f"{t}_exhaustion"


def classify(
    d_short: Optional[float],
    d_mid: Optional[float],
    d_long: Optional[float],
    p: DirectionalParams,
    prev: str = "neutral",
) -> str:
    """Seven-state direction from the short (1 min), mid (3 min) and long (15 min) pressure.

    Hysteresis: a trend is entered at ``dev_d`` sigma but only left when the mid pressure drops
    under ``dev_hold`` (or the short pressure turns hard against), so one quiet batch does not
    flip the state (the raw read changed ~370 times a day without it)."""
    if d_short is None or d_mid is None:
        return "neutral"
    dl = d_long if d_long is not None else d_mid
    signs = ((1.0, BULL), (-1.0, BEAR))
    for sgn, name in signs:
        if d_mid * sgn >= p.strong_d and d_short * sgn >= p.strong_short_min:
            return f"strong_{name}"
    for sgn, name in signs:
        if dl * sgn >= p.exh_long_d and d_short * sgn <= -p.exh_short_d:
            return f"{name}_exhaustion"
    for sgn, name in signs:
        s, m = d_short * sgn, d_mid * sgn
        if (m >= p.dev_d and s >= p.dev_short_min) or (s >= p.alt_dev_short and m >= p.alt_dev_mid):
            return f"developing_{name}"
    for sgn, name in signs:
        s, m, lg = d_short * sgn, d_mid * sgn, dl * sgn
        if prev in (f"developing_{name}", f"strong_{name}") and m >= p.dev_hold and s > -p.exh_short_d:
            return f"developing_{name}"
        if prev == f"{name}_exhaustion" and lg >= p.exh_hold and s <= 0:
            return f"{name}_exhaustion"
    return "neutral"


class IndexDirection:
    """Direction state for one index, with its history (for flips)."""

    __slots__ = ("symbol", "p", "spot", "state", "since", "history", "d", "z")

    def __init__(self, symbol: str, p: DirectionalParams) -> None:
        self.symbol = symbol
        self.p = p
        self.spot = Series(3600.0, p.vol_half_life_s)
        self.state = "neutral"
        self.since = 0.0
        self.history: list[tuple[float, str]] = []
        self.d: dict[int, Optional[float]] = {}
        self.z: dict[str, dict[int, Optional[float]]] = {}

    def update(
        self,
        t: float,
        spot: float,
        ce: list[Series],
        pe: list[Series],
    ) -> str:
        p = self.p
        self.spot.add(t, spot)
        zs: dict[str, dict[int, Optional[float]]] = {"spot": {}, "ce": {}, "pe": {}}
        self.d = {}
        for w in p.windows_s:
            z_spot = self.spot.z(t, w, p.eps_spot)
            z_ce = _median_z(ce, t, w, p.eps_option)
            z_pe = _median_z(pe, t, w, p.eps_option)
            zs["spot"][w], zs["ce"][w], zs["pe"][w] = z_spot, z_ce, z_pe
            if z_spot is None:
                self.d[w] = None
                continue
            # Missing option pressure counts as 0 (no information), never as a direction.
            self.d[w] = p.w_spot * z_spot + p.w_ce * (z_ce or 0.0) - p.w_pe * (z_pe or 0.0)
        self.z = zs
        state = classify(self.d.get(p.short_s), self.d.get(p.mid_s), self.d.get(p.long_s), p, self.state)
        if state != self.state:
            self.state, self.since = state, t
            self.history.append((t, state))
            if len(self.history) > 200:
                del self.history[:-200]
        return state

    def signed(self, side: str, w: int) -> Optional[float]:
        """Pressure in this side's favour (CALL: +D, PUT: -D)."""
        v = self.d.get(w)
        if v is None:
            return None
        return v if side == "CALL" else -v

    def flipped_to(self, side: str, t: float) -> bool:
        """Within flip_window_s the index went from the other side's trend / exhaustion to this
        side's developing / strong trend (doc 6: WORST | bearish -> ... -> bullish)."""
        if not is_with(self.state, side):
            return False
        t0 = t - self.p.flip_window_s
        other = BEAR if side == "CALL" else BULL
        return any(
            ts >= t0 and (s.endswith(other) or s == f"{other}_exhaustion")
            for ts, s in self.history[:-1]
        )

    def score(self, side: str) -> float:
        """0-100 direction score for this side (50 = no information; one sigma ~ 15 points)."""
        m = self.signed(side, self.p.mid_s)
        s = self.signed(side, self.p.short_s)
        if m is None:
            return 50.0
        v = 50.0 + 12.0 * m + 6.0 * (s or 0.0)
        return max(0.0, min(100.0, v))

    def view(self) -> dict[str, Any]:
        def r(x):
            return round(x, 2) if isinstance(x, (int, float)) else None

        return {
            "state": self.state,
            "since": self.since,
            "d": {str(w): r(v) for w, v in self.d.items()},
            "zSpot": {str(w): r(v) for w, v in (self.z.get("spot") or {}).items()},
            "zCe": {str(w): r(v) for w, v in (self.z.get("ce") or {}).items()},
            "zPe": {str(w): r(v) for w, v in (self.z.get("pe") or {}).items()},
        }


def _median_z(series: list[Series], t: float, w: int, eps: float) -> Optional[float]:
    vals = [z for z in (s.z(t, w, eps) for s in series) if z is not None]
    return median(vals) if vals else None
