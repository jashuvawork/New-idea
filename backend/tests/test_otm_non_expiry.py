"""OTM entries on non-expiry days; ATM / ITM only for the index on its own expiry day.

Owner's policy Dec 18. Paired CALL + PUT cases (CALL OTM = above ATM, PUT OTM = below).
"""

from datetime import datetime
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest

from app.config import Settings
from app.engines import moneyness as mn
from app.models.schemas import MarketPhase, Side, SymbolSnapshot

IST = ZoneInfo("Asia/Kolkata")
TODAY = "2026-12-18"


def _snap(symbol="NIFTY", spot=25630.0, atm=25650.0, expiry="2026-12-22"):
    return SymbolSnapshot(
        symbol=symbol,
        timestamp=datetime(2026, 12, 18, 10, 2, tzinfo=IST),
        marketPhase=MarketPhase.LIVE_MARKET,
        dataAvailable=True,
        spot=spot,
        atmStrike=atm,
        optionExpiry=expiry,
    )


def _otm(side, steps, atm=25650.0, step=50.0):
    return atm + steps * step if side == Side.CALL else atm - steps * step


@pytest.fixture(autouse=True)
def _today():
    with patch("app.engines.expiry_day_guards._today_str", return_value=TODAY):
        yield


def _allows(side, strike, snap, settings=None):
    with patch("app.engines.moneyness.get_settings", return_value=settings or Settings()):
        return mn.atm_itm_entry_allows(side, strike, snap)


def test_defaults():
    s = Settings()
    assert s.otm_entry_non_expiry_enabled is True
    assert s.otm_entry_non_expiry_max_steps == 2


@pytest.mark.parametrize("side", [Side.CALL, Side.PUT])
def test_dec18_two_strikes_otm_allowed_on_non_expiry_day(side):
    # Dec 18: NIFTY ~25630 (ATM 25650), 25750 CE = 2 strikes OTM, NIFTY expiry Dec 22.
    ok, reason, meta = _allows(side, _otm(side, 2), _snap())
    assert (ok, reason) == (True, "ok")
    assert meta["moneyness"] == "OTM"
    assert meta["strikeStepsFromAtm"] == 2
    assert meta["otmNonExpiry"] is True


@pytest.mark.parametrize("side", [Side.CALL, Side.PUT])
def test_one_strike_from_atm_allowed(side):
    # 1 NIFTY step (50 pts) sits inside the 50-pt ATM tolerance → ATM, allowed as before.
    ok, _, meta = _allows(side, _otm(side, 1), _snap())
    assert ok is True
    assert meta["moneyness"] == "ATM"


@pytest.mark.parametrize("side", [Side.CALL, Side.PUT])
def test_too_deep_otm_still_blocked(side):
    ok, reason, meta = _allows(side, _otm(side, 3), _snap())
    assert ok is False
    assert reason == "moneyness_atm_itm_only"
    assert meta["otmNonExpiry"] == "too_deep_3_max_2"


@pytest.mark.parametrize("side", [Side.CALL, Side.PUT])
def test_expiry_index_on_expiry_day_atm_itm_only(side):
    snap = _snap(expiry=TODAY)
    ok, reason, meta = _allows(side, _otm(side, 2), snap)
    assert ok is False
    assert reason == "moneyness_atm_itm_only"
    assert meta["otmNonExpiry"] == "expiry_day_atm_itm_only"
    # ATM still trades on expiry; NIFTY ITM is blocked by the owner's NIFTY no-ITM rule.
    assert _allows(side, 25650.0, snap)[0] is True
    itm = 25550.0 if side == Side.CALL else 25750.0
    assert _allows(side, itm, snap)[:2] == (False, "moneyness_itm_blocked_nifty")
    # SENSEX ITM still trades on its expiry.
    sx = _snap("SENSEX", spot=83810.0, atm=83800.0, expiry=TODAY)
    sx_itm = 83600.0 if side == Side.CALL else 84000.0
    assert _allows(side, sx_itm, sx)[0] is True


@pytest.mark.parametrize("side", [Side.CALL, Side.PUT])
def test_other_index_on_its_non_expiry_day_may_go_otm(side):
    # Thursday SENSEX expiry: NIFTY (expiry next Tuesday) may still buy OTM, SENSEX may not.
    nifty = _snap(expiry="2026-12-22")
    sensex = _snap("SENSEX", spot=83810.0, atm=83800.0, expiry=TODAY)
    assert _allows(side, _otm(side, 2), nifty)[0] is True
    assert _allows(side, _otm(side, 2, atm=83800.0, step=100.0), sensex)[0] is False


@pytest.mark.parametrize("side", [Side.CALL, Side.PUT])
def test_sensex_non_expiry_uses_100_point_steps(side):
    snap = _snap("SENSEX", spot=83810.0, atm=83800.0, expiry="2026-12-24")
    assert _allows(side, _otm(side, 2, atm=83800.0, step=100.0), snap)[0] is True
    ok, reason, _ = _allows(side, _otm(side, 3, atm=83800.0, step=100.0), snap)
    assert (ok, reason) == (False, "moneyness_atm_itm_only")


@pytest.mark.parametrize("side", [Side.CALL, Side.PUT])
def test_unknown_expiry_treated_as_expiry(side):
    ok, reason, meta = _allows(side, _otm(side, 2), _snap(expiry=None))
    assert (ok, reason) == (False, "moneyness_atm_itm_only")
    assert meta["otmNonExpiry"] == "expiry_unknown"


@pytest.mark.parametrize("side", [Side.CALL, Side.PUT])
def test_switch_off_restores_atm_itm_only(side):
    s = Settings(otm_entry_non_expiry_enabled=False)
    ok, reason, meta = _allows(side, _otm(side, 2), _snap(), settings=s)
    assert (ok, reason) == (False, "moneyness_atm_itm_only")
    assert "otmNonExpiry" not in meta


@pytest.mark.parametrize("side", [Side.CALL, Side.PUT])
def test_max_steps_configurable(side):
    s = Settings(otm_entry_non_expiry_max_steps=3)
    assert _allows(side, _otm(side, 3), _snap(), settings=s)[0] is True
    assert _allows(side, _otm(side, 4), _snap(), settings=s)[0] is False


@pytest.mark.parametrize("side", [Side.CALL, Side.PUT])
def test_atm_and_itm_unchanged(side):
    snap = _snap()
    assert _allows(side, 25650.0, snap)[:2] == (True, "ok")
    itm = 25550.0 if side == Side.CALL else 25750.0
    # NIFTY ITM is blocked (owner's rule, Dec 20); with the block off it is unchanged.
    assert _allows(side, itm, snap)[:2] == (False, "moneyness_itm_blocked_nifty")
    off = Settings(itm_entry_blocked_symbols="")
    assert _allows(side, itm, snap, settings=off)[:2] == (True, "ok")
    assert "otmNonExpiry" not in _allows(side, itm, snap, settings=off)[2]
