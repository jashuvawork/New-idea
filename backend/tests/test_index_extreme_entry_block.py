"""Index pinned at its day extreme against the trade blocks new entries (CE + PE mirror)."""

from datetime import datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from app.config import Settings
from app.engines import index_tick_helpers
from app.engines.index_lift_turn_guards import (
    index_extreme_entry_block_summary,
    index_extreme_entry_blocked,
    index_lift_turn_blocks_side,
)
from app.models.schemas import Side

IST = ZoneInfo("Asia/Kolkata")
AT_11 = datetime(2026, 12, 10, 11, 13, tzinfo=IST)


def _settings(**kw):
    # The guard is off by default since Dec 29; these tests exercise it switched on.
    return Settings(**{"index_extreme_entry_block_enabled": True, **kw})


@pytest.fixture
def session(monkeypatch):
    holder = {}

    def fake(symbol, snap=None):
        return dict(holder)

    monkeypatch.setattr(index_tick_helpers, "resolve_index_session", fake)

    def set_session(open_, hi, lo, last):
        holder.clear()
        holder.update({"open": open_, "hi": hi, "lo": lo, "last": last})

    return set_session


SNAP = SimpleNamespace(symbol="NIFTY", spot=0.0, spotChart=None)


# --- CALL: bottom of range + below open -------------------------------------------------

def test_call_blocked_at_day_low_below_open(session):
    # Dec 10 11:13 NIFTY: down 0.25% on the day, 15% off the low.
    session(26000.0, 26020.0, 25920.0, 25935.0)
    blocked, reason, meta = index_extreme_entry_blocked(
        "NIFTY", Side.CALL, SNAP, settings=_settings(), now=AT_11,
    )
    assert blocked is True
    assert reason == "index_at_day_low_blocks_call"
    assert meta["positionFromExtremePct"] == 15.0


def test_put_blocked_at_day_high_above_open(session):
    # Mirror: up on the day, 15% off the high.
    session(25900.0, 26000.0, 25900.0, 25985.0)
    blocked, reason, meta = index_extreme_entry_blocked(
        "NIFTY", Side.PUT, SNAP, settings=_settings(), now=AT_11,
    )
    assert blocked is True
    assert reason == "index_at_day_high_blocks_put"
    assert meta["positionFromExtremePct"] == 15.0


def test_call_allowed_near_low_when_index_above_open(session):
    # Near the low but still up on the day → not the losing pattern.
    session(25900.0, 26100.0, 25890.0, 25910.0)
    blocked, _, _ = index_extreme_entry_blocked(
        "NIFTY", Side.CALL, SNAP, settings=_settings(), now=AT_11,
    )
    assert blocked is False


def test_put_allowed_near_high_when_index_below_open(session):
    session(26100.0, 26110.0, 25900.0, 26090.0)
    blocked, _, _ = index_extreme_entry_blocked(
        "NIFTY", Side.PUT, SNAP, settings=_settings(), now=AT_11,
    )
    assert blocked is False


def test_call_allowed_once_index_leaves_bottom_band(session):
    # 25% off the low (above the 20% band) — a real turn is under way.
    session(26000.0, 26020.0, 25920.0, 25945.0)
    blocked, _, meta = index_extreme_entry_blocked(
        "NIFTY", Side.CALL, SNAP, settings=_settings(), now=AT_11,
    )
    assert blocked is False
    assert meta["positionFromExtremePct"] == 25.0


def test_put_allowed_once_index_leaves_top_band(session):
    session(25900.0, 26000.0, 25900.0, 25975.0)
    blocked, _, meta = index_extreme_entry_blocked(
        "NIFTY", Side.PUT, SNAP, settings=_settings(), now=AT_11,
    )
    assert blocked is False
    assert meta["positionFromExtremePct"] == 25.0


# --- window / switches / missing data --------------------------------------------------

@pytest.mark.parametrize("side,sess", [
    (Side.CALL, (26000.0, 26020.0, 25920.0, 25935.0)),
    (Side.PUT, (25900.0, 26000.0, 25900.0, 25985.0)),
])
def test_open_book_before_10_untouched(session, side, sess):
    session(*sess)
    blocked, _, _ = index_extreme_entry_blocked(
        "NIFTY", side, SNAP, settings=_settings(),
        now=datetime(2026, 12, 10, 9, 59, tzinfo=IST),
    )
    assert blocked is False


@pytest.mark.parametrize("side,sess", [
    (Side.CALL, (26000.0, 26020.0, 25920.0, 25935.0)),
    (Side.PUT, (25900.0, 26000.0, 25900.0, 25985.0)),
])
def test_disabled_switch(session, side, sess):
    session(*sess)
    blocked, _, _ = index_extreme_entry_blocked(
        "NIFTY", side, SNAP, settings=_settings(index_extreme_entry_block_enabled=False), now=AT_11,
    )
    assert blocked is False


@pytest.mark.parametrize("side", [Side.CALL, Side.PUT])
def test_fails_open_without_day_open(session, side):
    session(0.0, 26020.0, 25920.0, 25935.0)
    blocked, _, _ = index_extreme_entry_blocked(
        "NIFTY", side, SNAP, settings=_settings(), now=AT_11,
    )
    assert blocked is False


def test_symbol_outside_list_not_blocked(session):
    session(26000.0, 26020.0, 25920.0, 25935.0)
    blocked, _, _ = index_extreme_entry_blocked(
        "NIFTY", Side.CALL, SNAP,
        settings=_settings(index_lift_turn_symbols_csv="SENSEX"), now=AT_11,
    )
    assert blocked is False


def test_range_pct_configurable(session):
    session(26000.0, 26020.0, 25920.0, 25935.0)  # 15% off the low
    blocked, _, _ = index_extreme_entry_blocked(
        "NIFTY", Side.CALL, SNAP,
        settings=_settings(index_extreme_entry_block_range_pct=10.0), now=AT_11,
    )
    assert blocked is False


# --- wired into the shared lift-turn gate, ahead of the option-rip waiver ---------------

RIP = SimpleNamespace(tier="ELITE", velocity_3s=5.0)
ALL_DAY = dict(index_extreme_entry_block_start_hm="00:00", index_extreme_entry_block_end_hm="23:59")


def test_gate_blocks_call_even_with_option_rip_waiver(session):
    session(26000.0, 26020.0, 25920.0, 25935.0)
    blocked, reason, _ = index_lift_turn_blocks_side(
        "NIFTY", Side.CALL, SNAP, settings=_settings(**ALL_DAY), explosion_event=RIP,
    )
    assert blocked is True
    assert reason == "index_at_day_low_blocks_call"


def test_gate_blocks_put_even_with_option_rip_waiver(session):
    session(25900.0, 26000.0, 25900.0, 25985.0)
    blocked, reason, _ = index_lift_turn_blocks_side(
        "NIFTY", Side.PUT, SNAP, settings=_settings(**ALL_DAY), explosion_event=RIP,
    )
    assert blocked is True
    assert reason == "index_at_day_high_blocks_put"


@pytest.mark.parametrize("side", [Side.CALL, Side.PUT])
def test_gate_unchanged_when_guard_off(session, side):
    session(26000.0, 26020.0, 25920.0, 25935.0)
    blocked, reason, _ = index_lift_turn_blocks_side(
        "NIFTY", side, SNAP,
        settings=_settings(index_extreme_entry_block_enabled=False, **ALL_DAY),
        explosion_event=RIP,
    )
    assert blocked is False
    assert reason == "ok"


def test_summary_for_status_page():
    s = index_extreme_entry_block_summary(_settings())
    assert s["enabled"] is True
    assert s["rangePct"] == 20.0
    assert s["window"].startswith("10:00")
    assert set(s["reasons"]) == {"index_at_day_low_blocks_call", "index_at_day_high_blocks_put"}


@pytest.mark.parametrize("side", [Side.CALL, Side.PUT])
def test_off_by_default_since_dec29(session, side):
    """Owner, Dec 29: the block stopped the starts of the biggest moves (CE and PE alike)."""
    assert Settings().index_extreme_entry_block_enabled is False
    if side == Side.CALL:
        session(26000.0, 26020.0, 25920.0, 25935.0)  # bottom of the range, below the open
    else:
        session(25900.0, 26000.0, 25900.0, 25985.0)  # top of the range, above the open
    blocked, reason, _ = index_extreme_entry_blocked("NIFTY", side, SNAP, settings=Settings(), now=AT_11)
    assert blocked is False
    assert index_extreme_entry_block_summary(Settings())["enabled"] is False
    # The same day, switched on, still blocks (the off switch is what changed, not the check).
    on, _, _ = index_extreme_entry_blocked("NIFTY", side, SNAP, settings=_settings(), now=AT_11)
    assert on is True
