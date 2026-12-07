"""Strong-index lane — shadow only. CE and PE mirrored: context, entry, both exit plans,
limits, live-cap tag, hook isolation, ZIP fallback, settings."""

from __future__ import annotations

import json
import zipfile
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest

from app.engines import strong_index_shadow as sis
from app.engines.strong_index_shadow import StrongIndexParams, StrongIndexShadow, side_context, summarize

IST = ZoneInfo("Asia/Kolkata")
OPEN = datetime(2026, 12, 3, 9, 15, 0, tzinfo=IST)
ENTRY = datetime(2026, 12, 3, 11, 30, 0, tzinfo=IST)
SIDES = [(1, "CALL"), (-1, "PUT")]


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


def _trend_spot(direction, base=26000.0):
    """Session trends from the open to +/-0.5 % by 11:00, then holds near the extreme."""
    def f(sec_from_open):
        frac = min(sec_from_open, 6300) / 6300
        return base * (1 + direction * 0.005 * frac)
    return f


def _run(spot_fn, prem_fn, *, until=datetime(2026, 12, 3, 15, 20, tzinfo=IST), sym="NIFTY", step=50, params=None,
         lane=None):
    lane = lane or StrongIndexShadow(params or StrongIndexParams())
    ev = []
    now = OPEN
    while now <= until:
        i = int((now - OPEN).total_seconds())
        ev += lane.observe(now, _chain(sym, spot_fn(i), lambda side, itm, i=i: prem_fn(side, itm, i), step=step))
        now += timedelta(seconds=30)
    return ev


def _flat(side, itm, i):
    return 150.0 + 25.0 * itm


def _after_entry(i):
    return i - int((ENTRY - OPEN).total_seconds())


@pytest.mark.parametrize("direction,side", SIDES)
def test_context_is_mirrored(direction, side):
    p = StrongIndexParams()
    edge_pos = 0.9 if side == "CALL" else 0.1
    assert side_context(side, pos=edge_pos, day_move_pct=0.3 * direction, range_pct=0.6, p=p)
    # wrong edge, wrong day sign, or too narrow a range → no context
    assert not side_context(side, pos=1 - edge_pos, day_move_pct=0.3 * direction, range_pct=0.6, p=p)
    assert not side_context(side, pos=edge_pos, day_move_pct=-0.3 * direction, range_pct=0.6, p=p)
    assert not side_context(side, pos=edge_pos, day_move_pct=0.3 * direction, range_pct=0.05, p=p)


@pytest.mark.parametrize("direction,side", SIDES)
def test_trend_day_signals_only_on_its_side_after_1130(direction, side):
    ev = _run(_trend_spot(direction), _flat, until=datetime(2026, 12, 3, 11, 45, tzinfo=IST))
    sig = [e for e in ev if e["event"] == "SHADOW_SIGNAL"]
    assert sig and {s["side"] for s in sig} == {side}
    s = sig[0]
    assert s["at"][11:16] >= "11:30" and s["lane"] == "strong_index"
    assert -0.6 <= s["itmSteps"] <= 1.4 and s["withinLiveCap"] is True
    assert s["lots"] == int(16200 // (s["entryPremium"] * 65))
    assert (s["indexPos"] >= 0.8) if side == "CALL" else (s["indexPos"] <= 0.2)


@pytest.mark.parametrize("direction,side", SIDES)
def test_no_signal_before_1130(direction, side):
    ev = _run(_trend_spot(direction), _flat, until=datetime(2026, 12, 3, 11, 29, tzinfo=IST))
    assert not [e for e in ev if e["event"] == "SHADOW_SIGNAL"]


def test_flat_session_never_signals():
    ev = _run(lambda i: 26000.0, _flat, until=datetime(2026, 12, 3, 13, 0, tzinfo=IST))
    assert not ev


@pytest.mark.parametrize("direction,side", SIDES)
def test_spiking_option_is_not_bought(direction, side):
    def prem(s, itm, i):
        base = 150.0 + 25.0 * itm
        k = _after_entry(i)
        return base * (1 + 0.15 * min(max(k + 300, 0), 300) / 300) if k > -300 else base  # +15 % in 5 min
    ev = _run(_trend_spot(direction), prem, until=datetime(2026, 12, 3, 11, 31, tzinfo=IST))
    assert not [e for e in ev if e["event"] == "SHADOW_SIGNAL"]


@pytest.mark.parametrize("direction,side", SIDES)
def test_follow_through_quick_target_and_letrun_trail(direction, side):
    def prem(s, itm, i):
        base = 150.0 + 25.0 * itm
        k = _after_entry(i)
        if s != side or k <= 0:
            return base
        if k <= 1200:
            return base * (1 + 0.6 * k / 1200)  # +60 % in 20 min
        return base * max(1.05, 1.6 - 0.6 * (k - 1200) / 600)  # then fades back gradually
    ev = _run(_trend_spot(direction), prem, until=datetime(2026, 12, 3, 12, 15, tzinfo=IST))
    ex = {e["exitPlan"]: e for e in ev if e["event"] == "SHADOW_EXIT"}
    assert ex["quick"]["reason"] == "target" and 19 < ex["quick"]["returnPct"] < 21
    lr = ex["letrun"]
    assert lr["reason"] == "trail" and lr["peakPremium"] >= lr["entryPremium"] * 1.55
    assert 15 < lr["returnPct"] < 21 and lr["exitAt"] > ex["quick"]["exitAt"]  # rode past +20 %, kept ⅓ of +60 %
    assert lr["pnlInr"] > 0 and lr["side"] == side


@pytest.mark.parametrize("direction,side", SIDES)
def test_reversal_stops_both_plans(direction, side):
    def prem(s, itm, i):
        base = 150.0 + 25.0 * itm
        return base * 0.8 if (s == side and _after_entry(i) > 60) else base
    ev = _run(_trend_spot(direction), prem, until=datetime(2026, 12, 3, 11, 40, tzinfo=IST))
    ex = [e for e in ev if e["event"] == "SHADOW_EXIT"]
    assert {e["exitPlan"] for e in ex} == {"quick", "letrun"}
    assert all(e["reason"] == "stop" and e["pnlInr"] < 0 for e in ex)


@pytest.mark.parametrize("direction,side", SIDES)
def test_daily_stop_and_entry_cap_per_side(direction, side):
    def prem(s, itm, i):  # every entry is stopped out a minute later; next strike is taken
        base = 150.0 + 25.0 * itm
        k = _after_entry(i)
        if s != side or k < 0:
            return base
        return base * (0.8 if (k // 60) % 4 == 1 else 1.0)
    wide = dict(itm_min_steps=-3.0, itm_max_steps=3.0)  # enough distinct strikes for 4 entries
    p = StrongIndexParams(daily_stop_inr=1e9, cooldown_seconds=0, **wide)
    ev = _run(_trend_spot(direction), prem, until=datetime(2026, 12, 3, 13, 0, tzinfo=IST), params=p)
    sig = [e for e in ev if e["event"] == "SHADOW_SIGNAL" and e["side"] == side]
    assert len(sig) == p.max_entries_per_side and len({e["key"] for e in sig}) == len(sig)
    p2 = StrongIndexParams(daily_stop_inr=1.0, cooldown_seconds=0, **wide)
    ev2 = _run(_trend_spot(direction), prem, until=datetime(2026, 12, 3, 13, 0, tzinfo=IST), params=p2)
    assert sum(1 for e in ev2 if e["event"] == "SHADOW_SIGNAL" and e["side"] == side) == 1


@pytest.mark.parametrize("direction,side", SIDES)
def test_session_flat_at_1515(direction, side):
    ev = _run(_trend_spot(direction), _flat, until=datetime(2026, 12, 3, 15, 20, tzinfo=IST),
              params=StrongIndexParams(entry_from_hm="15:00", quick_hold_seconds=1e9, letrun_hold_seconds=1e9))
    ex = [e for e in ev if e["event"] == "SHADOW_EXIT"]
    assert ex and all(e["reason"] == "session_flat" and e["exitAt"][11:16] == "15:15" for e in ex)


@pytest.mark.parametrize("direction,side", SIDES)
def test_sensex_above_live_cap_is_recorded_but_tagged(direction, side):
    ev = _run(_trend_spot(direction, 84000.0), lambda s, itm, i: 700.0 + 50 * itm,
              sym="SENSEX", step=100, until=datetime(2026, 12, 3, 11, 45, tzinfo=IST))
    sig = [e for e in ev if e["event"] == "SHADOW_SIGNAL"]
    assert sig and sig[0]["side"] == side and sig[0]["withinLiveCap"] is False
    assert summarize(ev)[side]["letrun"]["closed"] == 0


def test_one_stale_row_does_not_move_the_index():
    lane = StrongIndexShadow()
    rows = _chain("NIFTY", 26000.0, lambda s, itm: 150.0)
    rows[0] = {**rows[0], "spot": 20000.0}
    lane.observe(OPEN, rows)
    assert lane._open["NIFTY"] == 26000.0 and lane._lo["NIFTY"] == 26000.0


def test_new_day_resets():
    lane = StrongIndexShadow()
    lane.observe(OPEN, _chain("NIFTY", 26000, lambda s, itm: 150.0))
    assert lane._open
    lane.observe(OPEN + timedelta(days=1), [])
    assert not lane._open and not lane._pos and not lane._side_state


def test_summary_is_per_side_and_plan():
    ev = [
        {"event": "SHADOW_SIGNAL", "side": "CALL"},
        {"event": "SHADOW_EXIT", "side": "CALL", "exitPlan": "letrun", "pnlInr": 500, "returnPct": 10, "withinLiveCap": True},
        {"event": "SHADOW_EXIT", "side": "PUT", "exitPlan": "quick", "pnlInr": -300, "returnPct": -10, "withinLiveCap": True},
    ]
    s = summarize(ev)
    assert s["signals"] == 1 and s["CALL"]["letrun"] == {"closed": 1, "wins": 1, "netInr": 500, "avgReturnPct": 10.0}
    assert s["PUT"]["quick"]["netInr"] == -300 and s["PUT"]["letrun"]["closed"] == 0


# ------------------------------------------------------------------ live hook


def _settings(tmp_path, enabled=True):
    return SimpleNamespace(trade_store_dir=str(tmp_path), radar_archive_dir="", strong_index_shadow_enabled=enabled)


def _hook(tmp_path, settings, direction=-1):
    from app.services import radar_learning

    sis._live = None
    spot_fn = _trend_spot(direction, 84000.0)
    with patch("app.services.radar_learning.get_settings", return_value=settings), patch(
        "app.services.radar_archive.get_settings", return_value=settings
    ), patch("app.config.get_settings", return_value=settings):
        now = OPEN
        while now <= datetime(2026, 12, 3, 11, 40, tzinfo=IST):
            i = int((now - OPEN).total_seconds())
            radar_learning._observe_strong_index_shadow(
                now, "2026-12-03", _chain("SENSEX", spot_fn(i), lambda s, itm: 200.0 + 30 * itm, step=100),
            )
            now += timedelta(seconds=30)
        return radar_learning.shadow_strong_index_path("2026-12-03")


@pytest.mark.parametrize("direction,side", SIDES)
def test_live_hook_writes_only_its_own_file(tmp_path, direction, side):
    path = _hook(tmp_path, _settings(tmp_path), direction)
    rows = [json.loads(x) for x in path.read_text().splitlines()]
    assert rows[0]["event"] == "SHADOW_SIGNAL" and rows[0]["side"] == side
    from app.services import radar_learning

    with patch("app.services.radar_learning.get_settings", return_value=_settings(tmp_path)), patch(
        "app.services.radar_archive.get_settings", return_value=_settings(tmp_path)
    ):
        assert not radar_learning.funnel_path("2026-12-03").exists()
        assert path in radar_learning.session_telemetry_paths("2026-12-03")


def test_live_hook_disabled_and_error_safe(tmp_path):
    assert not _hook(tmp_path, _settings(tmp_path, enabled=False)).exists()
    with patch.object(sis, "observe_tape_batch", side_effect=RuntimeError("boom")):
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
            z.writestr("shadow_strong_index.jsonl", json.dumps({"event": "SHADOW_SIGNAL"}) + "\n")
        assert radar_learning.read_strong_index_shadow("2026-12-03") == [{"event": "SHADOW_SIGNAL"}]


def test_defaults_and_live_caps_from_settings():
    from app.config import Settings

    s = Settings()
    assert s.strong_index_shadow_enabled is True
    p = sis.params_from_settings(s)
    assert p.entry_from_hm == "11:30" and p.range_edge == 0.2 and p.min_day_move_pct == 0.2 and p.max_mom5_pct == 10.0
    assert p.live_cap_sensex == s.sensex_max_option_premium_inr
    assert p.live_cap_nifty == s.max_option_premium_inr
