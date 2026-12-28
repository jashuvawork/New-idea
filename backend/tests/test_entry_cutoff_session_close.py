"""Last order clock 15:05 IST + force-flat 15:15 IST (CE + PE paired).

Nov 20: a live NIFTY CE filled at 15:23 and was only reconciled flat the next
trading day. New index entries stop at 15:05 and every open leg is flattened at
15:15, ahead of the broker's intraday square-off.
"""

from __future__ import annotations

import asyncio
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest

from app.config import Settings
from app.engines import session_timing as st
from app.engines.replay_clock import install_replay_minutes, restore_replay_minutes
from app.engines.session_close_guard import live_session_close_force_exit_applies
from app.models.schemas import Side
from tests.mock_defaults import settings_mock

# These tests cover PUT entry logic too: run with both sides allowed (entry_sides_csv).
pytestmark = pytest.mark.usefixtures("allow_both_entry_sides")

IST = ZoneInfo("Asia/Kolkata")
SIDES = [("NIFTY", Side.CALL, 25850.0), ("SENSEX", Side.PUT, 83600.0)]


def _at(minute_of_day: int):
    return patch.object(st, "_minutes_now", return_value=minute_of_day)


def _live():
    return patch.object(st, "get_market_phase", return_value="LIVE_MARKET")


def test_defaults_entry_1505_force_exit_1515():
    s = Settings()
    assert s.entry_latest_enabled is True
    assert (s.entry_latest_hour, s.entry_latest_minute) == (15, 5)
    assert s.live_session_close_force_exit_enabled is True
    assert (s.live_session_close_force_exit_hour, s.live_session_close_force_exit_minute) == (15, 15)


@pytest.mark.parametrize("minute,ok", [(15 * 60 + 4, True), (15 * 60 + 5, False), (15 * 60 + 20, False)])
def test_entries_allowed_stop_at_1505(minute, ok):
    with _live(), _at(minute):
        allowed, reason = st.entries_allowed_now()
    assert allowed is ok
    if not ok:
        assert reason == "after_entry_cutoff_15:05_IST"


def test_cutoff_disabled_keeps_entries_open():
    s = settings_mock(entry_latest_enabled=False)
    with patch.object(st, "get_settings", return_value=s), _live(), _at(15 * 60 + 20):
        assert st.entries_allowed_now() == (True, "ok")
        assert st.after_entry_cutoff("NIFTY") is False


def test_commodity_symbol_not_cut_off():
    with _at(15 * 60 + 30), patch(
        "app.services.instrument_registry.is_commodity", return_value=True
    ):
        assert st.after_entry_cutoff("CRUDEOIL") is False


@pytest.mark.parametrize("sym,side,strike", SIDES)
def test_open_from_candidate_refuses_after_1505(sym, side, strike):
    """Hard stop on every auto path (selector + lift-confirm retries), CE and PE alike."""
    from app.engines import auto_trader as at

    cand = SimpleNamespace(symbol=sym, side=side, strike=strike, premium=100.0, mode="explosion")
    with _at(15 * 60 + 5), patch(
        "app.engines.capital_allocator.entry_symbol_allowed", return_value=(True, "ok")
    ):
        opened, reason = asyncio.run(at._open_from_candidate(cand, SimpleNamespace()))
    assert opened is False and reason == "after_entry_cutoff_15:05_IST"


def _close_applies(minute: int) -> bool:
    s = settings_mock(enable_live_trading=True, auto_trading_enabled=True)
    token = install_replay_minutes(lambda: minute)
    try:
        with patch(
            "app.engines.session_close_guard.get_market_phase", return_value="LIVE_MARKET"
        ), patch("app.engines.session_close_guard.datetime") as mock_dt:
            mock_dt.now.return_value = datetime(2026, 12, 8, minute // 60, minute % 60, tzinfo=IST)
            return live_session_close_force_exit_applies(s)
    finally:
        restore_replay_minutes(token)


def test_force_exit_at_1515_not_before():
    assert _close_applies(15 * 60 + 14) is False
    assert _close_applies(15 * 60 + 15) is True
    assert _close_applies(15 * 60 + 25) is True
