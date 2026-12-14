"""Dip entry after a spike on a choppy index — shadow only (CE + PE, hook isolation)."""

from __future__ import annotations

import json
import math
import zipfile
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest

from app.engines import dip_entry_shadow as de
from app.engines.dip_entry_shadow import DipEntryShadow, summarize, trade_view

IST = ZoneInfo("Asia/Kolkata")
T0 = datetime(2026, 12, 14, 12, 0, 0, tzinfo=IST)  # tape starts 12:00
ENTRY_S = 3600  # real entry 13:00
STEP = 10


def _iso(sec: int) -> str:
    return (T0 + timedelta(seconds=sec)).isoformat()


def _chop_spot(i: int) -> float:
    return 25850.0 + 25.0 * math.sin(i / 90.0)  # back-and-forth, net ~0


def _trend_spot(i: int) -> float:
    return 25700.0 + i * 0.05  # straight line


def _spike_then(after):
    """Flat 100, +15 % ramp in the 5 min before 13:00, then `after(seconds_since_entry)`."""
    def path(i: int) -> float:
        if i < ENTRY_S - 300:
            return 100.0
        if i <= ENTRY_S:
            return 100.0 + 15.0 * (i - (ENTRY_S - 300)) / 300
        return after(i - ENTRY_S)
    return path


def _dip_then_run(s: int) -> float:
    # 117 → 108 (dip fill) → 94 (stops the at-signal buy) → 150, holds into 15:15
    if s <= 180:
        return 115 + 2 * s / 180
    if s <= 300:
        return 117 - 9 * (s - 180) / 120
    if s <= 480:
        return 108 - 14 * (s - 300) / 180
    if s <= 1800:
        return 94 + 56 * (s - 480) / 1320
    return 150.0 if s < 7200 else 140.0


def _no_dip_run(s: int) -> float:
    return min(150.0, 115 + s * 0.05)  # never comes back 5 %


def _flat(i: int) -> float:
    return 100.0


def _trade(side, *, closed_s, pnl_pts, reason, entry=115.5, signal=115.0, stop=20.0, tid="t1"):
    return {
        "id": tid, "symbol": "NIFTY", "side": side, "strike": 25750.0,
        "entryPremium": entry, "openedAt": _iso(ENTRY_S), "closedAt": _iso(closed_s),
        "pnlPoints": pnl_pts, "pnlInr": pnl_pts * 65, "exitReason": reason,
        "lots": 1, "lotSize": 65,
        "entryContext": {"signalPremium": signal, "exitPlan": {"stopPoints": stop}},
    }


def _run(side, path, trade, *, spot=_chop_spot, end_s=None):
    key = f"NIFTY:{side}:25750"
    eng = DipEntryShadow()
    view = trade_view(trade)
    rows = []
    end_s = end_s if end_s is not None else int((datetime(2026, 12, 14, 15, 20, tzinfo=IST) - T0).total_seconds())
    for i in range(0, end_s, STEP):
        now = T0 + timedelta(seconds=i)
        opened = datetime.fromisoformat(trade["openedAt"])
        closed = datetime.fromisoformat(trade["closedAt"])
        open_t = [view] if opened <= now < closed else []
        closed_t = [view] if now >= closed else []
        contracts = [{"key": key, "premium": path(i), "symbol": "NIFTY", "spot": spot(i)}]
        rows += eng.observe(now, contracts, open_t, closed_t)
    rows += eng.flush()
    return rows


@pytest.mark.parametrize("side", ["CALL", "PUT"])
def test_spike_on_choppy_index_dip_entry_survives_the_wick(side):
    trade = _trade(side, closed_s=ENTRY_S + 470, pnl_pts=-20.0, reason="adaptive_stop_loss")
    rows = _run(side, _spike_then(_dip_then_run), trade)
    assert len(rows) == 1
    r = rows[0]
    assert r["event"] == "DIP_ENTRY_SHADOW" and r["eligible"] is True and r["side"] == side
    assert r["spikePct"] >= 10 and r["indexEfficiency"] < 0.10
    assert r["dipTarget"] == pytest.approx(109.25)
    assert r["atSignal"]["reason"] == "stop" and r["atSignal"]["pts"] < 0
    assert r["dip"]["reason"] == "session_flat" and r["dip"]["pts"] > 0
    assert r["dip"]["entry"] < r["atSignal"]["entry"]
    assert r["deltaInr"] > 0
    assert r["actual"]["reason"] == "adaptive_stop_loss" and r["actual"]["inr"] == pytest.approx(-1300.0)


@pytest.mark.parametrize("side", ["CALL", "PUT"])
def test_no_dip_within_window_skips_the_trade(side):
    trade = _trade(side, closed_s=ENTRY_S + 3000, pnl_pts=30.0, reason="trail")
    rows = _run(side, _spike_then(_no_dip_run), trade)
    r = rows[0]
    assert r["eligible"] is True
    assert r["dip"] == {"reason": "no_dip_skipped", "pts": 0.0, "inr": 0.0}
    assert r["atSignal"]["pts"] > 0 and r["deltaInr"] < 0  # skipping cost the winner


@pytest.mark.parametrize("side", ["CALL", "PUT"])
def test_no_spike_is_not_eligible(side):
    trade = _trade(side, closed_s=ENTRY_S + 600, pnl_pts=-5.0, reason="adaptive_stop_loss", entry=100.5, signal=100.0)
    r = _run(side, _flat, trade)[0]
    assert r["eligible"] is False and r["notEligibleReason"] == "no_spike"
    assert "dip" not in r and r["actual"]["pts"] == -5.0


@pytest.mark.parametrize("side", ["CALL", "PUT"])
def test_trending_index_is_not_eligible(side):
    trade = _trade(side, closed_s=ENTRY_S + 470, pnl_pts=-20.0, reason="adaptive_stop_loss")
    r = _run(side, _spike_then(_dip_then_run), trade, spot=_trend_spot)[0]
    assert r["eligible"] is False and r["notEligibleReason"] == "index_trending"


def test_trade_without_premium_history_is_not_eligible():
    eng = DipEntryShadow()
    view = trade_view(_trade("CALL", closed_s=ENTRY_S + 60, pnl_pts=-1.0, reason="x"))
    rows = eng.observe(T0 + timedelta(seconds=ENTRY_S + 120), [], [], [view])
    assert rows[0]["notEligibleReason"] == "no_premium_history"


def test_waits_for_real_close_before_emitting():
    eng = DipEntryShadow()
    trade = _trade("CALL", closed_s=ENTRY_S + 9000, pnl_pts=0.0, reason="x")
    view = trade_view(trade)
    path = _spike_then(_dip_then_run)
    rows = []
    for i in range(0, ENTRY_S + 3000, STEP):
        now = T0 + timedelta(seconds=i)
        open_t = [view] if i >= ENTRY_S else []
        rows += eng.observe(now, [{"key": "NIFTY:CALL:25750", "premium": path(i), "symbol": "NIFTY", "spot": _chop_spot(i)}], open_t, [])
    assert rows == []  # real trade still open


def test_trade_view_reads_paper_trade_fields():
    obj = SimpleNamespace(
        id="abc", symbol="nifty", side=SimpleNamespace(value="PUT"), strike=25800.0, entryPremium=60.0,
        openedAt=_iso(0), closedAt=None, exitReason=None, pnlPoints=0.0, pnlInr=0.0, lots=2,
        entryContext={"slippage": {"signalPremium": 59.5}, "exitPlan": {"stopPoints": 12.0}},
    )
    v = trade_view(obj, {"NIFTY": 65})
    assert v["symbol"] == "NIFTY" and v["side"] == "PUT" and v["signalPremium"] == 59.5
    assert v["stopPoints"] == 12.0 and v["qty"] == 130


def test_summary_counts_and_dedupes_restart_rows():
    a = {"event": "DIP_ENTRY_SHADOW", "tradeId": "1", "eligible": True, "actual": {"inr": -1900},
         "atSignal": {"inr": -1300}, "dip": {"reason": "session_flat", "inr": 2000}, "deltaInr": 3300}
    b = {"event": "DIP_ENTRY_SHADOW", "tradeId": "2", "eligible": True, "actual": {"inr": 900},
         "atSignal": {"inr": 1000}, "dip": {"reason": "no_dip_skipped", "inr": 0}, "deltaInr": -1000}
    c = {"event": "DIP_ENTRY_SHADOW", "tradeId": "3", "eligible": False, "notEligibleReason": "no_spike", "actual": {"inr": 50}}
    dup = {**c, "tradeId": "1", "eligible": False, "notEligibleReason": "no_premium_history"}
    s = summarize([a, b, c, dup])
    assert s["trades"] == 3 and s["eligible"] == 2 and s["dipFilled"] == 1 and s["dipSkipped"] == 1
    assert s["deltaInr"] == 2300 and s["better"] == 1 and s["worse"] == 1
    assert s["actualInr"] == -1000 and s["notEligible"] == {"no_spike": 1}


# ------------------------------------------------------------------ live hook


def _settings(tmp_path, **kw):
    base = dict(trade_store_dir=str(tmp_path), radar_archive_dir="", dip_entry_shadow_enabled=True)
    base.update(kw)
    return SimpleNamespace(**base)


def _hook(tmp_path, settings, state):
    from app.services import radar_learning

    de._live = None
    trade = _trade("PUT", closed_s=ENTRY_S + 470, pnl_pts=-20.0, reason="adaptive_stop_loss")
    path = _spike_then(_dip_then_run)
    with patch("app.services.radar_learning.get_settings", return_value=settings), patch(
        "app.services.radar_archive.get_settings", return_value=settings
    ), patch("app.config.get_settings", return_value=settings), patch(
        "app.engines.auto_trader.get_state", return_value=state
    ), patch("app.engines.capital_allocator.get_lot_sizes", return_value={"NIFTY": 65}):
        end = int((datetime(2026, 12, 14, 15, 20, tzinfo=IST) - T0).total_seconds())
        for i in range(0, end, STEP):
            now = T0 + timedelta(seconds=i)
            state.openPaperTrades = [trade] if ENTRY_S <= i < ENTRY_S + 470 else []
            state.closedPaperTrades = [trade] if i >= ENTRY_S + 470 else []
            radar_learning._observe_dip_entry_shadow(
                now, "2026-12-14",
                [{"key": "NIFTY:PUT:25750", "premium": path(i), "symbol": "NIFTY", "spot": _chop_spot(i)}],
            )
        return radar_learning.shadow_dip_entry_path("2026-12-14")


def test_live_hook_writes_only_its_own_file_and_never_mutates_state(tmp_path):
    state = SimpleNamespace(openPaperTrades=[], closedPaperTrades=[])
    path = _hook(tmp_path, _settings(tmp_path), state)
    rows = [json.loads(x) for x in path.read_text().splitlines()]
    assert len(rows) == 1 and rows[0]["event"] == "DIP_ENTRY_SHADOW" and rows[0]["eligible"] is True
    assert rows[0]["qty"] == 65 and rows[0]["deltaInr"] > 0
    assert state.closedPaperTrades[0]["exitReason"] == "adaptive_stop_loss"  # untouched
    assert state.closedPaperTrades[0]["entryPremium"] == 115.5


def test_live_hook_disabled_writes_nothing(tmp_path):
    state = SimpleNamespace(openPaperTrades=[], closedPaperTrades=[])
    assert not _hook(tmp_path, _settings(tmp_path, dip_entry_shadow_enabled=False), state).exists()


def test_live_hook_swallows_errors(tmp_path):
    state = SimpleNamespace(openPaperTrades=[], closedPaperTrades=[])
    with patch.object(de, "observe_tape_batch", side_effect=RuntimeError("boom")):
        assert not _hook(tmp_path, _settings(tmp_path), state).exists()


def test_read_dip_entry_shadow_falls_back_to_zip(tmp_path):
    from app.services import radar_learning

    s = _settings(tmp_path)
    with patch("app.services.radar_learning.get_settings", return_value=s), patch(
        "app.services.radar_archive.get_settings", return_value=s
    ):
        from app.services.radar_archive import archive_path

        zp = archive_path("2026-12-14")
        zp.parent.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(zp, "w") as z:
            z.writestr("shadow_dip_entry.jsonl", json.dumps({"event": "DIP_ENTRY_SHADOW"}) + "\n")
        assert radar_learning.read_dip_entry_shadow("2026-12-14") == [{"event": "DIP_ENTRY_SHADOW"}]


def test_telemetry_file_is_bundled_and_purged_with_the_session():
    from app.services import radar_learning

    names = [p.name for p in radar_learning.session_telemetry_paths("2026-12-14")]
    assert "2026-12-14.shadow_dip_entry.jsonl" in names


def test_default_settings_enable_dip_entry_shadow_and_status():
    from app.config import Settings

    assert Settings().dip_entry_shadow_enabled is True
    s = de.params_summary()
    assert s["shadowOnly"] is True and s["minSpikePct"] == 10.0 and s["dipPct"] == 5.0
