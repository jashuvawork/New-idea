"""Shared pytest fixtures — isolate module-level state between tests.

Set NEXUSQUANT_TESTING before collection so ``Settings()`` ignores local ``.env``
(cloud VM paper-lab env otherwise drifts many tests vs CI).

Several engines keep process-level globals (detector history, cooldown maps, the
last composer brief, whipsaw/reentry timestamps, session gates). If a test leaves
one set, it silently changes the outcome of a later test in a different file —
producing order-dependent "flaky" failures (e.g. a leaked composer stand-down
brief later reads as `composer_stand_down`). Reset all of them around every test
so the suite result is stable regardless of collection order.
"""

import os

os.environ.setdefault("NEXUSQUANT_TESTING", "1")

from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

_IST = ZoneInfo("Asia/Kolkata")
# Deterministic "wall clock" for the suite. get_market_phase() and the capture/
# session time-windows read app.services.upstox.datetime.now(IST); without a fixed
# clock the suite result depends on the time of day it runs (e.g. incomplete settings
# mocks only reach the live-market capture-window code between 09:15–15:30 IST and
# crash). Freeze to a weekday mid-session time so time-windows are consistent, and
# let any test that needs a different phase patch get_market_phase locally.
_FROZEN_NOW = datetime(2026, 8, 12, 16, 30, 0, tzinfo=_IST)  # Wed 16:30 IST — CLOSED


class _FrozenDateTime(datetime):
    @classmethod
    def now(cls, tz=None):
        if tz is not None:
            return _FROZEN_NOW.astimezone(tz)
        return _FROZEN_NOW.replace(tzinfo=None)


def _reset_all_engine_globals() -> None:
    from app.config import reset_settings_for_tests

    reset_settings_for_tests()
    try:
        from app.config import get_settings

        object.__setattr__(get_settings(), "elite_trade_engine_enabled", False)
        object.__setattr__(get_settings(), "top_trades_only_strict_enabled", False)
        object.__setattr__(get_settings(), "symmetric_best_trade_capture_enabled", False)
        # No shared index_session_extremes.json between tests / xdist workers.
        object.__setattr__(get_settings(), "index_session_extremes_persist_enabled", False)
    except Exception:
        pass

    # Each reset is guarded so an import/signature change in one engine can't
    # disable isolation for all the others.
    def _safe(fn):
        try:
            fn()
        except Exception:
            pass

    from app.engines.explosion_detector import reset_detector_state_for_tests
    from app.engines.confidence_hold import reset_confidence_hold_state
    from app.engines.composer_market_monitor import reset_monitor_state
    from app.engines.symbol_cooldown import reset_symbol_cooldowns
    from app.engines.whipsaw_guards import reset_whipsaw_guards
    from app.engines.directional_lock import reset_directional_lock
    from app.engines.chop_day_guards import reset_session_guards
    from app.engines.capital_allocator import (
        reset_capital_for_tests,
        reset_session_profit_gate,
    )
    from app.engines.realtime_engine import reset_realtime_detector_state
    from app.engines.preorder_rejection_suppression import (
        reset_preorder_rejection_suppressions,
    )
    from app.engines.explosion_entry_guards import reset_post_win_afternoon_trap_latch
    from app.services.radar_health import reset_health_for_tests
    from app.services.radar_learning import reset_learning_state_for_tests
    from app.services.upstox_trade_manager import (
        reset_upstox_trade_manager_cache_for_tests,
    )
    from app.engines.building_ltp_monitor import reset_building_ltp_monitor_for_tests
    from app.engines.index_tick_helpers import reset_index_tick_helpers_for_tests
    from app.engines.index_session_dominant_trend import (
        reset_index_session_dominant_trend_for_tests,
    )
    from app.engines.instrument_cooldown import reset_instrument_cooldowns
    from app.engines.side_regime import reset_side_regime_for_tests
    from app.services.trade_store import reset_trade_store_cache

    for fn in (
        reset_trade_store_cache,
        reset_detector_state_for_tests,
        reset_building_ltp_monitor_for_tests,
        reset_index_tick_helpers_for_tests,
        reset_index_session_dominant_trend_for_tests,
        reset_instrument_cooldowns,
        reset_side_regime_for_tests,
        reset_confidence_hold_state,
        reset_monitor_state,
        reset_symbol_cooldowns,
        reset_whipsaw_guards,
        reset_directional_lock,
        reset_session_guards,
        reset_session_profit_gate,
        reset_capital_for_tests,
        reset_realtime_detector_state,
        reset_preorder_rejection_suppressions,
        reset_post_win_afternoon_trap_latch,
        reset_health_for_tests,
        reset_learning_state_for_tests,
        reset_upstox_trade_manager_cache_for_tests,
    ):
        _safe(fn)

    from app.engines.explosion_profit import _explosion_stop_at, _explosion_stop_cooldown_sec

    _explosion_stop_at.clear()
    _explosion_stop_cooldown_sec.clear()

    from app.engines import expiry_day_guards

    expiry_day_guards._expiry_session_active = False

    _safe(lambda: __import__("app.services.cvd_store", fromlist=["clear"]).clear())
    _safe(lambda: __import__("app.engines.chase_fresh_base", fromlist=["_reset_for_tests"])._reset_for_tests())
    # VWAP-wave shadow keeps per-index running averages; recorded observations in one test
    # must not add a "vwap" read to another test's funnel rows (order-dependent CI failure).
    _safe(lambda: __import__("app.engines.vwap_wave_shadow", fromlist=["reset_state"]).reset_state())


@pytest.fixture(autouse=True)
def _freeze_market_clock(monkeypatch):
    """Freeze the market wall-clock so time-of-day never changes suite results.

    get_market_phase() (app/services/upstox.py) reads the module-level `datetime`;
    freezing it there makes every caller deterministic. Tests that need a specific
    phase still override get_market_phase locally.
    """
    monkeypatch.setattr("app.services.upstox.datetime", _FrozenDateTime, raising=False)
    # With-the-day entry gate (09:45–15:45): 16:30 → outside the window, so tests that drive the
    # shared lift-turn gate don't change result with the time of day. Its own tests pass ``now``.
    monkeypatch.setattr(
        "app.engines.index_lift_turn_guards._with_day_now", lambda: _FROZEN_NOW, raising=False,
    )
    # Dated lot-size changes (SENSEX 20 -> 25 from Jan 1 2027) read the real date: tests that expect
    # SENSEX 20 failed from Jan 1 and would have stopped every deploy. tests/test_lot_size_changes.py
    # sets its own day and covers both sides of the switch.
    monkeypatch.setattr(
        "app.engines.capital_allocator._today_ist", lambda: _FROZEN_NOW.strftime("%Y-%m-%d"),
    )
    # Wide trail holds profit exits on explosion trades opened from 09:45; whether a test
    # trade qualifies would depend on the wall clock at openedAt. Pass-through for the suite;
    # tests/test_wide_trail_exit.py restores the real hook.
    monkeypatch.setattr(
        "app.engines.wide_trail_exit.apply_wide_trail_exit",
        lambda trade, *, exit_reason, pnl, **_kw: (exit_reason, pnl),
        raising=False,
    )
    yield


@pytest.fixture(autouse=True)
def _no_wall_clock_entry_cutoff(request, monkeypatch):
    """The 15:05 IST last-order clock reads the real time of day.

    Without this, every test that opens a trade fails whenever the suite runs after
    15:05 IST (Dec 08: five order-path tests). The cutoff's own tests opt out and
    drive the clock explicitly.
    """
    if "entry_cutoff" in request.module.__name__:
        yield
        return
    monkeypatch.setattr(
        "app.engines.session_timing.after_entry_cutoff", lambda symbol=None: False
    )
    yield


@pytest.fixture(autouse=True)
def _reset_module_globals_between_tests():
    _reset_all_engine_globals()
    yield
    _reset_all_engine_globals()


@pytest.fixture
def allow_both_entry_sides(monkeypatch):
    """PUT entry-logic tests: run with both sides allowed (production pauses PUT entries via
    entry_sides_csv="CALL"; the PUT logic must keep working for when it is switched back on)."""
    import app.engines.entry_side_pause as esp

    monkeypatch.setattr(esp, "allowed_entry_sides", lambda settings=None: esp.SIDES)
