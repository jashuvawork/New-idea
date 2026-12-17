"""Base-depth shadow (SHADOW ONLY, never orders): top-tier picks near their own 60-min low are
logged with order-book readings and followed for an hour. CALL and PUT paired."""

from __future__ import annotations

import asyncio
import json
import math
import zipfile
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest

from app.config import Settings
from app.engines import base_depth_shadow as bds

IST = ZoneInfo("Asia/Kolkata")
DAY = datetime(2026, 12, 18, tzinfo=IST)
SPOT = 25620.0
# ATM/ITM for each side at spot 25620 (CALL strike ≤ spot + 50, PUT strike ≥ spot − 50).
STRIKE = {"CALL": 25600, "PUT": 25650}
SIDES = ["CALL", "PUT"]


def at(h, m, s=0, day=DAY):
    return day.replace(hour=h, minute=m, second=s)


def key(side, strike=None):
    return f"NIFTY:{side}:{strike or STRIKE[side]}"


def opp(side):
    return "PUT" if side == "CALL" else "CALL"


@pytest.fixture
def cfg(monkeypatch):
    holder = {"s": Settings()}
    monkeypatch.setattr(bds, "_settings", lambda: holder["s"])

    def set_(**kw):
        holder["s"] = Settings(**kw)
        return holder["s"]

    bds.reset_for_tests()
    yield set_
    bds.reset_for_tests()


def tape(now, side, premium, *, tier="BUILDING", strike=None, spot=SPOT, snapshots=None):
    c = {"key": key(side, strike), "symbol": "NIFTY", "side": side, "strike": float(strike or STRIKE[side]),
         "premium": premium, "spot": spot, "atmStrike": 25600.0}
    if tier:
        c["tier"] = tier
        c["explosionScore"] = 100.0
    return bds.observe_tape_batch(now, [c], snapshots)


def depth(now, side, *, buy, sell, oi, volume, opp_oi, ltp=125.0, avg=150.0, strike=None):
    k = key(side, strike)
    row = {"ts": now.isoformat(), "contracts": [
        {"key": k, "ltp": ltp, "avgPrice": avg, "spreadPct": 0.4, "depthImbalance5": 0.1,
         "totalBuyQty": buy, "totalSellQty": sell, "bookImbalance": round((buy - sell) / (buy + sell), 4),
         "oi": oi, "volume": volume},
        {"key": _swap(k), "ltp": 90.0, "avgPrice": 95.0, "totalBuyQty": 1000, "totalSellQty": 1000,
         "bookImbalance": 0.0, "oi": opp_oi, "volume": 1000},
    ]}
    bds.observe_depth_row(now, row)


def _swap(k):
    sym, side, strike = k.split(":")
    return f"{sym}:{opp(side)}:{strike}"


def build_base(side, *, start=(10, 0), minutes=20, final=125.0, final_tier="ELITE", strike=None,
               with_depth=True, buy_now=8000, sell_now=1000, snapshots=None):
    """Premium slides 150 → 120 over ``minutes`` minutes, then a top-tier tick near the low.

    Depth: 35 / 5 min before and at the pick (book imbalance 0.78 by default; ratio 3 → 8,
    OI +10 %, volume surge 2.0, opposite OI −5 %). Returns the tape rows of the final tick.
    """
    t0 = at(*start)
    pick_t = t0 + timedelta(minutes=minutes)
    if with_depth:
        depth(pick_t - timedelta(minutes=35), side, buy=3000, sell=1000, oi=100000, volume=20000, opp_oi=200000, strike=strike)
        depth(pick_t - timedelta(minutes=5), side, buy=3000, sell=1000, oi=100000, volume=50000, opp_oi=200000, strike=strike)
    for i in range(minutes):
        tape(t0 + timedelta(minutes=i), side, 150.0 - 30.0 * i / (minutes - 1), strike=strike)
    if with_depth:
        depth(pick_t, side, buy=buy_now, sell=sell_now, oi=110000, volume=60000, opp_oi=190000, strike=strike)
    return tape(pick_t + timedelta(seconds=5), side, final, tier=final_tier, strike=strike, snapshots=snapshots)


def picks(rows):
    return [r for r in rows if r.get("kind") == "pick"]


def test_defaults_shadow_only():
    s = Settings()
    assert s.base_depth_shadow_enabled is True
    assert s.base_depth_shadow_base_pct == 10.0
    assert (s.base_depth_shadow_start_hm, s.base_depth_shadow_end_hm) == ("09:45", "15:05")
    assert s.base_depth_shadow_tiers_csv == "ELITE,EXPLODING"
    assert s.base_depth_shadow_followup_minutes == 60 and s.base_depth_shadow_real_move_pct == 30.0
    assert s.depth_recorder_enabled is True


@pytest.mark.parametrize("side", SIDES)
def test_logs_top_tier_pick_at_base_with_depth(cfg, side):
    rows = build_base(side)
    [p] = picks(rows)
    assert p["event"] == bds.EVENT and p["shadowOnly"] is True
    assert p["key"] == key(side) and p["side"] == side and p["tier"] == "ELITE"
    assert p["low60"] == 120.0 and p["offLowPct"] == pytest.approx(4.17, abs=0.01)
    assert p["lowAgeMin"] == 1  # low printed at minute 19, pick at minute 20
    assert p["bookImbalance"] == pytest.approx(0.7778, abs=1e-3)
    assert p["buySellChange5"] == pytest.approx(math.log(8) - math.log(3), abs=1e-3)
    assert p["oiChange5Pct"] == 10.0 and p["oppOiChange5Pct"] == -5.0
    assert p["volumeSurge"] == 2.0
    assert p["vwapGapPct"] == pytest.approx(-16.67, abs=0.01)
    assert p["flags"] == {"bookImbalanceHigh": True, "buySellFalling": False,
                          "droppingHard": False, "oiBuilding": True}
    assert p["signalCount"] == 2
    st = bds.status_summary(now=at(10, 21))
    assert st["today"][f"picks{side}"] == 1 and st["openFollowups"] == 1
    assert st["last"]["key"] == key(side)


@pytest.mark.parametrize("side", SIDES)
def test_flags_follow_depth_readings(cfg, side):
    """Buy/sell ratio falling and a low book imbalance flip the two depth flags (raw values kept)."""
    [p] = picks(build_base(side, buy_now=2000, sell_now=1000))
    assert p["bookImbalance"] == pytest.approx(0.3333, abs=1e-3)
    assert p["buySellChange5"] == pytest.approx(math.log(2) - math.log(3), abs=1e-3)
    assert p["flags"]["bookImbalanceHigh"] is False and p["flags"]["buySellFalling"] is True


@pytest.mark.parametrize("side", SIDES)
def test_dropping_hard_flag_uses_premium_three_minutes_ago(cfg, side):
    [p] = picks(build_base(side, final=112.0))  # below the 120 low: new low, −8.8 % in 3 min
    assert p["offLowPct"] == 0.0 and p["mom3Pct"] < -3.6
    assert p["flags"]["droppingHard"] is True


@pytest.mark.parametrize("side", SIDES)
def test_no_pick_far_above_the_low(cfg, side):
    assert picks(build_base(side, final=140.0)) == []  # +16.7 % above the 60-min low


@pytest.mark.parametrize("side", SIDES)
def test_no_pick_without_fresh_depth_sample(cfg, side):
    assert picks(build_base(side, with_depth=False)) == []


@pytest.mark.parametrize("side", SIDES)
@pytest.mark.parametrize("tier", ["BUILDING", "WATCH", ""])
def test_no_pick_below_top_tier(cfg, side, tier):
    assert picks(build_base(side, final_tier=tier)) == []


@pytest.mark.parametrize("side", SIDES)
def test_exploding_tier_counts(cfg, side):
    assert len(picks(build_base(side, final_tier="EXPLODING"))) == 1


@pytest.mark.parametrize("side,otm_strike", [("CALL", 25700), ("PUT", 25550)])
def test_no_pick_beyond_one_strike_otm(cfg, side, otm_strike):
    assert picks(build_base(side, strike=otm_strike)) == []


@pytest.mark.parametrize("side", SIDES)
def test_no_pick_without_enough_history(cfg, side):
    assert picks(build_base(side, minutes=10)) == []  # needs 15 min of tape


@pytest.mark.parametrize("side", SIDES)
def test_no_pick_outside_window(cfg, side):
    cfg(base_depth_shadow_end_hm="10:10")
    assert picks(build_base(side)) == []


@pytest.mark.parametrize("side", SIDES)
def test_switch_off_records_nothing(cfg, side):
    cfg(base_depth_shadow_enabled=False)
    assert build_base(side) == []
    assert bds.status_summary(now=at(10, 21))["openFollowups"] == 0


@pytest.mark.parametrize("side", SIDES)
def test_dedupe_per_contract(cfg, side):
    assert len(picks(build_base(side))) == 1
    # Same contract, still at the base, 2 and 6 minutes later.
    assert picks(tape(at(10, 22, 5), side, 124.0, tier="ELITE")) == []
    depth(at(10, 26), side, buy=8000, sell=1000, oi=110000, volume=61000, opp_oi=190000)
    assert len(picks(tape(at(10, 26, 5), side, 124.0, tier="ELITE"))) == 1


@pytest.mark.parametrize("side", SIDES)
def test_followup_after_an_hour_real_move(cfg, side):
    [p] = picks(build_base(side))
    t0 = at(10, 20, 5)
    out = []
    for i in range(1, 62):
        px = 125.0 + min(i, 20) * 2.0 if i <= 30 else 140.0  # peak 165 (+32 %) at +20 min
        out += tape(t0 + timedelta(minutes=i), side, px)
    [f] = [r for r in out if r.get("kind") == "followup"]
    assert f["pickId"] == p["pickId"] and f["side"] == side
    assert f["bestPct"] == 32.0 and f["bestAfterMin"] == 20.0 and f["realMove"] is True
    assert f["chg15Pct"] == 24.0 and f["chg30Pct"] == 32.0 and f["chg60Pct"] == 12.0
    assert f["worstPct"] == 0.0 and f["truncated"] is False
    st = bds.status_summary(now=at(11, 25))
    assert st["openFollowups"] == 0 and st["today"]["followups"] == 1 and st["today"][f"real{side}"] == 1


@pytest.mark.parametrize("side", SIDES)
def test_followup_failed_base(cfg, side):
    build_base(side)
    out = []
    for i in range(1, 62):
        out += tape(at(10, 20, 5) + timedelta(minutes=i), side, 125.0 - min(i, 10) * 3.0)
    [f] = [r for r in out if r.get("kind") == "followup"]
    assert f["realMove"] is False and f["worstPct"] == -24.0 and f["bestPct"] == 0.0


@pytest.mark.parametrize("side", SIDES)
def test_followup_truncated_at_session_end(cfg, side):
    rows = build_base(side, start=(14, 40))  # pick 15:00:05
    assert len(picks(rows)) == 1
    out = []
    for i in range(1, 27):
        out += tape(at(15, 0, 5) + timedelta(minutes=i), side, 130.0)
    [f] = [r for r in out if r.get("kind") == "followup"]
    assert f["truncated"] is True and 24.0 <= f["minutesFollowed"] <= 25.0
    assert f["chg15Pct"] == 4.0 and f["chg60Pct"] is None


@pytest.mark.parametrize("side", SIDES)
def test_new_day_clears_state(cfg, side):
    build_base(side)
    assert bds.status_summary(now=at(10, 21))["openFollowups"] == 1
    nxt = DAY + timedelta(days=1)
    assert tape(at(10, 0, day=nxt), side, 130.0) == []
    st = bds.status_summary(now=at(10, 1, day=nxt))
    assert st["openFollowups"] == 0 and st["today"][f"picks{side}"] == 0 and st["contractsWithDepth"] == 0


def test_ce_and_pe_same_contract_book_independent(cfg):
    """A CALL pick and a PUT pick at the same time keep separate follow-ups."""
    assert len(picks(build_base("CALL"))) == 1
    bds._mins.pop(key("PUT"), None)
    assert len(picks(build_base("PUT", start=(10, 30)))) == 1
    st = bds.status_summary(now=at(10, 51))
    assert st["today"]["picksCALL"] == 1 and st["today"]["picksPUT"] == 1 and st["openFollowups"] == 2


def test_summarize_joins_picks_and_followups():
    flags_on = {"bookImbalanceHigh": True, "buySellFalling": False, "droppingHard": False, "oiBuilding": True}
    flags_off = {f: False for f in bds.FLAG_NAMES}
    ev = [
        {"event": bds.EVENT, "kind": "pick", "pickId": "a", "side": "CALL", "signalCount": 2, "flags": flags_on},
        {"event": bds.EVENT, "kind": "pick", "pickId": "b", "side": "PUT", "signalCount": 0, "flags": flags_off},
        {"event": bds.EVENT, "kind": "pick", "pickId": "c", "side": "PUT", "signalCount": 2, "flags": flags_on},
        {"event": bds.EVENT, "kind": "followup", "pickId": "a", "realMove": True},
        {"event": bds.EVENT, "kind": "followup", "pickId": "b", "realMove": False},
        {"event": "OTHER"},
    ]
    s = bds.summarize(ev)
    assert s["picks"] == 3 and s["followups"] == 2
    assert s["all"] == {"picks": 3, "followedUp": 2, "realMoves": 1, "realMovePct": 50.0}
    assert s["bySide"]["CALL"]["realMovePct"] == 100.0 and s["bySide"]["PUT"]["realMovePct"] == 0.0
    assert s["bySignalCount"]["2"] == {"picks": 2, "followedUp": 1, "realMoves": 1, "realMovePct": 100.0}
    assert s["byFlag"]["bookImbalanceHigh"]["on"]["picks"] == 2
    assert s["byFlag"]["bookImbalanceHigh"]["off"]["realMovePct"] == 0.0


def _hook_settings(tmp_path):
    return SimpleNamespace(trade_store_dir=str(tmp_path), radar_archive_dir="")


def test_tape_hook_writes_telemetry(tmp_path, monkeypatch):
    from app.services import radar_learning

    monkeypatch.setattr(radar_learning, "_telemetry_dir", lambda: tmp_path)
    row = {"event": bds.EVENT, "kind": "pick", "key": key("CALL")}
    with patch.object(bds, "observe_tape_batch", return_value=[row]):
        radar_learning._observe_base_depth_shadow(at(10, 20), "2026-12-18", [])
    p = radar_learning.shadow_base_depth_path("2026-12-18")
    assert p.name == "2026-12-18.shadow_base_depth.jsonl"
    assert json.loads(p.read_text().strip())["key"] == key("CALL")
    assert p in radar_learning.session_telemetry_paths("2026-12-18")


def test_tape_hook_swallows_errors(tmp_path, monkeypatch):
    from app.services import radar_learning

    monkeypatch.setattr(radar_learning, "_telemetry_dir", lambda: tmp_path)
    with patch.object(bds, "observe_tape_batch", side_effect=RuntimeError("boom")):
        radar_learning._observe_base_depth_shadow(at(10, 20), "2026-12-18", [])  # must not raise
    assert not radar_learning.shadow_base_depth_path("2026-12-18").exists()


def test_reader_falls_back_to_zip(tmp_path):
    from app.services import radar_learning

    s = _hook_settings(tmp_path)
    with patch("app.services.radar_learning.get_settings", return_value=s), patch(
        "app.services.radar_archive.get_settings", return_value=s
    ):
        from app.services.radar_archive import archive_path

        zp = archive_path("2026-12-18")
        zp.parent.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(zp, "w") as z:
            z.writestr("shadow_base_depth.jsonl", json.dumps({"event": bds.EVENT, "kind": "pick"}) + "\n")
        assert radar_learning.read_base_depth_shadow("2026-12-18") == [{"event": bds.EVENT, "kind": "pick"}]


@pytest.mark.parametrize("side", SIDES)
def test_depth_recorder_feeds_the_shadow(cfg, tmp_path, monkeypatch, side):
    import app.services.depth_recorder as dr
    import app.services.radar_learning as rl

    monkeypatch.setattr(rl, "_telemetry_dir", lambda: tmp_path)
    dr._watch.clear()
    contracts = [{"key": f"NIFTY:{s}:{k}", "symbol": "NIFTY", "side": s, "strike": float(k),
                  "atmStrike": 25600.0, "instrumentKey": f"NSE_FO|{s[0]}{k}"}
                 for k in (25550, 25600, 25650) for s in SIDES]
    dr.note_contracts(contracts, strikes_each_side=1)

    class _Client:
        async def get_full_quotes(self, keys):
            return {k: {"last_price": 100.0, "total_buy_quantity": 3000, "total_sell_quantity": 1000,
                        "oi": 5000, "volume": 100, "average_price": 99.0} for k in keys}

    try:
        assert asyncio.run(dr.sample_once(_Client(), None, now=at(10, 0))) == 6
        assert bds._depth_at(key(side, 25600), at(10, 0, 30).timestamp(), max_age=60) is not None
    finally:
        dr._watch.clear()


def test_health_and_api_expose_the_shadow(cfg, monkeypatch):
    from app.routers import ai, health

    st = health._base_depth_shadow_status(Settings())
    assert st["enabled"] is True and st["shadowOnly"] is True and st["depthRecorderOn"] is True
    assert st["thresholds"]["bookImbalanceMin"] == 0.672
    from app.services import radar_learning

    monkeypatch.setattr(radar_learning, "read_base_depth_shadow", lambda date: [
        {"event": bds.EVENT, "kind": "pick", "pickId": "a", "side": "PUT", "signalCount": 1,
         "flags": {"bookImbalanceHigh": True}},
    ])
    out = asyncio.run(ai.base_depth_shadow("2026-12-18"))
    assert out["shadowOnly"] is True and out["summary"]["picks"] == 1
    assert out["summary"]["bySide"]["PUT"]["picks"] == 1


# ------------------------------------------------------------------ day context (day type matters)

SNAPS = {"NIFTY": SimpleNamespace(symbol="NIFTY", dataAvailable=True, optionExpiry="2026-12-22")}
# Index sessions: (open, hi, lo, last). Trending up: +0.75 % from open, 86 % of the range.
UP_DAY = (25500.0, 25700.0, 25480.0, 25690.0)
CHOP_DAY = (25600.0, 25700.0, 25500.0, 25610.0)
DOWN_DAY = (25700.0, 25720.0, 25500.0, 25510.0)


@pytest.fixture
def day(monkeypatch):
    from app.engines import auto_trader, entry_day_adaptive, expiry_day_guards, index_tick_helpers

    holder = {"sess": UP_DAY, "type": "GOOD", "mode": "BULLISH RALLY", "expiry": False}
    monkeypatch.setattr(index_tick_helpers, "resolve_index_session", lambda symbol, snap=None: dict(
        zip(("open", "hi", "lo", "last"), holder["sess"])))
    monkeypatch.setattr(entry_day_adaptive, "resolve_entry_day_policy", lambda **kw: SimpleNamespace(
        day_type=holder["type"], day_mode=holder["mode"]))
    monkeypatch.setattr(auto_trader, "get_state", lambda: None)
    monkeypatch.setattr(expiry_day_guards, "is_symbol_expiry_day", lambda snap: holder["expiry"])
    return holder


@pytest.mark.parametrize("side,read", [("CALL", "trend_with"), ("PUT", "trend_against")])
def test_pick_carries_day_context_up_day(cfg, day, side, read):
    [p] = picks(build_base(side, snapshots=SNAPS))
    assert p["dayType"] == "GOOD" and p["dayMode"] == "BULLISH RALLY" and p["expiryDay"] is False
    assert p["indexRead"] == read
    sign = 1 if side == "CALL" else -1
    assert p["indexMoveFromOpenPct"] == pytest.approx(sign * 0.745, abs=1e-3)
    assert p["indexRangePct"] == pytest.approx(0.863, abs=1e-3)
    assert p["indexPosition"] == pytest.approx(0.955 if side == "CALL" else 0.045, abs=1e-3)
    st = bds.status_summary(now=at(10, 21))
    assert st["today"]["picksByDayType"] == {"GOOD": 1} and st["last"]["indexRead"] == read


@pytest.mark.parametrize("side,read", [("CALL", "trend_against"), ("PUT", "trend_with")])
def test_index_read_mirrors_on_down_day(cfg, day, side, read):
    day.update(sess=DOWN_DAY, type="GOOD", mode="BEARISH")
    [p] = picks(build_base(side, snapshots=SNAPS))
    assert p["indexRead"] == read


@pytest.mark.parametrize("side", SIDES)
def test_chop_and_expiry_context(cfg, day, side):
    day.update(sess=CHOP_DAY, type="CHOP", mode="CHOP DAY", expiry=True)
    [p] = picks(build_base(side, snapshots=SNAPS))
    assert p["indexRead"] == "chop" and p["dayType"] == "CHOP" and p["expiryDay"] is True
    assert bds.status_summary(now=at(10, 21))["today"]["picksExpiryDay"] == 1


@pytest.mark.parametrize("side", SIDES)
def test_followup_carries_day_context(cfg, day, side):
    day.update(type="WORST", mode="EXPIRY WORST", expiry=True)
    build_base(side, snapshots=SNAPS)
    out = []
    for i in range(1, 62):
        out += tape(at(10, 20, 5) + timedelta(minutes=i), side, 130.0)
    [f] = [r for r in out if r.get("kind") == "followup"]
    assert f["dayType"] == "WORST" and f["expiryDay"] is True and f["indexRead"] in ("trend_with", "trend_against")


@pytest.mark.parametrize("side", SIDES)
def test_pick_logged_without_snapshot_day_unknown(cfg, side):
    [p] = picks(build_base(side))  # no snapshots: depth pick still logged, day fields empty
    assert p["dayType"] is None and p["expiryDay"] is None and p["indexRead"] is None
    assert bds.status_summary(now=at(10, 21))["today"]["picksByDayType"] == {"unknown": 1}


@pytest.mark.parametrize("side", SIDES)
def test_day_policy_error_does_not_drop_the_pick(cfg, day, monkeypatch, side):
    from app.engines import entry_day_adaptive

    def boom(**kw):
        raise RuntimeError("policy down")

    monkeypatch.setattr(entry_day_adaptive, "resolve_entry_day_policy", boom)
    [p] = picks(build_base(side, snapshots=SNAPS))
    assert p["dayType"] is None and p["indexRead"] is not None


def test_summary_groups_by_day_type_expiry_and_read():
    def pick(i, side, dt, exp, read, sig):
        return {"event": bds.EVENT, "kind": "pick", "pickId": i, "side": side, "signalCount": sig,
                "flags": {}, "dayType": dt, "expiryDay": exp, "indexRead": read}

    ev = [
        pick("a", "CALL", "GOOD", False, "trend_with", 3),
        pick("b", "PUT", "GOOD", False, "trend_against", 0),
        pick("c", "PUT", "CHOP", True, "chop", 3),
        pick("d", "CALL", None, None, None, 1),
        {"event": bds.EVENT, "kind": "followup", "pickId": "a", "realMove": True},
        {"event": bds.EVENT, "kind": "followup", "pickId": "b", "realMove": False},
        {"event": bds.EVENT, "kind": "followup", "pickId": "c", "realMove": True},
    ]
    s = bds.summarize(ev)
    good = s["byDayType"]["GOOD"]
    assert good["picks"] == 2 and good["realMovePct"] == 50.0
    assert good["bySignalCount"]["3"]["realMovePct"] == 100.0 and good["bySignalCount"]["0"]["realMovePct"] == 0.0
    assert s["byDayType"]["unknown"]["picks"] == 1
    assert s["byExpiryDay"]["True"]["realMovePct"] == 100.0 and s["byExpiryDay"]["False"]["picks"] == 2
    assert set(s["byIndexRead"]) == {"trend_with", "trend_against", "chop", "unknown"}


def test_day_context_defaults():
    s = Settings()
    assert s.base_depth_shadow_trend_net_share_min == 0.55
    assert s.base_depth_shadow_trend_range_min_pct == 0.35


def test_tape_hook_passes_snapshots(tmp_path, monkeypatch):
    from app.services import radar_learning

    monkeypatch.setattr(radar_learning, "_telemetry_dir", lambda: tmp_path)
    seen = {}

    def fake(now, contracts, snapshots=None):
        seen["snaps"] = snapshots
        return []

    with patch.object(bds, "observe_tape_batch", side_effect=fake):
        radar_learning._observe_base_depth_shadow(at(10, 20), "2026-12-18", [], SNAPS)
    assert seen["snaps"] is SNAPS
