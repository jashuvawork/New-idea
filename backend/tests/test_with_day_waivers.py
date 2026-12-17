"""With-the-day waivers: chase + premium-fade blocks step aside when the index agrees with the
trade. Paired CE + PE tests (mirrored by construction)."""

from datetime import datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from app.config import Settings
from app.engines import index_tick_helpers
from app.engines import with_day_waivers as wd
from app.engines.with_day_waivers import (
    with_day_chase_waiver,
    with_day_premium_fade_waiver,
    with_day_waivers_summary,
)
from app.engines.winner_entry_guards import premium_fading_blocks_entry
from app.models.schemas import Side

IST = ZoneInfo("Asia/Kolkata")
AT_11 = datetime(2026, 12, 16, 11, 0, tzinfo=IST)
AT_14 = datetime(2026, 12, 16, 14, 0, tzinfo=IST)
AT_0955 = datetime(2026, 12, 16, 9, 55, tzinfo=IST)
SNAP = SimpleNamespace(symbol="NIFTY", spot=0.0, spotChart=None)
CHASE = "elite_chase_past_local_base_window"
# Explosion-lane chase checks: waived only on GOOD / ELITE days (Dec 17, owner's call).
EXPLOSION_CHASE = (
    "explosion_post_peak_chase",
    "explosion_post_peak_chase_session",
    "explosion_session_trough_late_chase_55%",
    "explosion_extended_chase_local_70%",
)
OLD_REASONS = (
    "explosion_post_peak_chase,explosion_session_trough_late_chase,"
    "explosion_extended_chase_local,elite_explosive_chase_local,"
    "elite_chase_past_local_base_window,elite_fvq_chase_above_ceiling"
)


@pytest.fixture(autouse=True)
def _reset():
    wd.reset_with_day_waivers_state()
    yield
    wd.reset_with_day_waivers_state()


@pytest.fixture
def session(monkeypatch):
    holder = {}
    monkeypatch.setattr(index_tick_helpers, "resolve_index_session", lambda symbol, snap=None: dict(holder))

    def set_session(open_, hi, lo, last):
        holder.clear()
        holder.update({"open": open_, "hi": hi, "lo": lo, "last": last})

    return set_session


@pytest.fixture(autouse=True)
def momentum(monkeypatch):
    """5-minute index move (raw, + = index up). Default flat (0.0) passes both sides."""
    holder = {"net": 0.0}

    def fake(symbol, seconds, **_kw):
        if holder["net"] is None:
            return None
        return {"netPct": holder["net"], "fromSecondsAgo": float(seconds), "ageSeconds": 0.5}

    monkeypatch.setattr(index_tick_helpers, "index_net_move_pct", fake)

    def set_net(net):
        holder["net"] = net

    return set_net


@pytest.fixture
def day_type(monkeypatch):
    """Session day type the waiver reads (WORST | CHOP | NORMAL | GOOD | ELITE, '' = unknown)."""
    holder = {"dt": "WORST"}
    monkeypatch.setattr(wd, "session_day_type", lambda symbol, snap, settings=None: holder["dt"])

    def set_day_type(dt):
        holder["dt"] = dt

    return set_day_type


def _s(**kw):
    return Settings(**kw)


# Range 25800–26000, open 25900. CALL early: last 25950 -> pos 0.75, +0.19 % from open.
CALL_EARLY = (25900.0, 26000.0, 25800.0, 25950.0)
PUT_EARLY = (25900.0, 26000.0, 25800.0, 25850.0)      # mirror: pos 0.75, +0.19 % (down)
# Index already far from open in the trade's direction: CALL last 25990 (+0.35 %, pos 0.95).
CALL_LATE = (25900.0, 26000.0, 25800.0, 25990.0)
PUT_LATE = (25900.0, 26000.0, 25800.0, 25810.0)
# Mid-range (with-day gate would block): CALL pos 0.40 / PUT mirror.
CALL_MID = (25900.0, 26000.0, 25800.0, 25880.0)
PUT_MID = (25900.0, 26000.0, 25800.0, 25920.0)
# Strongly with the day (fade waiver bar 0.80): CALL pos 0.90 / PUT mirror.
CALL_HIGH = (25900.0, 26000.0, 25800.0, 25980.0)
PUT_LOW = (25900.0, 26000.0, 25800.0, 25820.0)


def test_defaults():
    s = _s()
    assert s.with_day_chase_waiver_enabled is True
    assert s.with_day_chase_waiver_min_position == 0.70
    assert (s.with_day_chase_waiver_min_index_move_pct, s.with_day_chase_waiver_max_index_move_pct) == (0.0, 0.30)
    assert (s.with_day_chase_waiver_start_hm, s.with_day_chase_waiver_end_hm) == ("10:00", "13:30")
    assert s.with_day_fade_waiver_enabled is True
    assert s.with_day_fade_waiver_min_position == 0.80
    assert (s.with_day_fade_waiver_start_hm, s.with_day_fade_waiver_end_hm) == ("10:00", "15:05")
    assert s.with_day_fade_waiver_sides_csv == "CALL"


@pytest.mark.parametrize("side,sess", [(Side.CALL, CALL_EARLY), (Side.PUT, PUT_EARLY)])
def test_chase_waived_when_with_day_and_early(session, side, sess):
    session(*sess)
    ok, meta = with_day_chase_waiver("NIFTY", side, SNAP, reason=CHASE, settings=_s(), now=AT_11)
    assert ok is True
    assert meta["positionInDirection"] == pytest.approx(0.75)
    assert meta["indexMoveFromOpenPct"] == pytest.approx(0.193, abs=1e-3)
    assert with_day_waivers_summary(_s(), now=AT_11)["chase"]["waivedToday"] == 1


@pytest.mark.parametrize("side,sess", [(Side.CALL, CALL_LATE), (Side.PUT, PUT_LATE)])
def test_chase_kept_when_index_already_moved(session, side, sess):
    session(*sess)
    ok, meta = with_day_chase_waiver("NIFTY", side, SNAP, reason=CHASE, settings=_s(), now=AT_11)
    assert ok is False
    assert meta["indexMoveFromOpenPct"] >= 0.30


@pytest.mark.parametrize("side,sess", [(Side.CALL, CALL_MID), (Side.PUT, PUT_MID)])
def test_chase_kept_when_not_with_day(session, side, sess):
    session(*sess)
    ok, _ = with_day_chase_waiver("NIFTY", side, SNAP, reason=CHASE, settings=_s(), now=AT_11)
    assert ok is False


@pytest.mark.parametrize("side,sess", [(Side.CALL, CALL_EARLY), (Side.PUT, PUT_EARLY)])
def test_chase_kept_when_index_against_open(session, side, sess):
    # Same position but the index is on the wrong side of today's open for this trade.
    open_, hi, lo, last = sess
    flipped_open = last + (60.0 if side == Side.CALL else -60.0)
    session(flipped_open, hi, lo, last)
    ok, meta = with_day_chase_waiver("NIFTY", side, SNAP, reason=CHASE, settings=_s(), now=AT_11)
    assert ok is False
    assert meta["indexMoveFromOpenPct"] < 0


@pytest.mark.parametrize("side,sess", [(Side.CALL, CALL_EARLY), (Side.PUT, PUT_EARLY)])
@pytest.mark.parametrize("now", [AT_0955, AT_14])
def test_chase_kept_outside_window(session, side, sess, now):
    session(*sess)
    ok, _ = with_day_chase_waiver("NIFTY", side, SNAP, reason=CHASE, settings=_s(), now=now)
    assert ok is False


@pytest.mark.parametrize("side,sess", [(Side.CALL, CALL_EARLY), (Side.PUT, PUT_EARLY)])
@pytest.mark.parametrize(
    "reason",
    ["chase_blocked", "explosion_session_rip_fall_entry", "exhausted_post_peak_reentry", "chop_live_extended_chase_pad_14%"],
)
def test_unlisted_chase_reasons_never_waived(session, side, sess, reason):
    session(*sess)
    ok, _ = with_day_chase_waiver("NIFTY", side, SNAP, reason=reason, settings=_s(), now=AT_11)
    assert ok is False


@pytest.mark.parametrize("side,sess", [(Side.CALL, CALL_EARLY), (Side.PUT, PUT_EARLY)])
@pytest.mark.parametrize(
    "reason",
    [
        "elite_explosive_chase_local_42pct",
        "elite_chase_past_local_base_window",
        "elite_call_chase_past_local_base_window",
        "elite_put_chase_past_local_base_window",
        "elite_fvq_chase_above_ceiling",
    ],
)
def test_listed_chase_reasons_waived(session, side, sess, reason):
    session(*sess)
    ok, _ = with_day_chase_waiver("NIFTY", side, SNAP, reason=reason, settings=_s(), now=AT_11)
    assert ok is True


def test_default_reasons_are_elite_only():
    reasons = [r.strip() for r in _s().with_day_chase_waiver_reasons_csv.split(",") if r.strip()]
    assert reasons and all(r.startswith("elite_") for r in reasons)
    assert "elite_call_chase_past_local_base_window" in reasons
    assert "elite_put_chase_past_local_base_window" in reasons


def test_explosion_lane_defaults():
    s = _s()
    reasons = [r.strip() for r in s.with_day_chase_waiver_explosion_reasons_csv.split(",") if r.strip()]
    assert reasons == [
        "explosion_post_peak_chase",
        "explosion_session_trough_late_chase",
        "explosion_extended_chase_local",
    ]
    assert s.with_day_chase_waiver_explosion_day_types_csv == "GOOD,ELITE"


@pytest.mark.parametrize("side,sess", [(Side.CALL, CALL_EARLY), (Side.PUT, PUT_EARLY)])
@pytest.mark.parametrize("reason", EXPLOSION_CHASE)
@pytest.mark.parametrize("dt", ["GOOD", "ELITE"])
def test_explosion_chase_waived_on_good_days(session, momentum, day_type, side, sess, reason, dt):
    # Trend / good day + the same with-the-day early pick: explosion chase checks step aside too.
    session(*sess)
    momentum(WITH[side])
    day_type(dt)
    ok, meta = with_day_chase_waiver("NIFTY", side, SNAP, reason=reason, settings=_s(), now=AT_11)
    assert ok is True
    assert meta["lane"] == "explosion" and meta["dayType"] == dt
    assert with_day_waivers_summary(_s(), now=AT_11)["chase"]["waivedToday"] == 1


@pytest.mark.parametrize("side,sess", [(Side.CALL, CALL_EARLY), (Side.PUT, PUT_EARLY)])
@pytest.mark.parametrize("reason", EXPLOSION_CHASE)
@pytest.mark.parametrize("dt", ["WORST", "CHOP", "NORMAL", ""])
def test_explosion_chase_kept_off_good_days(session, momentum, day_type, side, sess, reason, dt):
    # WORST / CHOP / NORMAL / unknown day: explosion checks still block, elite checks still waive.
    session(*sess)
    momentum(WITH[side])
    day_type(dt)
    ok, meta = with_day_chase_waiver("NIFTY", side, SNAP, reason=reason, settings=_s(), now=AT_11)
    assert ok is False
    assert meta["lane"] == "explosion" and meta["dayTypeHeld"] is True
    ok, meta = with_day_chase_waiver("NIFTY", side, SNAP, reason=CHASE, settings=_s(), now=AT_11)
    assert ok is True and meta["lane"] == "elite" and "dayType" not in meta
    summary = with_day_waivers_summary(_s(), now=AT_11)["chase"]
    assert summary["waivedToday"] == 1
    assert summary["explosionHeldByDayTypeToday"] == 1
    assert summary["lastExplosionHeldByDayType"]["waivedReason"] == reason


@pytest.mark.parametrize("side", [Side.CALL, Side.PUT])
def test_dec17_worst_day_post_peak_chase_stays_blocked(session, momentum, day_type, side):
    # Dec 17: NIFTY 25600 CE bought at 190.2 after a +57 % run, waived on
    # explosion_post_peak_chase_session on a WORST day. Under this rule it stays blocked (PE mirror).
    session(*(CALL_EARLY if side == Side.CALL else PUT_EARLY))
    momentum(WITH[side])
    day_type("WORST")
    ok, _ = with_day_chase_waiver(
        "NIFTY", side, SNAP, reason="explosion_post_peak_chase_session", settings=_s(), now=AT_11,
    )
    assert ok is False


@pytest.mark.parametrize("side,sess", [(Side.CALL, CALL_LATE), (Side.PUT, PUT_LATE)])
def test_good_day_explosion_still_needs_with_day_checks(session, momentum, day_type, side, sess):
    # A good day does not replace the waiver's own checks: index already moved ≥0.30 % → blocked,
    # and the day type is never read.
    session(*sess)
    day_type("ELITE")
    ok, meta = with_day_chase_waiver(
        "NIFTY", side, SNAP, reason="explosion_post_peak_chase", settings=_s(), now=AT_11,
    )
    assert ok is False and "dayType" not in meta


@pytest.mark.parametrize("side,sess", [(Side.CALL, CALL_EARLY), (Side.PUT, PUT_EARLY)])
def test_good_day_explosion_still_needs_momentum(session, momentum, day_type, side, sess):
    session(*sess)
    momentum(AGAINST[side])
    day_type("GOOD")
    ok, meta = with_day_chase_waiver(
        "NIFTY", side, SNAP, reason="explosion_session_trough_late_chase_55%", settings=_s(), now=AT_11,
    )
    assert ok is False and "dayType" not in meta


@pytest.mark.parametrize("side,sess", [(Side.CALL, CALL_EARLY), (Side.PUT, PUT_EARLY)])
@pytest.mark.parametrize("reason", EXPLOSION_CHASE)
def test_explosion_lane_off_when_reasons_empty(session, momentum, day_type, side, sess, reason):
    # Empty explosion list = elite only on every day (the first Option A).
    session(*sess)
    day_type("ELITE")
    ok, meta = with_day_chase_waiver(
        "NIFTY", side, SNAP, reason=reason,
        settings=_s(with_day_chase_waiver_explosion_reasons_csv=""), now=AT_11,
    )
    assert ok is False and meta == {}


@pytest.mark.parametrize("side,sess", [(Side.CALL, CALL_EARLY), (Side.PUT, PUT_EARLY)])
@pytest.mark.parametrize(
    "csv,dt,expected",
    [("", "ELITE", False), ("GOOD", "ELITE", False), ("GOOD", "GOOD", True), ("good, normal", "NORMAL", True)],
)
def test_explosion_day_types_setting(session, momentum, day_type, side, sess, csv, dt, expected):
    session(*sess)
    day_type(dt)
    ok, _ = with_day_chase_waiver(
        "NIFTY", side, SNAP, reason="explosion_post_peak_chase",
        settings=_s(with_day_chase_waiver_explosion_day_types_csv=csv), now=AT_11,
    )
    assert ok is expected


def test_summary_shows_explosion_lane():
    chase = with_day_waivers_summary(_s(), now=AT_11)["chase"]
    assert chase["explosionDayTypes"] == ["ELITE", "GOOD"]
    assert "explosion_post_peak_chase" in chase["explosionReasons"]
    assert chase["explosionHeldByDayTypeToday"] == 0


def test_session_day_type_reads_entry_day_policy(monkeypatch):
    from app.engines import entry_day_adaptive

    seen = {}

    def fake_policy(**kw):
        seen.update(kw)
        return SimpleNamespace(day_type="good")

    monkeypatch.setattr(entry_day_adaptive, "resolve_entry_day_policy", fake_policy)
    assert wd.session_day_type("NIFTY", SNAP, settings=_s()) == "GOOD"
    assert set(seen["snapshots"]) == {"NIFTY"}
    assert seen["state"] is not None


def test_session_day_type_fails_closed(monkeypatch):
    from app.engines import entry_day_adaptive

    def boom(**_kw):
        raise RuntimeError("no snapshot")

    monkeypatch.setattr(entry_day_adaptive, "resolve_entry_day_policy", boom)
    assert wd.session_day_type("NIFTY", SNAP, settings=_s()) == ""


@pytest.mark.parametrize("side,sess", [(Side.CALL, CALL_EARLY), (Side.PUT, PUT_EARLY)])
@pytest.mark.parametrize("reason", EXPLOSION_CHASE)
def test_explosion_chase_waivable_when_listed(session, side, sess, reason):
    # Restoring the old reason list brings the explosion waivers back (config only).
    session(*sess)
    ok, _ = with_day_chase_waiver(
        "NIFTY", side, SNAP, reason=reason, settings=_s(with_day_chase_waiver_reasons_csv=OLD_REASONS), now=AT_11,
    )
    assert ok is True


@pytest.mark.parametrize("side,sess", [(Side.CALL, CALL_EARLY), (Side.PUT, PUT_EARLY)])
def test_chase_waiver_switch_off(session, side, sess):
    session(*sess)
    ok, _ = with_day_chase_waiver(
        "NIFTY", side, SNAP, reason=CHASE, settings=_s(with_day_chase_waiver_enabled=False), now=AT_11,
    )
    assert ok is False


# --- momentum check (index not moving against the trade over the last 5 minutes) -----------
# Raw index move: + = index up. CALL wants >= 0, PUT mirror wants <= 0.
WITH = {Side.CALL: 0.05, Side.PUT: -0.05}
AGAINST = {Side.CALL: -0.02, Side.PUT: 0.02}


def test_momentum_defaults():
    s = _s()
    assert s.with_day_chase_waiver_momentum_enabled is True
    assert s.with_day_chase_waiver_momentum_seconds == 300.0
    assert s.with_day_chase_waiver_min_index_momentum_pct == 0.0


@pytest.mark.parametrize("side,sess", [(Side.CALL, CALL_EARLY), (Side.PUT, PUT_EARLY)])
def test_chase_waived_when_index_moving_with_trade(session, momentum, side, sess):
    session(*sess)
    momentum(WITH[side])
    ok, meta = with_day_chase_waiver("NIFTY", side, SNAP, reason=CHASE, settings=_s(), now=AT_11)
    assert ok is True
    assert meta["indexMomentumPct"] == pytest.approx(0.05)
    assert meta["momentumSeconds"] == 300.0


@pytest.mark.parametrize("side,sess", [(Side.CALL, CALL_EARLY), (Side.PUT, PUT_EARLY)])
def test_chase_waived_when_index_flat(session, momentum, side, sess):
    session(*sess)
    momentum(0.0)
    ok, meta = with_day_chase_waiver("NIFTY", side, SNAP, reason=CHASE, settings=_s(), now=AT_11)
    assert ok is True
    assert meta["indexMomentumPct"] == pytest.approx(0.0)


@pytest.mark.parametrize("side,sess", [(Side.CALL, CALL_EARLY), (Side.PUT, PUT_EARLY)])
def test_chase_kept_when_index_moving_against(session, momentum, side, sess):
    session(*sess)
    momentum(AGAINST[side])
    ok, meta = with_day_chase_waiver("NIFTY", side, SNAP, reason=CHASE, settings=_s(), now=AT_11)
    assert ok is False
    assert meta["indexMomentumPct"] == pytest.approx(-0.02)
    assert with_day_waivers_summary(_s(), now=AT_11)["chase"]["waivedToday"] == 0


@pytest.mark.parametrize("side,sess", [(Side.CALL, CALL_EARLY), (Side.PUT, PUT_EARLY)])
def test_chase_kept_when_momentum_unknown(session, momentum, side, sess):
    """No 5-minute index read (restart < 5 min ago, stale feed) -> fail closed."""
    session(*sess)
    momentum(None)
    ok, meta = with_day_chase_waiver("NIFTY", side, SNAP, reason=CHASE, settings=_s(), now=AT_11)
    assert ok is False
    assert meta["momentumUnknown"] is True
    assert meta["indexMomentumPct"] is None


@pytest.mark.parametrize("side,sess", [(Side.CALL, CALL_EARLY), (Side.PUT, PUT_EARLY)])
def test_momentum_switch_off_restores_previous_waiver(session, momentum, side, sess):
    session(*sess)
    momentum(AGAINST[side])
    ok, meta = with_day_chase_waiver(
        "NIFTY", side, SNAP, reason=CHASE, settings=_s(with_day_chase_waiver_momentum_enabled=False), now=AT_11,
    )
    assert ok is True
    assert "indexMomentumPct" not in meta


@pytest.mark.parametrize("side,sess", [(Side.CALL, CALL_EARLY), (Side.PUT, PUT_EARLY)])
def test_momentum_min_threshold(session, momentum, side, sess):
    session(*sess)
    st = _s(with_day_chase_waiver_min_index_momentum_pct=0.04)
    momentum(WITH[side] * 0.6)   # 0.03 % with the trade: below a 0.04 floor
    assert with_day_chase_waiver("NIFTY", side, SNAP, reason=CHASE, settings=st, now=AT_11)[0] is False
    momentum(WITH[side])         # 0.05 % with the trade
    assert with_day_chase_waiver("NIFTY", side, SNAP, reason=CHASE, settings=st, now=AT_11)[0] is True


@pytest.mark.parametrize("side,sess", [(Side.CALL, CALL_EARLY), (Side.PUT, PUT_EARLY)])
def test_momentum_not_checked_when_position_fails(session, momentum, side, sess):
    """Momentum only tightens: a pick the old rule rejects stays rejected without a momentum read."""
    calls = []
    monkey_net = index_tick_helpers.index_net_move_pct

    def spy(symbol, seconds, **kw):
        calls.append(symbol)
        return monkey_net(symbol, seconds, **kw)

    index_tick_helpers.index_net_move_pct = spy
    try:
        session(*(CALL_MID if side == Side.CALL else PUT_MID))
        momentum(WITH[side])
        assert with_day_chase_waiver("NIFTY", side, SNAP, reason=CHASE, settings=_s(), now=AT_11)[0] is False
    finally:
        index_tick_helpers.index_net_move_pct = monkey_net
    assert calls == []


def test_fade_waiver_ignores_momentum(session, momentum):
    session(*CALL_HIGH)
    momentum(AGAINST[Side.CALL])
    ok, _ = with_day_premium_fade_waiver("SENSEX", Side.CALL, SNAP, settings=_s(), now=AT_14)
    assert ok is True


def test_summary_shows_momentum(momentum):
    momentum(0.07)
    out = with_day_waivers_summary(_s(), now=AT_11)["chase"]["momentum"]
    assert out["enabled"] is True and out["seconds"] == 300.0 and out["minIndexMomentumPct"] == 0.0
    assert out["indexMoveNow"]["NIFTY"]["netPct"] == pytest.approx(0.07)
    assert set(out["indexMoveNow"]) == {"NIFTY", "SENSEX"}


def test_chase_waiver_fails_closed_without_open(session):
    session(0.0, 26000.0, 25800.0, 25950.0)
    ok, _ = with_day_chase_waiver("NIFTY", Side.CALL, SNAP, reason=CHASE, settings=_s(), now=AT_11)
    assert ok is False


def test_chase_waiver_other_symbols_untouched(session):
    session(*CALL_EARLY)
    ok, _ = with_day_chase_waiver("BANKNIFTY", Side.CALL, SNAP, reason=CHASE, settings=_s(), now=AT_11)
    assert ok is False


# The PUT path is still mirrored; these logic tests run with both sides switched on.
BOTH_SIDES = dict(with_day_fade_waiver_sides_csv="CALL,PUT")


@pytest.mark.parametrize("side,sess", [(Side.CALL, CALL_HIGH), (Side.PUT, PUT_LOW)])
def test_fade_waived_when_strongly_with_day(session, side, sess):
    session(*sess)
    ok, meta = with_day_premium_fade_waiver("SENSEX", side, SNAP, settings=_s(**BOTH_SIDES), now=AT_14)
    assert ok is True
    assert meta["positionInDirection"] == pytest.approx(0.90)


def test_fade_waiver_default_call_only_ce(session):
    """Default (CALL only): a strongly-with-the-day CALL still gets the fade waiver."""
    session(*CALL_HIGH)
    ok, meta = with_day_premium_fade_waiver("SENSEX", Side.CALL, SNAP, settings=_s(), now=AT_14)
    assert ok is True
    assert meta["positionInDirection"] == pytest.approx(0.90)


def test_fade_waiver_default_call_only_pe(session):
    """Default (CALL only): the PUT mirror at the same position keeps its premium-fade block."""
    session(*PUT_LOW)
    ok, meta = with_day_premium_fade_waiver("SENSEX", Side.PUT, SNAP, settings=_s(), now=AT_14)
    assert ok is False
    assert meta == {}


@pytest.mark.parametrize("sides,call_ok,put_ok", [
    ("CALL", True, False),
    ("PUT", False, True),
    ("CALL,PUT", True, True),
    ("call, put", True, True),
    ("", False, False),
])
def test_fade_waiver_sides_setting(session, sides, call_ok, put_ok):
    st = _s(with_day_fade_waiver_sides_csv=sides)
    session(*CALL_HIGH)
    assert with_day_premium_fade_waiver("NIFTY", Side.CALL, SNAP, settings=st, now=AT_14)[0] is call_ok
    session(*PUT_LOW)
    assert with_day_premium_fade_waiver("NIFTY", Side.PUT, SNAP, settings=st, now=AT_14)[0] is put_ok


def test_fade_waiver_summary_shows_sides():
    assert with_day_waivers_summary(_s(), now=AT_11)["premiumFade"]["sides"] == ["CALL"]
    both = with_day_waivers_summary(_s(**BOTH_SIDES), now=AT_11)["premiumFade"]["sides"]
    assert both == ["CALL", "PUT"]


@pytest.mark.parametrize("side,sess", [(Side.CALL, CALL_EARLY), (Side.PUT, PUT_EARLY)])
def test_fade_kept_below_080(session, side, sess):
    session(*sess)  # position 0.75
    ok, _ = with_day_premium_fade_waiver("SENSEX", side, SNAP, settings=_s(**BOTH_SIDES), now=AT_14)
    assert ok is False


@pytest.mark.parametrize("side,sess", [(Side.CALL, CALL_HIGH), (Side.PUT, PUT_LOW)])
def test_fade_kept_after_entry_cutoff_and_switch_off(session, side, sess):
    session(*sess)
    late = datetime(2026, 12, 16, 15, 6, tzinfo=IST)
    assert with_day_premium_fade_waiver("NIFTY", side, SNAP, settings=_s(**BOTH_SIDES), now=late)[0] is False
    assert with_day_premium_fade_waiver(
        "NIFTY", side, SNAP, settings=_s(with_day_fade_waiver_enabled=False, **BOTH_SIDES), now=AT_14,
    )[0] is False


@pytest.mark.parametrize(
    "mom3,mom5,direction,score,reason",
    [
        (-0.5, -0.4, "BEARISH", 50.0, "premium_fading_at_execution"),
        (0.05, -0.2, "BEARISH", 50.0, "premium_chart_fading"),
        (-0.3, 0.1, "NEUTRAL", 95.0, "premium_fading_high_score"),
    ],
)
def test_premium_fading_guard_respects_bypass(mom3, mom5, direction, score, reason):
    kw = dict(
        trade_score=score, premium_momentum_3s=mom3, premium_momentum_5s=mom5, premium_direction=direction,
    )
    blocked, why = premium_fading_blocks_entry(**kw)
    assert (blocked, why) == (True, reason)
    blocked, why = premium_fading_blocks_entry(**kw, with_day_fade_bypass=True)
    assert blocked is False
    assert why == f"with_day_fade_waived_{reason}"


def test_premium_not_fading_untouched_by_bypass():
    blocked, why = premium_fading_blocks_entry(
        trade_score=50.0, premium_momentum_3s=0.4, premium_momentum_5s=0.6,
        premium_direction="BULLISH", with_day_fade_bypass=True,
    )
    assert (blocked, why) == (False, "ok")
