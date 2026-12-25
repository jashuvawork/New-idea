"""Dip-recovery chase waiver: buy the first rise after a dip-stop (CALL by default, PUT mirrored)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest

from app.config import Settings
from app.engines import dip_recovery_waiver as M
from app.models.schemas import Side

IST = ZoneInfo("Asia/Kolkata")
FADE = "exec_mtf_premium_1m_fading"
FVQ = "elite_fvq_chase_above_ceiling"


def _ts(hm: str, day: str = "2026-12-11") -> float:
    return datetime.fromisoformat(f"{day}T{hm}:00").replace(tzinfo=IST).timestamp()


@dataclass
class _Cand:
    symbol: str
    side: Side
    strike: float
    premium: float


@pytest.fixture(autouse=True)
def _clean():
    M.reset_dip_recovery_waiver()
    yield
    M.reset_dip_recovery_waiver()


def _dip(s, side=Side.CALL, *, at="10:20", prem=102.6, strike=25750.0, reason=FADE):
    return M.note_fade_reject(_Cand("NIFTY", side, strike, prem), reason, settings=s, now=_ts(at))


def _set_price(side, price, strike=25750.0, low=None):
    d = M._dips[M._key("NIFTY", strike, side)]
    d["lastPremium"] = price
    if low is not None:
        d["low"] = low


def _waive(s, side=Side.CALL, *, at="10:57", reason=FVQ, strike=25750.0, record=True):
    return M.dip_recovery_chase_waiver(
        "NIFTY", side, strike, reason=reason, settings=s, now=_ts(at), record=record,
    )


def test_defaults_call_only_one_a_day():
    s = Settings()
    assert s.dip_recovery_waiver_enabled is True
    assert s.dip_recovery_waiver_sides_csv == "CALL"
    assert s.dip_recovery_waiver_max_entries_per_day == 1
    assert (s.dip_recovery_waiver_min_lift_pct, s.dip_recovery_waiver_max_lift_pct) == (8.0, 25.0)
    assert s.dip_recovery_waiver_window_minutes == 40.0


def test_call_dip_then_rise_waives_elite_chase_dec11():
    """Dec 11 NIFTY 25750 CE: cancelled while dipping (low ₹102.60 at 10:20), re-picked at
    ₹119.90 (+17 %) at 10:57 and blocked by the FVQ ceiling; it then ran +96 %."""
    s = Settings()
    assert _dip(s)
    _set_price(Side.CALL, 119.9)
    ok, meta = _waive(s)
    assert ok
    assert meta["lowSinceDip"] == 102.6 and meta["liftPct"] == pytest.approx(16.86, abs=0.01)
    assert meta["waivedReason"] == FVQ
    assert M.recent_grant("NIFTY", 25750, Side.CALL, now=_ts("10:58"))["premium"] == 119.9


def test_put_mirror_off_by_default():
    s = Settings()
    assert not _dip(s, Side.PUT)
    assert M._dips == {}
    assert _waive(s, Side.PUT) == (False, {})


def test_put_mirror_fires_when_enabled():
    s = Settings(dip_recovery_waiver_sides_csv="CALL,PUT")
    assert _dip(s, Side.PUT)
    _set_price(Side.PUT, 119.9)
    ok, meta = _waive(s, Side.PUT)
    assert ok and meta["key"] == "NIFTY:PUT:25750"


@pytest.mark.parametrize("side", [Side.CALL, Side.PUT])
def test_still_near_low_not_waived(side):
    s = Settings(dip_recovery_waiver_sides_csv="CALL,PUT")
    _dip(s, side)
    _set_price(side, 108.0)  # +5 %: dip not over yet
    ok, meta = _waive(s, side)
    assert not ok and meta["held"] == "still_near_low"


@pytest.mark.parametrize("side", [Side.CALL, Side.PUT])
def test_ran_too_far_not_waived(side):
    s = Settings(dip_recovery_waiver_sides_csv="CALL,PUT")
    _dip(s, side)
    _set_price(side, 130.0)  # +26.7 %: the rise is no longer young
    ok, meta = _waive(s, side)
    assert not ok and meta["held"] == "ran_too_far"


def test_lift_band_edges():
    s = Settings()
    _dip(s, prem=100.0)
    _set_price(Side.CALL, 108.0)
    assert _waive(s, record=False)[0]
    _set_price(Side.CALL, 125.0)
    assert not _waive(s, record=False)[0]


def test_only_fade_cancels_are_noted():
    s = Settings()
    assert not _dip(s, reason="chart_confidence_below_entry_min")
    assert not _dip(s, reason="exec_index_at_day_low_blocks_call")
    assert _dip(s, reason="exec_premium_fading_at_execution")


@pytest.mark.parametrize("reason", [
    "elite_fvq_chase_above_ceiling",
    "elite_chase_past_local_base_window",
    "elite_call_chase_past_local_base_window",
    "elite_explosive_chase_local_12pct",
    "elite_perfect_score_chase_blocked",
])
def test_elite_chase_reasons_waived(reason):
    s = Settings()
    _dip(s)
    _set_price(Side.CALL, 119.9)
    assert _waive(s, reason=reason, record=False)[0]


@pytest.mark.parametrize("reason", [
    "explosion_post_peak_chase",
    "explosion_session_trough_late_chase",
    "chase_blocked",
    "elite_score_below",
])
def test_explosion_lane_and_other_reasons_not_waived(reason):
    s = Settings()
    _dip(s)
    _set_price(Side.CALL, 119.9)
    assert _waive(s, reason=reason) == (False, {})


def test_window_expires_after_40_minutes():
    s = Settings()
    _dip(s, at="10:20")
    _set_price(Side.CALL, 119.9)
    assert _waive(s, at="11:00", record=False)[0]
    assert _waive(s, at="11:01") == (False, {})
    assert M._dips == {}


def test_repeat_cancel_lowers_low_without_sliding_window():
    s = Settings()
    _dip(s, at="10:20", prem=110.0)
    _dip(s, at="10:30", prem=102.6)
    d = M._dips["NIFTY:CALL:25750"]
    assert d["low"] == 102.6 and d["dipTs"] == _ts("10:20")


def test_hours():
    s = Settings()
    assert not _dip(s, at="09:58")
    assert not _dip(s, at="14:46")
    assert _dip(s, at="14:40")
    _set_price(Side.CALL, 119.9)
    assert _waive(s, at="15:05", record=False)[0]
    ok, meta = _waive(s, at="15:06")
    assert not ok and meta["held"] == "outside_window"


def test_one_entry_a_day_then_next_day_resets():
    s = Settings()
    _dip(s)
    _set_price(Side.CALL, 119.9)
    assert _waive(s)[0]
    M.record_dip_recovery_entry("NIFTY", 25750, Side.CALL, at=_ts("10:57"))
    assert M.recent_grant("NIFTY", 25750, Side.CALL, now=_ts("10:58")) is None
    _dip(s, at="11:30", strike=25800.0, prem=90.0)
    _set_price(Side.CALL, 100.0, strike=25800.0)
    ok, meta = _waive(s, at="11:40", strike=25800.0)
    assert not ok and meta["held"] == "daily_cap"
    # next session: the cap and the dips reset
    nxt = "2026-12-14"
    assert M.note_fade_reject(_Cand("NIFTY", Side.CALL, 25800.0, 90.0), FADE, settings=s,
                              now=_ts("10:20", nxt))
    M._dips["NIFTY:CALL:25800"]["lastPremium"] = 100.0
    assert M.dip_recovery_chase_waiver("NIFTY", Side.CALL, 25800.0, reason=FVQ, settings=s,
                                       now=_ts("10:30", nxt))[0]


def test_observer_tracks_low_and_live_price():
    """Dec 18 NIFTY 25750 CE: cancelled at ₹86.0, dipped to ₹84.35, re-picked at ₹92.95."""
    s = Settings()
    M.note_fade_reject(_Cand("NIFTY", Side.CALL, 25750.0, 86.0), FADE, settings=s,
                       now=_ts("10:00", "2026-12-18"))
    prices = iter([84.35, 88.0, 92.95])
    snaps = {"NIFTY": object()}
    with patch("app.engines.snapshot_fast.resolve_trade_premium",
               side_effect=lambda *a, **k: next(prices)):
        for hm in ("10:01", "10:02", "10:03"):
            M.observe_dip_recovery(snaps, settings=s, now=_ts(hm, "2026-12-18"))
    ok, meta = M.dip_recovery_chase_waiver(
        "NIFTY", Side.CALL, 25750.0, reason=FVQ, settings=s, now=_ts("10:03", "2026-12-18"),
    )
    assert ok and meta["lowSinceDip"] == 84.35 and meta["premium"] == 92.95


def test_disabled_does_nothing():
    s = Settings(dip_recovery_waiver_enabled=False)
    assert not _dip(s)
    assert _waive(s) == (False, {})
    assert M.dip_recovery_waiver_summary(s)["enabled"] is False


def test_unknown_contract_not_waived():
    s = Settings()
    _dip(s)
    _set_price(Side.CALL, 119.9)
    assert _waive(s, strike=25800.0) == (False, {})


def test_elite_engine_hook_uses_dip_recovery_when_with_day_says_no():
    from app.engines import elite_score_engine as E

    s = Settings()
    _dip(s, at="10:20")
    _set_price(Side.CALL, 119.9)
    evidence = {"symbol": "NIFTY", "strike": 25750.0, "premium": 119.9}
    when = datetime.fromtimestamp(_ts("10:57"), IST)
    with patch("app.engines.with_day_waivers.with_day_chase_waiver", return_value=(False, {})), \
         patch.object(M, "_ts", side_effect=lambda now=None: when.timestamp()):
        assert E._with_day_chase_waive(FVQ, evidence, "CALL", None) is True
        assert E._dip_recovery_chase_waive(
            "elite_perfect_score_chase_blocked", evidence, "CALL", None,
        ) is True
        # a put on the same strike has no recorded dip and PUT is off by default
        assert E._with_day_chase_waive(FVQ, evidence, "PUT", None) is False


def test_summary_shape():
    s = Settings()
    _dip(s)
    out = M.dip_recovery_waiver_summary(s, now=_ts("10:21"))
    assert out["enabled"] and out["sides"] == ["CALL"]
    assert out["watching"] == ["NIFTY:CALL:25750"]
    assert out["maxEntriesPerDay"] == 1 and out["entriesToday"] == 0
