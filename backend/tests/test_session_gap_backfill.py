"""Late-start backfill of the missed morning from 1m candles (Dec 29, CE + PE)."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.config import Settings
from app.engines import explosion_detector as ed
from app.engines import session_gap_backfill as gb
from app.models.schemas import Side
from app.services.upstox import INDEX_KEYS

IST = ed.IST


def _today(h: int, m: int, s: int = 0) -> datetime:
    return datetime.now(IST).replace(hour=h, minute=m, second=s, microsecond=0)


def _candles(path: dict[tuple[int, int], tuple[float, float, float, float]], start=(9, 15), end=(12, 17), fill=None):
    """1m candles from 09:15 to ``end``; ``path`` overrides (o, h, l, c) per minute."""
    out = []
    t = _today(*start)
    stop = _today(*end)
    last = None
    while t < stop:
        row = path.get((t.hour, t.minute))
        if row is None:
            row = fill(t) if fill else last
        if row is not None:
            o, h, l, c = row
            out.append({"timestamp": t.isoformat(), "open": o, "high": h, "low": l, "close": c})
            last = (c, c, c, c)
        t += timedelta(minutes=1)
    return out


class FakeClient:
    def __init__(self, by_key: dict[str, list], fail: set[str] | None = None):
        self.by_key = by_key
        self.fail = fail or set()
        self.calls: list[str] = []

    async def get_intraday_candles_v3(self, key, *, unit="minutes", interval=1, force_refresh=False):
        self.calls.append(key)
        if key in self.fail:
            raise RuntimeError("Upstox V3 error 500: bad gateway")
        return list(self.by_key.get(key, []))


def _snap(symbol: str, spot: float, strikes: list[float]):
    heat = [
        {"strike": k, "callInstrumentKey": f"{symbol}|CE|{int(k)}", "putInstrumentKey": f"{symbol}|PE|{int(k)}"}
        for k in strikes
    ]
    # Not today's expiry: the plain scan band applies.
    return SimpleNamespace(symbol=symbol, spot=spot, heatmap=heat, optionExpiry="2099-01-01")


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    ed.reset_detector_state_for_tests()
    gb.reset_session_gap_backfill_for_tests()
    settings = Settings()
    monkeypatch.setattr(gb, "get_settings", lambda: settings)
    yield
    ed.reset_detector_state_for_tests()


def _tracking_off(monkeypatch) -> None:
    off = Settings().model_copy(update={"explosion_track_unscanned_day_extremes_enabled": False})
    monkeypatch.setattr(gb, "get_settings", lambda: off)


def _seed_late(key: str, premium: float) -> None:
    """What the detector holds after its first poll at 12:17."""
    ed._roll_session(_today(12, 17))
    ed._session_open[key] = premium
    ed._session_low[key] = premium
    ed._session_peak[key] = premium


# Dec 29 shape. CE: NIFTY 25,430 at 09:50 (25200 CE ITM, ~₹250) → 25,190 at 12:10 (~₹25).
# PE mirror: NIFTY 24,970 at 09:50 (25200 PE ITM, ~₹250) → 25,210 at 12:10 (~₹25).
CASES = {
    "CALL": {"spot_hi": 25430.0, "spot_lo": 25190.0},
    "PUT": {"spot_hi": 24970.0, "spot_lo": 25210.0},
}


def _dec29_inputs(side: str):
    c = CASES[side]
    leg = f"NIFTY|{'CE' if side == 'CALL' else 'PE'}|25200"
    prem = _candles(
        {(9, 15): (190.0, 192.0, 188.0, 190.0), (9, 50): (240.0, 250.0, 238.0, 245.0),
         (12, 10): (27.0, 28.0, 25.0, 26.0)},
        fill=lambda t: None,
    )
    spot = _candles(
        {(9, 15): (25300.0,) * 4 if side == "CALL" else (25100.0,) * 4,
         (9, 50): (c["spot_hi"],) * 4, (12, 10): (c["spot_lo"],) * 4},
        fill=lambda t: None,
    )
    client = FakeClient({INDEX_KEYS["NIFTY"]: spot, leg: prem})
    snaps = {"NIFTY": _snap("NIFTY", 25208.9, [25200.0])}
    return client, snaps, ed._open_key("NIFTY", 25200.0, Side(side))


@pytest.mark.parametrize("side", ["CALL", "PUT"])
def test_late_start_restores_true_open_peak_and_low(side):
    client, snaps, key = _dec29_inputs(side)
    _seed_late(key, 43.0)
    summary = asyncio.run(
        gb.backfill_session_gap(client, snaps, now=_today(12, 20), tape_start=_today(12, 17, 19))
    )
    assert summary["gap"] == ["09:15", "12:17"]
    assert summary["changed"] >= 1 and summary["failed"] == 0
    assert ed._session_open[key] == 190.0
    assert ed._session_peak[key] == 250.0
    assert ed._session_low[key] == 25.0
    assert ed._session_low_post_open[key] == 25.0
    # Radar "open +66%" was the late first poll; now the session move reads off the
    # real trough, and the peak is the 09:50 high.
    assert ed.get_session_peak_premium("NIFTY", 25200.0, Side(side)) == 250.0


@pytest.mark.parametrize("side", ["CALL", "PUT"])
def test_bounce_after_collapse_is_no_longer_a_mid_rip_coil(side):
    """Owner's chart: 25200 CE ₹190 → ₹250 → ₹25, bounce to ₹42.6 coiling ~₹34."""
    late_peak = 43.0
    assert ed.mid_rip_armed_coil(session_low=25.0, armed_base=34.0, premium=42.6, session_peak=late_peak)
    client, snaps, key = _dec29_inputs(side)
    _seed_late(key, late_peak)
    asyncio.run(gb.backfill_session_gap(client, snaps, now=_today(12, 20), tape_start=_today(12, 17)))
    peak = ed._session_peak[key]
    assert not ed.mid_rip_armed_coil(session_low=25.0, armed_base=34.0, premium=42.6, session_peak=peak)


@pytest.mark.parametrize("side", ["CALL", "PUT"])
def test_minutes_far_otm_do_not_count_when_day_low_tracking_is_off(side, monkeypatch):
    """Setting off: a strike several strikes OTM is not scanned, so its low there is ignored."""
    _tracking_off(monkeypatch)
    leg = f"NIFTY|{'CE' if side == 'CALL' else 'PE'}|25500"
    far = 25200.0 if side == "CALL" else 25800.0     # 6 strikes OTM
    near = 25490.0 if side == "CALL" else 25510.0    # ATM
    spot = _candles({(9, 15): (far,) * 4, (11, 0): (near,) * 4}, fill=None)
    prem = _candles({(9, 15): (8.0, 9.0, 6.0, 8.0), (11, 0): (60.0, 64.0, 58.0, 62.0)}, fill=None)
    client = FakeClient({INDEX_KEYS["NIFTY"]: spot, leg: prem})
    snaps = {"NIFTY": _snap("NIFTY", 25480.0, [25500.0])}
    key = ed._open_key("NIFTY", 25500.0, Side(side))
    _seed_late(key, 70.0)
    asyncio.run(gb.backfill_session_gap(client, snaps, now=_today(12, 20), tape_start=_today(12, 17)))
    assert ed._session_low[key] == 58.0       # not the ₹6 print while far OTM
    assert ed._session_open[key] == 60.0      # first scanned minute
    assert ed._session_peak[key] == 70.0      # merge-only: never lowered


@pytest.mark.parametrize("side", ["CALL", "PUT"])
def test_minutes_far_otm_count_by_default(side):
    """Day-low tracking on (Dec 31, owner): a late start keeps the true low of an OTM strike."""
    leg = f"NIFTY|{'CE' if side == 'CALL' else 'PE'}|25500"
    far = 25200.0 if side == "CALL" else 25800.0     # 6 strikes OTM
    near = 25490.0 if side == "CALL" else 25510.0    # ATM
    spot = _candles({(9, 15): (far,) * 4, (11, 0): (near,) * 4}, fill=None)
    prem = _candles({(9, 15): (8.0, 9.0, 6.0, 8.0), (10, 0): (7.0, 7.5, 6.5, 7.0),
                     (11, 0): (60.0, 64.0, 58.0, 62.0)}, fill=None)
    client = FakeClient({INDEX_KEYS["NIFTY"]: spot, leg: prem})
    key = ed._open_key("NIFTY", 25500.0, Side(side))
    _seed_late(key, 70.0)
    asyncio.run(gb.backfill_session_gap(client, {"NIFTY": _snap("NIFTY", 25480.0, [25500.0])},
                                        now=_today(12, 20), tape_start=_today(12, 17)))
    assert ed._session_open[key] == 8.0
    assert ed._session_low[key] == 6.0
    assert ed._session_low_post_open[key] == 6.5   # after the opening-auction window
    assert ed._session_peak[key] == 70.0


@pytest.mark.parametrize("side", ["CALL", "PUT"])
def test_never_scanned_leaves_state_untouched_when_tracking_is_off(side, monkeypatch):
    _tracking_off(monkeypatch)
    leg = f"NIFTY|{'CE' if side == 'CALL' else 'PE'}|25500"
    far = 25200.0 if side == "CALL" else 25800.0
    spot = _candles({(9, 15): (far,) * 4}, fill=None)
    prem = _candles({(9, 15): (8.0, 9.0, 6.0, 8.0)}, fill=None)
    client = FakeClient({INDEX_KEYS["NIFTY"]: spot, leg: prem})
    key = ed._open_key("NIFTY", 25500.0, Side(side))
    _seed_late(key, 40.0)
    summary = asyncio.run(
        gb.backfill_session_gap(client, {"NIFTY": _snap("NIFTY", 25480.0, [25500.0])},
                                now=_today(12, 20), tape_start=_today(12, 17))
    )
    assert summary["withScannedMinutes"] == 0
    assert (ed._session_open[key], ed._session_low[key], ed._session_peak[key]) == (40.0, 40.0, 40.0)


@pytest.mark.parametrize("side", ["CALL", "PUT"])
def test_merge_only_for_low_and_peak(side):
    client, snaps, key = _dec29_inputs(side)
    _seed_late(key, 43.0)
    ed._session_low[key] = 20.0   # already deeper than the candles
    ed._session_peak[key] = 300.0  # already higher
    asyncio.run(gb.backfill_session_gap(client, snaps, now=_today(12, 20), tape_start=_today(12, 17)))
    assert ed._session_low[key] == 20.0
    assert ed._session_peak[key] == 300.0


def test_normal_start_has_no_gap_and_no_calls():
    client = FakeClient({})
    summary = asyncio.run(
        gb.backfill_session_gap(client, {"NIFTY": _snap("NIFTY", 25200.0, [25200.0])},
                                now=_today(12, 20), tape_start=_today(9, 15, 20))
    )
    assert summary["skipped"] == "no_gap"
    assert client.calls == []


def test_pre_open_tape_counts_as_seen():
    assert gb.session_gap_window(_today(12, 0), tape_start=_today(9, 2)) is None


def test_no_tape_today_gap_runs_to_now():
    assert gb.session_gap_window(_today(10, 30), tape_start=None) == (_today(9, 15), _today(10, 30))


def test_one_leg_failing_keeps_the_rest():
    client, snaps, key = _dec29_inputs("CALL")
    snaps["NIFTY"].heatmap.append(
        {"strike": 25250.0, "callInstrumentKey": "NIFTY|CE|25250", "putInstrumentKey": "NIFTY|PE|25250"}
    )
    client.fail = {"NIFTY|CE|25250"}
    _seed_late(key, 43.0)
    summary = asyncio.run(gb.backfill_session_gap(client, snaps, now=_today(12, 20), tape_start=_today(12, 17)))
    assert summary["failed"] == 1
    assert ed._session_peak[key] == 250.0


def test_first_tape_ts_reads_first_batch(tmp_path, monkeypatch):
    from app.services import radar_learning

    path = tmp_path / "premium.jsonl"
    path.write_text('\n{"ts": "%s", "contracts": []}\n{"ts": "x"}\n' % _today(12, 17, 19).isoformat())
    monkeypatch.setattr(radar_learning, "premium_tape_path", lambda date: Path(path))
    assert gb.first_tape_ts("any") == _today(12, 17, 19)


def test_disabled_setting_schedules_nothing(monkeypatch):
    settings = Settings(session_gap_candle_backfill_enabled=False)
    monkeypatch.setattr(gb, "get_settings", lambda: settings)
    gb.schedule_session_gap_backfill(FakeClient({}), {"NIFTY": _snap("NIFTY", 25200.0, [25200.0])})
    assert gb._task is None and gb._state["tries"] == 0


def test_auto_trader_schedules_backfill_each_cycle():
    src = (Path(__file__).resolve().parents[1] / "app" / "engines" / "auto_trader.py").read_text()
    i = src.index("_schedule_index_extremes_candle_sync(client)\n    try:")
    assert "schedule_session_gap_backfill(client, snapshots)" in src[i : i + 400]


def test_rate_limit_stops_the_pass_so_orders_are_not_starved():
    """All Upstox REST shares one throttle; after a cooldown sign, no more candle calls."""
    client, snaps, key = _dec29_inputs("CALL")
    for k in (25250.0, 25300.0):
        snaps["NIFTY"].heatmap.append(
            {"strike": k, "callInstrumentKey": f"NIFTY|CE|{int(k)}", "putInstrumentKey": f"NIFTY|PE|{int(k)}"}
        )

    class CoolingClient(FakeClient):
        async def get_intraday_candles_v3(self, key, **kw):
            if key != INDEX_KEYS["NIFTY"]:
                self.calls.append(key)
                raise RuntimeError("Upstox cooling down — retry in 30s")
            return await super().get_intraday_candles_v3(key, **kw)

    cooling = CoolingClient(client.by_key)
    summary = asyncio.run(gb.backfill_session_gap(cooling, snaps, now=_today(12, 20), tape_start=_today(12, 17)))
    assert summary["rateLimited"] is True
    legs_called = [k for k in cooling.calls if k != INDEX_KEYS["NIFTY"]]
    assert len(legs_called) == 1             # stopped after the first cooldown
    assert summary["failed"] == summary["contracts"]


@pytest.mark.parametrize("side", ["CALL", "PUT"])
def test_shallow_otm_counts_only_inside_the_premium_band_when_tracking_is_off(side, monkeypatch):
    """One strike past ATM is scanned only like live: a sub-band print is not the bot's low."""
    _tracking_off(monkeypatch)
    strike = 25300.0 if side == "CALL" else 25100.0     # spot 25,200: 100 pts OTM
    leg = f"NIFTY|{'CE' if side == 'CALL' else 'PE'}|{int(strike)}"
    spot = _candles({(9, 15): (25200.0,) * 4}, fill=None)
    prem = _candles({(9, 15): (30.0, 31.0, 29.0, 30.0), (10, 30): (6.0, 6.5, 5.5, 6.0),
                     (11, 0): (25.0, 26.0, 24.0, 25.0)}, fill=None)
    client = FakeClient({INDEX_KEYS["NIFTY"]: spot, leg: prem})
    key = ed._open_key("NIFTY", strike, Side(side))
    _seed_late(key, 40.0)
    asyncio.run(gb.backfill_session_gap(client, {"NIFTY": _snap("NIFTY", 25200.0, [strike])},
                                        now=_today(12, 20), tape_start=_today(12, 17)))
    assert ed._session_low[key] == 24.0        # the ₹5.5 print was below the band
    assert ed._session_peak[key] == 40.0
