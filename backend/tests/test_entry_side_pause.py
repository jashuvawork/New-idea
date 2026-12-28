"""entry_sides_csv: pause new entries on one side (CE / PE alike); exits untouched."""
import asyncio
from types import SimpleNamespace

import pytest

from app.config import Settings
from app.engines import entry_side_pause as esp
from app.models.schemas import Side
from tests.mock_defaults import settings_mock


def _s(csv):
    return SimpleNamespace(entry_sides_csv=csv)


def test_production_default_is_calls_only():
    assert Settings().entry_sides_csv == "CALL"
    assert esp.allowed_entry_sides(settings_mock()) == ("CALL",)
    assert esp.entry_sides_summary(settings_mock())["paused"] == ["PUT"]


@pytest.mark.parametrize(
    "csv, paused_side, open_side",
    [("CALL", "PUT", "CALL"), ("PUT", "CALL", "PUT")],
)
def test_one_side_paused_other_side_open(csv, paused_side, open_side):
    """Mirror: "CALL" pauses PUT entries exactly as "PUT" pauses CALL entries."""
    assert esp.entry_side_paused(paused_side, _s(csv)) == (True, f"entry_side_paused_{paused_side.lower()}")
    assert esp.entry_side_paused(Side(paused_side), _s(csv))[0] is True
    assert esp.entry_side_paused(open_side, _s(csv)) == (False, "")


@pytest.mark.parametrize("csv", ["CALL,PUT", " put , call ", "", None, "   ", "FOO"])
@pytest.mark.parametrize("side", ["CALL", "PUT"])
def test_both_sides_open_when_both_listed_or_unset(csv, side):
    assert esp.entry_side_paused(side, _s(csv)) == (False, "")


def test_unknown_side_never_paused():
    assert esp.entry_side_paused("FUT", _s("CALL")) == (False, "")


@pytest.mark.parametrize("paused_side", ["CALL", "PUT"])
def test_selector_drops_paused_side_before_ranking_and_logs_it(paused_side, monkeypatch):
    import app.engines.trade_selector as ts

    logged = []
    monkeypatch.setattr(ts, "_record_selector_gate_rejection", lambda c, reason, **k: logged.append((c.side, reason, k.get("stage"))))
    other = "PUT" if paused_side == "CALL" else "CALL"
    cands = [SimpleNamespace(side=Side(paused_side)), SimpleNamespace(side=Side(other))]
    kept = ts._exclude_paused_side_candidates(cands, _s(other))
    assert [c.side.value for c in kept] == [other]
    assert logged == [(Side(paused_side), f"entry_side_paused_{paused_side.lower()}", "SELECTOR_FILTER")]


@pytest.mark.parametrize("paused_side", ["CALL", "PUT"])
def test_broker_buy_refuses_paused_side_and_sends_nothing(paused_side, monkeypatch):
    import app.services.order_executor as oe
    from app.services.upstox import UpstoxError

    other = "PUT" if paused_side == "CALL" else "CALL"
    monkeypatch.setattr(esp, "allowed_entry_sides", lambda settings=None: (other,))
    sent = []
    client = SimpleNamespace(place_order=lambda payload: sent.append(payload))
    snap = SimpleNamespace(symbol="NIFTY")
    with pytest.raises(UpstoxError, match=f"entry_side_paused_{paused_side.lower()}"):
        asyncio.run(oe.place_entry_order(client, snap, 25000.0, Side(paused_side), 1))
    assert sent == []


@pytest.mark.parametrize("paused_side", ["CALL", "PUT"])
def test_open_from_candidate_refuses_paused_side(paused_side, monkeypatch):
    import app.engines.auto_trader as at

    other = "PUT" if paused_side == "CALL" else "CALL"
    monkeypatch.setattr(esp, "allowed_entry_sides", lambda settings=None: (other,))
    monkeypatch.setattr("app.engines.capital_allocator.entry_symbol_allowed", lambda *a, **k: (True, "ok"))
    cand = SimpleNamespace(symbol="NIFTY", side=Side(paused_side), strike=25000.0, snap=None)
    ok, reason = asyncio.run(at._open_from_candidate(cand, SimpleNamespace()))
    assert (ok, reason) == (False, f"entry_side_paused_{paused_side.lower()}")


def test_deployment_status_shows_entry_sides():
    from app.routers.health import _entry_sides_flag

    flag = _entry_sides_flag(settings_mock())
    assert flag["allowed"] == ["CALL"] and flag["paused"] == ["PUT"]
