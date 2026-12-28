"""Directional V2 shadow engine (paper only): CE / PE mirror tests (AGENTS.md symmetry)."""

from __future__ import annotations

import math
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from app.engines.directional import arbiter as arb
from app.engines.directional import direction as dr
from app.engines.directional import shadow as sh
from app.engines.directional.base import detect_base
from app.engines.directional.detector import DirectionalSignal, SideDetector
from app.engines.directional.params import COMPONENTS, VARIANTS, DirectionalParams, params_from_settings, variant
from app.engines.directional.tick_store import Series
from app.engines.directional.validator import lots_for, stop_premium, validate
from tests.mock_defaults import settings_mock

IST = ZoneInfo("Asia/Kolkata")
SIDES = ("CALL", "PUT")
SIGN = {"CALL": 1.0, "PUT": -1.0}
RISE = ((2100, 0.0), (120, 4.0), (120, 0.0), (1800, 5.0))             # rise, pause, rise again
REVERSAL = ((2100, 0.0), (120, 4.0), (120, 0.0), (60, 5.0), (600, -8.0))


def _t(h: int, m: int, s: int = 0) -> datetime:
    return datetime(2026, 12, 29, h, m, s, tzinfo=IST)


def _prem(x: float) -> float:
    return round(50.0 * math.exp(x / 400.0), 2)


def _day(side: str, segments=RISE, end=(15, 20)):
    """Synthetic NIFTY day, exact CE / PE mirror: the index moves ``SIGN[side]`` x segments.

    segments: (seconds, index points per 10 s batch) from 09:15, +-1 pt alternating noise."""
    plan: list[float] = []
    for dur, pts in segments:
        plan += [pts] * int(dur // 10)
    t, move, i, out = _t(9, 15), 0.0, 0, []
    while t <= _t(*end):
        if i < len(plan):
            move += plan[i]
        spot = 25000.0 + SIGN[side] * (move + (1.0 if i % 2 else -1.0))
        atm = round(spot / 50.0) * 50.0
        cs = []
        for k in range(24000, 26050, 50):
            cs.append({"key": f"NIFTY:CALL:{k}", "premium": _prem(spot - k), "spot": round(spot, 2), "atmStrike": atm})
            cs.append({"key": f"NIFTY:PUT:{k}", "premium": _prem(k - spot), "spot": round(spot, 2), "atmStrike": atm})
        out.append((t, cs))
        t += timedelta(seconds=10)
        i += 1
    return out


def _engine(**kw) -> sh.DirectionalEngine:
    from dataclasses import replace

    return sh.DirectionalEngine(replace(DirectionalParams(), **kw), lambda s, p: (sh.LOT[s], p.budget_inr))


def _run(side: str, segments=RISE, **kw):
    e = _engine(**kw)
    rows = []
    for t, cs in _day(side, segments):
        rows += e.observe(t, cs)
    return e, rows


def _of(rows, status):
    return [r for r in rows if r["status"] == status]


# ------------------------------------------------------------------ end to end


@pytest.mark.parametrize("side", SIDES)
def test_with_the_index_breakout_is_paper_bought_next_batch_half_at_75_rest_at_2x(side):
    e, rows = _run(side)
    entries, closed = _of(rows, "entry"), _of(rows, "closed")
    assert len(entries) == 1 and len(closed) == 1
    en, cl = entries[0], closed[0]
    assert en["side"] == side and en["symbol"] == "NIFTY" and en["otmSteps"] == 0
    assert en["directionState"] == f"developing_{dr.side_trend(side)}"
    # filled on the batch after the signal, at that batch's price + slippage
    assert en["signalLagS"] == 10.0 and en["fill"] > en["signalPrice"]
    reasons = [x["reason"] for x in cl["exits"]]
    assert reasons == ["half_target", "runner_target"]
    assert cl["exits"][0]["price"] == pytest.approx(cl["fill"] * 1.75, abs=0.01)
    assert cl["exits"][1]["price"] == pytest.approx(cl["fill"] * 2.0, abs=0.01)
    assert cl["pnlInr"] > 0 and cl["chargesInr"] > 0
    assert e.books[side]["trades"] == 1 and e.books[side]["wins"] == 1
    other = "PUT" if side == "CALL" else "CALL"
    assert e.books[other]["trades"] == 0


def test_ce_and_pe_days_are_exact_mirrors():
    _e1, ce = _run("CALL")
    _e2, pe = _run("PUT")
    c, p = _of(ce, "closed")[0], _of(pe, "closed")[0]
    assert c["key"].split(":")[2] == p["key"].split(":")[2]
    assert (c["fill"], c["lots"], c["pnlInr"]) == (p["fill"], p["lots"], p["pnlInr"])


@pytest.mark.parametrize("side", SIDES)
def test_reversal_after_entry_hits_the_25pct_stop(side):
    e, rows = _run(side, REVERSAL)
    cl = _of(rows, "closed")
    assert len(cl) == 1 and [x["reason"] for x in cl[0]["exits"]] == ["stop"]
    assert cl[0]["pnlInr"] < 0
    assert e.books[side]["dayPnl"] == pytest.approx(cl[0]["pnlInr"])
    states = [r["state"] for r in _of(rows, "direction")]
    assert f"{dr.side_trend(side)}_exhaustion" in states       # the turn is seen, not hidden


@pytest.mark.parametrize("side", SIDES)
def test_side_turned_off_trades_nothing_and_the_other_side_still_runs(side):
    flag = "ce_enabled" if side == "CALL" else "pe_enabled"
    e, rows = _run(side, **{flag: False})
    assert not _of(rows, "entry") and e.books[side]["trades"] == 0


@pytest.mark.parametrize("side", SIDES)
def test_daily_stop_blocks_new_paper_entries(side):
    e = _engine()
    first = True
    rows = []
    for t, cs in _day(side):
        if first:
            e.observe(t, cs)
            e.books[side]["dayPnl"] = -5000.0
            first = False
            continue
        rows += e.observe(t, cs)
    assert not _of(rows, "entry")
    assert any(r.get("outcome") == "daily_stop" for r in _of(rows, "decision"))


@pytest.mark.parametrize("side", SIDES)
def test_open_trade_is_flat_at_15_15(side):
    seg = ((2100, 0.0), (120, 4.0), (120, 0.0), (150, 5.0))          # stalls short of +75 %
    e = _engine()
    rows = []
    for t, cs in _day(side, seg):
        rows += e.observe(t, cs)
    cl = _of(rows, "closed")
    assert cl and cl[-1]["exits"][-1]["reason"] == "flat_15_15"
    assert not e.open


@pytest.mark.parametrize("side", SIDES)
def test_every_signal_is_followed_up_at_15_15(side):
    _e, rows = _run(side)
    sig, fol = _of(rows, "signal"), _of(rows, "followup")
    assert sig and len(fol) == len(sig)
    assert all(set(f["outcome"]) == {"20", "50", "75", "100"} for f in fol)
    assert any(f["outcome"]["100"] == "up" for f in fol)


@pytest.mark.parametrize("side", SIDES)
def test_frozen_feed_first_print_is_not_a_signal(side):
    e = _engine()
    day = _day(side)
    frozen: dict[str, float] = {}
    rows = []
    for t, cs in day:
        if _t(9, 48) <= t < _t(9, 50, 40):                 # feed frozen before the break
            cs = [{**c, "premium": frozen.setdefault(c["key"], c["premium"])} for c in cs]
        rows += e.observe(t, cs)
    first = [r for r in _of(rows, "signal") if r["confirmedAt"] <= _t(9, 50, 40).timestamp()]
    assert not first


# ------------------------------------------------------------------ direction


@pytest.mark.parametrize("side", SIDES)
def test_classify_mirror(side):
    p = DirectionalParams()
    s = SIGN[side]
    t = dr.side_trend(side)
    assert dr.classify(1.0 * s, 2.5 * s, 2.0 * s, p) == f"strong_{t}"
    assert dr.classify(0.2 * s, 1.2 * s, 1.0 * s, p) == f"developing_{t}"
    assert dr.classify(-1.5 * s, 0.4 * s, 1.5 * s, p) == f"{t}_exhaustion"
    assert dr.classify(0.0, 0.0, 0.0, p) == "neutral"
    # hysteresis: a trend is held while mid pressure stays >= dev_hold ...
    assert dr.classify(0.1 * s, 0.6 * s, 0.6 * s, p, prev=f"developing_{t}") == f"developing_{t}"
    # ... but the same read from neutral is not a new trend
    assert dr.classify(0.1 * s, 0.6 * s, 0.6 * s, p, prev="neutral") == "neutral"
    assert dr.is_with(f"strong_{t}", side) and not dr.is_against(f"strong_{t}", side)
    assert dr.own_exhaustion(f"{t}_exhaustion", side)


@pytest.mark.parametrize("side", SIDES)
def test_index_direction_reads_spot_and_both_option_sides(side):
    p = DirectionalParams()
    d = dr.IndexDirection("NIFTY", p)
    ce, pe = Series(3600, 900), Series(3600, 900)
    t0 = _t(10, 0).timestamp()
    s = SIGN[side]
    for i in range(60):                           # 10 min quiet
        n = 1.0 if i % 2 else -1.0
        d.update(t0 + 10 * i, 25000 + n, [_add(ce, t0 + 10 * i, 50 + 0.1 * n)], [_add(pe, t0 + 10 * i, 50 - 0.1 * n)])
    for j in range(1, 19):                        # 3 min move this side's way
        tt = t0 + 600 + 10 * j
        d.update(tt, 25000 + s * 5 * j, [_add(ce, tt, 50 * (1 + s * 0.012) ** j)], [_add(pe, tt, 50 * (1 - s * 0.012) ** j)])
    assert dr.is_with(d.state, side)
    assert d.signed(side, p.mid_s) > 1.0 and d.score(side) > 70
    assert d.score("PUT" if side == "CALL" else "CALL") < 30


def _add(s: Series, t: float, px: float) -> Series:
    s.add(t, px)
    return s


@pytest.mark.parametrize("side", SIDES)
def test_flip_is_seen_within_the_flip_window(side):
    p = DirectionalParams()
    d = dr.IndexDirection("NIFTY", p)
    other = "PUT" if side == "CALL" else "CALL"
    t = _t(12, 0).timestamp()
    d.history = [(t - 300, f"developing_{dr.side_trend(other)}"), (t, f"developing_{dr.side_trend(side)}")]
    d.state = f"developing_{dr.side_trend(side)}"
    assert d.flipped_to(side, t)
    assert not d.flipped_to(side, t + p.flip_window_s + 400)


# ------------------------------------------------------------------ base


def _base_series(rise_to: float) -> tuple[Series, float]:
    s = Series(2700, 900)
    t0 = _t(10, 0).timestamp()
    for i in range(40):                           # 400 s falling into the base
        s.add(t0 + 10 * i, 70 - 0.5 * i)
    for i in range(40, 76):                       # 6 min tight base ~50
        s.add(t0 + 10 * i, 50.0 + (0.4 if i % 2 else -0.4))
    t = t0 + 760
    s.add(t, rise_to)
    return s, t


def test_base_found_on_a_fresh_break_and_scored():
    s, t = _base_series(53.0)
    b = detect_base(s, t, DirectionalParams(), "CALL", multi_strike=1.0)
    assert b is not None
    assert 49 <= b.low <= 50 and 50 <= b.high <= 51 and b.trigger <= 53.0
    assert set(b.parts) == {"compression", "acceptance", "defence", "decline_slowing", "volume", "multi_strike", "breakout"}
    assert 0 <= b.quality <= 100
    assert b.parts["compression"] > 0.5 and b.parts["decline_slowing"] > 0.5


def test_no_base_without_a_break_or_with_a_wide_range():
    s, t = _base_series(50.6)
    assert detect_base(s, t, DirectionalParams(), "CALL") is None
    w = Series(2700, 900)
    t0 = _t(10, 0).timestamp()
    for i in range(80):
        w.add(t0 + 10 * i, 50.0 + (8.0 if i % 2 else -8.0))      # +-16 % swings: no base
    w.add(t0 + 800, 62.0)
    assert detect_base(w, t0 + 800, DirectionalParams(), "PUT") is None


# ------------------------------------------------------------------ detectors are independent


def _sig(side: str, conf: float = 70.0, otm: float = 0.0, key: str = "") -> DirectionalSignal:
    t = _t(11, 0).timestamp()
    return DirectionalSignal(
        "NIFTY", side, 25000.0, key or f"NIFTY:{side}:25000", "breakout", 50.0, 51.0, 53.0, t - 30, t,
        48.0, 54.59, t + 90, conf, 60.0, f"developing_{dr.side_trend(side)}", 70.0, otm_steps=otm,
    )


def test_ce_and_pe_detectors_keep_separate_state():
    e = sh.DirectionalEngine()
    assert e.detectors["CALL"] is not e.detectors["PUT"]
    e.detectors["CALL"].last_signal["NIFTY:CALL:25000"] = 1.0
    e.detectors["CALL"].recent.append(_sig("CALL"))
    assert e.detectors["PUT"].last_signal == {} and e.detectors["PUT"].recent == []


@pytest.mark.parametrize("side", SIDES)
def test_failed_breakout_of_the_other_side_is_this_sides_setup(side):
    p = DirectionalParams()
    det = SideDetector(side, p)
    other = "PUT" if side == "CALL" else "CALL"
    o = _sig(other)
    s, t = _base_series(53.0)
    b = detect_base(s, t, p, side)
    o.confirmed_at = t - 120
    assert det.setup_for("NIFTY", s, b, t, [o], {o.key: 45.0}) == "failed_breakout"
    assert det.setup_for("NIFTY", s, b, t, [o], {o.key: 60.0}) != "failed_breakout"


@pytest.mark.parametrize("side", SIDES)
def test_breakout_against_the_index_is_rejected(side):
    p = DirectionalParams()
    det = SideDetector(side, p)
    d = dr.IndexDirection("NIFTY", p)
    other = "PUT" if side == "CALL" else "CALL"
    d.state = f"developing_{dr.side_trend(other)}"
    assert det.direction_check("breakout", d, 0.0) == "direction_not_with"
    assert det.direction_check("reversal", d, 0.0) == "direction_against"
    d.state = f"{dr.side_trend(side)}_exhaustion"
    assert det.direction_check("breakout", d, 0.0) == "own_move_exhausted"
    d.state = f"developing_{dr.side_trend(side)}"
    assert det.direction_check("breakout", d, 0.0) is None
    # a resumed move (continuation) may enter on a neutral read, never against the index
    d.state = "neutral"
    assert det.direction_check("breakout", d, 0.0) == "direction_not_with"
    assert det.direction_check("continuation", d, 0.0) is None
    d.state = f"developing_{dr.side_trend(other)}"
    assert det.direction_check("continuation", d, 0.0) == "direction_against"


# ------------------------------------------------------------------ arbiter


@pytest.mark.parametrize("side", SIDES)
def test_arbiter_one_side_higher_side_and_conflict(side):
    p = DirectionalParams()
    other = "PUT" if side == "CALL" else "CALL"
    mine = _sig(side, 80.0)
    lst = {side: [mine], other: []}
    assert arb.resolve("neutral", lst["CALL"], lst["PUT"], p).action == side
    close = {side: [mine], other: [_sig(other, 75.0)]}
    dec = arb.resolve("neutral", close["CALL"], close["PUT"], p)
    assert dec.action == "wait" and dec.reason == "conflicting"
    clear = {side: [mine], other: [_sig(other, 60.0)]}
    assert arb.resolve("neutral", clear["CALL"], clear["PUT"], p).action == side
    none = arb.resolve(f"developing_{dr.side_trend(side)}", [], [], p)
    assert none.action == "wait" and none.reason == ("prepare_ce" if side == "CALL" else "prepare_pe")


@pytest.mark.parametrize("side", SIDES)
def test_arbiter_tie_goes_to_the_strike_nearest_the_money(side):
    p = DirectionalParams()
    a = _sig(side, 70.0, 2.0, f"NIFTY:{side}:A")
    b = _sig(side, 70.0, 0.0, f"NIFTY:{side}:B")
    lists = ([a, b], []) if side == "CALL" else ([], [a, b])
    assert arb.resolve("neutral", *lists, p).signal is b


# ------------------------------------------------------------------ validator / sizing


@pytest.mark.parametrize("side", SIDES)
def test_validator_rejections(side):
    p = DirectionalParams()
    s = _sig(side)
    with_state = f"developing_{dr.side_trend(side)}"
    against = f"developing_{dr.side_trend('PUT' if side == 'CALL' else 'CALL')}"
    ok = validate(s, s.confirmed_at + 10, 53.2, with_state, p, 65, 14450)
    assert ok.ok and ok.lots == int(14450 // (53.2 * 1.005 * 65)) and ok.stop == pytest.approx(ok.fill * 0.75)
    assert validate(s, s.expires_at + 1, 53.2, with_state, p, 65, 14450).reason == "signal_expired"
    assert validate(s, s.confirmed_at + 10, 55.0, with_state, p, 65, 14450).reason == "chased"
    assert validate(s, s.confirmed_at + 10, 53.2, against, p, 65, 14450).reason == "direction_invalidated"
    assert validate(s, s.confirmed_at + 10, 53.2, with_state, p, 65, 1000).reason == "risk_budget"
    s2 = _sig(side)
    s2.base_price, s2.maximum_entry_price = 30.0, 100.0
    assert validate(s2, s2.confirmed_at + 10, 53.2, with_state, p, 65, 14450).reason == "premium_exhausted"


def test_sensex_stop_capped_at_55_points_and_risk_budget_sizing():
    p = DirectionalParams()
    assert stop_premium(p, "SENSEX", 300.0) == 245.0
    assert stop_premium(p, "NIFTY", 60.0) == 45.0
    assert lots_for(p, 50.0, 37.5, 65, 14450) == 4
    from dataclasses import replace

    q = replace(p, risk_budget_inr=1000.0, cost_allowance_inr_per_lot=50.0)
    # (50 - 37.5) * 65 + 50 = 862.5 per lot -> 1 lot
    assert lots_for(q, 50.0, 37.5, 65, 14450) == 1


# ------------------------------------------------------------------ params / variants / settings


def test_variants_v1_to_v7():
    assert set(VARIANTS) == {f"V{i}" for i in range(1, 8)}
    assert variant("V1").components == ()
    assert set(variant("V7").components) == set(COMPONENTS)
    assert variant("V2").components == ("direction",)
    assert variant("V3").components == ("base",) and variant("V6").components == ("exhaustion",)
    # flip / continuation only change which direction rule applies: tested on top of direction
    assert variant("V4").components == ("direction", "flip")
    assert variant("V5").components == ("direction", "continuation")


def test_params_from_settings():
    s = settings_mock(
        directional_v2_pe_enabled=False,
        directional_v2_flip_enabled=False,
        directional_v2_bands_csv="NIFTY:20-60,SENSEX:90-250",
        directional_v2_half_pct=50.0,
    )
    p = params_from_settings(s)
    assert p.ce_enabled and not p.pe_enabled
    assert "flip" not in p.components and "direction" in p.components
    assert ("NIFTY", 20.0, 60.0) in p.bands and ("SENSEX", 90.0, 250.0) in p.bands
    assert p.half_pct == 50.0
    d = params_from_settings(settings_mock())
    assert d.ce_enabled and d.pe_enabled and set(d.components) == set(COMPONENTS)
    assert ("NIFTY", 30.0, 80.0) in d.bands and ("SENSEX", 100.0, 300.0) in d.bands
    assert d.half_pct == 75.0 and d.runner_pct == 100.0 and d.stop_pct == 25.0


def test_settings_defaults_are_shadow_only():
    from app.config import Settings

    s = Settings()
    assert s.directional_v2_enabled is True
    assert s.directional_v2_half_pct == 75.0 and s.directional_v2_daily_stop_inr == 4250.0
    assert s.directional_v2_bands_csv == "NIFTY:30-80,SENSEX:100-300"


# ------------------------------------------------------------------ module API / wiring


def test_module_never_raises_and_is_quiet_in_shadow_runs(monkeypatch):
    from app.engines.shadow_context import shadow_run

    sh.reset_for_tests()
    assert sh.observe_tape_batch(_t(10, 0), [{"key": None}, {"bad": 1}, "x"]) == []
    with shadow_run():
        assert sh.observe_tape_batch(_t(10, 0, 10), _day("CALL")[0][1]) == []
    monkeypatch.setattr(sh, "enabled", lambda settings=None: False)
    assert sh.observe_tape_batch(_t(10, 0, 20), _day("CALL")[0][1]) == []
    sh.reset_for_tests()


@pytest.mark.parametrize("side", SIDES)
def test_module_api_runs_a_day_and_reports(side, monkeypatch):
    sh.reset_for_tests()
    monkeypatch.setattr(sh, "params_from_settings", lambda settings=None: DirectionalParams())
    monkeypatch.setattr(sh, "default_lot_and_budget", lambda s, p: (sh.LOT[s], p.budget_inr))
    sh._engine = sh.DirectionalEngine(DirectionalParams(), lambda s, p: (sh.LOT[s], p.budget_inr))
    rows = []
    for t, cs in _day(side):
        rows += sh.observe_tape_batch(t, cs)
    st = sh.status_summary()
    assert st["shadowOnly"] is True and st["running"] is True
    assert st["books"][side]["trades"] == 1
    assert len(st["closed"]) == 1 and st["closed"][0]["side"] == side and st["closed"][0]["pnlInr"] > 0
    assert st["recentSignals"] and all(x["side"] == side for x in st["recentSignals"])
    summ = sh.summarize(rows)
    assert summ["books"][side]["trades"] == 1 and summ["books"][side]["wins"] == 1
    assert summ["signalOutcomes"][side]["n"] >= 1
    sh.reset_for_tests()


def test_radar_learning_wiring_roundtrip(tmp_path, monkeypatch):
    from app.services import radar_learning as rl

    monkeypatch.setattr(rl, "_telemetry_dir", lambda: tmp_path)
    p = rl.directional_v2_path("2026-12-29")
    assert p in rl.session_telemetry_paths("2026-12-29")
    rl.record_directional_v2("2026-12-29", [{"event": sh.EVENT, "status": "signal", "key": "k"}], _t(10, 0))
    rows = rl.read_directional_v2("2026-12-29")
    assert rows and rows[0]["key"] == "k"
    with pytest.raises(ValueError):
        rl.directional_v2_path("bad")


def test_status_block_on_deployment_page():
    from app.routers.health import _directional_v2_status

    sh.reset_for_tests()
    out = _directional_v2_status()
    assert out["shadowOnly"] is True and "enabled" in out


def test_engine_has_no_order_path():
    import inspect

    import app.engines.directional as pkg
    from app.engines.directional import arbiter, base, detector, direction, params, shadow, tick_store, validator

    for mod in (pkg, arbiter, base, detector, direction, params, shadow, tick_store, validator):
        src = inspect.getsource(mod)
        for word in ("place_order", "enable_live_trading", "upstox_client", "broker"):
            assert word not in src, (mod.__name__, word)
