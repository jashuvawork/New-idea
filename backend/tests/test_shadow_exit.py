"""Context-aware exit — shadow only (RANGE / LATE / FRESH, CE + PE, hook isolation)."""

from __future__ import annotations

import json
import zipfile
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest

from app.engines import shadow_exit as sx
from app.engines.shadow_exit import ShadowExit, summarize, trade_view

IST = ZoneInfo("Asia/Kolkata")
DAY = datetime(2026, 12, 3, 9, 15, 0, tzinfo=IST)


def _trade(side, entry, opened, *, stop=27.85, closed=None, pnl=0.0, reason=None, tid="t1"):
    return {
        "id": tid, "symbol": "NIFTY", "side": side, "strike": 25550.0,
        "entryPremium": entry, "openedAt": opened, "closedAt": closed,
        "pnlPoints": pnl, "exitReason": reason, "stopPoints": stop,
    }


def _run(side, path, trade, *, step=15):
    """path(i_seconds_from_09:15) -> premium for the trade's key; returns compare rows."""
    key = f"NIFTY:{side}:25550"
    eng = ShadowExit()
    rows = []
    t_end = int((datetime.fromisoformat(trade["closedAt"]) - DAY).total_seconds())
    for i in range(0, t_end + step, step):
        now = DAY + timedelta(seconds=i)
        opened = datetime.fromisoformat(trade["openedAt"])
        closed = datetime.fromisoformat(trade["closedAt"])
        open_t = [trade] if opened <= now < closed else []
        closed_t = [trade] if now >= closed else []
        rows += eng.observe(now, [{"key": key, "premium": path(i)}], open_t, closed_t)
    return rows


def _iso(h, m):
    return DAY.replace(hour=h, minute=m).isoformat()


def _range_day(i):
    """Morning run 60 -> 200 by 10:15, then a 130-165 afternoon range (Dec 02 shape)."""
    if i <= 3600:
        return 60 + 140 * i / 3600
    if i <= 7200:
        return 200 - 50 * (i - 3600) / 3600  # fade to 150 by 11:15
    return 150 + (15 if (i // 900) % 2 else -15)  # range 135-165


@pytest.mark.parametrize("side", ["CALL", "PUT"])
def test_range_context_takes_profit_at_range_top(side):
    trade = _trade(side, 140.0, _iso(12, 0), closed=_iso(15, 0), pnl=-10.0, reason="adaptive_stop_loss")
    rows = _run(side, _range_day, trade)
    assert len(rows) == 1
    r = rows[0]
    assert r["mode"] == "RANGE"
    assert r["shadow"]["reason"] == "range_top_tp"
    assert r["shadow"]["pts"] > 0 > r["actual"]["pts"]
    assert r["deltaPts"] > 0


@pytest.mark.parametrize("side", ["CALL", "PUT"])
def test_fresh_context_never_changes_the_exit(side):
    flat_then_up = lambda i: 100 + max(0, i - 3600) / 60  # quiet morning, slow climb
    trade = _trade(side, 100.0, _iso(10, 15), closed=_iso(11, 0), pnl=12.0, reason="explosion_tp_rung_floor")
    rows = _run(side, flat_then_up, trade)
    assert rows[0]["mode"] == "FRESH"
    assert rows[0]["deltaPts"] == 0
    assert rows[0]["shadow"]["reason"].startswith("same_as_actual")


def test_late_context_target_and_planned_stop():
    run_up = lambda i: 50 + 150 * min(i, 3600) / 3600 + (25 if i > 3700 else 0)  # +10% after entry
    trade = _trade("CALL", 200.0, _iso(10, 16), closed=_iso(11, 30), pnl=-30.0, reason="adaptive_stop_loss")
    r = _run("CALL", run_up, trade)[0]
    assert r["mode"] == "LATE" and r["shadow"]["reason"] == "late_tp"

    collapse = lambda i: 50 + 150 * min(i, 3600) / 3600 if i < 3700 else 150.0
    trade = _trade("CALL", 200.0, _iso(10, 16), closed=_iso(11, 30), pnl=-55.0, reason="adaptive_stop_loss", stop=30.0)
    r = _run("CALL", collapse, trade)[0]
    assert r["shadow"]["reason"] == "planned_stop"


def test_shadow_only_adds_exits_real_exit_first_wins():
    """If the real exit happens before the shadow trigger, the shadow equals the actual."""
    # 12:15-12:20 sits at the 135 range floor: no shadow trigger before the real exit.
    trade = _trade("CALL", 140.0, _iso(12, 15), closed=_iso(12, 20), pnl=-3.0, reason="adaptive_stop_loss")
    r = _run("CALL", _range_day, trade)[0]
    assert r["shadow"]["reason"] == "same_as_actual:adaptive_stop_loss" and r["deltaPts"] == 0


def test_summary_and_trade_view():
    pt = SimpleNamespace(
        id="x", symbol="SENSEX", side=SimpleNamespace(value="PUT"), strike=83600.0,
        entryPremium=429.4, openedAt=DAY, closedAt=None, status="OPEN", exitReason=None,
        pnlPoints=0.0, currentPremium=420.0, entryContext={"exitPlan": {"stopPoints": 40.0}},
    )
    v = trade_view(pt)
    assert v["side"] == "PUT" and v["stopPoints"] == 40.0 and sx.trade_key(v) == "SENSEX:PUT:83600"
    s = summarize([{"event": "SHADOW_EXIT_COMPARE", "mode": "RANGE", "deltaPts": 5.0}])
    assert s["byMode"]["RANGE"]["better"] == 1 and s["deltaPtsTotal"] == 5.0


# ------------------------------------------------------------------ live hook


def _settings(tmp_path, **kw):
    return SimpleNamespace(trade_store_dir=str(tmp_path), radar_archive_dir="", shadow_exit_enabled=True, **kw)


def _hook(tmp_path, settings, state):
    from app.services import radar_learning

    sx._live = None
    with patch("app.services.radar_learning.get_settings", return_value=settings), patch(
        "app.services.radar_archive.get_settings", return_value=settings
    ), patch("app.config.get_settings", return_value=settings), patch(
        "app.engines.auto_trader.get_state", return_value=state
    ):
        trade = _trade("PUT", 140.0, _iso(12, 0), closed=_iso(15, 0), pnl=-10.0, reason="adaptive_stop_loss")
        for i in range(0, int((datetime.fromisoformat(trade["closedAt"]) - DAY).total_seconds()) + 15, 15):
            now = DAY + timedelta(seconds=i)
            opened, closed = datetime.fromisoformat(trade["openedAt"]), datetime.fromisoformat(trade["closedAt"])
            state.openPaperTrades = [trade] if opened <= now < closed else []
            state.closedPaperTrades = [trade] if now >= closed else []
            radar_learning._observe_shadow_exit(now, "2026-12-03", [{"key": "NIFTY:PUT:25550", "premium": _range_day(i)}])
        return radar_learning.shadow_exit_path("2026-12-03")


def test_live_hook_writes_only_its_own_file_and_never_mutates_state(tmp_path):
    state = SimpleNamespace(openPaperTrades=[], closedPaperTrades=[])
    path = _hook(tmp_path, _settings(tmp_path), state)
    rows = [json.loads(x) for x in path.read_text().splitlines()]
    assert len(rows) == 1 and rows[0]["event"] == "SHADOW_EXIT_COMPARE" and rows[0]["mode"] == "RANGE"
    assert state.closedPaperTrades[0]["exitReason"] == "adaptive_stop_loss"  # untouched
    from app.services import radar_learning

    with patch("app.services.radar_learning.get_settings", return_value=_settings(tmp_path)), patch(
        "app.services.radar_archive.get_settings", return_value=_settings(tmp_path)
    ):
        assert not radar_learning.funnel_path("2026-12-03").exists()
        assert path in radar_learning.session_telemetry_paths("2026-12-03")


def test_live_hook_disabled_writes_nothing(tmp_path):
    state = SimpleNamespace(openPaperTrades=[], closedPaperTrades=[])
    off = SimpleNamespace(trade_store_dir=str(tmp_path), radar_archive_dir="", shadow_exit_enabled=False)
    assert not _hook(tmp_path, off, state).exists()


def test_live_hook_swallows_errors(tmp_path):
    state = SimpleNamespace(openPaperTrades=[], closedPaperTrades=[])
    with patch.object(sx, "observe_tape_batch", side_effect=RuntimeError("boom")):
        assert not _hook(tmp_path, _settings(tmp_path), state).exists()


def test_read_shadow_exit_falls_back_to_zip(tmp_path):
    from app.services import radar_learning

    s = _settings(tmp_path)
    with patch("app.services.radar_learning.get_settings", return_value=s), patch(
        "app.services.radar_archive.get_settings", return_value=s
    ):
        from app.services.radar_archive import archive_path

        zp = archive_path("2026-12-03")
        zp.parent.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(zp, "w") as z:
            z.writestr("shadow_exit.jsonl", json.dumps({"event": "SHADOW_EXIT_COMPARE"}) + "\n")
        assert radar_learning.read_shadow_exit("2026-12-03") == [{"event": "SHADOW_EXIT_COMPARE"}]


def test_default_settings_enable_shadow_exit():
    from app.config import Settings

    assert Settings().shadow_exit_enabled is True
