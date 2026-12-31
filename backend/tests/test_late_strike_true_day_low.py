"""Dec 23 SENSEX 83000 CE: a strike that ran while OTM must keep its true day low.

The entry scan skips OTM strikes. The 83000 CE ran ₹114→₹230 while OTM, joined the
scan near the money at ~₹230 and started its session low there — a +127% chase read
as a fresh +12% base and was bought at the day high (never green, −₹2,436). It also
stamped the radar top alert's base (₹564.8, another strike) as its own.

CE and PE mirrored.
"""

from types import SimpleNamespace
from unittest.mock import patch

import pytest

from app.engines import explosion_detector as ed
from app.engines.auto_trader import top_explosion_base_for_contract
from app.engines.explosion_entry_guards import session_trough_late_chase_blocked
from app.models.schemas import Side
from tests.mock_defaults import settings_mock


def _row(strike: float, *, ce: float, pe: float) -> dict:
    return {
        "strike_price": strike,
        "call_options": {"ltp": ce, "volume": 50_000},
        "put_options": {"ltp": pe, "volume": 50_000},
    }


@pytest.fixture
def scan_env():
    ed.reset_detector_state_for_tests()
    s = settings_mock()
    # On by default since Dec 31 (owner); settings_mock copies Settings(), so no override.
    assert s.explosion_track_unscanned_day_extremes_enabled is True
    with patch("app.config.get_settings", return_value=s), patch(
        "app.engines.explosion_entry_guards.get_settings", return_value=s,
    ), patch(
        "app.engines.session_timing.in_open_premium_window", return_value=False,
    ), patch.object(ed, "post_open_cutoff_reached", return_value=True):
        yield s
    ed.reset_detector_state_for_tests()


def _scan(symbol: str, chain: list[dict], spot: float, atm: float) -> None:
    ed.scan_chain_explosions(symbol, chain, spot=spot, atm=atm, expiry_day=False)


# --- CE: rally lifts an OTM call into the money --------------------------------------

def test_ce_otm_run_keeps_true_day_low_when_strike_joins(scan_env):
    # Morning: SENSEX 82300 — 83000 CE is 7 strikes OTM at its ₹114 low (skipped).
    _scan("SENSEX", [_row(82300, ce=300.0, pe=280.0), _row(83000, ce=114.0, pe=760.0)],
          spot=82300.0, atm=82300.0)
    assert ed.get_session_low_premium("SENSEX", 83000.0, Side.CALL) == 0.0  # not scanned
    # Rally: SENSEX 83000 — the CE joins the scan near the money at ₹230.
    _scan("SENSEX", [_row(83000, ce=230.0, pe=240.0)], spot=83000.0, atm=83000.0)
    assert ed.get_session_low_premium("SENSEX", 83000.0, Side.CALL) == pytest.approx(114.0)
    assert ed.get_session_low_premium_post_open("SENSEX", 83000.0, Side.CALL) == pytest.approx(114.0)
    move = ed.session_low_relative_move_pct("SENSEX", 83000.0, Side.CALL, 259.3)
    assert move == pytest.approx((259.3 - 114.0) / 114.0 * 100.0)


def test_ce_late_joined_strike_now_reads_as_session_trough_chase(scan_env):
    _scan("SENSEX", [_row(83000, ce=114.0, pe=760.0)], spot=82300.0, atm=82300.0)
    _scan("SENSEX", [_row(83000, ce=230.0, pe=240.0)], spot=83000.0, atm=83000.0)
    ev = SimpleNamespace(symbol="SENSEX", side=Side.CALL, strike=83000.0, premium=259.3)
    blocked, reason = session_trough_late_chase_blocked(ev, settings=scan_env, alert={})
    assert blocked
    assert reason.startswith("explosion_session_trough_late_chase_")


def test_ce_setting_off_keeps_legacy_join_price_low(scan_env):
    scan_env.explosion_track_unscanned_day_extremes_enabled = False
    _scan("SENSEX", [_row(83000, ce=114.0, pe=760.0)], spot=82300.0, atm=82300.0)
    _scan("SENSEX", [_row(83000, ce=230.0, pe=240.0)], spot=83000.0, atm=83000.0)
    assert ed.get_session_low_premium("SENSEX", 83000.0, Side.CALL) == pytest.approx(230.0)
    ev = SimpleNamespace(symbol="SENSEX", side=Side.CALL, strike=83000.0, premium=259.3)
    blocked, _ = session_trough_late_chase_blocked(ev, settings=scan_env, alert={})
    assert not blocked


# --- PE mirror: slide lifts an OTM put into the money ---------------------------------

def test_pe_otm_run_keeps_true_day_low_when_strike_joins(scan_env):
    # Morning: SENSEX 83000 — 82300 PE is 7 strikes OTM at its ₹95 low (skipped).
    _scan("SENSEX", [_row(83000, ce=240.0, pe=230.0), _row(82300, ce=760.0, pe=95.0)],
          spot=83000.0, atm=83000.0)
    assert ed.get_session_low_premium("SENSEX", 82300.0, Side.PUT) == 0.0
    # Slide: SENSEX 82300 — the PE joins near the money at ₹200.
    _scan("SENSEX", [_row(82300, ce=260.0, pe=200.0)], spot=82300.0, atm=82300.0)
    assert ed.get_session_low_premium("SENSEX", 82300.0, Side.PUT) == pytest.approx(95.0)
    assert ed.get_session_low_premium_post_open("SENSEX", 82300.0, Side.PUT) == pytest.approx(95.0)


def test_pe_late_joined_strike_now_reads_as_session_trough_chase(scan_env):
    _scan("SENSEX", [_row(82300, ce=760.0, pe=95.0)], spot=83000.0, atm=83000.0)
    _scan("SENSEX", [_row(82300, ce=260.0, pe=200.0)], spot=82300.0, atm=82300.0)
    ev = SimpleNamespace(symbol="SENSEX", side=Side.PUT, strike=82300.0, premium=215.0)
    blocked, reason = session_trough_late_chase_blocked(ev, settings=scan_env, alert={})
    assert blocked
    assert reason.startswith("explosion_session_trough_late_chase_")


def test_pe_setting_off_keeps_legacy_join_price_low(scan_env):
    scan_env.explosion_track_unscanned_day_extremes_enabled = False
    _scan("SENSEX", [_row(82300, ce=760.0, pe=95.0)], spot=83000.0, atm=83000.0)
    _scan("SENSEX", [_row(82300, ce=260.0, pe=200.0)], spot=82300.0, atm=82300.0)
    assert ed.get_session_low_premium("SENSEX", 82300.0, Side.PUT) == pytest.approx(200.0)


# --- Guards on the remembered extremes ------------------------------------------------

def test_micro_premium_is_not_remembered(scan_env):
    floor = ed.session_move_min_baseline(scan_env)
    _scan("SENSEX", [_row(83000, ce=floor * 0.5, pe=760.0)], spot=82300.0, atm=82300.0)
    assert ed._cached_day_extremes("SENSEX", 83000.0, Side.CALL) == (0.0, 0.0)


def test_strike_that_stayed_flat_while_otm_is_unchanged(scan_env):
    # OTM at ₹225 then joins at ₹230: no hidden run, so the low stays near the join.
    _scan("SENSEX", [_row(83000, ce=225.0, pe=760.0)], spot=82300.0, atm=82300.0)
    _scan("SENSEX", [_row(83000, ce=230.0, pe=240.0)], spot=83000.0, atm=83000.0)
    assert ed.get_session_low_premium("SENSEX", 83000.0, Side.CALL) == pytest.approx(225.0)
    ev = SimpleNamespace(symbol="SENSEX", side=Side.CALL, strike=83000.0, premium=240.0)
    blocked, _ = session_trough_late_chase_blocked(ev, settings=scan_env, alert={})
    assert not blocked


# --- Top-alert base: same contract only -----------------------------------------------

def _snap(top: dict) -> SimpleNamespace:
    return SimpleNamespace(symbol="SENSEX", topExplosion=top)


@pytest.fixture
def base_env():
    s = settings_mock()
    with patch("app.engines.auto_trader.get_settings", return_value=s):
        yield s


@pytest.mark.parametrize("side,strike", [(Side.CALL, 83000.0), (Side.PUT, 82300.0)])
def test_top_alert_base_used_for_same_contract(base_env, side, strike):
    snap = _snap({"symbol": "SENSEX", "side": side.value, "strike": strike, "ictBasePremium": 120.0})
    assert top_explosion_base_for_contract(snap, side, strike) == pytest.approx(120.0)
    assert top_explosion_base_for_contract(snap, side.value, strike) == pytest.approx(120.0)


@pytest.mark.parametrize("side,strike,other", [
    (Side.CALL, 83000.0, 82400.0),
    (Side.PUT, 82300.0, 82900.0),
])
def test_top_alert_base_of_another_strike_is_not_borrowed(base_env, side, strike, other):
    snap = _snap({"symbol": "SENSEX", "side": side.value, "strike": other, "ictBasePremium": 564.8})
    assert top_explosion_base_for_contract(snap, side, strike) == 0.0


@pytest.mark.parametrize("side,opposite,strike", [
    (Side.CALL, Side.PUT, 83000.0),
    (Side.PUT, Side.CALL, 82300.0),
])
def test_top_alert_base_of_opposite_side_is_not_borrowed(base_env, side, opposite, strike):
    snap = _snap({"symbol": "SENSEX", "side": opposite.value, "strike": strike, "ictBasePremium": 300.0})
    assert top_explosion_base_for_contract(snap, side, strike) == 0.0


def test_top_alert_base_of_another_symbol_is_not_borrowed(base_env):
    snap = _snap({"symbol": "NIFTY", "side": "CALL", "strike": 83000.0, "ictBasePremium": 50.0})
    assert top_explosion_base_for_contract(snap, Side.CALL, 83000.0) == 0.0


def test_top_alert_base_setting_off_or_no_strike_keeps_legacy(base_env):
    snap = _snap({"symbol": "SENSEX", "side": "CALL", "strike": 82400.0, "ictBasePremium": 564.8})
    assert top_explosion_base_for_contract(snap, Side.CALL, None) == pytest.approx(564.8)
    base_env.top_alert_base_same_contract_only = False
    assert top_explosion_base_for_contract(snap, Side.CALL, 83000.0) == pytest.approx(564.8)


def test_top_alert_missing_or_bad_base(base_env):
    assert top_explosion_base_for_contract(_snap({}), Side.CALL, 83000.0) == 0.0
    snap = _snap({"side": "CALL", "strike": 83000.0, "ictBasePremium": "bad"})
    assert top_explosion_base_for_contract(snap, Side.CALL, 83000.0) == 0.0


def test_defaults_day_low_tracking_on_same_contract_base_on():
    """Owner, Dec 31: "Turn it on" / "Don't switch it off". Only the owner may switch it off."""
    from pathlib import Path

    from app.config import Settings

    s = Settings()
    assert s.explosion_track_unscanned_day_extremes_enabled is True
    assert s.top_alert_base_same_contract_only is True
    template = (Path(__file__).resolve().parents[2] / "deploy" / "env.production.template").read_text()
    assert "EXPLOSION_TRACK_UNSCANNED_DAY_EXTREMES_ENABLED" not in template  # no env override


# --- Dec 31 NIFTY 25350 CE: 48 -> 118 while out of the money, bought near the top ------

# (index, premium) as the rally ran; the strike joins the scan at the last two steps.
_DEC31 = [(25100.0, 47.9), (25120.0, 52.4), (25150.0, 63.0), (25170.0, 68.4), (25190.0, 82.0),
          (25215.0, 102.8), (25232.0, 111.1), (25234.0, 117.5)]


@pytest.mark.parametrize("side,strike", [(Side.CALL, 25350.0), (Side.PUT, 25150.0)])
def test_dec31_run_while_otm_is_blocked_as_a_chase(scan_env, side, strike):
    """CE as it happened; PE mirrored around 25,250 (index slides, the put doubles)."""
    for spot, prem in _DEC31:
        px = spot if side is Side.CALL else 50500.0 - spot
        row = _row(strike, ce=prem if side is Side.CALL else 300.0, pe=prem if side is Side.PUT else 300.0)
        _scan("NIFTY", [row], spot=px, atm=round(px / 50) * 50.0)
    cached_low = ed._cached_day_extremes("NIFTY", strike, side)[0]
    low = ed.get_session_low_premium_post_open("NIFTY", strike, side)
    assert low == pytest.approx(47.9) and cached_low == pytest.approx(47.9)
    ev = SimpleNamespace(symbol="NIFTY", side=side, strike=strike, premium=117.5)
    blocked, reason = session_trough_late_chase_blocked(
        ev, settings=scan_env, alert={"ictFirstLift": True, "strikeStepsFromAtm": 2, "causalGrade": "A"},
        ranking={"grade": "A"},
    )
    assert blocked and reason == "explosion_session_trough_late_chase_145%"
