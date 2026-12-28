"""Directional V2 settings (shadow only).

Every threshold here is set from first principles (sigma units of a random walk, the owner's
premium bands, the tested 2x-tracker exits), not fitted to a date range. The replay
(``backend/scripts/directional_replay.py``) reports November and December separately so a
setting tuned on one month is judged on the other.

CE and PE get their own detector instances with their own state; the thresholds are shared
mirrors (``min_*`` / ``max_*`` semantics are signed by side) unless a ``ce_`` / ``pe_`` value is
set, so either side can be calibrated alone later.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import Any, Optional

# One row per variant in the replay (doc section 10). V1 = raw independent CE / PE base breakouts.
# Base and exhaustion filter on their own, so V3 / V6 add them to V1 alone. Flip (reversal and
# failed-breakout setups) and continuation only change WHICH direction rule a setup must pass, so
# V4 / V5 add them on top of the direction check (V2); without it they could not change a trade.
# V7 = everything on.
COMPONENTS = ("direction", "base", "flip", "continuation", "exhaustion")
VARIANTS: dict[str, tuple[str, ...]] = {
    "V1": (),
    "V2": ("direction",),
    "V3": ("base",),
    "V4": ("direction", "flip"),
    "V5": ("direction", "continuation"),
    "V6": ("exhaustion",),
    "V7": COMPONENTS,
}


@dataclass(frozen=True)
class SideParams:
    """Per-side overrides (None = shared value)."""

    min_base_quality: Optional[float] = None
    min_score: Optional[float] = None
    lift_min: Optional[float] = None


@dataclass(frozen=True)
class DirectionalParams:
    # ---- feeds: the premium tape arrives about every 10 s, so 3 s / 9 s windows cannot be
    # measured; the shortest honest window is ~30 s.
    windows_s: tuple[int, ...] = (30, 60, 180, 300, 900)
    short_s: int = 60
    mid_s: int = 180
    long_s: int = 900
    vol_half_life_s: float = 900.0
    # sigma floors per sqrt(second) (stop a dead-quiet tape from dividing by ~0)
    eps_spot: float = 0.00002
    eps_option: float = 0.0005
    # ---- direction pressure D = w_spot*Z_spot + w_ce*Z_CE - w_pe*Z_PE (doc 3)
    w_spot: float = 0.40
    w_ce: float = 0.30
    w_pe: float = 0.30
    # option-pressure strikes: ATM, pressure_otm steps out of the money, pressure_itm in
    pressure_otm: int = 3
    pressure_itm: int = 1
    pressure_min_premium: float = 5.0
    # ---- direction states (Z units: 1 = a one-sigma move for that window)
    strong_d: float = 2.0
    dev_d: float = 1.0
    strong_short_min: float = 0.5
    dev_short_min: float = 0.0
    alt_dev_short: float = 1.5
    alt_dev_mid: float = 0.5
    exh_long_d: float = 1.0
    exh_short_d: float = 1.0
    dev_hold: float = 0.5           # hysteresis: stay in a trend while mid pressure >= this
    exh_hold: float = 0.5
    flip_window_s: float = 600.0
    # ---- tracked strikes: within track_steps strikes of ATM, premium >= min_premium
    track_steps: int = 10
    min_premium: float = 5.0
    strike_history_s: float = 2700.0
    # Tradeable premium bands (owner): NIFTY Rs 30-80, SENSEX Rs 100-300.
    bands: tuple[tuple[str, float, float], ...] = (("NIFTY", 30.0, 80.0), ("SENSEX", 100.0, 300.0))
    # ---- adaptive base (doc 5): candidate windows ending base_gaps_s ago, base_lengths_s long
    base_lengths_s: tuple[int, ...] = (120, 300, 600)
    base_gaps_s: tuple[int, ...] = (30, 60, 120)
    base_min_coverage: float = 0.6
    range_k: float = 1.2            # max base range = range_k * sigma(L), clipped below
    range_min: float = 0.03
    range_max: float = 0.12
    lift_k: float = 1.0             # breakout = base high * (1 + lift_k * sigma(60 s)), clipped
    lift_min: float = 0.03
    lift_max: float = 0.10
    # base quality weights (doc 5 table; sum 100)
    q_weights: tuple[tuple[str, float], ...] = (
        ("compression", 20.0),
        ("acceptance", 15.0),
        ("defence", 15.0),
        ("decline_slowing", 15.0),
        ("volume", 10.0),
        ("multi_strike", 15.0),
        ("breakout", 10.0),
    )
    min_base_quality: float = 55.0
    # ---- setups
    reversal_fall_pct: float = 25.0     # premium fell >= this from its 30-min high into the base
    reversal_lookback_s: float = 1800.0
    reversal_short_d: float = 0.5       # index already turning our way (short pressure)
    continuation_window_s: float = 1800.0
    failed_window_s: float = 600.0
    # ---- scoring / arbitration
    score_base_weight: float = 0.6
    score_direction_weight: float = 0.4
    min_score: float = 60.0
    conflict_margin: float = 10.0
    neutral_extra_score: float = 10.0
    # ---- entry validation (doc 8): fill on the NEXT batch, bounded
    signal_expiry_s: float = 90.0
    max_chase_pct: float = 3.0
    exhausted_run_pct: float = 60.0     # executable price >= base low * (1 + this) = exhausted
    entry_slip_pct: float = 0.5
    rearm_s: float = 120.0
    data_gap_s: float = 60.0
    # ---- session clock (IST)
    start_hm: str = "09:20"
    end_hm: str = "14:45"
    flat_hm: str = "15:15"
    open_until_hm: str = "09:45"
    # ---- risk (doc 9) and exits: half at +75 %, rest at 2x, stop moved to entry after the half
    stop_pct: float = 25.0
    sensex_stop_cap_pts: float = 55.0
    half_pct: float = 75.0
    runner_pct: float = 100.0
    budget_inr: float = 14450.0
    risk_budget_inr: float = 0.0        # 0 = no risk cap: lots from the 85 % budget, like live
    cost_allowance_inr_per_lot: float = 0.0
    daily_stop_inr: float = 4250.0
    # ---- components (doc 11 flags)
    ce_enabled: bool = True
    pe_enabled: bool = True
    components: tuple[str, ...] = COMPONENTS
    ce: SideParams = field(default_factory=SideParams)
    pe: SideParams = field(default_factory=SideParams)

    def on(self, component: str) -> bool:
        return component in self.components

    def side(self, side: str) -> SideParams:
        return self.ce if side == "CALL" else self.pe

    def side_value(self, side: str, name: str) -> float:
        v = getattr(self.side(side), name, None)
        return float(getattr(self, name) if v is None else v)


def variant(name: str, base: Optional[DirectionalParams] = None) -> DirectionalParams:
    return replace(base or DirectionalParams(), components=VARIANTS[name])


def _bands(csv: Any, default):
    try:
        from app.engines.twox_signal import parse_bands

        return parse_bands(csv, default)
    except Exception:
        return default


def params_from_settings(settings: Any = None) -> DirectionalParams:
    if settings is None:
        try:
            from app.config import get_settings

            settings = get_settings()
        except Exception:
            settings = None
    d = DirectionalParams()
    if settings is None:
        return d
    g = lambda name, dv: getattr(settings, name, dv)  # noqa: E731
    comps = tuple(
        c for c, flag in (
            ("direction", "directional_v2_direction_enabled"),
            ("base", "directional_v2_base_enabled"),
            ("flip", "directional_v2_flip_enabled"),
            ("continuation", "directional_v2_continuation_enabled"),
            ("exhaustion", "directional_v2_exhaustion_enabled"),
        )
        if bool(g(flag, True))
    )
    budget = d.budget_inr
    daily = float(g("directional_v2_daily_stop_inr", d.daily_stop_inr))
    return replace(
        d,
        ce_enabled=bool(g("directional_v2_ce_enabled", True)),
        pe_enabled=bool(g("directional_v2_pe_enabled", True)),
        components=comps,
        bands=_bands(g("directional_v2_bands_csv", None), d.bands),
        budget_inr=budget,
        daily_stop_inr=daily,
        half_pct=float(g("directional_v2_half_pct", d.half_pct)),
        min_score=float(g("directional_v2_min_score", d.min_score)),
        min_base_quality=float(g("directional_v2_min_base_quality", d.min_base_quality)),
    )
