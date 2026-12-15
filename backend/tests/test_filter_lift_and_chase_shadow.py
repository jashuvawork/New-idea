"""Shadow logs for the index-turn filter lifts + the chase shadow (CE + PE paired).

Shadow only: nothing here can place an order. These tests pin that
* the shared tape book follows several picks with the normal stop / trail / 15:15 exits;
* a quiet shadow run writes no funnel rows and grants no live chase waivers;
* chase gates are skipped only inside a shadow run that asked for them;
* filter-lift rows are written only when the V-recovery lift changed the outcome
  (or would have, with that filter's switch off);
* the chase shadow arms on a live chase block and records follow / exec-rejected rows.
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

import pytest

from app.engines import chase_shadow as cs
from app.engines import index_tick_helpers as ith
from app.engines import index_turn_lift_shadow as lift
from app.engines.shadow_context import chase_bypass, quiet, shadow_run
from app.engines.shadow_tape_book import ShadowTapeBook, summarize_rows
from tests.mock_defaults import settings_mock

IST = ZoneInfo("Asia/Kolkata")
# Today, not a fixed date: hooks without ``now`` stamp picks with the wall clock, and the tape
# book drops picks from another day.
T0 = datetime.now(IST).replace(hour=12, minute=30, second=0, microsecond=0)
DAY = T0.strftime("%Y-%m-%d")
SIDES = ["CALL", "PUT"]
KEY = {"CALL": "NIFTY:CALL:25950", "PUT": "NIFTY:PUT:25950"}
KEY2 = {"CALL": "NIFTY:CALL:25900", "PUT": "NIFTY:PUT:25900"}


def _pick(side, key=None, *, premium=120.0, budget=18000.0, lot_units=65, **extra):
    k = key or KEY[side]
    return {"key": k, "side": side, "strike": float(k.split(":")[-1]), "premium": premium,
            "lotUnits": lot_units, "budgetInr": budget, **extra}


@pytest.fixture(autouse=True)
def _reset():
    lift.reset_for_tests()
    cs.reset_for_tests()
    yield
    lift.reset_for_tests()
    cs.reset_for_tests()


def _cap():
    return (
        patch("app.engines.capital_allocator.get_capital_snapshot",
              return_value=SimpleNamespace(perTradeCapitalInr=18000.0)),
        patch("app.engines.capital_allocator.lot_multiplier", return_value=65),
    )


# ---------------------------------------------------------------- shared tape book


@pytest.mark.parametrize("side", SIDES)
def test_book_follows_two_picks_with_stop_and_trail(side):
    book = ShadowTapeBook("X", "x")
    assert book.note_pick(T0, _pick(side)) == []
    assert book.note_pick(T0, _pick(side, KEY2[side], premium=100.0)) == []
    assert book.open_count == 2
    t = T0 + timedelta(seconds=5)
    assert book.observe(t, [{"key": KEY[side], "premium": 120.0}, {"key": KEY2[side], "premium": 100.0}]) == []
    # first: +67 % then back through the trail floor (146.7); second: falls through its 18-pt stop
    rows = book.observe(t + timedelta(seconds=30), [{"key": KEY[side], "premium": 200.0},
                                                   {"key": KEY2[side], "premium": 81.0}])
    assert [r["exit"]["reason"] for r in rows] == ["planned_stop"]
    rows = book.observe(t + timedelta(seconds=60), [{"key": KEY[side], "premium": 140.0}])
    assert rows[0]["exit"]["reason"] == "trail" and rows[0]["pnlInr"] > 0
    assert rows[0]["side"] == side and rows[0]["lots"] == 2
    assert book.open_count == 0


@pytest.mark.parametrize("side", SIDES)
def test_book_dedupes_busy_unaffordable_and_flat(side):
    book = ShadowTapeBook("X", "x", max_open=1)
    book.note_pick(T0, _pick(side))
    assert book.note_pick(T0 + timedelta(minutes=1), _pick(side)) == []  # same key in 15 min
    busy = book.note_pick(T0, _pick(side, KEY2[side]))
    assert busy[0]["status"] == "dropped_busy"
    rich = ShadowTapeBook("X", "x").note_pick(T0, _pick(side, premium=400.0))
    assert rich[0]["status"] == "unaffordable"
    book.observe(T0 + timedelta(seconds=5), [{"key": KEY[side], "premium": 120.0}])
    late = T0.replace(hour=15, minute=15, second=5)
    rows = book.observe(late, [{"key": KEY[side], "premium": 121.0}])
    assert rows[0]["exit"]["reason"] == "flat_15_15"


def test_book_no_tape_after_lag():
    book = ShadowTapeBook("X", "x")
    book.note_pick(T0, _pick("CALL"))
    rows = book.observe(T0 + timedelta(seconds=120), [{"key": "OTHER", "premium": 1.0}])
    assert rows[0]["status"] == "no_tape"


def test_summarize_rows_groups():
    rows = [
        {"event": "E", "status": "closed", "side": "CALL", "pnlInr": 500.0, "filter": "lift_turn"},
        {"event": "E", "status": "closed", "side": "PUT", "pnlInr": -200.0, "filter": "chart_live"},
        {"event": "E", "status": "unaffordable", "side": "PUT"},
        {"event": "OTHER", "status": "closed", "pnlInr": 9.0},
    ]
    out = summarize_rows(rows, "E", group_by="filter")
    assert out["picks"] == 3 and out["traded"] == 2 and out["pnlInr"] == 300.0
    assert out["tradedCall"] == 1 and out["tradedPut"] == 1 and out["unaffordable"] == 1
    assert out["byFilter"]["lift_turn"]["pnlInr"] == 500.0


# ---------------------------------------------------------------- shadow context


def test_shadow_context_is_scoped():
    assert quiet() is False and chase_bypass("elite_fvq_chase_above_ceiling", "NIFTY:CALL") is False
    with shadow_run(["elite_fvq_chase_above_ceiling"]) as sink:
        assert quiet() is True
        assert chase_bypass("elite_fvq_chase_above_ceiling", "NIFTY:CALL") is True
        assert chase_bypass("elite_perfect_score_chase_blocked", "NIFTY:PUT") is False
    assert sink == [("NIFTY:CALL", "elite_fvq_chase_above_ceiling")]
    assert quiet() is False and chase_bypass("elite_fvq_chase_above_ceiling") is False


@pytest.mark.parametrize("side", SIDES)
def test_elite_chase_gate_bypass_only_inside_shadow(side):
    from app.engines.elite_score_engine import _chase_gate_shadow_bypass

    ev = {"symbol": "nifty"}
    assert _chase_gate_shadow_bypass("elite_chase_past_local_base_window", ev, side) is False
    with shadow_run(cs.DEFAULT_REASONS) as sink:
        assert _chase_gate_shadow_bypass("elite_chase_past_local_base_window", ev, side) is True
        assert _chase_gate_shadow_bypass("elite_explosive_chase_local", ev, side) is False
    assert sink == [(f"NIFTY:{side}", "elite_chase_past_local_base_window")]


def test_quiet_mutes_funnel_and_chase_waiver_memory(tmp_path):
    from app.engines import call_steady_climb as csc
    from app.services import radar_learning

    s = settings_mock(trade_store_dir=str(tmp_path), radar_learning_enabled=True)
    with patch("app.services.radar_learning.get_settings", return_value=s), patch(
        "app.services.radar_archive.get_settings", return_value=s
    ):
        with shadow_run(()):
            assert radar_learning.record_funnel_gate_block("NIFTY", "CALL", 25950, "x") is False
            assert radar_learning.record_funnel_event({"event": "SELECTED", "key": "k"}) is False
        assert not radar_learning.funnel_path(datetime.now(IST).strftime("%Y-%m-%d")).exists()
    before = dict(csc._grants)
    with shadow_run(()):
        csc.mark_chase_waived("NIFTY", 25950, "CALL", {}, "elite_fvq_chase_above_ceiling")
    assert csc._grants == before


# ---------------------------------------------------------------- filter-lift shadow


@pytest.mark.parametrize("side", SIDES)
def test_lift_rows_only_when_lift_changed_outcome(side, tmp_path):
    cap, lot = _cap()
    with cap, lot:
        assert lift.note_filter_outcome("chart_live", "NIFTY", side, 25950,
                                        lifted=False, would_lift=False) == []
        assert lift._instance().open_count == 0
        lift.note_filter_outcome("chart_live", "NIFTY", side, 25950, lifted=True, would_lift=False,
                                 meta={"vRecoveryFrac": 0.62}, tier="ELITE",
                                 blocked_reason="exec_chart_live_bearish_no_calls")
        lift.note_filter_outcome("counter_trend", "NIFTY", side, 25900, lifted=False, would_lift=True)
        with shadow_run(()):  # chase-shadow exec checks never write lift rows
            lift.note_filter_outcome("lift_turn", "NIFTY", side, 26000, lifted=True, would_lift=False)
    book = lift._instance()
    assert book.open_count == 2
    pend = {p["key"]: p for p in book._pending}
    assert pend[KEY[side]]["filter"] == "chart_live" and pend[KEY[side]]["active"] is True
    assert pend[KEY[side]]["vRecoveryFrac"] == 0.62
    assert pend[KEY2[side]]["filter"] == "counter_trend" and pend[KEY2[side]]["active"] is False


@pytest.mark.parametrize("side", SIDES)
def test_lift_shadow_disabled_writes_nothing(side):
    cap, lot = _cap()
    with cap, lot, patch("app.config.get_settings",
                         return_value=settings_mock(index_turn_lift_shadow_enabled=False)):
        lift.note_filter_outcome("lift_turn", "NIFTY", side, 25950, lifted=True, would_lift=False)
    assert lift._instance().open_count == 0


@pytest.mark.parametrize("side", SIDES)
def test_lift_tape_hook_writes_closed_row(tmp_path, side):
    from app.services import radar_learning

    s = settings_mock(trade_store_dir=str(tmp_path), radar_archive_dir="")
    cap, lot = _cap()
    with patch("app.services.radar_learning.get_settings", return_value=s), patch(
        "app.services.radar_archive.get_settings", return_value=s
    ), cap, lot:
        lift.note_filter_outcome("lift_turn", "NIFTY", side, 25950, lifted=True, would_lift=False)
        for sec, prem in [(5, 120.0), (60, 98.0)]:
            radar_learning._observe_index_turn_lift_and_chase_shadows(
                T0 + timedelta(seconds=sec), DAY, [{"key": KEY[side], "premium": prem}],
            )
        rows = radar_learning.read_index_turn_lift_shadow(DAY)
    assert len(rows) == 1 and rows[0]["side"] == side and rows[0]["filter"] == "lift_turn"
    assert rows[0]["exit"]["reason"] == "planned_stop" and rows[0]["event"] == lift.EVENT
    assert lift.summarize(rows)["byFilter"]["lift_turn"]["traded"] == 1


# side, hi, lo, turned spot, first extreme
TURN = [
    pytest.param("CALL", 26000.0, 25800.0, 25910.0, "high", id="CE"),
    pytest.param("PUT", 26000.0, 25800.0, 25890.0, "low", id="PE"),
]


@pytest.mark.parametrize("side,hi,lo,spot,first", TURN)
def test_switch_off_reports_would_waive(side, hi, lo, spot, first):
    from app.engines.index_lift_turn_guards import index_v_recovery_for_side, index_v_recovery_waiver

    saved = dict(ith._session_extremes)
    try:
        early, later = datetime(2026, 12, 15, 9, 20, tzinfo=IST), datetime(2026, 12, 15, 11, 40, tzinfo=IST)
        hi_at, lo_at = (early, later) if first == "high" else (later, early)
        ith._session_extremes["NIFTY"] = {
            "date": early.date(), "open": hi, "hi": hi, "lo": lo, "last": lo,
            "fromCashOpen": True, "hiAt": hi_at, "loAt": lo_at,
        }
        metrics = {"sessionHigh": hi, "sessionLow": lo, "spot": spot}
        ok, meta = index_v_recovery_waiver(
            "NIFTY", side, metrics,
            settings=settings_mock(index_lift_turn_v_recovery_waiver_enabled=False),
        )
        assert ok is False and meta["vRecoveryWouldWaive"] is True
        with patch("app.engines.index_lift_turn_guards.index_rally_metrics", return_value=metrics):
            ok, meta = index_v_recovery_for_side(
                "NIFTY", side, SimpleNamespace(symbol="NIFTY"),
                enabled_key="counter_trend_v_recovery_bypass_enabled",
                settings=settings_mock(counter_trend_v_recovery_bypass_enabled=False),
            )
        assert ok is False and meta["vRecoveryWouldWaive"] is True
        # not turned → nothing to report even with the switch off
        flat = {"sessionHigh": hi, "sessionLow": lo, "spot": (lo + 10.0) if side == "CALL" else (hi - 10.0)}
        assert index_v_recovery_waiver(
            "NIFTY", side, flat,
            settings=settings_mock(index_lift_turn_v_recovery_waiver_enabled=False),
        ) == (False, {})
    finally:
        ith._session_extremes.clear()
        ith._session_extremes.update(saved)


@pytest.mark.parametrize("side", SIDES)
def test_counter_trend_notes_lift_only_when_it_decided(side):
    from app.engines.morning_premium_capture import counter_trend_entry_allowed

    event = SimpleNamespace(symbol="NIFTY", side=side, strike=25950.0, premium=120.0, tier="ELITE")
    snap = SimpleNamespace(symbol="NIFTY", breadth=None, spotChart=None)

    def run(turned, elite_ok):
        with (
            patch("app.engines.early_radar_pad_capture.alert_has_early_radar_pad_capture", return_value=False),
            patch("app.engines.index_confirmed_local_base.index_confirmed_local_base", return_value=False),
            patch("app.engines.extreme_explosion_moment.is_extreme_explosion_all_in_bypass", return_value=False),
            patch("app.engines.vertical_rip_bypass.qualifies_for_vertical_rip_bypass", return_value=False),
            patch("app.engines.morning_premium_capture._counter_trend_rip_ok", return_value=False),
            patch("app.engines.local_base_chart_bypass.local_base_ichimoku_bypass_for_snap", return_value=False),
            patch("app.engines.local_base_chart_bypass.local_base_overrides_side_bias", return_value=False),
            patch("app.engines.aligned_side_guard.breadth_hard_blocks_side", return_value=(False, "")),
            patch("app.engines.morning_premium_capture._market_opposes_side", return_value=True),
            patch("app.engines.index_lift_turn_guards.index_v_recovery_for_side",
                  return_value=(turned, {"waiver": "x"} if turned else {})),
            patch("app.engines.morning_premium_capture._elite_counter_breadth_ok", return_value=elite_ok),
            patch("app.engines.index_turn_lift_shadow.note_candidate") as note,
        ):
            out = counter_trend_entry_allowed(side, snap, explosion_event=event)
        return out, note

    out, note = run(True, False)
    assert out is True and note.call_args.kwargs["lifted"] is True
    assert note.call_args.args[0] == "counter_trend"
    out, note = run(True, True)  # elite rule would have allowed it anyway → no lift row
    assert out is True and note.call_count == 0
    out, note = run(False, False)
    assert out is False and note.call_count == 0


# ---------------------------------------------------------------- chase shadow


def _cs_settings(**kw):
    return settings_mock(**{"chase_shadow_enabled": True, **kw})


@pytest.mark.parametrize("side", SIDES)
def test_chase_arms_on_live_block_only(side):
    s = _cs_settings()
    with patch("app.config.get_settings", return_value=s):
        with shadow_run(cs.DEFAULT_REASONS):
            cs.note_live_chase_block("elite_fvq_chase_above_ceiling", "NIFTY", side, "ELITE", now=T0)
        assert cs._armed_at is None
        cs.note_live_chase_block("elite_explosive_chase_local", "NIFTY", side, "ELITE", now=T0)
        assert cs._armed_at is None
        cs.note_live_chase_block("elite_fvq_chase_above_ceiling", "NIFTY", side, "WATCH", now=T0)
        assert cs._armed_at is None
        cs.note_live_chase_block("elite_fvq_chase_above_ceiling", "NIFTY", side, "ELITE", now=T0)
        assert cs._armed_at == T0
        assert cs.want_scan(T0 + timedelta(seconds=5), s) is True
        assert cs.want_scan(T0 + timedelta(seconds=10), s) is False  # interval
        assert cs.want_scan(T0 + timedelta(seconds=90), s) is False  # arm expired


def test_chase_window_and_disabled():
    s = _cs_settings()
    early = datetime(2026, 12, 15, 9, 50, tzinfo=IST)
    with patch("app.config.get_settings", return_value=s):
        cs.note_live_chase_block("elite_perfect_score_chase_blocked", "NIFTY", "CALL", "", now=early)
        assert cs.want_scan(early, s) is False
    cs.reset_for_tests()
    off = _cs_settings(chase_shadow_enabled=False)
    with patch("app.config.get_settings", return_value=off):
        cs.note_live_chase_block("elite_perfect_score_chase_blocked", "NIFTY", "CALL", "ELITE", now=T0)
    assert cs._armed_at is None


def _candidate(side, strike=25950.0, premium=120.0):
    return SimpleNamespace(
        symbol="NIFTY", side=SimpleNamespace(value=side), strike=strike, premium=premium,
        score=96.0, tier="ELITE", mode="explosion", alert={}, explosion_event=None, snap=None,
    )


def _scan(side, *, bypass=True, state=None):
    def finder(snapshots, st, limits, excluded_keys=None):
        if bypass:
            chase_bypass("elite_chase_past_local_base_window", f"NIFTY:{side}")
        return _candidate(side)

    s = _cs_settings()
    cap, lot = _cap()
    with patch("app.config.get_settings", return_value=s), patch(
        "app.engines.trade_selector.find_best_entry", side_effect=finder
    ), patch(
        "app.engines.open_setup_guards.validate_open_setup_entry", return_value=(True, "ok", {})
    ), patch(
        "app.engines.open_side_confirmation.open_side_confirmation", return_value=(False, "", {})
    ), cap, lot:
        return cs.scan_pick(T0, {"NIFTY": object()}, state or SimpleNamespace(openPaperTrades=[]), None)


@pytest.mark.parametrize("side", SIDES)
def test_chase_scan_keeps_only_bypass_needed_picks(side):
    got = _scan(side)
    assert got is not None
    _best, pick = got
    assert pick["key"] == KEY[side] and pick["chaseReasons"] == ["elite_chase_past_local_base_window"]
    cs.reset_for_tests()
    assert _scan(side, bypass=False) is None  # live gates would pass it → not a chase pick
    cs.reset_for_tests()
    held = SimpleNamespace(openPaperTrades=[SimpleNamespace(symbol="NIFTY", side=side, strike=25950.0)])
    assert _scan(side, state=held) is None  # the live system already holds it


@pytest.mark.parametrize("side", SIDES)
def test_chase_scan_dedupes_same_contract(side):
    assert _scan(side) is not None
    assert _scan(side) is None


@pytest.mark.parametrize("side,exec_ok", [("CALL", True), ("CALL", False), ("PUT", True), ("PUT", False)])
def test_chase_exec_check_follows_or_logs_rejection(tmp_path, side, exec_ok):
    from app.services import radar_learning

    s = settings_mock(trade_store_dir=str(tmp_path), radar_archive_dir="")
    best = _candidate(side)
    pick = _pick(side, chaseReasons=["elite_fvq_chase_above_ceiling"])
    monitor = AsyncMock(return_value=(exec_ok, "ok" if exec_ok else "exec_mtf_premium_1m_fading", {}))
    seen_quiet = []

    async def _mon(*a, **k):
        seen_quiet.append(quiet())
        return await monitor(*a, **k)

    with patch("app.services.radar_learning.get_settings", return_value=s), patch(
        "app.services.radar_archive.get_settings", return_value=s
    ), patch("app.config.get_settings", return_value=s), patch(
        "app.engines.execution_chart_monitor.monitor_trade_chart_before_execution", side_effect=_mon
    ), patch("app.engines.pretrade_validator.candidate_trade_score", return_value=90.0), patch(
        "app.engines.snapshot_fast._heatmap_instrument_key", return_value="NSE_FO|1"
    ), patch("app.engines.entry_context.alert_for_execution_chart", return_value=None):
        asyncio.run(cs._exec_check_then_note(object(), best, pick, {}, SimpleNamespace(), T0))
        rows = radar_learning.read_chase_shadow(DAY)
    assert seen_quiet == [True]
    if exec_ok:
        assert rows == [] and cs._instance().holding(KEY[side])
    else:
        assert rows[0]["status"] == "exec_rejected" and rows[0]["side"] == side
        assert rows[0]["execReason"] == "exec_mtf_premium_1m_fading"
        assert cs.summarize(rows)["execRejectReasons"] == {"exec_mtf_premium_1m_fading": 1}


def test_chase_scan_live_never_raises_and_skips_when_not_armed():
    s = _cs_settings()
    with patch("app.config.get_settings", return_value=s), patch.object(
        cs, "scan_pick", side_effect=RuntimeError("boom")
    ) as sp:
        asyncio.run(cs.scan_live(None, {}, SimpleNamespace(), None, now=T0))
        assert sp.call_count == 0  # not armed
        cs.note_live_chase_block("elite_fvq_chase_above_ceiling", "NIFTY", "PUT", "ELITE", now=T0)
        asyncio.run(cs.scan_live(None, {}, SimpleNamespace(), None, now=T0 + timedelta(seconds=1)))
        assert sp.call_count == 1


def test_chase_summary_by_gate():
    rows = [
        {"event": cs.EVENT, "status": "closed", "side": "CALL", "symbol": "NIFTY", "pnlInr": 900.0,
         "chaseReasons": ["elite_fvq_chase_above_ceiling"]},
        {"event": cs.EVENT, "status": "closed", "side": "PUT", "symbol": "SENSEX", "pnlInr": -300.0,
         "chaseReasons": ["elite_chase_past_local_base_window"]},
        {"event": cs.EVENT, "status": "exec_rejected", "side": "PUT", "execReason": "exec_x"},
    ]
    out = cs.summarize(rows)
    assert out["traded"] == 2 and out["pnlInr"] == 600.0 and out["execRejected"] == 1
    assert out["byChaseGate"]["elite_fvq_chase_above_ceiling"]["wins"] == 1
    assert out["bySymbol"]["SENSEX"]["pnlInr"] == -300.0


def test_routes_and_status(tmp_path):
    from app.routers import ai

    row = {"event": lift.EVENT, "status": "closed", "side": "CALL", "pnlInr": 10.0, "filter": "lift_turn"}
    with patch("app.services.radar_learning.read_index_turn_lift_shadow", return_value=[row]):
        out = asyncio.run(ai.index_turn_lift_shadow(DAY))
    assert out["shadowOnly"] is True and out["summary"]["traded"] == 1
    with patch("app.services.radar_learning.read_chase_shadow", return_value=[]):
        out = asyncio.run(ai.chase_shadow(DAY))
    assert out["shadowOnly"] is True and out["params"]["enabled"] is True
    from app.routers.health import _chase_shadow_status, _index_turn_lift_shadow_status

    assert _chase_shadow_status()["execCheck"] is True
    assert _index_turn_lift_shadow_status(settings_mock())["enabled"] is True


def test_settings_defaults():
    from app.config import Settings

    s = Settings()
    assert s.index_turn_lift_shadow_enabled is True
    assert s.chase_shadow_enabled is True
    assert s.chase_shadow_exec_check_enabled is True
    assert s.chase_shadow_scan_interval_seconds == 30.0
    assert set(cs.bypass_reasons(s)) == set(cs.DEFAULT_REASONS)
    assert "elite_explosive_chase_local" not in cs.bypass_reasons(s)  # protective gate stays live


@pytest.mark.parametrize("side", SIDES)
def test_exec_chart_hook_notes_real_lift_and_would_lift(side):
    from app.engines.execution_chart_monitor import _note_chart_live_lift_shadow, validate_execution_charts
    from app.models.schemas import Side, SpotChart

    against = "BEARISH" if side == "CALL" else "BULLISH"
    chart = SpotChart(direction=against, spot=25900.0, trendStrength=80.0, momentum5Pct=0.0,
                      momentum10Pct=0.0, momentum15Pct=0.01 if against == "BEARISH" else -0.01, rsi=50.0)
    ok_on, _, _ = validate_execution_charts(Side(side), chart, index_v_recovery_bypass=True)
    ok_off, reason_off, _ = validate_execution_charts(Side(side), chart)
    assert ok_off is False
    with patch("app.engines.index_turn_lift_shadow.note_filter_outcome") as note:
        _note_chart_live_lift_shadow(
            "NIFTY", Side(side), 25950.0, None, chart, {"index_v_recovery_bypass": True},
            passed=ok_on, reason="ok", v_meta={"waiver": "x"},
        )
        _note_chart_live_lift_shadow(
            "NIFTY", Side(side), 25950.0, None, chart, {"index_v_recovery_bypass": False},
            passed=False, reason=reason_off, v_meta={"vRecoveryWouldWaive": True},
        )
        _note_chart_live_lift_shadow(  # blocked, no would-waive → nothing to say
            "NIFTY", Side(side), 25950.0, None, chart, {"index_v_recovery_bypass": False},
            passed=False, reason=reason_off, v_meta={},
        )
    first, second, third = (c.kwargs for c in note.call_args_list)
    assert first["lifted"] is ok_on and first["blocked_reason"] == reason_off
    assert second["lifted"] is False and second["would_lift"] is ok_on
    assert third["lifted"] is False and third["would_lift"] is False
