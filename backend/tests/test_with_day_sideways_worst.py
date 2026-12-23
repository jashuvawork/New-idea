"""WORST only from the sideways-session check: the side breadth is not against reads the day type
the session has without that check, so the explosion chase waiver can apply. Paired CE / PE."""

from datetime import datetime
from types import SimpleNamespace
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest

from app.config import Settings
from app.engines import index_tick_helpers
from app.engines import with_day_waivers as wd
from app.engines.day_adaptive_engine import classify_day_type, classify_day_type_with_cause
from app.engines.with_day_waivers import with_day_chase_waiver, with_day_waivers_summary
from app.models.schemas import Side

IST = ZoneInfo("Asia/Kolkata")
AT_11 = datetime(2026, 12, 23, 11, 0, tzinfo=IST)
REASON = "explosion_extended_chase_local_70%"
# Range 25800–26000, open 25900; early with-the-day pick for each side (pos 0.75, 0.19 % from open).
EARLY = {
    side: dict(zip(("open", "hi", "lo", "last"), v))
    for side, v in ((Side.CALL, (25900.0, 26000.0, 25800.0, 25950.0)), (Side.PUT, (25900.0, 26000.0, 25800.0, 25850.0)))
}
WITH = {Side.CALL: 0.02, Side.PUT: -0.02}   # 5-min index move with the side
AGREE = {Side.CALL: "BULLISH", Side.PUT: "BEARISH"}
AGAINST = {Side.CALL: "BEARISH", Side.PUT: "BULLISH"}


def _s(**kw):
    return Settings(**kw)


def _snap(bias):
    return SimpleNamespace(symbol="NIFTY", spot=0.0, spotChart=None, breadth=SimpleNamespace(bias=bias))


@pytest.fixture(autouse=True)
def _world(monkeypatch):
    wd.reset_with_day_waivers_state()
    w = {"sess": None, "net": 0.0, "dm": "MOMENTUM RALLY", "tier": "HIGH", "sideways": True,
         "policy_error": False}
    monkeypatch.setattr(index_tick_helpers, "resolve_index_session", lambda symbol, snap=None: dict(w["sess"]))
    monkeypatch.setattr(
        index_tick_helpers, "index_net_move_pct",
        lambda symbol, seconds, **_k: {"netPct": w["net"], "fromSecondsAgo": float(seconds), "ageSeconds": 0.5},
    )
    # The session day type the waiver reads first: WORST (sideways) unless a test says otherwise.
    monkeypatch.setattr(wd, "session_day_type", lambda symbol, snap, settings=None: "WORST")

    def policy(**_k):
        if w["policy_error"]:
            raise RuntimeError("no policy")
        return SimpleNamespace(day_mode=w["dm"], confidence_tier=w["tier"], day_type="WORST")

    monkeypatch.setattr("app.engines.entry_day_adaptive.resolve_entry_day_policy", policy)
    monkeypatch.setattr("app.engines.auto_trader.get_state", lambda: None)
    monkeypatch.setattr("app.engines.whipsaw_guards.is_bearish_sideways_session", lambda snaps: w["sideways"])
    monkeypatch.setattr("app.engines.chop_day_guards.is_chop_session", lambda snaps: False)
    monkeypatch.setattr("app.engines.chop_day_guards.in_momentum_rally_window", lambda *a, **k: True)
    yield w
    wd.reset_with_day_waivers_state()


def _check(world, side, bias, **settings_kw):
    world["sess"] = EARLY[side]
    world["net"] = WITH[side]
    return with_day_chase_waiver("NIFTY", side, _snap(bias), reason=REASON, settings=_s(**settings_kw), now=AT_11)


@pytest.mark.parametrize("side", [Side.CALL, Side.PUT])
@pytest.mark.parametrize("bias_of", ["agree", "neutral"])
def test_sideways_worst_waives_side_breadth_is_not_against(_world, side, bias_of):
    bias = AGREE[side] if bias_of == "agree" else "NEUTRAL"
    ok, meta = _check(_world, side, bias)
    assert ok is True
    assert meta["lane"] == "explosion" and meta["dayType"] == "WORST"
    assert meta["dayTypeForSide"] == "GOOD"
    assert meta["sidewaysWorst"]["cause"] == "bearish_sideways"
    assert meta["sidewaysWorst"]["dayTypeWithoutSideways"] == "GOOD"
    s = with_day_waivers_summary(_s(), now=AT_11)["chase"]
    assert s["explosionSidewaysWorstWaivedToday"] == 1 and s["waivedToday"] == 1
    assert s["explosionHeldByDayTypeToday"] == 0
    assert s["sidewaysWorstForSide"] is True


@pytest.mark.parametrize("side", [Side.CALL, Side.PUT])
def test_breadth_against_side_stays_held(_world, side):
    # Dec 17 shape: NIFTY 25600 CE on a WORST day with BEARISH breadth → still blocked (PE mirror).
    ok, meta = _check(_world, side, AGAINST[side])
    assert ok is False and meta["dayTypeHeld"] is True
    assert meta["sidewaysWorst"]["breadthAgainstSide"] is True
    assert "dayTypeForSide" not in meta
    assert with_day_waivers_summary(_s(), now=AT_11)["chase"]["explosionHeldByDayTypeToday"] == 1


@pytest.mark.parametrize("side", [Side.CALL, Side.PUT])
@pytest.mark.parametrize("dm,cause_without", [
    ("CHOP + RALLY", "chop_mode"),   # Nov 02 PE −₹26.7k day mode
    ("CHOP DAY", "chop_mode"),
])
def test_chop_day_mode_stays_held(_world, side, dm, cause_without):
    _world["dm"] = dm
    ok, meta = _check(_world, side, AGREE[side])
    assert ok is False and meta["dayTypeHeld"] is True
    assert meta["sidewaysWorst"]["dayTypeWithoutSideways"] == "CHOP"
    assert meta["sidewaysWorst"]["causeWithoutSideways"] == cause_without


@pytest.mark.parametrize("side", [Side.CALL, Side.PUT])
def test_expiry_worst_mode_stays_held(_world, side):
    _world["dm"] = "EXPIRY WORST"
    ok, meta = _check(_world, side, AGREE[side])
    assert ok is False
    assert meta["sidewaysWorst"]["cause"] == "expiry_worst_mode"


@pytest.mark.parametrize("side", [Side.CALL, Side.PUT])
def test_worst_from_other_cause_stays_held(_world, side):
    # Low-confidence chop session (not the sideways check) keeps WORST for both sides.
    _world["sideways"] = False
    _world["tier"] = "LOW"
    with patch("app.engines.chop_day_guards.is_chop_session", lambda snaps: True), \
         patch("app.engines.chop_day_guards.in_momentum_rally_window", lambda *a, **k: False):
        ok, meta = _check(_world, side, AGREE[side])
    assert ok is False
    assert meta["sidewaysWorst"]["cause"] == "low_tier_chop"


@pytest.mark.parametrize("side", [Side.CALL, Side.PUT])
def test_setting_off_keeps_worst_hold(_world, side):
    ok, meta = _check(_world, side, AGREE[side], with_day_chase_waiver_sideways_worst_enabled=False)
    assert ok is False and "sidewaysWorst" not in meta
    assert with_day_waivers_summary(
        _s(with_day_chase_waiver_sideways_worst_enabled=False), now=AT_11,
    )["chase"]["sidewaysWorstForSide"] is False


@pytest.mark.parametrize("side", [Side.CALL, Side.PUT])
def test_fails_closed(_world, side):
    _world["policy_error"] = True
    ok, meta = _check(_world, side, AGREE[side])
    assert ok is False and "error" in meta["sidewaysWorst"]


@pytest.mark.parametrize("side", [Side.CALL, Side.PUT])
def test_still_needs_with_day_index_checks(_world, side):
    # Index moving against the side over 5 min: blocked before the day type is read.
    _world["sess"] = EARLY[side]
    _world["net"] = -WITH[side]
    ok, meta = with_day_chase_waiver("NIFTY", side, _snap(AGREE[side]), reason=REASON, settings=_s(), now=AT_11)
    assert ok is False and "sidewaysWorst" not in meta


def test_classify_with_cause_matches_classify():
    snaps = {"NIFTY": _snap("BEARISH")}
    with patch("app.engines.whipsaw_guards.is_bearish_sideways_session", lambda s: True), \
         patch("app.engines.chop_day_guards.is_chop_session", lambda s: False), \
         patch("app.engines.chop_day_guards.in_momentum_rally_window", lambda *a, **k: True):
        assert classify_day_type_with_cause("MOMENTUM RALLY", "HIGH", snaps) == ("WORST", "bearish_sideways")
        assert classify_day_type("MOMENTUM RALLY", "HIGH", snaps) == "WORST"
        assert classify_day_type_with_cause("MOMENTUM RALLY", "HIGH", snaps, skip_sideways=True) == ("GOOD", "good")
        assert classify_day_type_with_cause("MOMENTUM RALLY", "ELITE", snaps, skip_sideways=True) == ("ELITE", "elite")
        assert classify_day_type_with_cause("EXPIRY WORST", "HIGH", snaps, skip_sideways=True) == ("WORST", "expiry_worst_mode")
        assert classify_day_type_with_cause("CHOP + RALLY", "HIGH", snaps, skip_sideways=True) == ("CHOP", "chop_mode")


def test_default_on():
    assert Settings().with_day_chase_waiver_sideways_worst_enabled is True
