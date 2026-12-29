"""LATE / session-chase judge the run off the current low when the day's peak came first.

Dec 29 NIFTY 25200 CE: 09:50 peak ~250, crash to ~23, lift to ~30 at 13:46. The detector's
session peak move (peak / low) read +974 % with no order, so ``entry_timing`` blocked a
fresh base as ``late_peak_974%``. Paired CALL / PUT tests per AGENTS.md.
"""

from types import SimpleNamespace
from unittest.mock import patch

import pytest

from app.engines import explosion_detector as ed
from app.engines.entry_timing import assess_entry_timing, timing_blocks_entry
from app.engines.ict_breakout_monitor import ICTBreakoutSignal
from app.engines.session_gap_backfill import extremes_from_candles
from app.models.schemas import Side

from tests.test_entry_timing import _settings, _snap

SIDES = [(Side.CALL, 25200.0), (Side.PUT, 25300.0)]


@pytest.fixture(autouse=True)
def _clean_detector():
    ed.reset_detector_state_for_tests()
    yield
    ed.reset_detector_state_for_tests()


def _ticks(side: Side, strike: float, prices: list[float]) -> None:
    for price in prices:
        ed._session_peak_move_pct("NIFTY", strike, side, price)


def _event(side: Side, strike: float, *, daily: float, peak: float, v3: float = 0.6):
    return SimpleNamespace(
        symbol="NIFTY",
        side=side,
        strike=strike,
        premium=30.0,
        velocity_3s=v3,
        velocity_9s=0.3,
        daily_move_pct=daily,
        peak_move_pct=peak,
        tier="ELITE",
        explosion_score=95.0,
    )


def _ict_local(base_rel: float = 10.0) -> ICTBreakoutSignal:
    """A trusted local base below the entry window (so LATE is the deciding rule)."""
    return ICTBreakoutSignal(
        active=True,
        pattern="local_base",
        score=60.0,
        reasons=[],
        session_move_pct=900.0,
        base_relative_move_pct=base_rel,
        base_premium=27.0,
        flat_then_vertical=False,
        local_swing_base=True,
        displacement=False,
        volume_awakening=False,
    )


def _assess(event, *, ict=None, **overrides):
    s = _settings(**overrides)
    with patch("app.engines.entry_timing.get_settings", return_value=s), patch(
        "app.engines.explosion_entry_guards.get_settings", return_value=s
    ):
        return assess_entry_timing(event, ict=ict, snap=_snap("TRENDING"))


# --- detector: run off the low -------------------------------------------------------


@pytest.mark.parametrize("side,strike", SIDES)
def test_peak_before_low_reads_only_the_run_off_the_low(side, strike):
    _ticks(side, strike, [100.0, 180.0, 250.0, 120.0, 40.0, 25.0, 27.0, 30.0, 28.0])
    since = ed.session_peak_move_since_low_pct("NIFTY", strike, side)
    assert since == pytest.approx(20.0)  # 25 -> 30, not 25 -> 250


@pytest.mark.parametrize("side,strike", SIDES)
def test_peak_after_low_keeps_the_full_run(side, strike):
    _ticks(side, strike, [100.0, 60.0, 25.0, 80.0, 250.0, 200.0])
    since = ed.session_peak_move_since_low_pct("NIFTY", strike, side)
    assert since == pytest.approx(900.0)  # extended move off the low -> still late


@pytest.mark.parametrize("side,strike", SIDES)
def test_new_low_restarts_the_run(side, strike):
    _ticks(side, strike, [100.0, 25.0, 60.0, 20.0, 22.0])
    since = ed.session_peak_move_since_low_pct("NIFTY", strike, side)
    assert since == pytest.approx(10.0)  # 20 -> 22


@pytest.mark.parametrize("side,strike", SIDES)
def test_unknown_order_returns_none(side, strike):
    key = ed._open_key("NIFTY", strike, side)
    # Restored low/peak (no order) and the process first sees the contract mid-way.
    ed._session_open[key] = 100.0
    ed._session_low[key] = 25.0
    ed._session_peak[key] = 250.0
    _ticks(side, strike, [30.0, 31.0])
    assert ed.session_peak_move_since_low_pct("NIFTY", strike, side) is None


@pytest.mark.parametrize("side,strike", SIDES)
def test_restored_run_off_low_merges_live_prints(side, strike):
    key = ed._open_key("NIFTY", strike, side)
    ed._session_open[key] = 100.0
    ed._session_low[key] = 25.0
    ed._session_peak[key] = 250.0
    _ticks(side, strike, [30.0, 33.0, 31.0])
    assert ed.restore_post_low_peaks({key: (25.0, 29.0)}) == 1
    # tape said 29 after the low; this process saw 33 live -> 25 -> 33
    assert ed.session_peak_move_since_low_pct("NIFTY", strike, side) == pytest.approx(32.0)
    _ticks(side, strike, [35.0])
    assert ed.session_peak_move_since_low_pct("NIFTY", strike, side) == pytest.approx(40.0)


@pytest.mark.parametrize("side,strike", SIDES)
def test_gap_backfill_carries_run_off_low(side, strike):
    key = ed._open_key("NIFTY", strike, side)
    ed.apply_session_gap_backfill({key: (100.0, 25.0, 250.0, 25.0, 31.0)})
    assert ed.session_peak_move_since_low_pct("NIFTY", strike, side) == pytest.approx(24.0)
    # A four-value entry (older callers) still merges extremes, run stays unknown.
    other = ed._open_key("NIFTY", strike + 50, side)
    ed.apply_session_gap_backfill({other: (100.0, 25.0, 250.0, 25.0)})
    assert ed.session_peak_move_since_low_pct("NIFTY", strike + 50, side) is None


def test_candle_extremes_report_high_after_low():
    from datetime import datetime
    from zoneinfo import ZoneInfo

    ist = ZoneInfo("Asia/Kolkata")
    rows = [
        # ts, o, h, l, c, vol
        [datetime(2026, 12, 29, 9, 50, tzinfo=ist).isoformat(), 100, 250, 100, 240, 10],
        [datetime(2026, 12, 29, 10, 30, tzinfo=ist).isoformat(), 60, 61, 25, 26, 20],
        [datetime(2026, 12, 29, 11, 0, tzinfo=ist).isoformat(), 26, 31, 26, 30, 30],
        [datetime(2026, 12, 29, 11, 1, tzinfo=ist).isoformat(), 30, 30, 28, 29, 40],
    ]
    ext = extremes_from_candles(
        rows,
        start=datetime(2026, 12, 29, 9, 15, tzinfo=ist),
        end=datetime(2026, 12, 29, 12, 0, tzinfo=ist),
    )
    assert ext is not None
    first, low, high, _post_low, after_low = ext
    assert (first, low, high) == (100.0, 25.0, 250.0)
    assert after_low == 61.0  # the low's own minute high counts (order inside unknown)


# --- entry timing -------------------------------------------------------------------


@pytest.mark.parametrize("side,strike", SIDES)
def test_round_trip_base_is_not_late(side, strike):
    _ticks(side, strike, [100.0, 250.0, 25.0, 28.0, 30.0])
    timing = _assess(_event(side, strike, daily=20.0, peak=900.0), ict=_ict_local())
    assert timing["assessment"] != "LATE"
    assert not any(r.startswith("peak_") for r in timing["reasons"])
    assert timing["lateMoveBasis"] == "since_low"
    assert timing["lateMovePct"] == pytest.approx(20.0)
    assert timing["sessionMovePct"] == pytest.approx(900.0)


@pytest.mark.parametrize("side,strike", SIDES)
def test_extended_run_off_low_is_still_late(side, strike):
    _ticks(side, strike, [100.0, 25.0, 250.0, 240.0])
    timing = _assess(_event(side, strike, daily=860.0, peak=900.0), ict=_ict_local())
    assert timing["assessment"] == "LATE"
    assert timing_blocks_entry(timing)[0] is True
    assert timing["lateMoveBasis"] == "session"


@pytest.mark.parametrize("side,strike", SIDES)
def test_unknown_order_keeps_old_late_read(side, strike):
    timing = _assess(_event(side, strike, daily=20.0, peak=900.0), ict=_ict_local())
    assert timing["assessment"] == "LATE"
    assert timing["lateMoveBasis"] == "session"
    assert timing["peakMoveSinceLowPct"] is None


@pytest.mark.parametrize("side,strike", SIDES)
def test_switch_off_restores_old_read(side, strike):
    _ticks(side, strike, [100.0, 250.0, 25.0, 28.0, 30.0])
    timing = _assess(
        _event(side, strike, daily=20.0, peak=900.0),
        ict=_ict_local(),
        late_peak_since_low_enabled=False,
    )
    assert timing["assessment"] == "LATE"


@pytest.mark.parametrize("side,strike", SIDES)
def test_round_trip_without_local_base_is_not_session_chase(side, strike):
    _ticks(side, strike, [100.0, 250.0, 25.0, 28.0, 30.0])
    timing = _assess(_event(side, strike, daily=20.0, peak=900.0), ict=None)
    assert timing["assessment"] != "CHASE"
    assert not any(r.startswith("session_") for r in timing["reasons"])


@pytest.mark.parametrize("side,strike", SIDES)
def test_truly_extended_without_local_base_is_still_session_chase(side, strike):
    _ticks(side, strike, [100.0, 25.0, 250.0, 240.0])
    timing = _assess(_event(side, strike, daily=860.0, peak=900.0), ict=None)
    assert timing["assessment"] == "CHASE"
    assert timing_blocks_entry(timing)[0] is True


# --- ict late-fade chase (same "already ran" read) -------------------------------------


def _late_fade(side: Side, strike: float, **overrides):
    from app.engines.ict_breakout_monitor import late_fade_chase_blocked

    s = _settings(
        ict_late_chase_block_enabled=True,
        ict_late_chase_min_peak_pct=75.0,
        ict_late_chase_max_live_velocity_3s=1.0,
        explosion_local_base_chase_max_move_pct=65.0,
        explosion_chase_use_local_base=False,
        **overrides,
    )
    event = _event(side, strike, daily=20.0, peak=900.0, v3=0.2)
    with patch("app.engines.ict_breakout_monitor.get_settings", return_value=s):
        return late_fade_chase_blocked(event, None)


@pytest.mark.parametrize("side,strike", SIDES)
def test_late_fade_does_not_block_a_round_trip_base(side, strike):
    _ticks(side, strike, [100.0, 250.0, 25.0, 28.0, 30.0])
    blocked, reason = _late_fade(side, strike)
    assert blocked is False, reason


@pytest.mark.parametrize("side,strike", SIDES)
def test_late_fade_still_blocks_a_real_late_chase(side, strike):
    _ticks(side, strike, [100.0, 25.0, 250.0, 240.0])
    blocked, reason = _late_fade(side, strike)
    assert blocked is True
    assert reason.startswith("ict_late_fade_chase_peak_900%")


@pytest.mark.parametrize("side,strike", SIDES)
def test_late_fade_unknown_order_and_switch_off_keep_old_block(side, strike):
    blocked, _ = _late_fade(side, strike)  # no detector state -> old read
    assert blocked is True
    _ticks(side, strike, [100.0, 250.0, 25.0, 28.0, 30.0])
    blocked, _ = _late_fade(side, strike, late_peak_since_low_enabled=False)
    assert blocked is True
