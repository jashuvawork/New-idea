"""Opening-drive lane — shadow only (CE/PE drives, skips, exits, live-cap tag, hook isolation)."""

from __future__ import annotations

import json
import zipfile
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest

from app.engines import opening_drive_shadow as ods
from app.engines.opening_drive_shadow import OpeningDriveParams, OpeningDriveShadow, summarize

IST = ZoneInfo("Asia/Kolkata")
OPEN = datetime(2026, 12, 3, 9, 15, 0, tzinfo=IST)


def _chain(sym, spot, prem_fn, step=50, strikes=range(-4, 5)):
    atm = round(spot / step) * step
    rows = []
    for k in strikes:
        strike = atm + k * step
        for side in ("CALL", "PUT"):
            itm = ((spot - strike) if side == "CALL" else (strike - spot)) / step
            rows.append({"key": f"{sym}:{side}:{int(strike)}", "symbol": sym, "side": side,
                         "strike": float(strike), "spot": spot, "premium": prem_fn(side, itm)})
    return rows


def _run(spot_fn, prem_fn, *, minutes=60, sym="NIFTY", params=None, step=50):
    lane = OpeningDriveShadow(params or OpeningDriveParams())
    ev = []
    for i in range(0, minutes * 60 + 1, 15):
        now = OPEN + timedelta(seconds=i)
        ev += lane.observe(now, _chain(sym, spot_fn(i), lambda side, itm, i=i: prem_fn(side, itm, i), step=step))
    return ev


def _flat_prem(side, itm, i):
    return 150.0 + 25.0 * itm


@pytest.mark.parametrize("direction,side", [(1, "CALL"), (-1, "PUT")])
def test_strong_drive_at_0925_signals_in_drive_direction(direction, side):
    ev = _run(lambda i: 26000 * (1 + direction * 0.003 * min(i, 600) / 600), _flat_prem)
    sig = [e for e in ev if e["event"] == "SHADOW_SIGNAL"]
    assert len(sig) == 1
    s = sig[0]
    assert s["side"] == side
    assert s["at"][11:16] == "09:25" and abs(s["drivePct"]) >= 0.25
    assert -0.6 <= s["itmSteps"] <= 1.4 and s["withinLiveCap"] is True


def test_weak_open_is_skipped_once():
    ev = _run(lambda i: 26000 * (1 + 0.001 * min(i, 600) / 600), _flat_prem)
    assert [e["event"] for e in ev if e["event"].startswith("SHADOW")] == ["SHADOW_SKIP"]
    assert ev[0]["reason"] == "drive_below_threshold"


def test_no_contract_in_band_is_skipped():
    ev = _run(lambda i: 26000 * (1 + 0.004 * min(i, 600) / 600), lambda side, itm, i: 5.0)
    assert ev and ev[0]["event"] == "SHADOW_SKIP" and ev[0]["reason"] == "no_atm_itm_contract"


def test_trail_exit_on_follow_through_then_fade():
    def prem(side, itm, i):
        base = 150.0 + 25.0 * itm
        if i <= 600:
            return base
        if i <= 1200:
            return base * (1 + 0.5 * (i - 600) / 600)  # +50 %
        return base * 1.05  # fades back under the trail floor
    ev = _run(lambda i: 26000 * (1 + 0.003 * min(i, 600) / 600), prem)
    ex = [e for e in ev if e["event"] == "SHADOW_EXIT"]
    assert ex and ex[0]["reason"] == "trail" and ex[0]["returnPct"] > 0


def test_planned_stop_on_reversal():
    def prem(side, itm, i):
        base = 150.0 + 25.0 * itm
        return base if i <= 600 else base * 0.7
    ev = _run(lambda i: 26000 * (1 + 0.003 * min(i, 600) / 600), prem)
    ex = [e for e in ev if e["event"] == "SHADOW_EXIT"]
    assert ex and ex[0]["reason"] == "planned_stop" and ex[0]["returnPct"] < 0


def test_sensex_above_live_cap_is_recorded_but_tagged():
    ev = _run(lambda i: 84000 * (1 + 0.003 * min(i, 600) / 600), lambda side, itm, i: 700.0 + 50 * itm,
              sym="SENSEX", step=100)
    sig = [e for e in ev if e["event"] == "SHADOW_SIGNAL"][0]
    assert sig["withinLiveCap"] is False
    s = summarize(ev)
    assert s["signals"] == 1 and s["withinLiveCap"]["closed"] == 0


def test_new_day_resets():
    lane = OpeningDriveShadow()
    lane.observe(OPEN, _chain("NIFTY", 26000, lambda side, itm: 150.0))
    assert lane._open
    lane.observe(OPEN + timedelta(days=1), [])
    assert not lane._open and not lane._decided


# ------------------------------------------------------------------ live hook


def _settings(tmp_path, enabled=True):
    return SimpleNamespace(trade_store_dir=str(tmp_path), radar_archive_dir="", opening_drive_shadow_enabled=enabled)


def _hook(tmp_path, settings):
    from app.services import radar_learning

    ods._live = None
    with patch("app.services.radar_learning.get_settings", return_value=settings), patch(
        "app.services.radar_archive.get_settings", return_value=settings
    ), patch("app.config.get_settings", return_value=settings):
        for i in range(0, 1201, 15):
            spot = 84000 * (1 - 0.004 * min(i, 600) / 600)
            radar_learning._observe_opening_drive_shadow(
                OPEN + timedelta(seconds=i), "2026-12-03",
                _chain("SENSEX", spot, lambda side, itm: 200.0 + 30 * itm, step=100),
            )
        return radar_learning.shadow_opening_drive_path("2026-12-03")


def test_live_hook_writes_only_its_own_file(tmp_path):
    path = _hook(tmp_path, _settings(tmp_path))
    rows = [json.loads(x) for x in path.read_text().splitlines()]
    assert rows[0]["event"] == "SHADOW_SIGNAL" and rows[0]["side"] == "PUT"
    from app.services import radar_learning

    with patch("app.services.radar_learning.get_settings", return_value=_settings(tmp_path)), patch(
        "app.services.radar_archive.get_settings", return_value=_settings(tmp_path)
    ):
        assert not radar_learning.funnel_path("2026-12-03").exists()
        assert path in radar_learning.session_telemetry_paths("2026-12-03")


def test_live_hook_disabled_and_error_safe(tmp_path):
    assert not _hook(tmp_path, _settings(tmp_path, enabled=False)).exists()
    with patch.object(ods, "observe_tape_batch", side_effect=RuntimeError("boom")):
        assert not _hook(tmp_path, _settings(tmp_path)).exists()


def test_reader_falls_back_to_zip(tmp_path):
    from app.services import radar_learning

    s = _settings(tmp_path)
    with patch("app.services.radar_learning.get_settings", return_value=s), patch(
        "app.services.radar_archive.get_settings", return_value=s
    ):
        from app.services.radar_archive import archive_path

        zp = archive_path("2026-12-03")
        zp.parent.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(zp, "w") as z:
            z.writestr("shadow_opening_drive.jsonl", json.dumps({"event": "SHADOW_SKIP"}) + "\n")
        assert radar_learning.read_opening_drive_shadow("2026-12-03") == [{"event": "SHADOW_SKIP"}]


def test_defaults_and_live_caps_from_settings():
    from app.config import Settings

    s = Settings()
    assert s.opening_drive_shadow_enabled is True
    p = ods.params_from_settings(s)
    assert p.decision_hm == "09:25" and p.min_drive_pct == 0.25
    assert p.live_cap_sensex == s.sensex_max_option_premium_inr
    assert p.live_cap_nifty == s.max_option_premium_inr
