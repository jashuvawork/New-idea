"""Absorption reversal shadow is log-only; paired CALL / PUT checks."""
from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from app.engines import absorption_shadow as ab
from app.engines.absorption_shadow import AbsorptionDetector, AbsorptionParams
from tests.mock_defaults import settings_mock

T0 = datetime(2026, 12, 21, 10, 0)


def _bar(key, i, o, h, l, c, buy, sell, levels=None):
    return {
        "ts": (T0 + timedelta(minutes=i)).isoformat(), "key": key,
        "o": o, "h": h, "l": l, "c": c, "buy": buy, "sell": sell, "neutral": 0,
        "delta": buy - sell, "cumDelta": 0,
        "levels": levels if levels is not None else [[round(c, 1), buy / 2, sell / 2], [round(l, 1), buy / 2, sell / 2]],
    }


def _session(key, absorb=True, after="up"):
    """Price trades around 100 (high volume there), rallies to 120, falls back into 100."""
    bars, i = [], 0
    for _ in range(10):  # build the 100 high-volume node
        bars.append(_bar(key, i, 100, 101, 99, 100, 400, 400)); i += 1
    for px in (104, 108, 112, 116, 120, 118, 114, 110, 106, 103):
        bars.append(_bar(key, i, px, px + 1, px - 1, px, 100, 100)); i += 1
    if absorb:  # heavy selling, but price closes in the upper half of the bar
        bars.append(_bar(key, i, 102, 102.5, 99.5, 101.8, 200, 1000, [[100.0, 150, 850], [101.5, 50, 150]]))
    else:  # same drop, light volume
        bars.append(_bar(key, i, 102, 102.5, 99.5, 101.8, 100, 100))
    i += 1
    path = [104, 106, 108, 112] if after == "up" else [100, 98, 96, 95]
    for px in path:
        bars.append(_bar(key, i, px, px + 0.5, px - 0.5, px, 100, 100)); i += 1
    return bars


@pytest.mark.parametrize("side", ["CALL", "PUT"])
def test_absorption_at_hvn_logs_buy_and_target(side):
    key = f"NIFTY:{side}:26000"
    ev = AbsorptionDetector(AbsorptionParams()).observe_bars(_session(key))
    sig = [e for e in ev if e["event"] == "ABSORPTION_SIGNAL"]
    ex = [e for e in ev if e["event"] == "ABSORPTION_EXIT"]
    assert len(sig) == 1 and sig[0]["side"] == side and sig[0]["shadowOnly"]
    assert sig[0]["sellShare"] >= 0.6 and sig[0]["stop"] < sig[0]["barLow"]
    assert ex and ex[0]["reason"] == "target" and ex[0]["returnPct"] > 0


@pytest.mark.parametrize("side", ["CALL", "PUT"])
def test_failed_absorption_stops_out(side):
    key = f"SENSEX:{side}:84000"
    ev = AbsorptionDetector(AbsorptionParams()).observe_bars(_session(key, after="down"))
    ex = [e for e in ev if e["event"] == "ABSORPTION_EXIT"]
    assert ex and ex[0]["reason"] == "stop" and ex[0]["rMultiple"] == pytest.approx(-1.0)


@pytest.mark.parametrize("side", ["CALL", "PUT"])
def test_no_heavy_selling_no_signal(side):
    ev = AbsorptionDetector(AbsorptionParams()).observe_bars(_session(f"NIFTY:{side}:26000", absorb=False))
    assert not [e for e in ev if e["event"] == "ABSORPTION_SIGNAL"]


@pytest.mark.parametrize("side", ["CALL", "PUT"])
def test_close_at_low_is_not_absorption(side):
    bars = _session(f"NIFTY:{side}:26000")
    bars[20] = _bar(f"NIFTY:{side}:26000", 20, 102, 102.5, 99.5, 99.6, 200, 1000)  # closes at the low
    ev = AbsorptionDetector(AbsorptionParams()).observe_bars(bars)
    assert not [e for e in ev if e["event"] == "ABSORPTION_SIGNAL"]


@pytest.mark.parametrize("side", ["CALL", "PUT"])
def test_profile_uses_only_earlier_bars(side):
    """The signal bar's own volume must not make its zone a high-volume node."""
    key = f"NIFTY:{side}:26000"
    bars = []
    for i in range(20):  # all earlier volume far away from 100
        px = 120 + (i % 3)
        bars.append(_bar(key, i, px, px + 1, px - 1, px, 100, 100))
    bars.append(_bar(key, 20, 102, 102.5, 99.5, 101.8, 150, 5000, [[100.0, 150, 5000]]))
    ev = AbsorptionDetector(AbsorptionParams()).observe_bars(bars)
    assert not [e for e in ev if e["event"] == "ABSORPTION_SIGNAL"]


def test_live_hook_respects_switch_and_resets_by_day():
    ab.reset_for_tests()
    off = settings_mock(absorption_shadow_enabled=False)
    assert ab.observe_footprint_bars(_session("NIFTY:CALL:26000"), settings=off) == []
    on = settings_mock()
    ev = ab.observe_footprint_bars(_session("NIFTY:PUT:26000"), settings=on)
    assert any(e["event"] == "ABSORPTION_SIGNAL" for e in ev)
    ab.reset_for_tests()


def test_record_writes_to_each_events_day(tmp_path, monkeypatch):
    from app.services import radar_learning as rl

    monkeypatch.setattr(rl, "_telemetry_dir", lambda: tmp_path)
    rl.record_absorption_shadow([
        {"event": "ABSORPTION_SIGNAL", "barAt": "2026-12-21T10:20:00+05:30", "key": "NIFTY:CALL:26000"},
        {"event": "ABSORPTION_EXIT", "exitAt": "2026-12-21T10:25:00+05:30", "key": "NIFTY:PUT:26000"},
    ])
    lines = (tmp_path / "2026-12-21.shadow_absorption.jsonl").read_text().splitlines()
    assert len(lines) == 2


def test_flush_hook_never_raises(monkeypatch):
    from app.services import footprint_recorder as fr

    def boom(*_a, **_k):
        raise RuntimeError("x")

    monkeypatch.setattr(ab, "observe_footprint_bars", boom)
    fr._observe_absorption([{"ts": T0.isoformat(), "key": "NIFTY:CALL:26000"}])
