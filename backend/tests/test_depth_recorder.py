"""Depth recorder (research only): watch-list from the tape, compact quote rows, telemetry
file + daily ZIP bundling. CALL and PUT paired; never touches orders or trader state."""

from __future__ import annotations

import asyncio
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

import app.services.depth_recorder as dr

IST = ZoneInfo("Asia/Kolkata")


def _contracts(sym="NIFTY", atm=25700, step=50):
    out = []
    for k in range(-4, 5):
        strike = atm + k * step
        for side in ("CALL", "PUT"):
            out.append({"key": f"{sym}:{side}:{strike}", "symbol": sym, "side": side, "strike": float(strike),
                        "atmStrike": float(atm), "instrumentKey": f"NSE_FO|{side[0]}{strike}"})
    return out


def _quote(bid=100.0, ask=101.0):
    return {"last_price": 100.5, "volume": 12345, "oi": 6789, "average_price": 99.0,
            "total_buy_quantity": 3000, "total_sell_quantity": 1000,
            "depth": {"buy": [{"price": bid, "quantity": 650, "orders": 3}, {"price": bid - 0.5, "quantity": 350}],
                      "sell": [{"price": ask, "quantity": 130, "orders": 1}, {"price": 0, "quantity": 0}]}}


@pytest.fixture(autouse=True)
def _reset():
    dr._watch.clear()
    yield
    dr._watch.clear()


@pytest.mark.parametrize("side", ["CALL", "PUT"])
def test_watch_list_is_atm_plus_minus_two_both_sides(side: str) -> None:
    dr.note_contracts(_contracts(), strikes_each_side=2)
    keys = dr.watched_keys()
    strikes = sorted(float(k.split(":")[2]) for k in keys.values() if k.split(":")[1] == side)
    assert strikes == [25600, 25650, 25700, 25750, 25800]
    assert len(keys) == 10


def test_watch_list_per_symbol_step() -> None:
    dr.note_contracts(_contracts() + _contracts("SENSEX", 84000, 100), strikes_each_side=1)
    sensex = sorted(float(k.split(":")[2]) for k in dr.watched_keys().values() if k.startswith("SENSEX:CALL"))
    assert sensex == [83900, 84000, 84100]


@pytest.mark.parametrize("side", ["CALL", "PUT"])
def test_compact_quote_fields(side: str) -> None:
    row = dr.compact_quote(f"NIFTY:{side}:25700", _quote())
    assert row["side"] == side and row["bid"] == 100.0 and row["ask"] == 101.0
    assert row["bidQty5"] == 1000 and row["askQty5"] == 130  # empty sell level ignored
    assert row["bookImbalance"] == 0.5
    assert row["depthImbalance5"] == round((1000 - 130) / 1130, 4)
    assert 0.99 < row["spreadPct"] < 1.0
    assert row["volume"] == 12345 and row["oi"] == 6789


def test_compact_quote_empty_book() -> None:
    row = dr.compact_quote("NIFTY:CALL:25700", {"last_price": 5})
    assert row["bid"] == 0 and row["spreadPct"] is None and row["bookImbalance"] is None


def test_sample_once_writes_telemetry(tmp_path, monkeypatch) -> None:
    import app.services.radar_learning as rl

    monkeypatch.setattr(rl, "_telemetry_dir", lambda: tmp_path)
    dr.note_contracts(_contracts(), strikes_each_side=1)

    class _Client:
        async def get_full_quotes(self, keys):
            return {k: _quote() for k in keys}

    now = datetime(2026, 12, 8, 11, 0, tzinfo=IST)
    n = asyncio.run(dr.sample_once(_Client(), None, now=now))
    assert n == 6
    lines = (tmp_path / "2026-12-08.depth_tape.jsonl").read_text().splitlines()
    rows = dr.read_depth_rows(lines)
    assert rows[0]["ts"].startswith("2026-12-08T11:00") and len(rows[0]["contracts"]) == 6


def test_sample_once_noop_without_watch_list() -> None:
    class _Boom:
        async def get_full_quotes(self, keys):  # pragma: no cover - must not be called
            raise AssertionError("no REST call without a watch-list")

    assert asyncio.run(dr.sample_once(_Boom(), None)) == 0


def test_depth_tape_is_session_telemetry() -> None:
    from app.services.radar_learning import depth_tape_path, session_telemetry_paths

    assert depth_tape_path("2026-12-08") in session_telemetry_paths("2026-12-08")


def test_settings_defaults() -> None:
    from app.config import Settings

    s = Settings()
    assert s.depth_recorder_enabled is True
    assert s.depth_recorder_interval_seconds >= 10
    assert s.depth_recorder_strikes_each_side == 2
