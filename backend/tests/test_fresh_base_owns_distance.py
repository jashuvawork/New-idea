"""One rule decides the distance (Dec 26): when the fresh-base rule accepts a rise
(8–25 % off a base set in the last 30 min, index agreeing), the distance checks whose own
caps sit below its 8 % floor step aside for that contract (CE, with the PE mirror)."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any, Optional
from zoneinfo import ZoneInfo

import pytest

from app.config import Settings
from app.engines import chase_fresh_base as F
from app.models.schemas import MarketPhase, Side, SpotChart, SymbolSnapshot

IST = ZoneInfo("Asia/Kolkata")
T0 = datetime(2026, 12, 23, 11, 5, tzinfo=IST)
OWNED = ("local_base_pullback_wait", "tier_promotion_pad_chase_blocked_12.0%")
NOT_OWNED = (
    "explosion_post_peak_chase",
    "exec_mtf_premium_5m_fading",
    "lift_confirm",
    "exec_premium_fading_at_execution",
    "index_at_day_low_blocks_call",
    "entry_window_local_low_5%",
)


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
    F._reset_for_tests()
    yield
    F._reset_for_tests()


def _snap(side: Side):
    up = side == Side.CALL
    return SymbolSnapshot(
        symbol="NIFTY", timestamp=T0, marketPhase=MarketPhase.LIVE_MARKET, dataAvailable=True,
        spot=25900.0,
        spotChart=SpotChart(direction="BULLISH" if up else "BEARISH", momentum5Pct=0.2 if up else -0.2),
    )


def _alert(side: Side, **kw):
    a = {
        "side": side.value, "tier": "ELITE", "premium": 113.0, "ictBasePremium": 100.0,
        "ictBaseArmedAt": (T0 - timedelta(minutes=12)).isoformat(),
        "dailyMovePct": 60.0, "velocity3s": 1.0, "velocity9s": 2.0,
    }
    a.update(kw)
    return a


def _both(**kw):
    return Settings(chase_fresh_base_sides_csv="CALL,PUT", **kw)


def _pass(side: Side, s=None, **kw):
    """Run the rule the way the selector does (alert + live index read) at T0."""
    ok, meta = F.fresh_base_chase_waiver(
        {**_alert(side, **kw), "symbol": "NIFTY", "strike": 25750.0},
        side=side.value, snap=_snap(side), now=T0, settings=s or Settings(),
    )
    return ok, meta


def _owns(side: Side, reason: str, s=None, now=None):
    return F.fresh_base_owns_rise("NIFTY", side, 25750.0, reason=reason, settings=s or Settings(), now=now)


# ── defaults and the measured limits ────────────────────────────────────────


def test_defaults_call_on_put_off_and_limits():
    s = Settings()
    assert s.chase_fresh_base_enabled is True
    assert F.fresh_base_sides(s) == {"CALL"}
    # The rule's own band: too early below 8 %, too far above 25 % — floor below cap.
    assert s.chase_fresh_base_min_lift_pct == 8.0 < s.chase_fresh_base_max_pad_pct == 25.0
    assert s.chase_fresh_base_max_age_minutes == 30.0
    # The checks it owns are exactly the ones whose caps sit below its 8 % floor.
    assert s.local_base_pullback_max_chase_pct < s.chase_fresh_base_min_lift_pct
    assert s.tier_promotion_pad_chase_min_base_rel_pct <= s.chase_fresh_base_min_lift_pct
    assert s.chase_fresh_base_owns_rise_reasons_csv.split(",") == [
        "local_base_pullback_wait", "tier_promotion_pad_chase_blocked",
    ]
    assert s.chase_fresh_base_owner_ttl_seconds == 90.0


@pytest.mark.parametrize("reason", OWNED)
def test_call_pass_owns_the_distance_checks(reason):
    assert _pass(Side.CALL)[0] is True
    ok, meta = _owns(Side.CALL, reason)
    assert ok is True
    assert meta["mode"] == "fresh_base_owns_rise" and meta["freshBasePadPct"] == 13.0
    assert meta["ownedReason"] == reason


@pytest.mark.parametrize("reason", OWNED)
def test_put_mirror_owns_when_enabled(reason):
    s = _both()
    assert _pass(Side.PUT, s)[0] is True
    assert _owns(Side.PUT, reason, s)[0] is True


@pytest.mark.parametrize("reason", OWNED)
def test_put_not_noted_or_owned_by_default(reason):
    ok, meta = _pass(Side.PUT)
    assert (ok, meta["freshBaseReason"]) == (False, "side_off")
    assert _owns(Side.PUT, reason) == (False, {})
    # Even a PUT note from a both-sides run is not owned while PUT is off.
    _pass(Side.PUT, _both())
    assert _owns(Side.PUT, reason) == (False, {})


@pytest.mark.parametrize("side", [Side.CALL, Side.PUT])
@pytest.mark.parametrize("reason", NOT_OWNED)
def test_other_checks_still_decide(side, reason):
    s = _both()
    assert _pass(side, s)[0] is True
    assert _owns(side, reason, s) == (False, {})


@pytest.mark.parametrize("side", [Side.CALL, Side.PUT])
@pytest.mark.parametrize(
    "kw, why",
    [
        ({"premium": 104.0}, "lift_too_small"),          # 4 % off the base: too early
        ({"premium": 130.0}, "pad_above_max"),           # 30 % off the base: too far
        ({"ictBaseArmedAt": (T0 - timedelta(minutes=45)).isoformat()}, "base_stale"),
        ({"velocity3s": -0.5}, "lift_not_live"),
        ({"dailyMovePct": 15.0}, "not_fresher_than_session_base"),
    ],
)
def test_outside_the_rule_nothing_is_owned(side, kw, why):
    s = _both()
    ok, meta = _pass(side, s, **kw)
    assert (ok, meta["freshBaseReason"]) == (False, why)
    assert _owns(side, "local_base_pullback_wait", s) == (False, {})


@pytest.mark.parametrize("side", [Side.CALL, Side.PUT])
def test_index_against_the_side_is_not_owned(side):
    s = _both()
    other = Side.PUT if side == Side.CALL else Side.CALL
    ok, meta = F.fresh_base_chase_waiver(
        {**_alert(side), "symbol": "NIFTY", "strike": 25750.0},
        side=side.value, snap=_snap(other), now=T0, settings=s,
    )
    assert (ok, meta["freshBaseReason"]) == (False, "index_disagrees")
    assert _owns(side, "local_base_pullback_wait", s) == (False, {})


@pytest.mark.parametrize("side", [Side.CALL, Side.PUT])
def test_a_later_fail_clears_the_note(side):
    s = _both()
    assert _pass(side, s)[0] is True
    assert _owns(side, "local_base_pullback_wait", s)[0] is True
    _pass(side, s, velocity3s=-1.0)  # the lift stalled on the next read
    assert _owns(side, "local_base_pullback_wait", s) == (False, {})


@pytest.mark.parametrize("side", [Side.CALL, Side.PUT])
def test_note_expires_after_the_ttl(side):
    s = _both()
    assert _pass(side, s)[0] is True
    ts = F._grants[F._key("NIFTY", 25750.0, side)]["ts"]
    assert _owns(side, "local_base_pullback_wait", s, now=ts + 89)[0] is True
    assert _owns(side, "local_base_pullback_wait", s, now=ts + 91) == (False, {})


def test_switches():
    assert _pass(Side.CALL)[0] is True
    assert _owns(Side.CALL, "local_base_pullback_wait", Settings(chase_fresh_base_owns_rise_enabled=False)) == (False, {})
    assert _owns(Side.CALL, "local_base_pullback_wait", Settings(chase_fresh_base_enabled=False)) == (False, {})
    assert _owns(Side.CALL, "local_base_pullback_wait")[0] is True


def test_probe_without_record_writes_no_note():
    ok, _ = F.fresh_base_chase_waiver(
        {**_alert(Side.CALL), "symbol": "NIFTY", "strike": 25750.0},
        side="CALL", snap=_snap(Side.CALL), now=T0, settings=Settings(), record=False,
    )
    assert ok is True and F._grants == {}


def test_selector_note_helper(monkeypatch):
    class _Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return T0

    monkeypatch.setattr(F, "datetime", _Clock)
    assert F.note_fresh_base_rise(_alert(Side.CALL), symbol="NIFTY", side=Side.CALL,
                                  strike=25750.0, snap=_snap(Side.CALL)) is True
    assert _owns(Side.CALL, "tier_promotion_pad_chase_blocked_9.0%")[0] is True
    # PUT is off by default: nothing noted.
    assert F.note_fresh_base_rise(_alert(Side.PUT), symbol="NIFTY", side=Side.PUT,
                                  strike=25750.0, snap=_snap(Side.PUT)) is False
    assert _owns(Side.PUT, "tier_promotion_pad_chase_blocked_9.0%") == (False, {})
    # Bad input never raises.
    assert F.note_fresh_base_rise(None, symbol=None, side=None, strike=None) is False


def test_summary_shape():
    _pass(Side.CALL)
    _owns(Side.CALL, "local_base_pullback_wait")
    out = F.fresh_base_summary(Settings())
    assert out["enabled"] is True and out["sides"] == ["CALL"]
    assert out["liftPct"] == [8.0, 25.0] and out["maxAgeMinutes"] == 30.0
    assert out["ownsRise"]["liveNotes"] == 1 and out["ownsRise"]["ownedSinceStart"] == 1


# ── the hooks in the older checks ──────────────────────────────────────────


def _both_sides(monkeypatch):
    s = _both()
    monkeypatch.setattr(F, "_settings", lambda settings=None: settings or s)
    return s


def _pullback_cand(side: Side, prem=113.0):
    return _Cand(
        "NIFTY", side, 25750.0, prem,
        alert={"ictBaseArmed": True, "ictBasePremium": 100.0},
        liveEntryScoreMeta={"drawdownFromHighPct": 0.0},
    )


@pytest.mark.parametrize("side", [Side.CALL, Side.PUT])
def test_near_base_wait_steps_aside_for_a_fresh_base_rise(side, monkeypatch):
    from app.engines.local_base_pullback_entry import local_base_pullback_blocks_entry

    s = _both_sides(monkeypatch)
    blocked, reason, _ = local_base_pullback_blocks_entry(_pullback_cand(side), settings=Settings())
    assert blocked and reason == "local_base_pullback_wait"  # nothing noted: the wait decides
    assert _pass(side, s)[0] is True
    blocked, reason, meta = local_base_pullback_blocks_entry(_pullback_cand(side), settings=Settings())
    assert not blocked and meta["localBasePullbackFill"] == "fresh_base_owns_rise"
    assert meta["freshBaseOwnsRise"]["freshBasePadPct"] == 13.0


def test_near_base_wait_kept_for_put_by_default():
    from app.engines.local_base_pullback_entry import local_base_pullback_blocks_entry

    _pass(Side.PUT, _both())  # noted while both sides on; default settings own CALL only
    blocked, reason, _ = local_base_pullback_blocks_entry(_pullback_cand(Side.PUT), settings=Settings())
    assert blocked and reason == "local_base_pullback_wait"


def _event(side: Side, prem=113.0, tier="ELITE"):
    return SimpleNamespace(symbol="NIFTY", side=side, strike=25750.0, premium=prem, tier=tier)


@pytest.mark.parametrize("side", [Side.CALL, Side.PUT])
def test_promoted_pad_cap_steps_aside_for_a_fresh_base_rise(side, monkeypatch):
    from app.engines import explosion_entry_guards as G

    s = _both_sides(monkeypatch)
    monkeypatch.setattr(G, "effective_local_base_move_pct", lambda *_a, **_k: 12.0)
    blocked, reason = G.tier_promotion_pad_chase_blocked(_event(side))
    assert blocked and reason.startswith("tier_promotion_pad_chase_blocked_12.0")
    assert _pass(side, s)[0] is True
    assert G.tier_promotion_pad_chase_blocked(_event(side)) == (False, "")


@pytest.mark.parametrize("side", [Side.CALL, Side.PUT])
def test_post_peak_is_not_owned_by_the_fresh_base_rule(side, monkeypatch):
    from app.engines import explosion_entry_guards as G

    s = _both_sides(monkeypatch)
    assert _pass(side, s)[0] is True
    assert G._dip_recovery_owns(_event(side), "explosion_post_peak_chase") is False
    assert G._dip_recovery_owns(_event(side), "tier_promotion_pad_chase_blocked_9.0%") is True


# ── inside the elite gate: the perfect-score and window caps read the fresh base ──


def _elite_gate(monkeypatch, *, fresh_pad, perfect, local=None):
    import json
    from pathlib import Path

    import app.engines.best_trade_policy as B
    import app.engines.elite_score_engine as E

    ev = json.loads((Path(__file__).parent / "fixtures" / "dec01_nifty_25900_ce_alert.json").read_text())
    if local is not None:
        ev["localBaseMovePct"] = local
    when = datetime(2026, 12, 1, 13, 52, 13, tzinfo=IST)

    class _Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return when

    monkeypatch.setattr(F, "datetime", _Clock)
    if fresh_pad is None:
        monkeypatch.setattr(F, "fresh_base_chase_waiver", lambda *a, **k: (False, {"freshBaseChase": False}))
    else:
        monkeypatch.setattr(
            F, "fresh_base_chase_waiver",
            lambda *a, **k: (True, {"freshBaseChase": True, "freshBasePadPct": fresh_pad}),
        )
    monkeypatch.setattr(B, "elite_base_setup_allowed", lambda *a, **k: True)
    # Earlier, unrelated chop check: out of the way so the distance checks are reached.
    monkeypatch.setattr(E, "elite_call_chop_shallow_blocked", lambda *a, **k: (False, ""))
    if perfect:
        monkeypatch.setattr(E, "elite_perfect_score_blocked", lambda *a, **k: (True, "elite_perfect_score_chase_blocked"))
    snap = SymbolSnapshot(
        symbol="NIFTY", timestamp=when, marketPhase=MarketPhase.LIVE_MARKET, dataAvailable=True,
        spot=25900.0, spotChart=SpotChart(direction="BULLISH", momentum5Pct=0.2),
    )
    return E.elite_entry_allowed(
        ev, {"rankScore": 80, "grade": "A"}, settings=Settings(), side="CALL", snapshots={"NIFTY": snap},
    )


def test_elite_perfect_score_cap_steps_aside_only_for_a_fresh_base_pass(monkeypatch):
    ok, reason, ass = _elite_gate(monkeypatch, fresh_pad=12.0, perfect=True)
    assert reason != "elite_perfect_score_chase_blocked"
    assert ass.get("freshBaseOwnsRise") == "elite_perfect_score_chase_blocked"
    ok, reason, _ = _elite_gate(monkeypatch, fresh_pad=None, perfect=True)
    assert ok is False and reason == "elite_perfect_score_chase_blocked"


def test_elite_window_cap_does_not_veto_inside_the_fresh_band(monkeypatch):
    # Fresh pad 22 %: inside the rule's 8–25 % band but above the 20 % window cap.
    ok, reason, ass = _elite_gate(monkeypatch, fresh_pad=22.0, perfect=False, local=60.0)
    assert ok is True and ass["freshBaseOwnsRise"] == "elite_chase_past_local_base_window"
    ok, reason, _ = _elite_gate(monkeypatch, fresh_pad=None, perfect=False, local=60.0)
    assert ok is False and "chase_past_local_base_window" in reason
