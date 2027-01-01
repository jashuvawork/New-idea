"""Afternoon sideways pause steps aside per index and side once that index starts to move."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from app.config import Settings
from app.engines import chop_day_guards as cdg
from app.engines import trade_selector as ts
from app.models.schemas import Side

ACTIVE = (True, "sideways_index_afternoon_standdown", {})
BOTH = dict(
    sideways_afternoon_release_call_move_pct=0.05,
    sideways_afternoon_release_put_move_pct=0.05,
    entry_sides_csv="CALL,PUT",
)
SNAPS = {s: SimpleNamespace(symbol=s, dataAvailable=True) for s in ("NIFTY", "SENSEX")}


def _moves(**net):
    def read(symbol, seconds, **_):
        v = net.get(symbol)
        return None if v is None else {"netPct": v, "fromSecondsAgo": seconds, "ageSeconds": 0.3}

    return patch("app.engines.index_tick_helpers.index_net_move_pct", side_effect=read)


@pytest.mark.parametrize(
    "side,net,released",
    [
        (Side.CALL, 0.05, True),
        (Side.CALL, 0.04, False),
        (Side.CALL, -0.20, False),
        (Side.PUT, -0.05, True),
        (Side.PUT, -0.04, False),
        (Side.PUT, 0.20, False),
        (Side.CALL, None, False),  # restart / feed gap: unknown move never releases
        (Side.PUT, None, False),
    ],
)
def test_release_needs_a_move_the_trades_way(side, net, released):
    with _moves(NIFTY=net):
        assert cdg.sideways_standdown_released("NIFTY", side, Settings(**BOTH))[0] is released


def test_defaults_release_calls_and_keep_puts_paused():
    s = Settings()
    with _moves(NIFTY=0.10, SENSEX=0.10):
        assert cdg.sideways_standdown_released("NIFTY", "CALL", s)[0]
    with _moves(NIFTY=-0.50, SENSEX=-0.50):
        assert not cdg.sideways_standdown_released("NIFTY", "PUT", s)[0]
        assert cdg.sideways_standdown_released_legs(SNAPS, s) == []
    assert cdg.sideways_standdown_summary(s)["releaseMovePct"] == {"CALL": 0.05, "PUT": 0.0}


@pytest.mark.parametrize("sign,side,other", [(1, "CALL", "PUT"), (-1, "PUT", "CALL")])
def test_only_the_moving_index_and_side_is_released(sign, side, other):
    s = Settings(**BOTH)
    with _moves(NIFTY=0.08 * sign, SENSEX=0.01 * sign), patch.object(
        cdg, "sideways_afternoon_standdown_active", return_value=ACTIVE,
    ):
        assert cdg.sideways_standdown_released_legs(SNAPS, s) == [f"NIFTY:{side}"]
        assert cdg.sideways_standdown_blocks_leg("NIFTY", side, SNAPS, s) == (False, "")
        for leg in (("NIFTY", other), ("SENSEX", side), ("SENSEX", other)):
            assert cdg.sideways_standdown_blocks_leg(*leg, SNAPS, s) == (
                True, "sideways_index_afternoon_standdown",
            )


def test_released_side_must_be_allowed_to_trade():
    s = Settings(**{**BOTH, "entry_sides_csv": "CALL"})
    with _moves(NIFTY=-0.30, SENSEX=-0.30):
        assert cdg.sideways_standdown_released_legs(SNAPS, s) == []


def test_pause_off_never_blocks_a_leg():
    with _moves(), patch.object(
        cdg, "sideways_afternoon_standdown_active", return_value=(False, "ok", {}),
    ):
        for side in ("CALL", "PUT"):
            assert cdg.sideways_standdown_blocks_leg("NIFTY", side, SNAPS, Settings(**BOTH)) == (False, "")
    assert cdg.sideways_standdown_blocks_leg("NIFTY", "CALL", None, Settings()) == (False, "")


@pytest.mark.parametrize("sign,side,other", [(1, Side.CALL, Side.PUT), (-1, Side.PUT, Side.CALL)])
def test_selector_keeps_only_released_legs(sign, side, other):
    legs = [SimpleNamespace(symbol=i, side=d) for i in ("NIFTY", "SENSEX") for d in (side, other)]
    dropped = []
    with _moves(NIFTY=0.08 * sign, SENSEX=0.0), patch.object(
        cdg, "sideways_afternoon_standdown_active", return_value=ACTIVE,
    ), patch.object(
        ts, "_record_selector_gate_rejection", side_effect=lambda c, r, **_: dropped.append((c.symbol, c.side, r)),
    ):
        kept = ts._exclude_sideways_paused_candidates(legs, SNAPS, Settings(**BOTH))
    assert [(c.symbol, c.side) for c in kept] == [("NIFTY", side)]
    assert {r for *_, r in dropped} == {"sideways_index_afternoon_standdown"} and len(dropped) == 3


@pytest.mark.parametrize("sign,side", [(1, Side.CALL), (-1, Side.PUT)])
def test_order_step_keeps_the_other_index_paused(sign, side):
    """Every auto path (lift-confirm retries too) goes through _open_from_candidate."""
    from app.engines import auto_trader as at

    s = Settings(**BOTH)
    with patch.object(at, "get_settings", return_value=s), patch.object(
        at, "_stash_entry_chart_confidence",
    ), patch(
        "app.engines.capital_allocator.entry_symbol_allowed", return_value=(True, "ok"),
    ), patch(
        "app.engines.session_timing.after_entry_cutoff", return_value=True,
    ), patch.object(
        cdg, "sideways_afternoon_standdown_active", return_value=ACTIVE,
    ), _moves(NIFTY=0.08 * sign, SENSEX=0.0):
        paused, passed = (
            asyncio.run(
                at._open_from_candidate(SimpleNamespace(symbol=sym, side=side), None, snapshots=SNAPS)
            )
            for sym in ("SENSEX", "NIFTY")
        )
    assert paused == (False, "sideways_index_afternoon_standdown")
    assert passed[1].startswith("after_entry_cutoff")  # reached the next check


@pytest.mark.parametrize(
    "ranking,expected",
    [
        (
            {
                "reasons": ["elite_signal"],
                "penalties": [{"code": "negative_velocity", "points": 8}, {"code": "failed_launch", "points": 20}],
            },
            "entry_grade_reject_failed_launch",
        ),
        (
            {"reasons": ["elite_signal"], "penalties": [{"code": "exhausted_post_peak_reentry", "points": 1}]},
            "exhausted_post_peak_reentry",
        ),
        ({"reasons": ["exploding_signal"], "penalties": []}, "exploding_signal"),
        ({}, "selector_rejected"),
    ],
)
def test_grade_reject_logs_the_real_reason(ranking, expected):
    assert ts._grade_reject_reason(ranking) == expected
