"""Owner rule (Dec 22, #1125) extended: a loss below the 25 % daily loss stop never blocks
the next trade. The session brakes #1125 left on any loss — same-side re-entry cooldown,
same-side elevated bar and the longer after-loss entry gap — now arm only past the stop.

Dec 23: a −₹2,436 loss (12 % of the book) blocked every CALL pick 12:48–13:47 and every
PUT pick 12:48–12:53. CALL and PUT paired.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

import pytest

from app.engines import symbol_cooldown as sc
from app.engines.capital_allocator import resolve_daily_loss_stop_inr
from app.engines.pretrade_validator import check_min_entry_interval
from app.engines.session_mode_feedback import session_same_side_loss_reentry_blocked
from app.models.schemas import AutoTraderState, Side

IST = ZoneInfo("Asia/Kolkata")


@pytest.fixture(autouse=True)
def _clean():
    sc.reset_symbol_cooldowns()
    yield
    sc.reset_symbol_cooldowns()


def _settings(**kw):
    s = sc.get_settings().model_copy()
    for k, v in kw.items():
        setattr(s, k, v)
    return s


def _closed_loss(side: Side, *, pnl: float = -2436.0, minutes_ago: float = 2.0) -> MagicMock:
    t = MagicMock()
    t.id = f"loss-SENSEX-{side.value}"
    t.symbol = "SENSEX"
    t.side = side
    t.strike = 83000.0
    t.strategyType = "EXPLOSIVE"
    t.exitReason = "explosion_never_green_hard_stop"
    t.pnlInr = pnl
    t.bestPnlPoints = 1.8
    t.closedAt = datetime.now(IST) - timedelta(minutes=minutes_ago)
    t.entryContext = {"selectionMode": "explosion"}
    return t


def _state(side: Side, pnl: float, *, minutes_ago: float = 2.0) -> AutoTraderState:
    st = AutoTraderState()
    st.closedPaperTrades = [_closed_loss(side, pnl=pnl, minutes_ago=minutes_ago)]
    st.lastExit = {"at": (datetime.now(IST) - timedelta(minutes=minutes_ago)).isoformat(), "pnlInr": pnl, "side": side.value}
    return st


def _book(pnl: float) -> None:
    sc.record_symbol_result("SENSEX", pnl, "explosion_never_green_hard_stop")


def _patched(s):
    return (
        patch("app.engines.symbol_cooldown.get_settings", return_value=s),
        patch("app.engines.session_mode_feedback.get_settings", return_value=s),
        patch("app.engines.pretrade_validator.get_settings", return_value=s),
        patch("app.engines.aligned_explosion_bypass.get_settings", return_value=s),
    )


def _run(s, fn):
    p1, p2, p3, p4 = _patched(s)
    with p1, p2, p3, p4:
        return fn()


def test_defaults():
    s = sc.get_settings()
    assert s.session_loss_brakes_require_daily_loss_stop is True
    assert s.daily_loss_stop_capital_pct == 0.25


@pytest.mark.parametrize("side", [Side.CALL, Side.PUT])
def test_small_loss_no_same_side_cooldown(side):
    s = _settings()
    _book(-2436.0)
    st = _state(side, -2436.0, minutes_ago=2)
    blocked, meta = _run(s, lambda: session_same_side_loss_reentry_blocked(st, symbol="NIFTY", side=side))
    assert not blocked
    assert meta.get("skip") == "below_daily_loss_stop"


@pytest.mark.parametrize("side", [Side.CALL, Side.PUT])
def test_small_loss_no_elevated_bar(side):
    s = _settings()
    _book(-2436.0)
    st = _state(side, -2436.0, minutes_ago=30)
    blocked, _ = _run(s, lambda: session_same_side_loss_reentry_blocked(st, symbol="SENSEX", side=side))
    assert not blocked


@pytest.mark.parametrize("side", [Side.CALL, Side.PUT])
def test_loss_past_stop_arms_same_side_cooldown(side):
    s = _settings()
    stop = float(_run(s, resolve_daily_loss_stop_inr))
    _book(-(stop + 1))
    st = _state(side, -(stop + 1), minutes_ago=2)
    blocked, meta = _run(s, lambda: session_same_side_loss_reentry_blocked(st, symbol="NIFTY", side=side))
    assert blocked
    assert meta["reason"] == "session_same_side_loss_reentry_cooldown"


@pytest.mark.parametrize("side", [Side.CALL, Side.PUT])
def test_switch_off_restores_any_loss_brake(side):
    s = _settings(session_loss_brakes_require_daily_loss_stop=False)
    _book(-182.0)
    st = _state(side, -182.0, minutes_ago=2)
    blocked, meta = _run(s, lambda: session_same_side_loss_reentry_blocked(st, symbol="NIFTY", side=side))
    assert blocked
    assert meta["reason"] == "session_same_side_loss_reentry_cooldown"


@pytest.mark.parametrize("side", [Side.CALL, Side.PUT])
def test_small_loss_gets_normal_post_exit_gap(side):
    s = _settings(min_seconds_between_entries=60, post_exit_min_seconds=120, post_loss_exit_min_seconds=300)
    _book(-2436.0)
    st = _state(side, -2436.0, minutes_ago=2.5)  # 150 s: past the 120 s exit gap, inside 300 s
    ok, reason = _run(s, lambda: check_min_entry_interval(st))
    assert ok, reason


@pytest.mark.parametrize("side", [Side.CALL, Side.PUT])
def test_loss_past_stop_keeps_after_loss_gap(side):
    s = _settings(min_seconds_between_entries=60, post_exit_min_seconds=120, post_loss_exit_min_seconds=300)
    stop = float(_run(s, resolve_daily_loss_stop_inr))
    _book(-(stop + 1))
    st = _state(side, -(stop + 1), minutes_ago=2.5)
    ok, reason = _run(s, lambda: check_min_entry_interval(st))
    assert not ok
    assert reason.startswith("pretrade_entry_interval_after_loss_")


@pytest.mark.parametrize("side", [Side.CALL, Side.PUT])
def test_switch_off_keeps_after_loss_gap_on_small_loss(side):
    s = _settings(
        min_seconds_between_entries=60, post_exit_min_seconds=120, post_loss_exit_min_seconds=300,
        session_loss_brakes_require_daily_loss_stop=False,
    )
    _book(-182.0)
    st = _state(side, -182.0, minutes_ago=2.5)
    ok, reason = _run(s, lambda: check_min_entry_interval(st))
    assert not ok
    assert reason.startswith("pretrade_entry_interval_after_loss_")


@pytest.mark.parametrize("side", [Side.CALL, Side.PUT])
def test_normal_exit_gap_still_applies_after_small_loss(side):
    s = _settings(min_seconds_between_entries=60, post_exit_min_seconds=120, post_loss_exit_min_seconds=300)
    _book(-2436.0)
    st = _state(side, -2436.0, minutes_ago=1)  # 60 s: inside the normal 120 s post-exit gap
    ok, reason = _run(s, lambda: check_min_entry_interval(st))
    assert not ok
    assert reason.startswith("pretrade_entry_interval_after_exit_")
