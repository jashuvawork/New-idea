"""1-second index buffer behind the chase waiver's 5-minute momentum check."""

import pytest

from app.engines import index_tick_helpers as ith
from app.services.upstox import INDEX_KEYS


@pytest.fixture(autouse=True)
def _reset():
    ith.reset_index_tick_helpers_for_tests()
    yield
    ith.reset_index_tick_helpers_for_tests()


def _feed(sym, start_price, step, seconds, t0=1000.0):
    """One tick per second for ``seconds`` seconds; returns the last timestamp."""
    for i in range(seconds + 1):
        ith.record_index_ltp_1s(sym, start_price + step * i, now_mono=t0 + i)
    return t0 + seconds


@pytest.mark.parametrize("step,sign", [(0.2, 1), (-0.2, -1)])   # index up (CE side) / down (PE side)
def test_net_move_over_five_minutes(step, sign):
    t_end = _feed("NIFTY", 25000.0, step, 360)
    out = ith.index_net_move_pct("NIFTY", 300, now_mono=t_end)
    # price at t_end - 300 is 25000 + step*60; now 25000 + step*360 -> 300 * step points
    expected = (step * 300) / (25000.0 + step * 60) * 100
    assert out["netPct"] == pytest.approx(expected, abs=1e-4)
    assert sign * out["netPct"] > 0
    assert out["fromSecondsAgo"] == pytest.approx(300.0)


def test_unknown_until_five_minutes_of_ticks():
    t_end = _feed("SENSEX", 84000.0, 1.0, 200)
    assert ith.index_net_move_pct("SENSEX", 300, now_mono=t_end) is None
    t_end = _feed("SENSEX", 84200.0, 1.0, 120, t0=t_end + 1)
    assert ith.index_net_move_pct("SENSEX", 300, now_mono=t_end) is not None


def test_unknown_when_feed_stale():
    t_end = _feed("NIFTY", 25000.0, 0.1, 360)
    assert ith.index_net_move_pct("NIFTY", 300, now_mono=t_end + 10) is not None
    assert ith.index_net_move_pct("NIFTY", 300, now_mono=t_end + 31) is None


def test_unknown_across_a_feed_gap():
    t_mid = _feed("NIFTY", 25000.0, 0.1, 100)            # t 1000..1100
    t_end = _feed("NIFTY", 25010.0, 0.1, 50, t0=t_mid + 350)  # resumes at 1450..1500
    # window start 1200: nearest older sample is 1100 (100 s before) -> unknown
    assert ith.index_net_move_pct("NIFTY", 300, now_mono=t_end) is None


def test_one_sample_per_second_keeps_latest_price():
    ith.record_index_ltp_1s("NIFTY", 25000.0, now_mono=10.0)
    ith.record_index_ltp_1s("NIFTY", 25001.0, now_mono=10.4)
    ith.record_index_ltp_1s("NIFTY", 25002.0, now_mono=10.9)
    ith.record_index_ltp_1s("NIFTY", 25003.0, now_mono=11.0)
    assert list(ith._ltp_1s["NIFTY"]) == [(10.0, 25002.0), (11.0, 25003.0)]


def test_buffer_trimmed_to_seven_minutes():
    _feed("NIFTY", 25000.0, 0.0, 1000)
    buf = ith._ltp_1s["NIFTY"]
    assert buf[-1][0] - buf[0][0] <= ith._LTP_1S_KEEP_SECONDS
    assert len(buf) <= int(ith._LTP_1S_KEEP_SECONDS) + 1


def test_bad_prices_ignored():
    for bad in (0, -5, None, "x"):
        ith.record_index_ltp_1s("NIFTY", bad, now_mono=5.0)
    assert not ith._ltp_1s.get("NIFTY")


@pytest.mark.parametrize("sym", ["NIFTY", "SENSEX"])
def test_live_index_tick_feeds_buffer(sym):
    ith._on_index_tick(str(INDEX_KEYS[sym]), 25000.0 if sym == "NIFTY" else 84000.0)
    assert len(ith._ltp_1s[sym]) == 1


def test_drift_buffer_untouched():
    """The existing 120 s drift buffer is not fed by the 1 s recorder."""
    _feed("NIFTY", 25000.0, 0.1, 400)
    assert not ith._ltp_history.get("NIFTY")


def test_status_lists_both_indices():
    t_end = _feed("NIFTY", 25000.0, 0.1, 360)
    out = ith.index_net_move_status(300)
    assert set(out) == {"NIFTY", "SENSEX"}
    assert out["SENSEX"] is None
    assert ith.index_net_move_pct("NIFTY", 300, now_mono=t_end) is not None
