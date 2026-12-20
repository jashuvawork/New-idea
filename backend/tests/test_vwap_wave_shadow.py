"""VWAP wave read is log-only: paired CALL / PUT checks on the math and the hooks."""
from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from app.engines import vwap_wave_shadow as vw
from tests.mock_defaults import settings_mock

T0 = datetime(2026, 12, 21, 9, 15)


@pytest.fixture(autouse=True)
def _fresh():
    vw.reset_state()
    yield
    vw.reset_state()


def _row(side, premium, volume, spot, strike=26000.0, symbol="NIFTY"):
    return {
        "symbol": symbol, "side": side, "strike": strike, "premium": premium,
        "volume": volume, "spot": spot, "atmStrike": 26000.0, "key": f"{symbol}:{side}:{strike:g}",
    }


def _feed(side, prices, vols, spots, start=T0, step=60):
    for i, (p, v, s) in enumerate(zip(prices, vols, spots)):
        vw.observe_contracts(start + timedelta(seconds=step * i), [_row(side, p, v, s)])


@pytest.mark.parametrize("side", ["CALL", "PUT"])
def test_first_volume_reading_only_seeds_baseline(side):
    settings = settings_mock()
    # 900000 is yesterday's carried total; it must not be priced in.
    _feed(side, [100, 110, 120], [900000, 1000, 3000], [26000, 26000, 26000])
    read = vw.vwap_read("NIFTY", side, 26000, None, settings=settings)
    # reset: delta = 1000 at avg(110) ; then +2000 at 120
    assert read["volume"] == 3000
    assert read["vwap"] == pytest.approx((110 * 1000 + 120 * 2000) / 3000, abs=0.01)


@pytest.mark.parametrize("side", ["CALL", "PUT"])
def test_websocket_ticks_without_volume_priced_at_their_average(side):
    settings = settings_mock()
    vw.observe_contracts(T0, [_row(side, 100, 0, 26000)])
    vw.observe_contracts(T0 + timedelta(seconds=10), [_row(side, 90, None, 26000)])
    vw.observe_contracts(T0 + timedelta(seconds=20), [_row(side, 110, 500, 26000)])
    read = vw.vwap_read("NIFTY", side, 26000, None, settings=settings)
    assert read["vwap"] == pytest.approx(100.0)  # avg of 90 and 110
    assert read["volume"] == 500


@pytest.mark.parametrize("side,spots,sign", [
    ("CALL", [26000, 26050, 26100, 26150], 1),
    ("PUT", [26000, 25950, 25900, 25850], 1),
])
def test_riding_above_vwap_and_index_with_side(side, spots, sign):
    settings = settings_mock()
    _feed(side, [100, 105, 115, 130], [0, 1000, 2000, 3000], spots)
    read = vw.vwap_read("NIFTY", side, 26000, 130, settings=settings)
    assert read["distPct"] > 0
    assert read["shareAboveVwap"] > 0.5
    assert read["indexVsAvgPct"] * sign > 0  # index moving the trade's way is positive for both sides


@pytest.mark.parametrize("side,spots", [
    ("CALL", [26000, 25950, 25900, 25850]),
    ("PUT", [26000, 26050, 26100, 26150]),
])
def test_index_against_side_is_negative(side, spots):
    settings = settings_mock()
    _feed(side, [100, 95, 90, 85], [0, 1000, 2000, 3000], spots)
    read = vw.vwap_read("NIFTY", side, 26000, 85, settings=settings)
    assert read["indexVsAvgPct"] < 0
    assert read["distPct"] < 0


@pytest.mark.parametrize("side", ["CALL", "PUT"])
def test_crosses_counted(side):
    settings = settings_mock()
    prices = [100, 100, 120, 80, 120, 80]
    _feed(side, prices, [0, 1000, 2000, 3000, 4000, 5000], [26000] * 6)
    read = vw.vwap_read("NIFTY", side, 26000, None, settings=settings)
    assert read["vwapCrosses"] >= 3


@pytest.mark.parametrize("side", ["CALL", "PUT"])
def test_disabled_returns_nothing(side):
    settings = settings_mock(vwap_wave_shadow_enabled=False)
    _feed(side, [100, 110], [0, 1000], [26000, 26000])
    assert vw.vwap_read("NIFTY", side, 26000, None, settings=settings) == {}
    assert vw.observe_tape_batch(T0, [_row(side, 100, 1, 26000)], settings=settings) == []


@pytest.mark.parametrize("side", ["CALL", "PUT"])
def test_shadow_rows_throttled(side):
    settings = settings_mock()
    rows = []
    for i in range(12):
        rows += vw.observe_tape_batch(
            T0 + timedelta(minutes=i),
            [_row(side, 100 + i, 1000 * i, 26000), _row(side, 80 + i, 1000 * i, 26000, strike=26050.0)],
            settings=settings,
        )
    assert rows and all(r["event"] == "VWAP_WAVE" and r["side"] == side for r in rows)
    assert len({r["strike"] for r in rows}) == 2
    assert len(rows) <= 6  # both strikes, at most once per 5 min


def test_day_roll_clears_state():
    settings = settings_mock()
    _feed("CALL", [100, 110], [0, 1000], [26000, 26000])
    vw.observe_contracts(T0 + timedelta(days=1), [_row("PUT", 50, 10, 26000)])
    assert vw.vwap_read("NIFTY", "CALL", 26000, None, settings=settings).get("vwap") is None


@pytest.mark.parametrize("side", ["CALL", "PUT"])
def test_selector_entry_read_carries_vwap(side):
    from app.engines.trade_selector import selector_entry_read

    _feed(side, [100, 110, 120], [0, 1000, 2000], [26000] * 3)
    cand = SimpleNamespace(
        symbol="NIFTY", side=SimpleNamespace(value=side), strike=26000.0, premium=120.0,
        pretrade_meta={}, alert={},
    )
    read = selector_entry_read(cand)
    assert read["vwap"]["vwap"] > 0


@pytest.mark.parametrize("side", ["CALL", "PUT"])
def test_entry_vwap_read_never_raises(side, monkeypatch):
    from app.engines.auto_trader import entry_vwap_read

    def boom(*_a, **_k):
        raise RuntimeError("x")

    monkeypatch.setattr(vw, "vwap_read", boom)
    assert entry_vwap_read("NIFTY", SimpleNamespace(side=side, strike=26000, premium=1)) == {}


# --- heatmap volume feeds strikes with no alert; throttle is per index ---------------

def _snap(symbol, spot, atm, step, ltp_by_strike, vols, alerts=()):
    rows = [
        SimpleNamespace(
            strike=k, callLtp=c, putLtp=p, callOi=1000, putOi=1000,
            callVolume=vols.get(("CALL", k), 0), putVolume=vols.get(("PUT", k), 0),
            callInstrumentKey=f"{symbol}-C-{k:g}", putInstrumentKey=f"{symbol}-P-{k:g}",
        )
        for k, (c, p) in ltp_by_strike.items()
    ]
    return SimpleNamespace(
        dataAvailable=True, explosionAlerts=list(alerts), heatmap=rows, spot=spot, atmStrike=atm,
    )


@pytest.mark.parametrize("side", ["CALL", "PUT"])
def test_snapshot_contracts_take_volume_from_heatmap_without_alert(side):
    from app.services.radar_learning import _snapshot_contracts

    vols = {("CALL", 26000.0): 1200.0, ("PUT", 26000.0): 3400.0}
    snap = _snap("NIFTY", 26010, 26000.0, 50, {25950.0: (130, 70), 26000.0: (100, 90), 26050.0: (75, 120)}, vols)
    by_key = {c["key"]: c for c in _snapshot_contracts({"NIFTY": snap})}
    row = by_key[f"NIFTY:{side}:26000"]
    assert row["volume"] == vols[(side, 26000.0)]
    assert "volume" not in by_key[f"NIFTY:{side}:25950"]  # zero volume stays absent


@pytest.mark.parametrize("side", ["CALL", "PUT"])
def test_alert_volume_still_overrides_heatmap(side):
    from app.services.radar_learning import _snapshot_contracts

    alert = {"side": side, "strike": 26000.0, "volume": 9999.0}
    snap = _snap("NIFTY", 26010, 26000.0, 50, {25950.0: (130, 70), 26000.0: (100, 90)},
                 {(side, 26000.0): 1200.0}, alerts=[alert])
    by_key = {c["key"]: c for c in _snapshot_contracts({"NIFTY": snap})}
    assert by_key[f"NIFTY:{side}:26000"]["volume"] == 9999.0


@pytest.mark.parametrize("side", ["CALL", "PUT"])
def test_non_alert_strike_gets_vwap_row_end_to_end(side):
    from app.services.radar_learning import _snapshot_contracts

    settings = settings_mock()
    rows = []
    for i in range(4):
        vols = {(s, k): 1000.0 * i for s in ("CALL", "PUT") for k in (25950.0, 26000.0, 26050.0)}
        snap = _snap("NIFTY", 26010, 26000.0, 50,
                     {25950.0: (130 + i, 70 + i), 26000.0: (100 + i, 90 + i), 26050.0: (75 + i, 120 + i)}, vols)
        rows += vw.observe_tape_batch(T0 + timedelta(minutes=i), _snapshot_contracts({"NIFTY": snap}), settings=settings)
    assert any(r["side"] == side and r["strike"] == 26000.0 for r in rows)


@pytest.mark.parametrize("side", ["CALL", "PUT"])
def test_throttle_is_per_index(side):
    settings = settings_mock()

    def batch(sym, i):
        return [_row(side, 100 + i, 1000 * i, 26000, symbol=sym),
                _row(side, 80 + i, 1000 * i, 26000, strike=26050.0, symbol=sym)]

    for i in range(3):  # warm both indices up without logging rows yet
        t = T0 + timedelta(minutes=i)
        vw.observe_contracts(t, batch("NIFTY", i))
        vw.observe_contracts(t, batch("SENSEX", i))
    t = T0 + timedelta(minutes=3)
    nifty = vw.observe_tape_batch(t, batch("NIFTY", 3), settings=settings)
    sensex = vw.observe_tape_batch(t + timedelta(seconds=1), batch("SENSEX", 3), settings=settings)
    assert {r["symbol"] for r in nifty} == {"NIFTY"}
    assert {r["symbol"] for r in sensex} == {"SENSEX"}  # NIFTY logging first must not block SENSEX
    # Each index is then throttled on its own clock.
    assert vw.observe_tape_batch(t + timedelta(minutes=1), batch("NIFTY", 4), settings=settings) == []
    assert vw.observe_tape_batch(t + timedelta(minutes=1), batch("SENSEX", 4), settings=settings) == []
    later = vw.observe_tape_batch(t + timedelta(minutes=6), batch("SENSEX", 5), settings=settings)
    assert {r["symbol"] for r in later} == {"SENSEX"}
