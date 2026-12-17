"""Opposite-side block chain release (Dec 17): a chained block lets the blocked side through after
180 s when its index is with the day. CALL on by default; PUT mirrored and tested (off by default —
documented asymmetry, the PUT release lost in the 37-session replay)."""

from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest

from app.config import Settings
from app.engines import index_tick_helpers
from app.engines import preorder_rejection_suppression as prs
from app.engines.preorder_rejection_suppression import (
    opposite_side_block_summary,
    opposite_side_chain_release,
    reset_preorder_rejection_suppressions,
    suppress_after_preorder_rejection,
    symbol_opposite_side_preorder_blocked,
)
from app.models.schemas import Side

IST = ZoneInfo("Asia/Kolkata")
T0 = datetime(2026, 12, 17, 10, 3, 52, tzinfo=IST)
FADE = "exec_premium_fading_at_execution"
OPP = {Side.CALL: Side.PUT, Side.PUT: Side.CALL}
# NIFTY day range 25458–25617. CALL position = (spot − lo)/range, PUT = (hi − spot)/range.
LO, HI = 25458.0, 25617.0
WITH_DAY = {Side.CALL: 25585.0, Side.PUT: 25490.0}    # position 0.80 in the trade's direction
NOT_WITH = {Side.CALL: 25530.0, Side.PUT: 25545.0}    # position 0.45
BOTH = dict(preorder_reject_opposite_side_chain_release_sides_csv="CALL,PUT")


@pytest.fixture(autouse=True)
def _reset():
    reset_preorder_rejection_suppressions()
    yield
    reset_preorder_rejection_suppressions()


@pytest.fixture
def settings():
    holder = {"s": Settings()}

    def set_settings(**kw):
        holder["s"] = Settings(**kw)
        return holder["s"]

    with patch("app.engines.preorder_rejection_suppression.get_settings", side_effect=lambda: holder["s"]):
        yield set_settings


@pytest.fixture
def index(monkeypatch):
    holder = {"last": WITH_DAY[Side.CALL]}
    monkeypatch.setattr(
        index_tick_helpers,
        "resolve_index_session",
        lambda symbol, snap=None: {"open": 25520.0, "hi": HI, "lo": LO, "last": holder["last"]},
    )

    def set_spot(spot):
        holder["last"] = spot

    return set_spot


def _cand(side: Side, strike: float = 25550.0, symbol: str = "NIFTY"):
    snap = SimpleNamespace(symbol=symbol, spot=0.0, optionExpiry="2026-12-22", spotChart=None)
    return SimpleNamespace(symbol=symbol, side=side, strike=strike, snap=snap, mode="explosion",
                           strategy_type="EXPLOSIVE", explosion_event=None, alert=None)


def _reject(side: Side, at: datetime, symbol: str = "NIFTY"):
    assert suppress_after_preorder_rejection(_cand(side, symbol=symbol), FADE, now=at)


def _chain(rejected: Side, seconds=(0, 50, 100, 150, 200)):
    for s in seconds:
        _reject(rejected, T0 + timedelta(seconds=s))


def test_defaults():
    s = Settings()
    assert s.preorder_reject_opposite_side_suppression_seconds == 180
    assert s.preorder_reject_opposite_side_chain_release_enabled is True
    assert s.preorder_reject_opposite_side_chain_release_sides_csv == "CALL"
    assert s.preorder_reject_opposite_side_chain_release_after_seconds == 180.0
    assert s.preorder_reject_opposite_side_chain_release_min_position == 0.70


@pytest.mark.parametrize("blocked", [Side.CALL, Side.PUT])
def test_chain_start_kept_while_rejects_restart_the_block(settings, index, blocked):
    _chain(OPP[blocked])
    key = ("NIFTY", blocked.value)
    assert prs._symbol_opposite_chain_start[key] == T0
    assert prs._symbol_opposite_suppressed_until[key] == T0 + timedelta(seconds=380)
    # Block lapses, then a fresh reject starts a new chain.
    later = T0 + timedelta(seconds=400)
    assert symbol_opposite_side_preorder_blocked(_cand(blocked), now=later)[0] is False
    _reject(OPP[blocked], later)
    assert prs._symbol_opposite_chain_start[key] == later


@pytest.mark.parametrize("blocked", [Side.CALL, Side.PUT])
def test_first_180s_always_blocked(settings, index, blocked):
    settings(**BOTH)
    index(WITH_DAY[blocked])
    _chain(OPP[blocked])
    blocked_now, reason = symbol_opposite_side_preorder_blocked(_cand(blocked), now=T0 + timedelta(seconds=170))
    assert blocked_now is True
    assert reason == f"preorder_opposite_side_after_{OPP[blocked].value.lower()}_fade_reject"


def test_call_released_after_180s_when_index_with_the_day(settings, index):
    index(WITH_DAY[Side.CALL])
    _chain(Side.PUT)
    at = T0 + timedelta(seconds=210)
    assert symbol_opposite_side_preorder_blocked(_cand(Side.CALL), now=at)[0] is False
    summary = opposite_side_block_summary(now=at)
    assert summary["chainRelease"]["releasedToday"]["CALL"] == 1
    assert summary["chainRelease"]["last"]["CALL"]["positionInDirection"] == pytest.approx(0.8, abs=5e-3)
    assert summary["activeBlocks"]["NIFTY:CALL"]["chainStart"] == "10:03:52"


def test_put_not_released_by_default(settings, index):
    # Mirror of the CALL case: index near the day low (PUT with the day), chained CALL rejects.
    index(WITH_DAY[Side.PUT])
    _chain(Side.CALL)
    at = T0 + timedelta(seconds=210)
    assert symbol_opposite_side_preorder_blocked(_cand(Side.PUT), now=at)[0] is True
    assert opposite_side_block_summary(now=at)["chainRelease"]["releasedToday"]["PUT"] == 0


@pytest.mark.parametrize("blocked", [Side.CALL, Side.PUT])
def test_mirrored_release_when_both_sides_enabled(settings, index, blocked):
    settings(**BOTH)
    index(WITH_DAY[blocked])
    _chain(OPP[blocked])
    ok, meta = opposite_side_chain_release(_cand(blocked), now=T0 + timedelta(seconds=210))
    assert ok is True and meta["side"] == blocked.value
    assert meta["positionInDirection"] == pytest.approx(0.8, abs=5e-3)


@pytest.mark.parametrize("blocked", [Side.CALL, Side.PUT])
def test_kept_blocked_when_index_not_with_the_day(settings, index, blocked):
    settings(**BOTH)
    index(NOT_WITH[blocked])
    _chain(OPP[blocked])
    at = T0 + timedelta(seconds=210)
    assert symbol_opposite_side_preorder_blocked(_cand(blocked), now=at)[0] is True
    ok, meta = opposite_side_chain_release(_cand(blocked), now=at, record=False)
    assert ok is False and meta["positionInDirection"] < 0.70


@pytest.mark.parametrize("blocked", [Side.CALL, Side.PUT])
def test_fails_closed_without_index_range(settings, index, monkeypatch, blocked):
    settings(**BOTH)
    _chain(OPP[blocked])
    monkeypatch.setattr(index_tick_helpers, "resolve_index_session",
                        lambda symbol, snap=None: {"open": 0.0, "hi": 0.0, "lo": 0.0, "last": 0.0})
    at = T0 + timedelta(seconds=210)
    assert symbol_opposite_side_preorder_blocked(_cand(blocked), now=at)[0] is True
    assert opposite_side_chain_release(_cand(blocked), now=at, record=False)[1]["indexUnknown"] is True


@pytest.mark.parametrize("blocked", [Side.CALL, Side.PUT])
def test_switch_off_restores_old_block(settings, index, blocked):
    settings(preorder_reject_opposite_side_chain_release_enabled=False, **BOTH)
    index(WITH_DAY[blocked])
    _chain(OPP[blocked])
    assert symbol_opposite_side_preorder_blocked(_cand(blocked), now=T0 + timedelta(seconds=210))[0] is True


@pytest.mark.parametrize("blocked", [Side.CALL, Side.PUT])
def test_other_index_untouched(settings, index, blocked):
    settings(**BOTH)
    index(WITH_DAY[blocked])
    _chain(OPP[blocked])
    # SENSEX had no reject: never blocked, never "released".
    assert symbol_opposite_side_preorder_blocked(_cand(blocked, symbol="SENSEX"), now=T0 + timedelta(seconds=210))[0] is False
    assert opposite_side_block_summary(now=T0 + timedelta(seconds=210))["chainRelease"]["releasedToday"][blocked.value] == 0


def test_dec17_nifty_shape(settings, index):
    # Dec 17: NIFTY PE fade rejects 10:03:52, 10:04:12, 10:05:33, 10:06:24, 10:07:21 kept CALL
    # blocked to 10:10:21. Index (CALL position): 0.66 at 10:05, 0.88 at 10:07:30, 0.45 at 10:08.
    for hhmmss in ("10:03:52", "10:04:12", "10:05:33", "10:06:24", "10:07:21"):
        h, m, s = (int(x) for x in hhmmss.split(":"))
        _reject(Side.PUT, T0.replace(hour=h, minute=m, second=s))
    call = _cand(Side.CALL, strike=25500.0)
    index(LO + 0.66 * (HI - LO))
    assert symbol_opposite_side_preorder_blocked(call, now=T0.replace(minute=5, second=0))[0] is True
    index(LO + 0.88 * (HI - LO))
    assert symbol_opposite_side_preorder_blocked(call, now=T0.replace(minute=7, second=30))[0] is False
    index(LO + 0.45 * (HI - LO))
    assert symbol_opposite_side_preorder_blocked(call, now=T0.replace(minute=8, second=0))[0] is True


def test_session_rollover_clears_chains(settings, index):
    _chain(Side.PUT)
    next_day = T0 + timedelta(days=1)
    assert symbol_opposite_side_preorder_blocked(_cand(Side.CALL), now=next_day)[0] is False
    assert prs._symbol_opposite_chain_start == {}


def test_selector_filter_keeps_released_call(settings, index):
    from app.engines.trade_selector import _exclude_preorder_rejected_candidates

    index(WITH_DAY[Side.CALL])
    _chain(Side.PUT)
    call = _cand(Side.CALL)
    with patch("app.engines.preorder_rejection_suppression.datetime") as dt_mock:
        dt_mock.now.return_value = T0 + timedelta(seconds=210)
        assert _exclude_preorder_rejected_candidates([call]) == [call]
        index(NOT_WITH[Side.CALL])
        assert _exclude_preorder_rejected_candidates([call]) == []


def test_health_status_exposes_summary(settings, index):
    from app.routers.health import _opposite_side_block_status

    out = _opposite_side_block_status(Settings())
    assert out["chainRelease"]["sides"] == ["CALL"]
    assert out["chainRelease"]["minPosition"] == 0.70
