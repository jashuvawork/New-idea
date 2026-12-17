"""With-the-day gate as a SHADOW: live gate off, same check records would-blocks, never blocks.
Paired CE + PE tests."""

import json
from datetime import datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from app.config import Settings
from app.engines import index_tick_helpers
from app.engines import with_day_gate_shadow as shadow
from app.engines.index_lift_turn_guards import (
    index_lift_turn_blocks_side,
    index_with_day_entry_blocked,
    index_with_day_entry_shadow,
)
from app.models.schemas import Side

IST = ZoneInfo("Asia/Kolkata")
AT_12 = datetime(2026, 12, 17, 12, 0, tzinfo=IST)
SNAP = SimpleNamespace(symbol="NIFTY", spot=0.0, spotChart=None)
# Range 25800–26000. CALL pos = (last − 25800)/200; PUT pos = (26000 − last)/200.
CALL_MID = (25900.0, 26000.0, 25800.0, 25870.0)   # CALL 0.35
PUT_MID = (25900.0, 26000.0, 25800.0, 25930.0)    # PUT 0.35
CALL_HIGH = (25900.0, 26000.0, 25800.0, 25980.0)  # CALL 0.90
PUT_LOW = (25900.0, 26000.0, 25800.0, 25820.0)    # PUT 0.90


@pytest.fixture
def session(monkeypatch):
    holder = {}
    monkeypatch.setattr(index_tick_helpers, "resolve_index_session", lambda symbol, snap=None: dict(holder))

    def set_session(open_, hi, lo, last):
        holder.clear()
        holder.update({"open": open_, "hi": hi, "lo": lo, "last": last})

    return set_session


@pytest.fixture
def rows(monkeypatch):
    shadow.reset_for_tests()
    out = []
    from app.services import radar_learning

    monkeypatch.setattr(radar_learning, "record_with_day_gate_shadow", lambda date, ev, cur=None: out.extend(ev))
    yield out
    shadow.reset_for_tests()


def _cand(side, strike=25900.0):
    return SimpleNamespace(symbol="NIFTY", side=side, strike=strike, premium=150.0, tier="ELITE",
                           mode="explosion", score=250.0)


def test_defaults_gate_off_shadow_on():
    s = Settings()
    assert s.index_with_day_entry_gate_enabled is False
    assert s.index_with_day_entry_shadow_enabled is True


@pytest.mark.parametrize("side,sess", [(Side.CALL, CALL_MID), (Side.PUT, PUT_MID)])
def test_live_gate_off_never_blocks(session, side, sess):
    session(*sess)
    blocked, _, _ = index_with_day_entry_blocked("NIFTY", side, SNAP, settings=Settings(), now=AT_12)
    assert blocked is False
    blocked, reason, _ = index_lift_turn_blocks_side("NIFTY", side, SNAP, settings=Settings())
    assert not reason.startswith("index_not_with_day")


@pytest.mark.parametrize("side,sess,reason", [
    (Side.CALL, CALL_MID, "index_not_with_day_blocks_call"),
    (Side.PUT, PUT_MID, "index_not_with_day_blocks_put"),
])
def test_shadow_would_block_mid_range(session, side, sess, reason):
    session(*sess)
    meta = index_with_day_entry_shadow("NIFTY", side, SNAP, settings=Settings(), now=AT_12)
    assert meta["wouldBlock"] is True and meta["reason"] == reason
    assert meta["positionInDirection"] == 0.35 and meta["shadowOnly"] is True


@pytest.mark.parametrize("side,sess", [(Side.CALL, CALL_HIGH), (Side.PUT, PUT_LOW)])
def test_shadow_passes_with_the_day(session, side, sess):
    session(*sess)
    meta = index_with_day_entry_shadow("NIFTY", side, SNAP, settings=Settings(), now=AT_12)
    assert meta["wouldBlock"] is False and meta["reason"] == "ok"


@pytest.mark.parametrize("side,sess", [(Side.CALL, CALL_MID), (Side.PUT, PUT_MID)])
def test_shadow_silent_when_live_gate_on_or_shadow_off(session, side, sess):
    session(*sess)
    assert index_with_day_entry_shadow(
        "NIFTY", side, SNAP, settings=Settings(index_with_day_entry_gate_enabled=True), now=AT_12,
    ) == {}
    assert index_with_day_entry_shadow(
        "NIFTY", side, SNAP, settings=Settings(index_with_day_entry_shadow_enabled=False), now=AT_12,
    ) == {}


@pytest.mark.parametrize("side,sess", [(Side.CALL, CALL_MID), (Side.PUT, PUT_MID)])
def test_shadow_outside_window(session, side, sess):
    session(*sess)
    early = datetime(2026, 12, 17, 9, 30, tzinfo=IST)
    assert index_with_day_entry_shadow("NIFTY", side, SNAP, settings=Settings(), now=early) == {}


@pytest.mark.parametrize("side,sess", [(Side.CALL, CALL_MID), (Side.PUT, PUT_MID)])
def test_check_candidate_records_once_per_minute(session, rows, side, sess):
    session(*sess)
    c = _cand(side)
    m1 = shadow.check_candidate(c, SNAP, settings=Settings(), now=AT_12)
    m2 = shadow.check_candidate(c, SNAP, settings=Settings(), now=AT_12.replace(second=30))
    assert m1["wouldBlock"] and m2["wouldBlock"]
    assert len(rows) == 1
    r = rows[0]
    assert r["event"] == "WITH_DAY_GATE_SHADOW" and r["key"] == f"NIFTY:{side.value}:25900"
    assert r["side"] == side.value and r["premium"] == 150.0 and r["shadowOnly"] is True
    shadow.check_candidate(c, SNAP, settings=Settings(), now=AT_12.replace(minute=1))
    assert len(rows) == 2
    st = shadow.status_summary(Settings(), now=AT_12)
    assert st["liveGate"] is False and st["shadowEnabled"] is True
    assert st["wouldBlockToday"][side.value] == 2


@pytest.mark.parametrize("side,sess", [(Side.CALL, CALL_HIGH), (Side.PUT, PUT_LOW)])
def test_check_candidate_no_row_when_with_the_day(session, rows, side, sess):
    session(*sess)
    meta = shadow.check_candidate(_cand(side), SNAP, settings=Settings(), now=AT_12)
    assert meta["wouldBlock"] is False
    assert rows == []


def test_summarize_counts_sides_and_contracts():
    ev = [
        {"event": "WITH_DAY_GATE_SHADOW", "key": "NIFTY:CALL:25900", "side": "CALL", "ts": "a"},
        {"event": "WITH_DAY_GATE_SHADOW", "key": "NIFTY:CALL:25900", "side": "CALL", "ts": "b"},
        {"event": "WITH_DAY_GATE_SHADOW", "key": "NIFTY:PUT:25900", "side": "PUT", "ts": "c"},
        {"event": "OTHER"},
    ]
    s = shadow.summarize(ev)
    assert s["rows"] == 3 and s["bySide"] == {"CALL": 2, "PUT": 1} and s["contracts"] == 2


def test_telemetry_roundtrip(tmp_path, monkeypatch):
    from app.services import radar_learning

    monkeypatch.setattr(radar_learning, "_telemetry_dir", lambda: tmp_path)
    radar_learning.record_with_day_gate_shadow("2026-12-17", [{"event": "WITH_DAY_GATE_SHADOW", "key": "k"}], AT_12)
    p = radar_learning.shadow_with_day_gate_path("2026-12-17")
    assert p.name == "2026-12-17.shadow_with_day_gate.jsonl"
    assert json.loads(p.read_text().strip())["key"] == "k"
    assert p in radar_learning.session_telemetry_paths("2026-12-17")
