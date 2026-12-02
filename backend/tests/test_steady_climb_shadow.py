"""Steady-climb detector — shadow only (CE/PE mirrored, exits, live hook isolation)."""

from __future__ import annotations

import json
import zipfile
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest

from app.engines import steady_climb_shadow as scs
from app.engines.steady_climb_shadow import ClimbParams, SteadyClimbShadow, summarize

IST = ZoneInfo("Asia/Kolkata")
T0 = datetime(2026, 12, 3, 11, 0, 0, tzinfo=IST)


def _feed(det, side, prem_fn, spot_fn, *, seconds=600, step=10, symbol="NIFTY", strike=26000.0):
    """Feed one contract every `step` seconds; returns all events."""
    events = []
    for i in range(0, seconds + 1, step):
        now = T0 + timedelta(seconds=i)
        events += det.observe(now, [{
            "key": f"{symbol}:{side}:{int(strike)}",
            "symbol": symbol,
            "side": side,
            "strike": strike,
            "premium": prem_fn(i),
            "spot": spot_fn(i),
        }])
    return events


def _flat_then_climb(i):
    # flat 100 for 5 min, then a steady grind ~ +4%/min with small wiggles
    if i < 300:
        return 100.0
    k = (i - 300) / 60.0
    return 100.0 * (1 + 0.04 * k) + (0.3 if (i // 10) % 2 else -0.3)


@pytest.mark.parametrize("side,spot_dir", [("CALL", 1), ("PUT", -1)])
def test_steady_climb_fires_for_call_and_put(side, spot_dir):
    det = SteadyClimbShadow(ClimbParams(min_rise_pct=12, min_index_move_pct=0.05))
    ev = _feed(det, side, _flat_then_climb, lambda i: 26000 + spot_dir * 0.08 * i)
    sig = [e for e in ev if e["event"] == "SHADOW_SIGNAL"]
    assert len(sig) == 1
    assert sig[0]["side"] == side and sig[0]["lane"] == "steady_climb"
    assert sig[0]["risePct"] >= 12


@pytest.mark.parametrize("side,spot_dir", [("CALL", -1), ("PUT", 1)])
def test_index_moving_against_blocks_signal_ce_pe(side, spot_dir):
    det = SteadyClimbShadow(ClimbParams(min_rise_pct=12, min_index_move_pct=0.05))
    ev = _feed(det, side, _flat_then_climb, lambda i: 26000 + spot_dir * 0.08 * i)
    assert not [e for e in ev if e["event"] == "SHADOW_SIGNAL"]


def test_single_spike_is_not_a_steady_climb():
    det = SteadyClimbShadow(ClimbParams(min_rise_pct=12))
    spike = lambda i: 100.0 if i < 450 else 125.0  # one jump does all the work
    ev = _feed(det, "CALL", spike, lambda i: 26000 + 0.08 * i)
    assert not [e for e in ev if e["event"] == "SHADOW_SIGNAL"]


def test_choppy_tape_is_not_a_steady_climb():
    det = SteadyClimbShadow(ClimbParams(min_rise_pct=12))
    chop = lambda i: 100.0 + (8.0 if (i // 30) % 2 else -8.0)
    ev = _feed(det, "CALL", chop, lambda i: 26000 + 0.08 * i)
    assert not [e for e in ev if e["event"] == "SHADOW_SIGNAL"]


def test_outside_session_window_no_signal():
    det = SteadyClimbShadow(ClimbParams(min_rise_pct=12, start_hm="13:00"))
    ev = _feed(det, "CALL", _flat_then_climb, lambda i: 26000 + 0.08 * i)
    assert not [e for e in ev if e["event"] == "SHADOW_SIGNAL"]


def test_planned_stop_exit_after_signal():
    det = SteadyClimbShadow(ClimbParams(min_rise_pct=12))

    def path(i):
        if i <= 600:
            return _flat_then_climb(i)
        return 60.0  # collapse well past the planned stop

    ev = _feed(det, "CALL", path, lambda i: 26000 + 0.08 * i, seconds=700)
    ex = [e for e in ev if e["event"] == "SHADOW_EXIT"]
    assert ex and ex[0]["reason"] == "planned_stop" and ex[0]["returnPct"] < 0


def test_trailing_exit_keeps_part_of_a_big_run():
    det = SteadyClimbShadow(ClimbParams(min_rise_pct=12))

    def path(i):
        if i <= 600:
            return _flat_then_climb(i)
        if i <= 900:
            return _flat_then_climb(600) * (1 + (i - 600) / 300 * 0.5)  # +50 %
        return _flat_then_climb(600) * 1.15  # fades back under the trail floor

    ev = _feed(det, "CALL", path, lambda i: 26000 + 0.08 * i, seconds=1000)
    ex = [e for e in ev if e["event"] == "SHADOW_EXIT"]
    assert ex and ex[0]["reason"] == "trail" and ex[0]["returnPct"] > 0
    s = summarize(ev)
    assert s["signals"] == 1 and s["closed"] == 1 and s["wins"] == 1


def test_new_day_resets_state():
    det = SteadyClimbShadow(ClimbParams(min_rise_pct=12))
    _feed(det, "CALL", _flat_then_climb, lambda i: 26000 + 0.08 * i)
    assert det._open
    det.observe(T0 + timedelta(days=1), [])
    assert not det._open and not det._series


# ------------------------------------------------------------------ live hook


def _hook_settings(tmp_path, **kw):
    values = {
        "trade_store_dir": str(tmp_path),
        "radar_archive_dir": "",
        "steady_climb_shadow_enabled": True,
        "steady_climb_shadow_min_rise_pct": 12.0,
        "steady_climb_shadow_min_up_bar_share": 0.6,
        "steady_climb_shadow_min_index_move_pct": 0.0,
    }
    values.update(kw)
    return SimpleNamespace(**values)


def _run_hook(tmp_path, settings):
    from app.services import radar_learning

    scs._live = None
    with patch("app.services.radar_learning.get_settings", return_value=settings), patch(
        "app.services.radar_archive.get_settings", return_value=settings
    ), patch("app.config.get_settings", return_value=settings):
        for i in range(0, 601, 10):
            now = T0 + timedelta(seconds=i)
            radar_learning._observe_steady_climb_shadow(now, "2026-12-03", [{
                "key": "SENSEX:PUT:85000", "symbol": "SENSEX", "side": "PUT",
                "strike": 85000.0, "premium": _flat_then_climb(i), "spot": 85000 - 0.3 * i,
            }])
        return radar_learning.shadow_steady_climb_path("2026-12-03")


def test_live_hook_writes_only_its_own_shadow_file(tmp_path):
    settings = _hook_settings(tmp_path)
    path = _run_hook(tmp_path, settings)
    rows = [json.loads(x) for x in path.read_text().splitlines()]
    assert rows and rows[0]["event"] == "SHADOW_SIGNAL" and rows[0]["side"] == "PUT"
    from app.services import radar_learning

    with patch("app.services.radar_learning.get_settings", return_value=settings), patch(
        "app.services.radar_archive.get_settings", return_value=settings
    ):
        assert path.parent == radar_learning.funnel_path("2026-12-03").parent
        assert not radar_learning.funnel_path("2026-12-03").exists()
        assert path in radar_learning.session_telemetry_paths("2026-12-03")


def test_live_hook_disabled_writes_nothing(tmp_path):
    path = _run_hook(tmp_path, _hook_settings(tmp_path, steady_climb_shadow_enabled=False))
    assert not path.exists()


def test_live_hook_swallows_detector_errors(tmp_path):
    settings = _hook_settings(tmp_path)
    with patch.object(scs, "observe_tape_batch", side_effect=RuntimeError("boom")):
        path = _run_hook(tmp_path, settings)  # must not raise
    assert not path.exists()


def test_read_shadow_falls_back_to_finalized_zip(tmp_path):
    from app.services import radar_learning

    settings = _hook_settings(tmp_path)
    with patch("app.services.radar_learning.get_settings", return_value=settings), patch(
        "app.services.radar_archive.get_settings", return_value=settings
    ):
        from app.services.radar_archive import archive_path

        zp = archive_path("2026-12-03")
        zp.parent.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(zp, "w") as z:
            z.writestr("shadow_steady_climb.jsonl", json.dumps({"event": "SHADOW_SIGNAL"}) + "\n")
        assert radar_learning.read_steady_climb_shadow("2026-12-03") == [{"event": "SHADOW_SIGNAL"}]


def test_defaults_are_shadow_only_settings():
    from app.config import Settings

    s = Settings()
    assert s.steady_climb_shadow_enabled is True
    p = scs.params_from_settings(s)
    assert p.min_rise_pct == s.steady_climb_shadow_min_rise_pct


@pytest.mark.parametrize("side,spot_dir", [("CALL", 1), ("PUT", -1)])
def test_shadow_records_the_open_window(side, spot_dir):
    """Default window starts 09:15 so opening grinds are recorded (first signal after 5 min)."""
    from app.config import Settings

    params = scs.params_from_settings(Settings())
    assert params.start_hm == "09:15"
    det = SteadyClimbShadow(ClimbParams(min_rise_pct=12, start_hm=params.start_hm))
    open_t0 = datetime(2026, 12, 3, 9, 15, 0, tzinfo=IST)
    events = []
    for i in range(0, 601, 10):
        events += det.observe(open_t0 + timedelta(seconds=i), [{
            "key": f"NIFTY:{side}:26000", "symbol": "NIFTY", "side": side, "strike": 26000.0,
            "premium": _flat_then_climb(i), "spot": 26000 + spot_dir * 0.08 * i,
        }])
    sig = [e for e in events if e["event"] == "SHADOW_SIGNAL"]
    assert len(sig) == 1 and sig[0]["entryAt"][11:16] < "10:00"
