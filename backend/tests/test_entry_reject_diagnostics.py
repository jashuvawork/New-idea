"""Entry-reject diagnostics (logging only): funnel report survives the 16:00 finalize,
the explosion-entry check keeps its own reason, and chase rejects record their base anchor.
CALL and PUT paired."""

from __future__ import annotations

import zipfile
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest

from app.engines import explosion_entry_guards as g
from app.services.radar_archive import archive_path, record_top_radars
from app.services.radar_learning import build_funnel_report, funnel_path, record_funnel_gate_block
from tests.test_radar_learning import _alert, _patch_settings, _settings, _snap

IST = ZoneInfo("Asia/Kolkata")


@pytest.mark.parametrize("side,strike", [("CALL", 75100.0), ("PUT", 74900.0)])
def test_funnel_report_reads_archived_events_after_finalize(tmp_path, side, strike):
    settings = _settings(tmp_path)
    start = datetime(2026, 9, 9, 12, 30, tzinfo=IST)
    with _patch_settings(settings):
        record_top_radars(
            {"SENSEX": _snap(alerts=[{**_alert(), "side": side, "strike": strike}])},
            now=start - timedelta(hours=3),
            source="rest_snapshot",
        )
        assert record_funnel_gate_block("SENSEX", side, strike, "explosion_extended_chase_local_192%", now=start)
        path = funnel_path("2026-09-09")
        data = path.read_bytes()
        path.unlink()  # what the finalize purge does
        zp = archive_path("2026-09-09")
        with zipfile.ZipFile(zp, "a") as z:
            z.writestr("funnel_events.jsonl", data)
        with patch("app.services.trade_store.get_day_detail", return_value={"trades": []}):
            report = build_funnel_report("2026-09-09")
    row = next(r for r in report["rows"] if r["key"] == f"SENSEX:{side}:{int(strike)}")
    assert row["blocked"] is True
    assert "explosion_extended_chase_local_192%" in row["blockers"]


def _event(side: str, premium: float = 30.0):
    return SimpleNamespace(symbol="NIFTY", strike=25350.0, side=side, premium=premium)


@pytest.mark.parametrize("side", ["CALL", "PUT"])
def test_chase_anchor_records_recent_window_low(side):
    with (
        patch.object(g, "trustworthy_local_base_move", return_value=0.0),
        patch.object(g, "_recent_local_base_move", return_value=200.0),
        patch.object(g, "effective_local_base_move_pct", return_value=200.0),
        patch("app.engines.explosion_detector.local_base_premium", return_value=10.0),
        patch("app.engines.expiry_cycle_local_base.resolve_local_base_window_seconds", return_value=1800),
    ):
        a = g.explain_effective_local_base(_event(side), None)
    assert a == {"source": "recent_window_low", "premium": 30.0, "movePct": 200.0,
                 "windowSeconds": 1800, "basePremium": 10.0}


@pytest.mark.parametrize("side", ["CALL", "PUT"])
def test_chase_anchor_records_ict_pad(side):
    with (
        patch.object(g, "trustworthy_local_base_move", return_value=50.0),
        patch.object(g, "effective_local_base_move_pct", return_value=50.0),
    ):
        a = g.explain_effective_local_base(_event(side), SimpleNamespace())
    assert a["source"] == "ict_pad" and a["basePremium"] == 20.0 and a["movePct"] == 50.0


def test_chase_anchor_never_raises():
    with patch.object(g, "effective_local_base_move_pct", side_effect=RuntimeError("boom")):
        assert g.explain_effective_local_base(_event("CALL"), None)["source"] == "error"


def test_selector_keeps_explosion_entry_reason_and_chase_anchor():
    import inspect

    from app.engines import trade_selector

    src = inspect.getsource(trade_selector)
    assert "passed, entry_reason = check_explosion_entry(" in src
    assert 'f"explosion_entry_check_failed:{entry_reason}"' in src
    assert '"chaseAnchor": explain_effective_local_base(event, ict)' in src
