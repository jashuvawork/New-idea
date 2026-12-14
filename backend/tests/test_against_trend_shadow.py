"""Against the index's day move, low in the day range — shadow only (CE + PE, hook isolation)."""

from __future__ import annotations

import json
import zipfile
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest

from app.engines import against_trend_shadow as at
from app.engines.against_trend_shadow import AgainstTrendShadow, evaluate, summarize, trade_view

IST = ZoneInfo("Asia/Kolkata")
OPEN_AT = datetime(2026, 12, 14, 13, 36, 58, tzinfo=IST)

# CALL against the day: NIFTY −0.5 % on the day, 32 % up from the low (Dec 14 shape).
CALL_AGAINST = {"open": 26000.0, "hi": 26020.0, "lo": 25800.0, "last": 25870.0}
# PUT mirror: index +0.5 % on the day, 32 % down from the high.
PUT_AGAINST = {"open": 26000.0, "hi": 26200.0, "lo": 25980.0, "last": 26130.0}
# Against the open but in the better half of the range (gap day) — not skipped.
CALL_AGAINST_UPPER = {"open": 26200.0, "hi": 26220.0, "lo": 25900.0, "last": 26090.0}
PUT_AGAINST_UPPER = {"open": 25800.0, "hi": 26100.0, "lo": 25780.0, "last": 25910.0}
# With the trade: CALL near the day high / PUT near the day low.
CALL_WITH = {"open": 25900.0, "hi": 26050.0, "lo": 25880.0, "last": 26040.0}
PUT_WITH = {"open": 26100.0, "hi": 26120.0, "lo": 25950.0, "last": 25960.0}

AGAINST = {"CALL": CALL_AGAINST, "PUT": PUT_AGAINST}
AGAINST_UPPER = {"CALL": CALL_AGAINST_UPPER, "PUT": PUT_AGAINST_UPPER}
WITH = {"CALL": CALL_WITH, "PUT": PUT_WITH}
SIDES = ["CALL", "PUT"]


def _trade(side, *, closed=True, pnl=-1898.0, opened=OPEN_AT):
    return {
        "id": f"t-{side}",
        "symbol": "NIFTY",
        "side": side,
        "strike": 25750.0,
        "entryPremium": 180.05,
        "lots": 1,
        "openedAt": opened.isoformat(),
        "closedAt": (opened + timedelta(minutes=20)).isoformat() if closed else None,
        "exitReason": "adaptive_stop_loss" if closed else None,
        "pnlPoints": pnl / 65.0,
        "pnlInr": pnl,
    }


# ------------------------------------------------------------------ evaluate


@pytest.mark.parametrize("side", SIDES)
def test_against_the_day_and_low_in_range_would_skip(side):
    out = evaluate(side, AGAINST[side])
    assert out["indexMovePct"] == pytest.approx(-0.5, abs=0.01)
    assert out["positionPct"] == pytest.approx(31.8, abs=0.1)
    assert out["wouldSkip"] is True and out["notEligibleReason"] is None


@pytest.mark.parametrize("side", SIDES)
def test_against_the_open_but_upper_half_is_kept(side):
    out = evaluate(side, AGAINST_UPPER[side])
    assert out["indexMovePct"] <= -0.3
    assert out["positionPct"] >= 50
    assert out["wouldSkip"] is False


@pytest.mark.parametrize("side", SIDES)
def test_with_the_day_is_kept(side):
    out = evaluate(side, WITH[side])
    assert out["indexMovePct"] > 0 and out["positionPct"] > 90
    assert out["wouldSkip"] is False


@pytest.mark.parametrize("side", SIDES)
def test_small_move_against_is_kept(side):
    sign = 1 if side == "CALL" else -1
    sess = {"open": 26000.0, "hi": 26100.0, "lo": 25900.0, "last": 26000.0 - sign * 20.0}
    out = evaluate(side, sess)  # −0.08 %, 40 % of range
    assert out["positionPct"] < 50 and out["wouldSkip"] is False


def test_missing_index_session_is_not_scored():
    assert evaluate("CALL", {})["notEligibleReason"] == "no_index_session"
    flat = {"open": 26000.0, "hi": 26000.0, "lo": 26000.0, "last": 26000.0}
    assert evaluate("PUT", flat)["notEligibleReason"] == "no_index_session"


# ------------------------------------------------------------------ tracker


@pytest.mark.parametrize("side", SIDES)
def test_row_emitted_once_after_close_with_skip_delta(side):
    sh = AgainstTrendShadow()
    reader = lambda sym: AGAINST[side]  # noqa: E731
    open_tr = _trade(side, closed=False)
    assert sh.observe(OPEN_AT + timedelta(seconds=5), reader, [open_tr], []) == []
    rows = sh.observe(OPEN_AT + timedelta(minutes=21), reader, [], [_trade(side)])
    assert len(rows) == 1
    r = rows[0]
    assert r["event"] == "AGAINST_TREND_SHADOW" and r["side"] == side
    assert r["wouldSkip"] is True and r["eligible"] is True
    assert r["actual"]["inr"] == -1898.0 and r["deltaInr"] == 1898.0
    # scored at entry: a later index move must not change the stored reading
    assert sh.observe(OPEN_AT + timedelta(minutes=30), lambda s: WITH[side], [], [_trade(side)]) == []


@pytest.mark.parametrize("side", SIDES)
def test_kept_trade_has_zero_delta(side):
    sh = AgainstTrendShadow()
    rows = sh.observe(OPEN_AT + timedelta(minutes=21), lambda s: WITH[side], [], [])
    assert rows == []
    sh2 = AgainstTrendShadow()
    sh2.observe(OPEN_AT + timedelta(seconds=3), lambda s: WITH[side], [_trade(side, closed=False)], [])
    rows = sh2.observe(OPEN_AT + timedelta(minutes=21), lambda s: WITH[side], [], [_trade(side, pnl=2500.0)])
    assert rows[0]["wouldSkip"] is False and rows[0]["deltaInr"] == 0.0


def test_trade_first_seen_late_is_not_scored():
    sh = AgainstTrendShadow()
    rows = sh.observe(OPEN_AT + timedelta(minutes=21), lambda s: CALL_AGAINST, [], [_trade("CALL")])
    assert rows[0]["eligible"] is False and rows[0]["notEligibleReason"] == "seen_late"
    assert rows[0]["wouldSkip"] is False and rows[0]["deltaInr"] == 0.0


def test_reader_error_is_not_scored_and_does_not_raise():
    def boom(sym):
        raise RuntimeError("no quote")

    sh = AgainstTrendShadow()
    sh.observe(OPEN_AT + timedelta(seconds=2), boom, [_trade("PUT", closed=False)], [])
    rows = sh.observe(OPEN_AT + timedelta(minutes=21), boom, [], [_trade("PUT")])
    assert rows[0]["notEligibleReason"] == "no_index_session"


def test_new_day_resets():
    sh = AgainstTrendShadow()
    sh.observe(OPEN_AT, lambda s: CALL_AGAINST, [_trade("CALL", closed=False)], [])
    nxt = OPEN_AT + timedelta(days=1)
    assert sh.observe(nxt, lambda s: CALL_AGAINST, [], [_trade("CALL")]) == []  # yesterday's trade


def test_trade_view_reads_paper_trade_fields():
    obj = SimpleNamespace(
        id="x1", symbol="sensex", side=SimpleNamespace(value="PUT"), strike=84000,
        entryPremium=150.0, lots=2, openedAt=OPEN_AT, closedAt=None, exitReason=None,
        pnlPoints=0.0, pnlInr=0.0,
    )
    v = trade_view(obj)
    assert v["symbol"] == "SENSEX" and v["side"] == "PUT" and v["lots"] == 2


def test_summary_counts_ce_pe_and_dedupes():
    rows = [
        {"event": "AGAINST_TREND_SHADOW", "tradeId": "a", "side": "CALL", "eligible": True,
         "wouldSkip": True, "actual": {"inr": -1898.0}, "deltaInr": 1898.0},
        {"event": "AGAINST_TREND_SHADOW", "tradeId": "a", "side": "CALL", "eligible": True,
         "wouldSkip": True, "actual": {"inr": -1898.0}, "deltaInr": 1898.0},
        {"event": "AGAINST_TREND_SHADOW", "tradeId": "b", "side": "PUT", "eligible": True,
         "wouldSkip": True, "actual": {"inr": 3000.0}, "deltaInr": -3000.0},
        {"event": "AGAINST_TREND_SHADOW", "tradeId": "c", "side": "PUT", "eligible": True,
         "wouldSkip": False, "actual": {"inr": 500.0}, "deltaInr": 0.0},
        {"event": "AGAINST_TREND_SHADOW", "tradeId": "d", "side": "CALL", "eligible": False,
         "notEligibleReason": "seen_late", "wouldSkip": False, "deltaInr": 0.0},
    ]
    s = summarize(rows)
    assert s["trades"] == 4 and s["scored"] == 3 and s["wouldSkip"] == 2
    assert s["wouldSkipCall"] == 1 and s["wouldSkipPut"] == 1
    assert s["skippedActualInr"] == 1102.0 and s["deltaInr"] == -1102.0
    assert s["better"] == 1 and s["worse"] == 1
    assert s["notEligible"] == {"seen_late": 1}


# ------------------------------------------------------------------ live hook


def _settings(tmp_path, **kw):
    base = dict(trade_store_dir=str(tmp_path), radar_archive_dir="", against_trend_shadow_enabled=True)
    base.update(kw)
    return SimpleNamespace(**base)


def _hook(tmp_path, settings, state, side="CALL"):
    from app.services import radar_learning

    at._live = None
    open_tr = _trade(side, closed=False)
    closed_tr = _trade(side)
    with patch("app.services.radar_learning.get_settings", return_value=settings), patch(
        "app.services.radar_archive.get_settings", return_value=settings
    ), patch("app.config.get_settings", return_value=settings), patch(
        "app.engines.auto_trader.get_state", return_value=state
    ), patch(
        "app.engines.index_tick_helpers.resolve_index_session",
        return_value=AGAINST[side],
    ):
        for sec in range(0, 25 * 60, 30):
            now = OPEN_AT + timedelta(seconds=sec)
            done = sec >= 20 * 60
            state.openPaperTrades = [] if done else [open_tr]
            state.closedPaperTrades = [closed_tr] if done else []
            radar_learning._observe_against_trend_shadow(now, "2026-12-14", {"NIFTY": object()})
        return radar_learning.shadow_against_trend_path("2026-12-14")


@pytest.mark.parametrize("side", SIDES)
def test_live_hook_writes_only_its_own_file_and_never_mutates_state(tmp_path, side):
    state = SimpleNamespace(openPaperTrades=[], closedPaperTrades=[])
    path = _hook(tmp_path, _settings(tmp_path), state, side)
    rows = [json.loads(x) for x in path.read_text().splitlines()]
    assert len(rows) == 1 and rows[0]["event"] == "AGAINST_TREND_SHADOW"
    assert rows[0]["side"] == side and rows[0]["wouldSkip"] is True
    assert state.closedPaperTrades[0]["exitReason"] == "adaptive_stop_loss"  # untouched
    assert state.closedPaperTrades[0]["pnlInr"] == -1898.0


def test_live_hook_disabled_writes_nothing(tmp_path):
    state = SimpleNamespace(openPaperTrades=[], closedPaperTrades=[])
    s = _settings(tmp_path, against_trend_shadow_enabled=False)
    assert not _hook(tmp_path, s, state).exists()


def test_live_hook_swallows_errors(tmp_path):
    state = SimpleNamespace(openPaperTrades=[], closedPaperTrades=[])
    with patch.object(at, "observe_tape_batch", side_effect=RuntimeError("boom")):
        assert not _hook(tmp_path, _settings(tmp_path), state).exists()


def test_read_against_trend_shadow_falls_back_to_zip(tmp_path):
    from app.services import radar_learning

    s = _settings(tmp_path)
    with patch("app.services.radar_learning.get_settings", return_value=s), patch(
        "app.services.radar_archive.get_settings", return_value=s
    ):
        from app.services.radar_archive import archive_path

        zp = archive_path("2026-12-14")
        zp.parent.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(zp, "w") as z:
            z.writestr("shadow_against_trend.jsonl", json.dumps({"event": "AGAINST_TREND_SHADOW"}) + "\n")
        assert radar_learning.read_against_trend_shadow("2026-12-14") == [
            {"event": "AGAINST_TREND_SHADOW"}
        ]


def test_telemetry_file_is_bundled_and_purged_with_the_session():
    from app.services import radar_learning

    names = [p.name for p in radar_learning.session_telemetry_paths("2026-12-14")]
    assert "2026-12-14.shadow_against_trend.jsonl" in names


def test_default_settings_enable_shadow_and_status_flag():
    from app.config import Settings
    from app.routers.health import _against_trend_shadow_status

    assert Settings().against_trend_shadow_enabled is True
    s = _against_trend_shadow_status()
    assert s["enabled"] is True and s["shadowOnly"] is True
    assert s["minAgainstPct"] == 0.3 and s["maxPositionPct"] == 50.0
