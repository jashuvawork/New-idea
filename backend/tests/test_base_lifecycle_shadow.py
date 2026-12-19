"""Base lifecycle shadow: staged bases, launch types, failures and outcomes — CE and PE alike."""

from __future__ import annotations

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

import app.engines.base_lifecycle_shadow as bl
from app.config import Settings

IST = ZoneInfo("Asia/Kolkata")
T0 = datetime(2026, 12, 21, 11, 0, tzinfo=IST)
SIDES = ["CALL", "PUT"]


@pytest.fixture(autouse=True)
def _clean():
    bl.reset_for_tests()
    yield
    bl.reset_for_tests()


def _contracts(side: str, premium: float, spot: float = 25800.0) -> list[dict]:
    rows = []
    for strike in (25700.0, 25750.0, 25800.0, 25850.0, 25900.0):
        for sd in ("CALL", "PUT"):
            rows.append({
                "key": f"NIFTY:{sd}:{int(strike)}",
                "symbol": "NIFTY",
                "side": sd,
                "strike": strike,
                "atmStrike": 25800.0,
                "spot": spot,
                "instrumentKey": f"NSE_FO|{int(strike)}{sd[0]}",
                # only the contract under test moves; the rest stay flat
                "premium": premium if (sd == side and strike == 25800.0) else 100.0,
            })
    return rows


def _run(side: str, prices: list[float], *, step: float = 10.0, spots=None, settings=None):
    settings = settings or Settings()
    events = []
    for i, p in enumerate(prices):
        spot = spots[i] if spots else 25800.0
        events += bl.observe_tape_batch(
            T0 + timedelta(seconds=step * i), _contracts(side, p, spot), settings=settings,
        )
    return [e for e in events if e.get("key") == f"NIFTY:{side}:25800"]


def _kinds(events):
    return [e["event"] for e in events]


@pytest.mark.parametrize("side", SIDES)
def test_falling_premium_fails_bases_and_never_launches(side):
    prices = [130, 125, 118, 112, 108, 104, 101, 98, 95, 92, 89, 86, 83, 80]
    events = _run(side, prices)
    assert "BASE_LAUNCH" not in _kinds(events)
    assert "BASE_FAILED" in _kinds(events)


@pytest.mark.parametrize("side", SIDES)
def test_v_reversal_launch(side):
    events = _run(side, [130, 120, 100, 104, 110])
    launch = [e for e in events if e["event"] == "BASE_LAUNCH"]
    assert len(launch) == 1
    assert launch[0]["type"] == "V_REVERSAL"
    assert launch[0]["trigger"] == "V"
    assert launch[0]["low"] == 100.0
    assert launch[0]["dropIntoLowPct"] == pytest.approx(23.08, abs=0.01)


@pytest.mark.parametrize("side", SIDES)
def test_accumulation_then_breakout(side):
    # dump into 100, 6 minutes of a tight 100–104 range, then a break above it
    coil = [100, 102, 101, 103, 101.5, 104, 102, 103] * 5
    events = _run(side, [130, 115, 100] + coil + [106])
    launch = [e for e in events if e["event"] == "BASE_LAUNCH"]
    assert len(launch) == 1
    assert launch[0]["type"] == "ACCUMULATION"
    assert launch[0]["trigger"] == "BREAK"
    assert "FORMING" in launch[0]["stagesReached"]
    assert launch[0]["touches"] >= 10


@pytest.mark.parametrize("side", SIDES)
def test_retest_higher_low_marks_defended(side):
    # low 100, bounce to 105, retest 102 (higher low), lift, then break the range high
    prices = [130, 115, 100, 101, 102, 103, 105, 104, 102, 102.5, 103.5, 104.5, 105, 104.8, 106.5]
    events = _run(side, prices)
    launch = [e for e in events if e["event"] == "BASE_LAUNCH"]
    assert len(launch) == 1
    assert launch[0]["retested"] is True
    assert launch[0]["higherLow"] is True
    assert "DEFENDED" in launch[0]["stagesReached"]


@pytest.mark.parametrize("side", SIDES)
def test_index_move_is_signed_for_the_side(side):
    up = [25800.0, 25800.0, 25800.0, 25810.0, 25830.0]
    events = _run(side, [130, 120, 100, 104, 110], spots=up)
    launch = [e for e in events if e["event"] == "BASE_LAUNCH"][0]
    expected = 30 / 25800 * 100 * (1 if side == "CALL" else -1)
    assert launch["indexWithSidePct"] == pytest.approx(expected, abs=0.001)


@pytest.mark.parametrize("side", SIDES)
def test_result_logged_after_fifteen_minutes(side):
    prices = [130, 120, 100, 104, 110] + [112] * 30 + [125] * 62
    events = _run(side, prices)
    results = [e for e in events if e["event"] == "BASE_RESULT"]
    assert len(results) == 1
    r = results[0]
    assert r["type"] == "V_REVERSAL"
    assert r["first"] == "up_10pct"
    assert r["chg5mPct"] == pytest.approx((112 - 110) / 110 * 100, abs=0.01)
    assert r["chg15mPct"] == pytest.approx((125 - 110) / 110 * 100, abs=0.01)


@pytest.mark.parametrize("side", SIDES)
def test_continuation_base_above_session_low(side):
    # session low 60 early, rally to 130, pullback to 110 (well above 60), V off it
    prices = [80, 60, 70, 90, 110, 130, 125, 120, 110, 114, 120]
    events = _run(side, prices, step=60.0)
    launch = [e for e in events if e["event"] == "BASE_LAUNCH" and e["low"] == 110.0]
    assert launch and launch[0]["type"] == "CONTINUATION"


def test_only_near_the_money_contracts_are_followed():
    rows = _contracts("CALL", 100.0)
    rows.append({**rows[0], "key": "NIFTY:CALL:26500", "strike": 26500.0, "premium": 5.0})
    bl.observe_tape_batch(T0, rows, settings=Settings())
    assert "NIFTY:CALL:26500" not in bl._state
    assert "NIFTY:CALL:25800" in bl._state


def test_kill_switch():
    assert bl.observe_tape_batch(
        T0, _contracts("CALL", 100.0), settings=Settings(base_lifecycle_shadow_enabled=False),
    ) == []
    assert bl._state == {}


def test_written_to_session_telemetry_and_zip_list(tmp_path, monkeypatch):
    from app.services import radar_learning

    monkeypatch.setattr(radar_learning, "_telemetry_dir", lambda: tmp_path)
    path = radar_learning.shadow_base_lifecycle_path("2026-12-21")
    assert path in radar_learning.session_telemetry_paths("2026-12-21")
    radar_learning._observe_base_lifecycle_shadow(T0, "2026-12-21", _contracts("CALL", 130.0))
    for i, p in enumerate([120, 100, 104, 110], start=1):
        radar_learning._observe_base_lifecycle_shadow(
            T0 + timedelta(seconds=10 * i), "2026-12-21", _contracts("CALL", p),
        )
    rows = radar_learning.read_base_lifecycle_shadow("2026-12-21")
    assert any(r["event"] == "BASE_LAUNCH" and r["key"] == "NIFTY:CALL:25800" for r in rows)
