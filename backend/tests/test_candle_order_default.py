"""Dec 09 regression: Upstox candles must be oldest-first and include today's bars.

With ``upstox_candles_chronological_enabled`` off, ``get_historical_candles``
returned the oldest bars of a newest-first two-day V2 window, so the execution
premium chart compared live LTP with bars from two sessions ago. On Dec 09 that
made exec fade read about -60% on PUTs and -10% to -30% on CALLs, and the fade
gate blocked every PUT and most CALL entries after 10:00.
"""

from __future__ import annotations

import asyncio

import pytest

from app.config import Settings
from app.engines.spot_direction import analyze_premium_chart


def _bar(ts: str, close: float) -> list:
    return [ts, close, close, close, close, 100]


# side -> (stale history premium two sessions ago, today's premium path, live LTP)
_CASES = {
    "CE": (300.0, [140.0, 141.0, 142.0, 143.0, 144.0, 145.0], 145.5),
    "PE": (700.0, [255.0, 256.0, 258.0, 259.0, 261.0, 262.0], 262.0),
}


def _client(side: str, settings: Settings):
    from app.services.upstox import UpstoxClient

    stale, today_path, _ltp = _CASES[side]
    # V2 history: newest-first, two prior sessions, excludes today.
    hist = []
    for day in ("2026-12-08", "2026-12-07"):
        for minute in range(19, 14, -1):
            hist.append(_bar(f"{day}T09:{minute:02d}:00+05:30", stale))
    # V3 intraday for today: newest-first as Upstox returns it.
    today = [
        _bar(f"2026-12-09T13:{minute:02d}:00+05:30", px)
        for minute, px in reversed(list(enumerate(today_path, start=7)))
    ]

    c = UpstoxClient()
    c.settings = settings

    async def _get(path, params=None):
        return {"candles": list(hist)}

    async def _get_v3(path, params=None):
        return {"candles": list(today)}

    c._get = _get
    c._get_v3 = _get_v3
    return c


@pytest.fixture(autouse=True)
def _clear_cache():
    import app.services.upstox as up

    up._response_cache.clear()
    yield
    up._response_cache.clear()


def test_chronological_candles_on_by_default():
    assert Settings().upstox_candles_chronological_enabled is True


@pytest.mark.parametrize("side", ["CE", "PE"])
def test_default_candles_end_with_today_oldest_first(side):
    client = _client(side, Settings())
    out = asyncio.run(client.get_historical_candles(f"NSE_FO|{side}", "1minute", 60))
    stamps = [row[0] for row in out]
    assert stamps == sorted(stamps)
    assert stamps[-1].startswith("2026-12-09T13:12")
    assert out[-1][4] == _CASES[side][1][-1]


@pytest.mark.parametrize("side", ["CE", "PE"])
def test_default_premium_momentum_reads_today_not_stale_session(side):
    _stale, _path, ltp = _CASES[side]
    client = _client(side, Settings())
    candles = asyncio.run(client.get_historical_candles(f"NSE_FO|{side}", "1minute", 60))
    chart = analyze_premium_chart(candles, ltp)
    # Today's premium is rising slowly; momentum must not read a deep fade.
    assert chart.momentum3Pct > -2.0
    assert chart.momentum5Pct > -2.0


@pytest.mark.parametrize("side", ["CE", "PE"])
def test_flag_off_reproduces_dec09_bogus_fade(side):
    _stale, _path, ltp = _CASES[side]
    client = _client(side, Settings(upstox_candles_chronological_enabled=False))
    candles = asyncio.run(client.get_historical_candles(f"NSE_FO|{side}", "1minute", 60))
    chart = analyze_premium_chart(candles, ltp)
    # Legacy path compares live LTP with bars from two sessions ago.
    assert chart.momentum5Pct < -40.0
