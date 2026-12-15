"""Post-win ladder guard scaled to the sizing book, with a short window (CE + PE).

Dec 15: SENSEX 84500 PE closed +Rs 614 (1 lot on the Rs 20k book) at 10:33:39 and 46 s
later the 84200 PE ladder entered and lost Rs 804. The old guard needed a Rs 2,000 win and
never saw production trades at all: collect_session_trades returns TradeRecords without a
``status`` field, and the helper skipped anything not marked CLOSED.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

import pytest

from app.config import Settings
from app.engines.chop_day_guards import (
    _last_closed_same_side_win,
    _post_win_window_elapsed,
    post_win_different_strike_explosion_blocked,
    post_win_min_win_inr,
)
from app.engines.pretrade_validator import TradeRecord
from tests.mock_defaults import settings_mock

IST = ZoneInfo("Asia/Kolkata")
WIN_CLOSED = datetime(2026, 12, 15, 10, 33, 39, tzinfo=IST)

SIDES = [
    pytest.param("PUT", 84500.0, 84200.0, id="PE"),
    pytest.param("CALL", 84500.0, 84800.0, id="CE"),
]


def _record(side: str, strike: float, pnl: float, closed: datetime | None = WIN_CLOSED) -> TradeRecord:
    return TradeRecord(
        symbol="SENSEX",
        side=side,
        pnl_inr=pnl,
        exit_reason="explosion_tp_rung_floor",
        strike=strike,
        trade_id=f"t-{side}-{strike}",
        mode="explosion",
        closed_at=closed.isoformat() if closed else "",
    )


def _candidate(side: str, strike: float):
    return SimpleNamespace(
        mode="explosion",
        symbol="SENSEX",
        side=side,
        strike=strike,
        premium=210.0,
        velocity_3s=0.6,
        explosion_event={},
        alert={},
    )


def _settings(**overrides):
    base = dict(
        session_post_win_different_strike_block_enabled=True,
        max_sizing_capital_inr=20_000.0,
        fallback_capital_inr=20_000.0,
        session_post_win_different_strike_min_win_capital_pct=0.02,
        session_post_win_different_strike_window_minutes=10.0,
    )
    base.update(overrides)
    return settings_mock(**base)


def _run(side, win_strike, cand_strike, *, pnl=614.0, now=None, closed=WIN_CLOSED, **overrides):
    """Evaluate the guard with real session trades flowing through the real helper."""
    settings = _settings(**overrides)
    trades = [_record(side, win_strike, pnl, closed)]
    current = now or (WIN_CLOSED + timedelta(seconds=46))

    class _FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return current if tz is None else current.astimezone(tz)

    with (
        patch("app.engines.chop_day_guards.get_settings", return_value=settings),
        patch("app.engines.chop_day_guards.datetime", _FrozenDatetime),
        patch("app.engines.pretrade_validator.collect_session_trades", return_value=trades),
        patch(
            "app.engines.explosion_entry_guards._post_session_win",
            return_value=(pnl > 0, {"lastPnlInr": pnl, "postSessionWin": pnl > 0}),
        ),
        patch("app.engines.session_timing.in_regular_explosion_session_window", return_value=True),
        patch("app.engines.session_timing.in_midday_chop_window", return_value=False),
        patch(
            "app.engines.session_mode_feedback.adjacent_strike_post_peak_keep_continuation",
            return_value=(False, {}),
        ),
        patch(
            "app.engines.session_mode_feedback.same_strike_post_win_fresh_base_reentry",
            return_value=(False, {}),
        ),
        patch("app.engines.chop_day_guards._chop_post_win_fresh_sudden_lift_ok", return_value=(False, "", {})),
    ):
        return post_win_different_strike_explosion_blocked(
            _candidate(side, cand_strike), MagicMock(), SimpleNamespace(closedPaperTrades=[]),
        )


def test_settings_defaults():
    s = Settings()
    assert s.session_post_win_different_strike_min_win_capital_pct == pytest.approx(0.02)
    assert s.session_post_win_different_strike_window_minutes == pytest.approx(10.0)
    assert s.session_post_win_different_strike_block_enabled is True


@pytest.mark.parametrize("side,win_strike,_cand", SIDES)
def test_helper_finds_trade_record_without_status(side, win_strike, _cand):
    rec = _record(side, win_strike, 614.0)
    assert not hasattr(rec, "status")
    with patch("app.engines.pretrade_validator.collect_session_trades", return_value=[rec]):
        found, meta = _last_closed_same_side_win(
            SimpleNamespace(), symbol="SENSEX", side=side, min_pnl_inr=400.0,
        )
    assert found is rec
    assert meta["lastWinStrike"] == win_strike
    assert meta["lastWinClosedAt"] == WIN_CLOSED.isoformat()


@pytest.mark.parametrize("side,win_strike,_cand", SIDES)
def test_helper_still_skips_open_rows(side, win_strike, _cand):
    row = SimpleNamespace(status="OPEN", symbol="SENSEX", side=side, pnl_inr=900.0, strike=win_strike)
    with patch("app.engines.pretrade_validator.collect_session_trades", return_value=[row]):
        found, _ = _last_closed_same_side_win(
            SimpleNamespace(), symbol="SENSEX", side=side, min_pnl_inr=400.0,
        )
    assert found is None


def test_min_win_is_two_pct_of_sizing_book():
    assert post_win_min_win_inr(_settings()) == pytest.approx(400.0)
    assert post_win_min_win_inr(_settings(max_sizing_capital_inr=100_000.0)) == pytest.approx(2000.0)


def test_min_win_pct_zero_falls_back_to_inr_floor():
    s = _settings(
        session_post_win_different_strike_min_win_capital_pct=0.0,
        session_post_win_different_strike_min_win_inr=2000.0,
    )
    assert post_win_min_win_inr(s) == pytest.approx(2000.0)


@pytest.mark.parametrize("side,win_strike,cand_strike", SIDES)
def test_dec15_ladder_blocked_46s_after_small_win(side, win_strike, cand_strike):
    blocked, reason, meta = _run(side, win_strike, cand_strike)
    assert blocked is True
    assert reason == "post_win_different_strike_explosion_ladder"
    assert meta["minWinInr"] == pytest.approx(400.0)
    assert meta["minutesSinceWin"] == pytest.approx(46 / 60, abs=0.01)


@pytest.mark.parametrize("side,win_strike,cand_strike", SIDES)
def test_allowed_after_window(side, win_strike, cand_strike):
    blocked, _, meta = _run(side, win_strike, cand_strike, now=WIN_CLOSED + timedelta(minutes=10, seconds=5))
    assert blocked is False
    assert meta["reason"] == "post_win_window_elapsed"


@pytest.mark.parametrize("side,win_strike,cand_strike", SIDES)
def test_same_strike_allowed(side, win_strike, cand_strike):
    blocked, _, meta = _run(side, win_strike, win_strike)
    assert blocked is False
    assert meta["reason"] == "same_strike_as_last_win"


@pytest.mark.parametrize("side,win_strike,cand_strike", SIDES)
def test_win_below_two_pct_allowed(side, win_strike, cand_strike):
    blocked, _, meta = _run(side, win_strike, cand_strike, pnl=350.0)
    assert blocked is False
    assert meta["reason"] == "win_below_min_inr"


@pytest.mark.parametrize("side,win_strike,cand_strike", SIDES)
def test_legacy_inr_floor_lets_dec15_through(side, win_strike, cand_strike):
    blocked, _, meta = _run(
        side, win_strike, cand_strike,
        session_post_win_different_strike_min_win_capital_pct=0.0,
        session_post_win_different_strike_min_win_inr=2000.0,
    )
    assert blocked is False
    assert meta["reason"] == "win_below_min_inr"


@pytest.mark.parametrize("side,win_strike,cand_strike", SIDES)
def test_window_zero_blocks_rest_of_session(side, win_strike, cand_strike):
    blocked, reason, _ = _run(
        side, win_strike, cand_strike,
        now=WIN_CLOSED + timedelta(hours=3),
        session_post_win_different_strike_window_minutes=0.0,
    )
    assert blocked is True
    assert reason == "post_win_different_strike_explosion_ladder"


@pytest.mark.parametrize("side,win_strike,cand_strike", SIDES)
def test_unknown_exit_time_does_not_block(side, win_strike, cand_strike):
    blocked, _, meta = _run(side, win_strike, cand_strike, closed=None)
    assert blocked is False
    assert meta["reason"] == "post_win_window_elapsed"


def test_window_elapsed_helper_handles_naive_and_bad_values():
    s = _settings()
    now = WIN_CLOSED + timedelta(minutes=5)
    assert _post_win_window_elapsed(WIN_CLOSED.replace(tzinfo=None).isoformat(), s, now) == (False, 5.0)
    assert _post_win_window_elapsed("not-a-time", s, now) == (True, None)
    assert _post_win_window_elapsed(WIN_CLOSED, _settings(session_post_win_different_strike_window_minutes=0), now) == (
        False,
        None,
    )
