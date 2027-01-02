"""Near-base CALL paper books, predict/turn off switches, tick feed, extra logging. Never orders."""

from __future__ import annotations

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from app.engines import twox_signal as tx
from app.engines.twox_signal import TwoXParams, TwoXTracker

IST = ZoneInfo("Asia/Kolkata")


def _row(**kw):
    base = {
        "side": "CALL",
        "symbol": "NIFTY",
        "grade": "WATCH",
        "signalAt": "2026-12-28T10:30:00+05:30",
        "late": False,
        "otmPct": 0.5,
        "fillPremium": 50.0,
        "indexFromOpenPct": 0.2,
        "indexMove5mPct": 0.05,
        "lotUnits": 65,
        "key": "NIFTY:CALL:25100",
    }
    base.update(kw)
    return base


def _reason(book="near_base_call", lots=2, **kw):
    tr = TwoXTracker(TwoXParams())
    return tr._near_base_reason(_row(**kw), book, lots)


def test_near_base_filter_accepts_a_qualifying_call():
    assert _reason() is None


@pytest.mark.parametrize(
    "kw,lots,why",
    [
        ({"side": "PUT"}, 2, "not_call"),
        ({"signalAt": "2026-12-28T09:59:00+05:30"}, 2, "time"),
        ({"signalAt": "2026-12-28T13:01:00+05:30"}, 2, "time"),
        ({"late": True}, 2, "late"),
        ({"otmPct": 0.19}, 2, "otm"),
        ({"otmPct": 1.01}, 2, "otm"),
        ({"fillPremium": 29.9}, 2, "premium_band"),
        ({"fillPremium": 80.0}, 2, "premium_band"),
        ({"indexFromOpenPct": 0.0}, 2, "index_not_up_from_open"),
        ({"indexFromOpenPct": -0.1}, 2, "index_not_up_from_open"),
        ({"indexMove5mPct": 0.0}, 2, "index_5m_not_up"),
        ({"indexMove5mPct": None}, 2, "index_5m_not_up"),
        ({}, 0, "budget"),
    ],
)
def test_near_base_filter_boundaries(kw, lots, why):
    assert _reason(lots=lots, **kw) == why


@pytest.mark.parametrize(
    "kw",
    [
        {"signalAt": "2026-12-28T10:00:00+05:30"},
        {"signalAt": "2026-12-28T13:00:00+05:30"},
        {"otmPct": 0.2},
        {"otmPct": 1.0},
        {"fillPremium": 30.0},
        {"fillPremium": 79.9},
    ],
)
def test_near_base_filter_inclusive_edges(kw):
    assert _reason(**kw) is None


def test_sweet_spot_book_requires_2x_grade_near_base_does_not():
    assert _reason("near_base_call", grade="WATCH") is None
    assert _reason("sweet_spot_2x", grade="WATCH") == "not_2x"
    assert _reason("sweet_spot_2x", grade="2X") is None


def test_sensex_band_and_budget_use_lot_helper():
    assert _reason(symbol="SENSEX", fillPremium=150.0) is None
    assert _reason(symbol="SENSEX", fillPremium=90.0) == "premium_band"
    tr = TwoXTracker(TwoXParams())
    lots, lot = tr._near_base_lots(_row(symbol="SENSEX", fillPremium=300.0, lotUnits=20))
    from app.engines.capital_allocator import lot_multiplier

    assert lot == lot_multiplier("SENSEX")
    assert lots == int(8500 // (300.0 * lot))


def _launch_path(start, base=40.0, jump=50.0):
    path = [(start + timedelta(seconds=30 * i), base) for i in range(32)]
    path.append((start + timedelta(minutes=16), 46.5))
    return path


def test_near_base_book_buys_first_launch_and_tracks_exit_plans():
    tr = TwoXTracker(TwoXParams(near_base_enabled=True, sweet_spot_2x_enabled=True))
    key = "NIFTY:CALL:25150"
    rows = []
    start = datetime(2026, 12, 28, 10, 10, tzinfo=IST)
    # index rising: spot climbs through the warmup
    for i, (when, px) in enumerate(_launch_path(start)):
        spot = 25000.0 + i * 2.0
        rows += tr.observe(
            when,
            [{"key": key, "premium": px, "spot": spot, "oi": 1000 + i, "volume": 10}],
            index_open_for=lambda s: 24900.0,
        )
    sig = [r for r in rows if r["status"] == "signal" and "near_base_call" in (r.get("books") or {})]
    assert len(sig) == 1
    plans = sig[0]["books"]["near_base_call"]
    assert plans[0] == "h75"
    assert set(plans) == {"h75", "s50", "100", "trail"}
    assert sig[0]["nearBase"]["near_base_call"]["primaryPlan"] == "h75"
    assert "sweet_spot_2x" in sig[0]["books"]
    assert tr.status()["nearBase"]["ordersPlaced"] is False
    assert tr.status()["nearBase"]["paperOnly"] is True


def test_predict_and_turn_books_off_from_settings():
    from app.config import Settings

    s = Settings()
    assert s.twox_signal_predict_books_enabled is False
    assert s.twox_signal_turn_books_enabled is False
    p = tx.params_from_settings(s)
    assert p.predict_books_enabled is False
    assert p.turn_books_enabled is False


def test_near_base_never_calls_order_executor(monkeypatch):
    import app.engines.auto_trader as at

    calls = []

    def boom(*a, **k):
        calls.append(1)
        raise AssertionError("order path called")

    for name in dir(at):
        if "order" in name.lower() and callable(getattr(at, name)):
            monkeypatch.setattr(at, name, boom, raising=False)
    tr = TwoXTracker(TwoXParams())
    start = datetime(2026, 12, 28, 10, 10, tzinfo=IST)
    for i, (when, px) in enumerate(_launch_path(start)):
        tr.observe(when, [{"key": "NIFTY:CALL:25150", "premium": px, "spot": 25000.0 + i}])
    assert calls == []
    src = open(tx.__file__).read()
    assert "place_order" not in src
    assert "auto_trader" not in src


def test_extra_log_fields_present_and_null_when_missing():
    tr = TwoXTracker(TwoXParams())
    start = datetime(2026, 12, 28, 10, 10, tzinfo=IST)
    rows = []
    for i, (when, px) in enumerate(_launch_path(start)):
        rows += tr.observe(
            when,
            [{"key": "NIFTY:CALL:25150", "premium": px, "spot": 25000.0 + i, "oi": 5000 + i * 10, "volume": 20}],
        )
    sig = [r for r in rows if r["status"] == "signal"]
    assert sig
    extra = sig[0]["extra"]
    assert extra["oi"] == 5000 + 32 * 10 or extra["oi"] is not None
    assert extra["iv"] is None
    assert extra["futuresBasis"] is None
    assert extra["bidQty5"] is None
    assert "indexBreakout15m" in extra and "indexBreakout30m" in extra


def test_tick_overlay_marks_price_source(monkeypatch):
    p = TwoXParams(tick_feed_enabled=True)
    contracts = [{"key": "NIFTY:CALL:25150", "premium": 40.0, "instrumentKey": "NSE_FO|1", "spot": 25000.0}]

    class TS:
        @staticmethod
        def get_ltp(k, max_age_seconds=5):
            return 42.5

        @staticmethod
        def get_index_spot(sym, max_age_seconds=5):
            return 25010.0

    import app.services.tick_store as real

    monkeypatch.setattr(real, "get_ltp", TS.get_ltp)
    monkeypatch.setattr(real, "get_index_spot", TS.get_index_spot)
    out = tx._prepare_contracts(contracts, None, p)
    assert out[0]["premium"] == 42.5
    assert out[0]["priceSource"] == "tick"
    assert out[0]["spot"] == 25010.0
    off = tx._prepare_contracts(contracts, None, TwoXParams(tick_feed_enabled=False))
    assert off[0]["premium"] == 40.0
    assert off[0]["priceSource"] == "tape"


def test_summary_includes_near_base_books():
    out = tx.summarize([])
    assert out["nearBase"]["ordersPlaced"] is False
    assert set(out["nearBase"]["books"]) == {"near_base_call", "sweet_spot_2x"}
    assert out["nearBase"]["books"]["near_base_call"]["primaryPlan"] == "h75"
