"""Blocked-moments audit script — reason normalisation, families, moment detection (CE + PE)."""

from __future__ import annotations

import sys
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import blocked_moments_audit as bma  # noqa: E402

IST = ZoneInfo("Asia/Kolkata")
T0 = datetime(2026, 12, 4, 10, 0, tzinfo=IST)


def test_norm_reason_collapses_variants():
    assert bma.norm_reason("positive_v9_0.33") == "rank_below_cut"
    assert bma.norm_reason("elite_explosive_chase_local_18pct") == "elite_explosive_chase_local_N%"
    assert bma.norm_reason("instrument_cooldown_SENSEX:PUT:83500_412s") == "instrument_cooldown"
    assert bma.norm_reason("daily_trade_cap_6>=6_expiry_day") == "daily_trade_cap_N_expiry_day"


def test_families():
    assert bma.family("elite_fvq_chase_above_ceiling").startswith("chase")
    assert bma.family("elite_score_below_84") == "elite score below cut"
    assert bma.family("exec_premium_fading_at_execution") == "premium fading at order"
    assert bma.family("instrument_cooldown").startswith("cooldown")


@pytest.mark.parametrize("side,sign", [("CALL", 1), ("PUT", -1)])
def test_find_moment_needs_option_and_index_together(side, sign):
    key = f"NIFTY:{side}:25800"
    prem = [(T0 + timedelta(minutes=i), 100 + 3 * i) for i in range(20)]  # 100 → 157
    spot_up = [(T0 + timedelta(minutes=i), 25700 + sign * 4 * i) for i in range(20)]  # ±0.3 %
    m = bma.find_moments({key: prem}, {"NIFTY": spot_up}, 30.0, 0.15)
    assert len(m) == 1 and m[0]["key"] == key and m[0]["base"] == 100
    assert m[0]["risePct"] == pytest.approx(57.0)
    spot_wrong = [(t, 25700 - sign * 4 * i) for i, (t, _) in enumerate(spot_up)]
    assert bma.find_moments({key: prem}, {"NIFTY": spot_wrong}, 30.0, 0.15) == []


def test_classify_names_first_and_main_blocker():
    key = "NIFTY:CALL:25800"
    m = dict(key=key, symbol="NIFTY", side="CALL", baseAt=T0, base=100.0, triggerAt=T0 + timedelta(minutes=10),
             trigger=130.0, peakAt=T0 + timedelta(minutes=20), peak=160.0, risePct=60.0, indexMovePct=0.3)
    ev = lambda mins, event, reason=None: {  # noqa: E731
        "ts": (T0 + timedelta(minutes=mins)).isoformat(), "event": event, "key": key,
        "symbol": "NIFTY", "side": "CALL", "reason": reason}
    events = [ev(1, "DETECTED"), ev(2, "GATED", "elite_fvq_chase_above_ceiling"),
              ev(5, "GATED", "elite_chase_past_local_base_window"), ev(6, "GATED", "elite_chase_past_local_base_window")]
    paths = {key: [(T0 + timedelta(minutes=i), 100 + 3 * i) for i in range(25)]}
    out = bma.classify(m, events, paths)
    assert out["status"] == "DETECTED_BLOCKED"
    assert out["firstBlocker"][0] == "elite_fvq_chase_above_ceiling"
    assert out["mainBlocker"] == "elite_chase_past_local_base_window"
    out2 = bma.classify(m, events + [ev(8, "ENTERED")], paths)
    assert out2["status"] == "ENTERED"
