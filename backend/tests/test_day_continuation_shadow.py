"""Day-continuation lane — shadow only (09:45 bias memory, noon agreeing vs control, CE/PE mirrored)."""

from __future__ import annotations

import json
import zipfile
from dataclasses import replace
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest

from app.engines import day_continuation_shadow as dcs
from app.engines.day_continuation_shadow import (
    DayContinuationParams,
    DayContinuationShadow,
    size_one_lot,
    summarize,
)

IST = ZoneInfo("Asia/Kolkata")
OPEN = datetime(2026, 12, 3, 9, 15, 0, tzinfo=IST)
NOON_MIN = 165  # 12:00 is 165 minutes after 09:15


def _chain(sym, spot, step=50, strikes=range(-4, 5), base=150.0, slope=25.0):
    atm = round(spot / step) * step
    rows = []
    for k in strikes:
        strike = atm + k * step
        for side in ("CALL", "PUT"):
            itm = ((spot - strike) if side == "CALL" else (strike - spot)) / step
            rows.append({"key": f"{sym}:{side}:{int(strike)}", "symbol": sym, "side": side,
                         "strike": float(strike), "spot": spot, "premium": max(1.0, base + slope * itm)})
    return rows


def _run(paths, *, minutes=330, params=None, every=60, skip=()):
    """paths: {sym: (open_spot, fn(minute) -> pct move from open)}."""
    lane = DayContinuationShadow(params or DayContinuationParams(profiles="12:00@0.25", hold_minutes="30,60"))
    ev = []
    for m in range(0, minutes + 1):
        if m % (every // 60 or 1) or m in skip:
            continue
        rows = []
        for sym, (o, fn) in paths.items():
            step = 100 if sym == "SENSEX" else 50
            base = 400.0 if sym == "SENSEX" else 150.0
            slope = 60.0 if sym == "SENSEX" else 25.0
            pct = fn(m) * min(1.0, m / 20.0)  # first batch is the true open, then a 20-min drive
            rows += _chain(sym, o * (1 + pct / 100), step=step, base=base, slope=slope)
        ev += lane.observe(OPEN + timedelta(minutes=m), rows)
    return lane, ev


def _of(ev, name):
    return [e for e in ev if e["event"] == name]


@pytest.mark.parametrize("direction,side", [(1, "CALL"), (-1, "PUT")])
def test_morning_bias_then_agreeing_noon_entry(direction, side):
    # +/-0.4 % by 09:45, holds, then extends after noon (CE and PE mirrored)
    fn = lambda m: direction * (0.4 if m < NOON_MIN else 0.4 + 0.01 * (m - NOON_MIN))
    lane, ev = _run({"NIFTY": (26000.0, fn)})
    bias = _of(ev, "DAY_BIAS")
    assert len(bias) == 1 and bias[0]["side"] == side
    assert bias[0]["direction"] == ("BULLISH" if side == "CALL" else "BEARISH")
    assert bias[0]["at"][11:16] == "09:45"
    entry = _of(ev, "CONT_ENTRY")
    assert len(entry) == 1
    e = entry[0]
    assert e["side"] == side and e["biasAgrees"] is True and e["group"] == "confirmed"
    assert e["at"][11:16] == "12:00" and -0.6 <= e["itmSteps"] <= 1.4
    exits = _of(ev, "CONT_EXIT")
    assert sorted(x["hold"] for x in exits) == [30, 60]
    assert all(x["netInr"] > 0 for x in exits)
    assert lane.bias["NIFTY"]["side"] == side


@pytest.mark.parametrize("direction,noon_side", [(1, "PUT"), (-1, "CALL")])
def test_noon_against_morning_is_control_group(direction, noon_side):
    fn = lambda m: direction * (0.4 if m < 60 else -0.4)
    _, ev = _run({"NIFTY": (26000.0, fn)})
    e = _of(ev, "CONT_ENTRY")[0]
    assert e["side"] == noon_side and e["biasAgrees"] is False and e["group"] == "control"
    assert e["biasSide"] == ("CALL" if direction > 0 else "PUT")


@pytest.mark.parametrize("noon_dir,side", [(1, "CALL"), (-1, "PUT")])
def test_neutral_morning_noon_move_is_control(noon_dir, side):
    fn = lambda m: 0.05 if m < 60 else noon_dir * 0.4
    _, ev = _run({"NIFTY": (26000.0, fn)})
    assert _of(ev, "DAY_BIAS")[0]["side"] == "NONE"
    e = _of(ev, "CONT_ENTRY")[0]
    assert e["side"] == side and e["group"] == "control" and e["biasSide"] == "NONE"


def test_small_noon_move_is_skipped_once():
    _, ev = _run({"NIFTY": (26000.0, lambda m: 0.4 if m < 60 else 0.1)})
    skips = _of(ev, "CONT_SKIP")
    assert len(skips) == 1 and skips[0]["reason"] == "move_below_threshold"
    assert not _of(ev, "CONT_ENTRY")


@pytest.mark.parametrize("direction", [1, -1])
def test_agreeing_index_preferred_over_stronger_disagreeing(direction):
    paths = {
        "NIFTY": (26000.0, lambda m: direction * 0.3),  # agrees all day
        "SENSEX": (84000.0, lambda m: direction * (0.3 if m < 60 else -0.6)),  # flipped, stronger
    }
    _, ev = _run(paths)
    e = _of(ev, "CONT_ENTRY")[0]
    assert e["symbol"] == "NIFTY" and e["biasAgrees"] is True


@pytest.mark.parametrize("direction", [1, -1])
def test_stronger_index_chosen_when_both_agree(direction):
    paths = {
        "NIFTY": (26000.0, lambda m: direction * 0.3),
        "SENSEX": (84000.0, lambda m: direction * 0.5),
    }
    _, ev = _run(paths)
    assert _of(ev, "CONT_ENTRY")[0]["symbol"] == "SENSEX"


@pytest.mark.parametrize("direction", [1, -1])
def test_reversal_after_noon_hits_planned_stop(direction):
    fn = lambda m: direction * (0.4 if m <= NOON_MIN else 0.4 - 0.03 * (m - NOON_MIN))
    _, ev = _run({"NIFTY": (26000.0, fn)})
    exits = _of(ev, "CONT_EXIT")
    assert {x["reason"] for x in exits} == {"planned_stop"}
    assert all(x["netInr"] < 0 for x in exits)


def test_hold_variants_exit_independently_on_flat_tape():
    _, ev = _run({"NIFTY": (26000.0, lambda m: 0.4)})
    exits = {x["hold"]: x for x in _of(ev, "CONT_EXIT")}
    assert exits[30]["reason"] == exits[60]["reason"] == "time_limit"
    assert exits[30]["exitAt"][11:16] == "12:30" and exits[60]["exitAt"][11:16] == "13:00"
    assert exits[30]["chargesInr"] > 0 and exits[30]["netInr"] < exits[30]["grossInr"]


def test_feed_gap_is_tagged():
    _, ev = _run({"NIFTY": (26000.0, lambda m: 0.4)}, skip=range(NOON_MIN + 5, NOON_MIN + 9))
    assert all(x["feedGap"] for x in _of(ev, "CONT_EXIT"))


def test_sizing_never_widens_and_skips_over_budget():
    p = DayContinuationParams()
    assert size_one_lot("SENSEX", 900.0, p)[0] == 0  # 900 × 20 > ₹16.2k
    lot, stop, why = size_one_lot("NIFTY", 200.0, p)  # 18 % = 36 pts × 65 > ₹1,440
    assert lot == 65 and why == "ok" and stop == pytest.approx(1440 / 65, abs=0.01)
    lot, stop, _ = size_one_lot("SENSEX", 400.0, p)
    assert lot == 20 and stop == 40.0
    assert size_one_lot("NIFTY", 200.0, replace(p, risk_budget_inr=500.0))[2].startswith("risk_over_budget")


def test_unaffordable_contract_logged_as_skip():
    p = DayContinuationParams(profiles="12:00@0.25", budget_inr=5000.0)
    _, ev = _run({"NIFTY": (26000.0, lambda m: 0.4)}, params=p)
    assert _of(ev, "CONT_SKIP")[0]["reason"].startswith("unaffordable_one_lot")
    assert not _of(ev, "CONT_ENTRY")


def test_new_day_resets_memory():
    lane, _ = _run({"NIFTY": (26000.0, lambda m: 0.4)}, minutes=40)
    lane.observe(OPEN + timedelta(minutes=35), _chain("NIFTY", 26100))
    lane.observe(OPEN + timedelta(days=1), [])
    assert not lane.bias and not lane._open and not lane._done


def test_summarize_groups_by_checkpoint_group_and_hold():
    _, ev = _run({"NIFTY": (26000.0, lambda m: 0.4)})
    s = summarize(ev)
    assert s["bias"] == {"NIFTY": "BULLISH"}
    assert s["entries"] == 1 and s["closed"] == 2
    assert set(s["groups"]) == {"12:00@0.25|confirmed|30m", "12:00@0.25|confirmed|60m"}


@pytest.mark.parametrize("direction,side", [(1, "CALL"), (-1, "PUT")])
def test_opening_profiles_09_18_and_09_25_thresholds(direction, side):
    p = DayContinuationParams(profiles="09:18@0.20,09:25@0.20,09:25@0.25,09:25@0.30", hold_minutes="15,30")
    # 20-min ramp to 0.54 %: ~0.08 % at 09:18, 0.27 % at 09:25 (clears 0.20 / 0.25, not 0.30)
    _, ev = _run({"NIFTY": (26000.0, lambda m: direction * 0.54)}, minutes=90, params=p)
    entries = {e["profile"]: e for e in _of(ev, "CONT_ENTRY")}
    assert set(entries) == {"09:25@0.20", "09:25@0.25"}
    assert all(e["group"] == "opening" and e["phase"] == "opening" and e["side"] == side for e in entries.values())
    skips = {e["profile"]: e["reason"] for e in _of(ev, "CONT_SKIP")}
    assert skips == {"09:18@0.20": "move_below_threshold", "09:25@0.30": "move_below_threshold"}
    holds = sorted((x["profile"], x["hold"]) for x in _of(ev, "CONT_EXIT"))
    assert holds == [("09:25@0.20", 15), ("09:25@0.20", 30), ("09:25@0.25", 15), ("09:25@0.25", 30)]


def test_parse_profiles_skips_bad_parts():
    assert dcs.parse_profiles("09:25@0.25, 9:25@0.2,12:00@x,12:00@0, 13:30@0.3,09:25@0.25") == [
        ("09:25", 0.25), ("13:30", 0.3),
    ]


@pytest.mark.parametrize("direction", [1, -1])
def test_late_index_reference_is_excluded(direction):
    lane = DayContinuationShadow(DayContinuationParams(profiles="09:25@0.25"))
    ev = []
    for m in range(0, 15):
        rows = _chain("NIFTY", 26000 * (1 + direction * 0.004 * min(1.0, m / 5)))
        if m >= 2:  # SENSEX first seen 2 minutes after the session's first batch
            rows += _chain("SENSEX", 84000 * (1 + direction * 0.006), step=100, base=400.0, slope=60.0)
        ev += lane.observe(OPEN + timedelta(minutes=m), rows)
    missing = _of(ev, "OPEN_REF_MISSING")
    assert [e["symbol"] for e in missing] == ["SENSEX"] and "SENSEX" not in lane._open
    assert _of(ev, "CONT_ENTRY")[0]["symbol"] == "NIFTY"


# ------------------------------------------------------------------ live hook


def _settings(tmp_path, enabled=True):
    return SimpleNamespace(trade_store_dir=str(tmp_path), radar_archive_dir="",
                           day_continuation_shadow_enabled=enabled,
                           day_continuation_shadow_profiles="12:00@0.25")


def _hook(tmp_path, settings):
    from app.services import radar_learning

    dcs._live = None
    with patch("app.services.radar_learning.get_settings", return_value=settings), patch(
        "app.services.radar_archive.get_settings", return_value=settings
    ), patch("app.config.get_settings", return_value=settings):
        for m in range(0, 200, 5):
            spot = 84000 * (1 - 0.004 * min(1.0, m / 20.0))
            radar_learning._observe_day_continuation_shadow(
                OPEN + timedelta(minutes=m), "2026-12-03",
                _chain("SENSEX", spot, step=100, base=400.0, slope=60.0),
            )
        return radar_learning.shadow_day_continuation_path("2026-12-03")


def test_live_hook_writes_only_its_own_file(tmp_path):
    path = _hook(tmp_path, _settings(tmp_path))
    rows = [json.loads(x) for x in path.read_text().splitlines()]
    assert rows[0]["event"] == "DAY_BIAS" and rows[0]["side"] == "PUT"
    assert any(r["event"] == "CONT_ENTRY" and r["side"] == "PUT" for r in rows)
    from app.services import radar_learning

    with patch("app.services.radar_learning.get_settings", return_value=_settings(tmp_path)), patch(
        "app.services.radar_archive.get_settings", return_value=_settings(tmp_path)
    ):
        assert not radar_learning.funnel_path("2026-12-03").exists()
        assert path in radar_learning.session_telemetry_paths("2026-12-03")


def test_live_hook_disabled_and_error_safe(tmp_path):
    assert not _hook(tmp_path, _settings(tmp_path, enabled=False)).exists()
    with patch.object(dcs, "observe_tape_batch", side_effect=RuntimeError("boom")):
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
            z.writestr("shadow_day_continuation.jsonl", json.dumps({"event": "CONT_SKIP"}) + "\n")
        assert radar_learning.read_day_continuation_shadow("2026-12-03") == [{"event": "CONT_SKIP"}]


def test_defaults_and_status_summary():
    from app.config import Settings

    s = Settings()
    assert s.day_continuation_shadow_enabled is True
    p = dcs.params_from_settings(s)
    assert p.bias_hm == "09:45" and p.hold_minutes == "15,30,60"
    assert dcs.parse_profiles(p.profiles) == [
        ("09:18", 0.2), ("09:25", 0.2), ("09:25", 0.25), ("09:25", 0.3), ("12:00", 0.25), ("13:30", 0.25),
    ]
    dcs._live = None
    with patch("app.config.get_settings", return_value=s):
        st = dcs.status_summary()
    assert st["shadowOnly"] is True and "09:25@0.25" in st["profiles"] and "12:00@0.25" in st["profiles"]
    assert st["holdVariantsMin"] == [15, 30, 60] and st["todayBias"] == {}


def test_health_flag_never_raises():
    from app.routers import health

    with patch.object(dcs, "status_summary", side_effect=RuntimeError("boom")):
        assert health._day_continuation_shadow_status()["enabled"] is False
