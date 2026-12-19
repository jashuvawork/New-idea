"""Footprint recorder (research only): minute bars from WS ticks, CALL and PUT alike."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from app.services import footprint_recorder as fp

IST = timezone(timedelta(hours=5, minutes=30))


def _ms(hh: int, mm: int, ss: int = 0) -> int:
    return int(datetime(2026, 12, 21, hh, mm, ss, tzinfo=IST).timestamp() * 1000)


def _contracts(symbol: str = "NIFTY", atm: float = 25800.0, step: float = 50.0) -> list[dict]:
    rows = []
    for i in range(-6, 7):
        strike = atm + i * step
        for side, base in (("CALL", 50000), ("PUT", 60000)):
            rows.append(
                {
                    "key": f"{symbol}:{side}:{int(strike)}",
                    "symbol": symbol,
                    "side": side,
                    "strike": strike,
                    "atmStrike": atm,
                    "instrumentKey": f"NSE_FO|{base + i + 10}",
                }
            )
    return rows


@pytest.fixture(autouse=True)
def _clean():
    fp.reset_for_tests()
    yield
    fp.reset_for_tests()


SIDES = [("CALL", "NSE_FO|50010"), ("PUT", "NSE_FO|60010")]


def test_watch_list_is_atm_plus_minus_n_both_sides():
    fp.note_contracts(_contracts(), strikes_each_side=3)
    labels = fp.watched_contracts()
    assert len(labels) == 14  # 7 strikes × CALL + PUT
    assert labels["NSE_FO|50010"] == "NIFTY:CALL:25800"
    assert labels["NSE_FO|60010"] == "NIFTY:PUT:25800"
    assert "NSE_FO|50014" not in labels  # 4 strikes away


@pytest.mark.parametrize("side,ikey", SIDES)
def test_tick_rule_splits_buy_and_sell(side, ikey):
    fp.note_contracts(_contracts(), strikes_each_side=3)
    ticks = [(100.0, 75, 5), (100.5, 150, 10), (100.5, 75, 15), (100.0, 300, 20), (101.0, 75, 30)]
    for price, qty, sec in ticks:
        fp.record_footprint_tick(ikey, price, qty, ltt_ms=_ms(10, 0, sec))
    rows = fp.take_finished_bars(now=datetime(2026, 12, 21, 10, 1, 5, tzinfo=IST))
    assert len(rows) == 1
    row = rows[0]
    assert row["key"] == f"NIFTY:{side}:25800"
    assert row["ts"] == "2026-12-21T10:00:00+05:30"
    assert (row["o"], row["h"], row["l"], row["c"]) == (100.0, 101.0, 100.0, 101.0)
    # first tick has no prior price → neutral; uptick + same price keep buy; downtick sell
    assert row["neutral"] == 75
    assert row["buy"] == 150 + 75 + 75
    assert row["sell"] == 300
    assert row["delta"] == 0
    assert row["trades"] == 5
    levels = {p: (b, s) for p, b, s in row["levels"]}
    assert levels[100.5] == (225, 0)
    assert levels[100.0] == (0, 300)
    assert row["poc"] == 100.0


@pytest.mark.parametrize("side,ikey", SIDES)
def test_cumulative_delta_carries_across_minutes(side, ikey):
    fp.note_contracts(_contracts(), strikes_each_side=3)
    fp.record_footprint_tick(ikey, 100.0, 75, ltt_ms=_ms(10, 0, 1))
    fp.record_footprint_tick(ikey, 101.0, 150, ltt_ms=_ms(10, 0, 30))  # buy 150
    fp.record_footprint_tick(ikey, 100.0, 75, ltt_ms=_ms(10, 1, 2))  # sell 75, closes 10:00
    fp.record_footprint_tick(ikey, 99.0, 75, ltt_ms=_ms(10, 1, 40))  # sell 75
    rows = fp.take_finished_bars(now=datetime(2026, 12, 21, 10, 2, 1, tzinfo=IST))
    assert [r["ts"][11:16] for r in rows] == ["10:00", "10:01"]
    assert rows[0]["delta"] == 150 and rows[0]["cumDelta"] == 150
    assert rows[1]["delta"] == -150 and rows[1]["cumDelta"] == 0


@pytest.mark.parametrize("side,ikey", SIDES)
def test_open_minute_not_written_until_it_ends(side, ikey):
    fp.note_contracts(_contracts(), strikes_each_side=3)
    fp.record_footprint_tick(ikey, 100.0, 75, ltt_ms=_ms(10, 0, 1))
    assert fp.take_finished_bars(now=datetime(2026, 12, 21, 10, 0, 40, tzinfo=IST)) == []
    assert len(fp.take_finished_bars(now=datetime(2026, 12, 21, 10, 1, 0, tzinfo=IST))) == 1


@pytest.mark.parametrize("side,ikey", SIDES)
def test_replayed_trade_on_resubscribe_is_not_double_counted(side, ikey):
    fp.note_contracts(_contracts(), strikes_each_side=3)
    fp.record_footprint_tick(ikey, 100.0, 75, ltt_ms=_ms(10, 0, 1))
    fp.record_footprint_tick(ikey, 101.0, 150, ltt_ms=_ms(10, 0, 2))
    fp.record_footprint_tick(ikey, 101.0, 150, ltt_ms=_ms(10, 0, 2))  # same trade resent
    row = fp.take_finished_bars(now=datetime(2026, 12, 21, 10, 1, 0, tzinfo=IST))[0]
    assert row["buy"] == 150 and row["trades"] == 2


@pytest.mark.parametrize("side,ikey", SIDES)
def test_cumulative_volume_feed_uses_differences(side, ikey):
    fp.note_contracts(_contracts(), strikes_each_side=3)
    fp.record_footprint_tick(ikey, 100.0, 10_000, ltt_ms=_ms(10, 0, 1), cumulative=True)
    fp.record_footprint_tick(ikey, 101.0, 10_150, ltt_ms=_ms(10, 0, 2), cumulative=True)
    fp.record_footprint_tick(ikey, 100.5, 10_225, ltt_ms=_ms(10, 0, 3), cumulative=True)
    row = fp.take_finished_bars(now=datetime(2026, 12, 21, 10, 1, 0, tzinfo=IST))[0]
    assert row["buy"] == 150 and row["sell"] == 75


def test_unwatched_and_bad_ticks_are_ignored():
    fp.note_contracts(_contracts(), strikes_each_side=3)
    fp.record_footprint_tick("NSE_FO|99999", 100.0, 75, ltt_ms=_ms(10, 0, 1))
    fp.record_footprint_tick("NSE_FO|50010", 0.0, 75, ltt_ms=_ms(10, 0, 1))
    fp.record_footprint_tick("", 100.0, 75, ltt_ms=_ms(10, 0, 1))
    assert fp.take_finished_bars(now=datetime(2026, 12, 21, 11, 0, tzinfo=IST)) == []


@pytest.mark.parametrize("side,ikey", SIDES)
def test_price_step_buckets_levels(side, ikey):
    fp.note_contracts(_contracts(), strikes_each_side=3)
    fp.record_footprint_tick(ikey, 100.0, 75, ltt_ms=_ms(10, 0, 1), price_step=1.0)
    fp.record_footprint_tick(ikey, 100.35, 75, ltt_ms=_ms(10, 0, 2), price_step=1.0)
    fp.record_footprint_tick(ikey, 100.45, 75, ltt_ms=_ms(10, 0, 3), price_step=1.0)
    row = fp.take_finished_bars(now=datetime(2026, 12, 21, 10, 1, 0, tzinfo=IST))[0]
    assert [lv[0] for lv in row["levels"]] == [100.0]


def test_write_rows_appends_per_day_and_rides_in_session_paths(tmp_path, monkeypatch):
    from app.services import radar_learning

    monkeypatch.setattr(radar_learning, "_telemetry_dir", lambda: tmp_path)
    fp.note_contracts(_contracts(), strikes_each_side=3)
    for _side, ikey in SIDES:
        fp.record_footprint_tick(ikey, 100.0, 75, ltt_ms=_ms(10, 0, 1))
        fp.record_footprint_tick(ikey, 101.0, 75, ltt_ms=_ms(10, 0, 9))
    rows = fp.take_finished_bars(now=datetime(2026, 12, 21, 10, 1, 0, tzinfo=IST))
    assert fp.write_rows(rows) == 2
    path = radar_learning.footprint_path("2026-12-21")
    assert path in radar_learning.session_telemetry_paths("2026-12-21")
    got = fp.read_footprint_rows(path.read_text().splitlines())
    assert {r["key"] for r in got} == {"NIFTY:CALL:25800", "NIFTY:PUT:25800"}


def test_tick_store_feeds_recorder_only_when_enabled(monkeypatch):
    from app.services import tick_store

    fp.note_contracts(_contracts(), strikes_each_side=3)
    settings = SimpleNamespace(
        upstox_ws_mode="ltpc", footprint_recorder_enabled=False, footprint_price_step=0.5, footprint_max_levels=120
    )
    monkeypatch.setattr("app.config.get_settings", lambda: settings)
    tick_store.record_tick("NSE_FO|50010", 100.0, ltt_ms=_ms(10, 0, 1), volume=75)
    assert fp._states == {}
    settings.footprint_recorder_enabled = True
    tick_store.record_tick("NSE_FO|50010", 100.0, ltt_ms=_ms(10, 0, 1), volume=75)
    tick_store.record_tick("NSE_FO|60010", 80.0, ltt_ms=_ms(10, 0, 1), volume=75)
    assert set(fp._states) == {"NSE_FO|50010", "NSE_FO|60010"}


def test_recorder_settings_defaults_are_research_safe():
    from app.config import Settings

    s = Settings()
    assert s.footprint_recorder_enabled is True
    assert s.footprint_strikes_each_side == 3
    assert s.footprint_flush_seconds >= 5
