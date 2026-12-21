"""Pre-clock entry window (09:15 → 10:00) — shadow only (CE + PE paired, live-loop and tape hook isolation)."""

from __future__ import annotations

import json
import zipfile
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

import pytest

from app.engines import early_window_shadow as ew
from app.engines.early_window_shadow import EarlyWindowShadow, summarize

IST = ZoneInfo("Asia/Kolkata")
DAY = "2026-12-15"
PICK_AT = datetime(2026, 12, 15, 9, 46, 0, tzinfo=IST)
SIDES = ["CALL", "PUT"]
KEY = {"CALL": "NIFTY:CALL:25750", "PUT": "NIFTY:PUT:25750"}


def _pick(side, *, premium=120.0, budget=18000.0, lot_units=65):
    return {
        "key": KEY[side], "symbol": "NIFTY", "side": side, "strike": 25750.0,
        "premium": premium, "score": 88.0, "tier": "ELITE", "mode": "explosion",
        "momentType": "armed_base_launch", "lotUnits": lot_units, "budgetInr": budget,
    }


def _run(shadow, side, path, start=PICK_AT):
    """Feed (seconds-after-pick, premium) tape samples; return emitted rows."""
    rows = []
    for sec, prem in path:
        now = start + timedelta(seconds=sec)
        rows += shadow.observe(now, [{"key": KEY[side], "premium": prem}, {"key": "X", "premium": 9.0}])
    return rows


# ---------------------------------------------------------------- tape simulation


@pytest.mark.parametrize("side", SIDES)
def test_winner_trails_out_with_inr_after_slippage_and_charges(side):
    sh = EarlyWindowShadow()
    assert sh.note_pick(PICK_AT, _pick(side)) == []
    # peak 200 → floor min(120 + 80/3, 150) = 146.67; 145 trails out
    rows = _run(sh, side, [(5, 120.0), (60, 150.0), (120, 180.0), (180, 200.0), (240, 145.0)])
    assert len(rows) == 1
    r = rows[0]
    assert r["status"] == "closed" and r["side"] == side and r["exit"]["reason"] == "trail"
    assert r["entryPremium"] == 120.0 and r["fillPremium"] == pytest.approx(120.9)
    assert r["lots"] == 2  # 18000 // (120.9 * 65)
    expected = (145.0 * 0.995 - 120.9) * 130 - 160
    assert r["pnlInr"] == pytest.approx(expected, abs=0.01)
    assert r["exit"]["peakPct"] == pytest.approx(66.67, abs=0.01)


@pytest.mark.parametrize("side", SIDES)
def test_loser_hits_planned_stop(side):
    sh = EarlyWindowShadow()
    sh.note_pick(PICK_AT, _pick(side))
    rows = _run(sh, side, [(5, 120.0), (60, 110.0), (120, 99.0)])  # stop = 21.6 pts → 98.4
    assert rows == []
    rows = _run(sh, side, [(180, 98.0)])
    assert rows[0]["exit"]["reason"] == "planned_stop" and rows[0]["pnlInr"] < 0


@pytest.mark.parametrize("side", SIDES)
def test_held_position_goes_flat_at_15_15(side):
    sh = EarlyWindowShadow()
    sh.note_pick(PICK_AT, _pick(side))
    _run(sh, side, [(5, 120.0)])
    flat = datetime(2026, 12, 15, 15, 15, 5, tzinfo=IST)
    rows = sh.observe(flat, [{"key": KEY[side], "premium": 122.0}])
    assert rows[0]["exit"]["reason"] == "flat_15_15"


@pytest.mark.parametrize("side", SIDES)
def test_unaffordable_pick_logged_once_and_not_held(side):
    sh = EarlyWindowShadow()
    rows = sh.note_pick(PICK_AT, _pick(side, premium=300.0))  # 300 * 65 > 18k
    assert [r["status"] for r in rows] == ["unaffordable"] and rows[0]["lots"] == 0
    assert not sh.busy
    assert sh.note_pick(PICK_AT + timedelta(seconds=20), _pick(side, premium=300.0)) == []


@pytest.mark.parametrize("side", SIDES)
def test_pick_missing_from_tape_is_dropped_as_no_tape(side):
    sh = EarlyWindowShadow()
    sh.note_pick(PICK_AT, _pick(side))
    assert sh.observe(PICK_AT + timedelta(seconds=30), [{"key": "OTHER", "premium": 5.0}]) == []
    rows = sh.observe(PICK_AT + timedelta(seconds=90), [{"key": "OTHER", "premium": 5.0}])
    assert rows[0]["status"] == "no_tape" and not sh.busy


def test_scan_window_and_throttle():
    sh = EarlyWindowShadow()
    at = lambda h, m, s=0: datetime(2026, 12, 15, h, m, s, tzinfo=IST)  # noqa: E731
    assert not sh.want_scan(at(9, 14, 59), "10:00")
    assert sh.want_scan(at(9, 15), "10:00")
    assert not sh.want_scan(at(9, 15, 5), "10:00")  # throttled
    assert sh.want_scan(at(9, 15, 11), "10:00")
    assert not sh.want_scan(at(10, 0), "10:00")  # clock open: real book trades
    sh.note_pick(at(9, 50), _pick("CALL"))
    assert not sh.want_scan(at(9, 51), "10:00")  # one position at a time


def test_new_day_resets_open_position():
    sh = EarlyWindowShadow()
    sh.note_pick(PICK_AT, _pick("PUT"))
    _run(sh, "PUT", [(5, 120.0)])
    assert sh.busy
    nxt = PICK_AT + timedelta(days=1)
    assert sh.observe(nxt, [{"key": KEY["PUT"], "premium": 50.0}]) == [] and not sh.busy


def test_summary_counts_ce_pe():
    rows = [
        {"event": "EARLY_WINDOW_SHADOW", "status": "closed", "side": "CALL", "pnlInr": 3000.0},
        {"event": "EARLY_WINDOW_SHADOW", "status": "closed", "side": "PUT", "pnlInr": -2000.0},
        {"event": "EARLY_WINDOW_SHADOW", "status": "unaffordable", "side": "CALL", "pnlInr": 0.0},
        {"event": "EARLY_WINDOW_SHADOW", "status": "no_tape", "side": "PUT", "pnlInr": 0.0},
        {"event": "OTHER"},
    ]
    s = summarize(rows)
    assert s["picks"] == 4 and s["traded"] == 2
    assert s["tradedCall"] == 1 and s["tradedPut"] == 1
    assert s["wins"] == 1 and s["losses"] == 1 and s["pnlInr"] == 1000.0
    assert s["unaffordable"] == 1 and s["noTape"] == 1
    assert s["bestInr"] == 3000.0 and s["worstInr"] == -2000.0


# ---------------------------------------------------------------- live-loop scan


def _settings(tmp_path=None, **kw):
    base = dict(
        early_window_shadow_enabled=True, early_window_shadow_start_hm="09:45",
        entry_earliest_hour=10, entry_earliest_minute=0,
        trade_store_dir=str(tmp_path or "/tmp"), radar_archive_dir="",
    )
    base.update(kw)
    return SimpleNamespace(**base)


def _candidate(side, premium=120.0):
    return SimpleNamespace(
        symbol="NIFTY", side=SimpleNamespace(value=side), strike=25750.0, premium=premium,
        score=88.0, tier="ELITE", mode="explosion", alert={"momentType": "armed_base_launch"},
    )


def _scan(settings, side="CALL", *, now=PICK_AT, allowed=True, guard_ok=True, side_blocked=False,
          premium=120.0):
    finder = MagicMock(return_value=_candidate(side, premium))
    with patch("app.config.get_settings", return_value=settings), patch(
        "app.engines.trade_selector.find_best_entry", finder
    ), patch(
        "app.engines.open_setup_guards.validate_open_setup_entry",
        return_value=(guard_ok, "ok" if guard_ok else "open_guard", {}),
    ), patch(
        "app.engines.open_side_confirmation.open_side_confirmation",
        return_value=(side_blocked, "x", {}),
    ), patch(
        "app.engines.capital_allocator.get_capital_snapshot",
        return_value=SimpleNamespace(perTradeCapitalInr=18000.0),
    ), patch("app.engines.capital_allocator.lot_multiplier", return_value=65):
        rows = ew.scan_live(now, {"NIFTY": object()}, SimpleNamespace(), None,
                            entries_would_be_allowed=allowed)
    return rows, finder


@pytest.mark.parametrize("side", SIDES)
def test_scan_records_selector_pick_then_tape_fills_it(side):
    ew.reset_for_tests()
    s = _settings()
    rows, finder = _scan(s, side)
    assert rows == [] and finder.call_count == 1
    pend = ew._instance()._pending
    assert pend["key"] == KEY[side] and pend["side"] == side and pend["budgetInr"] == 18000.0
    with patch("app.config.get_settings", return_value=s):
        ew.observe_tape_batch(PICK_AT + timedelta(seconds=5), [{"key": KEY[side], "premium": 121.0}])
    assert ew._instance()._pos["entryPremium"] == 121.0
    ew.reset_for_tests()


@pytest.mark.parametrize("side", SIDES)
def test_scan_unaffordable_pick_returns_row(side):
    ew.reset_for_tests()
    rows, _ = _scan(_settings(), side, premium=400.0)
    assert rows[0]["status"] == "unaffordable" and rows[0]["side"] == side
    ew.reset_for_tests()


@pytest.mark.parametrize(
    "kw",
    [
        {"guard_ok": False},
        {"side_blocked": True},
        {"allowed": False},
        {"now": datetime(2026, 12, 15, 9, 40, tzinfo=IST)},
        {"now": datetime(2026, 12, 15, 10, 1, tzinfo=IST)},
    ],
)
def test_scan_skips_when_guards_block_or_outside_window(kw):
    ew.reset_for_tests()
    rows, _ = _scan(_settings(), "PUT", **kw)
    assert rows == [] and not ew._instance().busy
    ew.reset_for_tests()


def test_scan_disabled_never_calls_selector():
    ew.reset_for_tests()
    rows, finder = _scan(_settings(early_window_shadow_enabled=False))
    assert rows == [] and finder.call_count == 0
    ew.reset_for_tests()


def test_auto_trader_scan_swallows_errors_and_writes_rows(tmp_path):
    from app.engines import auto_trader
    from app.services import radar_learning

    s = _settings(tmp_path)
    with patch("app.services.radar_learning.get_settings", return_value=s), patch(
        "app.services.radar_archive.get_settings", return_value=s
    ):
        with patch.object(ew, "scan_live", side_effect=RuntimeError("boom")):
            auto_trader._early_window_shadow_scan({}, SimpleNamespace(), None, entries_would_be_allowed=True)
        today = datetime.now(IST).strftime("%Y-%m-%d")
        assert not radar_learning.shadow_early_window_path(today).exists()
        row = {"event": "EARLY_WINDOW_SHADOW", "status": "unaffordable", "key": KEY["CALL"]}
        with patch.object(ew, "scan_live", return_value=[row]):
            auto_trader._early_window_shadow_scan({}, SimpleNamespace(), None, entries_would_be_allowed=True)
        lines = radar_learning.shadow_early_window_path(today).read_text().splitlines()
        assert json.loads(lines[0])["status"] == "unaffordable"


# ---------------------------------------------------------------- tape hook + storage


@pytest.mark.parametrize("side", SIDES)
def test_tape_hook_writes_closed_row_to_its_own_file(tmp_path, side):
    from app.services import radar_learning

    ew.reset_for_tests()
    s = _settings(tmp_path)
    with patch("app.services.radar_learning.get_settings", return_value=s), patch(
        "app.services.radar_archive.get_settings", return_value=s
    ), patch("app.config.get_settings", return_value=s):
        ew._instance().note_pick(PICK_AT, _pick(side))
        for sec, prem in [(5, 120.0), (60, 98.0)]:
            radar_learning._observe_early_window_shadow(
                PICK_AT + timedelta(seconds=sec), DAY, [{"key": KEY[side], "premium": prem}],
            )
        rows = [json.loads(x) for x in radar_learning.shadow_early_window_path(DAY).read_text().splitlines()]
    assert len(rows) == 1 and rows[0]["side"] == side and rows[0]["exit"]["reason"] == "planned_stop"
    ew.reset_for_tests()


def test_tape_hook_swallows_errors(tmp_path):
    from app.services import radar_learning

    s = _settings(tmp_path)
    with patch("app.services.radar_learning.get_settings", return_value=s), patch(
        "app.services.radar_archive.get_settings", return_value=s
    ), patch.object(ew, "observe_tape_batch", side_effect=RuntimeError("boom")):
        radar_learning._observe_early_window_shadow(PICK_AT, DAY, [])
        assert not radar_learning.shadow_early_window_path(DAY).exists()


def test_read_falls_back_to_zip(tmp_path):
    from app.services import radar_learning

    s = _settings(tmp_path)
    with patch("app.services.radar_learning.get_settings", return_value=s), patch(
        "app.services.radar_archive.get_settings", return_value=s
    ):
        from app.services.radar_archive import archive_path

        zp = archive_path(DAY)
        zp.parent.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(zp, "w") as z:
            z.writestr("shadow_early_window.jsonl", json.dumps({"event": "EARLY_WINDOW_SHADOW"}) + "\n")
        assert radar_learning.read_early_window_shadow(DAY) == [{"event": "EARLY_WINDOW_SHADOW"}]


def test_telemetry_file_is_bundled_with_the_session():
    from app.services import radar_learning

    names = [p.name for p in radar_learning.session_telemetry_paths(DAY)]
    assert f"{DAY}.shadow_early_window.jsonl" in names


def test_default_settings_enable_shadow_and_status_flag():
    from app.config import Settings
    from app.routers.health import _early_window_shadow_status

    assert Settings().early_window_shadow_enabled is True
    assert Settings().early_window_shadow_start_hm == "09:15"
    assert Settings().early_window_shadow_with_day_only is True
    s = _early_window_shadow_status()
    assert s["enabled"] is True and s["shadowOnly"] is True and s["windowStart"] == "09:15"
    assert s["withDayOnly"] is True and s["withDayMinPosition"] == 0.70
    assert s["exitModel"] == "legacy"  # follows the live wide trailing exit (off by default since Dec 21)


# ---------------------------------------------------------------- Dec 16: 09:15 start, with-the-day tag, wide exit


def test_legacy_start_still_configurable():
    sh = EarlyWindowShadow(ew.EarlyWindowParams(start_hm="09:45"))
    at = lambda h, m: datetime(2026, 12, 15, h, m, tzinfo=IST)  # noqa: E731
    assert not sh.want_scan(at(9, 44), "10:00") and sh.want_scan(at(9, 45), "10:00")


def test_params_follow_live_wide_trail_and_with_day_settings():
    from app.config import Settings

    p = ew.params_from_settings(Settings(wide_trail_exit_enabled=True))
    assert (p.start_hm, p.trail_mode, p.wide_arm_pct, p.wide_giveback_pct, p.with_day_only) == (
        "09:15", "wide", 30.0, 25.0, True)
    # Live wide trail is off by default since Dec 21 -> the shadow follows the legacy trail.
    assert ew.params_from_settings(Settings()).trail_mode == "legacy"
    p2 = ew.params_from_settings(Settings(wide_trail_exit_enabled=False, early_window_shadow_with_day_only=False))
    assert p2.trail_mode == "legacy" and p2.with_day_only is False


WIDE = ew.EarlyWindowParams(trail_mode="wide")


@pytest.mark.parametrize("side", SIDES)
def test_wide_exit_holds_through_legacy_trail_and_exits_25pct_off_peak(side):
    # +25% (150) would arm the legacy trail; the wide trail waits for +30%, then exits 25% off the peak
    sh = EarlyWindowShadow(WIDE)
    sh.note_pick(PICK_AT, _pick(side))
    rows = _run(sh, side, [(5, 120.0), (60, 150.0), (120, 125.0), (180, 200.0), (240, 155.0), (300, 149.0)])
    assert len(rows) == 1
    r = rows[0]
    assert r["exit"]["reason"] == "trail" and r["exitModel"] == "wide"
    assert r["exit"]["premium"] == 149.0  # first print at/below 200 * 0.75 = 150
    assert r["window"] == "09:45-clock"


@pytest.mark.parametrize("side", SIDES)
def test_wide_exit_keeps_planned_stop_before_arming(side):
    sh = EarlyWindowShadow(WIDE)
    sh.note_pick(PICK_AT, _pick(side))
    rows = _run(sh, side, [(5, 120.0), (60, 140.0), (120, 98.0)])  # stop = 21.6 pts → 98.4
    assert rows[0]["exit"]["reason"] == "planned_stop"


def _scan_with_day(side, position, *, settings=None, now=PICK_AT):
    read = None if position is None else {
        "positionInDirection": position, "spot": 25800.0, "dayHigh": 25900.0, "dayLow": 25700.0,
        "dayRangePct": 0.775,
    }
    with patch("app.engines.index_lift_turn_guards.index_with_day_position", return_value=read):
        return _scan(settings or _settings(), side, now=now)


@pytest.mark.parametrize("side", SIDES)
def test_scan_follows_with_the_day_pick_and_tags_it(side):
    ew.reset_for_tests()
    early = datetime(2026, 12, 15, 9, 20, tzinfo=IST)
    rows, _ = _scan_with_day(side, 0.9, settings=_settings(early_window_shadow_start_hm="09:15"), now=early)
    assert rows == []
    pend = ew._instance()._pending
    assert pend["side"] == side
    assert pend["withDay"]["passes"] is True and pend["withDay"]["positionInDirection"] == 0.9
    assert pend["withDay"]["dayRangePct"] == 0.775
    ew.reset_for_tests()


@pytest.mark.parametrize("side", SIDES)
def test_scan_logs_not_with_day_pick_throttled_and_never_holds(side):
    ew.reset_for_tests()
    rows, _ = _scan_with_day(side, 0.4)
    assert len(rows) == 1
    r = rows[0]
    assert r["status"] == "not_with_day" and r["side"] == side and r["lots"] == 0
    assert r["withDay"]["passes"] is False and r["withDay"]["positionInDirection"] == 0.4
    assert not ew._instance().busy
    rows2, _ = _scan_with_day(side, 0.4, now=PICK_AT + timedelta(seconds=30))
    assert rows2 == []  # same contract within 5 minutes: not logged again
    rows3, _ = _scan_with_day(side, 0.4, now=PICK_AT + timedelta(seconds=301))
    assert len(rows3) == 1
    ew.reset_for_tests()


@pytest.mark.parametrize("side", SIDES)
def test_scan_follows_any_pick_when_with_day_only_off(side):
    ew.reset_for_tests()
    rows, _ = _scan_with_day(side, 0.4, settings=_settings(early_window_shadow_with_day_only=False))
    assert rows == [] and ew._instance()._pending["withDay"]["passes"] is False
    ew.reset_for_tests()


@pytest.mark.parametrize("side", SIDES)
def test_scan_unknown_position_fails_open_like_live_gate(side):
    ew.reset_for_tests()
    rows, _ = _scan_with_day(side, None)
    assert rows == []
    tag = ew._instance()._pending["withDay"]
    assert tag["passes"] is True and tag["known"] is False
    ew.reset_for_tests()


def test_summary_splits_open_window_and_counts_not_with_day():
    rows = [
        {"event": "EARLY_WINDOW_SHADOW", "status": "closed", "side": "CALL", "pnlInr": 3000.0, "window": "09:15-09:45"},
        {"event": "EARLY_WINDOW_SHADOW", "status": "closed", "side": "PUT", "pnlInr": -1000.0, "window": "09:45-clock"},
        {"event": "EARLY_WINDOW_SHADOW", "status": "not_with_day", "side": "PUT", "pnlInr": 0.0, "window": "09:15-09:45"},
    ]
    s = summarize(rows)
    assert s["notWithDay"] == 1 and s["traded"] == 2
    assert s["byWindow"]["09:15-09:45"] == {"traded": 1, "wins": 1, "pnlInr": 3000.0}
    assert s["byWindow"]["09:45-clock"] == {"traded": 1, "wins": 0, "pnlInr": -1000.0}


@pytest.mark.parametrize(
    "side,last,expected",
    [("CALL", 25980.0, 0.9), ("PUT", 25820.0, 0.9), ("CALL", 25870.0, 0.35), ("PUT", 25930.0, 0.35)],
)
def test_index_with_day_position_ce_pe_mirror(monkeypatch, side, last, expected):
    from app.engines import index_tick_helpers
    from app.engines.index_lift_turn_guards import index_with_day_position

    monkeypatch.setattr(index_tick_helpers, "resolve_index_session",
                        lambda symbol, snap=None: {"hi": 26000.0, "lo": 25800.0, "last": last})
    r = index_with_day_position("NIFTY", side, SimpleNamespace(symbol="NIFTY"))
    assert r["positionInDirection"] == pytest.approx(expected)
    assert r["dayRangePct"] == pytest.approx(200 / last * 100, abs=1e-3)


def test_index_with_day_position_unknown_session_is_none(monkeypatch):
    from app.engines import index_tick_helpers
    from app.engines.index_lift_turn_guards import index_with_day_position

    monkeypatch.setattr(index_tick_helpers, "resolve_index_session",
                        lambda symbol, snap=None: {"hi": 0.0, "lo": 0.0, "last": 0.0})
    assert index_with_day_position("NIFTY", "CALL", SimpleNamespace(symbol="NIFTY")) is None
