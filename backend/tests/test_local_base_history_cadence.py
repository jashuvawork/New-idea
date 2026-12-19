"""Local-base history must keep one row per ~1.5 s at any scan cadence (CE + PE).

Before the fix, a merge re-stamped the bucket with the latest time, so updates every
0.5 s or 1 s never closed it: 300 s of 100→130 collapsed into one row."""

from __future__ import annotations

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from app.engines import explosion_detector as ed

IST = ZoneInfo("Asia/Kolkata")
T0 = datetime(2026, 12, 21, 11, 0, tzinfo=IST)


def _feed(key: str, step_s: float, seconds: float = 300.0) -> list:
    ed._local_base_hist.pop(key, None)
    n = int(seconds / step_s)
    for i in range(n + 1):
        premium = 100.0 + 30.0 * i / n
        ed._record_local_base(key, T0 + timedelta(seconds=i * step_s), premium)
    return list(ed._local_base_hist[key])


@pytest.mark.parametrize("side", ["CE", "PE"])
@pytest.mark.parametrize("step_s", [0.5, 1.0, 2.0])
def test_history_keeps_rows_at_live_cadence(side, step_s):
    rows = _feed(f"NIFTY|23150|{side}", step_s)
    assert len(rows) >= 150
    assert rows[0] == (T0, 100.0)
    assert rows[-1][1] > 129.0
    assert rows[-1][0] >= T0 + timedelta(seconds=298)
    gaps = [(b[0] - a[0]).total_seconds() for a, b in zip(rows, rows[1:])]
    assert min(gaps) >= ed.LOCAL_BASE_SAMPLE_MIN_SECONDS
    assert max(gaps) <= ed.LOCAL_BASE_SAMPLE_MIN_SECONDS + step_s


@pytest.mark.parametrize("side", ["CE", "PE"])
def test_bucket_keeps_lowest_premium_and_start_time(side):
    key = f"NIFTY|23150|{side}"
    ed._local_base_hist.pop(key, None)
    ed._record_local_base(key, T0, 100.0)
    ed._record_local_base(key, T0 + timedelta(seconds=0.5), 97.0)
    ed._record_local_base(key, T0 + timedelta(seconds=1.0), 99.0)
    assert list(ed._local_base_hist[key]) == [(T0, 97.0)]
    ed._record_local_base(key, T0 + timedelta(seconds=1.5), 101.0)
    assert list(ed._local_base_hist[key])[-1] == (T0 + timedelta(seconds=1.5), 101.0)
