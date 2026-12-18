"""Wide trailing exit — post-open explosion trades hold profit exits until −25% from a +30% peak.

Paired CALL + PUT cases: the rule is premium based, so both sides must behave identically.
"""

import asyncio
from datetime import datetime, timedelta
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest

from app.config import Settings
from app.engines import wide_trail_exit as wte
from app.engines.replay_clock import install_replay_minutes, restore_replay_minutes
from app.models.schemas import (
    AutoTraderState,
    Breadth,
    HeatmapStrike,
    MarketPhase,
    PaperTrade,
    Side,
    StrategyType,
    SymbolSnapshot,
)
from tests.mock_defaults import settings_mock

IST = ZoneInfo("Asia/Kolkata")
NOW = datetime(2026, 12, 16, 12, 0, tzinfo=IST)
SIDES = [Side.CALL, Side.PUT]


# Captured at import (collection), before conftest's per-test pass-through patch.
_REAL_APPLY = wte.apply_wide_trail_exit


@pytest.fixture(autouse=True)
def _real_hook(monkeypatch):
    # conftest makes the hook a pass-through for the rest of the suite.
    monkeypatch.setattr(wte, "apply_wide_trail_exit", _REAL_APPLY)


def _trade(side, *, entry=100.0, peak=None, opened=(11, 0), strategy=StrategyType.EXPLOSIVE, ctx=None):
    return PaperTrade(
        id=f"wt-{side.value}",
        symbol="NIFTY",
        side=side,
        strike=24000,
        entryPremium=entry,
        lots=2,
        openedAt=datetime(2026, 12, 16, opened[0], opened[1], tzinfo=IST),
        strategyType=strategy,
        maxLtp=peak,
        entryContext=dict(ctx or {"explosionTier": "ELITE"}),
    )


def _apply(trade, ltp, reason, pnl=0.0, settings=None, evp=None, now=None):
    return wte.apply_wide_trail_exit(
        trade,
        market_ltp=ltp,
        eval_premium=ltp if evp is None else evp,
        exit_reason=reason,
        pnl=pnl,
        lot_mult=65,
        settings=settings or Settings(),
        now=now or NOW,
    )


def test_defaults():
    s = Settings()
    assert s.wide_trail_exit_enabled is True
    assert (s.wide_trail_exit_arm_pct, s.wide_trail_exit_giveback_pct) == (30.0, 25.0)
    assert s.wide_trail_exit_start_hm == "09:45"


# --- before the +30% arm: profit-taking exits are held while in profit -----------------------

@pytest.mark.parametrize("side", SIDES)
@pytest.mark.parametrize("reason", [
    "explosion_tp_rung_floor",
    "explosion_profit_ladder_peak_keep",
    "explosion_runner_profit_guard",
    "explosion_stage_runner_hole_take",
    "explosion_trail_sl",
    "adaptive_trail_sl",
    "explosion_micro_profit_lock",
    "edge_momentum_exhaustion",
])
def test_profit_exit_held_before_arm(side, reason):
    t = _trade(side, peak=115.0)  # +15% peak, not armed
    out = _apply(t, 104.0, reason, pnl=520.0)
    assert out == (None, 0.0)
    wt = t.entryContext["wideTrail"]
    assert wt["armed"] is False and wt["heldBack"] == 1
    assert wt["lastHeldBack"]["reason"] == reason


@pytest.mark.parametrize("side", SIDES)
@pytest.mark.parametrize("reason", [
    "explosion_planned_stop_hit",
    "adaptive_stop_loss",
    "explosion_stop_loss",
    "explosion_never_green_hard_stop",
    "explosion_failed_launch",
    "explosion_emergency_stop",
    "live_session_market_close",
    "broker_reconcile_flat",
    "user_stop_ghost_open",
])
def test_risk_exits_never_held(side, reason):
    # Even in profit / armed, risk and session exits go through untouched.
    t = _trade(side, peak=150.0)
    assert _apply(t, 140.0, reason, pnl=1.0) == (reason, 1.0)


@pytest.mark.parametrize("side", SIDES)
def test_profit_exit_at_or_below_entry_not_held(side):
    # Only in-profit exits are held: at/below entry every existing exit still fires.
    t = _trade(side, peak=112.0)
    assert _apply(t, 99.0, "explosion_peak_fade_breakeven", pnl=-130.0) == (
        "explosion_peak_fade_breakeven", -130.0,
    )
    assert _apply(t, 100.0, "explosion_tp_rung_floor", pnl=0.0) == ("explosion_tp_rung_floor", 0.0)


@pytest.mark.parametrize("side", SIDES)
def test_no_exit_stays_no_exit_before_arm(side):
    t = _trade(side, peak=125.0)
    assert _apply(t, 110.0, None) == (None, 0.0)


# --- armed: hold above the floor, exit at −25% from the peak ---------------------------------

@pytest.mark.parametrize("side", SIDES)
def test_armed_holds_profit_exit_above_floor(side):
    t = _trade(side, peak=200.0)  # armed; floor 150
    assert _apply(t, 160.0, "explosion_profit_ladder_peak_keep", pnl=7800.0) == (None, 0.0)
    wt = t.entryContext["wideTrail"]
    assert wt["armed"] is True and wt["floor"] == 150.0 and wt["peak"] == 200.0


@pytest.mark.parametrize("side", SIDES)
def test_armed_exits_at_floor_even_without_other_exit(side):
    t = _trade(side, peak=200.0)
    reason, pnl = _apply(t, 150.0, None)
    assert reason == wte.WIDE_TRAIL_REASON
    assert pnl == (150.0 - 100.0) * 2 * 65
    assert t.entryContext["wideTrail"]["exit"] == wte.WIDE_TRAIL_REASON


@pytest.mark.parametrize("side", SIDES)
def test_armed_floor_replaces_profit_exit_reason(side):
    t = _trade(side, peak=200.0)
    reason, _ = _apply(t, 140.0, "explosion_tp_rung_floor", pnl=1.0)
    assert reason == wte.WIDE_TRAIL_REASON


@pytest.mark.parametrize("side", SIDES)
def test_arms_exactly_at_plus_30(side):
    t = _trade(side, peak=130.0)
    assert _apply(t, 120.0, "explosion_tp_rung_floor") == (None, 0.0)  # floor 97.5
    assert t.entryContext["wideTrail"]["armed"] is True
    t2 = _trade(side, peak=129.9)
    _apply(t2, 120.0, "explosion_tp_rung_floor")
    assert t2.entryContext["wideTrail"]["armed"] is False


@pytest.mark.parametrize("side", SIDES)
def test_live_ltp_above_stored_peak_counts(side):
    t = _trade(side, peak=120.0)
    _apply(t, 135.0, None)
    assert t.entryContext["wideTrail"]["armed"] is True
    assert t.entryContext["wideTrail"]["peak"] == 135.0


@pytest.mark.parametrize("side", SIDES)
def test_configurable_arm_and_giveback(side):
    s = Settings(wide_trail_exit_arm_pct=20.0, wide_trail_exit_giveback_pct=10.0)
    t = _trade(side, peak=125.0)
    reason, _ = _apply(t, 112.0, None, settings=s)  # armed at +20%, floor 112.5
    assert reason == wte.WIDE_TRAIL_REASON


# --- scope ------------------------------------------------------------------------------------

@pytest.mark.parametrize("side", SIDES)
def test_open_book_trades_untouched(side):
    t = _trade(side, peak=115.0, opened=(9, 44))
    assert _apply(t, 104.0, "explosion_tp_rung_floor", pnl=520.0) == ("explosion_tp_rung_floor", 520.0)
    assert "wideTrail" not in t.entryContext


@pytest.mark.parametrize("side", SIDES)
def test_applies_from_0945(side):
    t = _trade(side, peak=115.0, opened=(9, 45))
    assert _apply(t, 104.0, "explosion_tp_rung_floor", pnl=520.0) == (None, 0.0)


@pytest.mark.parametrize("side", SIDES)
def test_non_explosion_trades_untouched(side):
    t = _trade(side, peak=115.0, strategy=StrategyType.SCALP)
    assert _apply(t, 104.0, "explosion_tp_rung_floor", pnl=5.0) == ("explosion_tp_rung_floor", 5.0)


@pytest.mark.parametrize("side", SIDES)
def test_kill_switch(side):
    t = _trade(side, peak=200.0)
    s = Settings(wide_trail_exit_enabled=False)
    assert _apply(t, 104.0, "explosion_tp_rung_floor", pnl=5.0, settings=s) == ("explosion_tp_rung_floor", 5.0)
    assert _apply(t, 140.0, None, settings=s) == (None, 0.0)


# --- profit floor: once up min(28 pts, 8%), never slide back for good below entry +3% ----------
# Two lines: at or below entry +1% (hard) it sells at once; between +1% and +3% (keep) the LTP
# must stay at or below the keep line for 30 s — a quick dip that climbs back resets the wait.


def _at(seconds):
    return NOW + timedelta(seconds=seconds)


def test_profit_floor_defaults():
    s = Settings()
    assert s.wide_trail_profit_floor_enabled is True
    assert (
        s.wide_trail_profit_floor_protect_pct,
        s.wide_trail_profit_floor_protect_max_pts,
        s.wide_trail_profit_floor_keep_pct,
        s.wide_trail_profit_floor_hard_pct,
        s.wide_trail_profit_floor_confirm_seconds,
    ) == (8.0, 28.0, 3.0, 1.0, 30.0)


@pytest.mark.parametrize("side", SIDES)
def test_profit_floor_dec18_quick_dip_is_held(side):
    # Dec 18 NIFTY 25800 CE: entry 103.4, peak 112.0 (+8.3%), dipped to 104.55 at 14:07 and the
    # first-touch floor sold it; it then ran to 115.9. Keep 106.50, hard 104.43: the dip waits.
    t = _trade(side, entry=103.4, peak=112.0)
    assert _apply(t, 104.55, None, now=_at(0)) == (None, 0.0)
    wt = t.entryContext["wideTrail"]
    assert wt["profitFloor"] == {
        "protectPts": 8.27, "protected": True, "keepLevel": 106.5, "hardLevel": 104.43,
        "confirmSeconds": 30.0,
    }
    assert wt["profitFloorBelowSince"] == _at(0).isoformat()
    assert wt["profitFloorWait"]["ltp"] == 104.55
    assert _apply(t, 105.2, None, now=_at(20)) == (None, 0.0)
    assert t.entryContext["wideTrail"]["profitFloorWait"]["seconds"] == 20.0
    # Climbs back above the keep line inside 30 s → wait cleared, trade keeps running.
    assert _apply(t, 107.0, None, now=_at(25)) == (None, 0.0)
    wt = t.entryContext["wideTrail"]
    assert "profitFloorBelowSince" not in wt and "profitFloorWait" not in wt
    assert _apply(t, 115.9, None, now=_at(600)) == (None, 0.0)
    assert "exit" not in t.entryContext["wideTrail"]


@pytest.mark.parametrize("side", SIDES)
def test_profit_floor_hard_line_sells_at_once(side):
    t = _trade(side, entry=103.4, peak=112.0)
    reason, pnl = _apply(t, 104.4, None, now=_at(0))
    assert reason == wte.PROFIT_FLOOR_REASON
    assert pnl == pytest.approx((104.4 - 103.4) * 2 * 65)
    wt = t.entryContext["wideTrail"]
    assert wt["profitFloorTrigger"] == "hard" and wt["exit"] == wte.PROFIT_FLOOR_REASON


@pytest.mark.parametrize("side", SIDES)
def test_profit_floor_dec17_slow_slide_sells_after_confirm(side):
    # Dec 17 NIFTY 25600 CE: entry 190.2, peak 210.75, slid back and rode to the 15:15 close at
    # 185.7. Keep 195.91 / hard 192.10: a slide that stays under the keep line for 30 s sells.
    t = _trade(side, entry=190.2, peak=210.75)
    assert _apply(t, 195.5, None, now=_at(0)) == (None, 0.0)
    assert _apply(t, 194.8, None, now=_at(29)) == (None, 0.0)
    reason, pnl = _apply(t, 194.5, None, now=_at(30))
    assert reason == wte.PROFIT_FLOOR_REASON
    assert pnl == pytest.approx((194.5 - 190.2) * 2 * 65)
    wt = t.entryContext["wideTrail"]
    assert wt["profitFloorTrigger"] == "confirmed"
    assert wt["profitFloorBelowSeconds"] == 30.0
    assert wt["profitFloor"]["keepLevel"] == 195.91 and wt["profitFloor"]["hardLevel"] == 192.1


@pytest.mark.parametrize("side", SIDES)
def test_profit_floor_wait_restarts_after_recovery(side):
    t = _trade(side, entry=100.0, peak=110.0)
    assert _apply(t, 102.5, None, now=_at(0)) == (None, 0.0)
    assert _apply(t, 103.5, None, now=_at(20)) == (None, 0.0)   # back above keep 103.0
    assert _apply(t, 102.5, None, now=_at(40)) == (None, 0.0)   # fresh clock from 40 s
    assert t.entryContext["wideTrail"]["profitFloorBelowSince"] == _at(40).isoformat()
    assert _apply(t, 102.5, None, now=_at(69)) == (None, 0.0)
    assert _apply(t, 102.5, None, now=_at(70))[0] == wte.PROFIT_FLOOR_REASON


@pytest.mark.parametrize("side", SIDES)
def test_profit_floor_hard_line_ends_a_running_wait(side):
    t = _trade(side, entry=100.0, peak=110.0)
    assert _apply(t, 102.0, None, now=_at(0)) == (None, 0.0)
    reason, _ = _apply(t, 101.0, None, now=_at(5))   # exactly the hard line
    assert reason == wte.PROFIT_FLOOR_REASON
    assert t.entryContext["wideTrail"]["profitFloorTrigger"] == "hard"


@pytest.mark.parametrize("side", SIDES)
def test_profit_floor_confirm_zero_is_first_touch(side):
    s = Settings(wide_trail_profit_floor_confirm_seconds=0.0, wide_trail_profit_floor_keep_pct=2.0)
    t = _trade(side, entry=103.4, peak=112.0)
    assert _apply(t, 105.5, None, settings=s) == (None, 0.0)   # keep 105.47
    reason, _ = _apply(t, 105.4, None, settings=s)
    assert reason == wte.PROFIT_FLOOR_REASON
    assert t.entryContext["wideTrail"]["profitFloorTrigger"] == "touch"


@pytest.mark.parametrize("side", SIDES)
def test_profit_floor_holds_above_keep_level(side):
    # Above +3% the wide trail still holds profit exits — runners keep running.
    t = _trade(side, entry=190.2, peak=210.75)
    assert _apply(t, 197.0, "explosion_tp_rung_floor", pnl=377.0) == (None, 0.0)
    assert _apply(t, 197.0, None) == (None, 0.0)
    assert t.entryContext["wideTrail"]["heldBack"] == 1
    assert "profitFloorWait" not in t.entryContext["wideTrail"]


@pytest.mark.parametrize("side", SIDES)
def test_profit_floor_not_protected_below_8pct(side):
    t = _trade(side, entry=100.0, peak=107.9)
    assert _apply(t, 100.5, None) == (None, 0.0)
    assert t.entryContext["wideTrail"]["profitFloor"] == {
        "protectPts": 8.0, "protected": False, "keepLevel": None, "hardLevel": None,
        "confirmSeconds": 30.0,
    }
    assert "profitFloorAt" not in t.entryContext["wideTrail"]
    assert "profitFloorBelowSince" not in t.entryContext["wideTrail"]


@pytest.mark.parametrize("side", SIDES)
def test_profit_floor_protects_exactly_at_8pct(side):
    t = _trade(side, entry=100.0, peak=108.0)
    assert _apply(t, 101.0, None)[0] == wte.PROFIT_FLOOR_REASON


@pytest.mark.parametrize("side", SIDES)
def test_profit_floor_live_ltp_counts_toward_protect(side):
    # The live tick can set the peak before maxLtp is stamped.
    t = _trade(side, entry=100.0, peak=104.0)
    assert _apply(t, 109.0, None) == (None, 0.0)
    assert t.entryContext["wideTrail"]["profitFloor"]["protected"] is True


@pytest.mark.parametrize("side", SIDES)
def test_profit_floor_holds_profit_exit_during_wait_then_releases(side):
    t = _trade(side, entry=100.0, peak=115.0)
    assert _apply(t, 102.0, "explosion_tp_rung_floor", pnl=260.0, now=_at(0)) == (None, 0.0)
    wt = t.entryContext["wideTrail"]
    assert wt["heldBack"] == 1 and wt["profitFloorWait"]["seconds"] == 0.0
    reason, pnl = _apply(t, 102.0, "explosion_tp_rung_floor", pnl=260.0, now=_at(30))
    assert reason == wte.PROFIT_FLOOR_REASON
    assert pnl == pytest.approx(2.0 * 2 * 65)
    wt = t.entryContext["wideTrail"]
    assert wt["releasedReason"] == "explosion_tp_rung_floor"
    assert wt["profitFloorTrigger"] == "confirmed"


@pytest.mark.parametrize("side", SIDES)
def test_profit_floor_releases_held_profit_exit_at_hard_line(side):
    t = _trade(side, entry=100.0, peak=115.0)
    reason, pnl = _apply(t, 100.8, "explosion_tp_rung_floor", pnl=104.0)
    assert reason == wte.PROFIT_FLOOR_REASON
    assert pnl == pytest.approx(0.8 * 2 * 65)
    assert t.entryContext["wideTrail"]["releasedReason"] == "explosion_tp_rung_floor"


@pytest.mark.parametrize("side", SIDES)
def test_profit_floor_dear_premium_caps_at_28_pts(side):
    # ₹606.5 SENSEX premium: 8% would be 48.5 pts; the 28-pt cap sets the protect line.
    t = _trade(side, entry=606.5, peak=606.5 + 27.0)
    assert _apply(t, 610.0, None) == (None, 0.0)
    assert t.entryContext["wideTrail"]["profitFloor"]["protected"] is False
    t2 = _trade(side, entry=606.5, peak=606.5 + 28.0)
    assert _apply(t2, 625.0, None) == (None, 0.0)
    assert t2.entryContext["wideTrail"]["profitFloor"] == {
        "protectPts": 28.0, "protected": True, "keepLevel": 624.7, "hardLevel": 612.57,
        "confirmSeconds": 30.0,
    }
    assert _apply(t2, 620.0, None, now=_at(0)) == (None, 0.0)
    assert _apply(t2, 612.5, None, now=_at(1))[0] == wte.PROFIT_FLOOR_REASON


@pytest.mark.parametrize("side", SIDES)
def test_profit_floor_gap_below_entry_still_exits(side):
    # A gap through both lines with no other exit firing still gets out at once.
    t = _trade(side, entry=100.0, peak=112.0)
    reason, pnl = _apply(t, 97.0, None)
    assert reason == wte.PROFIT_FLOOR_REASON
    assert pnl == pytest.approx(-3.0 * 2 * 65)
    assert t.entryContext["wideTrail"]["profitFloorTrigger"] == "hard"


@pytest.mark.parametrize("side", SIDES)
def test_profit_floor_keeps_existing_exit_reason_below_entry(side):
    t = _trade(side, entry=100.0, peak=112.0)
    assert _apply(t, 99.0, "explosion_peak_fade_breakeven", pnl=-130.0) == (
        "explosion_peak_fade_breakeven", -130.0,
    )


@pytest.mark.parametrize("side", SIDES)
@pytest.mark.parametrize("reason", [
    "explosion_planned_stop_hit",
    "adaptive_stop_loss",
    "live_session_market_close",
    "explosion_no_progress",
])
def test_profit_floor_never_overrides_other_exits(side, reason):
    # Risk exits pass straight through — also while a dip wait is running.
    t = _trade(side, entry=100.0, peak=115.0)
    assert _apply(t, 102.0, None, now=_at(0)) == (None, 0.0)
    assert _apply(t, 102.0, reason, pnl=260.0, now=_at(5)) == (reason, 260.0)


@pytest.mark.parametrize("side", SIDES)
def test_profit_floor_after_plus_30_fires_before_giveback(side):
    # Peak +32%: the −25% giveback line (99.0) sits below entry; the floor fires first.
    t = _trade(side, entry=100.0, peak=132.0)
    assert _apply(t, 102.5, None) == (None, 0.0)
    reason, _ = _apply(t, 100.9, None)
    assert reason == wte.PROFIT_FLOOR_REASON


@pytest.mark.parametrize("side", SIDES)
def test_profit_floor_big_runner_still_uses_giveback(side):
    t = _trade(side, entry=100.0, peak=200.0)
    assert _apply(t, 160.0, None) == (None, 0.0)
    reason, _ = _apply(t, 150.0, None)
    assert reason == wte.WIDE_TRAIL_REASON


@pytest.mark.parametrize("side", SIDES)
def test_profit_floor_switch_off(side):
    s = Settings(wide_trail_profit_floor_enabled=False)
    t = _trade(side, entry=190.2, peak=210.75)
    assert _apply(t, 191.0, None, settings=s) == (None, 0.0)
    assert t.entryContext["wideTrail"]["profitFloor"]["protected"] is False
    s0 = Settings(wide_trail_profit_floor_protect_pct=0.0)
    t2 = _trade(side, entry=190.2, peak=210.75)
    assert _apply(t2, 191.0, None, settings=s0) == (None, 0.0)


@pytest.mark.parametrize("side", SIDES)
def test_profit_floor_off_when_wide_trail_off(side):
    s = Settings(wide_trail_exit_enabled=False)
    t = _trade(side, entry=190.2, peak=210.75)
    assert _apply(t, 191.0, None, settings=s) == (None, 0.0)
    assert "wideTrail" not in t.entryContext


@pytest.mark.parametrize("side", SIDES)
def test_profit_floor_open_book_untouched(side):
    t = _trade(side, entry=190.2, peak=210.75, opened=(9, 44))
    assert _apply(t, 191.0, None) == (None, 0.0)
    assert "wideTrail" not in t.entryContext


@pytest.mark.parametrize("side", SIDES)
def test_profit_floor_non_explosion_untouched(side):
    t = _trade(side, entry=190.2, peak=210.75, strategy=StrategyType.SCALP)
    assert _apply(t, 191.0, None) == (None, 0.0)


@pytest.mark.parametrize("side", SIDES)
def test_profit_floor_configurable(side):
    s = Settings(
        wide_trail_profit_floor_protect_pct=10.0,
        wide_trail_profit_floor_keep_pct=4.0,
        wide_trail_profit_floor_hard_pct=2.0,
        wide_trail_profit_floor_confirm_seconds=60.0,
    )
    t = _trade(side, entry=100.0, peak=109.0)
    assert _apply(t, 100.5, None, settings=s) == (None, 0.0)  # +9% < 10%: not protected
    t2 = _trade(side, entry=100.0, peak=110.0)
    assert _apply(t2, 104.5, None, settings=s, now=_at(0)) == (None, 0.0)   # keep 104
    assert _apply(t2, 103.0, None, settings=s, now=_at(0)) == (None, 0.0)   # wait starts
    assert _apply(t2, 103.0, None, settings=s, now=_at(59)) == (None, 0.0)
    assert _apply(t2, 103.0, None, settings=s, now=_at(60))[0] == wte.PROFIT_FLOOR_REASON
    t3 = _trade(side, entry=100.0, peak=110.0)
    assert _apply(t3, 102.0, None, settings=s)[0] == wte.PROFIT_FLOOR_REASON  # hard 102


@pytest.mark.parametrize("side", SIDES)
def test_profit_floor_hard_line_never_above_keep_line(side):
    s = Settings(wide_trail_profit_floor_keep_pct=2.0, wide_trail_profit_floor_hard_pct=5.0)
    t = _trade(side, entry=100.0, peak=110.0)
    assert _apply(t, 103.0, None, settings=s) == (None, 0.0)   # above keep 102: no wait
    assert t.entryContext["wideTrail"]["profitFloor"]["hardLevel"] == 102.0
    assert _apply(t, 102.0, None, settings=s)[0] == wte.PROFIT_FLOOR_REASON


@pytest.mark.parametrize("side", SIDES)
def test_profit_floor_stamps_protect_time_once(side):
    t = _trade(side, entry=100.0, peak=110.0)
    _apply(t, 105.0, None)
    first = t.entryContext["wideTrail"]["profitFloorAt"]
    assert first == NOW.isoformat()
    _apply(t, 106.0, None, now=_at(60))
    assert t.entryContext["wideTrail"]["profitFloorAt"] == first


@pytest.mark.parametrize("side", SIDES)
def test_profit_floor_bad_wait_stamp_restarts_clock(side):
    t = _trade(side, entry=100.0, peak=110.0, ctx={"wideTrail": {"profitFloorBelowSince": "junk"}})
    assert _apply(t, 102.0, None, now=_at(100)) == (None, 0.0)
    assert t.entryContext["wideTrail"]["profitFloorBelowSince"] == _at(100).isoformat()


def test_profit_floor_levels_helper():
    s = Settings()
    assert wte.profit_floor_levels(190.2, 210.75, s) == {
        "enabled": True, "protectPts": 15.22, "protected": True, "keepLevel": 195.91,
        "hardLevel": 192.1,
    }
    assert wte.profit_floor_levels(190.2, 205.0, s)["protected"] is False
    assert wte.profit_floor_levels(190.2, 205.0, s)["hardLevel"] is None
    assert wte.profit_floor_levels(0.0, 10.0, s)["protected"] is False


def test_reason_classifier():
    assert wte.is_profit_taking_reason("explosion_tp_rung_between_fade")
    assert wte.is_profit_taking_reason("explosion_profit_ladder_multiple_fast_fade")
    assert not wte.is_profit_taking_reason("explosion_barely_green_stop")
    assert not wte.is_profit_taking_reason("explosion_no_progress")
    assert not wte.is_profit_taking_reason("")
    assert not wte.is_profit_taking_reason(None)


def test_summary_for_status_page():
    s = wte.wide_trail_exit_summary(Settings())
    assert s == {
        "enabled": True, "armPct": 30.0, "givebackPct": 25.0, "appliesFrom": "09:45",
        "strategy": "EXPLOSIVE",
        "profitFloor": {
            "enabled": True, "protectPct": 8.0, "protectMaxPts": 28.0, "keepPct": 3.0,
            "hardPct": 1.0, "confirmSeconds": 30.0,
        },
        "reasons": [wte.WIDE_TRAIL_REASON, wte.PROFIT_FLOOR_REASON],
    }


def test_suite_default_is_pass_through():
    # Outside this file conftest replaces the hook; here the fixture restored the real one.
    assert wte.apply_wide_trail_exit is _REAL_APPLY


# --- wired into the open-trade exit loop -------------------------------------------------------

def _snap(call_ltp, put_ltp):
    return SymbolSnapshot(
        symbol="NIFTY",
        timestamp=datetime.now(IST),
        marketPhase=MarketPhase.LIVE_MARKET,
        dataAvailable=True,
        breadth=Breadth(score=50, bias="NEUTRAL", aligned=False),
        heatmap=[HeatmapStrike(
            strike=24000, callLtp=call_ltp, putLtp=put_ltp,
            callInstrumentKey="NSE_FO|12345", putInstrumentKey="NSE_FO|67890",
        )],
    )


def _loop_settings(**kw):
    return settings_mock(
        adaptive_exits_enabled=False,
        explosion_capture_mode=True,
        swing_trading_enabled=False,
        enable_live_trading=False,
        paper_live_parity_enabled=False,
        paper_trading=True,
        auto_trading_enabled=True,
        edge_engine_enabled=False,
        live_session_close_force_exit_enabled=False,
        **kw,
    )


def _run_loop(trade, ltp, settings, explosion_exit=("explosion_tp_rung_floor", 650.0)):
    from app.engines.auto_trader import _process_open_trades

    state = AutoTraderState(openPaperTrades=[trade])
    snap = _snap(ltp, ltp)
    key = "NSE_FO|12345" if trade.side == Side.CALL else "NSE_FO|67890"
    trade.entryContext["instrumentKey"] = key
    token = install_replay_minutes(lambda: 12 * 60)
    try:
        with patch("app.engines.auto_trader.get_settings", return_value=settings), \
             patch("app.engines.auto_trader._risk_engine"), \
             patch("app.engines.auto_trader.evaluate_explosion_exit",
                   return_value=explosion_exit), \
             patch("app.engines.auto_trader.trade_store"), \
             patch("app.engines.auto_trader._checkpoint_open_trade_if_due"), \
             patch("app.engines.auto_trader.should_simulate_slippage", return_value=False), \
             patch("app.engines.auto_trader.exit_premium_for_trade", side_effect=lambda _t, p: p), \
             patch("app.engines.auto_trader._mark_open_trade_ltp", side_effect=lambda t, p, **_k: p), \
             patch("app.engines.snapshot_fast.get_ltp", return_value=None, create=True):
            asyncio.run(_process_open_trades(state, {"NIFTY": snap}, None))
    finally:
        restore_replay_minutes(token)
    return trade


@pytest.mark.parametrize("side", SIDES)
def test_loop_holds_profit_exit_when_on(side):
    t = _run_loop(_trade(side, peak=115.0), 105.0, _loop_settings())
    assert t.status == "OPEN"
    assert t.entryContext["wideTrail"]["heldBack"] == 1


@pytest.mark.parametrize("side", SIDES)
def test_loop_unchanged_when_off(side):
    t = _run_loop(_trade(side, peak=115.0), 105.0, _loop_settings(wide_trail_exit_enabled=False))
    assert t.status == "CLOSED"
    assert t.exitReason == "explosion_tp_rung_floor"


@pytest.mark.parametrize("side", SIDES)
def test_loop_profit_floor_closes_without_other_exit(side):
    # 100.8 is under the hard line (101.0) → sells on this pass.
    t = _run_loop(_trade(side, peak=115.0), 100.8, _loop_settings(), explosion_exit=(None, 0.0))
    assert t.status == "CLOSED"
    assert t.exitReason == wte.PROFIT_FLOOR_REASON
    assert t.entryContext["wideTrail"]["profitFloorTrigger"] == "hard"


@pytest.mark.parametrize("side", SIDES)
def test_loop_profit_floor_releases_held_profit_exit(side):
    t = _run_loop(_trade(side, peak=115.0), 100.8, _loop_settings())
    assert t.status == "CLOSED"
    assert t.exitReason == wte.PROFIT_FLOOR_REASON
    assert t.entryContext["wideTrail"]["releasedReason"] == "explosion_tp_rung_floor"


@pytest.mark.parametrize("side", SIDES)
def test_loop_profit_floor_quick_dip_keeps_trade_open(side):
    # 102.0 sits between the hard (101) and keep (103) lines: the first pass only starts the wait.
    t = _run_loop(_trade(side, peak=115.0), 102.0, _loop_settings())
    assert t.status == "OPEN"
    wt = t.entryContext["wideTrail"]
    assert wt["profitFloorWait"]["ltp"] == 102.0
    assert wt["heldBack"] == 1


@pytest.mark.parametrize("side", SIDES)
def test_loop_profit_floor_sells_after_confirm(side):
    started = (datetime.now(IST) - timedelta(seconds=45)).isoformat()
    t = _trade(side, peak=115.0, ctx={"explosionTier": "ELITE",
                                      "wideTrail": {"profitFloorBelowSince": started}})
    t = _run_loop(t, 102.0, _loop_settings(), explosion_exit=(None, 0.0))
    assert t.status == "CLOSED"
    assert t.exitReason == wte.PROFIT_FLOOR_REASON
    assert t.entryContext["wideTrail"]["profitFloorTrigger"] == "confirmed"


@pytest.mark.parametrize("side", SIDES)
def test_loop_profit_floor_off_keeps_trade_open(side):
    s = _loop_settings(wide_trail_profit_floor_enabled=False)
    t = _run_loop(_trade(side, peak=115.0), 100.8, s, explosion_exit=(None, 0.0))
    assert t.status == "OPEN"
