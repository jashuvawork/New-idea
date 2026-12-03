"""WIDE trail shadow — replacement exit that follows the option past the real exit (CE + PE)."""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest

from app.engines import shadow_exit as sx
from app.engines.shadow_exit import WideTrailShadow, summarize, summarize_wide

IST = ZoneInfo("Asia/Kolkata")
DAY = datetime(2026, 12, 3, 9, 15, 0, tzinfo=IST)
SIDES = [("SENSEX", "PUT", 83500.0), ("NIFTY", "CALL", 25650.0)]


def _trade(sym, side, strike, entry, opened, closed, pnl, reason, stop=30.0):
    return {
        "id": f"{sym}-{side}", "symbol": sym, "side": side, "strike": strike,
        "entryPremium": entry, "openedAt": opened.isoformat(), "closedAt": closed.isoformat(),
        "pnlPoints": pnl, "exitReason": reason, "stopPoints": stop,
    }


def _run(trade, path, start, end, step=10):
    """path(seconds since openedAt) -> premium. Trade is visible from openedAt on (open until
    closedAt, then closed) like the live state lists. Returns rows incl. a final flush."""
    eng = WideTrailShadow()
    key = f"{trade['symbol']}:{trade['side']}:{trade['strike']:g}"
    opened, closed = datetime.fromisoformat(trade["openedAt"]), datetime.fromisoformat(trade["closedAt"])
    rows = []
    t = start
    while t <= end:
        open_t = [trade] if opened <= t < closed else []
        closed_t = [trade] if t >= closed else []
        rows += eng.observe(t, [{"key": key, "premium": path((t - opened).total_seconds())}], open_t, closed_t)
        t += timedelta(seconds=step)
    return rows + eng.flush()


def _dec03(s):
    """Dec 03 shape: 165 → 290 (10 min) → 227 (20 min) → 436 (45 min), then fade to 200."""
    pts = [(0, 165), (600, 290), (1200, 227), (2700, 436), (4500, 200)]
    for (a, pa), (b, pb) in zip(pts, pts[1:]):
        if s <= b:
            return pa + (pb - pa) * (s - a) / (b - a)
    return 200.0


@pytest.mark.parametrize("sym,side,strike", SIDES)
def test_runner_held_past_the_real_exit(sym, side, strike):
    op = DAY.replace(hour=11, minute=30)
    # real trade trailed out at the 227 dip (+62)
    tr = _trade(sym, side, strike, 165.0, op, op + timedelta(seconds=1200), 62.0, "trail_stop")
    rows = _run(tr, _dec03, op, op + timedelta(seconds=4600))
    assert len(rows) == 1
    r = rows[0]
    assert r["event"] == "SHADOW_WIDE_EXIT_COMPARE" and r["lane"] == "wide_trail"
    # 227 dip stays above 165 + ⅓·125 ≈ 207; exits on the fade below 165 + ⅓·271 ≈ 255
    assert r["shadow"]["reason"] == "wide_trail"
    assert r["shadow"]["peakPremium"] == pytest.approx(436.0, abs=1)
    assert 85 < r["shadow"]["pts"] < 95
    assert r["actual"]["pts"] == 62.0 and r["deltaPts"] > 20


@pytest.mark.parametrize("sym,side,strike", SIDES)
def test_planned_stop_before_arming(sym, side, strike):
    op = DAY.replace(hour=10)
    tr = _trade(sym, side, strike, 200.0, op, op + timedelta(seconds=300), -30.0, "adaptive_stop_loss")
    rows = _run(tr, lambda s: 200 - s / 10, op, op + timedelta(seconds=900))
    assert rows[0]["shadow"]["reason"] == "planned_stop"
    assert rows[0]["shadow"]["pts"] == pytest.approx(-31.0, abs=1.5)


@pytest.mark.parametrize("sym,side,strike", SIDES)
def test_time_limit(sym, side, strike):
    op = DAY.replace(hour=10)
    tr = _trade(sym, side, strike, 200.0, op, op + timedelta(seconds=600), 5.0, "time_exit")
    rows = _run(tr, lambda s: 210.0, op, op + timedelta(seconds=6000), step=60)
    assert rows[0]["shadow"]["reason"] == "time_limit"
    assert rows[0]["shadow"]["at"].startswith((op + timedelta(seconds=5400)).isoformat()[:16])


@pytest.mark.parametrize("sym,side,strike", SIDES)
def test_session_flat_at_1515(sym, side, strike):
    op = DAY.replace(hour=14, minute=50)
    tr = _trade(sym, side, strike, 200.0, op, op + timedelta(seconds=300), 2.0, "time_exit")
    rows = _run(tr, lambda s: 205.0, op, DAY.replace(hour=15, minute=30), step=60)
    assert rows[0]["shadow"]["reason"] == "session_flat"
    assert rows[0]["shadow"]["at"][11:16] == "15:15"


def test_flush_uses_last_price_when_tape_ends():
    op = DAY.replace(hour=10)
    tr = _trade("NIFTY", "CALL", 25650.0, 100.0, op, op + timedelta(seconds=60), 3.0, "manual")
    rows = _run(tr, lambda s: 104.0, op, op + timedelta(seconds=120))
    assert rows[0]["shadow"]["reason"] == "no_tape_last_price"


def test_summary_has_wide_section():
    rows = [
        {"event": "SHADOW_WIDE_EXIT_COMPARE", "deltaPts": 25.0, "shadow": {"pts": 87.0, "reason": "wide_trail"},
         "actual": {"pts": 62.0}},
        {"event": "SHADOW_WIDE_EXIT_COMPARE", "deltaPts": -4.0, "shadow": {"pts": -34.0, "reason": "planned_stop"},
         "actual": {"pts": -30.0}},
    ]
    w = summarize_wide(rows)
    assert w["trades"] == 2 and w["better"] == 1 and w["worse"] == 1 and w["deltaPtsTotal"] == 21.0
    assert w["exitReasons"] == {"planned_stop": 1, "wide_trail": 1}
    s = summarize(rows)
    assert s["trades"] == 0 and s["wideTrail"]["trades"] == 2


# ------------------------------------------------------------------ live hook


def _hook(tmp_path, settings):
    from app.services import radar_learning

    sx._live = None
    sx._live_wide = None
    op = DAY.replace(hour=11, minute=30)
    tr = _trade("SENSEX", "PUT", 83500.0, 165.0, op, op + timedelta(seconds=1200), 62.0, "trail_stop")
    state = SimpleNamespace(openPaperTrades=[], closedPaperTrades=[])
    with patch("app.services.radar_learning.get_settings", return_value=settings), patch(
        "app.services.radar_archive.get_settings", return_value=settings
    ), patch("app.config.get_settings", return_value=settings), patch(
        "app.engines.auto_trader.get_state", return_value=state
    ):
        t = op
        while t <= op + timedelta(seconds=4600):
            closed = datetime.fromisoformat(tr["closedAt"])
            state.openPaperTrades = [tr] if t < closed else []
            state.closedPaperTrades = [tr] if t >= closed else []
            p = _dec03((t - op).total_seconds())
            radar_learning._observe_shadow_exit(t, "2026-12-03", [{"key": "SENSEX:PUT:83500", "premium": p}])
            t += timedelta(seconds=10)
        assert state.closedPaperTrades[0]["exitReason"] == "trail_stop"  # never mutated
        return radar_learning.shadow_exit_path("2026-12-03")


def test_live_hook_writes_wide_rows(tmp_path):
    s = SimpleNamespace(trade_store_dir=str(tmp_path), radar_archive_dir="",
                        shadow_exit_enabled=False, shadow_wide_exit_enabled=True)
    rows = [json.loads(x) for x in _hook(tmp_path, s).read_text().splitlines()]
    assert [r["event"] for r in rows] == ["SHADOW_WIDE_EXIT_COMPARE"]
    assert rows[0]["shadow"]["reason"] == "wide_trail"


def test_live_hook_both_disabled_writes_nothing(tmp_path):
    s = SimpleNamespace(trade_store_dir=str(tmp_path), radar_archive_dir="",
                        shadow_exit_enabled=False, shadow_wide_exit_enabled=False)
    assert not _hook(tmp_path, s).exists()


def test_default_settings_enable_wide_shadow():
    from app.config import Settings

    assert Settings().shadow_wide_exit_enabled is True
