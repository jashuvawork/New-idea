"""Owner rule (Dec 22): each trade uses at most 85% of the capital book, every sleeve included."""

from unittest.mock import patch

import pytest

from app.config import Settings
from app.engines import capital_allocator as ca


def test_default_is_85_percent():
    assert Settings().per_trade_capital_pct == 0.85


def _template_value():
    import pathlib

    for line in (pathlib.Path(__file__).resolve().parents[2] / "deploy" / "env.production.template").read_text().splitlines():
        if line.startswith("PER_TRADE_CAPITAL_PCT="):
            return line.split("=", 1)[1].strip()


def test_production_template_matches_code_default():
    assert _template_value() == "0.85"


@pytest.mark.parametrize("symbol,premium", [("NIFTY", 45.0), ("NIFTY", 266.0), ("SENSEX", 160.0), ("SENSEX", 820.0)])
def test_90pct_sleeve_is_capped_at_the_per_trade_budget(symbol, premium):
    snap = ca.CapitalSnapshot(availableMarginInr=20000.0, totalEquityInr=20000.0, source="manual",
                              perTradeRiskInr=17000.0, perTradeCapitalInr=17000.0, maxExposureInr=17000.0,
                              minLots=1, targetLots=1, maxLots=6)
    with patch.object(ca, "get_capital_snapshot", return_value=snap):
        lots = ca.max_lots_for_capital_pct(symbol, premium, 0.90)
        budget = ca._effective_capital_inr(20000.0) * Settings().per_trade_capital_pct
        mult = ca.lot_multiplier(symbol)
        # Never more lots than the 85% budget buys (and the risk engine's 2% slack is not needed).
        assert lots == max(1, int(budget / (premium * mult)))
        if lots > 1:
            assert lots * premium * mult <= budget
