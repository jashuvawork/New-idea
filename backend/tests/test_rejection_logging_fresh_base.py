"""Dec 1: rejection logging, chase fresh-base option, #813 candle-order restore."""

import asyncio
import json
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from app.config import Settings
from app.engines.chase_fresh_base import fresh_base_chase_waiver
from app.engines.rejection_context import (
    compact_gate_meta,
    exec_reject_exemption_fields,
    reject_context_fields,
)
from app.models.schemas import MarketPhase, SpotChart, SymbolSnapshot
from app.services.rejection_followup import build_rejection_followups

IST = ZoneInfo("Asia/Kolkata")
T0 = datetime(2026, 12, 1, 14, 0, tzinfo=IST)
FIXTURE = Path(__file__).parent / "fixtures" / "dec01_nifty_25900_ce_alert.json"


def _snap(direction="BULLISH", m5=0.2, when=T0):
    return SymbolSnapshot(
        symbol="NIFTY", timestamp=when, marketPhase=MarketPhase.LIVE_MARKET,
        dataAvailable=True, spot=25900.0,
        spotChart=SpotChart(direction=direction, momentum5Pct=m5),
    )


def _evidence(**kw):
    ev = {
        "side": "CALL", "tier": "ELITE", "premium": 30.0, "ictBasePremium": 25.0,
        "ictBaseArmedAt": (T0 - timedelta(minutes=10)).isoformat(),
        "dailyMovePct": 300.0, "velocity3s": 1.0, "velocity9s": 2.0,
    }
    ev.update(kw)
    return ev


def _on(**kw):
    kw.setdefault("chase_fresh_base_sides_csv", "CALL,PUT")
    return Settings(chase_fresh_base_enabled=True, **kw)


# --- fresh-base definition ----------------------------------------------------------

def test_fresh_base_off_switch():
    ok, meta = fresh_base_chase_waiver(_evidence(), side="CALL", snap=_snap(), now=T0,
                                       settings=Settings(chase_fresh_base_enabled=False))
    assert ok is False and meta["freshBaseReason"] == "disabled"


def test_fresh_base_default_on_for_call_off_for_put():
    s = Settings()
    assert s.chase_fresh_base_enabled is True and s.chase_fresh_base_sides_csv == "CALL"
    ok, _ = fresh_base_chase_waiver(_evidence(), side="CALL", snap=_snap(), now=T0, settings=s)
    assert ok is True
    ok, meta = fresh_base_chase_waiver(_evidence(side="PUT"), side="PUT",
                                       snap=_snap("BEARISH", -0.3), now=T0, settings=s)
    assert (ok, meta["freshBaseReason"]) == (False, "side_off")


def test_fresh_base_waives_strong_rally_from_fresh_low():
    ok, meta = fresh_base_chase_waiver(_evidence(), side="CALL", snap=_snap(), now=T0,
                                       settings=_on())
    assert ok is True
    assert meta["freshBasePadPct"] == 20.0
    assert meta["freshBaseAgeMinutes"] == 10.0


def test_fresh_base_rejects_stale_base():
    ev = _evidence(ictBaseArmedAt=(T0 - timedelta(minutes=45)).isoformat())
    ok, meta = fresh_base_chase_waiver(ev, side="CALL", snap=_snap(), now=T0, settings=_on())
    assert ok is False and meta["freshBaseReason"] == "base_stale"


def test_fresh_base_rejects_small_lift_and_extended_pad():
    ok, meta = fresh_base_chase_waiver(_evidence(premium=26.0), side="CALL", snap=_snap(),
                                       now=T0, settings=_on())
    assert (ok, meta["freshBaseReason"]) == (False, "lift_too_small")
    ok, meta = fresh_base_chase_waiver(_evidence(premium=40.0), side="CALL", snap=_snap(),
                                       now=T0, settings=_on())
    assert (ok, meta["freshBaseReason"]) == (False, "pad_above_max")


def test_fresh_base_requires_base_fresher_than_session_base():
    ok, meta = fresh_base_chase_waiver(_evidence(dailyMovePct=25.0), side="CALL",
                                       snap=_snap(), now=T0, settings=_on())
    assert (ok, meta["freshBaseReason"]) == (False, "not_fresher_than_session_base")


def test_fresh_base_requires_live_lift_and_index_agreement():
    ok, meta = fresh_base_chase_waiver(_evidence(velocity3s=-0.5), side="CALL",
                                       snap=_snap(), now=T0, settings=_on())
    assert meta["freshBaseReason"] == "lift_not_live"
    ok, meta = fresh_base_chase_waiver(_evidence(), side="CALL",
                                       snap=_snap("BEARISH", -0.3), now=T0, settings=_on())
    assert (ok, meta["freshBaseReason"]) == (False, "index_disagrees")
    ok, _ = fresh_base_chase_waiver(_evidence(side="PUT"), side="PUT",
                                    snap=_snap("BEARISH", -0.3), now=T0, settings=_on())
    assert ok is True


def test_fresh_base_ignores_tier_watch():
    ok, meta = fresh_base_chase_waiver(_evidence(tier="WATCH"), side="CALL", snap=_snap(),
                                       now=T0, settings=_on())
    assert (ok, meta["freshBaseReason"]) == (False, "tier")


# --- elite chase gate integration (Dec 1 13:52 NIFTY 25900 CE alert) ---------------

def _elite(flag: bool, direction: str, monkeypatch):
    import app.engines.chase_fresh_base as cfb
    from app.engines.elite_score_engine import elite_entry_allowed

    ev = json.loads(FIXTURE.read_text())
    when = datetime(2026, 12, 1, 13, 52, 13, tzinfo=IST)

    class _Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return when

    monkeypatch.setattr(cfb, "datetime", _Clock)
    return elite_entry_allowed(
        ev, {"rankScore": 80, "grade": "A"},
        settings=Settings(chase_fresh_base_enabled=flag), side="CALL",
        snapshots={"NIFTY": _snap(direction, 0.2 if direction == "BULLISH" else -0.37, when)},
    )


def test_elite_explosive_chase_block_unchanged_when_flag_off(monkeypatch):
    ok, reason, _ = _elite(False, "BULLISH", monkeypatch)
    assert ok is False and reason.startswith("elite_explosive_chase_local_")


def test_elite_fresh_base_waives_chase_gates_only_when_index_agrees(monkeypatch):
    ok, reason, ass = _elite(True, "BEARISH", monkeypatch)
    assert reason.startswith("elite_explosive_chase_local_")
    assert ass["freshBaseChase"]["freshBaseReason"] == "index_disagrees"
    ok, reason, ass = _elite(True, "BULLISH", monkeypatch)
    assert not reason.startswith("elite_explosive_chase_local_")
    assert "chase" not in reason
    assert ass["freshBaseChase"]["freshBaseChase"] is True


# --- rejection context ------------------------------------------------------------

def test_exec_reject_exemption_fields_lists_active_and_inactive():
    out = exec_reject_exemption_fields({
        "firstLiftBypass": True, "padLaneChartBypass": False,
        "counterDayFadeWaiverSuppress": True, "premiumChart": {"lastPremium": 12.5},
        "passed": False,
    })
    assert out["exemptionsActive"] == ["counterDayFadeWaiverSuppress", "firstLiftBypass"]
    assert out["exemptionsInactive"] == ["padLaneChartBypass"]
    assert out["execLastPremium"] == 12.5


def test_reject_context_and_compact_gate_meta():
    ctx = reject_context_fields({"premium": 30, "localBaseMovePct": 9.1, "noise": [1]})
    assert ctx == {"rejectContext": {"premium": 30, "localBaseMovePct": 9.1}}
    meta = compact_gate_meta({"a": 1, "b": "x", "c": {"deep": 1}, "d": True})
    assert meta == {"a": 1, "b": "x", "d": True}


def test_selector_reject_extra_has_fresh_base_probe_for_chase_reasons():
    from app.engines.trade_selector import _selector_reject_extra

    cand = SimpleNamespace(side=SimpleNamespace(value="CALL"), alert=_evidence())
    extra = _selector_reject_extra(cand, "elite_explosive_chase_local_20pct")
    assert extra["rejectContext"]["premium"] == 30.0
    probe = extra["freshBaseProbe"]
    from app.config import get_settings

    assert probe["freshBaseFlagOn"] is bool(get_settings().chase_fresh_base_enabled)
    assert "freshBasePadPct" in probe
    assert "freshBaseProbe" not in _selector_reject_extra(cand, "elite_score_below_84")


# --- +15/+30 follow-ups (post-hoc, no broker calls) ---------------------------------

def _tape(key, start, prices, step_s=30):
    return [
        {"ts": (start + timedelta(seconds=i * step_s)).isoformat(),
         "contracts": [{"key": key, "premium": p}]}
        for i, p in enumerate(prices)
    ]


def test_build_rejection_followups_horizons_hindsight_and_dedupe():
    key = "NIFTY:CALL:25900"
    prices = [40.0] * 10 + [45.0 + i for i in range(60)] + [80.0] * 10
    tape = _tape(key, T0, prices)
    t_rej = T0 + timedelta(minutes=2)
    rows = [
        {"ts": t_rej.isoformat(), "key": key, "event": "ORDER_REJECTED", "stage": "preorder",
         "reason": "exec_premium_fading_at_execution"},
        {"ts": (t_rej + timedelta(seconds=30)).isoformat(), "key": key,
         "event": "ORDER_REJECTED", "stage": "preorder",
         "reason": "exec_premium_fading_at_execution"},
        {"ts": t_rej.isoformat(), "key": key, "event": "GATED", "stage": "SELECTOR_GATE",
         "reason": "elite_explosive_chase_local_20pct"},
        {"ts": t_rej.isoformat(), "key": key, "event": "DETECTED"},
        {"ts": t_rej.isoformat(), "key": "SENSEX:PUT:80000", "event": "ORDER_REJECTED",
         "stage": "preorder", "reason": "x"},
    ]
    out = build_rejection_followups(rows, tape)
    assert len(out) == 3
    first = out[0]
    assert first["premiumAtReject"] == 40.0
    assert first["premium15m"] == 69.0
    assert first["premium30m"] == 99.0
    assert first["maxMove30mPct"] == 147.5
    assert first["hindsight"] == "blocked_runner"
    assert first["tapeMom3mPct"] == 0.0  # flat 40.0 before the rally
    assert out[2]["followupStatus"] == "no_tape"


# --- #813 candle order restore -----------------------------------------------------

def _client(flag: bool):
    from app.services.upstox import UpstoxClient

    c = UpstoxClient()
    c.settings = Settings(upstox_candles_chronological_enabled=flag)
    hist = [["2026-11-30T09:16:00+05:30", 1, 1, 1, 11, 0],
            ["2026-11-30T09:15:00+05:30", 1, 1, 1, 10, 0]]
    today = [["2026-12-01T09:16:00+05:30", 1, 1, 1, 21, 0],
             ["2026-12-01T09:15:00+05:30", 1, 1, 1, 20, 0]]
    calls = {"v2": 0, "v3": 0}

    async def _get(path, params=None):
        calls["v2"] += 1
        return {"candles": list(hist)}

    async def _get_v3(path, params=None):
        calls["v3"] += 1
        return {"candles": list(today)}

    c._get = _get
    c._get_v3 = _get_v3
    return c, calls


def test_historical_candles_legacy_when_flag_off():
    c, calls = _client(False)
    out = asyncio.run(c.get_historical_candles("NSE_FO|X1", count=30, force_refresh=True))
    assert [r[4] for r in out] == [11, 10]  # newest-first, yesterday only (legacy)
    assert calls == {"v2": 1, "v3": 0}


def test_historical_candles_chronological_with_today_when_flag_on():
    import app.services.upstox as up

    up._response_cache.clear()
    c, calls = _client(True)
    out = asyncio.run(c.get_historical_candles("NSE_FO|X2", count=30, force_refresh=True))
    assert [r[4] for r in out] == [10, 11, 20, 21]
    # second forced read reuses the short intraday-merge cache (rate-limit safe)
    asyncio.run(c.get_historical_candles("NSE_FO|X2", count=3, force_refresh=True))
    assert calls["v3"] == 1
