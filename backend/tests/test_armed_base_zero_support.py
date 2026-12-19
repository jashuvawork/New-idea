"""Session-low base needs real supporting prints — CALL and PUT alike.

A session low that is older than the tape window (or only known from broker day-low /
restored state) has zero prints near it on the tape. It used to count as "held forever"
and arm a base with sampleCount=0. A low printed before a trade close (or base break)
also used to re-arm from pre-close prints, although a replacement anchor must be built
only from prints after the close.
"""

from __future__ import annotations

from collections import deque
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

import app.engines.explosion_detector as ed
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


def _key(side):
    return ed._open_key("NIFTY", 25800, Side(side))


def _feed(side, prices, *, start=T0, step=10.0, settings=None, track_low=True):
    s = settings or Settings()
    key = _key(side)
    hist = ed._local_base_hist.setdefault(key, deque())
    ed._session_peak.setdefault(key, 150.0)
    out = []
    for i, p in enumerate(prices):
        ts = start + timedelta(seconds=step * i)
        hist.append((ts, float(p)))
        if track_low:
            low = ed._session_low.get(key) or 0
            ed._session_low[key] = min(low, p) if low else float(p)
        out.append(ed.armed_base_anchor("NIFTY", 25800, side, float(p), settings=s))
    return out


@pytest.mark.parametrize("side", SIDES)
def test_unseen_session_low_does_not_arm_with_zero_samples(side):
    # Day low 100 is known (broker day-low / older than the tape) but never on the tape.
    ed._session_low[_key(side)] = 100.0
    out = _feed(side, [111, 109, 108], track_low=False)
    assert out[-1]["armed"] is False
    assert out[-1].get("unprovenLow") is True


@pytest.mark.parametrize("side", SIDES)
def test_unseen_low_arms_once_tape_revisits_it(side):
    ed._session_low[_key(side)] = 100.0
    out = _feed(side, [111, 104, 101.5, 105], track_low=False)
    assert out[-1]["armed"] is True
    assert out[-1]["basePremium"] == 100.0
    assert out[-1]["sampleCount"] >= 1


@pytest.mark.parametrize("side", SIDES)
def test_coil_keeps_its_own_base_when_deeper_low_is_unseen(side):
    # Tight coil around 108–109 with real prints; the deeper day low 100 is not on the tape.
    ed._session_low[_key(side)] = 100.0
    out = _feed(side, [108.5, 108.0, 108.8, 108.2, 108.6, 108.1, 108.4, 108.3], track_low=False)
    last = out[-1]
    assert last["armed"] is True
    assert last["basePremium"] == pytest.approx(108.0)
    assert last["sampleCount"] >= 6


@pytest.mark.parametrize("side", SIDES)
def test_zero_sample_old_behaviour_is_settings_gated(side):
    # min_samples=0 is coerced to 1: a zero-print low can never arm.
    ed._session_low[_key(side)] = 100.0
    s = Settings(ict_armed_base_session_low_min_samples=0)
    out = _feed(side, [111, 109, 108], track_low=False, settings=s)
    assert out[-1]["armed"] is False


@pytest.mark.parametrize("side", SIDES)
def test_pre_close_low_does_not_rearm_after_trade_close(side):
    held = [130, 115, 100] + [101.5] * 7
    out = _feed(side, held)
    assert out[-1]["armed"] is True
    close_at = T0 + timedelta(seconds=10 * len(held))
    ed.consume_armed_base_anchor("NIFTY", 25800, side, closed_at=close_at)
    # After the close, premium sits ~8% above the pre-close low and never revisits it.
    after = _feed(side, [108, 109, 108.5], start=close_at + timedelta(seconds=5), track_low=False)
    assert all(not o.get("armed") or o["basePremium"] != 100.0 for o in after)
    assert all(
        not o.get("armed") or o["firstSampleAt"] > close_at.isoformat() for o in after
    )


@pytest.mark.parametrize("side", SIDES)
def test_post_close_revisit_of_low_can_rearm(side):
    held = [130, 115, 100] + [101.5] * 7
    _feed(side, held)
    close_at = T0 + timedelta(seconds=10 * len(held))
    ed.consume_armed_base_anchor("NIFTY", 25800, side, closed_at=close_at)
    after = _feed(
        side, [104, 101.0, 101.2, 106], start=close_at + timedelta(seconds=5), track_low=False
    )
    assert after[-1]["armed"] is True
    assert after[-1]["basePremium"] == 100.0
    assert after[-1]["firstSampleAt"] > close_at.isoformat()


@pytest.mark.parametrize("side", SIDES)
def test_session_low_proof_reports_both_halves(side):
    s = Settings()
    rows = [(T0 + timedelta(seconds=10 * i), v) for i, v in enumerate([110, 109, 108])]
    earned, proof = ed._session_low_proof(rows, 100.0, 108.0, rows[-1][0], s)
    assert earned is False
    assert proof["timingOk"] is True
    assert proof["supported"] is False
    assert proof["sample_count"] == 0


@pytest.mark.parametrize("side", SIDES)
def test_coil_above_unseen_low_still_breaks_on_a_fresh_lower_print(side):
    ed._session_low[_key(side)] = 100.0
    coil = [108.5, 108.0, 108.8, 108.2, 108.6, 108.1, 108.4, 108.3]
    out = _feed(side, coil, track_low=False)
    assert out[-1]["armed"] is True and out[-1]["basePremium"] == pytest.approx(108.0)
    # A new session low (below the old 100) prints after the coil armed: support failed.
    more = _feed(side, [99.0], start=T0 + timedelta(seconds=10 * len(coil)))
    assert more[-1].get("baseBroken") is True
    assert more[-1].get("basePremium") != pytest.approx(108.0)
