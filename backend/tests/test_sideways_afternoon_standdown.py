"""Sideways-index afternoon stand-down: CE and PE entries alike, read from the index path."""

from __future__ import annotations

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from app.config import Settings
from app.engines import chop_day_guards
from app.engines.chop_day_guards import (
    index_session_sideways_read,
    sideways_afternoon_standdown_active,
)
from app.models.schemas import MarketPhase, SymbolSnapshot

IST = ZoneInfo("Asia/Kolkata")
NOW = datetime(2026, 12, 21, 13, 40, tzinfo=IST)


def _candles(day_open: float, closes: list[float]) -> list[list]:
    """5m rows [ts, o, h, l, c, v] from 09:15, newest first like the Upstox feed."""
    rows = []
    prev = day_open
    start = datetime(2026, 12, 21, 9, 15, tzinfo=IST)
    for i, c in enumerate(closes):
        ts = (start + timedelta(minutes=5 * i)).isoformat()
        rows.append([ts, prev, max(prev, c), min(prev, c), c, 1000])
        prev = c
    # a bar from yesterday must be ignored
    rows.append(["2026-12-18T15:25:00+05:30", day_open * 0.98, day_open, day_open * 0.97, day_open * 0.99, 10])
    return list(reversed(rows))


def _zigzag(day_open: float, drift_pct: float, swing_pct: float = 0.25, bars: int = 54) -> list[float]:
    """Swings ±swing around a line that drifts to day_open × (1 + drift)."""
    out = []
    for i in range(bars):
        base = day_open * (1 + drift_pct / 100 * (i + 1) / bars)
        wiggle = swing_pct / 100 * day_open * (1 if i % 2 == 0 else -1)
        out.append(round(base + wiggle, 2))
    out[-1] = round(day_open * (1 + drift_pct / 100), 2)
    return out


def _trend(day_open: float, move_pct: float, bars: int = 54, wiggle_pct: float = 0.03) -> list[float]:
    out = []
    for i in range(bars):
        base = day_open * (1 + move_pct / 100 * (i + 1) / bars)
        wiggle = wiggle_pct / 100 * day_open * (1 if i % 3 == 0 else -1)
        out.append(round(base + wiggle, 2))
    out[-1] = round(day_open * (1 + move_pct / 100), 2)
    return out


def _snap(symbol: str, spot: float) -> SymbolSnapshot:
    return SymbolSnapshot(
        symbol=symbol,
        timestamp=NOW,
        marketPhase=MarketPhase.LIVE_MARKET,
        spot=spot,
        atmStrike=round(spot / 50) * 50,
        dataAvailable=True,
    )


OPENS = {"NIFTY": 25800.0, "SENSEX": 84000.0}


def _run(paths: dict[str, list[float]], *, minute: int = 13 * 60 + 40, settings=None, candles=None):
    snaps = {sym: _snap(sym, closes[-1]) for sym, closes in paths.items()}
    book = candles if candles is not None else {sym: _candles(OPENS[sym], closes) for sym, closes in paths.items()}
    orig = chop_day_guards._minutes_now
    chop_day_guards._minutes_now = lambda: minute
    try:
        return sideways_afternoon_standdown_active(
            snaps,
            settings=settings or Settings(),
            candles_for=lambda sym: book.get(sym, []),
            now=NOW,
        )
    finally:
        chop_day_guards._minutes_now = orig


# drift with the CALL side (up) and with the PUT side (down) — the stand-down must treat both alike
DRIFTS = [("up_drift_call_side", 0.2), ("down_drift_put_side", -0.2)]
TRENDS = [("call_trend_day", 0.8), ("put_trend_day", -0.8)]


@pytest.mark.parametrize("label,drift", DRIFTS)
def test_both_indices_sideways_after_cutoff_stands_down(label, drift):
    blocked, reason, meta = _run({s: _zigzag(o, drift) for s, o in OPENS.items()})
    assert blocked, label
    assert reason == "sideways_index_afternoon_standdown"
    for sym in OPENS:
        assert meta["sidewaysIndex"][sym]["efficiency"] < 0.15
        assert abs(meta["sidewaysIndex"][sym]["movePct"]) < 0.5


@pytest.mark.parametrize("label,move", TRENDS)
def test_trend_day_afternoon_keeps_trading(label, move):
    blocked, reason, _ = _run({s: _trend(o, move) for s, o in OPENS.items()})
    assert not blocked, label
    assert reason == "ok"


@pytest.mark.parametrize("label,drift", DRIFTS)
def test_before_cutoff_never_blocks(label, drift):
    blocked, _, _ = _run({s: _zigzag(o, drift) for s, o in OPENS.items()}, minute=12 * 60 + 59)
    assert not blocked, label


@pytest.mark.parametrize("label,drift", DRIFTS)
def test_one_index_trending_keeps_session_open(label, drift):
    paths = {"NIFTY": _zigzag(OPENS["NIFTY"], drift), "SENSEX": _trend(OPENS["SENSEX"], 4 * drift)}
    blocked, _, _ = _run(paths)
    assert not blocked, label


@pytest.mark.parametrize("label,move", [("up", 0.6), ("down", -0.6)])
def test_choppy_path_but_moved_half_percent_keeps_trading(label, move):
    blocked, _, meta = _run({s: _zigzag(o, move) for s, o in OPENS.items()})
    assert not blocked, label
    assert abs(meta["sidewaysIndex"]["NIFTY"]["movePct"]) >= 0.5


@pytest.mark.parametrize("label,move", [("up", 0.3), ("down", -0.3)])
def test_small_but_clean_drift_is_not_sideways(label, move):
    blocked, _, meta = _run({s: _trend(o, move, wiggle_pct=0.004) for s, o in OPENS.items()})
    assert not blocked, label
    assert meta["sidewaysIndex"]["NIFTY"]["efficiency"] >= 0.15


def test_missing_candles_never_blocks():
    paths = {s: _zigzag(o, 0.2) for s, o in OPENS.items()}
    blocked, _, meta = _run(paths, candles={"NIFTY": _candles(OPENS["NIFTY"], paths["NIFTY"])})
    assert not blocked
    assert meta["sidewaysIndex"] == {"SENSEX": "no_candles"}


def test_kill_switch():
    paths = {s: _zigzag(o, 0.2) for s, o in OPENS.items()}
    blocked, _, _ = _run(paths, settings=Settings(sideways_afternoon_standdown_enabled=False))
    assert not blocked


def test_read_uses_live_spot_and_ignores_yesterday():
    closes = _zigzag(25800.0, 0.2)
    read = index_session_sideways_read(_candles(25800.0, closes), 25800.0 * 1.01, now=NOW)
    assert read is not None
    assert read["open"] == 25800.0
    assert read["bars"] == len(closes)
    assert read["movePct"] == pytest.approx(1.0, abs=0.01)


def test_read_none_without_todays_bars():
    assert index_session_sideways_read([], 25800.0, now=NOW) is None
    yesterday_only = [["2026-12-18T15:25:00+05:30", 1, 1, 1, 1, 1]]
    assert index_session_sideways_read(yesterday_only, 25800.0, now=NOW) is None


def test_defaults():
    s = Settings()
    assert s.sideways_afternoon_standdown_enabled is True
    assert s.sideways_afternoon_standdown_after_minute == 13 * 60
    assert s.sideways_afternoon_max_efficiency == 0.15
    assert s.sideways_afternoon_max_move_pct == 0.5
