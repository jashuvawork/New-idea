"""2x signal detector / paper tracker — CE and PE paired. Never orders."""

from __future__ import annotations

import dataclasses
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
# every paper book's exit plans: trail, +50 %, 2x, the split plan (half at +75 %, rest 2x), the peak
# plan (hold to 2x, then 12 % under the highest price) and the step plan (stop climbs in steps from 2x)
SPLIT = "h75"
PEAK = "p12"
STEP = "s50"
PLANS = ["trail", "50", "100", SPLIT, PEAK, STEP]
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
    """Older book tests: no best book (best_bands empty), so their exact book sets stay as written."""
    return TwoXParams(budget_inr=14450.0, best_bands=())


def _best_params() -> TwoXParams:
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
    assert rows == [] and all(b["busy"] == 0.0 for b in tr._books.values())


@pytest.mark.parametrize("side", SIDES)
def test_breakout_with_zero_lots_under_risk_limit_is_watch_and_keeps_slot_free(side):
    """Affordable but one lot risks more than the per-trade risk -> WATCH, not 2X, slot stays free."""
    tr = TwoXTracker(TwoXParams(risk_per_trade_inr=500.0))      # 1 lot risks ~915
    rows = _feed(tr, _key(side), _breakout_path(_t(10, 0))[:63])
    s = [r for r in rows if r["status"] == "signal"][0]
    assert s["shape"] == "breakout" and s["lots"] == 0
    assert s["grade"] == "WATCH" and s["solo"] is False and s["books"] == {}
    assert all(b["busy"] == 0.0 for b in tr._books.values())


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


# ----------------------------------------------------------------- with-the-day entry + target exits
def _feed_open(tr, key, path, *, spot, index_open, **extra):
    out = []
    for when, px in path:
        out += tr.observe(
            when, [{"key": key, "premium": px, "spot": spot, **extra}], None,
            (lambda sym: index_open) if index_open is not None else None,
        )
    return out


def _sgn(side):
    return 1.0 if side == "CALL" else -1.0


@pytest.mark.parametrize("side", SIDES)
def test_with_day_entry_grades_2x_when_index_moved_our_way(side):
    """CALL with index +1 % since open / PUT with index -1 %: launch below day high still grades 2X."""
    tr = TwoXTracker(_quiet_params())
    rows = _feed_open(tr, _key(side), _breakout_path(_t(10, 0))[:63],
                      spot=25000.0 * (1 + 0.01 * _sgn(side)), index_open=25000.0, sessionPeak=90.0)
    s = [r for r in rows if r["status"] == "signal"][0]
    assert s["shape"] != "breakout"
    assert s["entryTypes"] == ["with_day"] and s["grade"] == "2X"
    # its own book takes it; the original breakout book (solo) does not
    assert s["books"] == {"with_day": PLANS} and s["solo"] is False
    assert s["indexFromOpenPct"] == pytest.approx(1.0, abs=1e-3)


@pytest.mark.parametrize("side", SIDES)
def test_with_day_not_given_against_the_day_or_below_threshold(side):
    for move in (-0.01, 0.005):          # against the day; our way but only 0.5 %
        tr = TwoXTracker(_quiet_params())
        rows = _feed_open(tr, _key(side), _breakout_path(_t(10, 0))[:63],
                          spot=25000.0 * (1 + move * _sgn(side)), index_open=25000.0, sessionPeak=90.0)
        s = [r for r in rows if r["status"] == "signal"][0]
        assert s["entryTypes"] == [] and s["grade"] == "WATCH" and s["solo"] is False and s["books"] == {}


@pytest.mark.parametrize("side", SIDES)
def test_no_index_open_means_no_with_day_but_breakout_still_2x(side):
    tr = TwoXTracker(_quiet_params())
    rows = _feed_open(tr, _key(side), _breakout_path(_t(10, 0))[:63], spot=25300.0, index_open=None)
    s = [r for r in rows if r["status"] == "signal"][0]
    assert s["entryTypes"] == ["breakout"] and s["indexFromOpenPct"] is None and s["grade"] == "2X"


@pytest.mark.parametrize("side", SIDES)
def test_breakout_and_with_day_both_listed(side):
    tr = TwoXTracker(_quiet_params())
    rows = _feed_open(tr, _key(side), _breakout_path(_t(10, 0))[:63],
                      spot=25000.0 * (1 + 0.012 * _sgn(side)), index_open=25000.0)
    s = [r for r in rows if r["status"] == "signal"][0]
    assert s["entryTypes"] == ["breakout", "with_day"]
    assert s["ranFromLowPct"] == pytest.approx((56.0 / 48.0 - 1) * 100, abs=0.1)
    assert not any(k.startswith("_") for k in s)


@pytest.mark.parametrize("side", SIDES)
def test_targets_50_and_2x_hit_and_peak_after_main_exit(side):
    """Main exit locks profit at 110; +50 % target hit at 85, 2x target hit at 121; followed to 15:15."""
    tr = TwoXTracker(_quiet_params())
    path = _breakout_path(_t(10, 0)) + [(_t(11, 0), 105.0), (_t(15, 15), 100.0)]
    rows = _feed(tr, _key(side), path)
    closed = [r for r in rows if r["status"] == "closed"][0]
    assert closed["exit"]["reason"] == "profit_lock" and closed["resultPct"] < 100.0
    fol = [r for r in rows if r["status"] == "followup"]
    assert len(fol) == 1
    f = fol[0]
    assert f["targets"]["50"]["reason"] == "target" and f["targets"]["50"]["resultPct"] == 50.0
    assert f["targets"]["100"]["reason"] == "target" and f["targets"]["100"]["resultPct"] == 100.0
    assert f["peakAfterSignal"] == pytest.approx(121.0 / 56.28, rel=1e-3) and f["reached2x"] is True
    assert f["targets"]["100"]["pnlSizedInr"] > f["targets"]["50"]["pnlSizedInr"] > 0
    assert not any(k.startswith("_") for k in f)


@pytest.mark.parametrize("side", SIDES)
def test_targets_stop_and_flat(side):
    tr = TwoXTracker(_quiet_params())
    path = _breakout_path(_t(10, 0))[:63] + [(_t(10, 40), 41.0), (_t(15, 15), 70.0)]
    f = [r for r in _feed(tr, _key(side), path) if r["status"] == "followup"][0]
    assert f["targets"]["50"]["reason"] == "stop" and f["targets"]["100"]["reason"] == "stop"
    assert f["targets"]["50"]["resultPct"] < 0
    tr2 = TwoXTracker(_quiet_params())
    path2 = _breakout_path(_t(10, 0))[:63] + [(_t(12, 0), 70.0), (_t(15, 15), 66.0)]
    f2 = [r for r in _feed(tr2, _key(side), path2) if r["status"] == "followup"][0]
    assert f2["targets"]["50"]["reason"] == "flat_15_15"
    assert f2["targets"]["50"]["resultPct"] == pytest.approx((66.0 / 56.28 - 1) * 100, abs=0.01)


def test_watch_signals_are_not_followed_for_targets():
    tr = TwoXTracker(_quiet_params())
    path = _breakout_path(_t(10, 0))[:63] + [(_t(15, 15), 60.0)]
    rows = _feed(tr, _key("CALL"), path, sessionPeak=90.0)
    assert [r["grade"] for r in rows if r["status"] == "signal"] == ["WATCH"]
    assert not [r for r in rows if r["status"] == "followup"]


def test_target_books_one_at_a_time_slot_frees_after_target():
    tr = TwoXTracker(_quiet_params())
    a, b = _key("CALL"), "SENSEX:PUT:80000"
    out = []
    for when, px in _breakout_path(_t(10, 0))[:63]:           # both signal at 10:31
        out += tr.observe(when, [{"key": a, "premium": px}, {"key": b, "premium": px}])
    sig = [r for r in out if r["status"] == "signal"]
    assert len(sig) == 2
    assert [r["books"] for r in sig] == [{"breakout": PLANS}, {}]
    out += tr.observe(_t(10, 40), [{"key": a, "premium": 90.0}, {"key": b, "premium": 90.0}])   # +50 % hit
    assert tr._books[("breakout", "50")]["busy"] < float("inf")
    assert tr._books[("breakout", "100")]["busy"] == float("inf")
    assert tr._books[("breakout", "50")]["dayPnl"] > 0


@pytest.mark.parametrize("side", SIDES)
def test_entry_type_books_do_not_crowd_each_other(side):
    """A with-day trade open in its own book never stops the breakout book from taking a breakout."""
    tr = TwoXTracker(_quiet_params())
    wd, bo = _key(side), "SENSEX:" + side + ":80000"
    out = []
    move = 1 + 0.01 * _sgn(side)
    opens = {"NIFTY": 25000.0, "SENSEX": 80000.0}
    for when, px in _breakout_path(_t(10, 0))[:63]:
        # with-day-only strike first (its day high is 90, so no breakout), then a breakout strike
        cs = [{"key": wd, "premium": px, "spot": 25000.0 * move, "sessionPeak": 90.0},
              {"key": bo, "premium": px, "spot": 80000.0 * move}]
        out += tr.observe(when, cs, None, opens.get)
    sig = {r["key"]: r for r in out if r["status"] == "signal"}
    assert len(sig) == 2 and sig[wd]["signalAt"] == sig[bo]["signalAt"]
    assert sig[wd]["books"] == {"with_day": PLANS}
    assert sig[bo]["entryTypes"] == ["breakout", "with_day"]
    assert sig[bo]["books"] == {"breakout": PLANS} and sig[bo]["solo"] is True


@pytest.mark.parametrize("side", SIDES)
def test_daily_stop_closes_a_book_for_the_day(side):
    """Once a book's realised loss today reaches the daily stop it takes nothing new; other books go on."""
    tr = TwoXTracker(TwoXParams(daily_stop_inr=500.0))
    k1, k2 = _key(side), "SENSEX:" + side + ":80000"
    rows = _feed(tr, k1, _breakout_path(_t(10, 0))[:63] + [(_t(10, 40), 41.0)])     # stopped out
    first = [r for r in rows if r["status"] == "closed"][0]
    assert first["exit"]["reason"] == "stop" and first["pnlSizedInr"] < -500.0
    assert tr._books[("breakout", "trail")]["dayPnl"] < -500.0
    later = [(w.replace(hour=11), px) for w, px in _breakout_path(_t(10, 0))[:63]]
    rows2 = _feed(tr, k2, later)
    s = [r for r in rows2 if r["status"] == "signal"][0]
    assert s["grade"] == "2X" and s["books"] == {} and s["solo"] is False
    assert tr._books[("with_day", "trail")]["busy"] == 0.0           # untouched book still free
    tr.observe(_t(9, 20).replace(day=_t(9, 20).day + 1), [])          # next day: books reset
    assert tr._books[("breakout", "trail")] == {"busy": 0.0, "dayPnl": 0.0}


def test_daily_stop_follows_live_capital_book():
    from mock_defaults import settings_mock

    s = settings_mock(daily_loss_stop_capital_pct=0.25, max_sizing_capital_inr=17000.0)
    assert tx.params_from_settings(s).daily_stop_inr == pytest.approx(4250.0)
    s0 = settings_mock(daily_loss_stop_capital_pct=0.0, daily_loss_stop_inr=0.0)
    assert tx.params_from_settings(s0).daily_stop_inr == TwoXParams().daily_stop_inr


def test_summary_books_per_entry_type_and_exit():
    rows = []
    for side in SIDES:
        tr = TwoXTracker(_quiet_params())
        path = _breakout_path(_t(10, 0)) + [(_t(15, 15), 100.0)]
        rows += _feed_open(tr, _key(side), path, spot=25000.0 * (1 + 0.01 * _sgn(side)), index_open=25000.0)
    out = summarize(rows)
    for et in ("breakout", "with_day"):
        assert out["books"][et]["50"]["hitTarget"] == 2 and out["books"][et]["100"]["hitTarget"] == 2
        assert out["books"][et]["trail"]["closed"] == 2 and out["books"][et]["trail"]["wins"] == 2
    assert out["twoX"]["oneAtATime"] == out["books"]["breakout"]["trail"]
    assert out["targetsEverySignal"]["100"]["hitTarget"] == 2
    assert out["byEntryType"]["breakout"]["signals"] == 2 and out["byEntryType"]["with_day"]["reached2x"] == 2
    assert out["twoX"]["reached2xAfterSignal"] == 2


def test_summary_books_exist_before_any_trade():
    out = summarize([])
    assert set(out["books"]) == {
        "breakout", "with_day", "gap_fade", "range_break", "early", "best", "best_paused", "predict_ce",
        "predict_pe", "turn_ce", "turn_pe", "near_base_call", "sweet_spot_2x",
    }
    assert set(out["books"]["breakout"]) == set(PLANS)
    assert out["books"]["with_day"]["50"]["closed"] == 0


def test_live_view_rows_carry_targets_and_module_passes_index_open(monkeypatch):
    tx.reset_for_tests()
    monkeypatch.setattr(tx, "params_from_settings", lambda settings=None: _quiet_params())
    monkeypatch.setattr(tx, "enabled", lambda settings=None: True)
    import app.engines.index_tick_helpers as ith

    monkeypatch.setattr(ith, "resolve_index_session", lambda sym, snap=None: {"open": 25000.0})
    for when, px in _breakout_path(_t(10, 0))[:63]:
        tx.observe_tape_batch(when, [{"key": _key("PUT"), "premium": px, "spot": 24700.0}])
    view = tx.live_view()
    r = view["twoXRows"][0]
    assert r["entryTypes"] == ["breakout", "with_day"]
    assert set(r["targets"]) == {"50", "100", SPLIT, PEAK, STEP} and r["peakAfterSignal"] == pytest.approx(1.0)
    assert view["bookRows"] == view["breakoutRows"] == view["withDayRows"] == [r]
    assert r["books"] == {"breakout": PLANS, "with_day": PLANS}
    st = tx.status_summary()
    assert "books" in st["today"] and st["today"]["byEntryType"]["with_day"] == 1
    assert st["rule"]["dailyStopInr"] == _quiet_params().daily_stop_inr
    assert "with the day" in st["rule"]["entryTypes"]
    tx.reset_for_tests()


def test_index_open_lookup_failure_is_safe():
    tr = TwoXTracker(_quiet_params())

    def boom(sym):
        raise RuntimeError("no tape")

    rows = []
    for when, px in _breakout_path(_t(10, 0))[:63]:
        rows += tr.observe(when, [{"key": _key("CALL"), "premium": px, "spot": 25300.0}], None, boom)
    s = [r for r in rows if r["status"] == "signal"][0]
    assert s["entryTypes"] == ["breakout"] and s["indexFromOpenPct"] is None


def test_module_reloads_settings_at_new_session(monkeypatch):
    tx.reset_for_tests()
    monkeypatch.setattr(tx, "enabled", lambda settings=None: True)
    calls = []

    def fake(settings=None):
        calls.append(1)
        return TwoXParams(daily_stop_inr=1000.0 * len(calls))

    monkeypatch.setattr(tx, "params_from_settings", fake)
    tx.observe_tape_batch(_t(10, 0), [])
    tx.observe_tape_batch(_t(10, 1), [])
    assert len(calls) == 2 and tx._instance().p.daily_stop_inr == 2000.0   # created, then once for the day
    tx.observe_tape_batch(_t(10, 0).replace(day=_t(10, 0).day + 1), [])
    assert len(calls) == 3 and tx._instance().p.daily_stop_inr == 3000.0
    tx.reset_for_tests()


@pytest.mark.parametrize("side", SIDES)
def test_live_view_lists_are_trimmed_per_type(side, monkeypatch):
    """Many with-day rows must not push the breakout rows out of the breakout list."""
    tx.reset_for_tests()
    monkeypatch.setattr(tx, "params_from_settings", lambda settings=None: _quiet_params())
    monkeypatch.setattr(tx, "enabled", lambda settings=None: True)
    import app.engines.index_tick_helpers as ith

    monkeypatch.setattr(ith, "resolve_index_session", lambda sym, snap=None: {"open": 25000.0})
    spot = 25000.0 * (1 + 0.01 * _sgn(side))
    keys = [f"NIFTY:{side}:{25000 + 50 * i}" for i in range(6)]
    for when, px in _breakout_path(_t(10, 0))[:63]:
        cs = [{"key": k, "premium": px, "spot": spot, "sessionPeak": 90.0} for k in keys[1:]]   # with-day only
        cs.insert(0, {"key": keys[0], "premium": px, "spot": spot})                            # breakout
        tx.observe_tape_batch(when, cs)
    view = tx.live_view(limit=3)
    assert len(view["twoXRows"]) == 3 and len(view["withDayRows"]) == 3
    assert [r["key"] for r in view["breakoutRows"]] == [keys[0]]
    # the breakout strike is also with the day and comes first, so it fills both books
    assert [r["key"] for r in view["bookRows"]] == [keys[0]]
    assert view["bookRows"][0]["books"] == {"breakout": PLANS, "with_day": PLANS}
    tx.reset_for_tests()


@pytest.mark.parametrize("side", SIDES)
def test_zero_daily_stop_means_no_stop_not_no_trades(side):
    tr = TwoXTracker(TwoXParams(daily_stop_inr=0.0, best_bands=()))
    s = [r for r in _feed(tr, _key(side), _breakout_path(_t(10, 0))[:63]) if r["status"] == "signal"][0]
    assert s["books"] == {"breakout": PLANS} and s["solo"] is True


# ----------------------------------------------------------------- archived-strike rows (stale index price)
def _feed_archived(tr, side, live_spot, archived_spot, *, live_every=1):
    """Contract under test arrives as an archived-strike fallback row; a live row of the same
    index (another strike) carries the true index price every `live_every` batches."""
    out = []
    for n, (when, px) in enumerate(_breakout_path(_t(10, 0))[:63]):
        cs = [{"key": _key(side), "premium": px, "spot": archived_spot, "sessionPeak": 90.0,
               "archivedTickFallback": True}]
        if live_spot is not None and n % live_every == 0:
            cs.append({"key": "NIFTY:" + side + ":30000", "premium": 1.0, "spot": live_spot})
        out += tr.observe(when, cs, None, lambda sym: 25000.0)
    return [r for r in out if r["status"] == "signal" and r["key"] == _key(side)][0]


@pytest.mark.parametrize("side", SIDES)
def test_archived_row_stale_index_price_is_ignored(side):
    """Archived row says the index is 1.2 % our way, live rows say flat -> no with-day."""
    tr = TwoXTracker(_quiet_params())
    s = _feed_archived(tr, side, live_spot=25000.0, archived_spot=25000.0 * (1 + 0.012 * _sgn(side)))
    assert s["indexSpot"] == 25000.0 and s["indexFromOpenPct"] == pytest.approx(0.0)
    assert s["entryTypes"] == [] and s["grade"] == "WATCH"


@pytest.mark.parametrize("side", SIDES)
def test_archived_row_uses_recent_live_index_price(side):
    """No live row in this batch, but one 30 s ago -> its price is used (here: with the day)."""
    tr = TwoXTracker(_quiet_params())
    live = 25000.0 * (1 + 0.01 * _sgn(side))
    s = _feed_archived(tr, side, live_spot=live, archived_spot=25000.0, live_every=2)   # batches are 30 s apart
    assert s["indexSpot"] == pytest.approx(live) and s["entryTypes"] == ["with_day"]


@pytest.mark.parametrize("side", SIDES)
def test_no_live_index_price_means_no_with_day(side):
    tr = TwoXTracker(_quiet_params())
    s = _feed_archived(tr, side, live_spot=None, archived_spot=25000.0 * (1 + 0.012 * _sgn(side)))
    assert s["indexSpot"] == 0.0 and s["indexFromOpenPct"] is None and s["entryTypes"] == []


# ------------------------------------------------- skip rules + capital-scaled risk (paper books)
_REAL_SIZING = tx._lot_and_budget


def _feed_spot(tr, key, path, spot_at, **extra):
    """Feed one strike; the index price at each tick comes from spot_at(when) (None = no price)."""
    out = []
    for when, px in path:
        c = {"key": key, "premium": px, **extra}
        spot = spot_at(when)
        if spot is not None:
            c["spot"] = spot
        out += tr.observe(when, [c])
    return out


def _sig(rows, key=None):
    return [r for r in rows if r["status"] == "signal" and (key is None or r["key"] == key)][0]


def _against_5m(side):
    """Index flat at 25000, then 0.2 % against the side from 10:27 (signal fires at 10:31)."""
    return lambda when: 25000.0 * (1 - 0.002 * _sgn(side)) if when >= _t(10, 27) else 25000.0


@pytest.mark.parametrize("side", SIDES)
def test_index_against_last_5_min_skips_the_books(side):
    """CALL while the index fell over the last 5 min / PUT while it rose: no book trade."""
    tr = TwoXTracker(_quiet_params())
    s = _sig(_feed_spot(tr, _key(side), _breakout_path(_t(10, 0))[:63], _against_5m(side)))
    assert s["grade"] == "2X" and s["entryTypes"] == ["breakout"]
    assert s["skipReasons"] == ["index_against_5m"]
    assert s["indexMove5mPct"] == pytest.approx(-0.2, abs=1e-3)
    assert s["books"] == {} and s["solo"] is False
    assert all(not b["busy"] for b in tr._books.values())


@pytest.mark.parametrize("side", SIDES)
def test_index_with_us_last_5_min_keeps_the_books(side):
    tr = TwoXTracker(_quiet_params())
    with_us = lambda when: 25000.0 * (1 + 0.002 * _sgn(side)) if when >= _t(10, 27) else 25000.0
    s = _sig(_feed_spot(tr, _key(side), _breakout_path(_t(10, 0))[:63], with_us))
    assert s["skipReasons"] == [] and s["indexMove5mPct"] == pytest.approx(0.2, abs=1e-3)
    assert s["books"] == {"breakout": PLANS} and s["solo"] is True


@pytest.mark.parametrize("side", SIDES)
@pytest.mark.parametrize("otm_pct, skipped", [(2.5, True), (1.8, False), (-3.0, False)])
def test_far_out_of_the_money_strike_skips_the_books(side, otm_pct, skipped):
    """Strike 25000; the index is placed so the strike is otm_pct % out of the money for the side
    (negative = in the money). More than 2 % out: no book trade."""
    spot = 25000.0 / (1 + otm_pct / 100 * _sgn(side))
    tr = TwoXTracker(_quiet_params())
    s = _sig(_feed_spot(tr, _key(side), _breakout_path(_t(10, 0))[:63], lambda when: spot))
    assert s["grade"] == "2X"
    assert s["otmPct"] == pytest.approx(otm_pct, abs=0.01)
    if skipped:
        assert s["skipReasons"] == ["far_otm"] and s["books"] == {}
    else:
        assert s["skipReasons"] == [] and s["books"] == {"breakout": PLANS}


@pytest.mark.parametrize("side", SIDES)
def test_skipped_signal_leaves_the_book_free_for_the_next(side):
    """A far-OTM launch is skipped without taking the book's slot: a near-money launch in the same
    batch is still bought."""
    far = f"NIFTY:{side}:{26000 if side == 'CALL' else 24000}"      # 4 % out of the money
    near = _key(side)
    tr = TwoXTracker(_quiet_params())
    out = []
    for when, px in _breakout_path(_t(10, 0))[:63]:
        out += tr.observe(when, [{"key": far, "premium": px, "spot": 25000.0},
                                 {"key": near, "premium": px, "spot": 25000.0}])
    a, b = _sig(out, far), _sig(out, near)
    assert a["signalAt"] == b["signalAt"]
    assert a["skipReasons"] == ["far_otm"] and a["books"] == {}
    assert b["skipReasons"] == [] and b["books"] == {"breakout": PLANS}


@pytest.mark.parametrize("side", SIDES)
def test_unknown_index_price_does_not_skip(side):
    """No live index price: the rules cannot judge, so they do not skip (as in the study)."""
    tr = TwoXTracker(_quiet_params())
    s = _sig(_feed_spot(tr, _key(side), _breakout_path(_t(10, 0))[:63], lambda when: None))
    assert s["indexMove5mPct"] is None and s["otmPct"] is None and s["skipReasons"] == []
    assert s["books"] == {"breakout": PLANS}


@pytest.mark.parametrize("side", SIDES)
def test_index_price_older_than_the_window_is_not_used_for_the_5_min_move(side):
    """Live index price missing 10:20-10:31 except the signal minute: no 5-min reference, no skip."""
    tr = TwoXTracker(_quiet_params())
    gap = lambda when: None if _t(10, 20) <= when < _t(10, 30, 30) else 25000.0 * (
        1 - 0.002 * _sgn(side) if when >= _t(10, 30, 30) else 1)
    s = _sig(_feed_spot(tr, _key(side), _breakout_path(_t(10, 0))[:63], gap))
    assert s["indexMove5mPct"] is None and "index_against_5m" not in s["skipReasons"]


@pytest.mark.parametrize("side", SIDES)
def test_skip_rules_off_keeps_the_books(side):
    tr = TwoXTracker(TwoXParams(skip_rules=False))
    s = _sig(_feed_spot(tr, _key(side), _breakout_path(_t(10, 0))[:63], _against_5m(side)))
    assert s["skipReasons"] == [] and s["indexMove5mPct"] == pytest.approx(-0.2, abs=1e-3)
    # Each side's predict book buys its 2X launch at once (CE and PE, paper).
    assert s["books"] == {
        "breakout": PLANS, "best": PLANS, ("predict_ce" if side == "CALL" else "predict_pe"): PLANS,
    }


@pytest.mark.parametrize("side", SIDES)
def test_skipped_signals_are_followed_and_counted(side):
    """Skipped signals are still followed to 15:15 so the rules can be judged forward."""
    tr = TwoXTracker(_quiet_params())
    path = _breakout_path(_t(10, 0)) + [(_t(15, 15), 110.0)]
    rows = _feed_spot(tr, _key(side), path, _against_5m(side))
    fol = [r for r in rows if r["status"] == "followup"][0]
    assert fol["skipReasons"] == ["index_against_5m"] and fol["reached2x"] is True
    sk = tr.status()["summary"]["skippedByRules"]
    assert sk["breakout"] == {"signals": 1, "followed": 1, "reached1_5x": 1, "reached2x": 1,
                              "byReason": {"index_against_5m": 1}}
    assert sk["with_day"]["signals"] == 0
    books = tr.status()["summary"]["books"]["breakout"]
    assert books["trail"]["closed"] == 0 and books["100"]["closed"] == 0


def test_lots_use_the_live_85_pct_budget_with_no_risk_cap():
    """Default sizing = live sizing: as many lots as the per-trade budget buys."""
    p = TwoXParams()
    assert p.risk_per_trade_inr == 0.0
    # fill 56.28 x 65 units = 3,658 per lot: Rs 14,450 buys 3 lots (Rs 2,000 risk would allow 2)
    assert tx.lots_for(p, 56.28, 42.21, 65.0, 14450.0) == 3
    assert tx.lots_for(TwoXParams(risk_per_trade_inr=2000.0), 56.28, 42.21, 65.0, 14450.0) == 2
    assert tx.lots_for(p, 0.0, 0.0, 65.0, 14450.0) == 0


def test_sizing_reads_the_capital_book(monkeypatch):
    from app.engines import capital_allocator as ca

    snap = ca.CapitalSnapshot(availableMarginInr=34000.0, totalEquityInr=34000.0, perTradeCapitalInr=28900.0)
    monkeypatch.setattr(ca, "get_capital_snapshot", lambda: snap)
    monkeypatch.setattr(ca, "lot_multiplier", lambda sym: 65)
    assert _REAL_SIZING("NIFTY", TwoXParams()) == (65.0, 28900.0)

    def broken():
        raise RuntimeError("no book")

    monkeypatch.setattr(ca, "get_capital_snapshot", broken)
    assert _REAL_SIZING("NIFTY", TwoXParams()) == (65.0, 14450.0)


@pytest.mark.parametrize("side", SIDES)
def test_lots_grow_with_capital(side, monkeypatch):
    """Twice the capital (twice the 85 % budget): twice the lots."""
    lots = {}
    for budget in (14450.0, 28900.0):
        monkeypatch.setattr(tx, "_lot_and_budget", lambda sym, p, b=budget: (65.0, b))
        tr = TwoXTracker(_quiet_params())
        s = _sig(_feed(tr, _key(side), _breakout_path(_t(10, 0))[:63]))
        assert s["budgetInr"] == budget
        assert s["riskInr"] == pytest.approx((s["fillPremium"] - s["stopPremium"]) * 65.0 * s["lots"], abs=0.05)
        lots[budget] = s["lots"]
    assert lots[14450.0] == 3 and lots[28900.0] == 7


def test_status_summary_describes_skip_rules_and_risk():
    from tests.mock_defaults import settings_mock

    rule = tx.status_summary(settings_mock())["rule"]
    assert "last 5 min" in rule["skipRules"] and "2% out of the money" in rule["skipRules"]
    assert rule["sizing"].startswith("live sizing") and "capped" not in rule["sizing"]
    off = tx.status_summary(settings_mock(twox_signal_skip_rules=False))["rule"]
    assert off["skipRules"] == "off"


# ------------------------------------------------- open-window setups (paper, own books)
def _open_day(tr, spots, prem_for, *, prev_close=25000.0, start=None, step_s=10, until=(10, 5)):
    """Feed batches every step_s seconds from 09:15:02 (or start). spots(when) -> NIFTY index price
    (None = no live price); prem_for(key, when) -> premium (None = strike not on this batch)."""
    out = []
    t = start or _t(9, 15, 2)
    end = _t(*until)
    keys = [f"NIFTY:{sd}:{k}" for sd in SIDES for k in range(24800, 25250, 50)]
    while t <= end:
        sp = spots(t)
        cs = []
        for k in keys:
            px = prem_for(k, t)
            if px is not None:
                c = {"key": k, "premium": px}
                if sp is not None:
                    c["spot"] = sp
                cs.append(c)
        out += tr.observe(t, cs, None, None, lambda sym: prev_close)
        t += timedelta(seconds=step_s)
    return out


def _flat_prem(key, when):
    return 100.0


def _open_sigs(out, et):
    return [r for r in out if r["status"] == "signal" and r.get("entryTypes") == [et]]


@pytest.mark.parametrize("side", SIDES)
def test_gap_fade_buys_atm_against_the_gap_at_09_15_30(side):
    """Gap up 0.4 % -> PUT ATM; gap down 0.4 % -> CALL ATM (mirrored)."""
    gap = 0.004 if side == "PUT" else -0.004
    tr = TwoXTracker(_quiet_params())
    out = _open_day(tr, lambda t: 25000.0 * (1 + gap), _flat_prem, until=(9, 17))
    s = _open_sigs(out, "gap_fade")
    assert len(s) == 1
    r = s[0]
    atm = round(25000.0 * (1 + gap) / 50) * 50
    assert r["side"] == side and r["strike"] == atm and r["key"] == f"NIFTY:{side}:{atm}"
    assert r["gapPct"] == pytest.approx(gap * 100, abs=1e-3) and r["prevClose"] == 25000.0
    assert "09:15:30" <= r["signalAt"][11:19] <= "09:15:45"
    assert r["fillPremium"] == pytest.approx(100.5) and r["grade"] == "2X" and r["lots"] == 2
    assert r["books"] == {"gap_fade": PLANS} and r["shape"] == "open"


@pytest.mark.parametrize("gap", [0.0015, -0.0015])
def test_small_gap_no_fade(gap):
    tr = TwoXTracker(_quiet_params())
    out = _open_day(tr, lambda t: 25000.0 * (1 + gap), _flat_prem, until=(9, 17))
    assert _open_sigs(out, "gap_fade") == []
    assert tr.status()["openSetups"]["NIFTY"]["gapPct"] == pytest.approx(gap * 100, abs=1e-3)


@pytest.mark.parametrize("prev_close", [0.0, 23000.0])
def test_unknown_or_implausible_previous_close_no_fade(prev_close):
    """No previous close, or one that makes the gap over 5 %: no gap fade."""
    tr = TwoXTracker(_quiet_params())
    out = _open_day(tr, lambda t: 25100.0, _flat_prem, prev_close=prev_close, until=(9, 17))
    assert _open_sigs(out, "gap_fade") == []
    assert tr.status()["openSetups"]["NIFTY"]["gapPct"] is None


def _range_then(side):
    """Index 25000 +-10 in 09:15-09:20, then from 09:25 breaks 0.2 % the side's way."""
    sgn = _sgn(side)

    def spots(t):
        if t < _t(9, 20, 1):
            return 25000.0 + (10.0 if t.second % 20 < 10 else -10.0)
        return 25000.0 + (sgn * 50.0 if t >= _t(9, 25) else 0.0)
    return spots


@pytest.mark.parametrize("side", SIDES)
def test_range_break_buys_one_strike_otm_on_the_first_break(side):
    tr = TwoXTracker(_quiet_params())
    out = _open_day(tr, _range_then(side), _flat_prem, prev_close=25000.0)
    s = _open_sigs(out, "range_break")
    assert len(s) == 1                                    # first break only, one per index per day
    r = s[0]
    spot = 25000.0 + _sgn(side) * 50.0
    assert r["side"] == side and r["strike"] == spot + _sgn(side) * 50.0
    assert r["rangeHigh"] == 25010.0 and r["rangeLow"] == 24990.0
    assert r["signalAt"][11:16] == "09:25"
    assert r["books"] == {"range_break": PLANS}


@pytest.mark.parametrize("side", SIDES)
def test_no_range_break_after_10_00(side):
    sgn = _sgn(side)
    spots = lambda t: (25000.0 + (10.0 if t.second % 20 < 10 else -10.0)) if t < _t(9, 20, 1) else (
        25000.0 + sgn * 50.0 if t >= _t(10, 0, 30) else 25000.0)
    tr = TwoXTracker(_quiet_params())
    out = _open_day(tr, spots, _flat_prem, until=(10, 10))
    assert _open_sigs(out, "range_break") == []


def test_restart_after_09_16_means_no_open_setups():
    """Tracker first sees the index at 09:30 (restart): the open and gap are unknown -> nothing."""
    tr = TwoXTracker(_quiet_params())
    out = _open_day(tr, lambda t: 25200.0, _flat_prem, start=_t(9, 30), until=(9, 59))
    assert [r for r in out if r.get("shape") == "open"] == []
    assert tr.status()["openSetups"]["NIFTY"]["ok"] is False


@pytest.mark.parametrize("side", SIDES)
def test_open_buy_waits_for_the_strike_price_then_gives_up(side):
    """The strike has no price at the decision: it fills at its first price within 30 s; with no
    price for over 30 s the buy is dropped."""
    gap = 0.004 if side == "PUT" else -0.004
    atm_key = f"NIFTY:{side}:{int(round(25000.0 * (1 + gap) / 50) * 50)}"
    late = lambda k, t: None if (k == atm_key and t < _t(9, 15, 52)) else 100.0
    tr = TwoXTracker(_quiet_params())
    s = _open_sigs(_open_day(tr, lambda t: 25000.0 * (1 + gap), late, until=(9, 17)), "gap_fade")
    assert len(s) == 1 and s[0]["signalAt"][11:19] == "09:15:52" and s[0]["decidedAt"][11:19] == "09:15:32"
    never = lambda k, t: None if (k == atm_key and t < _t(9, 16, 10)) else 100.0
    tr2 = TwoXTracker(_quiet_params())
    assert _open_sigs(_open_day(tr2, lambda t: 25000.0 * (1 + gap), never, until=(9, 17)), "gap_fade") == []


@pytest.mark.parametrize("side", SIDES)
def test_open_trade_follows_to_2x_target_and_books_it(side):
    gap = 0.004 if side == "PUT" else -0.004
    atm_key = f"NIFTY:{side}:{int(round(25000.0 * (1 + gap) / 50) * 50)}"
    rise = lambda k, t: (100.0 + max(0.0, (t - _t(9, 16)).total_seconds()) * 0.2) if k == atm_key else 100.0
    tr = TwoXTracker(_quiet_params())
    out = _open_day(tr, lambda t: 25000.0 * (1 + gap), rise, until=(9, 40))
    out += tr.observe(_t(15, 15), [{"key": atm_key, "premium": 150.0, "spot": 25000.0 * (1 + gap)}])
    books = tr.status()["summary"]["books"]["gap_fade"]
    assert books["100"]["closed"] == 1 and books["100"]["hitTarget"] == 1
    assert books["100"]["pnlSizedInr"] == pytest.approx(100.5 * 65 * 2, rel=1e-6)    # +100 % on 2 lots
    assert books["trail"]["closed"] == 1


def test_open_setups_off_and_book_isolation(monkeypatch):
    tr = TwoXTracker(TwoXParams(open_setups=False))
    out = _open_day(tr, lambda t: 25100.0, _flat_prem, until=(9, 30))
    assert [r for r in out if r.get("shape") == "open"] == []
    # open rows sit under their own key, so a launch on the same strike is still free to signal
    tr2 = TwoXTracker(_quiet_params())
    _open_day(tr2, lambda t: 25100.0, _flat_prem, until=(9, 17))
    assert all(k.startswith("open:gap_fade:NIFTY:PUT:") for k in tr2._open)


def test_module_reads_previous_close_from_snapshot_premarket(monkeypatch):
    from types import SimpleNamespace

    look = tx._prev_close_lookup({"NIFTY": SimpleNamespace(premarket=SimpleNamespace(prevClose=24900.0)),
                                  "SENSEX": {"premarket": {"prevClose": 81000.0}},
                                  "BANKNIFTY": SimpleNamespace(premarket=None)})
    assert look("NIFTY") == 24900.0 and look("SENSEX") == 81000.0
    assert look("BANKNIFTY") == 0.0 and look("MISSING") == 0.0
    assert tx._prev_close_lookup(None)("NIFTY") == 0.0


# ------------------------------------------- expensive breakout (paper: trail and 2x books skip)
def _cheap_or_dear(side, spot):
    """Breakout launch (fill 56.28) on the strike nearest the index price, index flat at spot."""
    tr = TwoXTracker(_quiet_params())
    key = f"NIFTY:{side}:{int(round(spot / 50) * 50)}"
    rows = _feed_spot(tr, key, _breakout_path(_t(10, 0)) + [(_t(15, 15), 110.0)], lambda when: spot)
    return tr, rows, _sig(rows)


@pytest.mark.parametrize("side", SIDES)
def test_expensive_breakout_skips_the_trail_and_2x_books_only(side):
    """Option costs 0.37 % of the index (>= 0.30 %): the breakout trail and 2x books skip it, the
    +50 % book still buys it. CALL and PUT the same."""
    tr, rows, s = _cheap_or_dear(side, 15200.0)
    assert s["grade"] == "2X" and s["entryTypes"] == ["breakout"]
    assert s["premiumPctOfIndex"] == pytest.approx(56.28 / 15200.0 * 100, abs=1e-3)
    assert s["skipReasons"] == []
    assert s["typeSkips"] == {"breakout:trail": ["expensive"], "breakout:100": ["expensive"]}
    assert s["books"] == {"breakout": ["50", SPLIT, PEAK, STEP]} and s["solo"] is False
    assert tr._books[("breakout", "50")]["busy"] and not tr._books[("breakout", "100")]["busy"]
    sk = tr.status()["summary"]["skippedByRules"]
    assert sk["breakout"]["signals"] == 1 and sk["breakout"]["byReason"] == {"expensive": 1}
    assert sk["breakout"]["reached2x"] == 1                  # still followed to 15:15
    books = tr.status()["summary"]["books"]["breakout"]
    assert books["50"]["closed"] == 1 and books["100"]["closed"] == 0 and books["trail"]["closed"] == 0


@pytest.mark.parametrize("side", SIDES)
@pytest.mark.parametrize("pct, skipped", [(0.29, False), (0.31, True)])
def test_expensive_threshold_is_0_30_pct_of_the_index(side, pct, skipped):
    tr, rows, s = _cheap_or_dear(side, 56.28 / (pct / 100))
    assert s["premiumPctOfIndex"] == pytest.approx(pct, abs=1e-3)
    if skipped:
        assert s["books"] == {"breakout": ["50", SPLIT, PEAK, STEP]} and set(s["typeSkips"]) == {"breakout:trail", "breakout:100"}
    else:
        assert s["books"] == {"breakout": PLANS} and s["typeSkips"] == {}


@pytest.mark.parametrize("side", SIDES)
def test_cheap_breakout_keeps_every_book(side):
    tr, rows, s = _cheap_or_dear(side, 25000.0)                # 56.28 / 25000 = 0.225 %
    assert s["premiumPctOfIndex"] == pytest.approx(0.225, abs=1e-3)
    assert s["typeSkips"] == {} and s["books"] == {"breakout": PLANS} and s["solo"] is True
    assert tr.status()["summary"]["skippedByRules"]["breakout"]["signals"] == 0


@pytest.mark.parametrize("side", SIDES)
def test_expensive_rule_leaves_the_with_day_books_alone(side):
    """Breakout + with-day signal on an expensive option: with-day books all buy it, the breakout
    trail and 2x books skip it, and the with-day books do not count it as skipped."""
    tr = TwoXTracker(_quiet_params())
    rows = _feed_open(tr, "NIFTY:%s:15000" % side, _breakout_path(_t(10, 0))[:63],
                      spot=15000.0 * (1 + 0.012 * _sgn(side)), index_open=15000.0)
    s = [r for r in rows if r["status"] == "signal"][0]
    assert s["entryTypes"] == ["breakout", "with_day"] and s["premiumPctOfIndex"] >= 0.3
    assert s["books"] == {"breakout": ["50", SPLIT, PEAK, STEP], "with_day": PLANS}
    sk = tr.status()["summary"]["skippedByRules"]
    assert sk["breakout"]["signals"] == 1 and sk["with_day"]["signals"] == 0


@pytest.mark.parametrize("side", SIDES)
def test_expensive_rule_needs_the_index_price(side):
    """No live index price: the rule cannot judge and does not skip."""
    tr = TwoXTracker(_quiet_params())
    s = _sig(_feed_spot(tr, _key(side), _breakout_path(_t(10, 0))[:63], lambda when: None))
    assert s["premiumPctOfIndex"] is None and s["typeSkips"] == {}
    assert s["books"] == {"breakout": PLANS}


@pytest.mark.parametrize("params", [{"skip_rules": False}, {"breakout_max_premium_pct": 0.0}])
def test_expensive_rule_off(params):
    from dataclasses import replace

    tr = TwoXTracker(replace(_quiet_params(), **params))
    rows = _feed_spot(tr, "NIFTY:CALL:15200", _breakout_path(_t(10, 0))[:63], lambda when: 15200.0)
    s = _sig(rows)
    assert s["typeSkips"] == {} and s["books"] == {"breakout": PLANS}


def test_expensive_rule_reads_settings_and_rule_text():
    from tests.mock_defaults import settings_mock

    assert tx.params_from_settings(settings_mock()).breakout_max_premium_pct == 0.30
    p = tx.params_from_settings(settings_mock(twox_signal_breakout_max_premium_pct=0.45))
    assert p.breakout_max_premium_pct == 0.45 and p.breakout_expensive_plans == ("trail", "100")
    rule = tx.status_summary(settings_mock())["rule"]
    assert "trail and 2x books also skip options costing >= 0.3% of the index" in rule["skipRules"]


# ----------------------------------------- early window 09:30-10:00 (paper: own "early" books)
@pytest.mark.parametrize("side", SIDES)
def test_morning_breakout_goes_to_the_early_books(side):
    """Scan from 09:15: a breakout at 09:46 (after 15 min of prices) is a 2X signal booked in the
    early books; the 10:00+ breakout books stay free. CALL and PUT the same."""
    tr = TwoXTracker(_quiet_params())
    s = _sig(_feed_spot(tr, _key(side), _breakout_path(_t(9, 15))[:63], lambda when: 25000.0))
    assert s["signalAt"][11:16] == "09:46" and s["grade"] == "2X"
    assert s["entryTypes"] == ["early"] and s["earlyKinds"] == ["breakout"] and s["shape"] == "breakout"
    assert s["books"] == {"early": PLANS} and s["solo"] is False
    assert all(not tr._books[("breakout", pl)]["busy"] for pl in PLANS)
    assert tr._books[("early", "trail")]["busy"]


@pytest.mark.parametrize("side", SIDES)
def test_no_launch_before_15_min_of_prices(side):
    """Seen from 09:15, a strike cannot launch before 09:30 (its 15-min low is not known yet)."""
    tr = TwoXTracker(_quiet_params())
    path = [(_t(9, 15) + timedelta(seconds=30 * i), 50.0) for i in range(20)]
    path += [(_t(9, 25), 60.0), (_t(9, 26), 70.0)]
    rows = _feed_spot(tr, _key(side), path, lambda when: 25000.0)
    assert [r for r in rows if r["status"] == "signal"] == []


@pytest.mark.parametrize("side", SIDES)
def test_early_trade_does_not_block_the_10am_breakout_book(side):
    """An early trade still open at 10:31 leaves the breakout book free for a 10:31 breakout."""
    tr = TwoXTracker(_quiet_params())
    k1, k2 = _key(side), f"NIFTY:{side}:{25050 if side == 'CALL' else 24950}"
    early = _breakout_path(_t(9, 15))[:63]
    later = _breakout_path(_t(10, 0))[:63]
    out = []
    for when, px in early:
        out += tr.observe(when, [{"key": k1, "premium": px, "spot": 25000.0}])
    for when, px in later:
        out += tr.observe(when, [{"key": k1, "premium": 60.0, "spot": 25000.0},
                                 {"key": k2, "premium": px, "spot": 25000.0}])
    a, b = _sig(out, k1), _sig(out, k2)
    assert a["books"] == {"early": PLANS}
    assert b["entryTypes"] == ["breakout"] and b["earlyKinds"] == []
    assert b["books"] == {"breakout": PLANS}


@pytest.mark.parametrize("side", SIDES)
def test_early_expensive_breakout_skips_early_trail_and_2x_only(side):
    tr = TwoXTracker(_quiet_params())
    key = f"NIFTY:{side}:15200"
    s = _sig(_feed_spot(tr, key, _breakout_path(_t(9, 15))[:63], lambda when: 15200.0))
    assert s["entryTypes"] == ["early"] and s["premiumPctOfIndex"] >= 0.3
    assert s["typeSkips"] == {"early:trail": ["expensive"], "early:100": ["expensive"]}
    assert s["books"] == {"early": ["50", SPLIT, PEAK, STEP]}
    assert tr.status()["summary"]["skippedByRules"]["early"]["signals"] == 1     # reasons once followed


@pytest.mark.parametrize("side", SIDES)
def test_early_with_day_is_not_judged_expensive(side):
    """Expensive breakout that is also with the day: the early books all take it (the expensive
    rule is a breakout-only rule)."""
    tr = TwoXTracker(_quiet_params())
    rows = _feed_open(tr, "NIFTY:%s:15000" % side, _breakout_path(_t(9, 15))[:63],
                      spot=15000.0 * (1 + 0.012 * _sgn(side)), index_open=15000.0)
    s = [r for r in rows if r["status"] == "signal"][0]
    assert s["entryTypes"] == ["early"] and s["earlyKinds"] == ["breakout", "with_day"]
    assert s["typeSkips"] == {} and s["books"] == {"early": PLANS}


@pytest.mark.parametrize("side", SIDES)
def test_early_signals_still_obey_the_skip_rules(side):
    tr = TwoXTracker(_quiet_params())
    against = lambda when: 25000.0 * (1 - 0.002 * _sgn(side)) if when >= _t(9, 42) else 25000.0
    s = _sig(_feed_spot(tr, _key(side), _breakout_path(_t(9, 15))[:63], against))
    assert s["entryTypes"] == ["early"] and s["skipReasons"] == ["index_against_5m"] and s["books"] == {}


@pytest.mark.parametrize("side", SIDES)
def test_early_trade_is_followed_booked_and_counted(side):
    tr = TwoXTracker(_quiet_params())
    path = _breakout_path(_t(9, 15)) + [(_t(15, 15), 110.0)]
    _feed_spot(tr, _key(side), path, lambda when: 25000.0)
    sm = tr.status()["summary"]
    assert sm["byEntryType"]["early"]["signals"] == 1 and sm["byEntryType"]["early"]["reached2x"] == 1
    assert sm["books"]["early"]["trail"]["closed"] == 1 and sm["books"]["early"]["100"]["closed"] == 1
    assert sm["books"]["breakout"]["trail"]["closed"] == 0


def test_early_rows_show_in_the_open_window_view(monkeypatch):
    tx.reset_for_tests()
    monkeypatch.setattr(tx, "params_from_settings", lambda settings=None: _quiet_params())
    monkeypatch.setattr(tx, "enabled", lambda settings=None: True)
    for when, px in _breakout_path(_t(9, 15))[:63]:
        tx.observe_tape_batch(when, [{"key": "NIFTY:CALL:25000", "premium": px, "spot": 25000.0}])
    view = tx.live_view(limit=5)
    assert [r["entryTypes"] for r in view["openRows"]] == [["early"]]
    assert view["breakoutRows"] == []
    tx.reset_for_tests()


def test_early_window_settings_and_rule_text():
    from tests.mock_defaults import settings_mock

    p = tx.params_from_settings(settings_mock())
    assert p.start_hm == "09:15" and p.early_until_hm == "10:00"
    assert tx.params_from_settings(settings_mock(twox_signal_early_until_hm="09:45")).early_until_hm == "09:45"
    rule = tx.status_summary(settings_mock())["rule"]
    assert rule["window"] == "09:15-15:00" and "before 10:00" in rule["early"]


@pytest.mark.parametrize("side", SIDES)
def test_morning_signal_does_not_change_the_10am_launch_of_the_same_strike(side):
    """The same strike launches at 09:46 (early book) and again from a new base after 10:00: the
    10:00+ launch is identical to a tracker that never scanned the morning. CALL and PUT the same."""
    from dataclasses import replace

    path = _breakout_path(_t(9, 15))[:63] + [(_t(9, 47) + timedelta(seconds=30 * i), 40.0) for i in range(60)]
    path += _breakout_path(_t(10, 20))[:63]
    with_morning = TwoXTracker(_quiet_params())
    no_morning = TwoXTracker(replace(_quiet_params(), start_hm="10:00"))
    a = _feed_spot(with_morning, _key(side), path, lambda when: 25000.0)
    b = _feed_spot(no_morning, _key(side), path, lambda when: 25000.0)
    sa = [r for r in a if r["status"] == "signal"]
    sb = [r for r in b if r["status"] == "signal"]
    assert len(sa) == 2 and sa[0]["entryTypes"] == ["early"] and "early" not in sa[1]["entryTypes"]
    assert len(sb) == 1 and sa[1]["signalAt"] == sb[0]["signalAt"]
    assert {k: v for k, v in sa[1].items() if k != "id"} == {k: v for k, v in sb[0].items() if k != "id"}


# ------------------------------- best book: one trade at a time, premium band per index (paper)
def _scaled(path, k):
    return [(w, px * k) for w, px in path]


@pytest.mark.parametrize("side", SIDES)
def test_best_book_takes_in_band_breakout(side):
    """NIFTY breakout at Rs 56 (band Rs 30-80) goes to the best book too. CALL and PUT the same."""
    tr = TwoXTracker(_best_params())
    s = _sig(_feed(tr, _key(side), _breakout_path(_t(10, 0))))
    assert s["books"]["best"] == PLANS and s["bestSkip"] is None
    assert "_best" not in s


@pytest.mark.parametrize("side", SIDES)
@pytest.mark.parametrize("k, ok", [(0.5, False), (1.0, True), (1.6, False)])
def test_best_book_premium_band_nifty(side, k, ok):
    """Launch at Rs 28 / 56 / 89.6: only the Rs 30-80 one is in NIFTY's band."""
    tr = TwoXTracker(_best_params())
    s = _sig(_feed(tr, _key(side), _scaled(_breakout_path(_t(10, 0)), k)))
    assert s["grade"] == "2X" and ("best" in s["books"]) is ok
    assert s["bestSkip"] == (None if ok else "premium_band")


@pytest.mark.parametrize("side", SIDES)
@pytest.mark.parametrize("k, ok", [(1.0, False), (3.0, True), (6.0, False)])
def test_best_book_premium_band_sensex(side, k, ok):
    """SENSEX band Rs 100-300: Rs 56 and Rs 336 are out, Rs 168 is in."""
    tr = TwoXTracker(_best_params())
    key = f"SENSEX:{side}:82000"
    rows = []
    for when, px in _scaled(_breakout_path(_t(10, 0)), k):
        rows += tr.observe(when, [{"key": key, "premium": px, "spot": 82000.0}])
    s = _sig(rows)
    assert s["grade"] == "2X" and ("best" in s["books"]) is ok


@pytest.mark.parametrize("paused, open_side", [("PUT", "CALL"), ("CALL", "PUT")])
def test_best_book_only_buys_allowed_sides(paused, open_side):
    """best_sides comes from entry_sides_csv: the paused side is marked side_paused and goes to the
    paper best_paused book instead (mirror)."""
    p = TwoXParams(budget_inr=14450.0, best_sides=(open_side,))
    for side, ok in ((paused, False), (open_side, True)):
        tr = TwoXTracker(p)
        s = _sig(_feed(tr, _key(side), _breakout_path(_t(10, 0))))
        assert ("best" in s["books"]) is ok
        assert s["bestSkip"] == (None if ok else "side_paused")
        assert s["books"].get("best_paused") == (None if ok else PLANS)
        assert s["books"].get("breakout") == PLANS   # other books unchanged


@pytest.mark.parametrize("paused, open_side", [("PUT", "CALL"), ("CALL", "PUT")])
def test_best_paused_book_has_its_own_slot(paused, open_side):
    """Owner Dec 28 ("it's paper, so take puts also"): the paused side's best pick goes to its own
    paper book. An open live-side best trade does not block it, and it does not block the live
    side (CALL / PUT mirror)."""
    p = TwoXParams(budget_inr=14450.0, best_sides=(open_side,))
    tr = TwoXTracker(p)
    ko, kp = _key(open_side), _key(paused)
    rows = []
    for when, px in _breakout_path(_t(10, 0)):
        rows += tr.observe(when, [{"key": ko, "premium": px, "spot": 25000.0},
                                  {"key": kp, "premium": px, "spot": 25000.0}])
    a, b = _sig(rows, ko), _sig(rows, kp)
    assert a["signalAt"] == b["signalAt"]
    assert a["books"]["best"] == PLANS and "best_paused" not in a["books"]
    assert b["books"]["best_paused"] == PLANS and "best" not in b["books"]
    assert a["bestSkip"] is None and b["bestSkip"] == "side_paused" and b["bestPausedSkip"] is None
    assert set(tr.status()["summary"]["books"]["best_paused"]) == set(PLANS)


@pytest.mark.parametrize("paused, open_side", [("PUT", "CALL"), ("CALL", "PUT")])
def test_best_paused_book_one_trade_at_a_time_and_can_be_turned_off(paused, open_side):
    """A second paused-side launch while the first is open: book_busy. Turned off: no book."""
    p = TwoXParams(budget_inr=14450.0, best_sides=(open_side,))
    tr = TwoXTracker(p)
    kn, ks = _key(paused), f"SENSEX:{paused}:82000"
    p1 = _breakout_path(_t(10, 0))
    p2 = _scaled(_breakout_path(_t(10, 1)), 3.0)
    rows = []
    for i in range(len(p1)):
        when = p1[i][0]
        batch = [{"key": kn, "premium": p1[i][1], "spot": 25000.0}]
        j = [x for x in p2 if x[0] == when]
        if j:
            batch.append({"key": ks, "premium": j[0][1], "spot": 82000.0})
        rows += tr.observe(when, batch)
    a, b = _sig(rows, kn), _sig(rows, ks)
    assert a["books"]["best_paused"] == PLANS
    assert "best_paused" not in b["books"] and b["bestPausedSkip"] == "book_busy"
    off = TwoXTracker(TwoXParams(budget_inr=14450.0, best_sides=(open_side,), best_paused_book=False))
    s = _sig(_feed(off, kn, _breakout_path(_t(10, 0))))
    assert "best_paused" not in s["books"] and s["bestSkip"] == "side_paused"


@pytest.mark.parametrize("side", SIDES)
def test_best_book_one_trade_at_a_time_across_indices(side):
    """A SENSEX launch (10:32) while the NIFTY best trade (10:31) is still open: book_busy."""
    tr = TwoXTracker(_best_params())
    kn, ks = _key(side), f"SENSEX:{side}:82000"
    p1 = _breakout_path(_t(10, 0))
    p2 = _scaled(_breakout_path(_t(10, 1)), 3.0)
    rows = []
    for i in range(len(p1)):
        when = p1[i][0]
        batch = [{"key": kn, "premium": p1[i][1], "spot": 25000.0}]
        j = [x for x in p2 if x[0] == when]
        if j:
            batch.append({"key": ks, "premium": j[0][1], "spot": 82000.0})
        rows += tr.observe(when, batch)
    a, b = _sig(rows, kn), _sig(rows, ks)
    assert a["books"]["best"] == PLANS
    assert "best" not in b["books"] and b["bestSkip"] == "book_busy"


@pytest.mark.parametrize("side", SIDES)
def test_best_book_picks_nearest_the_money_when_two_fire_together(side):
    """Two strikes launch in the same batch: the one nearer the money takes the best book."""
    tr = TwoXTracker(_best_params())
    sgn = 1 if side == "CALL" else -1
    near, far = f"NIFTY:{side}:{25000 + 50 * sgn}", f"NIFTY:{side}:{25000 + 150 * sgn}"
    rows = []
    for when, px in _breakout_path(_t(10, 0)):
        rows += tr.observe(when, [{"key": far, "premium": px, "spot": 25000.0},
                                  {"key": near, "premium": px * 1.2, "spot": 25000.0}])
    a, b = _sig(rows, near), _sig(rows, far)
    assert a["signalAt"] == b["signalAt"]
    assert a["books"]["best"] == PLANS and "best" not in b["books"]
    assert b["bestSkip"] == "not_best_pick"


@pytest.mark.parametrize("side", SIDES)
def test_best_book_skips_signals_the_skip_rules_skip(side):
    tr = TwoXTracker(_best_params())
    s = _sig(_feed_spot(tr, _key(side), _breakout_path(_t(10, 0)), _against_5m(side)))
    assert s["skipReasons"] == ["index_against_5m"]
    assert s["bestSkip"] == "skip_rules" and "best" not in s["books"]


@pytest.mark.parametrize("side", SIDES)
def test_best_book_not_used_before_10(side):
    tr = TwoXTracker(_best_params())
    s = _sig(_feed_spot(tr, _key(side), _breakout_path(_t(9, 15))[:63], lambda when: 25000.0))
    assert s["entryTypes"] == ["early"] and "best" not in s["books"] and s["bestSkip"] is None


def test_best_book_in_summary_and_status():
    tr = TwoXTracker(_best_params())
    _feed(tr, _key("CALL"), _breakout_path(_t(10, 0)))
    st = tr.status()
    assert st["summary"]["books"]["best"]["trail"]["closed"] == 1
    assert st["bestBands"] == {"NIFTY": [30.0, 80.0], "SENSEX": [100.0, 300.0]}
    assert st["dataGapsRefused"] == 0


def test_parse_bands_and_settings():
    d = TwoXParams().best_bands
    assert tx.parse_bands("NIFTY:30-80, sensex:100-300", d) == (("NIFTY", 30.0, 80.0), ("SENSEX", 100.0, 300.0))
    for bad in ("", None, "NIFTY", "NIFTY:80-30", "NIFTY:a-b", 5):
        assert tx.parse_bands(bad, d) == d
    from tests.mock_defaults import settings_mock

    s = settings_mock()
    p = tx.params_from_settings(s)
    assert p.best_bands == (("NIFTY", 30.0, 80.0), ("SENSEX", 100.0, 300.0))
    assert p.best_sides == ("CALL",)          # entry_sides_csv "CALL": PUT entries paused
    assert p.data_gap_s == 60.0
    assert p.predict_pe_buy_2x is True and p.best_paused_book is True
    s.entry_sides_csv = "CALL,PUT"
    assert tx.params_from_settings(s).best_sides == ("CALL", "PUT")
    s.twox_signal_predict_pe_buy_2x = False
    s.twox_signal_best_paused_book = False
    p = tx.params_from_settings(s)
    assert p.predict_pe_buy_2x is False and p.best_paused_book is False


# ------------------------------------------- data gap: no launch on the first price after a gap
@pytest.mark.parametrize("side", SIDES)
def test_strike_missing_from_feed_cannot_launch_on_return(side):
    """The strike drops out of the feed for 3 min at 49 and comes back at 56: no launch; after it
    dips back under the trigger it can launch again. CALL and PUT the same."""
    tr = TwoXTracker(_quiet_params())
    path = _breakout_path(_t(10, 0))
    t = path[61][0]                                    # (t, 49.0)
    gap = path[:62] + [(t + timedelta(minutes=3), 56.0), (t + timedelta(minutes=3, seconds=30), 57.0)]
    rows = _feed(tr, _key(side), gap)
    assert [r for r in rows if r["status"] == "signal"] == []
    assert tr.data_gaps == 1
    t2 = t + timedelta(minutes=4)
    rows = _feed(tr, _key(side), [(t2, 49.0), (t2 + timedelta(seconds=30), 58.0)])
    assert _sig(rows)["observedPremium"] == 58.0


def _chain(side, n, px_for):
    sgn = 1 if side == "CALL" else -1
    return [{"key": f"NIFTY:{side}:{25000 + sgn * 50 * i}", "premium": px_for(i), "spot": 25000.0} for i in range(n)]


@pytest.mark.parametrize("side", SIDES)
def test_frozen_chain_cannot_launch_when_it_resumes(side):
    """Dec 28 10:10-10:24: the whole chain froze, then every price jumped at once. Batches keep
    coming with the same prices for 5 min; the first moved batch launches nothing."""
    tr = TwoXTracker(_quiet_params())
    path = _breakout_path(_t(10, 0))
    rows = []
    for when, px in path[:62]:                         # up to (t, 49.0); other strikes wiggle
        rows += tr.observe(when, _chain(side, 12, lambda i: px if i == 0 else 40.0 + i + (when.second % 2)))
    t = path[61][0]
    for s in range(1, 11):                             # frozen: identical prices every 30 s
        rows += tr.observe(t + timedelta(seconds=30 * s), _chain(side, 12, lambda i: 49.0 if i == 0 else 40.0 + i + (t.second % 2)))
    t3 = t + timedelta(minutes=5, seconds=30)
    rows += tr.observe(t3, _chain(side, 12, lambda i: 60.0 if i == 0 else 47.0 + i))
    assert [r for r in rows if r["status"] == "signal"] == []
    assert tr.data_gaps >= 1


@pytest.mark.parametrize("side", SIDES)
def test_small_feed_is_not_judged_as_a_frozen_chain(side):
    """Fewer than freeze_min_strikes strikes: a quiet strike is just quiet; it can launch."""
    tr = TwoXTracker(_quiet_params())
    path = _breakout_path(_t(10, 0))
    t = path[61][0]
    flat = path[:62] + [(t + timedelta(seconds=30 * s), 49.0) for s in range(1, 6)]
    rows = _feed(tr, _key(side), flat + [(t + timedelta(seconds=180), 56.0)])
    assert _sig(rows)["observedPremium"] == 56.0 and tr.data_gaps == 0


@pytest.mark.parametrize("side", SIDES)
def test_data_gap_guard_off_with_zero(side):
    tr = TwoXTracker(TwoXParams(budget_inr=14450.0, data_gap_s=0.0))
    path = _breakout_path(_t(10, 0))
    t = path[61][0]
    rows = _feed(tr, _key(side), path[:62] + [(t + timedelta(minutes=3), 56.0)])
    assert _sig(rows)["observedPremium"] == 56.0


def test_best_book_and_data_gap_rule_text():
    from tests.mock_defaults import settings_mock

    rule = tx.status_summary(settings_mock())["rule"]
    assert "NIFTY Rs 30-80, SENSEX Rs 100-300" in rule["best"] and "side CALL," in rule["best"]
    assert rule["dataGap"].startswith("no launch on the first price after 60s")


# ----------------------- predict books, one per side (paper): CE and PE detection + prediction
BOOK = {"CALL": "predict_ce", "PUT": "predict_pe"}


def _predict_params(**kw) -> TwoXParams:
    """Index-turn books off: these tests move the index to check the predict books only."""
    return TwoXParams(**{"budget_inr": 14450.0, "turn_index_pct": 0.0, **kw})


def _watch_path(start: datetime, after: tuple[float, ...] = (70, 85, 100, 121, 118, 110)) -> list:
    """Launch at Rs 56 at start+31 min graded WATCH (sessionPeak 90 keeps it below its day high),
    then one price a minute: ``after[0]`` is the price 60 s after the launch."""
    path = _breakout_path(start)[:63]
    t = path[-1][0]
    for px in after:
        t += timedelta(minutes=1)
        path.append((t, float(px)))
    return path


def _index(side: str, start: datetime, lead: float = 0.0, join: Optional[float] = None):
    """Index price for a strike fed with _watch_path / _breakout_path from ``start``: 25000 until
    start+17 min, then ``lead`` % our way up to the launch (start+31 min: the 15-min move the launch
    sees), then a further ``join`` % our way after it (the move seen at the 60 s check). Default
    join: CALL +0.04 % (the index joins), PUT 0 % (the put premium leads)."""
    if join is None:
        join = 0.04 if side == "CALL" else 0.0
    sg = _sgn(side)
    launch = start + timedelta(minutes=31)

    def at(when):
        if when < start + timedelta(minutes=17):
            return 25000.0
        if when <= launch:
            return 25000.0 * (1 + sg * lead / 100)
        return 25000.0 * (1 + sg * (lead + join) / 100)
    return at


def _pfeed(tr, side, path, start, key=None, lead=0.0, join=None, **extra):
    return _feed_spot(tr, key or _key(side), path, _index(side, start, lead, join), **extra)


def _entries(rows):
    return [r for r in rows if r.get("status") == "signal" and r.get("entryKind") == "follow_through"]


@pytest.mark.parametrize("side", SIDES)
def test_predict_2x_launch_bought_at_once_by_ce_and_pe(side):
    """Owner Dec 28 ("it's paper, so take puts also"): a 2X launch is bought at once by its side's
    predict book, CALL and PUT the same; the other side's book is untouched."""
    tr = TwoXTracker(_predict_params())
    rows = _pfeed(tr, side, _breakout_path(_t(10, 0)), _t(10, 0))
    s = _sig(rows)
    assert s["grade"] == "2X" and "_predict" not in s
    assert s["books"][BOOK[side]] == PLANS and s["predictSkip"] is None
    assert not any(b in s["books"] for b in BOOK.values() if b != BOOK[side])
    assert [t["basis"] for t in [*tr._pred_track, *tr.predictions]] == ["2x_launch"]
    assert TwoXParams().predict_pe_buy_2x is True


@pytest.mark.parametrize("side, bought", [("CALL", True), ("PUT", False)])
def test_predict_pe_2x_buy_turned_off_keeps_a_no_call(side, bought):
    """predict_pe_buy_2x off (TWOX_SIGNAL_PREDICT_PE_BUY_2X=false): CE still buys a 2X launch at
    once; PE keeps it on the scorecard as a NO call instead."""
    tr = TwoXTracker(_predict_params(predict_pe_buy_2x=False))
    rows = _pfeed(tr, side, _breakout_path(_t(10, 0)), _t(10, 0))
    s = _sig(rows)
    assert s["grade"] == "2X" and "_predict" not in s
    if bought:
        assert s["books"][BOOK[side]] == PLANS and s["predictSkip"] is None
    else:
        assert BOOK[side] not in s["books"] and s["predictSkip"] == "put_2x_not_bought"
        assert [t["basis"] for t in [*tr._pred_track, *tr.predictions]] == ["put_2x_not_bought"]
    assert not any(b in s["books"] for b in BOOK.values() if b != BOOK[side])
    assert _entries(rows) == [] and tr.predict_counts["confirmed"] == 0


@pytest.mark.parametrize("side", SIDES)
def test_predict_buys_a_watch_launch_on_follow_through(side):
    """WATCH launch at Rs 56 (fill 56.28); 60 s later Rs 70 (+24 % >= 8 %), CE index joined
    (+0.04 %), PE index not sliding: bought at 70 * 1.005 in that side's own book, launch stop kept."""
    tr = TwoXTracker(_predict_params())
    rows = _pfeed(tr, side, _watch_path(_t(10, 0)), _t(10, 0), sessionPeak=90.0)
    s = _sig(rows)
    assert s["grade"] == "WATCH" and not any(b in s["books"] for b in BOOK.values())
    assert s["indexMove15mPct"] == pytest.approx(0.0, abs=1e-6)
    (e,) = _entries(rows)
    assert e["side"] == side and e["grade"] == "2X"
    assert e["fillPremium"] == pytest.approx(70.35) and e["observedPremium"] == 70.0
    assert e["launchFill"] == pytest.approx(56.28) and e["followPct"] == pytest.approx(24.38, abs=0.01)
    assert e["stopPremium"] == s["stopPremium"]
    assert e["books"] == {BOOK[side]: PLANS}
    assert e["lots"] == 3 and e["launchAt"] == s["signalAt"]
    assert e["signalAt"] == _t(10, 32).isoformat()
    assert tr.predict_counts["confirmed"] == 1
    summ = tr.status()["summary"]
    assert summ["signals"] == 1 and summ["predictEntries"] == 1
    assert summ["byShape"][s["shape"]]["signals"] == 1


@pytest.mark.parametrize("side", SIDES)
def test_predict_follow_through_trade_is_followed_and_booked(side):
    tr = TwoXTracker(_predict_params())
    start = _t(10, 0)
    _pfeed(tr, side, _watch_path(start, after=(70, 85, 100, 141, 150, 130)), start, sessionPeak=90.0)
    _pfeed(tr, side, [(_t(15, 16), 130.0)], start)
    books = tr.status()["summary"]["books"][BOOK[side]]
    assert books["100"]["closed"] == 1 and books["100"]["hitTarget"] == 1       # 70.35 -> 140.7
    assert books["50"]["closed"] == 1 and books["50"]["hitTarget"] == 1
    assert books[SPLIT]["closed"] == 1 and books[SPLIT]["hitTarget"] == 1 and books[SPLIT]["hitFirstHalf"] == 1
    assert books[SPLIT]["avgResultPct"] == pytest.approx(87.5)                  # half +75 %, half 2x
    assert books["trail"]["closed"] == 1 and books["trail"]["pnlSizedInr"] > 0
    other = "predict_pe" if side == "CALL" else "predict_ce"
    assert tr.status()["summary"]["books"][other]["trail"]["closed"] == 0
    assert tr.status()["summary"]["books"]["best"]["trail"]["closed"] == 0


@pytest.mark.parametrize("side", SIDES)
def test_predict_skips_a_launch_without_follow_through(side):
    """60 s after the launch only Rs 58 (+3 %): dropped (a NO call), even though it runs later.
    PUT the same when its patience is off (predict_pe_patience_s = 0)."""
    tr = TwoXTracker(_predict_params(predict_pe_patience_s=0.0))
    rows = _pfeed(tr, side, _watch_path(_t(10, 0), after=(58, 85, 100, 121)), _t(10, 0), sessionPeak=90.0)
    assert _entries(rows) == []
    assert tr.predict_counts["noFollowThrough"] == 1 and tr.predict_counts["confirmed"] == 0
    assert tr.status()["predictWaiting"] == 0


# PUT patience: a put launch climbs slower than a call launch, so it is watched for
# predict_pe_patience_s (10 min) instead of being judged once at 60 s. CALL keeps the single check:
# on 39 days the same patience cut its result by more than half (see PREDICT_BOOKS).
@pytest.mark.parametrize("side, bought", [("CALL", False), ("PUT", True)])
def test_predict_slow_climb_is_bought_for_put_only(side, bought):
    """Launch fill 56.28: Rs 58, 59, 60 at 1-3 min, Rs 61 (+8.4 %) at 4 min."""
    tr = TwoXTracker(_predict_params())
    rows = _pfeed(tr, side, _watch_path(_t(10, 0), after=(58, 59, 60, 61, 70)), _t(10, 0), sessionPeak=90.0)
    ent = _entries(rows)
    assert bool(ent) is bought
    if bought:
        (e,) = ent
        assert e["observedPremium"] == 61.0 and e["signalAt"] == _t(10, 35).isoformat()
        assert e["books"] == {BOOK[side]: PLANS} and e["stopPremium"] == _sig(rows)["stopPremium"]
        assert tr.predict_counts["confirmed"] == 1 and tr.predict_counts["noFollowThrough"] == 0
    else:
        assert tr.predict_counts["noFollowThrough"] == 1
    assert tr.status()["predictWaiting"] == 0


@pytest.mark.parametrize("minutes, bought", [(9, True), (10, True), (11, False)])
def test_predict_put_patience_ends_after_ten_minutes(minutes, bought):
    """Flat at Rs 58, then Rs 62 (+10 %) that many minutes after the launch."""
    tr = TwoXTracker(_predict_params())
    after = (58.0,) * (minutes - 1) + (62.0, 63.0)
    rows = _pfeed(tr, "PUT", _watch_path(_t(10, 0), after=after), _t(10, 0), sessionPeak=90.0)
    assert bool(_entries(rows)) is bought
    assert tr.predict_counts["noFollowThrough"] == (0 if bought else 1)
    assert tr.status()["predictWaiting"] == 0


def test_predict_put_patience_stops_at_the_launch_stop():
    """The put trades at its stop while waiting (42.21): dropped, a later recovery is not bought."""
    tr = TwoXTracker(_predict_params())
    rows = _pfeed(tr, "PUT", _watch_path(_t(10, 0), after=(55, 42, 50, 62, 70)), _t(10, 0), sessionPeak=90.0)
    assert [e for e in _entries(rows) if e["launchAt"] == _sig(rows)["signalAt"]] == []
    assert tr.predict_counts["noFollowThrough"] == 1


def test_predict_put_slow_climb_into_a_sliding_index_is_not_bought():
    """The late follow-through is judged once, with the index move since the launch (0.05 % down)."""
    tr = TwoXTracker(_predict_params())
    rows = _pfeed(tr, "PUT", _watch_path(_t(10, 0), after=(58, 59, 62, 70)), _t(10, 0), join=0.05, sessionPeak=90.0)
    assert _entries(rows) == [] and tr.predict_counts["indexAlreadySliding"] == 1
    assert tr.status()["predictWaiting"] == 0


@pytest.mark.parametrize("gap_s, bought", [(25, True), (59, False)])
def test_predict_put_patience_survives_a_short_missing_price_only(gap_s, bought):
    """Another strike keeps the feed going while the waiting put has no price for gap_s seconds."""
    tr = TwoXTracker(_predict_params())
    path = _watch_path(_t(10, 0), after=(58, 59))
    t = path[-1][0]
    late = [(t + timedelta(seconds=gap_s), 62.0)]
    other = [(t + timedelta(seconds=k), 20.0) for k in range(5, gap_s, 5)]
    idx = _index("PUT", _t(10, 0))
    rows = _two_strikes(tr, _key("PUT"), path + late, idx, "NIFTY:PUT:24000", other, idx, {"sessionPeak": 90.0})
    assert bool(_entries(rows)) is bought
    assert tr.predict_counts["noPrice"] == (0 if bought else 1)


def test_predict_waiting_launch_from_an_older_checkpoint_gets_one_check():
    """A launch saved by the code before the patience window has no ``until``: judged once."""
    tr = TwoXTracker(_predict_params())
    start = _t(10, 0)
    _pfeed(tr, "PUT", _watch_path(start, after=()), start, sessionPeak=90.0)
    (w,) = tr._predict_wait
    w.pop("until")
    t = _t(10, 32)
    rows = _pfeed(tr, "PUT", [(t, 58.0), (t + timedelta(minutes=1), 70.0)], start, sessionPeak=90.0)
    assert _entries(rows) == [] and tr.predict_counts["noFollowThrough"] == 1


@pytest.mark.parametrize("side", SIDES)
@pytest.mark.parametrize("pct, bought", [(6.0, True), (8.0, True), (25.0, False)])
def test_predict_follow_through_threshold(side, pct, bought):
    """+24.4 % at 60 s: bought at a 6 % or 8 % threshold, not at 25 % (single check, no PUT patience)."""
    tr = TwoXTracker(_predict_params(predict_follow_pct=pct, predict_pe_patience_s=0.0))
    rows = _pfeed(tr, side, _watch_path(_t(10, 0)), _t(10, 0), sessionPeak=90.0)
    assert bool(_entries(rows)) is bought


# CE detection: the option must LEAD the index (index quiet before the launch) and the index must
# JOIN during the 60 s check. PE detection: near the money, and the put premium must lead while
# the index is NOT already sliding fast (a fast slide is its end, #59).
@pytest.mark.parametrize("lead, bought", [(0.0, True), (0.04, True), (0.05, False), (0.2, False)])
def test_predict_ce_needs_the_option_to_lead_the_index(lead, bought):
    tr = TwoXTracker(_predict_params())
    rows = _pfeed(tr, "CALL", _watch_path(_t(10, 0)), _t(10, 0), lead=lead, sessionPeak=90.0)
    s = _sig(rows)
    assert s["indexMove15mPct"] == pytest.approx(lead, abs=1e-3)
    assert bool(_entries(rows)) is bought
    assert (s["predictSkip"] == "index_already_ran") is (not bought)


def test_predict_lead_rule_is_ce_only_pe_mirror_is_near_the_money():
    """PUT launch after a 0.2 % slide in 15 min is still judged (the lead rule is the CE rule)."""
    tr = TwoXTracker(_predict_params())
    rows = _pfeed(tr, "PUT", _watch_path(_t(10, 0)), _t(10, 0), lead=0.2, sessionPeak=90.0)
    assert _sig(rows)["predictSkip"] is None and len(_entries(rows)) == 1


@pytest.mark.parametrize("strike, bought", [(25000, True), (24920, True), (24880, True), (24870, False), (24800, False)])
def test_predict_pe_needs_a_strike_near_the_money(strike, bought):
    """Index 25000: PUT 24920 (0.32 % OTM, the Dec 30 SENSEX 82500 PE case) and 24880 (0.48 %) are
    judged; 24870 is 0.52 % (far_from_money)."""
    tr = TwoXTracker(_predict_params())
    key = f"NIFTY:PUT:{strike}"
    rows = _pfeed(tr, "PUT", _watch_path(_t(10, 0)), _t(10, 0), key=key, sessionPeak=90.0)
    assert bool(_entries(rows)) is bought
    assert (_sig(rows)["predictSkip"] == "far_from_money") is (not bought)


def test_predict_near_money_rule_is_pe_only():
    tr = TwoXTracker(_predict_params())
    rows = _pfeed(tr, "CALL", _watch_path(_t(10, 0)), _t(10, 0), key="NIFTY:CALL:25100", sessionPeak=90.0)
    assert _sig(rows)["otmPct"] == pytest.approx(0.4) and len(_entries(rows)) == 1


@pytest.mark.parametrize("side, join, bought, why", [
    ("CALL", 0.0, False, "indexNotJoined"), ("CALL", 0.01, False, "indexNotJoined"),
    ("CALL", 0.02, True, None), ("CALL", 0.03, True, None), ("CALL", 0.1, True, None),
    ("PUT", -0.05, True, None), ("PUT", 0.0, True, None), ("PUT", 0.02, True, None),
    ("PUT", 0.03, False, "indexAlreadySliding"), ("PUT", 0.1, False, "indexAlreadySliding"),
])
def test_predict_index_check_at_60s(side, join, bought, why):
    """Index move our way between the launch and the check. CE: must be >= 0.02 % (the index
    joins). PE: must be < 0.03 % (the put premium leads, the index is not already sliding)."""
    tr = TwoXTracker(_predict_params())
    rows = _pfeed(tr, side, _watch_path(_t(10, 0)), _t(10, 0), join=join, sessionPeak=90.0)
    assert bool(_entries(rows)) is bought
    if why:
        assert tr.predict_counts[why] == 1
        assert [t["basis"] for t in tr._pred_track] == [why]


@pytest.mark.parametrize("side", SIDES)
def test_predict_index_rules_off(side):
    p = _predict_params(
        predict_ce_lead_max_index15_pct=0.0, predict_ce_join_min_index_pct=0.0,
        predict_pe_max_otm_pct=0.0, predict_pe_max_join_index_pct=0.0,
    )
    tr = TwoXTracker(p)
    key = f"NIFTY:{side}:{25000 + 200 * _sgn(side):.0f}"                  # 0.8 % OTM
    rows = _pfeed(tr, side, _watch_path(_t(10, 0)), _t(10, 0), key=key, lead=0.3,
                  join=0.0 if side == "CALL" else 0.2, sessionPeak=90.0)
    assert len(_entries(rows)) == 1


@pytest.mark.parametrize("side", SIDES)
def test_predict_no_index_price_at_the_check_means_no_buy(side):
    tr = TwoXTracker(_predict_params())
    start = _t(10, 0)
    idx = _index(side, start)
    rows = _feed_spot(tr, _key(side), _watch_path(start), lambda w: idx(w) if w <= _t(10, 30, 30) else None,
                      sessionPeak=90.0)
    assert _entries(rows) == [] and tr.predict_counts["noIndex"] == 1


@pytest.mark.parametrize("side", SIDES)
def test_predict_follow_through_off_means_2x_only(side):
    tr = TwoXTracker(_predict_params(predict_follow_pct=0.0))
    rows = _pfeed(tr, side, _watch_path(_t(10, 0)), _t(10, 0), sessionPeak=90.0)
    assert _entries(rows) == [] and tr.status()["predictWaiting"] == 0
    tr2 = TwoXTracker(_predict_params(predict_follow_pct=0.0))
    s = _sig(_pfeed(tr2, side, _breakout_path(_t(10, 0)), _t(10, 0)))
    assert s["books"][BOOK[side]] == PLANS       # 2X launch bought at once, CE and PE


@pytest.mark.parametrize("side", SIDES)
def test_predict_books_ignore_the_live_side_setting(side):
    """Paper measurement: both predict books run even when the live side setting pauses one."""
    other = "PUT" if side == "CALL" else "CALL"
    tr = TwoXTracker(_predict_params(best_sides=(other,)))
    rows = _pfeed(tr, side, _watch_path(_t(10, 0)), _t(10, 0), sessionPeak=90.0)
    assert _entries(rows)[0]["books"] == {BOOK[side]: PLANS}


@pytest.mark.parametrize("side", SIDES)
@pytest.mark.parametrize("k, ok", [(0.5, False), (1.0, True), (1.6, False)])
def test_predict_premium_band(side, k, ok):
    """NIFTY band Rs 30-80: launch at Rs 28 / 56 / 89.6."""
    tr = TwoXTracker(_predict_params())
    rows = _pfeed(tr, side, _scaled(_watch_path(_t(10, 0)), k), _t(10, 0), sessionPeak=90.0 * k)
    assert bool(_entries(rows)) is ok


@pytest.mark.parametrize("side", SIDES)
@pytest.mark.parametrize("start, ok", [((9, 20), False), ((10, 0), True), ((14, 10), True), ((14, 20), False)])
def test_predict_window_10_00_to_14_45(side, start, ok):
    """Launch at 09:51 (early), 10:31, 14:41 and 14:51: only 10:00-14:45 launches count."""
    tr = TwoXTracker(_predict_params(predict_last_buy_hm=""))
    rows = _pfeed(tr, side, _watch_path(_t(*start)), _t(*start), sessionPeak=90.0)
    assert bool(_entries(rows)) is ok


def _two_strikes(tr, k1, p1, s1, k2, p2, s2, extra1=None, extra2=None):
    times = sorted({w for w, _ in p1} | {w for w, _ in p2})
    a1, a2 = dict(p1), dict(p2)
    rows = []
    for when in times:
        batch = []
        if when in a1:
            batch.append({"key": k1, "premium": a1[when], "spot": s1(when), **(extra1 or {})})
        if when in a2:
            batch.append({"key": k2, "premium": a2[when], "spot": s2(when), **(extra2 or {})})
        rows += tr.observe(when, batch)
    return rows


@pytest.mark.parametrize("side", SIDES)
def test_predict_one_trade_at_a_time_per_side_across_indices(side):
    """NIFTY follow-through buy at 10:32 still open when a SENSEX launch of the same side is
    confirmed at 10:34: that side's book is busy."""
    tr = TwoXTracker(_predict_params())
    kn, ks = _key(side), f"SENSEX:{side}:82000"
    p1 = _watch_path(_t(10, 0), after=(70, 75, 80, 85, 90, 95))
    p2 = _scaled(_watch_path(_t(10, 2), after=(70, 75, 80, 85)), 3.0)
    i1, i2 = _index(side, _t(10, 0)), _index(side, _t(10, 2))
    rows = _two_strikes(tr, kn, p1, i1, ks, p2, lambda w: i2(w) * 82000 / 25000,
                        {"sessionPeak": 90.0}, {"sessionPeak": 270.0})
    (e,) = _entries(rows)
    assert e["key"] == kn
    assert tr.predict_counts["notPicked"] == 1


def test_predict_ce_and_pe_books_trade_independently():
    """A CE trade open does not block a PE follow-through (separate books, separate systems)."""
    tr = TwoXTracker(_predict_params())
    kc, kp = _key("CALL"), _key("PUT")
    pc = _watch_path(_t(10, 0), after=(70, 75, 80, 85, 90, 95))
    pp = _watch_path(_t(10, 2), after=(70, 75, 80, 85))
    ic, ip = _index("CALL", _t(10, 0)), _index("PUT", _t(10, 2))
    # one index for both strikes: CE's path drives it (PE sees +0.04 % up = not sliding)
    rows = _two_strikes(tr, kc, pc, ic, kp, pp, ic, {"sessionPeak": 90.0}, {"sessionPeak": 90.0})
    ent = _entries(rows)
    assert sorted((e["side"], list(e["books"])) for e in ent) == [("CALL", ["predict_ce"]), ("PUT", ["predict_pe"])]


@pytest.mark.parametrize("side", SIDES)
def test_predict_not_judged_on_first_price_after_frozen_chain(side):
    """No price for 90 s after the launch, then +24 %: the chain just resumed, so no buy (data gap)."""
    tr = TwoXTracker(_predict_params(freeze_min_strikes=1))
    path = _breakout_path(_t(10, 0))[:63] + [(_t(10, 32, 30), 70.0), (_t(10, 33, 30), 85.0)]
    rows = _pfeed(tr, side, path, _t(10, 0), sessionPeak=90.0)
    assert _entries(rows) == [] and tr.predict_counts["dataGap"] == 1


# ----------------------- split exit plan h<N>: half at +N %, rest at 2x with stop at entry (CE + PE)
# The h20 cases pin the mechanics with small numbers; the default (owner, Dec 28) is h75.
def _split_book(side, after, end_px, split=20):
    tr = TwoXTracker(_predict_params(split_target_pct=split))
    start = _t(10, 0)
    path = _breakout_path(start)[:63]
    t = path[-1][0]
    for px in after:
        t += timedelta(minutes=1)
        path.append((t, float(px)))
    _feed(tr, _key(side), path)
    _feed(tr, _key(side), [(_t(15, 16), end_px)])
    return tr, tr.status()["summary"]["books"]["breakout"][f"h{split}"]


@pytest.mark.parametrize("side", SIDES)
def test_split_plan_half_at_20_then_2x(side):
    tr, b = _split_book(side, (70, 85, 100, 121, 118), 110.0)                 # 56.28 -> 67.5 -> 112.6
    (fol,) = tr.followups
    t = fol["targets"]["h20"]
    assert t["half"] is True and t["reason"] == "target" and t["resultPct"] == pytest.approx(60.0)
    assert b["closed"] == 1 and b["hitTarget"] == 1 and b["hitFirstHalf"] == 1
    assert t["pnlSizedInr"] == pytest.approx(0.6 * 56.28 * 65 * fol["lots"], abs=0.02)


@pytest.mark.parametrize("side", SIDES)
def test_split_plan_runner_stopped_at_entry(side):
    """+20 % half banked at 70, then back to 55 (<= entry 56.28): rest sold at 55."""
    tr, b = _split_book(side, (70, 60, 55, 50), 50.0)
    t = tr.followups[0]["targets"]["h20"]
    assert t["reason"] == "breakeven_stop"
    assert t["resultPct"] == pytest.approx((0.1 + 0.5 * (55 / 56.28 - 1)) * 100, abs=0.01)
    assert b["wins"] == 1 and b["hitTarget"] == 0


@pytest.mark.parametrize("side", SIDES)
def test_split_plan_full_stop_before_the_first_half(side):
    tr, b = _split_book(side, (50, 40), 40.0)
    t = tr.followups[0]["targets"]["h20"]
    assert t["reason"] == "stop" and not t.get("half")
    assert t["resultPct"] == pytest.approx((40 / 56.28 - 1) * 100, abs=0.01)


@pytest.mark.parametrize("side", SIDES)
def test_split_plan_closes_at_15_15(side):
    tr, b = _split_book(side, (70, 80), 90.0)
    t = tr.followups[0]["targets"]["h20"]
    assert t["reason"] == "flat_15_15"
    assert t["resultPct"] == pytest.approx((0.1 + 0.5 * (90 / 56.28 - 1)) * 100, abs=0.01)


@pytest.mark.parametrize("side", SIDES)
def test_default_split_is_half_at_75_then_2x(side):
    """Owner, Dec 28: half at +75 % (56.28 -> 98.49), the rest at 2x (112.56)."""
    assert TwoXParams().split_target_pct == 75 and SPLIT in TwoXParams().target_keys
    tr, b = _split_book(side, (70, 85, 100, 105, 108), 110.0, split=75)      # 100 >= 98.49, never 2x
    t = tr.followups[0]["targets"][SPLIT]
    assert t["half"] is True and t["reason"] == "flat_15_15"
    assert t["resultPct"] == pytest.approx((0.375 + 0.5 * (110 / 56.28 - 1)) * 100, abs=0.01)
    tr, b = _split_book(side, (70, 85, 100, 121), 110.0, split=75)
    t = tr.followups[0]["targets"][SPLIT]
    assert t["reason"] == "target" and t["resultPct"] == pytest.approx(87.5)
    assert b["hitTarget"] == 1 and b["hitFirstHalf"] == 1
    tr, b = _split_book(side, (70, 85, 90, 60, 40), 40.0, split=75)          # never +75 %: stop
    t = tr.followups[0]["targets"][SPLIT]
    assert t["reason"] == "stop" and not t.get("half")


def test_split_plan_off():
    tr = TwoXTracker(_predict_params(split_target_pct=0))
    s = _sig(_feed(tr, _key("CALL"), _breakout_path(_t(10, 0))))
    assert s["books"]["breakout"] == ["trail", "50", "100", PEAK, STEP]


# ----------------------- peak exit plan p12 (CE + PE): fill 56.28, stop 42.21, +75 % 98.49, 2x 112.56
def _peak_run(side, after, *, step_s=60, end_px=None, plan=PEAK, **over):
    """``after``: prices every ``step_s`` seconds from the buy (or (seconds, price) pairs)."""
    tr = TwoXTracker(_predict_params(**over))
    path = _breakout_path(_t(10, 0))[:63]
    t0 = t = path[-1][0]
    for x in after:
        t = t0 + timedelta(seconds=x[0]) if isinstance(x, tuple) else t + timedelta(seconds=step_s)
        path.append((t, float(x[1] if isinstance(x, tuple) else x)))
    _feed(tr, _key(side), path)
    if end_px is not None:
        _feed(tr, _key(side), [(_t(15, 16), end_px)])
    row = tr.signals[0]
    assert row["fillPremium"] == pytest.approx(56.28, abs=0.01)
    return tr, row["_tgt"].get(plan)


@pytest.mark.parametrize("side", SIDES)
def test_peak_plan_sells_12pct_under_the_highest_price_after_2x(side):
    tr, t = _peak_run(side, (80, 110, 97, 115, 150, 133, 131))          # 150 -> 132 is 12 % under
    assert t["reason"] == "peak_trail" and t["peak"] == 150.0 and t["doubled"] is True
    assert t["resultPct"] == pytest.approx((131 / 56.28 - 1) * 100, abs=0.01)
    row = tr.signals[0]
    assert t["pnlSizedInr"] == pytest.approx((131 - 56.28) * 65 * row["lots"], abs=0.5)
    assert tr._books[("breakout", PEAK)]["busy"] < float("inf")            # the slot is free again
    # the room grows with the price: 25 rupees under 230 is still inside 12 %
    _, t = _peak_run(side, (80, 115, 230, 205))
    assert t["done"] is False
    _, t = _peak_run(side, (80, 115, 230, 205, 202))
    assert t["reason"] == "peak_trail"


@pytest.mark.parametrize("side", SIDES)
def test_peak_plan_holds_a_fall_before_2x(side):
    """+95 % then -12 %: the trail starts only once the option has doubled."""
    _, t = _peak_run(side, (80, 110, 96, 70))
    assert t["done"] is False and "doubled" not in t


@pytest.mark.parametrize("side", SIDES)
def test_peak_plan_stop_moves_to_entry_from_75pct(side):
    _, t = _peak_run(side, (80, 99, 70, 56))
    assert t["reason"] == "breakeven_stop" and t["resultPct"] == pytest.approx((56 / 56.28 - 1) * 100, abs=0.01)
    _, t = _peak_run(side, (80, 97, 70, 56, 50))                            # +72 %: the stop stays at 25 %
    assert t["done"] is False
    _, t = _peak_run(side, (80, 97, 70, 56, 42))
    assert t["reason"] == "stop"


@pytest.mark.parametrize("side", SIDES)
def test_peak_plan_crash_sells_at_once_only_when_fast(side):
    """150 -> 139 is 7.3 %: sold when it takes 10 s, held when it takes a minute (12 % would be 132)."""
    _, t = _peak_run(side, ((60, 115), (120, 150), (130, 139)))
    assert t["reason"] == "crash" and t["resultPct"] == pytest.approx((139 / 56.28 - 1) * 100, abs=0.01)
    _, t = _peak_run(side, ((60, 115), (120, 150), (180, 139)))
    assert t["done"] is False
    _, t = _peak_run(side, ((60, 115), (120, 150), (130, 141)))             # 6 %: too small
    assert t["done"] is False
    _, t = _peak_run(side, ((60, 90), (120, 105), (130, 95)))               # fast, but not doubled yet
    assert t["done"] is False
    _, t = _peak_run(side, ((60, 115), (120, 150), (130, 139)), peak_crash_pct=0.0)
    assert t["done"] is False                                              # rule off


@pytest.mark.parametrize("side", SIDES)
def test_peak_plan_closes_at_15_15_and_shows_no_private_fields(side):
    tr, _ = _peak_run(side, (80, 115, 120), end_px=118.0)
    t = tr.followups[0]["targets"][PEAK]
    assert t["reason"] == "flat_15_15" and t["resultPct"] == pytest.approx((118 / 56.28 - 1) * 100, abs=0.01)
    assert not [k for v in tr.followups[0]["targets"].values() for k in v if k.startswith("_")]
    b = tr.status()["summary"]["books"]["breakout"][PEAK]
    assert b["closed"] == 1 and b["wins"] == 1 and b["hitTarget"] == 1


@pytest.mark.parametrize("side", SIDES)
def test_live_view_hides_the_peak_plans_working_prices(side, monkeypatch):
    tr, t = _peak_run(side, (80, 115, 120))
    assert t["_recent"]
    monkeypatch.setattr(tx, "_tracker", tr)
    got = tx.live_view()["twoXRows"][0]["targets"][PEAK]
    assert got["peak"] == 120.0 and "_recent" not in got


def test_peak_plan_off_and_the_other_plans_unchanged():
    tr, t = _peak_run("CALL", (80, 115, 150, 131), peak_trail_pct=0)
    on, _ = _peak_run("CALL", (80, 115, 150, 131))
    assert t is None and PEAK not in tr.p.exit_plans
    for k in ("50", "100", SPLIT):
        assert tr.signals[0]["_tgt"][k] == on.signals[0]["_tgt"][k]


# ------------- step exit plan s50 (CE + PE): fill 56.28; steps 2x 112.56, 2.5x 140.70, 3x 168.84;
# ------------- a step counts from 10 % of the buy price above it: 118.19, 146.33, 174.47
def _step_run(side, after, **kw):
    return _peak_run(side, after, plan=STEP, **kw)


@pytest.mark.parametrize("side", SIDES)
@pytest.mark.parametrize("after, sold_at, locked", [
    ((80, 119, 113, 112), 112, 100),                   # over 2x, back to 2x: sold at 2x
    ((80, 119, 147, 145, 141, 140), 140, 150),         # the owner's "reached 70, back to 60: sell at 60"
    ((80, 119, 147, 175, 170, 168), 168, 200),         # 3x is the next step
    ((80, 119, 147, 90), 90, 150),                     # falls through the step: the real price, not the step
])
def test_step_plan_sells_when_it_falls_back_to_the_last_step(side, after, sold_at, locked):
    tr, t = _step_run(side, after)
    assert (t["reason"], t["lockedPct"], t["doubled"]) == ("step_stop", locked, True)
    assert t["resultPct"] == pytest.approx((sold_at / 56.28 - 1) * 100, abs=0.01)
    row = tr.signals[0]
    assert t["pnlSizedInr"] == pytest.approx((sold_at - 56.28) * 65 * row["lots"], abs=0.5)
    assert tr._books[("breakout", STEP)]["busy"] < float("inf")            # the slot is free again
    assert tr._books[("breakout", STEP)]["dayPnl"] == t["pnlSizedInr"]
    _, t = _step_run(side, after[:-1])
    assert t["done"] is False and t["lockedPct"] == locked


@pytest.mark.parametrize("side", SIDES)
def test_step_plan_holds_through_dips_and_has_no_top(side):
    """Touching 2x does not sell; dips above the last step do not sell; it runs past 4x and 5x."""
    _, t = _step_run(side, (80, 113, 110, 100, 60))
    assert t["done"] is False and t["lockedPct"] == 0.0                     # stop at entry only
    _, t = _step_run(side, (80, 119, 114, 147, 142, 175, 170, 230, 200, 289))
    assert t["done"] is False and t["peak"] == 289.0 and t["lockedPct"] == 400


@pytest.mark.parametrize("side", SIDES)
def test_step_plan_before_the_first_step(side):
    _, t = _step_run(side, (80, 99, 70, 56))
    assert t["reason"] == "breakeven_stop" and t["resultPct"] == pytest.approx((56 / 56.28 - 1) * 100, abs=0.01)
    _, t = _step_run(side, (80, 97, 70, 56, 43))                            # +72 %: the stop stays at 25 %
    assert t["done"] is False and t["lockedPct"] is None
    _, t = _step_run(side, (80, 97, 70, 56, 42))
    assert t["reason"] == "stop"


@pytest.mark.parametrize("side", SIDES)
def test_step_plan_closes_at_15_15_and_counts_as_doubled(side):
    tr, _ = _step_run(side, (80, 119, 130), end_px=128.0)
    t = tr.followups[0]["targets"][STEP]
    assert t["reason"] == "flat_15_15" and t["resultPct"] == pytest.approx((128 / 56.28 - 1) * 100, abs=0.01)
    b = tr.status()["summary"]["books"]["breakout"][STEP]
    assert b["closed"] == 1 and b["wins"] == 1 and b["hitTarget"] == 1


def test_step_plan_off_margin_and_the_other_plans_unchanged():
    path = (80, 119, 147, 140)
    tr, t = _step_run("CALL", path, step_size_pct=0)
    on, _ = _step_run("CALL", path)
    assert t is None and STEP not in tr.p.exit_plans
    for k in ("50", "100", SPLIT, PEAK):
        assert tr.signals[0]["_tgt"][k] == on.signals[0]["_tgt"][k]
    # margin 0: the step counts as soon as it is touched, and a rising price never sells itself
    _, t = _step_run("CALL", (80, 112.56), step_margin_pct=0.0)
    assert t["done"] is False and t["lockedPct"] == 100
    _, t = _step_run("CALL", (80, 112.56, 112.5), step_margin_pct=0.0)
    assert t["reason"] == "step_stop"


# ------------------------- no CALL that has already doubled from its last-hour low (CALL only)
def _low_then(side, path, low, low_at):
    """Quiet at 50 from 09:20, one print at ``low`` at ``low_at``, then ``path`` from 10:00."""
    early = [(t, low if t == low_at else 50.0) for t, _ in _flat(_t(9, 20), 40, 50.0, 60)]
    return [*early, *path]


@pytest.mark.parametrize("side, low, low_at, bought", [
    ("CALL", 27.0, _t(9, 50), False),          # 56 is +107 % from the low 41 min earlier
    ("CALL", 28.0, _t(9, 50), False),          # exactly doubled
    ("CALL", 29.0, _t(9, 50), True),           # +93 %
    ("CALL", 27.0, _t(9, 25), True),           # that low is over an hour old
    ("PUT", 27.0, _t(9, 50), True),            # documented market reason: big PUT days keep running
])
def test_predict_does_not_buy_a_2x_call_that_already_doubled(side, low, low_at, bought):
    tr = TwoXTracker(_predict_params())
    path = _low_then(side, _breakout_path(_t(10, 0)), low, low_at)
    s = [r for r in _pfeed(tr, side, path, _t(10, 0)) if r["status"] == "signal" and r["signalAt"] >= _t(10, 31).isoformat()][0]
    assert s["grade"] == "2X" and (BOOK[side] in s["books"]) is bought
    assert s["predictSkip"] == (None if bought else "alreadyDoubled")
    assert tr.predict_counts["alreadyDoubled"] == (0 if bought else 1)
    assert "breakout" in s["books"]                                         # the other books are unchanged


@pytest.mark.parametrize("side, low, bought", [("CALL", 34.0, False), ("CALL", 36.0, True), ("PUT", 34.0, True)])
def test_predict_already_doubled_is_judged_at_the_buy_price(side, low, bought):
    """Follow-through: launch at 56 (+65 %), but the buy a minute later is at 70 (+106 % / +94 %)."""
    tr = TwoXTracker(_predict_params())
    path = _low_then(side, _watch_path(_t(10, 0)), low, _t(9, 50))
    assert bool(_entries(_pfeed(tr, side, path, _t(10, 0), sessionPeak=90.0))) is bought
    assert tr.predict_counts["alreadyDoubled"] == (0 if bought else 1)
    off = TwoXTracker(_predict_params(predict_ce_max_rise60_pct=0.0))
    assert _entries(_pfeed(off, side, path, _t(10, 0), sessionPeak=90.0))


# ------------------------- index-turn books: buy on the index, before the option jumps (CE + PE)
TURN = {"CALL": "turn_ce", "PUT": "turn_pe"}


def _turn_feed(tr, side, moves, start=_t(9, 30), strikes=None, sym="NIFTY", base=25000.0, **extra):
    """``moves``: (time, index move in % our way from ``base``); held in between, one batch a minute."""
    sg = _sgn(side)
    strikes = strikes or {25000.0 + sg * 50.0: 50.0, 25000.0 + sg * 100.0: 40.0, 25000.0 - sg * 100.0: 120.0}
    rows, t, cur, todo = [], start, 0.0, list(moves)
    while todo:
        while todo and todo[0][0] <= t:
            cur = todo.pop(0)[1]
        spot = base * (1 + sg * cur / 100)
        rows += tr.observe(t, [{"key": f"{sym}:{side}:{int(k)}", "premium": px, "spot": spot, **extra}
                               for k, px in strikes.items()])
        t += timedelta(minutes=1)
    return rows


def _turns(rows):
    return [r for r in rows if r.get("status") == "signal" and r.get("entryKind") == "index_turn"]


@pytest.mark.parametrize("side", SIDES)
def test_index_turn_buys_nearest_the_money_at_once(side):
    """The index turns 0.2 % from its last-hour extreme at 10:20; the option has not moved at all."""
    tr = TwoXTracker(_best_params())
    rows = _turn_feed(tr, side, [(_t(10, 10), 0.1), (_t(10, 20), 0.21)])
    (r,) = _turns(rows)
    assert r["signalAt"] == _t(10, 20).isoformat() and r["side"] == side
    assert r["strike"] == 25000 + _sgn(side) * 50 and r["books"] == {TURN[side]: PLANS}
    assert r["fillPremium"] == pytest.approx(50.25) and r["stopPremium"] == pytest.approx(37.69)
    assert r["indexTurnPct"] == pytest.approx(0.21, abs=0.001) and r["lots"] == 4   # 14450 // (50.25 * 65)
    assert not [k for k in r if k.startswith("_")]
    other = "PUT" if side == "CALL" else "CALL"
    assert all(not tr._books[(TURN[other], pl)]["busy"] for pl in PLANS)
    s = tr.status()["summary"]
    assert s["turnEntries"] == 1 and s["signals"] == 0 and s["twoX"]["followed"] == 0   # not a launch


@pytest.mark.parametrize("side", SIDES)
def test_index_turn_trade_runs_through_the_exit_plans(side):
    tr = TwoXTracker(_best_params())
    _turn_feed(tr, side, [(_t(10, 20), 0.21)])
    key = f"NIFTY:{side}:{int(25000 + _sgn(side) * 50)}"
    out = _feed(tr, key, [(_t(10, 30), 90.0), (_t(10, 40), 108.0), (_t(10, 50), 100.0), (_t(15, 16), 60.0)])
    fol = [r for r in out if r["status"] == "followup"][0]
    assert fol["targets"][STEP]["reason"] == "step_stop"
    assert fol["targets"][STEP]["resultPct"] == pytest.approx((100 / 50.25 - 1) * 100, abs=0.01)
    assert fol["targets"]["100"]["reason"] == "target"
    assert len([r for r in out if r["status"] == "closed"]) == 1 and not tr._open
    assert all(tr._books[(TURN[side], pl)]["busy"] < float("inf") for pl in PLANS)
    b = tr.status()["summary"]["books"][TURN[side]]
    assert b[STEP]["closed"] == b["trail"]["closed"] == 1


@pytest.mark.parametrize("side", SIDES)
@pytest.mark.parametrize("moves, n", [
    ([(_t(10, 20), 0.19), (_t(10, 40), 0.19)], 0),                           # not far enough
    ([(_t(9, 50), 0.25), (_t(10, 30), 0.25)], 0),                            # turned before 10:00: gone
    ([(_t(14, 29), 0.25), (_t(14, 31), 0.25)], 1),
    ([(_t(14, 30), 0.25), (_t(14, 35), 0.25)], 0),                           # no buy from 14:30
    ([(_t(10, 5), 0.1), (_t(11, 30), 0.21)], 0),                             # the start is over an hour old
])
def test_index_turn_when_it_buys(side, moves, n):
    assert len(_turns(_turn_feed(TwoXTracker(_best_params()), side, moves))) == n


@pytest.mark.parametrize("side", SIDES)
def test_index_turn_signals_once_until_the_index_comes_back(side):
    """One signal per turn: after a stop it needs the index back within a third of the move."""
    tr = TwoXTracker(_best_params())
    key = f"NIFTY:{side}:{int(25000 + _sgn(side) * 50)}"
    rows = _turn_feed(tr, side, [(_t(10, 20), 0.21)])
    spot = lambda mv: 25000.0 * (1 + _sgn(side) * mv / 100)          # noqa: E731
    step = lambda t, px, mv: tr.observe(t, [{"key": key, "premium": px, "spot": spot(mv)}])   # noqa: E731
    rows += step(_t(10, 21), 37.0, 0.21)                               # stopped: every plan is free
    assert all(tr._books[(TURN[side], pl)]["busy"] < float("inf") for pl in PLANS)
    rows += step(_t(10, 22), 50.0, 0.25) + step(_t(10, 23), 50.0, 0.1) + step(_t(10, 24), 50.0, 0.25)
    assert len(_turns(rows)) == 1
    rows += step(_t(10, 25), 50.0, 0.05) + step(_t(10, 26), 50.0, 0.25)
    assert len(_turns(rows)) == 2


@pytest.mark.parametrize("side", SIDES)
def test_index_turn_one_trade_at_a_time_and_daily_stop(side):
    tr = TwoXTracker(_best_params())
    again = [(_t(10, 20), 0.21), (_t(10, 30), 0.0), (_t(10, 40), 0.21)]
    assert len(_turns(_turn_feed(tr, side, again))) == 1                    # the first is still open
    tr = TwoXTracker(_best_params())
    for pl in PLANS:
        tr._books[(TURN[side], pl)]["dayPnl"] = -99999.0
    tr._day = "2026-12-28"
    assert _turns(_turn_feed(tr, side, [(_t(10, 20), 0.21)])) == [] and not tr._open


@pytest.mark.parametrize("side", SIDES)
def test_index_turn_only_buys_live_in_band_near_the_money(side):
    sg = _sgn(side)
    mv = [(_t(10, 20), 0.21)]
    for strikes in ({25000.0 + sg * 50: 90.0}, {25000.0 + sg * 50: 25.0}, {25000.0 + sg * 200: 50.0}):
        assert _turns(_turn_feed(TwoXTracker(_best_params()), side, mv, strikes=strikes)) == []
    # an archived-strike price (backup feed) can be old: never bought, and its index price is not used
    tr = TwoXTracker(_best_params())
    assert _turns(_turn_feed(tr, side, mv, archivedTickFallback=True)) == [] and not tr._live_spot
    # SENSEX has its own band and lot
    (r,) = _turns(_turn_feed(TwoXTracker(_best_params()), side, mv, sym="SENSEX", base=82000.0,
                             strikes={82000.0 + sg * 100: 150.0, 82000.0 + sg * 200: 110.0}))
    assert r["strike"] == 82000 + sg * 200 and r["lotUnits"] == 20           # index at 82000 +/- 172


@pytest.mark.parametrize("side, bought", [("CALL", True), ("PUT", False)])
def test_index_turn_put_not_after_the_index_rose_for_an_hour(side, bought):
    """The predict books' PUT rule holds here too: the index is still +0.15 % on the hour."""
    tr = TwoXTracker(_best_params())
    rows = _turn_feed(tr, side, [(_t(9, 35), -0.4), (_t(10, 30), -0.15)] if side == "PUT"
                      else [(_t(10, 20), 0.21)])
    assert bool(_turns(rows)) is bought
    if side == "PUT":
        free = TwoXTracker(dataclasses.replace(_best_params(), predict_pe_max_index_rise60_pct=0.0))
        assert _turns(_turn_feed(free, side, [(_t(9, 35), -0.4), (_t(10, 30), -0.15)]))


@pytest.mark.parametrize("side", SIDES)
def test_index_turn_ignores_prices_before_the_open_and_a_resumed_chain(side):
    """A pre-open index print (yesterday's close) is no turn; nor is the first batch after a freeze."""
    tr = TwoXTracker(_best_params())
    rows = _turn_feed(tr, side, [(_t(9, 16), 0.5), (_t(10, 10), 0.5)], start=_t(9, 5))
    assert _turns(rows) == []
    tr = TwoXTracker(dataclasses.replace(_best_params(), freeze_min_strikes=2))
    key = [f"NIFTY:{side}:{int(25000 + _sgn(side) * d)}" for d in (50, 100)]

    def batch(t, px, mv):
        return tr.observe(t, [{"key": k, "premium": px, "spot": 25000.0 * (1 + _sgn(side) * mv / 100)} for k in key])
    for i in range(40):
        batch(_t(9, 40) + timedelta(seconds=30 * i), 50.0 + (i % 2), 0.0)
    for i in range(6):
        batch(_t(10, 0) + timedelta(seconds=30 * i), 50.0, 0.0)              # the chain stands still
    assert _turns(batch(_t(10, 5), 52.0, 0.25)) == []                         # it just came back
    assert len(_turns(batch(_t(10, 5, 30), 52.0, 0.25))) == 1


@pytest.mark.parametrize("side", SIDES)
def test_index_turn_off_and_the_other_books_unchanged(side):
    def run(**kw):
        tr = TwoXTracker(dataclasses.replace(_best_params(), **kw))
        rows = _pfeed(tr, side, _breakout_path(_t(10, 0)), _t(10, 0), join=0.3)
        return rows, _turns(rows)
    on, bought = run()
    off, none = run(turn_index_pct=0.0)
    assert bought and none == []
    assert [r for r in on if r.get("entryKind") != "index_turn"] == off


@pytest.mark.parametrize("side", SIDES)
def test_live_view_keeps_a_launch_and_an_index_turn_in_the_same_second_apart(side, monkeypatch):
    """The strike launches (2X) on the very batch the index turns: two rows, each with its own books."""
    tr = TwoXTracker(_best_params())
    path = _breakout_path(_t(10, 0))[:63]
    at = path[-1][0]
    _feed_spot(tr, _key(side), path, lambda w: 25000.0 * (1 + _sgn(side) * (0.25 if w >= at else 0.0) / 100))
    _feed(tr, _key(side), [(at + timedelta(minutes=1), 40.0)])              # both stopped: both closed
    monkeypatch.setattr(tx, "_tracker", tr)
    got = {r.get("entryKind"): r["books"] for r in tx.live_view()["bookRows"]}
    assert got["index_turn"] == {TURN[side]: PLANS}
    assert "breakout" in got[None] and TURN[side] not in got[None]


def test_checkpoint_signature_covers_books_and_counters(monkeypatch):
    """A checkpoint written before an exit plan existed has no slot for it: it must not be loaded."""
    monkeypatch.setattr(tx, "_sig_cache", None)
    a = tx._state_signature()
    assert f"predict_ce:{PEAK}" in a and "tooLateToDouble" in a
    assert f"turn_pe:{STEP}" in a and "_turn_armed" in a and "alreadyDoubled" in a
    real = tx.params_from_settings
    monkeypatch.setattr(tx, "params_from_settings", lambda s=None: dataclasses.replace(real(), peak_trail_pct=0))
    monkeypatch.setattr(tx, "_sig_cache", None)
    assert tx._state_signature() != a
    monkeypatch.setattr(tx, "_sig_cache", None)


def test_predict_settings_and_status_summary():
    from types import SimpleNamespace

    s = SimpleNamespace(
        twox_signal_predict_follow_pct=10.0, twox_signal_predict_wait_s=90.0, twox_signal_predict_end_hm="14:30",
        twox_signal_predict_ce_lead_max_index15_pct=0.07, twox_signal_predict_ce_join_min_index_pct=0.02,
        twox_signal_predict_pe_max_otm_pct=0.4, twox_signal_predict_pe_max_join_index_pct=0.05,
        twox_signal_predict_pe_patience_s=300.0,
        twox_signal_split_target_pct=30, twox_signal_peak_trail_pct=15, twox_signal_peak_crash_pct=0.0,
    )
    p = tx.params_from_settings(s)
    assert (p.predict_follow_pct, p.predict_wait_s, p.predict_end_hm) == (10.0, 90.0, "14:30")
    assert (p.predict_ce_lead_max_index15_pct, p.predict_ce_join_min_index_pct) == (0.07, 0.02)
    assert (p.predict_pe_max_otm_pct, p.predict_pe_max_join_index_pct) == (0.4, 0.05)
    assert p.predict_pe_patience_s == 300.0
    assert p.split_target_pct == 30 and p.exit_plans == ("trail", "50", "100", "h30", "p15", "s50")
    d = tx.params_from_settings(SimpleNamespace())
    assert (d.predict_follow_pct, d.predict_wait_s, d.predict_end_hm) == (8.0, 60.0, "14:45")
    assert d.exit_plans == ("trail", "50", "100", SPLIT, PEAK, STEP)
    assert (d.step_size_pct, d.step_margin_pct, d.turn_index_pct, d.turn_max_otm_pct) == (50, 10.0, 0.2, 0.5)
    assert d.predict_ce_max_rise60_pct == 100.0
    new = tx.params_from_settings(SimpleNamespace(
        twox_signal_step_size_pct=100, twox_signal_step_margin_pct=5.0, twox_signal_turn_index_pct=0.3,
        twox_signal_turn_max_otm_pct=0.4, twox_signal_predict_ce_max_rise60_pct=80.0,
    ))
    assert new.exit_plans[-1] == "s100" and (new.step_margin_pct, new.turn_index_pct) == (5.0, 0.3)
    assert (new.turn_max_otm_pct, new.predict_ce_max_rise60_pct) == (0.4, 80.0)
    dflt = tx.status_summary(SimpleNamespace())["rule"]
    assert "every +50% more, no top" in dflt["stepExit"] and "10% above it" in dflt["stepExit"]
    assert "0.2% under its highest price of the last hour buy a PUT" in dflt["indexTurn"]
    assert "no CE already >= 100% above its lowest price of the last hour" in dflt["predict"]
    rule = tx.status_summary(s)["rule"]
    assert "10%" in rule["predict"] and "90s" in rule["predict"] and "14:30" in rule["predict"]
    assert "0.07% up in the 15 min" in rule["predict"] and "rose >= 0.02%" in rule["predict"]
    assert "< 0.4% out of the money" in rule["predict"] and "fell < 0.05%" in rule["predict"]
    assert "only if, 90s-300s later" in rule["predict"]
    once = SimpleNamespace(twox_signal_predict_pe_patience_s=0.0)
    assert "only if, 60s later" in tx.status_summary(once)["rule"]["predict"]
    assert rule["splitExit"].startswith("plan h30: sell half at +30%")
    assert rule["peakExit"].startswith("plan p15: hold everything") and "at once" not in rule["peakExit"]
    text = tx.status_summary(SimpleNamespace())["rule"]["peakExit"]
    assert "sell all 12% under the highest price, or at once on a 7% fall within 15s" in text
    off = tx.status_summary(SimpleNamespace(
        twox_signal_predict_follow_pct=0.0, twox_signal_split_target_pct=0, twox_signal_peak_trail_pct=0,
        twox_signal_step_size_pct=0, twox_signal_turn_index_pct=0.0, twox_signal_predict_ce_max_rise60_pct=0.0,
    ))
    assert off["rule"]["peakExit"] == off["rule"]["stepExit"] == off["rule"]["indexTurn"] == "off"
    assert "no CE already" not in off["rule"]["predict"]
    assert "2X launches only" in off["rule"]["predict"] and off["rule"]["splitExit"] == "off"


def test_predict_config_defaults_match_params():
    from app.config import Settings

    st = Settings()
    d = TwoXParams()
    assert st.twox_signal_predict_follow_pct == d.predict_follow_pct
    assert st.twox_signal_predict_wait_s == d.predict_wait_s
    assert st.twox_signal_predict_end_hm == d.predict_end_hm
    assert st.twox_signal_predict_ce_lead_max_index15_pct == d.predict_ce_lead_max_index15_pct
    assert st.twox_signal_predict_ce_join_min_index_pct == d.predict_ce_join_min_index_pct
    assert st.twox_signal_predict_pe_max_otm_pct == d.predict_pe_max_otm_pct
    assert st.twox_signal_predict_pe_max_join_index_pct == d.predict_pe_max_join_index_pct
    assert st.twox_signal_predict_pe_patience_s == d.predict_pe_patience_s == 600.0
    assert st.twox_signal_split_target_pct == d.split_target_pct
    assert st.twox_signal_peak_trail_pct == d.peak_trail_pct == 12
    assert st.twox_signal_peak_crash_pct == d.peak_crash_pct == 7.0
    assert st.twox_signal_step_size_pct == d.step_size_pct == 50
    assert st.twox_signal_step_margin_pct == d.step_margin_pct == 10.0
    assert st.twox_signal_turn_index_pct == d.turn_index_pct == 0.2
    assert st.twox_signal_turn_max_otm_pct == d.turn_max_otm_pct == 0.5
    assert st.twox_signal_predict_ce_max_rise60_pct == d.predict_ce_max_rise60_pct == 100.0


# ------------------------- few-trades account: 1-2 precise buys a day, one at a time (CE + PE)
OTHER = {"CALL": "PUT", "PUT": "CALL"}


def _few_params(**kw) -> TwoXParams:
    """As production: at most 2 buys a day, and the index in the last 20 % of its range since 09:20."""
    return dataclasses.replace(_best_params(), **{"max_trades_day": 2, "day_range_min_place_pct": 80.0, **kw})


def _strikes_for(side):
    return {f"NIFTY:{x}:{int(25000 + _sgn(x) * 50)}": 50.0 for x in (side, OTHER[side])}


def _both_feed(tr, side, moves, end, start=_t(9, 15), prices=None):
    """Both sides' options near the money, one batch a minute. ``moves``: (time, index move in % our
    way); ``prices``: (time, key side, premium) changes."""
    px, rows, t, cur = _strikes_for(side), [], start, 0.0
    todo, chg = list(moves), list(prices or [])
    while t <= end:
        while todo and todo[0][0] <= t:
            cur = todo.pop(0)[1]
        while chg and chg[0][0] <= t:
            _w, x, v = chg.pop(0)
            px[f"NIFTY:{x}:{int(25000 + _sgn(x) * 50)}"] = v
        spot = 25000.0 * (1 + _sgn(side) * cur / 100)
        rows += tr.observe(t, [{"key": k, "premium": v, "spot": spot} for k, v in px.items()])
        t += timedelta(minutes=1)
    return rows


@pytest.mark.parametrize("side", SIDES)
@pytest.mark.parametrize("now_at, bought", [(0.21, False), (0.23, False), (0.25, True), (0.31, True)])
def test_index_turn_needs_the_index_near_its_day_end(side, now_at, bought):
    """Range since 09:20 is 0.3 %. The turn at 10:20 is bought only in its last 20 % our way (Dec 31:
    a CE bought at 28-48 % and a PE at 47-60 % of the range both ended at the stop)."""
    tr = TwoXTracker(_few_params())
    moves = [(_t(9, 25), 0.3), (_t(9, 40), 0.0), (_t(10, 20), now_at)]
    got = _turns(_turn_feed(tr, side, moves, start=_t(9, 15)))
    assert bool(got) is bought
    assert tr.predict_counts["notAtDayEnd"] == (0 if bought else 1)
    if bought:
        assert got[0]["books"] == {TURN[side]: PLANS}
        assert got[0]["dayPlacePct"] == pytest.approx(min(now_at / 0.3, 1.0) * 100, abs=0.1)
    # without the check the same turn is always bought
    free = TwoXTracker(_few_params(day_range_min_place_pct=0.0))
    assert len(_turns(_turn_feed(free, side, moves, start=_t(9, 15)))) == 1


@pytest.mark.parametrize("side", SIDES)
def test_day_range_starts_at_0920(side):
    """A spike in the first five minutes is not part of the range; one at 09:20 is."""
    late = [(_t(10, 25), 0.21)]                # over an hour after the spike: the PUT hour rule is quiet
    tr = TwoXTracker(_few_params())
    (r,) = _turns(_turn_feed(tr, side, [(_t(9, 16), 0.6), (_t(9, 20), 0.0), *late], start=_t(9, 15)))
    assert r["dayPlacePct"] == 100.0
    tr = TwoXTracker(_few_params())
    assert _turns(_turn_feed(tr, side, [(_t(9, 20), 0.6), (_t(9, 21), 0.0), *late], start=_t(9, 15))) == []
    assert tr.predict_counts["notAtDayEnd"] == 1


@pytest.mark.parametrize("side", SIDES)
def test_day_range_unknown_means_no_buy(side):
    """The tracker first saw the index at 09:40 (restart without memory): it cannot know the range."""
    tr = TwoXTracker(_few_params())
    assert _turns(_turn_feed(tr, side, [(_t(10, 20), 0.21)], start=_t(9, 40))) == []
    assert tr.predict_counts["dayRangeUnknown"] == 1 and tr._day_buys == 0
    ok = TwoXTracker(_few_params())
    assert len(_turns(_turn_feed(ok, side, [(_t(10, 20), 0.21)], start=_t(9, 25)))) == 1


@pytest.mark.parametrize("side", SIDES)
def test_one_trade_at_a_time_over_calls_and_puts(side):
    """While the first trade is open, the other side's turn is not bought; once it stopped out, it is."""
    moves = [(_t(10, 20), 0.21), (_t(10, 40), -0.05), (_t(10, 50), 0.05), (_t(11, 0), -0.2)]
    tr = TwoXTracker(_few_params())
    got = _turns(_both_feed(tr, side, moves, _t(11, 5)))
    assert [r["side"] for r in got] == [side] and tr._day_buys == 1
    tr = TwoXTracker(_few_params())
    got = _turns(_both_feed(tr, side, moves, _t(11, 5), prices=[(_t(10, 30), side, 37.0)]))
    assert [r["side"] for r in got] == [side, OTHER[side]] and tr._day_buys == 2
    # every book on its own (off): both sides are held at the same time
    off = TwoXTracker(_few_params(max_trades_day=0))
    assert [r["side"] for r in _turns(_both_feed(off, side, moves, _t(11, 5)))] == [side, OTHER[side]]


@pytest.mark.parametrize("side", SIDES)
@pytest.mark.parametrize("limit, n", [(1, 1), (2, 2), (3, 3)])
def test_no_more_than_the_days_trades(side, limit, n):
    """Three good turns, each stopped before the next: only the first ``limit`` are bought."""
    moves = [(_t(10, 20), 0.21), (_t(10, 40), -0.05), (_t(11, 0), 0.25)]
    prices = [(_t(10, 30), side, 30.0), (_t(10, 35), side, 50.0),
              (_t(10, 50), OTHER[side], 30.0)]
    tr = TwoXTracker(_few_params(max_trades_day=limit, daily_stop_inr=0.0))
    got = _turns(_both_feed(tr, side, moves, _t(11, 10), prices=prices))
    assert [r["side"] for r in got] == [side, OTHER[side], side][:n]
    assert tr._day_buys == n and tr.predict_counts["maxTradesDay"] == 3 - n
    acc = tr.status()["account"]
    assert (acc["maxTradesDay"], acc["buysToday"]) == (limit, n)


@pytest.mark.parametrize("side", SIDES)
def test_the_account_has_one_daily_stop(side):
    """A loss in one side's book counts for the other side's: over the stop, no more buys today."""
    tr = TwoXTracker(_few_params(daily_stop_inr=3000.0))
    tr._day = "2026-12-28"
    for pl in PLANS:
        tr._books[(TURN[OTHER[side]], pl)]["dayPnl"] = -3000.0
    assert _turns(_turn_feed(tr, side, [(_t(10, 20), 0.21)], start=_t(9, 15))) == [] and tr._day_buys == 0
    alone = TwoXTracker(_few_params(max_trades_day=0, daily_stop_inr=3000.0))
    alone._day = "2026-12-28"
    for pl in PLANS:
        alone._books[(TURN[OTHER[side]], pl)]["dayPnl"] = -3000.0
    assert len(_turns(_turn_feed(alone, side, [(_t(10, 20), 0.21)], start=_t(9, 15)))) == 1


@pytest.mark.parametrize("side", SIDES)
def test_other_books_only_record_with_few_trades(side):
    """A 2X breakout: only the predict book may buy it. Breakout / best books record it without a
    trade, and it is still followed to 15:15."""
    tr = TwoXTracker(_few_params(turn_index_pct=0.0, day_range_min_place_pct=0.0))
    rows = _pfeed(tr, side, _breakout_path(_t(10, 0)), _t(10, 0))
    s = _sig(rows)
    assert s["grade"] == "2X" and s["books"] == {BOOK[side]: PLANS} and s["bestSkip"] == "few_trades"
    assert tr._day_buys == 1
    assert _sig(_pfeed(TwoXTracker(_predict_params()), side, _breakout_path(_t(10, 0)), _t(10, 0)))["books"].keys() \
        >= {"breakout", BOOK[side]}
    rows = _feed(tr, _key(side), [(_t(15, 16), 60.0)])
    assert [r["status"] for r in rows if r["status"] == "followup"] == ["followup"]
    acc = tr.status()["summary"]["account"]
    assert acc[STEP]["closed"] == 1 and acc[STEP] == tr.status()["summary"]["books"][BOOK[side]][STEP]


@pytest.mark.parametrize("side", SIDES)
def test_morning_setups_only_record_with_few_trades(side):
    """09:15-09:20 range break: recorded and followed, but no paper trade in the few-trades account."""
    def run(p):
        tr = TwoXTracker(p)
        rows = _turn_feed(tr, side, [(_t(9, 21), 0.1)], start=_t(9, 15),
                          strikes={25000.0 + _sgn(side) * d: 50.0 for d in (0, 50, 100, 150)})
        rows += _turn_feed(tr, side, [(_t(9, 24), 0.1)], start=_t(9, 22),
                           strikes={25000.0 + _sgn(side) * d: 50.0 for d in (0, 50, 100, 150)})
        return [r for r in rows if r.get("status") == "signal" and r.get("shape") == "open"], tr
    (r,), tr = run(_few_params())
    assert r["entryTypes"] == ["range_break"] and r["books"] == {} and tr._day_buys == 0 and tr._follow_rows
    (r,), _tr = run(_few_params(max_trades_day=0))
    assert r["books"] == {"range_break": PLANS}


@pytest.mark.parametrize("side, bought", [("CALL", True), ("PUT", False)])
def test_day_end_check_on_the_predict_books_is_for_puts_only(side, bought):
    """Documented difference: CE predict buys made money from every part of the day's range, PE ones
    only near the day's low. A 2X launch with the index in the middle of its range since 09:20."""
    tr = TwoXTracker(_few_params(turn_index_pct=0.0))
    sg = _sgn(side)
    for t, mv in ((_t(9, 20), 0.3), (_t(9, 25), -0.3)):
        tr.observe(t, [{"key": f"NIFTY:{side}:26000", "premium": 1.0, "spot": 25000.0 * (1 + sg * mv / 100)}])
    s = _sig(_pfeed(tr, side, _breakout_path(_t(10, 0)), _t(10, 0)))
    assert s["grade"] == "2X" and (BOOK[side] in s["books"]) is bought
    assert s["predictSkip"] == (None if bought else "notAtDayEnd")
    if bought:
        assert s["dayPlacePct"] == pytest.approx(50.0, abs=0.5)


@pytest.mark.parametrize("side, bought", [("CALL", True), ("PUT", False)])
def test_day_end_check_on_a_follow_through_buy(side, bought):
    tr = TwoXTracker(_few_params(turn_index_pct=0.0))
    sg = _sgn(side)
    for t, mv in ((_t(9, 20), 0.3), (_t(9, 25), -0.3)):
        tr.observe(t, [{"key": f"NIFTY:{side}:26000", "premium": 1.0, "spot": 25000.0 * (1 + sg * mv / 100)}])
    rows = _pfeed(tr, side, _watch_path(_t(10, 0)), _t(10, 0), sessionPeak=90.0)
    assert bool(_entries(rows)) is bought and tr.predict_counts["confirmed"] == 1
    assert tr.predict_counts["notAtDayEnd"] == (0 if bought else 1)


def test_few_trades_settings_defaults_and_text():
    from types import SimpleNamespace

    from app.config import Settings

    st = Settings()
    assert (st.twox_signal_max_trades_day, st.twox_signal_day_range_from_hm) == (2, "09:20")
    assert st.twox_signal_day_range_min_place_pct == 80.0
    p = tx.params_from_settings(st)
    assert (p.max_trades_day, p.day_range_from_hm, p.day_range_min_place_pct) == (2, "09:20", 80.0)
    rule = tx.status_summary(st)["rule"]
    assert "at most 2 buys a day and one at a time" in rule["account"]
    assert "last 20% of its own range since 09:20" in rule["dayEnd"]
    off = tx.status_summary(SimpleNamespace(twox_signal_max_trades_day=0, twox_signal_day_range_min_place_pct=0.0))
    assert off["rule"]["account"].startswith("off") and off["rule"]["dayEnd"] == "off"


def test_few_trades_memory_survives_a_restart(monkeypatch):
    """The day's range and the number of buys are part of the saved memory."""
    monkeypatch.setattr(tx, "_sig_cache", None)
    a = tx._state_signature()
    assert "_day_range" in a and "_day_buys" in a and "notAtDayEnd" in a and "maxTradesDay" in a
    monkeypatch.setattr(tx, "_sig_cache", None)


# ------------------------- prediction scorecard: did the UP / NO call come true? (CE + PE)
def _preds(rows):
    return [r for r in rows if r.get("status") == "prediction"]


@pytest.mark.parametrize("side", SIDES)
def test_prediction_up_call_comes_true(side):
    """+24 % at 60 s -> UP at Rs 70; then 85 (+21 %), 105+ (+50 %), 141 (2x): all three 'up'."""
    tr = TwoXTracker(_predict_params())
    rows = _pfeed(tr, side, _watch_path(_t(10, 0), after=(70, 85, 100, 141, 150, 130)), _t(10, 0), sessionPeak=90.0)
    (pr,) = _preds(rows)
    assert pr["side"] == side and pr["call"] == "up" and pr["basis"] == "follow_through"
    assert pr["checkPremium"] == 70.0 and pr["followPct"] == pytest.approx(24.38, abs=0.01)
    assert pr["outcome"] == {"20": "up", "50": "up", "100": "up"}
    assert pr["maxGainPct"] == pytest.approx(101.43, abs=0.01)
    assert "_peak" not in pr and tr.status()["predictionsOpen"] == 0
    sc = tr.status()["summary"]["predictScore"][side]
    assert sc["up"]["n"] == 1 and sc["up"]["hit100Pct"] == 100.0 and sc["no"]["n"] == 0


@pytest.mark.parametrize("side", SIDES)
def test_prediction_no_call_and_its_outcome(side):
    """+3 % at 60 s -> NO at Rs 58; then 52 (-10 %) and 43 (-25 %): all three 'down' (NO was right).
    Single check (no PUT patience)."""
    tr = TwoXTracker(_predict_params(predict_pe_patience_s=0.0))
    rows = _pfeed(tr, side, _watch_path(_t(10, 0), after=(58, 52, 50, 48, 45, 43)), _t(10, 0), sessionPeak=90.0)
    (pr,) = _preds(rows)
    assert pr["call"] == "no" and pr["basis"] == "no_follow_through" and pr["checkPremium"] == 58.0
    assert pr["outcome"] == {"20": "down", "50": "down", "100": "down"}
    sc = tr.status()["summary"]["predictScore"][side]
    assert sc["no"] == {
        "n": 1, "hit20": 0, "hit20Pct": 0.0, "hit50": 0, "hit50Pct": 0.0, "hit100": 0, "hit100Pct": 0.0,
        "avgMaxGainPct": 0.0,
    }


@pytest.mark.parametrize("side", SIDES)
def test_prediction_open_levels_close_as_none_at_15_15(side):
    """UP at Rs 70, reaches 85 (+20 % 'up') but neither +50 % nor -25 %: 'none' for those at 15:15."""
    tr = TwoXTracker(_predict_params())
    rows = _pfeed(tr, side, _watch_path(_t(10, 0), after=(70, 85, 90, 80)), _t(10, 0), sessionPeak=90.0)
    assert _preds(rows) == [] and tr.status()["predictionsOpen"] == 1
    rows = _pfeed(tr, side, [(_t(15, 15), 80.0)], _t(10, 0), sessionPeak=90.0)
    (pr,) = _preds(rows)
    assert pr["outcome"] == {"20": "up", "50": "none", "100": "none"}


@pytest.mark.parametrize("side, call, basis, pe_buy", [
    ("CALL", "up", "2x_launch", True),
    ("PUT", "up", "2x_launch", True),
    ("PUT", "no", "put_2x_not_bought", False),
])
def test_prediction_2x_launch_judged_at_the_launch_price(side, call, basis, pe_buy):
    tr = TwoXTracker(_predict_params(predict_pe_buy_2x=pe_buy))
    _pfeed(tr, side, _breakout_path(_t(10, 0)), _t(10, 0))
    _pfeed(tr, side, [(_t(15, 15), 110.0)], _t(10, 0))
    (pr,) = tr.predictions
    assert pr["call"] == call and pr["basis"] == basis and pr["checkPremium"] == 56.0
    assert pr["outcome"]["20"] == "up" and pr["outcome"]["100"] == "up"        # 56 -> 121


@pytest.mark.parametrize("side, key, lead, basis", [
    ("CALL", "NIFTY:CALL:25000", 0.2, "index_already_ran"),
    ("PUT", "NIFTY:PUT:24800", 0.0, "far_from_money"),
])
def test_prediction_launch_time_rule_skips_are_no_calls(side, key, lead, basis):
    tr = TwoXTracker(_predict_params())
    _pfeed(tr, side, _watch_path(_t(10, 0), after=(70, 85)), _t(10, 0), key=key, lead=lead, sessionPeak=90.0)
    _pfeed(tr, side, [(_t(15, 15), 80.0)], _t(10, 0), key=key, lead=lead, sessionPeak=90.0)
    (pr,) = tr.predictions
    assert pr["call"] == "no" and pr["basis"] == basis and pr["checkPremium"] == 56.0


@pytest.mark.parametrize("side", SIDES)
def test_no_prediction_for_launches_the_predict_books_never_judge(side):
    """Out of band, or before 10:00: no scorecard row (CALL / PUT mirror)."""
    tr = TwoXTracker(_predict_params())
    _pfeed(tr, side, _scaled(_watch_path(_t(10, 0)), 1.6), _t(10, 0), sessionPeak=144.0)
    assert tr.predictions == [] and tr.status()["predictionsOpen"] == 0
    tr2 = TwoXTracker(_predict_params())
    _pfeed(tr2, side, _watch_path(_t(9, 20)), _t(9, 20), sessionPeak=90.0)
    assert tr2.predictions == [] and tr2.status()["predictionsOpen"] == 0


def test_predict_score_from_stored_events_and_rule_text():
    ev = [
        {"event": "TWOX_SIGNAL", "status": "prediction", "side": "CALL", "call": "up",
         "outcome": {"20": "up", "50": "up", "100": "down"}, "maxGainPct": 60.0},
        {"event": "TWOX_SIGNAL", "status": "prediction", "side": "CALL", "call": "up",
         "outcome": {"20": "down", "50": "down", "100": "down"}, "maxGainPct": 4.0},
        {"event": "TWOX_SIGNAL", "status": "prediction", "side": "CALL", "call": "no",
         "outcome": {"20": "up", "50": "none", "100": "none"}, "maxGainPct": 25.0},
    ]
    sc = tx.summarize(ev)["predictScore"]
    assert set(sc) == {"CALL"}
    assert sc["CALL"]["up"]["n"] == 2 and sc["CALL"]["up"]["hit20Pct"] == 50.0 and sc["CALL"]["up"]["hit100"] == 0
    assert sc["CALL"]["up"]["avgMaxGainPct"] == 32.0
    assert sc["CALL"]["no"]["hit20"] == 1 and sc["CALL"]["no"]["hit50"] == 0
    assert tx.summarize(ev)["signals"] == 0
    assert "+20 % before -10 %" in tx.status_summary()["rule"]["predictScore"]


# ------------------------------------------------------------ restart: checkpoint + restore
import json as _json
import threading as _threading


def _restart_env(monkeypatch, tmp_path, every=120.0):
    import app.services.radar_learning as rl

    monkeypatch.setattr(tx, "params_from_settings", lambda settings=None: _quiet_params())
    monkeypatch.setattr(tx, "enabled", lambda settings=None: True)
    monkeypatch.setattr(tx, "_checkpoint_every_s", lambda settings=None: every)
    monkeypatch.setattr(tx, "_checkpoint_path", lambda day: tmp_path / f"{day}.twox_state.pkl")
    monkeypatch.setattr(rl, "premium_tape_path", lambda date: tmp_path / f"{date}.premium.jsonl")


def _tape_run(tmp_path, side, restart_at=None, skip=()):
    """Feed the breakout path the way production does: append the batch to the tape, then hand
    it to the tracker. ``restart_at``: the process restarts before that batch (memory gone, files
    kept). ``skip``: batches never recorded (server down)."""
    tape = tmp_path / "2026-12-28.premium.jsonl"
    tape.unlink(missing_ok=True)
    for f in tmp_path.glob("*.twox_state.pkl"):
        f.unlink()
    tx.reset_for_tests()
    rows = []
    for i, (when, px) in enumerate(_breakout_path(_t(10, 0))):
        if i in skip:
            continue
        if i == restart_at:
            tx.reset_for_tests(allow_restore=True)
        cs = [{"key": _key(side), "premium": px, "spot": 25000.0}]
        with tape.open("a") as fh:
            fh.write(_json.dumps({"ts": when.isoformat(), "contracts": cs}) + "\n")
        rows += tx.observe_tape_batch(when, cs)
    return rows


@pytest.mark.parametrize("side", SIDES)
def test_restart_resumes_exactly_like_a_run_that_never_stopped(side, monkeypatch, tmp_path):
    """Restart one minute after the launch (last save 10:30, launch 10:31 replayed from the tape):
    the paper trade carries on and closes exactly as in an uninterrupted run."""
    _restart_env(monkeypatch, tmp_path)
    straight = _tape_run(tmp_path, side)
    restarted = _tape_run(tmp_path, side, restart_at=63)
    assert any(r["status"] == "closed" for r in straight)
    assert restarted == straight
    info = tx.restore_status()
    assert info["result"] == "restored" and info["tailBatches"] == 2 and info["openLaunches"] == 1
    assert info["checkpointAt"].startswith("2026-12-28T10:30:00") and info["tailGap"] is False
    tx.reset_for_tests()


@pytest.mark.parametrize("side", SIDES)
def test_without_checkpoints_a_restart_forgets_the_open_trade(side, monkeypatch, tmp_path):
    """The Dec 28 10:59 restart: with saving off, the launch made before it never gets an outcome."""
    _restart_env(monkeypatch, tmp_path, every=0.0)
    restarted = _tape_run(tmp_path, side, restart_at=63)
    assert [r["status"] for r in restarted] == ["signal"]
    assert tx.restore_status()["result"] == "no_checkpoint"
    tx.reset_for_tests()


@pytest.mark.parametrize("side", SIDES)
def test_restart_after_downtime_matches_the_recorded_tape(side, monkeypatch, tmp_path):
    """Server down for two batches: nothing was recorded then, so the restored run equals a
    straight run over the same (gapped) tape."""
    _restart_env(monkeypatch, tmp_path)
    straight = _tape_run(tmp_path, side, skip=(63, 64))
    restarted = _tape_run(tmp_path, side, restart_at=65, skip=(63, 64))
    assert restarted == straight and any(r["status"] == "closed" for r in straight)
    tx.reset_for_tests()


@pytest.mark.parametrize("side", SIDES)
def test_restore_refuses_a_checkpoint_from_other_code_or_another_day(side, monkeypatch, tmp_path):
    _restart_env(monkeypatch, tmp_path)
    _tape_run(tmp_path, side)
    saved = tmp_path / "2026-12-28.twox_state.pkl"
    assert saved.exists()
    monkeypatch.setattr(tx, "_sig_cache", "v0:older-fields")
    tx.reset_for_tests(allow_restore=True)
    assert tx._restore(_t(11, 0)) is None and tx.restore_status()["result"] == "code_changed"
    monkeypatch.setattr(tx, "_sig_cache", None)
    tx.reset_for_tests(allow_restore=True)
    assert tx._restore(_t(11, 0) + timedelta(days=1)) is None
    assert tx.restore_status()["result"] == "no_checkpoint"
    tx.reset_for_tests()


@pytest.mark.parametrize("side", SIDES)
def test_unreadable_checkpoint_starts_fresh_and_never_raises(side, monkeypatch, tmp_path):
    _restart_env(monkeypatch, tmp_path)
    (tmp_path / "2026-12-28.twox_state.pkl").write_bytes(b"not a checkpoint")
    tx.reset_for_tests(allow_restore=True)
    cs = [{"key": _key(side), "premium": 50.0, "spot": 25000.0}]
    assert tx.observe_tape_batch(_t(10, 0), cs) == []
    assert tx.restore_status()["result"].startswith("failed")
    assert tx._tracker is not None and tx._tracker._day == "2026-12-28"
    tx.reset_for_tests()


def test_checkpoint_keeps_only_today_and_saves_once_a_minute(monkeypatch, tmp_path):
    _restart_env(monkeypatch, tmp_path, every=60.0)
    (tmp_path / "2026-12-24.twox_state.pkl").write_bytes(b"old")
    writes = []
    real = tx.pickle.dumps
    monkeypatch.setattr(tx.pickle, "dumps", lambda *a, **k: writes.append(1) or real(*a, **k))
    tx.reset_for_tests()
    for s in range(0, 150, 10):
        tx.observe_tape_batch(_t(10, 0, 0) + timedelta(seconds=s), [{"key": _key("CALL"), "premium": 50.0}])
    assert len(writes) == 3                               # 10:00:00, 10:01:00, 10:02:00
    assert sorted(f.name for f in tmp_path.glob("*.twox_state.pkl")) == ["2026-12-28.twox_state.pkl"]
    tx.reset_for_tests()


def test_views_do_not_hang_while_a_batch_holds_the_lock(monkeypatch, tmp_path):
    _restart_env(monkeypatch, tmp_path)
    tx.reset_for_tests()
    tx.observe_tape_batch(_t(10, 0), [{"key": _key("CALL"), "premium": 50.0}])
    held = _threading.Event()
    release = _threading.Event()

    def hold():
        with tx._obs_lock:
            held.set()
            release.wait(5)

    th = _threading.Thread(target=hold)
    th.start()
    held.wait(5)
    try:
        assert tx.live_view()["date"] == "2026-12-28"
        assert "restart" in tx.status_summary()
    finally:
        release.set()
        th.join(5)
    tx.reset_for_tests()


def test_restart_status_and_config_default(monkeypatch):
    from app.config import Settings

    assert Settings().twox_signal_checkpoint_seconds == 60
    out = tx.status_summary(Settings())
    assert out["restart"]["checkpointEverySeconds"] == 60
    assert "replays the tape" in out["restart"]["text"]
    out = tx.status_summary(Settings(twox_signal_checkpoint_seconds=0))
    assert out["restart"]["text"].startswith("off")


# Loss rules at the moment of the buy (owner Dec 30: "proper rules to avoid losses", paper books).
@pytest.mark.parametrize("side", SIDES)
@pytest.mark.parametrize("launch, bought", [((13, 57), True), ((13, 59), False)])
def test_predict_follow_through_is_not_bought_from_1430(side, launch, bought):
    """The path launches 31 min in: judged at 14:29 (bought) or 14:31 (too late to double)."""
    tr = TwoXTracker(_predict_params())
    rows = _pfeed(tr, side, _watch_path(_t(*launch)), _t(*launch), sessionPeak=90.0)
    assert bool(_entries(rows)) is bought
    assert tr.predict_counts["tooLateToDouble"] == (0 if bought else 1)
    if not bought:
        assert [(t["call"], t["basis"]) for t in [*tr._pred_track, *tr.predictions]] == [("no", "tooLateToDouble")]


@pytest.mark.parametrize("side", SIDES)
def test_predict_2x_launch_is_not_bought_from_1430(side):
    for hm, bought in (("14:30", True), ("10:30", False), ("", True)):
        tr = TwoXTracker(_predict_params(predict_last_buy_hm=hm))
        s = _sig(_pfeed(tr, side, _breakout_path(_t(10, 0)), _t(10, 0)))
        assert (BOOK[side] in s["books"]) is bought
        assert s["predictSkip"] == (None if bought else "tooLateToDouble")


def _hour_feed(tr, side, path, start, rise):
    """The index is ``rise`` % lower an hour before the launch, then flat (or joining for CALL)."""
    base = _index(side, start, 0.0, None)
    launch = start + timedelta(minutes=31)

    def at(when):
        px = base(when)
        return px / (1 + rise / 100) if when <= launch - timedelta(minutes=40) else px
    early = [(start - timedelta(minutes=m), 60.0) for m in range(45, 0, -1)]
    return _feed_spot(tr, _key(side), [*early, *path], at, sessionPeak=90.0)


@pytest.mark.parametrize("side, rise, bought", [
    ("PUT", 0.3, False), ("PUT", 0.11, False), ("PUT", 0.09, True), ("PUT", 0.0, True), ("PUT", -0.3, True),
    ("CALL", 0.3, True), ("CALL", -0.3, True),
])
def test_predict_put_is_not_bought_after_the_index_rose_for_an_hour(side, rise, bought):
    """PUT only (documented market reason: good CALLs start off a low, so the CALL mirror costs)."""
    tr = TwoXTracker(_predict_params())
    rows = _hour_feed(tr, side, _watch_path(_t(11, 0)), _t(11, 0), rise)
    assert bool(_entries(rows)) is bought
    assert tr.predict_counts["indexRoseLastHour"] == (0 if bought else 1)


def test_predict_hour_rule_needs_an_hour_of_index_prices_and_can_be_off():
    tr = TwoXTracker(_predict_params())
    assert _entries(_pfeed(tr, "PUT", _watch_path(_t(10, 0)), _t(10, 0), sessionPeak=90.0))
    tr = TwoXTracker(_predict_params(predict_pe_max_index_rise60_pct=0.0))
    assert _entries(_hour_feed(tr, "PUT", _watch_path(_t(11, 0)), _t(11, 0), 0.3))


def test_predict_loss_rules_come_from_settings_and_show_in_the_rule_text():
    from tests.mock_defaults import settings_mock

    s = settings_mock()
    p = tx.params_from_settings(s)
    assert (p.predict_last_buy_hm, p.predict_pe_max_index_rise60_pct) == ("14:30", 0.1)
    text = tx.status_summary(s)["rule"]["predict"]
    assert "No buy from 14:30" in text and "index rose > 0.1%" in text
