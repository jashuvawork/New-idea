"""Owner rule (Dec 22): the trough late-chase check measures from the low after the
opening-auction window (09:15 + 5 min), not the 09:15–09:16 gap prints. CALL and PUT paired.

Dec 22: NIFTY PUT premiums printed their day low at 09:16:25 on the gap open, so every
afternoon PUT base read 250–300% "above the trough" and was blocked as a late chase.
"""

from datetime import datetime
from types import SimpleNamespace
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest

import app.engines.explosion_detector as detector
from app.engines.explosion_entry_guards import session_trough_late_chase_blocked
from app.models.schemas import Side
from app.services import radar_learning
from app.services.radar_learning import scan_session_extremes_from_tape

IST = ZoneInfo("Asia/Kolkata")
SIDES = [Side.CALL, Side.PUT]


def _today(hour, minute, second=0):
    return datetime.now(IST).replace(hour=hour, minute=minute, second=second, microsecond=0)


def _settings(ignore_minutes=5.0):
    return SimpleNamespace(
        explosion_session_trough_late_chase_enabled=True,
        explosion_session_trough_late_chase_min_lift_pct=0.50,
        explosion_session_trough_late_chase_grade_s_max_lift_pct=0.60,
        explosion_session_trough_late_chase_grade_s_max_steps=2,
        explosion_session_trough_first_lift_max_waive_lift_pct=0.40,
        explosion_session_trough_ignore_open_minutes=ignore_minutes,
    )


def _event(side, premium):
    return SimpleNamespace(symbol="NIFTY", side=side, strike=25400.0, premium=premium)


@pytest.fixture(autouse=True)
def _clean():
    detector.reset_detector_state_for_tests()
    yield
    detector.reset_detector_state_for_tests()


def _seed(side, *, open_print, post_open_low):
    key = detector._open_key("NIFTY", 25400.0, side)
    detector._session_low[key] = open_print            # 09:16 gap print (day low)
    detector._update_session_low_post_open(key, open_print, _today(9, 16, 25))
    if post_open_low:
        detector._update_session_low_post_open(key, post_open_low, _today(11, 0))
    return key


def _blocked(side, premium, settings):
    with patch("app.engines.explosion_entry_guards.get_settings", return_value=settings):
        return session_trough_late_chase_blocked(
            _event(side, premium), ict=SimpleNamespace(first_lift=False), alert={"causalGrade": "A"},
        )[0]


def test_default_ignores_five_opening_minutes():
    from app.config import Settings

    assert Settings().explosion_session_trough_ignore_open_minutes == 5.0


@pytest.mark.parametrize("side", SIDES)
def test_gap_open_print_no_longer_flags_a_real_base(side):
    _seed(side, open_print=10.0, post_open_low=30.0)
    # 40 vs post-open low 30 = +33%: a base, not a late chase.
    assert _blocked(side, 40.0, _settings()) is False
    # Old behaviour (0 minutes): 40 vs the 09:16 print 10 = +300% → blocked.
    assert _blocked(side, 40.0, _settings(ignore_minutes=0)) is True


@pytest.mark.parametrize("side", SIDES)
def test_still_blocks_a_real_late_chase_after_the_open(side):
    _seed(side, open_print=10.0, post_open_low=20.0)
    assert _blocked(side, 40.0, _settings()) is True   # +100% off the post-open trough


@pytest.mark.parametrize("side", SIDES)
def test_falls_back_to_session_low_when_no_post_open_print(side):
    _seed(side, open_print=10.0, post_open_low=None)
    assert _blocked(side, 40.0, _settings()) is True


def test_cutoff_is_0920_ist():
    s = _settings()
    assert detector.post_open_cutoff_reached(_today(9, 16, 25), s) is False
    assert detector.post_open_cutoff_reached(_today(9, 19, 59), s) is False
    assert detector.post_open_cutoff_reached(_today(9, 20, 0), s) is True


@pytest.mark.parametrize("side", ["CALL", "PUT"])
def test_restart_rebuilds_post_open_low_from_tape(tmp_path, monkeypatch, side):
    import json

    path = tmp_path / "today.premium.jsonl"
    monkeypatch.setattr(radar_learning, "premium_tape_path", lambda _date: path)
    detector._session_date = None
    rows = [(_today(9, 16, 25), 10.0), (_today(10, 30), 30.0), (_today(11, 0), 45.0)]
    with path.open("w") as fh:
        for ts, prem in rows:
            fh.write(json.dumps({"ts": ts.isoformat(), "source": "ws", "contracts": [
                {"key": f"NIFTY:{side}:25400", "symbol": "NIFTY", "side": side, "strike": 25400.0, "premium": prem}]}) + "\n")
    scan = scan_session_extremes_from_tape(now=_today(11, 5))
    key = detector._open_key("NIFTY", 25400.0, Side(side))
    assert scan["extremes"][key][1] == 10.0            # full-day low keeps the open print
    assert scan["postOpenLows"][key] == 30.0           # post-open low skips it
    detector.restore_session_post_open_lows(scan["postOpenLows"], now=_today(11, 5))
    assert detector.get_session_low_premium_post_open("NIFTY", 25400.0, side) == 30.0
