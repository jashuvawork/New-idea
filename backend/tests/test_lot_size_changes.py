"""Exchange lot size change on a date: SENSEX 20 up to the Dec 31 2026 expiry, 25 from January 2027."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from app.config import get_settings
from app.engines import capital_allocator as ca
from app.models.schemas import Side, SymbolSnapshot
from app.services import order_executor, upstox

LAST_OLD, FIRST_NEW = "2026-12-31", "2027-01-01"


@pytest.fixture(autouse=True)
def _clean():
    upstox._contract_lots.clear()
    yield
    upstox._contract_lots.clear()


def _on(day):
    return patch.object(ca, "_today_ist", return_value=day)


@pytest.mark.parametrize("day,lot", [("2026-12-24", 20), (LAST_OLD, 20), (FIRST_NEW, 25), ("2027-01-07", 25), ("2027-06-24", 25)])
def test_sensex_lot_by_day(day, lot):
    with _on(day):
        assert ca.lot_multiplier("SENSEX") == lot
        assert ca.lot_multiplier("sensex") == lot
        assert ca.get_lot_sizes()["SENSEX"] == lot
        assert (ca.lot_multiplier("NIFTY"), ca.lot_multiplier("BANKNIFTY")) == (65, 30)


def test_setting_already_moved_to_25_does_not_break_the_old_contract():
    object.__setattr__(get_settings(), "lot_size_sensex", 25)
    with _on(LAST_OLD):
        assert ca.lot_multiplier("SENSEX") == 20
    with _on(FIRST_NEW):
        assert ca.lot_multiplier("SENSEX") == 25


def test_a_lot_set_by_hand_wins():
    object.__setattr__(get_settings(), "lot_size_sensex", 30)
    with _on(FIRST_NEW):
        assert ca.lot_multiplier("SENSEX") == 30


@pytest.mark.parametrize("csv", ["", "nonsense", "SENSEX:20>0:2027-01-01", None])
def test_no_or_bad_change_keeps_the_setting(csv):
    object.__setattr__(get_settings(), "lot_size_changes_csv", csv)
    with _on(FIRST_NEW):
        assert ca.lot_multiplier("SENSEX") == 20


def test_two_changes_apply_in_order():
    object.__setattr__(get_settings(), "lot_size_changes_csv", "SENSEX:25>30:2027-07-01, SENSEX:20>25:2027-01-01")
    for day, lot in ((LAST_OLD, 20), (FIRST_NEW, 25), ("2027-07-01", 30)):
        with _on(day):
            assert ca.lot_multiplier("SENSEX") == lot


@pytest.mark.parametrize("day,cost", [(LAST_OLD, 8_000.0), (FIRST_NEW, 10_000.0)])
def test_budget_uses_the_lot_of_the_day(day, cost):
    with _on(day):
        assert ca.lot_multiplier("SENSEX") * 400.0 == cost
        assert ca.one_lot_unit_cost_inr("SENSEX", 400.0) == cost
        trade = SimpleNamespace(symbol="SENSEX", lots=2, entryPremium=400.0, currentPremium=390.0)
        assert ca.trade_exposure_inr(trade) == 2 * cost


@pytest.mark.parametrize("side", [Side.CALL, Side.PUT])
@pytest.mark.parametrize("day,qty", [(LAST_OLD, 40), (FIRST_NEW, 50)])
def test_order_quantity_is_a_multiple_of_the_contract_lot(side, day, qty):
    snap = SymbolSnapshot.model_construct(symbol="SENSEX", optionExpiry="2027-01-07", heatmap=[])
    client = AsyncMock()
    client.place_order.return_value = {"order_id": "X1"}
    with _on(day), patch.object(order_executor, "_instrument_from_heatmap", return_value="BSE_FO|1"), \
            patch("app.engines.entry_side_pause.entry_side_paused", return_value=(False, "")):
        out = asyncio.run(order_executor.place_entry_order(client, snap, 82000.0, side, 2))
    assert out["quantity"] == qty and client.place_order.call_args.args[0]["quantity"] == qty


def _contracts(*rows):
    return [{"expiry": e, "lot_size": n} for e, n in rows]


def _load(rows, today):
    client = upstox.UpstoxClient.__new__(upstox.UpstoxClient)
    client.settings = get_settings()
    client.underlying_instrument_key = AsyncMock(return_value="BSE_INDEX|SENSEX")
    client._get = AsyncMock(return_value=rows)

    class _Now(upstox.datetime):
        @classmethod
        def now(cls, tz=None):
            return cls.fromisoformat(today + "T10:00:00+05:30")

    with patch.object(upstox, "_cache_get", return_value=None), patch.object(upstox, "_cache_set"), \
            patch.object(upstox, "datetime", _Now):
        return asyncio.run(client.get_option_expiries("SENSEX"))


def test_broker_lots_are_kept_per_expiry_and_compared():
    rows = _contracts(("2027-01-07", 25), (LAST_OLD, 20), (LAST_OLD, 20), ("2027-01-14", 25))
    assert _load(rows, LAST_OLD) == [LAST_OLD, "2027-01-07", "2027-01-14"]
    for day in (LAST_OLD, FIRST_NEW):
        with _on(day):
            meta = ca.get_lot_sizes_meta()
            assert meta["contractLotSizes"] == {"SENSEX": {LAST_OLD: 20, "2027-01-07": 25, "2027-01-14": 25}}
            assert meta["lotSizeMismatch"] == []


def test_a_wrong_lot_is_reported():
    _load(_contracts((LAST_OLD, 20), ("2027-01-07", 20)), LAST_OLD)
    with _on(FIRST_NEW):
        assert ca.get_lot_sizes_meta()["lotSizeMismatch"] == ["SENSEX 2027-01-07: contract lot 20, bot uses 25"]


def test_contracts_without_a_lot_still_give_the_expiries():
    rows = [{"expiry": LAST_OLD}, {"expiry": "2027-01-07", "lot_size": "x"}]
    assert _load(rows, LAST_OLD) == [LAST_OLD, "2027-01-07"]
    assert upstox.contract_lot_sizes() == {}
