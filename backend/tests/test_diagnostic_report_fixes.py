"""Mumbai diagnostic report (Dec 27) — safe infra fixes, no trading-rule change.

1. Local-base history is thread-safe: the chain scan writes it from worker threads while
   the chase guards read it; readers get a copy, so a guard never trips on
   "deque mutated during iteration" and silently falls back to the far session low.
2. Chase-guard data-read failures are counted and logged (same fail-open return as before).
3. SESSION_RESET log fallback scans only newly appended bytes (was: whole log each change).
4. An exit claimed after the other pass already closed the trade is dropped (no double sell).
5. Extended-chase lot cap fallback matches the config default (65, was 55).
CALL and PUT paired where the logic is side-specific.
"""

from __future__ import annotations

import asyncio
import json
import threading
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest

import app.engines.explosion_detector as ed
import app.engines.explosion_entry_guards as g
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


@pytest.fixture(autouse=True)
def _clean():
    ed.reset_detector_state_for_tests()
    g._guard_error_counts.clear()
    g._guard_error_last.clear()
    yield
    ed.reset_detector_state_for_tests()
    g._guard_error_counts.clear()
    g._guard_error_last.clear()


# 1) thread-safe local-base history -------------------------------------------------------


@pytest.mark.parametrize("side", [Side.CALL, Side.PUT])
def test_readers_get_a_copy_not_the_live_deque(side: Side) -> None:
    key = ed._open_key("NIFTY", 24000, side)
    t0 = datetime(2026, 12, 28, 10, 0, tzinfo=IST)
    for i in range(10):
        ed._record_local_base(key, t0 + timedelta(seconds=10 * i), 100.0 + i)
    rows = ed._local_base_rows(key)
    assert isinstance(rows, tuple) and len(rows) == 10
    ed._record_local_base(key, t0 + timedelta(seconds=200), 50.0)
    assert len(rows) == 10  # the copy did not change under the reader
    assert ed._local_base_rows("NIFTY:1:CALL") == ()


@pytest.mark.parametrize("side", [Side.CALL, Side.PUT])
def test_concurrent_writer_never_breaks_guard_reads(side: Side) -> None:
    key = ed._open_key("NIFTY", 24000, side)
    t0 = datetime(2026, 12, 28, 10, 0, tzinfo=IST)
    for i in range(600):
        ed._record_local_base(key, t0 + timedelta(seconds=5 * i), 80.0 + (i % 40))
    stop = threading.Event()

    def writer() -> None:
        i = 600
        while not stop.is_set():
            ed._record_local_base(key, t0 + timedelta(seconds=5 * i), 80.0 + (i % 40))
            i += 1

    th = threading.Thread(target=writer, daemon=True)
    th.start()
    errors: list[BaseException] = []
    try:
        for _ in range(400):
            try:
                ed.local_base_premium("NIFTY", 24000, side, window_seconds=1800)
                ed.recent_premium_run("NIFTY", 24000, side, lookback_seconds=900)
                ed.option_premium_series("NIFTY", 24000, side, lookback_seconds=900)
            except RuntimeError as exc:  # "deque mutated during iteration"
                errors.append(exc)
    finally:
        stop.set()
        th.join(timeout=5)
    assert errors == []


# 2) guard read failures are visible, behaviour unchanged ---------------------------------


@pytest.mark.parametrize("side", [Side.CALL, Side.PUT])
def test_recent_local_base_failure_is_counted_and_fails_open(side: Side, caplog) -> None:
    ev = SimpleNamespace(symbol="NIFTY", strike=24000, side=side, premium=120.0)
    with (
        patch("app.engines.explosion_entry_guards.get_settings", return_value=settings_mock()),
        patch("app.engines.explosion_detector.local_base_premium", side_effect=RuntimeError("boom")),
    ):
        assert g._recent_local_base_move(ev) == -1.0  # same return as before
        assert g._recent_local_base_move(ev) == -1.0
    assert g.guard_error_counts()["recent_local_base"] == 2
    assert sum("recent_local_base read failed" in r.getMessage() for r in caplog.records) == 1


def test_deployment_status_shows_guard_read_errors() -> None:
    from app.routers.health import _chase_guard_read_errors

    g._note_guard_error("post_peak", RuntimeError("x"))
    out = _chase_guard_read_errors()
    assert out == {"total": 1, "byGuard": {"post_peak": 1}}


# 3) incremental SESSION_RESET scan -------------------------------------------------------


def _line(event: str, ts: str) -> str:
    return json.dumps({"event": event, "ts": ts}) + "\n"


def test_session_reset_scan_reads_only_new_bytes(tmp_path) -> None:
    from app.services import trade_store as ts

    ts._reset_scan.clear()
    log = tmp_path / "trade_log.jsonl"
    log.write_text(_line("OPEN", "2026-12-28T10:00:00+05:30") * 50, encoding="utf-8")
    assert ts._scan_log_for_session_reset(log, "2026-12-28") is None
    first_offset = ts._reset_scan["offset"]
    assert first_offset == log.stat().st_size

    with log.open("a", encoding="utf-8") as fh:
        fh.write(_line("SESSION_RESET", "2026-12-27T15:00:00+05:30"))  # yesterday: ignored
        fh.write(_line("SESSION_RESET", "2026-12-28T11:00:00+05:30"))
        fh.write(_line("CLOSE", "2026-12-28T11:05:00+05:30"))
    got = ts._scan_log_for_session_reset(log, "2026-12-28")
    assert got == datetime.fromisoformat("2026-12-28T11:00:00+05:30")

    # A half-written line is left for the next scan.
    with log.open("a", encoding="utf-8") as fh:
        fh.write('{"event": "SESSION_RESET", "ts": "2026-12-28T12:')
    assert ts._scan_log_for_session_reset(log, "2026-12-28") == got
    with log.open("a", encoding="utf-8") as fh:
        fh.write('00:00+05:30"}\n')
    assert ts._scan_log_for_session_reset(log, "2026-12-28") == datetime.fromisoformat(
        "2026-12-28T12:00:00+05:30"
    )

    # A new day starts the scan over; a reset from another day never leaks in.
    assert ts._scan_log_for_session_reset(log, "2026-12-29") is None
    ts._reset_scan.clear()


def test_session_reset_scan_restarts_when_log_shrinks(tmp_path) -> None:
    from app.services import trade_store as ts

    ts._reset_scan.clear()
    log = tmp_path / "trade_log.jsonl"
    log.write_text(_line("SESSION_RESET", "2026-12-28T10:00:00+05:30") * 3, encoding="utf-8")
    assert ts._scan_log_for_session_reset(log, "2026-12-28") is not None
    log.write_text(_line("OPEN", "2026-12-28T10:00:00+05:30"), encoding="utf-8")  # purged
    assert ts._scan_log_for_session_reset(log, "2026-12-28") is None
    ts._reset_scan.clear()


# 4) no exit on a trade the other pass already closed -------------------------------------


def _trade(side: Side) -> PaperTrade:
    return PaperTrade(
        id=f"dbl-{side.value}",
        symbol="NIFTY",
        side=side,
        strike=24000,
        entryPremium=100.0,
        lots=1,
        openedAt=datetime.now(IST) - timedelta(minutes=5),
        strategyType=StrategyType.EXPLOSIVE,
        entryContext={"explosionTier": "BUILDING", "instrumentKey": "NSE_FO|99999"},
    )


def _snap() -> SymbolSnapshot:
    # Premium 40 vs entry 100: the stop fires.
    return SymbolSnapshot(
        symbol="NIFTY",
        timestamp=datetime.now(IST),
        marketPhase=MarketPhase.LIVE_MARKET,
        dataAvailable=True,
        breadth=Breadth(score=50, bias="NEUTRAL", aligned=False),
        heatmap=[HeatmapStrike(strike=24000, callLtp=40.0, putLtp=40.0)],
    )


def _run(trade: PaperTrade, *, closed_by_other_pass: bool) -> AutoTraderState:
    import app.engines.auto_trader as at

    settings = settings_mock(
        adaptive_exits_enabled=False, swing_trading_enabled=False, enable_live_trading=False,
        edge_engine_enabled=False, auto_trading_enabled=False,
    )
    state = AutoTraderState(openPaperTrades=[trade])
    real_claim = at._try_claim_exit

    def claim(trade_id: str):
        if closed_by_other_pass:
            # The tick-fast pass closed it during an await and released its claim.
            trade.status = "CLOSED"
            state.openPaperTrades = [t for t in state.openPaperTrades if t.id != trade_id]
        return real_claim(trade_id)

    with (
        patch("app.engines.auto_trader.get_settings", return_value=settings),
        patch("app.engines.auto_trader._risk_engine"),
        patch("app.engines.snapshot_fast.get_ltp", return_value=None),
        patch("app.engines.auto_trader.get_ltp", return_value=None),
        patch("app.engines.auto_trader._try_claim_exit", side_effect=claim),
    ):
        at._auto_trader_state = state
        asyncio.run(at._process_open_trades(state, {"NIFTY": _snap()}, None))
    return state


@pytest.mark.parametrize("side", [Side.CALL, Side.PUT])
def test_stop_closes_an_open_trade(side: Side) -> None:
    state = _run(_trade(side), closed_by_other_pass=False)
    assert [t.id for t in state.closedPaperTrades] == [f"dbl-{side.value}"]


@pytest.mark.parametrize("side", [Side.CALL, Side.PUT])
def test_trade_closed_by_other_pass_is_not_closed_again(side: Side) -> None:
    import app.engines.auto_trader as at

    state = _run(_trade(side), closed_by_other_pass=True)
    assert state.closedPaperTrades == []
    assert f"dbl-{side.value}" not in at._exit_claims  # claim released


# 5) lot-cap fallback matches config ------------------------------------------------------


@pytest.mark.parametrize("side", [Side.CALL, Side.PUT])
def test_extended_chase_lot_cap_fallback_is_65(side: Side) -> None:
    from app.config import Settings

    assert Settings().ict_base_relative_chase_max_move_pct == 65.0
    ev = SimpleNamespace(symbol="NIFTY", strike=24000, side=side, premium=160.0)
    cfg = settings_mock(ict_base_relative_chase_max_move_pct=None, explosion_hard_lot_cap=10,
                        explosion_extended_soft_lot_cap=6)
    with (
        patch("app.engines.explosion_entry_guards.get_settings", return_value=cfg),
        patch("app.engines.explosion_entry_guards.effective_local_base_move_pct", return_value=60.0),
        patch("app.engines.explosion_entry_guards._session_peak_move", return_value=60.0),
    ):
        # 60% pad is inside the 65% band → full size (the old 55 fallback cut it to 6).
        assert g.cap_extended_chase_lots(8, ev) == 8
