"""2x signal detector / paper tracker — CE and PE paired. Never orders."""

from __future__ import annotations

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from app.engines import twox_signal as tx
from app.engines.twox_signal import (
    TwoXParams,
    TwoXTracker,
    classify_shape,
    exit_floor,
    index_points_to_double,
    owner_ratchet_lock,
    stop_premium,
    summarize,
)

IST = ZoneInfo("Asia/Kolkata")
SIDES = ("CALL", "PUT")


def _t(hh: int, mm: int, ss: int = 0) -> datetime:
    return datetime(2026, 12, 28, hh, mm, ss, tzinfo=IST)


def _key(side: str, sym: str = "NIFTY") -> str:
    return f"{sym}:{side}:25000"


def _feed(tr: TwoXTracker, key: str, path: list[tuple[datetime, float]], **extra) -> list[dict]:
    out: list[dict] = []
    for when, px in path:
        out += tr.observe(when, [{"key": key, "premium": px, "spot": 25000.0, **extra}])
    return out


def _flat(start: datetime, minutes: int, px: float, step_s: int = 30) -> list[tuple[datetime, float]]:
    n = minutes * 60 // step_s
    return [(start + timedelta(seconds=i * step_s), px) for i in range(n)]


def _quiet_params() -> TwoXParams:
    return TwoXParams(budget_inr=14450.0)


@pytest.fixture(autouse=True)
def _no_capital(monkeypatch):
    monkeypatch.setattr(tx, "_lot_and_budget", lambda sym, p: (20.0 if sym == "SENSEX" else 65.0, 14450.0))


# ----------------------------------------------------------------- pure math
def test_owner_ratchet_matches_owner_examples():
    assert owner_ratchet_lock(0.49) is None
    assert owner_ratchet_lock(0.5) == pytest.approx(0.30)      # 150 -> 130
    assert owner_ratchet_lock(1.0) == pytest.approx(0.90)      # 200 -> 190
    assert owner_ratchet_lock(2.0) == pytest.approx(1.90)      # 300 -> 290


def test_exit_floor_keeps_40pct_from_15pct_then_ratchet():
    p = TwoXParams()
    assert exit_floor(p, 100.0, 114.0) is None
    assert exit_floor(p, 100.0, 120.0) == pytest.approx(108.0)
    assert exit_floor(p, 100.0, 150.0) == pytest.approx(130.0)
    assert exit_floor(p, 100.0, 200.0) == pytest.approx(190.0)


def test_stop_is_25pct_with_sensex_point_cap():
    p = TwoXParams()
    assert stop_premium(p, "NIFTY", 100.0) == pytest.approx(75.0)
    assert stop_premium(p, "SENSEX", 100.0) == pytest.approx(75.0)
    assert stop_premium(p, "SENSEX", 400.0) == pytest.approx(345.0)   # 55-pt cap beats 25 %


def test_index_points_to_double_uses_delta_and_gamma():
    # 0.5*x*0.01... delta 0.5, gamma 0 -> premium/delta
    assert index_points_to_double(50.0, 0.5, 0.0) == pytest.approx(100.0)
    x = index_points_to_double(50.0, 0.3, 0.002)
    assert 0.3 * x + 0.5 * 0.002 * x * x == pytest.approx(50.0)
    assert index_points_to_double(0.0, 0.5, 0.002) is None
    assert index_points_to_double(50.0, 0.0, 0.0) is None


@pytest.mark.parametrize(
    "kw,shape",
    [
        (dict(base=50, base_age_min=4, day_low=40, day_high_before=55, level=60, fell_pct=0, pre_range_pct=30, high_hour_before=50), "breakout"),
        (dict(base=50, base_age_min=6, day_low=40, day_high_before=90, level=58, fell_pct=0, pre_range_pct=30, high_hour_before=65), "dip"),
        (dict(base=50, base_age_min=3, day_low=50, day_high_before=90, level=58, fell_pct=40, pre_range_pct=50, high_hour_before=60), "v"),
        (dict(base=50, base_age_min=2, day_low=50, day_high_before=90, level=58, fell_pct=5, pre_range_pct=10, high_hour_before=55), "flat_vertical"),
        (dict(base=50, base_age_min=2, day_low=48, day_high_before=90, level=58, fell_pct=5, pre_range_pct=25, high_hour_before=55), "fast"),
        (dict(base=50, base_age_min=8, day_low=50, day_high_before=90, level=58, fell_pct=5, pre_range_pct=25, high_hour_before=55), "day_low"),
        (dict(base=50, base_age_min=8, day_low=48, day_high_before=90, level=58, fell_pct=5, pre_range_pct=25, high_hour_before=55), "other"),
    ],
)
def test_classify_shape(kw, shape):
    assert classify_shape(**kw) == shape


# ----------------------------------------------------------------- tape replay, CE + PE
def _breakout_path(start: datetime) -> list[tuple[datetime, float]]:
    """Flat 50-55 for 30 min (day high 55), dip to 48, launch to 56 (> day high), run to 2x, fade."""
    path = []
    for i in range(60):
        path.append((start + timedelta(seconds=30 * i), 50.0 if i % 2 else 55.0))
    t = start + timedelta(minutes=30)
    path += [(t, 48.0), (t + timedelta(seconds=30), 49.0), (t + timedelta(minutes=1), 56.0)]
    t += timedelta(minutes=1)
    for px in (70, 85, 100, 121, 118, 110):
        t += timedelta(minutes=1)
        path.append((t, float(px)))
    return path


@pytest.mark.parametrize("side", SIDES)
def test_breakout_launch_is_2x_signal_and_followed_to_profit_lock(side):
    tr = TwoXTracker(_quiet_params())
    rows = _feed(tr, _key(side), _breakout_path(_t(10, 0)))
    sig = [r for r in rows if r["status"] == "signal"]
    assert len(sig) == 1
    s = sig[0]
    assert s["shape"] == "breakout" and s["grade"] == "2X" and s["side"] == side
    assert s["observedPremium"] == 56.0 and s["late"] is False and s["solo"] is True
    assert s["stopPremium"] == pytest.approx(56.28 * 0.75, rel=1e-3)
    closed = [r for r in rows if r["status"] == "closed"]
    assert len(closed) == 1
    c = closed[0]
    assert c["exit"]["reason"] == "profit_lock"
    assert c["hit2x"] is True and c["hit1_5x"] is True and c["hit3x"] is False
    assert c["resultPct"] > 50.0
    assert c["pnlSizedInr"] > 0


@pytest.mark.parametrize("side", SIDES)
def test_launch_below_day_high_is_watch_not_2x(side):
    tr = TwoXTracker(_quiet_params())
    path = _breakout_path(_t(10, 0))[:63]
    rows = _feed(tr, _key(side), path, sessionPeak=90.0)
    sig = [r for r in rows if r["status"] == "signal"]
    assert len(sig) == 1 and sig[0]["grade"] == "WATCH" and sig[0]["shape"] != "breakout"


@pytest.mark.parametrize("side", SIDES)
def test_no_signal_before_warmup_or_outside_window(side):
    tr = TwoXTracker(_quiet_params())
    # only 5 minutes of tape before the jump: no 15-min low yet
    path = _flat(_t(10, 30), 5, 50.0) + [(_t(10, 35, 30), 48.0), (_t(10, 36), 60.0)]
    assert not [r for r in _feed(tr, _key(side), path) if r["status"] == "signal"]
    tr2 = TwoXTracker(_quiet_params())
    late = _breakout_path(_t(14, 40))      # launch lands after 15:00
    assert not [r for r in _feed(tr2, _key(side), late) if r["status"] == "signal"]


@pytest.mark.parametrize("side", SIDES)
def test_stop_then_same_strike_can_signal_again(side):
    """Re-entry: after a stop the same strike fires again on a fresh launch."""
    tr = TwoXTracker(_quiet_params())
    path = _breakout_path(_t(10, 0))[:63]               # signal at 56
    t = path[-1][0]
    for px in (52.0, 47.0, 41.0):                        # stop at ~42.2
        t += timedelta(minutes=1)
        path.append((t, px))
    for px in (44.0, 45.0, 44.5, 46.0, 45.0, 44.0, 45.0, 44.5):
        t += timedelta(minutes=1)
        path.append((t, px))
    t += timedelta(minutes=1)
    path.append((t, 62.0))                               # fresh launch above the 56 day high
    t += timedelta(minutes=1)
    path.append((t, 66.0))
    rows = _feed(tr, _key(side), path)
    closed = [r for r in rows if r["status"] == "closed"]
    sig = [r for r in rows if r["status"] == "signal"]
    assert closed and closed[0]["exit"]["reason"] == "stop" and closed[0]["resultPct"] < 0
    assert len(sig) == 2
    assert sig[1]["shape"] == "breakout"        # 62 > the earlier day high 56


@pytest.mark.parametrize("side", SIDES)
def test_no_repeat_signal_while_still_above_launch_level(side):
    tr = TwoXTracker(_quiet_params())
    path = _breakout_path(_t(10, 0))[:63]
    t = path[-1][0]
    for px in (61.0, 62.0, 63.0, 64.0):
        t += timedelta(seconds=30)
        path.append((t, px))
    rows = _feed(tr, _key(side), path)
    assert len([r for r in rows if r["status"] == "signal"]) == 1


@pytest.mark.parametrize("side", SIDES)
def test_late_observed_price_is_flagged_and_not_in_solo_book(side):
    tr = TwoXTracker(_quiet_params())
    path = _breakout_path(_t(10, 0))[:62] + [(_t(10, 31), 70.0)]   # jumps 27 % past the trigger
    rows = _feed(tr, _key(side), path)
    s = [r for r in rows if r["status"] == "signal"][0]
    assert s["fillGapPct"] > 5.0 and s["late"] is True and s["solo"] is False


@pytest.mark.parametrize("side", SIDES)
def test_open_signal_flattens_at_15_15(side):
    tr = TwoXTracker(_quiet_params())
    path = _breakout_path(_t(14, 20))[:63]          # signal at 14:51
    path += [(_t(15, 0), 64.0), (_t(15, 15), 63.0)]
    rows = _feed(tr, _key(side), path)
    closed = [r for r in rows if r["status"] == "closed"]
    assert closed and closed[0]["exit"]["reason"] == "flat_15_15"


def test_one_at_a_time_book_skips_a_second_2x_while_first_is_open():
    tr = TwoXTracker(_quiet_params())
    a, b = _key("CALL"), "SENSEX:PUT:80000"
    pa = _breakout_path(_t(10, 0))[:63]
    out = []
    for when, px in pa:
        out += tr.observe(when, [{"key": a, "premium": px}, {"key": b, "premium": px}])
    sig = [r for r in out if r["status"] == "signal"]
    assert len(sig) == 2
    assert sum(1 for r in sig if r["solo"]) == 1


def test_greeks_lookup_feeds_index_points_to_double():
    tr = TwoXTracker(_quiet_params())
    rows = []
    for when, px in _breakout_path(_t(10, 0))[:63]:
        rows += tr.observe(when, [{"key": _key("CALL"), "premium": px, "spot": 25000.0}],
                           lambda s, sd, k: {"delta": 0.4, "gamma": 0.001, "source": "test"})
    s = [r for r in rows if r["status"] == "signal"][0]
    x = s["indexPtsTo2x"]
    assert 0.4 * x + 0.5 * 0.001 * x * x == pytest.approx(56.28, rel=1e-2)
    assert s["greeksSource"] == "test" and s["indexPctTo2x"] == pytest.approx(x / 25000 * 100, rel=1e-2)


def test_summarize_splits_shapes_sides_and_solo_book():
    rows = []
    for side in SIDES:
        tr = TwoXTracker(_quiet_params())
        rows += _feed(tr, _key(side), _breakout_path(_t(10, 0)))
    out = summarize(rows)
    assert out["signals"] == 2 and out["twoXSignals"] == 2
    assert out["twoX"]["oneAtATimeCall"]["closed"] == 1 and out["twoX"]["oneAtATimePut"]["closed"] == 1
    assert out["twoX"]["oneAtATime"]["closed"] == 2
    assert out["twoX"]["everySignal"]["hit2x"] == 2
    assert out["byShape"]["breakout"]["signals"] == 2


def test_day_roll_resets_state():
    tr = TwoXTracker(_quiet_params())
    _feed(tr, _key("CALL"), _breakout_path(_t(10, 0))[:63])
    assert tr.signals
    tr.observe(datetime(2026, 12, 29, 9, 16, tzinfo=IST), [{"key": _key("CALL"), "premium": 40.0}])
    assert tr.signals == [] and tr._open == {}


# ----------------------------------------------------------------- module API / wiring
def test_observe_tape_batch_never_raises_and_respects_switch(monkeypatch):
    tx.reset_for_tests()
    monkeypatch.setattr(tx, "enabled", lambda settings=None: True)
    assert tx.observe_tape_batch(_t(10, 0), [{"key": None, "premium": "x"}, {}]) == []
    monkeypatch.setattr(tx, "enabled", lambda settings=None: False)
    assert tx.observe_tape_batch(_t(10, 0), [{"key": _key("CALL"), "premium": 50.0}]) == []
    tx.reset_for_tests()


def test_live_view_and_status_summary(monkeypatch):
    tx.reset_for_tests()
    monkeypatch.setattr(tx, "params_from_settings", lambda settings=None: _quiet_params())
    monkeypatch.setattr(tx, "enabled", lambda settings=None: True)
    for when, px in _breakout_path(_t(10, 0)):
        tx.observe_tape_batch(when, [{"key": _key("PUT"), "premium": px}])
    view = tx.live_view()
    assert view["twoXRows"] and view["twoXRows"][0]["status"] == "closed"
    assert view["recentRows"]
    st = tx.status_summary()
    assert st["ordersPlaced"] is False and st["today"]["twoX"]["oneAtATime"]["closed"] == 1
    tx.reset_for_tests()


def test_radar_learning_wiring_roundtrip(tmp_path, monkeypatch):
    from app.services import radar_learning as rl

    monkeypatch.setattr(rl, "_telemetry_dir", lambda: tmp_path)
    p = rl.twox_signal_path("2026-12-28")
    assert p in rl.session_telemetry_paths("2026-12-28")
    rl.record_twox_signal("2026-12-28", [{"event": tx.EVENT, "status": "signal", "key": "k"}], _t(10, 0))
    rows = rl.read_twox_signal("2026-12-28")
    assert rows and rows[0]["key"] == "k"
    with pytest.raises(ValueError):
        rl.twox_signal_path("bad")


def test_status_flag_on_deployment_page():
    from app.config import Settings
    from app.routers.health import _twox_signal_status

    out = _twox_signal_status(Settings())
    assert out["enabled"] is True and out["ordersPlaced"] is False
    assert out["rule"]["stopPct"] == 25.0 and out["rule"]["launchPct"] == 15.0


@pytest.mark.parametrize("side", SIDES)
def test_contract_budget_cannot_buy_never_signals(side, monkeypatch):
    """Deep-ITM / stale-priced contracts: one lot costs more than the budget -> no signal at all."""
    monkeypatch.setattr(tx, "_lot_and_budget", lambda sym, p: (65.0, 1000.0))   # 1 lot of 56 costs 3,640
    tr = TwoXTracker(_quiet_params())
    rows = _feed(tr, _key(side), _breakout_path(_t(10, 0))[:63])
    assert rows == [] and tr._solo_busy_until == 0.0


@pytest.mark.parametrize("side", SIDES)
def test_breakout_with_zero_lots_under_risk_limit_is_watch_and_keeps_slot_free(side):
    """Affordable but one lot risks more than the per-trade risk -> WATCH, not 2X, slot stays free."""
    tr = TwoXTracker(TwoXParams(risk_per_trade_inr=500.0))      # 1 lot risks ~915
    rows = _feed(tr, _key(side), _breakout_path(_t(10, 0))[:63])
    s = [r for r in rows if r["status"] == "signal"][0]
    assert s["shape"] == "breakout" and s["lots"] == 0
    assert s["grade"] == "WATCH" and s["solo"] is False
    assert tr._solo_busy_until == 0.0


@pytest.mark.parametrize("side", SIDES)
def test_live_greeks_lookup_uses_system_snapshot_math(side):
    """observe_tape_batch path: snapshot ATM greeks via peak_prediction.resolve_strike_greeks."""
    from types import SimpleNamespace

    snap = SimpleNamespace(greeks=SimpleNamespace(delta=0.5, gamma=0.002), spot=25000.0, atmStrike=25000)
    lookup = tx._greeks_lookup({"NIFTY": snap})
    g = lookup("NIFTY", side, 25000.0)
    assert g["delta"] > 0 and g["gamma"] > 0 and g["source"] != "default"
    assert tx._greeks_lookup(None) is None
    tr = TwoXTracker(_quiet_params())
    rows = []
    for when, px in _breakout_path(_t(10, 0))[:63]:
        rows += tr.observe(when, [{"key": _key(side), "premium": px, "spot": 25000.0}], lookup)
    s = [r for r in rows if r["status"] == "signal"][0]
    assert s["indexPtsTo2x"] is not None and s["indexPtsTo2x"] > 0
