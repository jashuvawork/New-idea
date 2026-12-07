"""Dec 7 2026 owner decision: entry blocks from #990, #1001/#1002 (pre-order fade checks)
and #1026/#1032/#1033 (chase at session extremes) are OFF by default — CE and PE alike.

The block logic itself is still covered (opt-in) by the original tests; these pin the
defaults and show both sides pass through when the flags are left at default.
"""

from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest

from app.config import Settings
from app.engines.execution_order_preflight import execution_order_preflight_blocked
from app.engines.explosion_entry_guards import explosion_session_rip_fall_entry_blocked
from app.engines.index_extreme_launch_block import session_extreme_mid_pad_chase_blocked
from app.models.schemas import MarketPhase, PremiumChart, Side, SpotChart, SymbolSnapshot

IST = ZoneInfo("Asia/Kolkata")

DISABLED_FLAGS = (
    # #990
    "explosion_session_rip_fall_entry_block_enabled",
    # #1001 / #1002 pre-order fade checks (+ CE/PE exec-lane mirrors)
    "execution_order_preflight_block_post_spike_chart",
    "execution_order_preflight_block_bearish_premium",
    "execution_order_preflight_block_falling_momentum",
    "execution_order_preflight_force_post_spike_dump",
    "execution_order_preflight_block_deep_near_low_falling",
    "fast_bullish_block_post_spike_red_candle_exec",
    "fast_bullish_block_call_when_opposite_put_rips",
    "put_slide_block_post_spike_red_candle_exec",
    "put_slide_block_when_opposite_call_rips",
    # #1026 / #1032 / #1033 chase at session extremes
    "pre_entry_block_call_mid_pad_at_session_high",
    "pre_entry_block_put_mid_pad_at_session_low",
    "local_base_pullback_block_mid_pad_at_session_extreme",
    "order_time_participation_veto_chase_at_session_high",
    "order_time_participation_veto_chase_at_session_low",
    "local_base_pullback_chase_cap_elevated_pad_block_enabled",
    "fast_bullish_local_base_elevated_pad_block_enabled",
    "fast_bullish_local_base_block_mid_pad_at_session_extreme",
)

KEPT_ON = (
    "execution_order_preflight_enabled",
    "pre_entry_index_extreme_block_enabled",
    "execution_order_preflight_min_live_score_recheck",
)


@pytest.mark.parametrize("flag", DISABLED_FLAGS)
def test_flag_off_by_default(flag):
    assert getattr(Settings(), flag) is False


@pytest.mark.parametrize("flag", KEPT_ON)
def test_other_preflight_checks_still_on(flag):
    assert getattr(Settings(), flag) is True


def _cand(side: Side):
    sym, strike, prem = ("SENSEX", 84400.0, 122.0)
    side_s = "CALL" if side == Side.CALL else "PUT"
    return SimpleNamespace(
        symbol=sym,
        side=side,
        strike=strike,
        alert={"symbol": sym, "side": side_s, "strike": strike, "premium": prem, "velocity3s": 1.2},
        explosion_event=SimpleNamespace(
            symbol=sym, side=side, strike=strike, premium=prem, velocity_3s=1.2, velocity_9s=0.5,
        ),
    )


_FADING = PremiumChart(
    lastPremium=100.0,
    momentum3Pct=-0.6,
    momentum5Pct=-1.2,
    direction="BEARISH",
    drawdownFromHighPct=-15.0,
    postSpikeDump=True,
)


@pytest.mark.parametrize("side", [Side.CALL, Side.PUT])
def test_preflight_fade_checks_do_not_block_by_default(side):
    settings = Settings(execution_order_preflight_min_live_score_recheck=False)
    blocked, reason, _ = execution_order_preflight_blocked(
        _cand(side), None, premium_chart=_FADING, settings=settings,
    )
    assert blocked is False, reason


@pytest.mark.parametrize("side", [Side.CALL, Side.PUT])
def test_preflight_fade_checks_still_work_when_re_enabled(side):
    settings = Settings(
        execution_order_preflight_min_live_score_recheck=False,
        execution_order_preflight_block_post_spike_chart=True,
    )
    blocked, reason, _ = execution_order_preflight_blocked(
        _cand(side), None, premium_chart=_FADING, settings=settings,
    )
    assert blocked is True
    assert reason == "exec_preflight_post_spike_dump"


def _snap(spot: float) -> SymbolSnapshot:
    return SymbolSnapshot(
        symbol="NIFTY",
        timestamp=datetime.now(IST),
        marketPhase=MarketPhase.LIVE_MARKET,
        dataAvailable=True,
        spot=spot,
        spotChart=SpotChart(direction="BULLISH", spot=spot, momentum5Pct=0.1),
    )


# CALL near session high / PUT near session low, both with a 15% local pad.
_EXTREME_CASES = [
    (Side.CALL, 26195.0, "exec_preflight_call_mid_pad_at_session_high", "pre_entry_block_call_mid_pad_at_session_high"),
    (Side.PUT, 25805.0, "exec_preflight_put_mid_pad_at_session_low", "pre_entry_block_put_mid_pad_at_session_low"),
]


@pytest.mark.parametrize("side,spot,reason,flag", _EXTREME_CASES)
@patch("app.engines.index_tick_helpers.resolve_index_session")
def test_mid_pad_at_extreme_not_blocked_by_default(mock_ext, side, spot, reason, flag):
    mock_ext.return_value = {"hi": 26200.0, "lo": 25800.0, "last": spot, "open": 25900.0}
    alert = {"symbol": "NIFTY", "localBaseMovePct": 15.0}
    blocked, _, _ = session_extreme_mid_pad_chase_blocked(
        side, _snap(spot), alert=alert, settings=Settings(),
    )
    assert blocked is False
    on = Settings(**{flag: True})
    blocked_on, reason_on, _ = session_extreme_mid_pad_chase_blocked(
        side, _snap(spot), alert=alert, settings=on,
    )
    assert blocked_on is True
    assert reason_on == reason


@pytest.mark.parametrize("side", [Side.CALL, Side.PUT])
def test_rip_fall_block_off_by_default(side):
    event = SimpleNamespace(symbol="SENSEX", side=side, strike=83600.0, premium=429.0, velocity_3s=0.4)
    blocked, reason, _ = explosion_session_rip_fall_entry_blocked(event, settings=Settings())
    assert blocked is False
    assert reason == ""
