"""Open Setup V2 (shadow / replay only): session isolation, symmetric CE/PE classification,
filter-before-rank + fallback, mandatory risk, unified exit precedence, shadow decoupling and
open-policy reconciliation."""

from __future__ import annotations

import re
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest

from app.config import Settings
from app.engines import open_setup_v2 as v2
from app.engines.open_setup_v2 import (
    CALL,
    PUT,
    WAIT,
    IndexTape,
    OpenSetupV2,
    OpenV2Params,
    classify,
    entry_fill,
    exit_fill,
    opening_window,
    round_trip_charges,
    size_position,
)

IST = ZoneInfo("Asia/Kolkata")
REPO = Path(__file__).resolve().parents[2]


def at(hm: str, sec: int = 0, day: str = "2026-12-07") -> datetime:
    return datetime.fromisoformat(f"{day}T{hm}:00+05:30") + timedelta(seconds=sec)


def tape_from(path: list[tuple[str, int, float]], p: OpenV2Params = OpenV2Params()) -> tuple[IndexTape, float, str]:
    """path = [(hm, sec, spot)] starting at 09:15."""
    first = at(path[0][0], path[0][1]).timestamp()
    tape = IndexTape(first, path[0][2])
    t, hm = first, path[0][0]
    for hm, sec, px in path[1:]:
        t = at(hm, sec).timestamp()
        tape.add(t, px, hm, p.orb_end_hm)
    return tape, t, hm


def minutes_path(start_px: float, deltas_pct: list[float], start: str = "09:15", step_s: int = 20):
    """Spot every step_s seconds; deltas_pct are cumulative % from start_px per step."""
    out = []
    base = at(start)
    for i, d in enumerate(deltas_pct):
        dt = base + timedelta(seconds=i * step_s)
        out.append((dt.strftime("%H:%M"), dt.second, start_px * (1 + d / 100)))
    return out


# ---------------------------------------------------------------- windows / fills / charges
def test_opening_windows() -> None:
    assert opening_window("09:15") == "observation"
    assert opening_window("09:22") == "early_setup"
    assert opening_window("09:30") == "primary"
    assert opening_window("09:40") == "continuation"
    assert opening_window("09:50") == "transition"
    assert opening_window("10:00") is None


def test_fills_and_charges_are_costs() -> None:
    p = OpenV2Params()
    assert entry_fill(100.0, "09:30", p) > 100.0 > exit_fill(100.0, "09:30", p)
    # observation window spread is wider
    assert entry_fill(100.0, "09:16", p) > entry_fill(100.0, "09:30", p)
    ch = round_trip_charges("NIFTY", 100.0, 110.0, 65, p)
    assert ch > 2 * p.brokerage_per_order


# ---------------------------------------------------------------- mandatory capital / risk
def test_unaffordable_one_lot_rejected_not_overridden() -> None:
    lots, stop, why = size_position("NIFTY", 321.5, OpenV2Params())  # 321.5 × 65 > 16,200
    assert lots == 0 and why.startswith("unaffordable_one_lot")


@pytest.mark.parametrize("symbol,premium", [("NIFTY", 150.0), ("NIFTY", 60.0), ("SENSEX", 300.0), ("SENSEX", 90.0)])
def test_risk_never_exceeds_budget(symbol: str, premium: float) -> None:
    p = OpenV2Params()
    lots, stop, why = size_position(symbol, premium, p)
    assert lots >= 1
    assert stop * lots * v2.LOT_SIZE[symbol] <= p.risk_budget_inr + 1e-6
    assert stop >= p.stop_floor_points


def test_risk_budget_too_small_rejects_instead_of_widening() -> None:
    p = OpenV2Params(risk_budget_inr=400.0)  # 400/65 = 6.2 pts < 9-pt floor
    lots, _, why = size_position("NIFTY", 100.0, p)
    assert lots == 0 and why.startswith("risk_over_budget")


# ---------------------------------------------------------------- symmetric classifier
@pytest.mark.parametrize("sign,label,side", [(1, "BULL_DRIVE", CALL), (-1, "BEAR_DRIVE", PUT)])
def test_drive_symmetric(sign: int, label: str, side: str) -> None:
    deltas = [sign * 0.012 * i for i in range(35)]  # steady drive to ±0.41 % by 09:26
    tape, t, hm = tape_from(minutes_path(25000.0, deltas))
    cls = classify(tape, t, hm, OpenV2Params(), only="drive")
    assert (cls.label, cls.direction) == (label, side)
    assert cls.invalidation == pytest.approx(25000.0)


@pytest.mark.parametrize("sign,label,side", [(1, "V_REVERSAL", CALL), (-1, "INVERTED_V", PUT)])
def test_reversal_symmetric(sign: int, label: str, side: str) -> None:
    down = [-sign * 0.03 * i for i in range(12)]  # leg of 0.33 %
    up = [down[-1] + sign * 0.03 * i for i in range(1, 12)]  # retrace ≥ 50 % with fresh highs
    tape, t, hm = tape_from(minutes_path(25000.0, down + up))
    cls = classify(tape, t, hm, OpenV2Params(), only="reversal")
    assert (cls.label, cls.direction) == (label, side)
    extreme = tape.lo if side == CALL else tape.hi
    assert cls.invalidation == pytest.approx(extreme)


@pytest.mark.parametrize("sign,label,side", [(1, "FLAT_THEN_VERTICAL_UP", CALL), (-1, "FLAT_THEN_VERTICAL_DOWN", PUT)])
def test_flat_then_vertical_symmetric(sign: int, label: str, side: str) -> None:
    flat = [0.01 * ((-1) ** i) for i in range(24)]  # 8 min flat, range 0.02 %
    vert = [sign * 0.06 * i for i in range(1, 6)]  # +/−0.30 % within 100 s
    tape, t, hm = tape_from(minutes_path(25000.0, flat + vert))
    cls = classify(tape, t, hm, OpenV2Params(), only="ftv_index")
    assert (cls.label, cls.direction) == (label, side)


@pytest.mark.parametrize("sign,label,side", [(1, "ORB_UP", CALL), (-1, "ORB_DOWN", PUT)])
def test_orb_symmetric(sign: int, label: str, side: str) -> None:
    rng = [0.05 * ((-1) ** i) for i in range(15)]  # 09:15–09:20 range ±0.05 %
    brk = [sign * (0.06 + 0.01 * i) for i in range(1, 4)]
    tape, t, hm = tape_from(minutes_path(25000.0, rng + brk))
    cls = classify(tape, t, hm, OpenV2Params(), only="orb")
    assert (cls.label, cls.direction) == (label, side)


def test_whipsaw_waits() -> None:
    chop = [0.0] + [0.08 * ((-1) ** (i // 3)) for i in range(40)]  # repeated crosses of the open
    tape, t, hm = tape_from(minutes_path(25000.0, chop))
    assert classify(tape, t, hm, OpenV2Params()).direction == WAIT
    assert classify(tape, t, hm, OpenV2Params()).label == "WHIPSAW"


def test_observation_window_never_signals() -> None:
    tape, t, hm = tape_from(minutes_path(25000.0, [0.05 * i for i in range(10)]))  # ends 09:18
    assert hm < "09:20"
    assert classify(tape, t, hm, OpenV2Params()).direction == WAIT


# ---------------------------------------------------------------- engine end-to-end helpers
def chain(spot: float, sym: str = "NIFTY", jitter: float = 0.0, bump: dict | None = None, oi: float = 100000.0) -> list[dict]:
    """ATM ± 4 strikes; premium ≈ 120 + delta·(spot − strike)·… ; jitter keeps quotes fresh."""
    step = v2.STRIKE_STEP[sym]
    atm = round(spot / step) * step
    rows = []
    for k in range(-4, 5):
        strike = atm + k * step
        for side in (CALL, PUT):
            intrinsic = (spot - strike) if side == CALL else (strike - spot)
            prem = max(5.0, 150.0 + 0.30 * intrinsic + jitter)
            key = f"{sym}:{side}:{int(strike)}"
            if bump and key in bump:
                prem = bump[key]
            rows.append({"key": key, "symbol": sym, "side": side, "strike": strike, "premium": round(prem, 2),
                         "spot": spot, "oi": oi})
    return rows


def run(engine: OpenSetupV2, path: list[tuple[datetime, float]], bumps: dict | None = None, sym: str = "NIFTY") -> list[dict]:
    ev = []
    for i, (dt, spot) in enumerate(path):
        ev += engine.observe(dt, chain(spot, sym, jitter=0.05 * (i % 2), bump=(bumps or {}).get(dt)))
    return ev


def drive_path(sign: int, until: str = "09:27", start_px: float = 25000.0) -> list[tuple[datetime, float]]:
    out, dt, i = [], at("09:15"), 0
    end = at(until)
    while dt <= end:
        out.append((dt, start_px * (1 + sign * 0.0035 * min(i, 30) / 30)))
        dt += timedelta(seconds=10)
        i += 1
    return out


# ---------------------------------------------------------------- session isolation
def test_new_session_resets_state_and_ignores_preopen() -> None:
    eng = OpenSetupV2(OpenV2Params(strategy="drive925"))
    eng.observe(at("14:59", day="2026-12-04"), chain(26000.0))
    assert eng._index["NIFTY"].open == pytest.approx(26000.0)
    # pre-open print of the next day must not seed the session
    eng.observe(at("09:08", day="2026-12-07"), chain(24000.0))
    assert "NIFTY" not in eng._index
    eng.observe(at("09:15", 2, day="2026-12-07"), chain(25000.0))
    assert eng._index["NIFTY"].open == pytest.approx(25000.0)
    assert not eng._pos and not eng._pending


def test_out_of_order_batch_dropped() -> None:
    eng = OpenSetupV2()
    eng.observe(at("09:16"), chain(25000.0))
    n = len(eng._index["NIFTY"].pts)
    assert eng.observe(at("09:15", 30), chain(25500.0)) == []
    assert len(eng._index["NIFTY"].pts) == n


# ---------------------------------------------------------------- drive end-to-end, CE + PE
@pytest.mark.parametrize("sign,side", [(1, CALL), (-1, PUT)])
def test_drive925_signal_revalidate_enter_symmetric(sign: int, side: str) -> None:
    eng = OpenSetupV2(OpenV2Params(strategy="drive925"))
    ev = run(eng, drive_path(sign))
    sig = [e for e in ev if e["event"] == "SIGNAL"]
    ent = [e for e in ev if e["event"] == "ENTRY"]
    assert sig and sig[0]["side"] == side
    assert ent and ent[0]["side"] == side
    assert ent[0]["entryAt"] > sig[0]["at"]  # entry only after revalidation on a later batch
    assert ent[0]["fallbackRank"] == 0


@pytest.mark.parametrize("sign,side", [(1, CALL), (-1, PUT)])
def test_leader_fails_revalidation_next_candidate_entered(sign: int, side: str) -> None:
    eng = OpenSetupV2(OpenV2Params(strategy="drive925"))
    path = drive_path(sign)
    # find the leader at signal time, then blow its premium out (already expanded) on the next batch
    probe = OpenSetupV2(OpenV2Params(strategy="drive925"))
    sig = [e for e in run(probe, path) if e["event"] == "SIGNAL"][0]
    leader, sig_at = sig["candidates"][0], datetime.fromisoformat(sig["at"])
    nxt = next(dt for dt, _ in path if dt > sig_at)
    ev = run(eng, path, bumps={nxt: {leader: 900.0}})
    ent = [e for e in ev if e["event"] == "ENTRY"]
    assert ent and ent[0]["key"] != leader and ent[0]["fallbackRank"] >= 1


@pytest.mark.parametrize("sign,side", [(1, CALL), (-1, PUT)])
def test_unaffordable_filtered_before_ranking(sign: int, side: str) -> None:
    eng = OpenSetupV2(OpenV2Params(strategy="drive925", capital_inr=8000.0))  # 7,200 per trade → ~110 max
    ev = run(eng, drive_path(sign))
    sig = [e for e in ev if e["event"] == "SIGNAL"][0]
    assert any(r["reason"].startswith("unaffordable_one_lot") for r in sig["rejected"])
    for e in ev:
        if e["event"] == "ENTRY":
            assert e["entryFill"] * e["qty"] <= 8000.0 * 0.9


# ---------------------------------------------------------------- unified exit authority
def _pos(side: str, entry: float = 100.0, stop: float = 18.0, inv: float | None = 25000.0, kind: str = "index") -> dict:
    return {"key": "K", "side": side, "entryLtp": entry, "entryTs": 0.0, "stopPoints": stop, "peak": entry,
            "trough": entry, "invalidation": inv, "invalidationKind": kind}


@pytest.mark.parametrize("side,bad_spot", [(CALL, 24900.0), (PUT, 25100.0)])
def test_stop_has_precedence_over_structure(side: str, bad_spot: float) -> None:
    eng = OpenSetupV2()
    pos = _pos(side)
    assert eng.exit_reason(pos, 80.0, bad_spot, 60.0, "09:40") == "planned_stop"
    assert eng.exit_reason(pos, 95.0, bad_spot, 60.0, "09:40") == "structural_invalidation"


@pytest.mark.parametrize("side,ok_spot", [(CALL, 25100.0), (PUT, 24900.0)])
def test_profit_protection_then_time(side: str, ok_spot: float) -> None:
    eng = OpenSetupV2()
    pos = _pos(side)
    pos["peak"] = 140.0  # +40 %: keep between 0.5 and 0.7 of the gain
    assert eng.exit_reason(pos, 124.0, ok_spot, 60.0, "09:40") == "profit_protect"  # floor 124.4
    assert eng.exit_reason(pos, 135.0, ok_spot, 60.0, "09:40") is None
    assert eng.exit_reason(pos, 135.0, ok_spot, 99999.0, "10:30") == "time_limit"


def test_premium_structure_invalidation_for_ftv() -> None:
    eng = OpenSetupV2()
    pos = _pos(CALL, inv=95.0, kind="premium")
    assert eng.exit_reason(pos, 94.0, None, 60.0, "09:40") == "structural_invalidation"


def test_tick_peak_and_feed_gap_independent_of_candidates() -> None:
    eng = OpenSetupV2(OpenV2Params(strategy="drive925"))
    run(eng, drive_path(1))
    assert eng._pos, "expected an open shadow position"
    sym, pos = next(iter(eng._pos.items()))
    eng.on_tick(pos["key"], pos["entryLtp"] * 1.1, pos["lastSeenTs"] + 1)
    assert pos["peak"] == pytest.approx(pos["entryLtp"] * 1.1)
    # the contract disappears from the tape: no exit, but a feed-gap event
    t0 = datetime.fromtimestamp(pos["lastSeenTs"], IST)
    rows = [c for c in chain(25090.0) if c["key"] != pos["key"]]
    ev = eng.observe(t0 + timedelta(seconds=70), rows)
    assert any(e["event"] == "PRICE_FEED_GAP" for e in ev)
    assert sym in eng._pos


# ---------------------------------------------------------------- shadow decoupling / no orders
def test_shadow_runs_with_open_book_off_and_never_orders() -> None:
    s = Settings(open_setup_book_enabled=False, open_setup_v2_shadow_enabled=True)
    v2._live = None
    with patch("app.config.get_settings", return_value=s):
        v2.observe_tape_batch(at("09:15", 1), chain(25000.0))
    assert v2._live is not None
    st = v2.shadow_status(s)
    assert st["ordersEnabled"] is False and st["requiresOpenBook"] is False
    src = Path(v2.__file__).read_text()
    for forbidden in ("place_order", "upstox", "enable_live_trading", "auto_trader"):
        assert forbidden not in src
    v2._live = None


def test_shadow_off_flag_is_inert() -> None:
    v2._live = None
    with patch("app.config.get_settings", return_value=Settings(open_setup_v2_shadow_enabled=False)):
        assert v2.observe_tape_batch(at("09:30"), chain(25000.0)) == []
    assert v2._live is None


def test_live_open_book_still_disabled() -> None:
    from app.engines.open_setup_policy import OPEN_SETUP_POLICY_ID, is_open_setup_book_enabled

    assert OPEN_SETUP_POLICY_ID == "2026-11-open-off"
    assert is_open_setup_book_enabled(Settings()) is False


# ---------------------------------------------------------------- policy reconciliation
def _template() -> dict[str, str]:
    out = {}
    for line in (REPO / "deploy" / "env.production.template").read_text().splitlines():
        m = re.match(r"^([A-Z0-9_]+)=(.*)$", line.strip())
        if m:
            out[m.group(1)] = m.group(2).strip()
    return out


def test_env_template_matches_frozen_open_policy() -> None:
    from app.engines.open_setup_policy import OPEN_SETUP_FROZEN_DEFAULTS

    tpl = _template()
    drift = []
    for key, expected in OPEN_SETUP_FROZEN_DEFAULTS.items():
        raw = tpl.get(key.upper())
        if raw is None:
            continue
        if isinstance(expected, bool):
            ok = raw.lower() == str(expected).lower()
        elif isinstance(expected, (int, float)):
            ok = abs(float(raw) - float(expected)) < 1e-9
        else:
            ok = raw == str(expected)
        if not ok:
            drift.append(f"{key.upper()}={raw} expected {expected}")
    assert drift == []


def test_reconciled_keys_are_synced_on_deploy() -> None:
    script = (REPO / "deploy" / "ec2-update.sh").read_text()
    for key in ("OPEN_INDEX_LANE_ENABLED", "OPEN_SESSION_EXPIRY_LANE_ENABLED",
                "OPEN_SIDE_CONFIRMATION_ENABLED", "POST_OPEN_SETUP_PREMIUM_FADE_FILL_ENABLED"):
        assert re.search(rf"^\s+{key}$", script, re.M), key


def test_default_settings_align_with_frozen_policy() -> None:
    from app.engines.open_setup_policy import verify_open_setup_policy

    ok, drift = verify_open_setup_policy(Settings())
    assert ok, drift
