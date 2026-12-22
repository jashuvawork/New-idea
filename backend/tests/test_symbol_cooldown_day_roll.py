"""Symbol loss streak is per IST day (Dec 22: Dec 21's −₹182 NIFTY loss made every NIFTY CALL
on Dec 22 require bullish breadth — 1,007 blocks, zero trades). CALL and PUT paired."""

from __future__ import annotations

from unittest.mock import patch

import pytest

from app.engines import symbol_cooldown as sc
from app.engines.symbol_cooldown import (
    entry_score_penalty,
    record_symbol_result,
    requires_breadth_alignment,
    reset_symbol_cooldowns,
    side_aligned_with_breadth,
    symbol_in_cooldown,
)


@pytest.fixture(autouse=True)
def _clean():
    reset_symbol_cooldowns()
    yield
    reset_symbol_cooldowns()


def _settings():
    s = sc.get_settings().model_copy()
    s.auto_trading_enabled = True
    s.symbol_loss_cooldown_seconds = 600
    s.reentry_score_penalty_per_loss = 5
    # Day-roll mechanics with the any-loss gates on; the 25 % rule is covered in
    # test_symbol_loss_gates_daily_stop.py.
    s.symbol_loss_gates_require_daily_loss_stop = False
    return s


@pytest.mark.parametrize("side,against", [("CALL", "BEARISH"), ("PUT", "BULLISH")])
def test_same_day_loss_still_demands_breadth(side, against):
    with patch("app.engines.symbol_cooldown.get_settings", return_value=_settings()):
        record_symbol_result("NIFTY", -182, "explosion_peak_keep_trail")
        assert requires_breadth_alignment("NIFTY") is True
        assert side_aligned_with_breadth(side, against) is False
        assert entry_score_penalty("NIFTY") == 5
        assert symbol_in_cooldown("NIFTY")[0] is True


@pytest.mark.parametrize("side,against", [("CALL", "BEARISH"), ("PUT", "BULLISH")])
def test_yesterdays_loss_is_forgotten_at_the_new_day(side, against):
    with patch("app.engines.symbol_cooldown.get_settings", return_value=_settings()):
        record_symbol_result("NIFTY", -182, "explosion_peak_keep_trail")
        sc._session_date = "2026-12-21"  # the process lived across midnight
        assert requires_breadth_alignment("NIFTY") is False
        assert entry_score_penalty("NIFTY") == 0
        assert symbol_in_cooldown("NIFTY")[0] is False
        assert sc.recent_win_rank_bonus("NIFTY") == 0.0


def test_yesterdays_win_bonus_and_streak_reset_together():
    with patch("app.engines.symbol_cooldown.get_settings", return_value=_settings()):
        record_symbol_result("SENSEX", -500, "adaptive_stop_loss")
        record_symbol_result("SENSEX", -500, "adaptive_stop_loss")
        assert entry_score_penalty("SENSEX") == 10
        sc._session_date = "2026-12-21"
        record_symbol_result("SENSEX", -100, "adaptive_stop_loss")  # first loss of the new day
        assert entry_score_penalty("SENSEX") == 5
