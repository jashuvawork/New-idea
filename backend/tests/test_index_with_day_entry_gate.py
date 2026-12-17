"""Trade with the day: post-open entries need the index near its day extreme in the trade's
direction (CALL near the high, PUT mirror near the low). Paired CE + PE tests."""

from datetime import datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from app.config import Settings
from app.engines import index_lift_turn_guards as guards
from app.engines import index_tick_helpers
from app.engines.index_lift_turn_guards import (
    index_lift_turn_blocks_side,
    index_with_day_entry_blocked,
    index_with_day_entry_gate_summary,
)
from app.models.schemas import Side

IST = ZoneInfo("Asia/Kolkata")
AT_12 = datetime(2026, 12, 14, 12, 0, tzinfo=IST)
SNAP = SimpleNamespace(symbol="NIFTY", spot=0.0, spotChart=None)


def _settings(**kw):
    # Gate is off by default since Dec 17; behaviour tests switch it on explicitly.
    kw.setdefault("index_with_day_entry_gate_enabled", True)
    return Settings(**kw)


@pytest.fixture
def session(monkeypatch):
    holder = {}
    monkeypatch.setattr(index_tick_helpers, "resolve_index_session", lambda symbol, snap=None: dict(holder))

    def set_session(open_, hi, lo, last):
        holder.clear()
        holder.update({"open": open_, "hi": hi, "lo": lo, "last": last})

    return set_session


# Range 25800–26000. CALL position = (last − 25800) / 200; PUT position = (26000 − last) / 200.
CALL_MID = (25900.0, 26000.0, 25800.0, 25870.0)   # CALL 0.35 (Dec 14 13:36 NIFTY CE)
PUT_MID = (25900.0, 26000.0, 25800.0, 25930.0)    # PUT 0.35 (mirror)
CALL_HIGH = (25900.0, 26000.0, 25800.0, 25980.0)  # CALL 0.90 (winners' median)
PUT_LOW = (25900.0, 26000.0, 25800.0, 25820.0)    # PUT 0.90 (mirror)


def test_defaults():
    assert Settings().index_with_day_entry_gate_enabled is False
    s = _settings()
    assert s.index_with_day_entry_min_position == 0.70
    assert (s.index_with_day_entry_start_hm, s.index_with_day_entry_end_hm) == ("09:45", "15:45")


def test_call_blocked_mid_range(session):
    session(*CALL_MID)
    blocked, reason, meta = index_with_day_entry_blocked("NIFTY", Side.CALL, SNAP, settings=_settings(), now=AT_12)
    assert blocked is True
    assert reason == "index_not_with_day_blocks_call"
    assert meta["positionInDirection"] == 0.35 and meta["minPosition"] == 0.70


def test_put_blocked_mid_range(session):
    session(*PUT_MID)
    blocked, reason, meta = index_with_day_entry_blocked("NIFTY", Side.PUT, SNAP, settings=_settings(), now=AT_12)
    assert blocked is True
    assert reason == "index_not_with_day_blocks_put"
    assert meta["positionInDirection"] == 0.35


def test_call_allowed_near_day_high(session):
    session(*CALL_HIGH)
    blocked, reason, meta = index_with_day_entry_blocked("NIFTY", Side.CALL, SNAP, settings=_settings(), now=AT_12)
    assert (blocked, reason) == (False, "ok")
    assert meta["positionInDirection"] == 0.9


def test_put_allowed_near_day_low(session):
    session(*PUT_LOW)
    blocked, reason, meta = index_with_day_entry_blocked("NIFTY", Side.PUT, SNAP, settings=_settings(), now=AT_12)
    assert (blocked, reason) == (False, "ok")
    assert meta["positionInDirection"] == 0.9


@pytest.mark.parametrize("side,sess", [
    (Side.CALL, (25900.0, 26000.0, 25800.0, 25940.0)),  # CALL exactly 0.70
    (Side.PUT, (25900.0, 26000.0, 25800.0, 25860.0)),   # PUT exactly 0.70
])
def test_threshold_is_inclusive(session, side, sess):
    session(*sess)
    blocked, _, _ = index_with_day_entry_blocked("NIFTY", side, SNAP, settings=_settings(), now=AT_12)
    assert blocked is False


@pytest.mark.parametrize("side,sess", [(Side.CALL, CALL_MID), (Side.PUT, PUT_MID)])
@pytest.mark.parametrize("hh,mm", [(9, 30), (9, 44), (15, 45), (15, 50)])
def test_outside_post_open_window_untouched(session, side, sess, hh, mm):
    # 09:15–09:45 open book is frozen; nothing after 15:45.
    session(*sess)
    blocked, _, _ = index_with_day_entry_blocked(
        "NIFTY", side, SNAP, settings=_settings(), now=datetime(2026, 12, 14, hh, mm, tzinfo=IST),
    )
    assert blocked is False


@pytest.mark.parametrize("side,sess", [(Side.CALL, CALL_MID), (Side.PUT, PUT_MID)])
def test_blocks_from_0945(session, side, sess):
    session(*sess)
    blocked, _, _ = index_with_day_entry_blocked(
        "NIFTY", side, SNAP, settings=_settings(), now=datetime(2026, 12, 14, 9, 45, tzinfo=IST),
    )
    assert blocked is True


@pytest.mark.parametrize("side,sess", [(Side.CALL, CALL_MID), (Side.PUT, PUT_MID)])
def test_disabled_switch(session, side, sess):
    session(*sess)
    blocked, _, _ = index_with_day_entry_blocked(
        "NIFTY", side, SNAP, settings=_settings(index_with_day_entry_gate_enabled=False), now=AT_12,
    )
    assert blocked is False


@pytest.mark.parametrize("side,sess", [(Side.CALL, CALL_MID), (Side.PUT, PUT_MID)])
def test_min_position_configurable(session, side, sess):
    session(*sess)
    blocked, _, _ = index_with_day_entry_blocked(
        "NIFTY", side, SNAP, settings=_settings(index_with_day_entry_min_position=0.30), now=AT_12,
    )
    assert blocked is False


@pytest.mark.parametrize("side", [Side.CALL, Side.PUT])
@pytest.mark.parametrize("sess", [
    (25900.0, 0.0, 0.0, 25870.0),        # no range yet
    (25900.0, 26000.0, 26000.0, 26000.0),  # flat range
    (25900.0, 26000.0, 25800.0, 0.0),    # no spot
])
def test_fails_open_without_range(session, side, sess):
    session(*sess)
    blocked, _, _ = index_with_day_entry_blocked("NIFTY", side, SNAP, settings=_settings(), now=AT_12)
    assert blocked is False


@pytest.mark.parametrize("side,sess", [(Side.CALL, CALL_MID), (Side.PUT, PUT_MID)])
def test_symbol_outside_list_not_blocked(session, side, sess):
    session(*sess)
    blocked, _, _ = index_with_day_entry_blocked(
        "NIFTY", side, SNAP, settings=_settings(index_lift_turn_symbols_csv="SENSEX"), now=AT_12,
    )
    assert blocked is False


# --- wired into the shared lift-turn gate (pretrade + exec), ahead of every waiver -----------

RIP = SimpleNamespace(tier="ELITE", velocity_3s=5.0)


@pytest.fixture
def at_noon(monkeypatch):
    monkeypatch.setattr(guards, "_with_day_now", lambda: AT_12)


@pytest.mark.parametrize("side,sess,reason", [
    (Side.CALL, CALL_MID, "index_not_with_day_blocks_call"),
    (Side.PUT, PUT_MID, "index_not_with_day_blocks_put"),
])
def test_shared_gate_blocks_even_with_option_rip_waiver(session, at_noon, side, sess, reason):
    session(*sess)
    blocked, got, meta = index_lift_turn_blocks_side(
        "NIFTY", side, SNAP, settings=_settings(), explosion_event=RIP,
    )
    assert blocked is True
    assert got == reason
    assert meta["mode"] == "index_with_day_entry_gate"


@pytest.mark.parametrize("side,sess", [(Side.CALL, CALL_HIGH), (Side.PUT, PUT_LOW)])
def test_shared_gate_passes_with_the_day(session, at_noon, side, sess):
    session(*sess)
    blocked, reason, _ = index_lift_turn_blocks_side(
        "NIFTY", side, SNAP, settings=_settings(), explosion_event=RIP,
    )
    assert (blocked, reason) == (False, "ok")


@pytest.mark.parametrize("side,sess", [(Side.CALL, CALL_MID), (Side.PUT, PUT_MID)])
def test_shared_gate_unchanged_when_switch_off(session, at_noon, side, sess):
    session(*sess)
    blocked, reason, _ = index_lift_turn_blocks_side(
        "NIFTY", side, SNAP, settings=_settings(index_with_day_entry_gate_enabled=False),
        explosion_event=RIP,
    )
    assert (blocked, reason) == (False, "ok")


def test_suite_clock_is_outside_window():
    # conftest freezes the gate's clock at 16:30 IST so other suites stay deterministic.
    assert guards._with_day_now().hour == 16


def test_summary_for_status_page():
    s = index_with_day_entry_gate_summary(_settings())
    assert s["enabled"] is True and s["minPosition"] == 0.70
    assert s["window"].startswith("09:45")
    assert set(s["reasons"]) == {"index_not_with_day_blocks_call", "index_not_with_day_blocks_put"}


@pytest.mark.parametrize("side,sess", [(Side.CALL, CALL_MID), (Side.PUT, PUT_MID)])
def test_default_settings_do_not_block_mid_range(session, side, sess):
    """Off by default: neither CE nor PE is blocked mid-range."""
    session(*sess)
    blocked, _, _ = index_with_day_entry_blocked("NIFTY", side, SNAP, settings=Settings(), now=AT_12)
    assert blocked is False
