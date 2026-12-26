"""PUT higher-low re-arm — buy the turn after a fade cancel (PUT; CALL mirror off by default)."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime
from types import SimpleNamespace
from typing import Any, Optional
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

import pytest

from app.config import Settings
from app.engines import put_higher_low_rearm as M
from app.models.schemas import Side

IST = ZoneInfo("Asia/Kolkata")
FADE = "exec_mtf_premium_1m_fading"


def _ts(hm: str, day: str = "2026-12-10") -> float:
    return datetime.fromisoformat(f"{day}T{hm}:00").replace(tzinfo=IST).timestamp()


@dataclass
class _Cand:
    symbol: str
    side: Side
    strike: float
    premium: float
    mode: str = "explosion"
    score: float = 300.0
    tier: Optional[str] = "ELITE"
    snap: Any = None
    pretrade_meta: Optional[dict] = None


def _s(**kw):
    # Off by default since Dec 26 (old checks decide puts); these tests cover the rule itself.
    return Settings(**{"put_higher_low_rearm_enabled": True, **kw})


@pytest.fixture(autouse=True)
def _clean():
    M.reset_put_higher_low_rearm()
    yield
    M.reset_put_higher_low_rearm()


def _dec10(s, *, session_low=117.0, window_high=250.55, lifted=190.8):
    """Dec 10 SENSEX 84500 PE: cancelled at ₹164.05 (12:16), turned to ₹190.8 (12:18)."""
    c = _Cand("SENSEX", Side.PUT, 84500.0, 164.05)
    assert M.arm_on_fade_reject(c, FADE, settings=s, now=_ts("12:16"))
    p = M._pending["SENSEX:PUT:84500"]
    p.update(low=164.05, lastPremium=lifted)
    return p, M.evaluate_rearm(p, settings=s, now=_ts("12:18"),
                               session_low=session_low, window_high=window_high)


def test_defaults_put_only_and_off():
    st = Settings()
    # Dec 26: its ≥10 % lift always sat above the 7 % near-base cap (122 live tries, 0 trades);
    # letting it decide instead lost 4 of 5 → off, the older checks decide puts.
    assert st.put_higher_low_rearm_enabled is False


def test_off_by_default_arms_nothing():
    c = _Cand("SENSEX", Side.PUT, 84500.0, 164.05)
    assert M.arm_on_fade_reject(c, FADE, settings=Settings(), now=_ts("12:16")) is False
    assert M._pending == {}


def test_defaults_put_only_when_enabled():
    st = _s()
    assert st.put_higher_low_rearm_sides_csv == "PUT"
    assert st.put_higher_low_rearm_max_entries_per_day == 2
    assert st.put_higher_low_rearm_min_lift_pct == 10.0


def test_dec10_put_turn_fires():
    _, (fire, reason, meta) = _dec10(_s())
    assert fire and reason == "ok" and meta["active"] is True
    assert meta["sessionLiftPct"] == pytest.approx(40.2, abs=0.1)
    assert meta["pullbackPct"] == pytest.approx(34.5, abs=0.1)


def test_call_mirror_not_armed_by_default():
    c = _Cand("NIFTY", Side.CALL, 25900.0, 164.05)
    assert M.arm_on_fade_reject(c, FADE, settings=_s(), now=_ts("12:16")) is False
    assert M._pending == {}


def test_call_mirror_fires_when_enabled():
    s = _s(put_higher_low_rearm_sides_csv="PUT,CALL")
    c = _Cand("NIFTY", Side.CALL, 25900.0, 164.05)
    assert M.arm_on_fade_reject(c, FADE, settings=s, now=_ts("12:16"))
    p = M._pending["NIFTY:CALL:25900"]
    p.update(low=164.05, lastPremium=190.8)
    fire, _, _ = M.evaluate_rearm(p, settings=s, now=_ts("12:18"),
                                  session_low=117.0, window_high=250.55)
    assert fire


def test_only_fade_reasons_arm():
    c = _Cand("SENSEX", Side.PUT, 84500.0, 164.05)
    assert not M.arm_on_fade_reject(c, "exec_chart_not_aligned", settings=_s(), now=_ts("12:16"))
    for reason in ("exec_mtf_premium_5m_fading", "exec_premium_fading_at_execution"):
        assert M.arm_on_fade_reject(c, reason, settings=_s(), now=_ts("12:16"))


def test_disabled_does_nothing():
    c = _Cand("SENSEX", Side.PUT, 84500.0, 164.05)
    s = _s(put_higher_low_rearm_enabled=False)
    assert not M.arm_on_fade_reject(c, FADE, settings=s, now=_ts("12:16"))
    assert M.due_put_higher_low_rearm_candidates(settings=s, now=_ts("12:18")) == []


@pytest.mark.parametrize("hm", ["09:55", "14:50"])
def test_outside_window_not_armed(hm):
    c = _Cand("SENSEX", Side.PUT, 84500.0, 164.05)
    assert not M.arm_on_fade_reject(c, FADE, settings=_s(), now=_ts(hm))


def test_no_lift_no_fire():
    _, (fire, reason, _) = _dec10(_s(), lifted=175.0)  # +6.7 % off the low
    assert not fire and reason == "no_lift"


def test_lower_low_bounce_not_bought():
    # The low IS the session low (still making new lows) → a bounce, not a higher low.
    _, (fire, reason, _) = _dec10(_s(), session_low=160.0)
    assert not fire and reason == "not_higher_low"


def test_shallow_pullback_not_bought():
    _, (fire, reason, _) = _dec10(_s(), window_high=200.0)  # only 18 % below the 30-min high
    assert not fire and reason == "shallow_pullback"


def test_chased_above_cancel_price_not_bought():
    _, (fire, reason, _) = _dec10(_s(), lifted=220.0)  # > 164 × 1.30
    assert not fire and reason == "chased_above_armed"


def test_missing_history_fails_closed():
    s = _s()
    c = _Cand("SENSEX", Side.PUT, 84500.0, 164.05)
    M.arm_on_fade_reject(c, FADE, settings=s, now=_ts("12:16"))
    p = M._pending["SENSEX:PUT:84500"]
    p.update(lastPremium=190.8)
    with patch.object(M, "_session_low", return_value=None), patch.object(
        M, "_window_high", return_value=None
    ):
        fire, reason, _ = M.evaluate_rearm(p, settings=s, now=_ts("12:18"))
    assert not fire and reason == "no_history"


def _due(s, now, *, session_low=117.0, window_high=250.55):
    with patch.object(M, "_session_low", return_value=session_low), patch.object(
        M, "_window_high", return_value=window_high
    ):
        return M.due_put_higher_low_rearm_candidates(settings=s, now=now)


def test_observer_tracks_low_then_due_with_meta():
    s = _s()
    c = _Cand("SENSEX", Side.PUT, 84500.0, 170.0)
    M.arm_on_fade_reject(c, FADE, settings=s, now=_ts("12:15"))
    prices = iter([164.05, 166.9, 190.8])
    snaps = {"SENSEX": object()}
    with patch("app.engines.snapshot_fast.resolve_trade_premium",
               side_effect=lambda *a, **k: next(prices)):
        M.observe_put_higher_low_rearm(snaps, settings=s, now=_ts("12:16"))
        M.observe_put_higher_low_rearm(snaps, settings=s, now=_ts("12:17"))
        assert _due(s, _ts("12:17")) == []
        M.observe_put_higher_low_rearm(snaps, settings=s, now=_ts("12:18"))
    due = _due(s, _ts("12:18"))
    assert len(due) == 1
    d = due[0]
    assert d.premium == 190.8 and d.snap is snaps["SENSEX"]
    assert M.candidate_is_rearm(d)
    assert d.pretrade_meta[M.META_KEY]["low"] == 164.05
    # retry throttle
    assert _due(s, _ts("12:18") + 5) == []


def test_drop_too_far_below_cancel_expires():
    s = _s()
    c = _Cand("SENSEX", Side.PUT, 84500.0, 200.0)
    M.arm_on_fade_reject(c, FADE, settings=s, now=_ts("12:00"))
    with patch("app.engines.snapshot_fast.resolve_trade_premium", return_value=130.0):
        M.observe_put_higher_low_rearm({"SENSEX": object()}, settings=s, now=_ts("12:05"))
    assert M._pending == {}


def test_watch_window_expires():
    s = _s()
    c = _Cand("SENSEX", Side.PUT, 84500.0, 164.05)
    M.arm_on_fade_reject(c, FADE, settings=s, now=_ts("12:00"))
    M._pending["SENSEX:PUT:84500"].update(lastPremium=190.0)
    assert _due(s, _ts("12:21")) == []
    assert M._pending == {}


def test_daily_cap_spacing_and_next_day_reset():
    s = _s()
    M.record_put_higher_low_rearm_entry("SENSEX", 84500, Side.PUT, at=_ts("10:09"))
    _p, _ = _dec10(s)
    assert len(_due(s, _ts("10:20"))) == 0  # 11 min after the last entry (min gap 15)
    M.record_put_higher_low_rearm_entry("SENSEX", 84400, Side.PUT, at=_ts("11:50"))
    _dec10(s)
    assert _due(s, _ts("12:18")) == []  # 2/day used
    assert M.put_higher_low_rearm_summary(s, now=_ts("12:18"))["entriesToday"] == 2
    # next session: counters roll
    assert M.put_higher_low_rearm_summary(s, now=_ts("10:30", "2026-12-11"))["entriesToday"] == 0


def test_entry_clears_pending_and_context_flag():
    s = _s()
    _dec10(s)
    M.record_put_higher_low_rearm_entry("SENSEX", 84500.0, Side.PUT, at=_ts("12:18"))
    assert "SENSEX:PUT:84500" not in M._pending
    assert M.entry_context_used_rearm({M.META_KEY: {"active": True}})
    assert not M.entry_context_used_rearm({})


def test_retry_runs_full_entry_path_and_records_funnel():
    from app.engines import auto_trader as at

    cand = _Cand("SENSEX", Side.PUT, 84500.0, 190.8,
                 pretrade_meta={M.META_KEY: {"active": True, "low": 164.05}})
    opener = AsyncMock(return_value=(True, "opened"))
    funnel = AsyncMock()
    with patch.object(M, "due_put_higher_low_rearm_candidates", return_value=[cand]), patch.object(
        at, "_open_from_candidate", opener
    ), patch.object(at, "_record_funnel_event_safe", funnel):
        ok = asyncio.run(at._retry_put_higher_low_rearm(
            SimpleNamespace(openPaperTrades=[]), None, None, {}, "c1", [],
        ))
    assert ok is True
    assert opener.await_args.args[0] is cand
    evt = funnel.await_args.args[0]
    assert evt["event"] == "ENTERED_HIGHER_LOW_REARM" and evt["rearm"]["low"] == 164.05


def test_retry_skipped_while_position_open():
    from app.engines import auto_trader as at
    from app.models.schemas import StrategyType

    cand = _Cand("SENSEX", Side.PUT, 84500.0, 190.8,
                 pretrade_meta={M.META_KEY: {"active": True}})
    opener = AsyncMock(return_value=(True, "opened"))
    state = SimpleNamespace(openPaperTrades=[SimpleNamespace(strategyType=StrategyType.EXPLOSIVE)])
    with patch.object(M, "due_put_higher_low_rearm_candidates", return_value=[cand]), patch.object(
        at, "_open_from_candidate", opener
    ):
        ok = asyncio.run(at._retry_put_higher_low_rearm(state, None, None, {}, "c1", []))
    assert ok is False and opener.await_count == 0


def test_rejected_retry_is_reported_as_skip():
    from app.engines import auto_trader as at

    cand = _Cand("SENSEX", Side.PUT, 84500.0, 190.8,
                 pretrade_meta={M.META_KEY: {"active": True}})
    skipped: list = []
    with patch.object(M, "due_put_higher_low_rearm_candidates", return_value=[cand]), patch.object(
        at, "_open_from_candidate", AsyncMock(return_value=(False, "exec_chart_not_aligned"))
    ), patch.object(at, "_record_funnel_event_safe", AsyncMock()):
        ok = asyncio.run(at._retry_put_higher_low_rearm(
            SimpleNamespace(openPaperTrades=[]), None, None, {}, "c1", skipped,
        ))
    assert ok is False
    assert skipped[0]["higherLowRearmRetry"] is True
    assert skipped[0]["reason"] == "exec_chart_not_aligned"


@pytest.mark.parametrize(
    "flag,patch_name,reason",
    [
        ("dailyCapEliteOnly", "candidate_qualifies_daily_cap_elite_bypass", "daily_trade_cap_elite_only"),
        ("controlledCapEliteOnly", "candidate_qualifies_daily_cap_elite_bypass", "controlled_cap_elite_only"),
        ("dailyLossExpiryTopOnly", "candidate_qualifies_expiry_daily_loss_stop_bypass",
         "daily_loss_stop_expiry_top_only"),
    ],
)
def test_retry_honours_session_elite_only_restrictions(flag, patch_name, reason):
    from app.engines import auto_trader as at

    module = (
        "app.engines.bad_day_routing" if "expiry" in patch_name
        else "app.engines.top_signal_session_lift"
    )
    cand = _Cand("SENSEX", Side.PUT, 84500.0, 190.8,
                 pretrade_meta={M.META_KEY: {"active": True}})
    opener = AsyncMock(return_value=(True, "opened"))
    skipped: list = []
    with patch.object(M, "due_put_higher_low_rearm_candidates", return_value=[cand]), patch.object(
        at, "_open_from_candidate", opener
    ), patch(f"{module}.{patch_name}", return_value=False):
        ok = asyncio.run(at._retry_put_higher_low_rearm(
            SimpleNamespace(openPaperTrades=[]), None, None, {}, "c1", skipped,
            restrictions={flag: True},
        ))
    assert ok is False and opener.await_count == 0
    assert skipped[0]["reason"] == reason


def test_retry_honours_loss_streak_elite_only():
    from app.engines import auto_trader as at

    cand = _Cand("SENSEX", Side.PUT, 84500.0, 190.8,
                 pretrade_meta={M.META_KEY: {"active": True}})
    opener = AsyncMock(return_value=(True, "opened"))
    skipped: list = []
    with patch.object(M, "due_put_higher_low_rearm_candidates", return_value=[cand]), patch.object(
        at, "_open_from_candidate", opener
    ), patch.object(at, "is_loss_streak_elite_bypass_candidate", return_value=False):
        ok = asyncio.run(at._retry_put_higher_low_rearm(
            SimpleNamespace(openPaperTrades=[]), None, None, {}, "c1", skipped,
            restrictions={"lossStreakEliteOnly": True},
        ))
    assert ok is False and opener.await_count == 0
    assert skipped[0]["reason"] == "loss_streak_elite_only"


def test_retry_passes_when_candidate_qualifies_for_restriction():
    from app.engines import auto_trader as at

    cand = _Cand("SENSEX", Side.PUT, 84500.0, 190.8,
                 pretrade_meta={M.META_KEY: {"active": True}})
    opener = AsyncMock(return_value=(True, "opened"))
    with patch.object(M, "due_put_higher_low_rearm_candidates", return_value=[cand]), patch.object(
        at, "_open_from_candidate", opener
    ), patch("app.engines.top_signal_session_lift.candidate_qualifies_daily_cap_elite_bypass",
             return_value=True), patch.object(at, "_record_funnel_event_safe", AsyncMock()):
        ok = asyncio.run(at._retry_put_higher_low_rearm(
            SimpleNamespace(openPaperTrades=[]), None, None, {}, "c1", [],
            restrictions={"dailyCapEliteOnly": True},
        ))
    assert ok is True and opener.await_count == 1
