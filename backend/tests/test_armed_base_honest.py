"""Honest armed base + chronological swing base — CALL and PUT alike.

Dec 19 review: the session-low fallback armed one print with invented proof, the base slid
down with every new low, and a steady fall counted as a swing base.
"""

from __future__ import annotations

from collections import deque
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

import app.engines.explosion_detector as ed
import app.engines.ict_breakout_monitor as ibm
from app.config import Settings
from app.models.schemas import Side

IST = ZoneInfo("Asia/Kolkata")
T0 = datetime(2026, 12, 21, 11, 0, tzinfo=IST)
SIDES = ["CALL", "PUT"]


@pytest.fixture(autouse=True)
def _clean():
    ed.reset_detector_state_for_tests()
    yield
    ed.reset_detector_state_for_tests()


def _feed(side: str, prices: list[float], *, step: float = 10.0, peak: float = 150.0, start=T0):
    """Append prices to the tape, keep the session low/peak, return armed_base_anchor per step."""
    s = Settings()
    key = ed._open_key("NIFTY", 25800, Side(side))
    hist = ed._local_base_hist.setdefault(key, deque())
    ed._session_peak[key] = peak
    out = []
    for i, p in enumerate(prices):
        ts = start + timedelta(seconds=step * i)
        hist.append((ts, float(p)))
        low = ed._session_low.get(key) or 0
        ed._session_low[key] = min(low, p) if low else float(p)
        out.append(ed.armed_base_anchor("NIFTY", 25800, side, float(p), settings=s))
    return out


@pytest.mark.parametrize("side", SIDES)
def test_single_print_at_low_is_not_a_base(side):
    out = _feed(side, [100.0])
    assert out[-1]["armed"] is False


@pytest.mark.parametrize("side", SIDES)
def test_falling_premium_never_arms(side):
    out = _feed(side, [120, 118, 115, 112, 110, 106, 103, 100, 97, 95, 98, 90, 85, 80, 75])
    assert all(not o.get("armed") for o in out)


@pytest.mark.parametrize("side", SIDES)
def test_low_that_holds_a_minute_arms_with_real_proof(side):
    # dump into 100, then 7 prints (70 s) holding just above it
    out = _feed(side, [130, 115, 100, 101, 102, 101.5, 102, 101, 102.5, 102])
    last = out[-1]
    assert last["armed"] is True
    assert last["basePremium"] == 100.0
    # arms once the low has held 60 s (11:00:20 → 11:01:20), with the proof the tape
    # actually showed within 2% of the low at that moment: 6 prints over 50 s, 2% range
    assert last["armedAt"].startswith("2026-12-21T11:01:20")
    assert last["sampleCount"] == 6
    assert last["spanSeconds"] == pytest.approx(50.0)
    assert last["rangePct"] == pytest.approx(2.0, abs=0.01)
    # before the minute was up it was not yet a base
    assert all(o["armed"] is False for o in out[:8])


@pytest.mark.parametrize("side", SIDES)
def test_v_bottom_with_proven_bounce_arms_without_waiting(side):
    out = _feed(side, [140, 120, 100, 106])
    assert out[-1]["armed"] is True
    assert out[-1]["basePremium"] == 100.0


@pytest.mark.parametrize("side", SIDES)
def test_broken_base_is_dropped_and_replacement_earns_its_own_proof(side):
    held = [130, 115, 100] + [101.5] * 7
    out = _feed(side, held)
    assert out[-1]["armed"] is True
    armed_at = out[-1]["armedAt"]
    # support fails: new low 95 (5% under the base)
    more = _feed(side, [97, 95], start=T0 + timedelta(seconds=10 * len(held)))
    assert more[-1]["armed"] is False
    assert more[-1].get("baseBroken") or more[0].get("baseBroken")
    # the new low then holds for a minute → a new base with a new arm time
    hold = _feed(side, [95.5] * 7, start=T0 + timedelta(seconds=10 * (len(held) + 2)))
    assert hold[-1]["armed"] is True
    assert hold[-1]["basePremium"] == 95.0
    assert hold[-1]["armedAt"] != armed_at


@pytest.mark.parametrize("side", SIDES)
def test_small_undercut_keeps_the_base(side):
    held = [130, 115, 100] + [101.5] * 7
    _feed(side, held)
    more = _feed(side, [99.2, 100.5], start=T0 + timedelta(seconds=10 * len(held)))
    assert more[-1]["armed"] is True
    assert more[-1]["basePremium"] == pytest.approx(99.2)


@pytest.mark.parametrize("side", SIDES)
def test_kill_switch_restores_old_behaviour(side):
    s = Settings(ict_armed_base_honest_enabled=False)
    key = ed._open_key("NIFTY", 25800, Side(side))
    ed._local_base_hist[key] = deque([(T0, 100.0)])
    ed._session_low[key] = 100.0
    ed._session_peak[key] = 150.0
    out = ed.armed_base_anchor("NIFTY", 25800, side, 100.5, settings=s)
    assert out["armed"] is True and out["sampleCount"] == 6


def _hist(seq):
    return [(T0 + timedelta(seconds=5 * i), float(p), 0.0) for i, p in enumerate(seq)]


@pytest.mark.parametrize(
    "name,seq,found",
    [
        ("steady_rise", [100, 110, 120, 130], False),
        ("steady_fall", [130, 120, 110, 100], False),
        ("dump_then_bounce", [130, 100, 105, 110], True),
        ("dump_still_at_low", [130, 110, 100, 100.2], False),
    ],
)
def test_swing_base_needs_dump_then_bounce(name, seq, found):
    ok, low, rel = ibm._detect_local_swing_base(_hist(seq), float(seq[-1]), Settings())
    assert ok is found, name
    if found:
        assert low == 100.0 and rel == pytest.approx(10.0)


def test_swing_base_kill_switch():
    s = Settings(ict_local_base_require_dump_then_bounce=False)
    ok, _, _ = ibm._detect_local_swing_base(_hist([130, 120, 110, 100]), 100.0, s)
    assert ok is True


def test_defaults():
    s = Settings()
    assert s.ict_armed_base_honest_enabled is True
    assert s.ict_armed_base_session_low_hold_seconds == 60.0
    assert s.ict_armed_base_session_low_proven_bounce_pct == 5.0
    assert s.ict_armed_base_break_pct == 2.0
    assert s.ict_local_base_require_dump_then_bounce is True
