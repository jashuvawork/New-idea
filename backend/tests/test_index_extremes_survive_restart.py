"""Index session high/low timing survives a restart (both orders: CE turn and PE turn).

Dec 15: the 12:47 and 13:08 deploys restarted the engine; the in-memory record of which
extreme came first was lost, so the index-already-turned waivers (#1078 / #1079) stayed
off for the rest of the day. Now the extremes are saved to disk and restored on the first
tick, and re-checked from Upstox 1-minute index candles (covers highs/lows printed while
the process was down).
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import pytest

from app.config import get_settings
from app.engines import index_tick_helpers as ith

IST = ZoneInfo("Asia/Kolkata")
DAY = datetime(2026, 12, 15, tzinfo=IST)


def _at(h, m, s=0):
    return DAY.replace(hour=h, minute=m, second=s)


@pytest.fixture()
def store(tmp_path):
    s = get_settings()
    for k, v in {
        "trade_store_dir": str(tmp_path),
        "index_session_extremes_persist_enabled": True,
        "index_session_extremes_persist_interval_seconds": 0.0,
        "index_session_extremes_candle_sync_enabled": True,
        "index_session_extremes_candle_sync_minutes": 10.0,
    }.items():
        object.__setattr__(s, k, v)
    ith.reset_index_tick_helpers_for_tests()
    yield tmp_path / "index_session_extremes.json"
    ith.reset_index_tick_helpers_for_tests()


def _restart():
    """What a process restart does to the in-memory tape."""
    ith._session_extremes.clear()
    ith._restored_symbols.clear()
    ith._candle_sync_at.clear()
    ith._persist_last_mono = 0.0


# order, ticks (time, price), expected order — CE day: high first; PE day: low first
DAYS = [
    pytest.param(
        "high_first",
        [((9, 15), 26017.0), ((9, 20), 26050.0), ((11, 30), 25815.0), ((12, 40), 25960.0)],
        id="CE-high-then-low",
    ),
    pytest.param(
        "low_first",
        [((9, 15), 26017.0), ((9, 20), 25980.0), ((11, 30), 26210.0), ((12, 40), 26080.0)],
        id="PE-low-then-high",
    ),
]


def _feed(ticks, sym="NIFTY"):
    for (h, m), px in ticks:
        ith.record_index_session_extreme(sym, px, now=_at(h, m))


@pytest.mark.parametrize("order,ticks", DAYS)
def test_restart_restores_extremes_and_order(store, order, ticks):
    _feed(ticks)
    hi = max(p for _, p in ticks)
    lo = min(p for _, p in ticks)
    assert ith.index_session_extreme_order("NIFTY", hi, lo) == order
    assert store.exists()
    _restart()
    assert ith.index_session_extreme_order("NIFTY", hi, lo) is None  # before the first tick
    ith.record_index_session_extreme("NIFTY", ticks[-1][1] + 1.0, now=_at(12, 50))
    ext = ith.index_session_extremes("NIFTY")
    assert ext["restored"] is True and ext["open"] == 26017.0
    assert ith.index_session_extreme_order("NIFTY", hi, lo) == order


@pytest.mark.parametrize("order,ticks", DAYS)
def test_yesterdays_file_is_ignored(store, order, ticks):
    _feed(ticks)
    _restart()
    nxt = DAY + timedelta(days=1)
    ith.record_index_session_extreme("NIFTY", 26100.0, now=nxt.replace(hour=9, minute=15, second=5))
    ext = ith.index_session_extremes("NIFTY")
    assert ext.get("restored") is None and ext["hi"] == ext["lo"] == 26100.0


def test_corrupt_or_disabled_store_never_raises(store):
    store.write_text("{not json")
    ith.record_index_session_extreme("NIFTY", 26000.0, now=_at(10, 0))
    assert ith.index_session_extremes("NIFTY")["hi"] == 26000.0
    object.__setattr__(get_settings(), "index_session_extremes_persist_enabled", False)
    store.unlink()
    ith.record_index_session_extreme("NIFTY", 26010.0, now=_at(10, 1))
    assert not store.exists()


def _candles(rows):
    """Upstox list rows: [ts, open, high, low, close, volume, oi]."""
    return [[_at(h, m).isoformat(), o, hi, lo, c, 0, 0] for (h, m), o, hi, lo, c in rows]


CANDLE_DAYS = [
    pytest.param(
        "high_first",
        [((9, 15), 26017.0, 26030.0, 26005.0, 26020.0), ((9, 20), 26020.0, 26050.0, 26010.0, 26040.0),
         ((11, 30), 25850.0, 25860.0, 25815.0, 25830.0), ((12, 49), 25950.0, 25962.0, 25940.0, 25955.0)],
        id="CE",
    ),
    pytest.param(
        "low_first",
        [((9, 15), 26017.0, 26030.0, 26005.0, 26020.0), ((9, 20), 26000.0, 26010.0, 25980.0, 25990.0),
         ((11, 30), 26190.0, 26210.0, 26185.0, 26200.0), ((12, 49), 26090.0, 26095.0, 26070.0, 26080.0)],
        id="PE",
    ),
]


@pytest.mark.parametrize("order,rows", CANDLE_DAYS)
def test_candles_rebuild_order_without_a_saved_file(store, order, rows):
    """Restart with no file: the tape starts at 12:50; candles restore the morning."""
    _restart()
    ith.record_index_session_extreme("NIFTY", rows[-1][4], now=_at(12, 50))
    hi = max(r[2] for r in rows)
    lo = min(r[3] for r in rows)
    assert ith.index_session_extreme_order("NIFTY", hi, lo) is None
    merged = ith.merge_index_session_extremes_from_candles("NIFTY", _candles(rows), now=_at(12, 50, 30))
    assert merged["hi"] == hi and merged["lo"] == lo
    assert merged["open"] == 26017.0 and merged["openSource"] == "candles"
    assert ith.index_session_extreme_order("NIFTY", hi, lo) == order
    assert json.loads(store.read_text())["NIFTY"]["hi"] == hi  # saved straight away


@pytest.mark.parametrize("order,rows", CANDLE_DAYS)
def test_candles_fill_extreme_made_while_down(store, order, rows):
    """Saved tape missed the real extreme (printed during downtime): candles win."""
    hi = max(r[2] for r in rows)
    lo = min(r[3] for r in rows)
    # tape saw everything except the final extreme
    if order == "high_first":
        _feed([((9, 15), 26017.0), ((9, 20), hi), ((11, 0), lo + 20.0)])
    else:
        _feed([((9, 15), 26017.0), ((9, 20), lo), ((11, 0), hi - 20.0)])
    _restart()
    ith.record_index_session_extreme("NIFTY", rows[-1][4], now=_at(12, 50))
    assert ith.index_session_extreme_order("NIFTY", hi, lo) is None  # tape ≠ broker range
    ith.merge_index_session_extremes_from_candles("NIFTY", _candles(rows), now=_at(12, 51))
    ext = ith.index_session_extremes("NIFTY")
    assert ext["open"] == 26017.0  # restored open kept
    assert ith.index_session_extreme_order("NIFTY", hi, lo) == order


def test_candle_tie_keeps_precise_tick_time(store):
    _feed([((9, 15), 26017.0), ((9, 20), 26050.0), ((11, 30), 25815.0)])
    tick_hi_at = ith.index_session_extremes("NIFTY")["hiAt"]
    rows = CANDLE_DAYS[0].values[1]
    ith.merge_index_session_extremes_from_candles("NIFTY", _candles(rows), now=_at(12, 0))
    ext = ith.index_session_extremes("NIFTY")
    assert ext["hiAt"] == tick_hi_at and ext.get("openSource") != "candles"


def test_sync_calls_upstox_once_per_interval_and_retries_failures(store):
    rows = CANDLE_DAYS[0].values[1]
    client = AsyncMock()
    client.get_intraday_candles_v3 = AsyncMock(return_value=_candles(rows))
    out = asyncio.run(ith.sync_index_session_extremes_from_candles(client, symbols=["NIFTY"], now=_at(12, 50)))
    assert out == {"NIFTY": True} and client.get_intraday_candles_v3.await_count == 1
    asyncio.run(ith.sync_index_session_extremes_from_candles(client, symbols=["NIFTY"], now=_at(12, 55)))
    assert client.get_intraday_candles_v3.await_count == 1  # within 10 min
    asyncio.run(ith.sync_index_session_extremes_from_candles(client, symbols=["NIFTY"], now=_at(13, 1)))
    assert client.get_intraday_candles_v3.await_count == 2
    bad = AsyncMock()
    bad.get_intraday_candles_v3 = AsyncMock(side_effect=RuntimeError("429"))
    ith._candle_sync_at.clear()
    assert asyncio.run(ith.sync_index_session_extremes_from_candles(bad, symbols=["NIFTY"], now=_at(13, 2))) == {"NIFTY": False}
    asyncio.run(ith.sync_index_session_extremes_from_candles(bad, symbols=["NIFTY"], now=_at(13, 2, 30)))
    assert bad.get_intraday_candles_v3.await_count == 1  # retry waits a minute
    asyncio.run(ith.sync_index_session_extremes_from_candles(bad, symbols=["NIFTY"], now=_at(13, 3, 30)))
    assert bad.get_intraday_candles_v3.await_count == 2


def test_sync_skips_before_open_and_when_disabled(store):
    client = AsyncMock()
    client.get_intraday_candles_v3 = AsyncMock(return_value=[])
    asyncio.run(ith.sync_index_session_extremes_from_candles(client, symbols=["NIFTY"], now=_at(9, 15, 30)))
    object.__setattr__(get_settings(), "index_session_extremes_candle_sync_enabled", False)
    asyncio.run(ith.sync_index_session_extremes_from_candles(client, symbols=["NIFTY"], now=_at(12, 0)))
    assert client.get_intraday_candles_v3.await_count == 0


@pytest.mark.parametrize("order,ticks", DAYS)
def test_v_recovery_waiver_works_after_restart(store, order, ticks):
    """End to end: the #1078 waiver condition is available again after a restart."""
    from app.engines.index_lift_turn_guards import index_v_recovery_waiver
    from tests.mock_defaults import settings_mock

    _feed(ticks)
    _restart()
    ith.record_index_session_extreme("NIFTY", ticks[-1][1], now=_at(12, 50))
    hi = max(p for _, p in ticks)
    lo = min(p for _, p in ticks)
    side = "CALL" if order == "high_first" else "PUT"
    ok, meta = index_v_recovery_waiver(
        "NIFTY", side, {"sessionHigh": hi, "sessionLow": lo, "spot": ticks[-1][1]},
        settings=settings_mock(),
    )
    assert ok is True and meta["vRecoveryOrder"] == order


def test_summary_and_settings_defaults(store):
    from app.config import Settings

    _feed(DAYS[0].values[1])
    summ = ith.index_session_extremes_summary()
    assert summ["symbols"]["NIFTY"]["firstExtreme"] == "high"
    assert summ["persistEnabled"] is True
    s = Settings()
    assert s.index_session_extremes_persist_enabled is True
    assert s.index_session_extremes_candle_sync_enabled is True
    assert s.index_session_extremes_candle_sync_minutes == 10.0
