"""Paper-only trend-day ATM CALL waiver, trade tagging and mocked notifications."""
import asyncio
import json
import logging
import textwrap
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from app.config import Settings, set_settings_override
from app.engines import trend_day_atm_call_waiver as W
from app.models.schemas import ChartAnalysis, MarketPhase, PaperTrade, Side, SymbolSnapshot
from app.services import trade_store

IST = ZoneInfo("Asia/Kolkata")
NOW = datetime(2027, 1, 4, 11, 0, tzinfo=IST)
TROUGH = "explosion_session_trough_late_chase_60%"
PEAK = "explosion_post_peak_chase_session"


@pytest.fixture
def env(monkeypatch, tmp_path):
    s = Settings(
        otm_call_block_enabled=False,
        _env_file=None,
        enable_live_trading=False,
        paper_trading=True,
        trend_day_atm_call_chase_waiver_enabled=True,
        trend_day_atm_call_notifications_enabled=True,
        trade_store_dir=str(tmp_path),
    )
    set_settings_override(s)
    monkeypatch.setattr(trade_store, "get_store_dir", lambda: tmp_path)
    monkeypatch.setattr(trade_store, "get_log_path", lambda: tmp_path / "trades.log")
    monkeypatch.setattr(trade_store, "_today", lambda: "2027-01-04")
    monkeypatch.setattr(trade_store, "_now", lambda: NOW)
    monkeypatch.setattr(trade_store, "_record_trade_funnel_event", lambda *a, **k: None)
    monkeypatch.setattr(trade_store, "_maybe_archive_completed_batch", lambda: None)
    trade_store.reset_trade_store_cache()
    W.reset_for_tests()

    state = SimpleNamespace(settings=s, now=NOW, conf=85.0, tmp=tmp_path, posts=[])
    original_now = W._now
    monkeypatch.setattr(W, "_now", lambda now=None: original_now(now or state.now))
    monkeypatch.setattr(
        "app.engines.chart_exit_levels.chart_trade_confidence",
        lambda snap, side: (state.conf, []),
    )
    monkeypatch.setattr("app.engines.with_day_waivers.with_day_chase_waiver", lambda *a, **k: (False, {}))
    state.snap = make_snap()
    yield state
    trade_store.reset_trade_store_cache()


def drain():
    deadline = time.monotonic() + 5
    while N._queue.unfinished_tasks and time.monotonic() < deadline:
        time.sleep(0.01)
    assert N._queue.unfinished_tasks == 0


def make_snap(symbol="NIFTY", spot=25100.0, op=25000.0, hi=25100.0, lo=24900.0, atm=25100.0):
    return SymbolSnapshot(
        symbol=symbol, timestamp=NOW, marketPhase=MarketPhase.LIVE_MARKET,
        dataAvailable=True, spot=spot, atmStrike=atm, tradeQualityScore=80,
        chartAnalysis=ChartAnalysis(institutional={"dayOpen": op, "dayHigh": hi, "dayLow": lo}),
    )


def apply(env, reason=TROUGH, **kw):
    args = dict(symbol="NIFTY", side=Side.CALL, strike=25100.0, snap=env.snap)
    args.update(kw)
    return W.apply_waiver(
        args["symbol"], args["side"], args["strike"], args["snap"],
        reason=reason, stage="test", now=env.now,
    )


@pytest.mark.parametrize("reason", [TROUGH, PEAK])
@pytest.mark.parametrize("symbol", ["NIFTY", "SENSEX"])
def test_fires_for_atm_call_meeting_all_thresholds(env, reason, symbol):
    sink = []
    assert W.apply_waiver(symbol, Side.CALL, 25100, make_snap(symbol=symbol),
                          reason=reason, stage="selector", sink=sink)
    assert sink[-1]["mode"] == "trend_day_atm_call_waiver"
    rows = [json.loads(x) for x in W.log_path("2027-01-04").read_text().splitlines()]
    assert rows[-1]["event"] == "waiver_fired"
    assert rows[-1]["reason"] == reason
    assert rows[-1]["moneyness"] == "ATM"


@pytest.mark.parametrize("hm", [(10, 0), (12, 30), (14, 44)])
def test_inside_time_window(env, hm):
    env.now = NOW.replace(hour=hm[0], minute=hm[1])
    assert apply(env)


def test_exact_thresholds_are_inclusive(env):
    # +0.30% from open; range position exactly 0.80.
    snap = make_snap(spot=25075, op=25000, lo=24975, hi=25100, atm=25100)
    env.conf = 80.0
    assert apply(env, snap=snap)


@pytest.mark.parametrize("strike", [25250.0, 24950.0], ids=["OTM", "ITM"])
def test_does_not_fire_for_otm_or_itm(env, strike):
    assert not apply(env, strike=strike)


def test_does_not_fire_for_put(env):
    assert not apply(env, side=Side.PUT)


@pytest.mark.parametrize("hm", [(9, 20), (9, 59), (14, 45), (15, 0)])
def test_does_not_fire_outside_window(env, hm):
    env.now = NOW.replace(hour=hm[0], minute=hm[1])
    assert not apply(env)


@pytest.mark.parametrize("spot,op,hi,lo", [
    (25070.0, 25000.0, 25070.0, 24900.0),   # index +0.28%
    (24950.0, 25000.0, 24950.0, 24900.0),   # index down
    (25100.0, 25000.0, 25200.0, 24900.0),   # range position 0.667
])
def test_does_not_fire_below_index_thresholds(env, spot, op, hi, lo):
    atm = round(spot / 50) * 50
    assert not apply(env, snap=make_snap(spot=spot, op=op, hi=hi, lo=lo, atm=atm), strike=atm)


def test_does_not_fire_below_confidence(env):
    env.conf = 79.9
    assert not apply(env)


def test_fails_closed_without_index_data(env):
    snap = make_snap()
    snap.chartAnalysis = None
    assert not apply(env, snap=snap)


@pytest.mark.parametrize("reason", [
    "explosion_post_peak_chase",
    "post_peak_chase_15m",
    "explosion_post_peak_chase_15m",
    "before_10:00",
    "chart_conf_70<75",
    "falling_premium_weak_index",
    "flat_day",
    "index_flat_day",
    "nifty_itm_blocked",
    "put_side_paused",
    "coil_top_entry",
    "explosion_extended_chase_local_70%",
    "",
])
def test_does_not_waive_other_blockers(env, reason):
    assert not apply(env, reason=reason)


def test_disabled_and_other_symbols_never_waive(env):
    assert not apply(env, symbol="BANKNIFTY", snap=make_snap(symbol="BANKNIFTY"))
    env.settings.trend_day_atm_call_chase_waiver_enabled = False
    assert not apply(env)


def test_waiver_applies_to_live_and_defaults_on(env):
    defaults = Settings(_env_file=None)
    assert defaults.trend_day_atm_call_chase_waiver_enabled is True
    assert defaults.otm_call_block_enabled is True
    assert defaults.explosion_track_unscanned_day_extremes_enabled is True
    env.settings.enable_live_trading = True
    env.settings.paper_trading = False
    assert apply(env)
    assert apply(env, reason=PEAK)
    assert not apply(env, reason="explosion_post_peak_chase")
    assert not apply(env, strike=25250)


def test_configurable_thresholds(env):
    env.settings.trend_day_atm_call_waiver_min_chart_conf = 90
    assert not apply(env)
    env.settings.trend_day_atm_call_waiver_min_chart_conf = 80
    env.settings.trend_day_atm_call_waiver_min_index_move_pct = 0.5
    assert not apply(env)


def test_mismatched_contract_is_not_waived(env):
    event = SimpleNamespace(symbol="NIFTY", side=Side.CALL, strike=25250.0, premium=100)
    assert not W.apply_waiver("NIFTY", Side.CALL, 25100, env.snap,
                              reason=TROUGH, stage="auto_trader", event=event)


def test_converts_utc_to_ist(env):
    env.now = datetime(2027, 1, 4, 4, 30, tzinfo=timezone.utc)  # 10:00 IST
    assert apply(env)


# Execute the actual decision blocks from the three entry stages.
def _run_block(module, start, end, values, *, loop=False):
    path = Path(__file__).resolve().parents[1] / "app" / "engines" / f"{module}.py"
    lines = path.read_text().splitlines()
    starts = [i for i, line in enumerate(lines) if line.strip().startswith(start)]
    # Caller-specific disambiguation below.
    i = starts[0]
    j = next(k for k in range(i + 1, len(lines)) if lines[k].strip().startswith(end))
    return i, j


def _extract(module, start, end, occurrence=0):
    path = Path(__file__).resolve().parents[1] / "app" / "engines" / f"{module}.py"
    lines = path.read_text().splitlines()
    matches = []
    for i, line in enumerate(lines):
        if line.strip().startswith(start):
            try:
                j = next(k for k in range(i + 1, len(lines)) if lines[k].strip().startswith(end))
            except StopIteration:
                continue
            text = "\n".join(lines[i:j])
            matches.append(text)
    return [m for m in matches if "_trend_day_waiver" in m][occurrence]


def run_stage(env, stage, guard_reason, guard_active=True, coil=False):
    from app.engines import with_day_waivers

    event = SimpleNamespace(symbol="NIFTY", side=env.side if hasattr(env, "side") else Side.CALL,
                            strike=getattr(env, "strike", 25100.0), premium=120.0, tier="ELITE")
    skipped = []
    candidate = getattr(env, "candidate", None) or SimpleNamespace(
        symbol="NIFTY", side=event.side, strike=event.strike,
        explosion_event=event, alert={}, pretrade_meta={}, snap=env.snap,
    )
    peak = guard_active and W.waivable(guard_reason) != "session_trough_late_chase"
    trough = guard_active and W.waivable(guard_reason) == "session_trough_late_chase"
    values = dict(
        symbol="NIFTY", sym="NIFTY", snap=env.snap, event=event, candidate=candidate,
        explosion_event=event, settings=env.settings, alert={}, ict=None, state=None,
        steady_climb_ok=False, _steady_meta={},
        mark_event_chase_waived=lambda *a, **k: None,
        with_day_chase_waiver=lambda *a, **k: (False, {}),
        post_peak_chase_blocked=lambda *a, **k: (peak, guard_reason if peak else ""),
        session_trough_late_chase_blocked=lambda *a, **k: (trough, guard_reason if trough else ""),
        st_blocked=trough, st_reason=guard_reason if trough else "",
        coil_top_entry_blocked=lambda *a, **k: (coil, "coil_top_entry" if coil else ""),
        _log_candidate_skip=lambda reason, **k: skipped.append(reason),
        meta={},
    )
    if stage == "selector":
        blocks = [_extract("trade_selector",
                           "from app.engines.trend_day_atm_call_waiver import apply_waiver",
                           "trap_block, _trap_reason, trap_meta = detect_fake_explosion_trap(")]
    elif stage == "auto_trader":
        blocks = [
            _extract("auto_trader", "if st_blocked:", "from app.engines.explosion_entry_guards import ("),
            _extract("auto_trader", "peak_chase, peak_reason = post_peak_chase_blocked(candidate.explosion_event)",
                     "from app.engines.explosion_entry_guards import ("),
        ]
    else:
        blocks = [_extract("pretrade_validator", "peak_chase, peak_reason = post_peak_chase_blocked(explosion_event)",
                           "from app.engines.premium_spike_dump_guard import post_spike_premium_dump_blocked")]

    for block in blocks:
        body = textwrap.dedent(block)
        code = ["def run():"]
        if stage == "selector":
            code.append("    for _once in range(1):")
            code.append(textwrap.indent(body, "        "))
            code.append('        return True, locals().get("_trend_day_selected")')
            code.append("    return False, None")
        else:
            code.append(textwrap.indent(body, "    "))
            code.append("    return True, locals()")
        namespace = dict(values)
        exec(compile("\n".join(code), f"<{stage}>", "exec"), namespace)
        result = namespace["run"]()
        if result[0] is False:
            reason = skipped[-1] if skipped else (result[1] if len(result) > 1 else None)
            return False, reason, candidate
    return True, None, candidate


@pytest.mark.parametrize("stage,reason", [
    ("selector", TROUGH), ("selector", PEAK),
    ("auto_trader", TROUGH), ("auto_trader", PEAK),
    ("pretrade_validator", PEAK),
])
def test_entry_stages_apply_waiver_and_keep_restrictions(env, stage, reason):
    assert run_stage(env, stage, reason)[0] is True
    env.conf = 79
    ok, blocked, _ = run_stage(env, stage, reason)
    assert ok is False and blocked == reason
    env.conf = 85
    env.strike = 25250
    assert run_stage(env, stage, reason)[0] is False
    env.strike = 25100
    env.side = Side.PUT
    assert run_stage(env, stage, reason)[0] is False
    env.side = Side.CALL
    env.settings.trend_day_atm_call_chase_waiver_enabled = False
    assert run_stage(env, stage, reason)[0] is False


@pytest.mark.parametrize("stage", ["selector", "auto_trader", "pretrade_validator"])
def test_entry_stages_keep_15_minute_post_peak_block(env, stage):
    ok, reason, _ = run_stage(env, stage, "explosion_post_peak_chase")
    assert ok is False
    assert reason == "explosion_post_peak_chase"


def test_later_selector_blocker_still_blocks_waived_candidate(env):
    ok, reason, _ = run_stage(env, "selector", TROUGH, coil=True)
    assert ok is False
    assert reason == "coil_top_entry"


def test_attempt_tagging_and_final_confidence_check(env, monkeypatch):
    sink = []
    assert W.apply_waiver("NIFTY", Side.CALL, 25100, env.snap, reason=TROUGH,
                          stage="selector", sink=sink)
    event = SimpleNamespace(symbol="NIFTY", side=Side.CALL, strike=25100, premium=120)
    candidate = SimpleNamespace(symbol="NIFTY", side=Side.CALL, strike=25100,
                                explosion_event=event, alert={}, snap=env.snap,
                                pretrade_meta={W.CONTEXT_KEY: sink[-1]})
    monkeypatch.setattr("app.engines.explosion_entry_guards.session_trough_late_chase_blocked",
                        lambda *a, **k: (True, TROUGH))
    monkeypatch.setattr("app.engines.call_steady_climb.call_steady_climb_chase_waiver",
                        lambda *a, **k: (False, {}))
    monkeypatch.setattr("app.engines.explosion_entry_guards.post_peak_chase_blocked",
                        lambda *a, **k: (True, PEAK))

    @W.track_entry_attempt
    async def attempt(c):
        if not W.current_marker():
            return False, None
        ok, reason = W.final_check(c, env.snap, env.conf)
        return ok, W.current_marker() if ok else reason

    ok, marker = asyncio.run(attempt(candidate))
    assert ok and marker["mode"] == W.TAG
    assert W.current_marker() is None
    env.conf = 79
    assert asyncio.run(attempt(candidate)) == (False, TROUGH)
    env.conf = 85
    candidate.pretrade_meta = {}
    assert asyncio.run(attempt(candidate)) == (False, None)



@pytest.mark.parametrize("live", [True, False])
@pytest.mark.parametrize("symbol", ["NIFTY", "SENSEX"])
@pytest.mark.parametrize("side,offset,expected", [
    (Side.CALL, 150, True),
    (Side.CALL, 50, False),
    (Side.CALL, 0, False),
    (Side.CALL, -150, False),
    (Side.PUT, 150, False),
    (Side.PUT, -150, False),
])
def test_otm_call_block_live_and_paper(env, live, symbol, side, offset, expected):
    from app.engines.otm_call_block import otm_call_blocked

    env.settings.otm_call_block_enabled = True
    env.settings.enable_live_trading = live
    env.settings.paper_trading = not live
    strike = 25100.0 + offset
    snap = make_snap(symbol=symbol)
    blocked, reason = otm_call_blocked(symbol, side, strike, snap, env.settings)
    assert blocked is expected
    assert reason == ("otm_call_blocked" if expected else "")


def test_otm_block_other_symbols_and_switch(env):
    from app.engines.otm_call_block import otm_call_blocked

    env.settings.otm_call_block_enabled = True
    assert otm_call_blocked("BANKNIFTY", Side.CALL, 52000, make_snap(symbol="BANKNIFTY", spot=51500)) == (False, "")
    env.settings.otm_call_block_enabled = False
    assert otm_call_blocked("NIFTY", Side.CALL, 25250, env.snap) == (False, "")


def _candidate(env, strike=25250.0, side=Side.CALL):
    from app.engines.trade_selector import EntryCandidate
    from app.models.schemas import StrategyType

    return EntryCandidate(
        symbol="NIFTY", snap=env.snap, mode="explosion", score=90, side=side,
        strike=strike, premium=100, strategy_type=StrategyType.EXPLOSIVE,
        confidence=90, tqs=90, tier="ELITE", explosion_event=None,
    )


def test_otm_call_rejected_by_selector_and_auto_trader(env, monkeypatch):
    from app.engines import auto_trader, trade_selector
    from app.models.schemas import AutoTraderState

    env.settings.otm_call_block_enabled = True
    reasons = []
    monkeypatch.setattr(trade_selector, "_record_selector_gate_rejection",
                        lambda c, reason, **k: reasons.append(reason))
    otm = _candidate(env)
    atm = _candidate(env, 25100)
    kept = trade_selector._exclude_paused_side_candidates([otm, atm], env.settings)
    assert kept == [atm]
    assert reasons == ["otm_call_blocked"]

    monkeypatch.setattr("app.engines.capital_allocator.entry_symbol_allowed", lambda *a, **k: (True, ""))
    assert asyncio.run(auto_trader._open_from_candidate(otm, AutoTraderState())) == (False, "otm_call_blocked")

    env.snap.explosionAlerts = [{
        "id": "otm1", "symbol": "NIFTY", "side": "CALL", "strike": 25250.0,
        "premium": 100.0, "tier": "ELITE", "score": 90, "tradeable": True,
    }]
    assert trade_selector._explosion_candidates("NIFTY", env.snap, AutoTraderState(), env.settings) == []


@pytest.mark.parametrize("live", [True, False])
def test_broker_entry_blocks_otm_call_before_resolving_order(env, monkeypatch, live):
    from unittest.mock import AsyncMock
    from app.services import order_executor
    from app.services.upstox import UpstoxError

    env.settings.otm_call_block_enabled = True
    env.settings.enable_live_trading = live
    env.settings.paper_trading = not live
    resolve = AsyncMock(side_effect=RuntimeError("allowed through to instrument resolution"))
    monkeypatch.setattr(order_executor, "resolve_instrument_key", resolve)
    client = AsyncMock()
    with pytest.raises(UpstoxError, match="otm_call_blocked"):
        asyncio.run(order_executor.place_entry_order(client, env.snap, 25250.0, Side.CALL, 1))
    resolve.assert_not_called()
    client.place_order.assert_not_called()
    with pytest.raises(RuntimeError, match="allowed through"):
        asyncio.run(order_executor.place_entry_order(client, env.snap, 25100.0, Side.CALL, 1))


def test_waived_trade_audit(env):
    marker = dict(active=True, mode=W.TAG, indexMovePct=0.4, rangePos=0.95, chartConf=85.0)
    trade = PaperTrade(id="live1234", symbol="NIFTY", side=Side.CALL, strike=25100,
                       entryPremium=120, currentPremium=120, lots=1, openedAt=NOW,
                       entryContext={W.CONTEXT_KEY: marker, "executionMode": "LIVE"})
    trade_store.record_trade_opened(trade, trade.entryContext)
    trade.status = "CLOSED"
    trade.currentPremium = 130
    trade.pnlInr = 650
    trade.exitReason = "target"
    trade.closedAt = NOW.replace(hour=11, minute=10)
    trade.entryContext = {"executionMode": "LIVE"}
    assert trade_store.record_trade_closed(trade, trade.entryContext)
    rows = [json.loads(line) for line in W.log_path("2027-01-04").read_text().splitlines()]
    assert [r["event"] for r in rows] == ["waiver_entry", "waiver_exit"]
    saved = json.loads((env.tmp / "2027-01-04.json").read_text())["trades"][0]
    assert saved["entryContext"][W.CONTEXT_KEY]["active"] is True
