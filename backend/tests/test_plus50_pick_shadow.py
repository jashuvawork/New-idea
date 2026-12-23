"""+50 % pick shadow lane: paired CALL / PUT checks. Shadow only — never orders."""
from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from app.engines import plus50_pick_shadow as p50
from tests.mock_defaults import settings_mock

IST = ZoneInfo("Asia/Kolkata")
T0 = datetime(2026, 12, 23, 11, 0, tzinfo=IST)
LOT = 65


@pytest.fixture(autouse=True)
def _fresh():
    p50.reset_for_tests()
    yield
    p50.reset_for_tests()


def _pick(side, *, premium=60.0, rank=95.0, pos=0.9, strike=25300.0, symbol="NIFTY", budget=17000.0):
    return {
        "key": f"{symbol}:{side}:{strike:g}", "symbol": symbol, "side": side, "strike": strike,
        "premium": premium, "causalRankScore": rank, "indexPos": pos,
        "lotUnits": LOT, "budgetInr": budget,
    }


def _tape(key, px):
    return [{"key": key, "premium": px}]


@pytest.mark.parametrize("side,spot,pos", [
    ("CALL", 25280.0, 0.9),   # near the day high
    ("PUT", 25120.0, 0.9),    # near the day low
    ("CALL", 25120.0, 0.1),
    ("PUT", 25280.0, 0.1),
])
def test_index_position_is_toward_the_side_extreme(side, spot, pos):
    assert p50.index_position(side, spot, 25300.0, 25100.0) == pytest.approx(pos)


def test_index_position_needs_a_range():
    assert p50.index_position("CALL", 25000.0, 25000.0, 25000.0) is None
    assert p50.index_position("PUT", 0.0, 25300.0, 25100.0) is None


@pytest.mark.parametrize("side", ["CALL", "PUT"])
@pytest.mark.parametrize("kw,why", [
    ({"premium": 100.0}, "premium"),
    ({"rank": 89.9}, "causal_rank"),
    ({"pos": 0.84}, "index_not_at_extreme"),
    ({"pos": None}, "no_index_range"),
])
def test_failing_rule_is_counted_not_traded(side, kw, why):
    book = p50.Plus50Book()
    assert book.note_pick(T0, _pick(side, **kw)) == []
    assert book.status()["failedBy"] == {why: 1}
    assert book.status()["qualified"] == 0
    assert book.observe(T0 + timedelta(seconds=5), _tape(_pick(side)["key"], 60.0)) == []


@pytest.mark.parametrize("side", ["CALL", "PUT"])
@pytest.mark.parametrize("hm", [(9, 59), (14, 46)])
def test_outside_window(side, hm):
    book = p50.Plus50Book()
    book.note_pick(T0.replace(hour=hm[0], minute=hm[1]), _pick(side))
    assert book.status()["failedBy"] == {"outside_window": 1}


@pytest.mark.parametrize("side", ["CALL", "PUT"])
def test_target_hit_books_plus_fifty(side):
    book = p50.Plus50Book()
    pk = _pick(side)
    assert book.note_pick(T0, pk) == []
    assert book.observe(T0 + timedelta(seconds=5), _tape(pk["key"], 60.0)) == []  # fill
    assert book.observe(T0 + timedelta(minutes=5), _tape(pk["key"], 80.0)) == []
    rows = book.observe(T0 + timedelta(minutes=9), _tape(pk["key"], 95.0))
    assert len(rows) == 1
    r = rows[0]
    assert r["event"] == "PLUS50_SHADOW" and r["status"] == "closed" and r["side"] == side
    assert r["exit"]["reason"] == "target"
    assert r["fillPremium"] == pytest.approx(60.3)
    assert r["exit"]["premium"] == pytest.approx(60.3 * 1.5, abs=0.01)
    assert r["pnlPct"] == pytest.approx(50.0, abs=0.01)
    assert r["pnlOneLotInr"] > 1800
    assert r["lots"] == int(17000 // (60.3 * LOT))
    assert book.status()["wins"] == 1


@pytest.mark.parametrize("side", ["CALL", "PUT"])
def test_stop_at_minus_twenty_five(side):
    book = p50.Plus50Book()
    pk = _pick(side)
    book.note_pick(T0, pk)
    book.observe(T0 + timedelta(seconds=5), _tape(pk["key"], 60.0))
    assert book.observe(T0 + timedelta(minutes=3), _tape(pk["key"], 50.0)) == []
    rows = book.observe(T0 + timedelta(minutes=6), _tape(pk["key"], 44.0))
    assert rows[0]["exit"]["reason"] == "stop"
    assert rows[0]["pnlOneLotInr"] < 0


@pytest.mark.parametrize("side", ["CALL", "PUT"])
def test_flat_at_1515(side):
    book = p50.Plus50Book()
    pk = _pick(side)
    t = T0.replace(hour=14, minute=40)
    book.note_pick(t, pk)
    book.observe(t + timedelta(seconds=5), _tape(pk["key"], 60.0))
    assert book.observe(T0.replace(hour=15, minute=10), _tape(pk["key"], 66.0)) == []
    rows = book.observe(T0.replace(hour=15, minute=15), _tape(pk["key"], 67.0))
    assert rows[0]["exit"]["reason"] == "flat_15_15"


@pytest.mark.parametrize("side", ["CALL", "PUT"])
def test_overlap_follows_every_pick_but_marks_one_at_a_time_book(side):
    book = p50.Plus50Book(p50.Plus50Params(max_open_per_index=2))
    a, b, c = (_pick(side, strike=k) for k in (25300.0, 25250.0, 25200.0))
    assert book.note_pick(T0, a) == []
    assert book.note_pick(T0 + timedelta(minutes=1), b) == []
    rows = book.note_pick(T0 + timedelta(minutes=2), c)
    assert [r["status"] for r in rows] == ["dropped_busy"]  # cap per index
    st = book.status()
    assert [(o["key"], o["solo"]) for o in st["open"]] == [(a["key"], True), (b["key"], False)]
    # the other index has its own solo slot
    other = _pick(side, symbol="SENSEX", strike=82300.0)
    other["lotUnits"] = 20
    assert book.note_pick(T0 + timedelta(minutes=1), other) == []
    assert book.status()["open"][-1]["solo"] is True


@pytest.mark.parametrize("side", ["CALL", "PUT"])
def test_solo_slot_frees_after_exit_and_summary_splits_books(side):
    book = p50.Plus50Book()
    a, b, c = (_pick(side, strike=k) for k in (25300.0, 25250.0, 25200.0))
    rows = []
    book.note_pick(T0, a)
    book.note_pick(T0 + timedelta(seconds=1), b)  # overlap
    rows += book.observe(T0 + timedelta(seconds=5), _tape(a["key"], 60.0) + _tape(b["key"], 60.0))
    rows += book.observe(T0 + timedelta(minutes=2), _tape(a["key"], 44.0) + _tape(b["key"], 60.0))  # a stopped
    book.note_pick(T0 + timedelta(minutes=3), c)  # solo again: a's slot is free, b is not solo
    rows += book.observe(T0 + timedelta(minutes=3, seconds=5), _tape(b["key"], 61.0) + _tape(c["key"], 60.0))
    rows += book.observe(T0 + timedelta(minutes=9), _tape(b["key"], 95.0) + _tape(c["key"], 95.0))
    by = {r["key"]: r for r in rows}
    assert by[a["key"]]["solo"] is True and by[a["key"]]["exit"]["reason"] == "stop"
    assert by[b["key"]]["solo"] is False and by[b["key"]]["exit"]["reason"] == "target"
    assert by[c["key"]]["solo"] is True and by[c["key"]]["exit"]["reason"] == "target"
    s = p50.summarize(rows)
    assert s["traded"] == 3 and s["hitTarget"] == 2
    assert s["oneAtATime"]["traded"] == 2 and s["oneAtATime"]["hitTarget"] == 1
    assert s["oneAtATime"]["pnlOneLotInr"] < s["pnlOneLotInr"]


@pytest.mark.parametrize("side", ["CALL", "PUT"])
def test_same_contract_deduped(side):
    book = p50.Plus50Book()
    pk = _pick(side)
    book.note_pick(T0, pk)
    book.observe(T0 + timedelta(seconds=5), _tape(pk["key"], 60.0))
    book.observe(T0 + timedelta(minutes=2), _tape(pk["key"], 44.0))  # stopped out
    assert book.note_pick(T0 + timedelta(minutes=10), pk) == []
    assert book.status()["qualified"] == 1


@pytest.mark.parametrize("side", ["CALL", "PUT"])
def test_no_tape_is_dropped(side):
    book = p50.Plus50Book()
    pk = _pick(side)
    book.note_pick(T0, pk)
    rows = book.observe(T0 + timedelta(seconds=90), _tape("NIFTY:CALL:1", 10.0))
    assert [r["status"] for r in rows] == ["no_tape"]


@pytest.mark.parametrize("side,spot", [("CALL", 25290.0), ("PUT", 25110.0)])
def test_note_selected_reads_index_range(side, spot, monkeypatch):
    monkeypatch.setattr(
        "app.engines.index_tick_helpers.resolve_index_session",
        lambda sym, snap=None: {"open": 25200.0, "hi": 25300.0, "lo": 25100.0, "last": spot},
    )
    monkeypatch.setattr("app.engines.plus50_pick_shadow._record", lambda rows, now: None)
    cand = SimpleNamespace(
        symbol="NIFTY", side=SimpleNamespace(value=side), strike=25300.0, premium=60.0,
        tier="ELITE", score=200.0, snap=None,
    )
    assert p50.note_selected(cand, causal_rank=95.0, now=T0) == []
    st = p50.status_summary(settings_mock())
    assert st["shadowOnly"] is True
    assert st["today"]["qualified"] == 1
    assert st["today"]["open"][0]["side"] == side


@pytest.mark.parametrize("side", ["CALL", "PUT"])
def test_note_selected_off_when_disabled(side, monkeypatch):
    monkeypatch.setattr(p50, "enabled", lambda settings=None: False)
    cand = SimpleNamespace(symbol="NIFTY", side=side, strike=25300.0, premium=60.0, snap=None)
    assert p50.note_selected(cand, causal_rank=95.0, now=T0) == []
    assert "today" not in p50.status_summary(settings_mock())


@pytest.mark.parametrize("side", ["CALL", "PUT"])
def test_rows_round_trip_telemetry(side, tmp_path, monkeypatch):
    from app.services import radar_learning as rl

    monkeypatch.setattr(rl, "_telemetry_dir", lambda: tmp_path)
    book = p50.Plus50Book()
    pk = _pick(side)
    book.note_pick(T0, pk)
    book.observe(T0 + timedelta(seconds=5), _tape(pk["key"], 60.0))
    rows = book.observe(T0 + timedelta(minutes=9), _tape(pk["key"], 95.0))
    rl.record_plus50_shadow("2026-12-23", rows, T0)
    events = rl.read_plus50_shadow("2026-12-23")
    s = p50.summarize(events)
    assert s["traded"] == 1 and s["hitTarget"] == 1 and s["pnlOneLotInr"] > 0
    assert s["tradedCall" if side == "CALL" else "tradedPut"] == 1
    assert rl.shadow_plus50_path("2026-12-23") in rl.session_telemetry_paths("2026-12-23")


def test_settings_defaults_match_study():
    s = settings_mock()
    p = p50.params_from_settings(s)
    assert (p.min_index_pos, p.max_premium, p.min_causal_rank) == (0.85, 100.0, 90.0)
    assert (p.target_pct, p.stop_pct, p.start_hm, p.end_hm) == (50.0, 25.0, "10:00", "14:45")
    assert s.plus50_shadow_enabled is True
