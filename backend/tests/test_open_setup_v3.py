"""Open Setup V3 (research/replay only): lanes are causal and CE/PE symmetric, WAIT is a valid
decision, capital is shared across simultaneous positions, exits fill on the next batch, and
the original 09:25 opening-drive shadow (B) is untouched."""

from __future__ import annotations

import hashlib
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from app.engines.open_setup_v2 import CALL, PUT, STRIKE_STEP
from app.engines.open_setup_v3 import LANES, OpenSetupV3, OpenV3Params

V3 = OpenV3Params()


def at(hm: str, sec: int = 0, day: str = "2026-12-07") -> datetime:
    return datetime.fromisoformat(f"{day}T{hm}:00+05:30") + timedelta(seconds=sec)


def chain(spot: float, sym: str = "NIFTY", jitter: float = 0.0, bump: dict | None = None) -> list[dict]:
    step = STRIKE_STEP[sym]
    atm = round(spot / step) * step
    rows = []
    for k in range(-4, 5):
        strike = atm + k * step
        for side in (CALL, PUT):
            intrinsic = (spot - strike) if side == CALL else (strike - spot)
            prem = max(5.0, 150.0 + 0.30 * (25000.0 / spot) * intrinsic + jitter)  # same % sensitivity for both indices
            key = f"{sym}:{side}:{int(strike)}"
            if bump and key in bump:
                prem = bump[key]
            rows.append({"key": key, "symbol": sym, "side": side, "strike": strike, "premium": round(prem, 2), "spot": spot, "oi": 1e5})
    return rows


def drive(sign: int, until: str = "09:40", pct: float = 0.35, start_px: float = 25000.0):
    out, dt, i = [], at("09:15"), 0
    while dt <= at(until):
        out.append((dt, start_px * (1 + sign * pct / 100 * min(i, 30) / 30)))
        dt += timedelta(seconds=10)
        i += 1
    return out


def run(eng, path, sym="NIFTY", extra=None):
    ev = []
    for i, (dt, spot) in enumerate(path):
        rows = chain(spot, sym, jitter=0.05 * (i % 2))
        if extra:
            rows += extra(dt, i)
        ev += eng.observe(dt, rows)
    return ev


def test_lanes_known_and_validated() -> None:
    assert set(V3.lanes) <= set(LANES)
    with pytest.raises(ValueError):
        OpenSetupV3(replace(V3, lanes=("nope",)))


@pytest.mark.parametrize("sign,side", [(1, CALL), (-1, PUT)])
def test_drive_lane_symmetric_and_entry_after_revalidation(sign: int, side: str) -> None:
    eng = OpenSetupV3(replace(V3, lanes=("drive",)))
    ev = run(eng, drive(sign))
    sig = [e for e in ev if e["event"] == "SIGNAL"]
    ent = [e for e in ev if e["event"] == "ENTRY"]
    assert sig and sig[0]["side"] == side and sig[0]["lane"] == "drive"
    assert ent and ent[0]["side"] == side and ent[0]["entryAt"] > sig[0]["at"]


@pytest.mark.parametrize("sym", ["NIFTY", "SENSEX"])
@pytest.mark.parametrize("sign,side", [(1, CALL), (-1, PUT)])
def test_each_index_independent(sym: str, sign: int, side: str) -> None:
    eng = OpenSetupV3(replace(V3, lanes=("drive",)))
    ev = run(eng, drive(sign, start_px=25000.0 if sym == "NIFTY" else 82000.0), sym=sym)
    ent = [e for e in ev if e["event"] == "ENTRY"]
    assert ent and {e["symbol"] for e in ent} == {sym} and ent[0]["side"] == side


def test_non_early_lanes_never_act_before_0920() -> None:
    eng = OpenSetupV3(replace(V3, lanes=("drive", "first_lift", "fresh_base", "pullback", "failed_breakout", "reversal")))
    ev = run(eng, drive(1, until="09:19", pct=0.6))
    assert not [e for e in ev if e["event"] in ("SIGNAL", "ENTRY")]


@pytest.mark.parametrize("sign,side", [(1, CALL), (-1, PUT)])
def test_early_lane_only_in_observation_window(sign: int, side: str) -> None:
    eng = OpenSetupV3(replace(V3, lanes=("early",)))
    ev = run(eng, drive(sign, until="09:30", pct=0.30))
    sig = [e for e in ev if e["event"] == "SIGNAL"]
    assert sig and all("09:16" <= e["at"][11:16] < "09:20" for e in sig)
    assert sig[0]["side"] == side


def test_conflicting_lanes_wait() -> None:
    eng = OpenSetupV3(replace(V3, lanes=("drive",), conflict_window_seconds=600))
    path = drive(1, until="09:26")
    ev = eng.observe(path[0][0], chain(path[0][1]))  # day initialised
    eng._seen_side[("NIFTY", PUT)] = at("09:24").timestamp()  # fresh opposite evidence
    ev += run(eng, path[1:])
    assert any(e["event"] == "DECISION" and e["reason"] == "wait_side_conflict" for e in ev)
    assert not [e for e in ev if e["event"] == "ENTRY"]


def test_shared_capital_across_indices() -> None:
    p = replace(V3, lanes=("drive",))
    eng = OpenSetupV3(p)
    up_n = drive(1)
    up_s = drive(1, start_px=82000.0)
    ev = []
    for i, ((dt, sn), (_, ss)) in enumerate(zip(up_n, up_s)):
        ev += eng.observe(dt, chain(sn, "NIFTY", 0.05 * (i % 2)) + chain(ss, "SENSEX", 0.05 * (i % 2)))
        exposure = sum(pos["entryFill"] * pos["qty"] for pos in eng._pos.values())
        assert exposure <= p.capital_inr * p.per_trade_frac + 1e-6
    assert [e for e in ev if e["event"] == "ENTRY"]


def test_unaffordable_never_ranked() -> None:
    eng = OpenSetupV3(replace(V3, lanes=("drive",), capital_inr=8000.0))
    ev = run(eng, drive(1))
    for e in ev:
        if e["event"] == "SIGNAL":
            assert not e["candidates"]
    assert not [e for e in ev if e["event"] == "ENTRY"]


@pytest.mark.parametrize("side", [CALL, PUT])
def test_stop_precedence_and_next_batch_fill(side: str) -> None:
    eng = OpenSetupV3()
    pos = {"key": "K", "side": side, "entryLtp": 100.0, "stopPoints": 18.0, "peak": 100.0, "trough": 100.0,
           "entryTs": 0.0, "invalidation": 25000.0, "invalidationKind": "index"}
    bad = 24900.0 if side == CALL else 25100.0
    assert eng.exit_reason(pos, 80.0, bad, 60.0, "09:40") == "planned_stop"
    assert eng.exit_reason(pos, 95.0, bad, 60.0, "09:40") == "structural_invalidation"


def test_exit_fills_on_next_batch() -> None:
    eng = OpenSetupV3(replace(V3, lanes=("drive",)))
    path = drive(1, until="09:30")
    run(eng, path)
    assert eng._pos
    sym, pos = next(iter(eng._pos.items()))
    t = path[-1][0]
    crash = {pos["key"]: pos["entryLtp"] * 0.5}
    ev1 = eng.observe(t + timedelta(seconds=10), chain(path[-1][1], bump=crash))
    assert not [e for e in ev1 if e["event"] == "EXIT"] and eng._exit_pending.get(sym) == "planned_stop"
    ev2 = eng.observe(t + timedelta(seconds=20), chain(path[-1][1], bump={pos["key"]: pos["entryLtp"] * 0.45}))
    ex = [e for e in ev2 if e["event"] == "EXIT"]
    assert ex and ex[0]["reason"] == "planned_stop" and ex[0]["exitFill"] < pos["entryLtp"] * 0.45


def test_daily_loss_stop_blocks_new_entries() -> None:
    eng = OpenSetupV3(replace(V3, lanes=("drive",)))
    eng._day = "2026-12-07"
    eng._realized = -7000.0
    path = drive(1)
    ev = []
    for i, (dt, s) in enumerate(path):
        ev += eng.observe(dt, chain(s, jitter=0.05 * (i % 2)))
        if i == 0:
            eng._realized = -7000.0
    assert not [e for e in ev if e["event"] == "ENTRY"]
    assert any(e.get("reason") == "daily_loss_stop" for e in ev)


def test_new_day_resets_state() -> None:
    eng = OpenSetupV3()
    eng.observe(at("14:00", day="2026-12-04"), chain(26000.0))
    eng.observe(at("09:15", 3, day="2026-12-07"), chain(25000.0))
    assert eng._index["NIFTY"].open == pytest.approx(25000.0)
    assert eng._realized == 0.0 and not eng._pos


def test_original_opening_drive_shadow_untouched() -> None:
    """B is the benchmark — its module must not change (hash pinned at V3 creation)."""
    src = Path(__file__).resolve().parents[1] / "app" / "engines" / "opening_drive_shadow.py"
    assert hashlib.sha256(src.read_bytes()).hexdigest() == OPENING_DRIVE_SHA256


def test_v3_module_never_orders() -> None:
    import app.engines.open_setup_v3 as m

    src = Path(m.__file__).read_text()
    for bad in ("place_order", "upstox", "enable_live_trading", "auto_trader", "get_settings"):
        assert bad not in src


OPENING_DRIVE_SHA256 = "271d55db73b77f3158b97a0eb9acdebf42f79263d4b2a9ec46ddca04625b3cd4"
