"""HARE parameters. Every field can be overridden by a ``hare_<field>`` setting."""
from __future__ import annotations

from dataclasses import dataclass, fields, replace
from typing import Any, Optional


@dataclass(frozen=True)
class HareParams:
    # --- watch-list / data -------------------------------------------------------------
    strikes_each_side: int = 3
    max_contracts: int = 120
    stale_quote_seconds: float = 90.0          # older premium → DATA_UNRELIABLE
    footprint_wait_seconds: float = 120.0      # wait this long for a minute's footprint bar
    # --- profile / zones ---------------------------------------------------------------
    value_area_pct: float = 0.70
    bin_atr_mult: float = 0.5                  # volatility-adjusted bin = mult × 1-min ATR
    min_bin_pct: float = 0.25                  # … but never finer than this % of premium
    hvn_z: float = 1.0                         # robust z (median / MAD) for a node peak
    lvn_share: float = 0.35                    # local minimum below this × median → LVN
    min_profile_bars: int = 10
    zone_merge_bins: int = 1
    rolling_profile_minutes: int = 60
    # --- absorption --------------------------------------------------------------------
    volume_percentile: float = 0.90            # research candidates 0.80 / 0.90 / 0.95
    rolling_bars: int = 60
    min_rolling_bars: int = 15
    max_displacement_atr: float = 0.8          # range of the absorption bar vs 1-min ATR
    min_close_off_low: float = 0.5
    min_seller_share: float = 0.58             # tick-rule seller share (footprint only)
    depth_replenish_ratio: float = 0.8         # bid depth at the test vs before it
    # --- lifecycle ---------------------------------------------------------------------
    approach_drop_pct: float = 6.0             # fell this far from the recent high …
    approach_lookback_bars: int = 20
    approach_zone_mult: float = 1.0            # … to within this × zone width of support
    base_min_bars: int = 2                     # a single observation never makes a base
    break_buffer_atr: float = 0.35             # close below base low − buffer → broken
    replacement_quiet_bars: int = 3            # fresh non-lower bars before a new base
    defended_min_bars: int = 2
    base_max_age_minutes: float = 45.0
    reversal_max_bars_after_absorption: int = 8
    # --- setups ------------------------------------------------------------------------
    accum_min_minutes: float = 5.0
    accum_max_minutes: float = 20.0
    accum_max_range_atr: float = 3.0
    accum_min_touches: int = 2
    v_drop_pct: float = 12.0
    v_drop_max_bars: int = 8
    v_reclaim_max_bars: int = 3
    sweep_level_min_age_minutes: float = 10.0
    sweep_reclaim_max_bars: int = 3
    trend_pullback_min_pct: float = 6.0
    trend_pullback_max_retrace: float = 0.62
    # --- scoring -----------------------------------------------------------------------
    min_score: float = 70.0
    # --- risk / execution --------------------------------------------------------------
    min_rr: float = 1.5                        # research 1.5 / 1.7 / 2.0 / 2.5
    stop_buffer_atr: float = 0.35
    stop_buffer_spread_mult: float = 1.0
    max_chase_r: float = 0.6                   # entry already this many R above the trigger → missed
    trade_risk_inr: float = 3000.0
    daily_loss_inr: float = 9000.0
    capital_inr: float = 200000.0
    latency_seconds: float = 2.0
    default_spread_pct: float = 0.6            # used when no depth sample is available
    max_spread_pct: float = 2.0
    slippage_mult: float = 1.0
    max_hold_minutes: float = 45.0
    failed_launch_minutes: float = 8.0
    entry_window_start: str = "10:00"
    entry_window_end: str = "15:05"
    session_close: str = "15:15"


def params_from_settings(settings: Any = None, **overrides: Any) -> HareParams:
    if settings is None:
        from app.config import get_settings

        settings = get_settings()
    base = HareParams()
    values: dict[str, Any] = {}
    for f in fields(HareParams):
        raw = getattr(settings, f"hare_{f.name}", None)
        if raw is None or isinstance(raw, bool) or type(raw).__name__ == "MagicMock":
            continue
        try:
            values[f.name] = type(getattr(base, f.name))(raw)
        except (TypeError, ValueError):
            continue
    values.update(overrides)
    return replace(base, **values)


def flag(settings: Any, name: str, default: bool) -> bool:
    raw = getattr(settings, name, default)
    return raw if isinstance(raw, bool) else default


def shadow_active(settings: Optional[Any] = None) -> bool:
    """Shadow recording runs when HARE_SHADOW_ENABLED is on. HARE never trades."""
    if settings is None:
        from app.config import get_settings

        settings = get_settings()
    return flag(settings, "hare_shadow_enabled", True)
