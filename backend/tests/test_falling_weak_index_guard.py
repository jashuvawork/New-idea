"""Falling premium + weak index guard (Nov 25–26 SENSEX losers) — CE + PE paired."""

from __future__ import annotations

from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest

from app.config import Settings
from app.engines import lift_confirm_entry as lce
from app.models.schemas import Side


@dataclass
class _Cand:
    symbol: str
    side: Side
    strike: float
    premium: float
    mode: str = "explosion"
    snap: Any = None


def _s(enabled=True, need=0.5, symbols="NIFTY,SENSEX"):
    return SimpleNamespace(
        lift_confirm_entry_enabled=True,
        lift_confirm_entry_min_lift_pct=12.0,
        lift_confirm_entry_max_wait_seconds=1800.0,
        lift_confirm_entry_retry_min_interval_seconds=20.0,
        lift_confirm_entry_falling_off_high_pct=10.0,
        lift_confirm_entry_falling_lookback_seconds=300.0,
        lift_confirm_entry_min_history_seconds=120.0,
        falling_weak_index_block_enabled=enabled,
        falling_weak_index_symbols_csv=symbols,
        falling_weak_index_min_off_high_pct=10.0,
        falling_weak_index_min_index_day_move_pct=need,
    )


@pytest.fixture(autouse=True)
def _clean():
    lce.reset_lift_confirm()
    lce._roll_day()  # first call of the day clears history; do it before seeding tape
    yield
    lce.reset_lift_confirm()


def _history(key: str, high: float, now: float = 300.0) -> None:
    # 5 minutes of tape: high at the start, sliding to the entry premium.
    for i, t in enumerate(range(0, int(now), 30)):
        lce.record_premium(key, high - i * 3.0, float(t))


def _index(open_: float, last: float):
    return patch(
        "app.engines.index_tick_helpers.resolve_index_session",
        return_value={"open": open_, "hi": max(open_, last), "lo": min(open_, last), "last": last},
    )


# (symbol, side, strike, index open, index last when the index is WEAK for that side)
WEAK = [
    ("SENSEX", Side.CALL, 84400.0, 84000.0, 84100.0),   # +0.12 % for CALL (Nov 26 84400 CE)
    ("SENSEX", Side.PUT, 83600.0, 83800.0, 83950.0),    # index UP → −0.18 % for PUT (Nov 25 83600 PE)
]
STRONG = [
    ("SENSEX", Side.CALL, 79000.0, 78400.0, 79040.0),   # +0.82 % (Nov 05 SENSEX CE winner)
    ("NIFTY", Side.PUT, 25400.0, 25900.0, 25385.0),     # −2.0 % index → +2.0 % for PUT (Nov 23 winner)
]


@pytest.mark.parametrize("sym,side,strike,op,last", WEAK)
def test_falling_premium_weak_index_is_blocked(sym, side, strike, op, last):
    key = f"{sym}:{side.value}:{strike:g}"
    _history(key, high=270.0)
    with _index(op, last):
        blocked, reason, meta = lce.lift_confirm_blocked(
            _Cand(sym, side, strike, 232.0, snap=object()), settings=_s(), now=300.0,
        )
    assert blocked and reason == "falling_premium_weak_index"
    assert meta["indexDayMoveWithSidePct"] < 0.5
    assert key not in {p["key"] for p in lce.lift_confirm_summary()}  # not armed


@pytest.mark.parametrize("sym,side,strike,op,last", STRONG)
def test_falling_premium_strong_index_keeps_lift_confirm(sym, side, strike, op, last):
    key = f"{sym}:{side.value}:{strike:g}"
    _history(key, high=270.0)
    with _index(op, last):
        blocked, reason, _ = lce.lift_confirm_blocked(
            _Cand(sym, side, strike, 232.0, snap=object()), settings=_s(), now=300.0,
        )
    assert blocked and reason == "lift_confirm_armed"


@pytest.mark.parametrize("sym,side,strike,op,last", WEAK)
def test_not_falling_is_never_blocked_by_guard(sym, side, strike, op, last):
    key = f"{sym}:{side.value}:{strike:g}"
    _history(key, high=240.0)  # entry 232 is only ~3 % off the high
    with _index(op, last):
        blocked, reason, _ = lce.lift_confirm_blocked(
            _Cand(sym, side, strike, 238.0, snap=object()), settings=_s(), now=300.0,
        )
    assert not blocked and reason == "lift_confirm_not_falling"


@pytest.mark.parametrize("sym,side,strike,op,last", WEAK)
def test_guard_off_falls_back_to_lift_wait(sym, side, strike, op, last):
    key = f"{sym}:{side.value}:{strike:g}"
    _history(key, high=270.0)
    with _index(op, last):
        blocked, reason, _ = lce.lift_confirm_blocked(
            _Cand(sym, side, strike, 232.0, snap=object()), settings=_s(enabled=False), now=300.0,
        )
    assert blocked and reason == "lift_confirm_armed"


@pytest.mark.parametrize("side", [Side.CALL, Side.PUT])
def test_no_index_data_fails_open(side):
    key = f"SENSEX:{side.value}:84000"
    _history(key, high=270.0)
    blocked, reason, meta = lce.lift_confirm_blocked(
        _Cand("SENSEX", side, 84000.0, 232.0, snap=None), settings=_s(), now=300.0,
    )
    assert reason == "lift_confirm_armed"


def test_symbol_filter():
    key = "NIFTY:CALL:25800"
    _history(key, high=270.0)
    with _index(25800.0, 25810.0):
        blocked, reason, _ = lce.lift_confirm_blocked(
            _Cand("NIFTY", Side.CALL, 25800.0, 232.0, snap=object()), settings=_s(symbols="SENSEX"), now=300.0,
        )
    assert reason == "lift_confirm_armed"


def test_defaults_on_for_both_indices():
    s = Settings()
    assert s.falling_weak_index_block_enabled is True
    assert s.falling_weak_index_symbols_csv == "NIFTY,SENSEX"
    assert s.falling_weak_index_min_off_high_pct == 10.0
    assert s.falling_weak_index_min_index_day_move_pct == 0.5
