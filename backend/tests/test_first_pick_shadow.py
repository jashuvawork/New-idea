"""First top pick of the day (paper only): paired CALL / PUT checks. Nothing here can order."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest

from app.engines import first_pick_shadow as fp
from app.engines import trade_selector
from app.engines.shadow_context import shadow_run, side_pause_ignored
from app.models.schemas import Side
from app.services import radar_learning as rl
from tests.mock_defaults import settings_mock

IST = ZoneInfo("Asia/Kolkata")
T0 = datetime(2026, 12, 30, 11, 0, tzinfo=IST)
SIDES = ["CALL", "PUT"]


@pytest.fixture(autouse=True)
def _fresh(tmp_path, monkeypatch):
    fp.reset_for_tests()
    monkeypatch.setattr(rl, "_telemetry_dir", lambda: tmp_path)
    yield
    fp.reset_for_tests()


def _pick(side, *, strike=25000.0, symbol="NIFTY", budget=10625.0, lot=65):
    return {"key": f"{symbol}:{side}:{strike:g}", "symbol": symbol, "side": side, "strike": strike,
            "premium": 60.0, "lotUnits": lot, "budgetInr": budget}


def _book(*sides):
    return fp.FirstPickBook(fp.FirstPickParams(sides=tuple(sides)))


def _run(book, side, prices, *, step=10, start=T0):
    key, rows = _pick(side)["key"], []
    for i, px in enumerate(prices):
        rows += book.observe(start + timedelta(seconds=step * (i + 1)), [{"key": key, "premium": px}])
    return rows


@pytest.mark.parametrize("side", SIDES)
def test_only_the_first_pick_of_the_day_counts(side):
    book = _book(side)
    assert len(book.note_pick(T0, _pick(side))) == 1
    assert book.note_pick(T0 + timedelta(minutes=5), _pick(side, strike=25100.0)) == []
    assert book.waiting_sides() == []
    assert book.note_pick(T0 + timedelta(days=1), _pick(side, strike=25100.0))[0]["key"].endswith("25100")


@pytest.mark.parametrize("side,other", [("CALL", "PUT"), ("PUT", "CALL")])
def test_only_followed_sides_are_taken(side, other):
    book = _book(side)
    assert book.note_pick(T0, _pick(other)) == []
    assert book.waiting_sides() == [side]


@pytest.mark.parametrize("side", SIDES)
def test_half_at_75_then_2x_and_all_at_50(side):
    book = _book(side)
    book.note_pick(T0, _pick(side))
    rows = _run(book, side, [60.0, 91.0, 106.0, 121.0])
    x = book.picks[side]
    assert x["fillPremium"] == 60.3 and x["lots"] == 2 and x["status"] == "closed"
    assert (x["plans"]["50"]["reason"], x["plans"]["50"]["resultPct"]) == ("target_50", 50.0)
    assert (x["plans"]["h75"]["reason"], x["plans"]["h75"]["resultPct"]) == ("target_2x", 87.5)
    gross = 0.875 * 60.3 * 130
    assert gross - 250 < x["plans"]["h75"]["pnlInr"] < gross - 60   # charges are taken off
    assert [r["status"] for r in rows] == ["open", "open", "open", "closed"]


@pytest.mark.parametrize("side", SIDES)
def test_stop_and_breakeven_stop_after_the_first_half(side):
    book = _book(side)
    book.note_pick(T0, _pick(side))
    _run(book, side, [60.0, 45.0])
    assert {t["reason"] for t in book.picks[side]["plans"].values()} == {"stop"}
    assert all(t["pnlInr"] < 0 for t in book.picks[side]["plans"].values())
    book = _book(side)
    book.note_pick(T0, _pick(side))
    _run(book, side, [60.0, 107.0, 60.0])
    t = book.picks[side]["plans"]["h75"]
    assert t["reason"] == "breakeven_stop" and 37.0 < t["resultPct"] <= 37.5


@pytest.mark.parametrize("side", SIDES)
def test_flat_at_1515_even_without_a_price(side):
    book = _book(side)
    start = T0.replace(hour=15, minute=5)
    book.note_pick(start, _pick(side))
    _run(book, side, [60.0, 66.0], start=start)
    book.observe(T0.replace(hour=15, minute=15), [])
    assert {t["reason"] for t in book.picks[side]["plans"].values()} == {"flat_15_15"}


@pytest.mark.parametrize("side", SIDES)
def test_unaffordable_and_missing_price_use_up_the_day(side):
    book = _book(side)
    book.note_pick(T0, _pick(side, budget=3000.0))
    _run(book, side, [60.0])
    assert book.picks[side]["status"] == "unaffordable" and book.waiting_sides() == []
    book = _book(side)
    book.note_pick(T0, _pick(side))
    book.observe(T0 + timedelta(seconds=10), [{"key": _pick(side)["key"], "premium": 60.0,
                                               "archivedTickFallback": True}])
    assert book.picks[side]["status"] == "picked"      # an old price is never a fill
    book.observe(T0 + timedelta(seconds=60), [])
    assert book.picks[side]["status"] == "no_price"


@pytest.mark.parametrize("side", SIDES)
def test_restart_keeps_the_days_pick_and_its_open_trade(side):
    s = settings_mock(first_pick_shadow_sides_csv=side)
    key = _pick(side)["key"]
    with patch("app.config.get_settings", return_value=s):
        fp._record(fp._today(T0).note_pick(T0, _pick(side)), T0)
        for sec, px in ((10, 60.0), (20, 107.0)):
            now = T0 + timedelta(seconds=sec)
            rl.record_first_pick_shadow("2026-12-30", fp.observe_tape_batch(now, [{"key": key, "premium": px}]), now)
        fp.reset_for_tests()
        assert not fp.want_scan(T0 + timedelta(minutes=2))        # already picked today
        x = fp._today(T0).picks[side]
        assert x["status"] == "open" and x["plans"]["h75"]["half"] and x["plans"]["50"]["done"]
        rows = fp.observe_tape_batch(T0 + timedelta(minutes=3), [{"key": key, "premium": 121.0}])
        assert rows[-1]["status"] == "closed"
        rl.record_first_pick_shadow("2026-12-30", rows, T0)
    out = fp.summarize(rl.read_first_pick_shadow("2026-12-30"))["picks"][side]
    assert out["status"] == "closed" and out["plans"]["h75"]["reason"] == "target_2x"


def test_scan_window_throttle_and_switch():
    s = settings_mock()
    with patch("app.config.get_settings", return_value=s):
        assert not fp.want_scan(T0.replace(hour=9, minute=59))
        assert not fp.want_scan(T0.replace(hour=15, minute=6))
        assert fp.want_scan(T0)
        assert not fp.want_scan(T0 + timedelta(seconds=s.first_pick_shadow_scan_seconds - 1))
        assert fp.want_scan(T0 + timedelta(seconds=s.first_pick_shadow_scan_seconds))
    with patch("app.config.get_settings", return_value=settings_mock(first_pick_shadow_enabled=False)):
        assert not fp.want_scan(T0 + timedelta(minutes=5))


def test_default_follows_puts_only():
    assert fp.params_from_settings(settings_mock()).sides == ("PUT",)


# ---------------------------------------------------------------- the pause stays in force


@pytest.mark.parametrize("paused,allowed", [("PUT", "CALL"), ("CALL", "PUT")])
def test_paused_side_is_ranked_only_inside_this_paper_scan(paused, allowed):
    s = settings_mock(entry_sides_csv=allowed)
    cands = [SimpleNamespace(symbol="NIFTY", side=Side(x), strike=25000.0) for x in SIDES]
    pick = lambda: [c.side.value for c in trade_selector._exclude_paused_side_candidates(cands, s)]  # noqa: E731
    with patch.object(trade_selector, "_record_selector_gate_rejection", lambda *a, **k: None):
        assert pick() == [allowed]
        with shadow_run():
            assert pick() == [allowed]                # other shadows keep the pause
        with shadow_run(ignore_side_pause=True):
            assert pick() == SIDES
        assert pick() == [allowed] and not side_pause_ignored()


@pytest.mark.parametrize("paused,allowed", [("PUT", "CALL"), ("CALL", "PUT")])
def test_order_time_pause_ignores_the_paper_scan(paused, allowed):
    from app.engines.entry_side_pause import entry_side_paused

    with shadow_run(ignore_side_pause=True):
        assert entry_side_paused(paused, settings_mock(entry_sides_csv=allowed))


def _scan(best, s, *, ftv=True, open_ok=True, confirm_block=False):
    with patch("app.config.get_settings", return_value=s), patch(
        "app.engines.trade_selector.find_best_entry", return_value=best) as sel, patch(
        "app.engines.auto_trader._is_ranked_ftv_candidate", return_value=ftv), patch(
        "app.engines.open_setup_guards.validate_open_setup_entry", return_value=(open_ok, "", "")), patch(
        "app.engines.open_side_confirmation.open_side_confirmation", return_value=(confirm_block, "", "")), patch(
        "app.engines.early_window_shadow._pick_from_candidate",
        side_effect=lambda b: _pick(b.side.value)):
        asyncio.run(fp.scan_live({"NIFTY": object()}, SimpleNamespace(), None, now=T0))
        return sel, dict(fp._today(T0).picks)


@pytest.mark.parametrize("side,other", [("CALL", "PUT"), ("PUT", "CALL")])
def test_scan_takes_the_top_pick_only_on_a_followed_side(side, other):
    s = settings_mock(first_pick_shadow_sides_csv=side)
    top = lambda x: SimpleNamespace(symbol="NIFTY", side=Side(x), strike=25000.0)  # noqa: E731
    sel, picks = _scan(top(side), s)
    assert sel.call_count == 1 and picks[side]["status"] == "picked"
    for best, kw in ((None, {}), (top(other), {}), (top(side), {"ftv": False}),
                     (top(side), {"open_ok": False}), (top(side), {"confirm_block": True})):
        fp.reset_for_tests()
        rl.shadow_first_pick_path("2026-12-30").unlink(missing_ok=True)
        assert _scan(best, s, **kw)[1] == {}


def test_scan_never_raises():
    with patch("app.config.get_settings", return_value=settings_mock()), patch.object(
        fp, "scan_pick", side_effect=RuntimeError("boom")):
        asyncio.run(fp.scan_live({}, SimpleNamespace(), None, now=T0))


def test_module_has_no_order_path():
    import inspect

    src = inspect.getsource(fp)
    assert "order_executor import" not in src and "place_order" not in src and "open_paper" not in src


def test_rows_reach_the_daily_archive_and_are_purged():
    rl.record_first_pick_shadow("2026-12-30", [{"event": fp.EVENT, "side": "PUT", "pickedAt": T0.isoformat()}], T0)
    assert rl.shadow_first_pick_path("2026-12-30") in rl.session_telemetry_paths("2026-12-30")
    assert "2026-12-30.shadow_first_pick.jsonl" in rl.purge_session_telemetry("2026-12-30")


@pytest.mark.parametrize("side,other", [("CALL", "PUT"), ("PUT", "CALL")])
def test_real_selector_drops_the_paused_side_live_but_ranks_it_on_paper(tmp_path, side, other):
    from app.config import Settings
    from app.models.schemas import AutoTraderState
    from tests.test_selector_drop_logging import _cand

    s = Settings(trade_store_dir=str(tmp_path), entry_sides_csv=other, first_pick_shadow_sides_csv=side)
    cand, seen, rows = _cand(Side(side)), [], []
    kept = trade_selector._exclude_paused_side_candidates

    def spy(cands, settings):
        out = kept(cands, settings)
        seen.append([c.side.value for c in out])
        return out

    with patch.object(trade_selector, "get_settings", return_value=s), patch.object(
        trade_selector, "_explosion_candidates", return_value=[cand]), patch.object(
        trade_selector, "_exclude_paused_side_candidates", spy), patch.object(
        trade_selector, "_record_selector_gate_rejection", lambda *a, **k: rows.append(a)):
        snaps = {cand.symbol: cand.snap}
        assert trade_selector.find_best_entry(snaps, AutoTraderState()) is None
        with shadow_run(ignore_side_pause=True):
            trade_selector.find_best_entry(snaps, AutoTraderState())
    assert seen == [[], [side]]
