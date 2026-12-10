"""CALL steady-climb chase waiver — CALL waived, PUT mirror deliberately NOT waived."""

from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest

from app.config import Settings
from app.engines import call_steady_climb as M
from tests.mock_defaults import settings_mock

IST = ZoneInfo("Asia/Kolkata")
NOW = datetime(2026, 12, 10, 13, 15, tzinfo=IST)


@pytest.fixture(autouse=True)
def _reset():
    M.reset_call_steady_climb_state()
    yield
    M.reset_call_steady_climb_state()


def _grind(start: float = 100.0, rise_pct: float = 30.0, *, now: datetime = NOW, seconds: int = 1260):
    """~3 s samples: steady climb with a small dip every 4th bar (a grind, not a spike)."""
    t0 = now.timestamp() - seconds
    out = []
    n = seconds // 3
    for i in range(n + 1):
        frac = i / n
        p = start * (1 + rise_pct / 100.0 * frac)
        if (i // 10) % 4 == 3:  # every 4th 30 s bar dips a little
            p *= 0.995
        out.append((t0 + i * 3, round(p, 2)))
    return out


def _spike(start: float = 100.0, *, now: datetime = NOW, seconds: int = 1260):
    """Flat, then one vertical jump in the last minute — a chase, not a climb."""
    t0 = now.timestamp() - seconds
    out = []
    n = seconds // 3
    for i in range(n + 1):
        p = start if i < n - 15 else start * 1.35
        out.append((t0 + i * 3, p))
    return out


def _snap(mom15: float = 0.12):
    return SimpleNamespace(symbol="NIFTY", spotChart=SimpleNamespace(momentum15Pct=mom15))


def _eval(side="CALL", samples=None, *, mom15=0.12, session_low=60.0, now=NOW, **overrides):
    samples = samples if samples is not None else _grind()
    settings = settings_mock(**overrides)
    return M.evaluate_call_steady_climb(
        "NIFTY", 25_800.0, side, samples[-1][1], _snap(mom15),
        samples=samples, session_low=session_low, now=now, settings=settings,
    )


def test_features_on_steady_grind():
    feats = M.steady_climb_features(_grind(), now_ts=NOW.timestamp())
    assert feats["risePct"] >= 25
    assert feats["upBarShare"] >= 0.7
    assert feats["maxJumpShare"] < 0.2
    assert feats["offRecentHighPct"] > -1.0


def test_features_need_full_window():
    short = _grind(seconds=600)
    assert M.steady_climb_features(short, now_ts=NOW.timestamp()) == {}


def test_call_steady_climb_waives_chase():
    ok, meta = _eval("CALL")
    assert ok is True
    assert meta["active"] is True
    assert meta["sessionLiftPct"] >= 50


def test_put_mirror_is_not_waived_by_default():
    # Same grind shape, PUT side, index falling (mirror): CALL-only by evidence (PUT PF < 0.5).
    ok, meta = _eval("PUT", mom15=-0.12)
    assert ok is False
    assert meta["skip"] == "side"


def test_put_mirror_can_be_enabled_by_config():
    ok, meta = _eval("PUT", mom15=-0.12, call_steady_climb_sides_csv="CALL,PUT")
    assert ok is True


def test_single_spike_is_still_a_chase():
    ok, meta = _eval("CALL", _spike())
    assert ok is False
    assert meta["skip"] in ("jump", "up_bars", "rise")


def test_index_must_rise_with_call():
    ok, meta = _eval("CALL", mom15=0.0)
    assert ok is False and meta["skip"] == "index"
    ok, meta = _eval("CALL", mom15=-0.2)
    assert ok is False and meta["skip"] == "index"


def test_session_lift_floor():
    # Premium only ~10% above its session low — chase guards would not fire anyway.
    ok, meta = _eval("CALL", session_low=118.0)
    assert ok is False and meta["skip"] == "session_lift"


def test_pulled_back_from_recent_high_is_not_climbing():
    samples = _grind()
    t_last, p_last = samples[-1]
    samples = samples + [(t_last + 3, p_last * 0.92)]
    ok, meta = _eval("CALL", samples, now=NOW + timedelta(seconds=3))
    assert ok is False
    assert meta["skip"] in ("off_high", "up_bars")


@pytest.mark.parametrize("hm", [(9, 55), (14, 50)])
def test_time_window(hm):
    now = NOW.replace(hour=hm[0], minute=hm[1])
    ok, meta = _eval("CALL", _grind(now=now), now=now)
    assert ok is False and meta["skip"] == "window"


def test_disabled():
    ok, meta = _eval("CALL", call_steady_climb_chase_waiver_enabled=False)
    assert ok is False and meta["skip"] == "disabled"


def test_daily_cap_and_spacing():
    M.record_call_steady_climb_entry("NIFTY", 25_800.0, "CALL", at=NOW - timedelta(minutes=5))
    ok, meta = _eval("CALL")
    assert ok is False and meta["skip"] == "min_gap"
    M.reset_call_steady_climb_state()
    M.record_call_steady_climb_entry("NIFTY", 25_700.0, "CALL", at=NOW - timedelta(minutes=90))
    M.record_call_steady_climb_entry("NIFTY", 25_750.0, "CALL", at=NOW - timedelta(minutes=40))
    ok, meta = _eval("CALL")
    assert ok is False and meta["skip"] == "daily_cap"


def test_cap_resets_next_day():
    M.record_call_steady_climb_entry("NIFTY", 25_700.0, "CALL", at=NOW - timedelta(days=1))
    M.record_call_steady_climb_entry("NIFTY", 25_750.0, "CALL", at=NOW - timedelta(days=1))
    ok, _ = _eval("CALL")
    assert ok is True


def test_grant_only_after_an_actual_waiver():
    ok, meta = _eval("CALL")
    assert ok is True
    # Evaluating alone does not tag the entry — only a skipped chase guard does.
    assert M.recent_grant("NIFTY", 25_800.0, "CALL", now=NOW) == {}
    M.mark_chase_waived("NIFTY", 25_800.0, "CALL", meta, "explosion_session_trough_late_chase_80%", now=NOW)
    grant = M.recent_grant("NIFTY", 25_800.0, "CALL", now=NOW + timedelta(seconds=30))
    assert grant["active"] is True
    assert grant["waivedGuards"] == ["explosion_session_trough_late_chase_80%"]
    assert M.entry_context_used_waiver({"callSteadyClimbWaiver": grant}) is True
    assert M.recent_grant("NIFTY", 25_800.0, "CALL", now=NOW + timedelta(minutes=10)) == {}
    assert M.recent_grant("NIFTY", 25_800.0, "PUT", now=NOW) == {}


def test_summary_exposes_config_and_count():
    M.record_call_steady_climb_entry("NIFTY", 25_800.0, "CALL", at=NOW)
    summary = M.call_steady_climb_summary(settings_mock(), now=NOW)
    assert summary["enabled"] is True
    assert summary["sides"] == ["CALL"]
    assert summary["entriesToday"] == 1
    assert summary["maxEntriesPerDay"] == 2


def test_post_peak_guard_is_not_waived():
    """Exhaustion of a finished run stays blocked even during a steady CALL climb."""
    import inspect

    from app.engines import explosion_entry_guards

    src = inspect.getsource(explosion_entry_guards.post_peak_chase_blocked)
    assert "call_steady_climb" not in src


# ---------------------------------------------------------------- elite engine wiring
def _elite_chase_evidence(side: str):
    return {
        "symbol": "NIFTY",
        "side": side,
        "tier": "BUILDING",
        "flatThenVertical": False,
        "vRipReady": True,
        "activeBreakout": True,
        "armedBaseLaunch": True,
        "firstLift": True,
        "velocity3s": 2.5,
        "velocity9s": 1.8,
        "localBaseMovePct": 35.0,
        "flatVerticalQuality": 79.0,
        "explosionScore": 90.0,
        "volumeAwaken": True,
        "timingAssessment": "GOOD",
        "timingAction": "allow",
    }


def _elite(side: str, waiver: bool):
    from app.engines.elite_score_engine import elite_entry_allowed

    from unittest.mock import MagicMock

    snap = MagicMock(symbol="NIFTY", spot=25_800.0, atmStrike=25_800.0)
    ranking = {"grade": "S", "rankScore": 95.0, "contractStrike": 25_800.0, "contractPremium": 120.0}

    def fake(symbol, strike, side_v, premium, snap_, **kw):
        if waiver and str(side_v).upper() == "CALL":
            return True, {"active": True}
        return False, {"skip": "side"}

    with patch.object(M, "evaluate_call_steady_climb", side_effect=fake):
        return elite_entry_allowed(
            _elite_chase_evidence(side),
            ranking,
            settings=Settings(elite_trade_engine_enabled=True),
            snapshots={"NIFTY": snap},
            side=side,
        )


def test_elite_chase_waived_for_steady_call_climb():
    ok, reason, assessment = _elite("CALL", waiver=True)
    assert reason != "elite_chase_past_local_base_window"
    assert assessment.get("callSteadyClimbWaiver", {}).get("active") is True


def test_elite_chase_still_blocks_call_without_climb():
    ok, reason, _ = _elite("CALL", waiver=False)
    assert ok is False
    assert "chase" in reason


def test_elite_chase_still_blocks_put_mirror():
    ok, reason, _ = _elite("PUT", waiver=True)
    assert ok is False
    assert "chase" in reason
