"""One rule decides the rise after a dip-stop (Dec 26): the older checks step aside (CE + PE)."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from types import SimpleNamespace
from typing import Any, Optional
from zoneinfo import ZoneInfo

import pytest

from app.config import Settings
from app.engines import dip_recovery_waiver as M
from app.models.schemas import Side

IST = ZoneInfo("Asia/Kolkata")
FADE = "exec_mtf_premium_1m_fading"
DAY = "2026-12-11"
OWNED = (
    "local_base_pullback_wait",
    "tier_promotion_pad_chase_blocked_12.0%",
    "explosion_post_peak_chase",
    "explosion_post_peak_chase_session",
    "exec_mtf_premium_5m_fading",
    "lift_confirm",
)
NOT_OWNED = (
    "exec_mtf_premium_1m_fading",
    "exec_premium_fading_at_execution",
    "explosion_macd_bearish_blocks_call",
    "explosion_macd_bullish_blocks_put",
    "index_at_day_low_blocks_call",
    "elite_score_below_78",
    "daily_loss_stop",
    "entry_window_local_low_5%",
)


def _ts(hm: str) -> float:
    return datetime.fromisoformat(f"{DAY}T{hm}:00").replace(tzinfo=IST).timestamp()


@dataclass
class _Cand:
    symbol: str
    side: Side
    strike: float
    premium: float
    mode: str = "explosion"
    tier: str = "ELITE"
    alert: dict = field(default_factory=dict)
    pretrade_meta: Optional[dict] = None
    explosion_event: Any = None
    liveEntryScoreMeta: Optional[dict] = None


@pytest.fixture(autouse=True)
def _clean():
    M.reset_dip_recovery_waiver()
    yield
    M.reset_dip_recovery_waiver()


@pytest.fixture
def clock(monkeypatch):
    """Freeze the waiver's clock so hooks that pass no ``now`` see a session minute."""
    state = {"ts": _ts("10:57")}
    monkeypatch.setattr(M, "_ts", lambda now=None: state["ts"] if now is None else float(now))
    return state


def _both_sides(monkeypatch):
    s = Settings(dip_recovery_waiver_sides_csv="CALL,PUT")
    monkeypatch.setattr(M, "_settings", lambda settings=None: settings or s)
    return s


def _dip(side: Side, *, strike=25750.0, prem=102.6, low=None, now_price=113.0, s=None, at="10:20"):
    s = s or Settings(dip_recovery_waiver_sides_csv="CALL,PUT")
    assert M.note_fade_reject(_Cand("NIFTY", side, strike, prem), FADE, settings=s, now=_ts(at))
    d = M._dips[M._key("NIFTY", strike, side)]
    d["low"] = low if low is not None else prem
    d["lastPremium"] = now_price
    return d


def _owns(side, reason, *, s=None, at="10:57", record=True):
    return M.dip_recovery_owns_rise(
        "NIFTY", side, 25750.0, reason=reason, settings=s or Settings(), now=_ts(at), record=record,
    )


# ── defaults ────────────────────────────────────────────────────────────────


def test_defaults():
    s = Settings()
    assert s.dip_recovery_owns_rise_enabled is True
    reasons = s.dip_recovery_owns_rise_reasons_csv.split(",")
    assert reasons == [
        "local_base_pullback_wait",
        "tier_promotion_pad_chase_blocked",
        "explosion_post_peak_chase",
        "exec_mtf_premium_5m_fading",
        "lift_confirm",
    ]
    # Puts: the older checks decide (re-arm off; dip-recovery mirror available, off).
    assert s.put_higher_low_rearm_enabled is False
    assert s.dip_recovery_waiver_sides_csv == "CALL"


# ── the band decides (CE + PE) ──────────────────────────────────────────────


@pytest.mark.parametrize("reason", OWNED)
def test_call_rising_off_dip_owned(reason):
    _dip(Side.CALL)  # 102.6 → 113.0 = +10.1 % off the post-cancel low
    ok, meta = _owns(Side.CALL, reason)
    assert ok, meta
    assert meta["mode"] == "dip_recovery_owns_rise"
    assert meta["liftPct"] == pytest.approx(10.14, abs=0.01)
    assert M.recent_grant("NIFTY", 25750.0, Side.CALL, now=_ts("10:58"))["waivedReason"] == reason


@pytest.mark.parametrize("reason", OWNED)
def test_put_mirror_owned_when_enabled(reason):
    s = Settings(dip_recovery_waiver_sides_csv="CALL,PUT")
    _dip(Side.PUT, s=s)
    ok, meta = _owns(Side.PUT, reason, s=s)
    assert ok, meta


@pytest.mark.parametrize("reason", OWNED)
def test_put_not_owned_by_default(reason):
    _dip(Side.PUT)
    ok, _ = _owns(Side.PUT, reason)
    assert ok is False


@pytest.mark.parametrize("side", [Side.CALL, Side.PUT])
@pytest.mark.parametrize("reason", NOT_OWNED)
def test_other_checks_still_decide(side, reason):
    s = Settings(dip_recovery_waiver_sides_csv="CALL,PUT")
    _dip(side, s=s)
    ok, _ = _owns(side, reason, s=s)
    assert ok is False


@pytest.mark.parametrize("side", [Side.CALL, Side.PUT])
@pytest.mark.parametrize(
    "now_price, held",
    [(107.0, "still_near_low"), (128.25, "ran_too_far")],
)
def test_outside_the_band_not_owned(side, now_price, held):
    s = Settings(dip_recovery_waiver_sides_csv="CALL,PUT")
    _dip(side, now_price=now_price, s=s)
    ok, meta = _owns(side, "local_base_pullback_wait", s=s)
    assert ok is False and meta["held"] == held


@pytest.mark.parametrize("side", [Side.CALL, Side.PUT])
def test_hours_and_window(side):
    s = Settings(dip_recovery_waiver_sides_csv="CALL,PUT")
    _dip(side, s=s)
    # 40 min after the 10:20 cancel the dip is forgotten.
    assert _owns(side, "local_base_pullback_wait", s=s, at="11:01", record=False) == (False, {})
    _dip(side, s=s, strike=25800.0, at="14:40")
    ok, meta = M.dip_recovery_owns_rise(
        "NIFTY", side, 25800.0, reason="local_base_pullback_wait", settings=s,
        now=_ts("15:06"), record=False,
    )
    assert ok is False and meta["held"] == "outside_window"


@pytest.mark.parametrize("side", [Side.CALL, Side.PUT])
def test_one_a_day_cap_shared_with_the_waiver(side):
    s = Settings(dip_recovery_waiver_sides_csv="CALL,PUT")
    _dip(side, s=s)
    assert _owns(side, "local_base_pullback_wait", s=s)[0]
    M.record_dip_recovery_entry("NIFTY", 25750.0, side, at=_ts("10:58"))
    _dip(side, strike=25800.0, s=s)
    ok, meta = M.dip_recovery_owns_rise(
        "NIFTY", side, 25800.0, reason="local_base_pullback_wait", settings=s, now=_ts("10:59"),
    )
    assert ok is False and meta["held"] == "daily_cap"


def test_switches():
    _dip(Side.CALL)
    assert _owns(Side.CALL, "local_base_pullback_wait", s=Settings(dip_recovery_owns_rise_enabled=False))[0] is False
    assert _owns(Side.CALL, "local_base_pullback_wait", s=Settings(dip_recovery_waiver_enabled=False))[0] is False
    assert _owns(Side.CALL, "local_base_pullback_wait")[0] is True


def test_grant_keeps_every_waived_reason():
    _dip(Side.CALL)
    assert M.dip_recovery_chase_waiver(
        "NIFTY", Side.CALL, 25750.0, reason="elite_fvq_chase_above_ceiling",
        settings=Settings(), now=_ts("10:57"),
    )[0]
    assert _owns(Side.CALL, "local_base_pullback_wait")[0]
    g = M.recent_grant("NIFTY", 25750.0, Side.CALL, now=_ts("10:58"))
    assert g["waivedReasons"] == ["elite_fvq_chase_above_ceiling", "local_base_pullback_wait"]
    summary = M.dip_recovery_waiver_summary(Settings(), now=_ts("10:58"))
    assert summary["waivedToday"] == 1
    assert summary["ownsRise"]["enabled"] is True
    assert summary["ownsRise"]["ownedToday"] == 1


# ── the hooks in the older checks ──────────────────────────────────────────


def _pullback_cand(side: Side, prem=113.0):
    return _Cand(
        "NIFTY", side, 25750.0, prem,
        alert={"ictBaseArmed": True, "ictBasePremium": 100.0},
        liveEntryScoreMeta={"drawdownFromHighPct": 0.0},
    )


@pytest.mark.parametrize("side", [Side.CALL, Side.PUT])
def test_near_base_cap_steps_aside_on_the_rise(side, clock, monkeypatch):
    from app.engines.local_base_pullback_entry import local_base_pullback_blocks_entry

    _both_sides(monkeypatch)
    s = Settings()
    blocked, reason, meta = local_base_pullback_blocks_entry(_pullback_cand(side), settings=s)
    assert blocked and reason == "local_base_pullback_wait"  # no dip noted: the cap decides
    _dip(side)
    blocked, reason, meta = local_base_pullback_blocks_entry(_pullback_cand(side), settings=s)
    assert not blocked and meta["localBasePullbackFill"] == "dip_recovery_owns_rise"
    assert meta["dipRecoveryOwnsRise"]["liftPct"] == pytest.approx(10.14, abs=0.01)


def test_near_base_cap_put_kept_by_default(clock):
    from app.engines.local_base_pullback_entry import local_base_pullback_blocks_entry

    _dip(Side.PUT)
    blocked, reason, _ = local_base_pullback_blocks_entry(_pullback_cand(Side.PUT), settings=Settings())
    assert blocked and reason == "local_base_pullback_wait"


def _event(side: Side, prem=113.0, tier="ELITE"):
    return SimpleNamespace(symbol="NIFTY", side=side, strike=25750.0, premium=prem, tier=tier)


@pytest.mark.parametrize("side", [Side.CALL, Side.PUT])
def test_pad_cap_steps_aside_on_the_rise(side, clock, monkeypatch):
    from app.engines import explosion_entry_guards as G

    _both_sides(monkeypatch)
    monkeypatch.setattr(G, "effective_local_base_move_pct", lambda *_a, **_k: 12.0)
    blocked, reason = G.tier_promotion_pad_chase_blocked(_event(side))
    assert blocked and reason.startswith("tier_promotion_pad_chase_blocked_12.0")
    _dip(side)
    assert G.tier_promotion_pad_chase_blocked(_event(side)) == (False, "")


@pytest.mark.parametrize("side", [Side.CALL, Side.PUT])
def test_post_peak_steps_aside_on_the_rise(side, clock, monkeypatch):
    from app.engines import explosion_detector as D
    from app.engines import explosion_entry_guards as G

    _both_sides(monkeypatch)
    monkeypatch.setattr(D, "recent_premium_run", lambda *_a, **_k: {"high": 114.0, "current": 113.0, "run": 0.40})
    blocked, reason = G.post_peak_chase_blocked(_event(side), settings=Settings())
    assert blocked and reason == "explosion_post_peak_chase"
    _dip(side)
    assert G.post_peak_chase_blocked(_event(side), settings=Settings()) == (False, "")


@pytest.mark.parametrize("side", [Side.CALL, Side.PUT])
def test_session_post_peak_steps_aside_on_the_rise(side, clock, monkeypatch):
    from app.engines import explosion_detector as D
    from app.engines import explosion_entry_guards as G

    _both_sides(monkeypatch)
    monkeypatch.setattr(D, "recent_premium_run", lambda *_a, **_k: {"high": 200.0, "current": 113.0, "run": 0.05})
    monkeypatch.setattr(D, "get_session_peak_premium", lambda *_a, **_k: 115.0)
    monkeypatch.setattr(D, "get_session_low_premium", lambda *_a, **_k: 60.0)
    blocked, reason = G.post_peak_chase_blocked(_event(side), settings=Settings())
    assert blocked and reason == "explosion_post_peak_chase_session"
    _dip(side)
    assert G.post_peak_chase_blocked(_event(side), settings=Settings()) == (False, "")


@pytest.mark.parametrize("side", [Side.CALL, Side.PUT])
def test_lagging_5m_fade_rechecked_without_5m(side, clock, monkeypatch):
    from app.engines import execution_chart_monitor as X

    _both_sides(monkeypatch)
    seen: list[set] = []

    def _fake_validate(_side, _chart, **kw):
        seen.append(set((kw.get("premium_mtf_reads") or {}).keys()))
        return True, "ok", {"rechecked": True}

    monkeypatch.setattr(X, "validate_execution_charts", _fake_validate)
    kw = {"premium_mtf_reads": {"1m": object(), "5m": object()}, "premium_chart": SimpleNamespace(lastPremium=113.0)}
    meta: dict = {}
    # No dip noted: the 5-min fade decides.
    assert X.recheck_without_lagging_5m_fade(
        "NIFTY", side, 25750.0, None, kw,
        passed=False, reason="exec_mtf_premium_5m_fading", mtf_meta={}, meta=meta,
    ) == (False, "exec_mtf_premium_5m_fading", {})
    _dip(side)
    # A 1-min fade is a live pullback — never re-checked.
    assert X.recheck_without_lagging_5m_fade(
        "NIFTY", side, 25750.0, None, kw,
        passed=False, reason="exec_mtf_premium_1m_fading", mtf_meta={}, meta=meta,
    )[0] is False
    assert seen == []
    passed, reason, mtf = X.recheck_without_lagging_5m_fade(
        "NIFTY", side, 25750.0, None, kw,
        passed=False, reason="exec_mtf_premium_5m_fading", mtf_meta={}, meta=meta,
    )
    assert passed and reason == "ok" and mtf == {"rechecked": True}
    assert seen == [{"1m"}]
    assert meta["dipRecoveryOwnsRise"]["recheck"] == "passed"


def test_lagging_5m_fade_put_kept_by_default(clock, monkeypatch):
    from app.engines import execution_chart_monitor as X

    monkeypatch.setattr(X, "validate_execution_charts", lambda *_a, **_k: pytest.fail("no re-check"))
    _dip(Side.PUT)
    kw = {"premium_mtf_reads": {"1m": object(), "5m": object()}, "premium_chart": None}
    assert X.recheck_without_lagging_5m_fade(
        "NIFTY", Side.PUT, 25750.0, None, kw,
        passed=False, reason="exec_mtf_premium_5m_fading", mtf_meta={}, meta={},
    )[0] is False


@pytest.mark.parametrize("side", [Side.CALL, Side.PUT])
def test_lift_confirm_owned_and_cleared(side, clock, monkeypatch):
    from app.engines import lift_confirm_entry as L

    _both_sides(monkeypatch)
    c = _Cand("NIFTY", side, 25750.0, 113.0)
    L._pending[L._key(c)] = {"key": L._key(c), "armedPremium": 113.0}
    _dip(side)
    assert M.dip_recovery_owns_rise_for(c, "lift_confirm")[0] is True
    L.clear_lift_confirm_key(c)
    assert L._key(c) not in L._pending


@pytest.mark.parametrize("side", ["CALL", "PUT"])
def test_dip_rule_never_owns_falling_weak_index_block(side):
    """Dec 29: the dip rule may step over the lift *wait* only. The falling-premium weak-index
    block (Nov 25-26 losers: premium 10 %+ under its 5-min high, index < 0.5 % with the trade)
    keeps its say for CE and PE alike."""
    from app.engines.lift_confirm_entry import LIFT_WAIT_REASONS, dip_recovery_may_own_lift_block

    assert dip_recovery_may_own_lift_block(True, "falling_premium_weak_index") is False
    assert "falling_premium_weak_index" not in LIFT_WAIT_REASONS
    assert dip_recovery_may_own_lift_block(True, "lift_confirm_armed") is True
    assert dip_recovery_may_own_lift_block(True, "lift_confirm_waiting") is True
    assert dip_recovery_may_own_lift_block(False, "lift_confirm_ok") is False
    assert dip_recovery_may_own_lift_block(False, "lift_confirm_not_falling") is False


def test_auto_trader_asks_before_letting_the_dip_rule_own_lift_confirm():
    """The order path must route through the helper, not own every lift-confirm block."""
    import inspect

    from app.engines import auto_trader

    src = inspect.getsource(auto_trader)
    i = src.index("dip_recovery_owns_rise_for(candidate, \"lift_confirm\")")
    assert "dip_recovery_may_own_lift_block(lc_blocked, lc_reason)" in src[max(0, i - 900):i]
