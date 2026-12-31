"""Flat-day stand-aside: no CE or PE entry on a going-nowhere day (owner, Dec 27).

OFF by default since Dec 31 (owner: trade when the move is there). The tests below switch it
on to check the rule itself; ``test_off_by_default`` checks it blocks neither side as shipped.

The index must be within ±0.15 % of today's open AND its 1-minute closes must have crossed
that open at least 3 times. Once the index breaks out of the band (either way) the day is
no longer flat and both sides are free again. CE and PE are blocked and released together.
"""

from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from app.config import Settings, get_settings
from app.engines import index_tick_helpers as ith
from app.engines.index_lift_turn_guards import (
    index_flat_day_entry_block_summary,
    index_flat_day_entry_blocked,
    index_lift_turn_blocks_side,
)
from app.models.schemas import Side

IST = ZoneInfo("Asia/Kolkata")
DAY = datetime(2026, 11, 26, tzinfo=IST)
AT_1117 = DAY.replace(hour=11, minute=17)
SNAP = SimpleNamespace(symbol="SENSEX", spot=0.0, spotChart=None)
OPEN = 84000.0


def _at(h, m, s=0):
    return DAY.replace(hour=h, minute=m, second=s)


@pytest.fixture
def day(monkeypatch):
    """Fake today's index read: open, spot and the open-cross count."""
    holder = {"open": OPEN, "last": OPEN, "crosses": 0}

    def fake_session(symbol, snap=None):
        return {"open": holder["open"], "hi": OPEN * 1.01, "lo": OPEN * 0.99, "last": holder["last"]}

    def fake_extremes(symbol):
        return {"fromCashOpen": True, "openCrosses": holder["crosses"]}

    monkeypatch.setattr(ith, "resolve_index_session", fake_session)
    monkeypatch.setattr(ith, "index_session_extremes", fake_extremes)

    def set_day(move_pct, crosses, open_=OPEN):
        holder["open"] = open_
        holder["last"] = open_ * (1 + move_pct / 100.0) if open_ else 0.0
        holder["crosses"] = crosses

    return set_day


def _blocked(side, now=AT_1117, **kw):
    kw.setdefault("index_flat_day_entry_block_enabled", True)
    return index_flat_day_entry_blocked("SENSEX", side, SNAP, settings=Settings(**kw), now=now)


# --- the going-nowhere day: both sides stand aside -----------------------------------------

@pytest.mark.parametrize("side, reason", [
    (Side.CALL, "index_flat_day_blocks_call"),
    (Side.PUT, "index_flat_day_blocks_put"),
])
def test_flat_day_blocks_ce_and_pe(day, side, reason):
    # Nov 26 11:17 SENSEX: +0.07 % from the open, crossed it 3 times — the −₹15,871 CE.
    day(0.07, 3)
    blocked, why, meta = _blocked(side)
    assert blocked is True
    assert why == reason
    assert meta["openCrosses"] == 3
    assert meta["moveFromOpenPct"] == pytest.approx(0.07, abs=1e-3)


@pytest.mark.parametrize("side", [Side.CALL, Side.PUT])
def test_flat_day_blocks_both_sides_below_open_too(day, side):
    day(-0.04, 12)  # Nov 26 13:46 NIFTY: −0.04 %, 12 crosses
    assert _blocked(side)[0] is True


# --- a direction signal releases both sides --------------------------------------------------

@pytest.mark.parametrize("side", [Side.CALL, Side.PUT])
def test_breakout_up_releases_both_sides(day, side):
    # Choppy morning (5 crosses), then a break above the band: no longer a flat day.
    day(0.20, 5)
    blocked, why, meta = _blocked(side)
    assert blocked is False and why == "ok"
    assert meta["openCrosses"] == 5


@pytest.mark.parametrize("side", [Side.CALL, Side.PUT])
def test_breakout_down_releases_both_sides(day, side):
    day(-0.20, 5)
    assert _blocked(side)[0] is False


@pytest.mark.parametrize("side", [Side.CALL, Side.PUT])
def test_band_edge_is_a_breakout(day, side):
    day(0.15, 4)
    assert _blocked(side)[0] is False
    day(-0.15, 4)
    assert _blocked(side)[0] is False


# --- quiet but not choppy: allowed -----------------------------------------------------------

@pytest.mark.parametrize("side", [Side.CALL, Side.PUT])
def test_two_crosses_is_not_a_flat_day(day, side):
    day(0.05, 2)
    assert _blocked(side)[0] is False


# --- window, switch, unknowns ----------------------------------------------------------------

@pytest.mark.parametrize("side", [Side.CALL, Side.PUT])
def test_open_book_window_untouched(day, side):
    day(0.02, 6)
    assert _blocked(side, now=_at(9, 44))[0] is False
    assert _blocked(side, now=_at(9, 45))[0] is True
    assert _blocked(side, now=_at(15, 30))[0] is False


@pytest.mark.parametrize("side", [Side.CALL, Side.PUT])
def test_switch_off(day, side):
    day(0.02, 6)
    assert _blocked(side, index_flat_day_entry_block_enabled=False)[0] is False


@pytest.mark.parametrize("side", [Side.CALL, Side.PUT])
def test_off_by_default(day, side, monkeypatch):
    """Dec 31, 12:52: NIFTY near its open after many crosses — a CE or PE pick goes through."""
    from app.engines import index_lift_turn_guards as g

    day(0.03, 7)
    assert Settings().index_flat_day_entry_block_enabled is False
    assert index_flat_day_entry_blocked(
        "SENSEX", side, SNAP, settings=Settings(), now=AT_1117,
    ) == (False, "ok", {})
    # The combined guard (every index check together) no longer returns the flat-day block.
    monkeypatch.setattr(g, "_with_day_now", lambda: AT_1117)
    _blocked_any, why, _ = index_lift_turn_blocks_side("SENSEX", side, SNAP, settings=Settings())
    assert not why.startswith("index_flat_day_blocks")


@pytest.mark.parametrize("side", [Side.CALL, Side.PUT])
def test_unknown_cross_count_fails_open(day, side, monkeypatch):
    day(0.02, 6)
    monkeypatch.setattr(ith, "index_session_extremes", lambda symbol: {"openCrosses": None})
    assert _blocked(side)[0] is False


@pytest.mark.parametrize("side", [Side.CALL, Side.PUT])
def test_unknown_open_fails_open(day, side):
    day(0.0, 6, open_=0.0)
    assert _blocked(side)[0] is False


@pytest.mark.parametrize("side, reason", [
    (Side.CALL, "index_flat_day_blocks_call"),
    (Side.PUT, "index_flat_day_blocks_put"),
])
def test_runs_before_every_waiver(day, side, reason, monkeypatch):
    """The combined index guard returns the flat-day block before the option-rip waiver."""
    from app.engines import index_lift_turn_guards as g

    day(0.03, 7)
    monkeypatch.setattr(g, "_with_day_now", lambda: AT_1117)
    monkeypatch.setattr(
        g, "index_lift_turn_option_rip_waiver",
        lambda *a, **k: (True, "waived", {}),
    )
    blocked, why, _ = index_lift_turn_blocks_side(
        "SENSEX", side, SNAP, settings=Settings(index_flat_day_entry_block_enabled=True),
    )
    assert blocked is True and why == reason


def test_summary_lists_both_reasons():
    assert index_flat_day_entry_block_summary(Settings())["enabled"] is False  # as shipped
    s = index_flat_day_entry_block_summary(Settings(index_flat_day_entry_block_enabled=True))
    assert s["enabled"] is True
    assert s["bandPct"] == 0.15 and s["minOpenCrosses"] == 3
    assert s["reasons"] == ["index_flat_day_blocks_call", "index_flat_day_blocks_put"]
    assert s["window"].startswith("09:45")


# --- the cross counter ----------------------------------------------------------------------

def test_count_open_crosses():
    # 101 → 99 (1), 98 → 103 (2); a close exactly at the open keeps the side.
    assert ith.count_open_crosses([101, 102, 99, 100, 98, 103], 100.0) == (2, 1)
    assert ith.count_open_crosses([101, 99, 101, 99], 100.0) == (3, -1)
    assert ith.count_open_crosses([101, 102, 103], 100.0) == (0, 1)
    assert ith.count_open_crosses([99, 98, 97], 100.0) == (0, -1)
    assert ith.count_open_crosses([], 100.0) == (0, 0)


@pytest.fixture
def tape(tmp_path):
    s = get_settings()
    saved = {k: getattr(s, k) for k in (
        "trade_store_dir", "index_session_extremes_persist_enabled",
        "index_session_extremes_persist_interval_seconds",
    )}
    for k, v in {
        "trade_store_dir": str(tmp_path),
        "index_session_extremes_persist_enabled": True,
        "index_session_extremes_persist_interval_seconds": 0.0,
    }.items():
        object.__setattr__(s, k, v)
    ith.reset_index_tick_helpers_for_tests()
    yield tmp_path
    ith.reset_index_tick_helpers_for_tests()
    for k, v in saved.items():
        object.__setattr__(s, k, v)


def _feed(sym, ticks):
    for (h, m, sec), px in ticks:
        ith.record_index_session_extreme(sym, px, now=_at(h, m, sec))


def test_ticks_count_minute_close_crosses(tape):
    # Open 84000; minute closes: 84010 (+), 83990 (−), 84020 (+), 83980 (−) → 3 crosses.
    _feed("SENSEX", [
        ((9, 15, 0), 84000.0), ((9, 15, 40), 84010.0),
        ((9, 16, 10), 84030.0), ((9, 16, 50), 83990.0),
        ((9, 17, 30), 84020.0),
        ((9, 18, 5), 83970.0), ((9, 18, 55), 83980.0),
        ((9, 19, 1), 83985.0),  # first tick of 09:19 closes 09:18
    ])
    ext = ith.index_session_extremes("SENSEX")
    assert ext["openCrosses"] == 3
    assert ext["closeSide"] == -1


def test_intra_minute_wiggles_do_not_count(tape):
    # Ticks cross the open many times inside one minute; only the minute close counts.
    _feed("NIFTY", [
        ((9, 15, 0), 26000.0), ((9, 15, 59), 26005.0),
        ((9, 16, 1), 25990.0), ((9, 16, 2), 26010.0), ((9, 16, 3), 25990.0), ((9, 16, 59), 26008.0),
        ((9, 17, 0), 26009.0),
    ])
    assert ith.index_session_extremes("NIFTY")["openCrosses"] == 0


def test_late_tape_start_leaves_crosses_unknown(tape):
    # Restart at 11:00 with no saved file: the tape never saw the open → unknown, gate fails open.
    _feed("NIFTY", [((11, 0, 0), 26000.0), ((11, 1, 0), 25900.0)])
    assert ith.index_session_extremes("NIFTY")["openCrosses"] is None


def test_candle_sync_recounts_crosses(tape):
    # Late start, then the 1-minute candles recount from the real 09:15 open.
    _feed("SENSEX", [((11, 0, 0), 84010.0)])
    candles = []
    closes = [84010, 83990, 84020, 83980, 84005]  # 4 crosses of the 84000 open
    for i, c in enumerate(closes):
        ts = _at(9, 15 + i).isoformat()
        candles.append([ts, 84000.0 if i == 0 else float(closes[i - 1]), max(c, 84000) + 5, min(c, 84000) - 5, float(c), 0, 0])
    merged = ith.merge_index_session_extremes_from_candles("SENSEX", candles, now=_at(11, 0, 30))
    assert merged["open"] == 84000.0
    assert merged["openCrosses"] == 4
    assert ith.index_session_extremes("SENSEX")["openCrosses"] == 4


def test_cross_count_survives_restart(tape):
    _feed("SENSEX", [
        ((9, 15, 0), 84000.0), ((9, 15, 40), 84010.0),
        ((9, 16, 50), 83990.0), ((9, 17, 1), 83995.0),
    ])
    assert ith.index_session_extremes("SENSEX")["openCrosses"] == 1
    ith.persist_index_session_extremes(force=True)
    ith._session_extremes.clear()
    ith._restored_symbols.clear()
    _feed("SENSEX", [((10, 0, 0), 84001.0)])
    ext = ith.index_session_extremes("SENSEX")
    assert ext.get("restored") is True
    assert ext["openCrosses"] == 1
