"""Owner's rule (Dec 20): NIFTY in-the-money strikes (2+ steps in) are never bought.

Same rule for CALL and PUT. SENSEX is unchanged. Nov 2 - Dec 18 (10:00-15:05):
NIFTY ITM 2/8 won (-Rs 70.3k), NIFTY ATM 12/16 (+Rs 1.07L), SENSEX ITM 3/4.
"""

from __future__ import annotations

from datetime import datetime
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest

from app.config import Settings
from app.models.schemas import Breadth, MarketPhase, Side, SymbolSnapshot

IST = ZoneInfo("Asia/Kolkata")
SIDES = [Side.CALL, Side.PUT]


def _snap(symbol="NIFTY", spot=25630.0, atm=25650.0):
    return SymbolSnapshot(
        symbol=symbol, timestamp=datetime.now(IST), marketPhase=MarketPhase.LIVE_MARKET,
        dataAvailable=True, spot=spot, atmStrike=atm, optionExpiry="2026-12-22",
        breadth=Breadth(score=50, bias="NEUTRAL", aligned=False),
    )


def _allows(side, strike, snap, settings=None):
    from app.engines.moneyness import atm_itm_entry_allows

    with patch("app.engines.moneyness.get_settings", return_value=settings or Settings()):
        return atm_itm_entry_allows(side, strike, snap)


def _itm(side, steps, atm=25650.0, step=50.0):
    return atm - steps * step if side == Side.CALL else atm + steps * step


@pytest.mark.parametrize("side", SIDES)
@pytest.mark.parametrize("steps", [2, 3, 5])
def test_nifty_itm_blocked(side, steps):
    ok, reason, meta = _allows(side, _itm(side, steps), _snap())
    assert ok is False
    assert reason == "moneyness_itm_blocked_nifty"
    assert meta["moneyness"] == "ITM" and meta["itmEntryBlockedSymbol"] is True


@pytest.mark.parametrize("side", SIDES)
@pytest.mark.parametrize("steps", [0, 1])
def test_nifty_atm_and_one_step_still_allowed(side, steps):
    ok, reason, meta = _allows(side, _itm(side, steps), _snap())
    assert ok is True and meta["moneyness"] == "ATM"


@pytest.mark.parametrize("side", SIDES)
def test_sensex_itm_unchanged(side):
    sx = _snap("SENSEX", spot=83810.0, atm=83800.0)
    ok, _reason, meta = _allows(side, _itm(side, 3, atm=83800.0, step=100.0), sx)
    assert ok is True and meta["moneyness"] == "ITM"


@pytest.mark.parametrize("side", SIDES)
def test_setting_controls_symbols(side):
    off = Settings(itm_entry_blocked_symbols="")
    assert _allows(side, _itm(side, 3), _snap(), settings=off)[0] is True
    both = Settings(itm_entry_blocked_symbols="NIFTY, SENSEX")
    sx = _snap("SENSEX", spot=83810.0, atm=83800.0)
    assert _allows(side, _itm(side, 3, atm=83800.0, step=100.0), sx, settings=both)[0] is False

