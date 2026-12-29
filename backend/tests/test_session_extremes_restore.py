"""Mid-session restart: session open/low/peak rebuilt from today's premium tape (CE + PE).

Dec 9: a 13:53 restart wiped the detector's in-memory session state. SENSEX 84400 CE's
true session peak (735.65 at 09:48) became ~333, so at 14:09 the post-restart grind looked
like "buying the session top" and `explosion_post_peak_chase_session` blocked an ELITE CE.
"""

import asyncio
import json
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest

import app.engines.explosion_detector as detector
from app.engines.explosion_entry_guards import post_peak_chase_blocked
from app.models.schemas import Side
from app.services import radar_learning
from app.services.radar_learning import scan_session_extremes_from_tape

IST = ZoneInfo("Asia/Kolkata")


def _today(hour: int, minute: int = 0) -> datetime:
    now = datetime.now(IST)
    return now.replace(hour=hour, minute=minute, second=0, microsecond=0)


def _contract(symbol: str, side: str, strike: float, premium: float) -> dict:
    return {
        "key": f"{symbol}:{side}:{int(strike)}",
        "symbol": symbol,
        "side": side,
        "strike": float(strike),
        "premium": premium,
        "oi": 1000,
        "offLowMovePct": 0.0,
    }


def _write_tape(path, rows: list[tuple[datetime, list[dict]]], *, torn_tail: bool = False):
    with path.open("w") as handle:
        for ts, contracts in rows:
            handle.write(
                json.dumps({"ts": ts.isoformat(), "source": "ws", "contracts": contracts})
                + "\n"
            )
        if torn_tail:
            handle.write('{"ts":"' + rows[-1][0].isoformat() + '","contracts":[{"key":')


@pytest.fixture
def tape(tmp_path, monkeypatch):
    path = tmp_path / "today.premium.jsonl"
    monkeypatch.setattr(radar_learning, "premium_tape_path", lambda _date: path)
    detector.reset_detector_state_for_tests()
    detector._session_date = None
    yield path
    detector.reset_detector_state_for_tests()
    detector._session_date = None


def _morning_rip_tape(symbol: str, side: str, strike: float) -> list:
    # open 616 -> peak 735.65 (09:48) -> bleed to 284 by 13:50 (Dec 9 84400 CE shape)
    path = [616.4, 650.0, 735.65, 600.0, 450.0, 320.0, 284.45, 300.0]
    start = _today(9, 15)
    return [
        (start + timedelta(minutes=35 * i), [_contract(symbol, side, strike, p)])
        for i, p in enumerate(path)
    ]


@pytest.mark.parametrize(
    "symbol,side,strike",
    [("SENSEX", "CALL", 84400.0), ("NIFTY", "PUT", 25950.0)],
)
def test_restart_restores_session_open_low_peak_ce_pe(tape, symbol, side, strike):
    _write_tape(tape, _morning_rip_tape(symbol, side, strike), torn_tail=True)
    now = _today(13, 53)

    scan = scan_session_extremes_from_tape(now=now)
    changed = detector.restore_session_extremes(scan["extremes"], now=now)

    assert changed == 1
    assert scan["batchCount"] == 8
    assert detector.get_session_peak_premium(symbol, strike, Side(side)) == 735.65
    assert detector.get_session_low_premium(symbol, strike, Side(side)) == 284.45
    assert detector._session_open[detector._open_key(symbol, strike, Side(side))] == 616.4


@pytest.mark.parametrize(
    "symbol,side,strike",
    [("SENSEX", "CALL", 84400.0), ("NIFTY", "PUT", 25950.0)],
)
def test_restored_peak_removes_false_session_post_peak_chase_ce_pe(
    tape, symbol, side, strike
):
    """Post-restart grind 262->333 looked like 'at the session top' only because the
    morning 735 peak was forgotten. With the tape restored, the same tick is mid-range."""
    event = SimpleNamespace(symbol=symbol, side=Side(side), strike=strike)
    small_window_run = {"high": 333.0, "current": 330.0, "run": 0.10}
    post_restart_only = {detector._open_key(symbol, strike, Side(side)): (262.0, 262.0, 333.0)}
    now = _today(14, 9)

    with patch.object(detector, "recent_premium_run", return_value=small_window_run):
        detector.restore_session_extremes(post_restart_only, now=now)
        amnesia = post_peak_chase_blocked(event)

        _write_tape(tape, _morning_rip_tape(symbol, side, strike))
        scan = scan_session_extremes_from_tape(now=now)
        detector.restore_session_extremes(scan["extremes"], now=now)
        restored = post_peak_chase_blocked(event)

    assert amnesia == (True, "explosion_post_peak_chase_session")
    assert restored == (False, "")


@pytest.mark.parametrize(
    "symbol,side,strike",
    [("SENSEX", "CALL", 84400.0), ("NIFTY", "PUT", 25950.0)],
)
def test_true_session_top_still_blocked_after_restore_ce_pe(tape, symbol, side, strike):
    """Restore must not weaken the guard: buying near the real (morning) peak still blocks."""
    event = SimpleNamespace(symbol=symbol, side=Side(side), strike=strike)
    _write_tape(tape, _morning_rip_tape(symbol, side, strike))
    now = _today(13, 53)
    scan = scan_session_extremes_from_tape(now=now)
    detector.restore_session_extremes(scan["extremes"], now=now)
    near_top = {"high": 720.0, "current": 700.0, "run": 0.05}

    with patch.object(detector, "recent_premium_run", return_value=near_top):
        assert post_peak_chase_blocked(event) == (True, "explosion_post_peak_chase_session")


@pytest.mark.parametrize("side", ["CALL", "PUT"])
def test_restore_is_merge_only_never_raises_low_or_lowers_peak(tape, side):
    key = detector._open_key("NIFTY", 26000.0, Side(side))
    now = _today(12, 0)
    detector._roll_session(now)
    detector._session_open[key] = 90.0
    detector._session_low[key] = 80.0
    detector._session_peak[key] = 400.0

    changed = detector.restore_session_extremes({key: (120.0, 100.0, 300.0)}, now=now)

    assert changed == 0
    assert detector._session_open[key] == 90.0
    assert detector._session_low[key] == 80.0
    assert detector._session_peak[key] == 400.0


@pytest.mark.parametrize("side", ["CALL", "PUT"])
def test_micro_prints_never_seed_restored_baseline(tape, side):
    start = _today(9, 15)
    _write_tape(
        tape,
        [
            (start, [_contract("NIFTY", side, 22850.0, 1.15)]),
            (start + timedelta(minutes=1), [_contract("NIFTY", side, 22850.0, 0.4)]),
            (start + timedelta(minutes=2), [_contract("NIFTY", side, 25950.0, 2.0)]),
            (start + timedelta(minutes=3), [_contract("NIFTY", side, 25950.0, 40.0)]),
            (start + timedelta(minutes=4), [_contract("NIFTY", side, 25950.0, 55.0)]),
        ],
    )
    scan = scan_session_extremes_from_tape(now=_today(10, 0))

    assert detector._open_key("NIFTY", 22850.0, Side(side)) not in scan["extremes"]
    assert scan["extremes"][detector._open_key("NIFTY", 25950.0, Side(side))] == (
        40.0,
        40.0,
        55.0,
    )


def test_other_day_and_future_rows_ignored_missing_tape_is_noop(tape):
    assert scan_session_extremes_from_tape(now=_today(10, 0))["extremes"] == {}

    now = _today(11, 0)
    _write_tape(
        tape,
        [
            (now - timedelta(days=1), [_contract("SENSEX", "CALL", 84400.0, 10.0)]),
            (now - timedelta(minutes=30), [_contract("SENSEX", "CALL", 84400.0, 200.0)]),
            (now + timedelta(minutes=5), [_contract("SENSEX", "CALL", 84400.0, 900.0)]),
            (now - timedelta(days=1), [_contract("SENSEX", "PUT", 84400.0, 10.0)]),
            (now - timedelta(minutes=30), [_contract("SENSEX", "PUT", 84400.0, 150.0)]),
            (now + timedelta(minutes=5), [_contract("SENSEX", "PUT", 84400.0, 700.0)]),
        ],
    )
    scan = scan_session_extremes_from_tape(now=now)

    assert scan["extremes"] == {
        detector._open_key("SENSEX", 84400.0, Side.CALL): (200.0, 200.0, 200.0),
        detector._open_key("SENSEX", 84400.0, Side.PUT): (150.0, 150.0, 150.0),
    }


def test_startup_hook_restores_and_respects_flag(tape, monkeypatch):
    from app.main import _restore_session_extremes_on_startup

    _write_tape(tape, _morning_rip_tape("SENSEX", "CALL", 84400.0))
    # The hook scans "up to now"; pin now after the tape so the test does not depend on
    # the wall clock (it failed when run before 09:15 IST — the tape was in the future).
    real_scan = radar_learning.scan_session_extremes_from_tape
    monkeypatch.setattr(
        radar_learning,
        "scan_session_extremes_from_tape",
        lambda *a, **k: real_scan(*a, **{"now": _today(13, 53), **k}),
    )
    off = asyncio.run(
        _restore_session_extremes_on_startup(
            SimpleNamespace(session_extremes_restore_on_startup_enabled=False)
        )
    )
    assert off == {"enabled": False}
    assert detector.get_session_peak_premium("SENSEX", 84400.0, Side.CALL) == 0.0

    on = asyncio.run(
        _restore_session_extremes_on_startup(
            SimpleNamespace(
                session_extremes_restore_on_startup_enabled=True,
                session_extremes_restore_timeout_seconds=30.0,
            )
        )
    )
    assert on["enabled"] is True
    assert on["restoredCount"] == 1
    assert detector.get_session_peak_premium("SENSEX", 84400.0, Side.CALL) == 735.65


def test_startup_hook_timeout_is_non_fatal(tape):
    from app.main import _restore_session_extremes_on_startup

    async def _slow(coro, *_a, **_k):
        coro.close()
        raise asyncio.TimeoutError

    with patch("app.main.asyncio.wait_for", side_effect=_slow):
        out = asyncio.run(
            _restore_session_extremes_on_startup(
                SimpleNamespace(
                    session_extremes_restore_on_startup_enabled=True,
                    session_extremes_restore_timeout_seconds=0.01,
                )
            )
        )
    assert out == {"enabled": True, "timedOut": True}


@pytest.mark.parametrize("side,strike", [("CALL", 25200), ("PUT", 25300)])
def test_restart_restores_run_off_low_in_tape_order(tape, side, strike):
    """Peak 250 at 09:50, crash to 25, lift to 31: after a restart the late rules must
    read 25 -> 31 (+24 %), not 25 -> 250 (Dec 29 25200 CE)."""
    rows = [
        (_today(9, 50), [_contract("NIFTY", side, strike, 250.0)]),
        (_today(11, 0), [_contract("NIFTY", side, strike, 25.0)]),
        (_today(11, 30), [_contract("NIFTY", side, strike, 31.0)]),
        (_today(11, 40), [_contract("NIFTY", side, strike, 29.0)]),
    ]
    _write_tape(tape, rows)
    scan = scan_session_extremes_from_tape(now=_today(12, 0))
    key = detector._open_key("NIFTY", float(strike), Side(side))
    assert scan["highAfterLow"][key] == 31.0
    detector.restore_session_extremes(scan["extremes"])
    merged = detector.restore_post_low_peaks(
        {k: (scan["extremes"][k][1], h) for k, h in scan["highAfterLow"].items()}
    )
    assert merged == 1
    since = detector.session_peak_move_since_low_pct("NIFTY", float(strike), Side(side))
    assert since == pytest.approx(24.0)
