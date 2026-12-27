"""Daily finalize runs before the 16:00 IST automatic server stop (owner, Dec 27).

Finalize moves to 15:40 and seals the day's telemetry: post-market rows written between
15:40 and 16:00 (the phase is POST_MARKET until 16:00) must not start a second, partial
intraday tape that the EOD readers would prefer over the full tape in the ZIP — nor be
re-bundled over it by a later re-finalize. Not side-specific (no CE/PE logic).
"""

from __future__ import annotations

import json
import zipfile
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from app.config import Settings
from app.services.radar_archive import archive_path, record_top_radars
from app.services.radar_learning import (
    finalize_daily_review,
    funnel_path,
    premium_tape_path,
    read_premium_tape,
    record_funnel_event,
    record_market_observations,
    reset_learning_state_for_tests,
    seal_session_telemetry,
    telemetry_sealed,
)
from tests.test_radar_learning import _alert, _patch_settings, _settings, _snap

IST = ZoneInfo("Asia/Kolkata")
DATE = "2026-08-16"
START = datetime(2026, 8, 16, 10, 0, tzinfo=IST)


def setup_function(_):
    reset_learning_state_for_tests()


def teardown_function(_):
    reset_learning_state_for_tests()


def _session(n_rows: int = 3) -> None:
    record_top_radars({"NIFTY": _snap(alerts=[_alert()])}, now=START, source="rest_snapshot")
    for i in range(n_rows):
        record_market_observations(
            {"NIFTY": _snap(call=100.0 + i, alerts=[_alert()])},
            source="rest_snapshot",
            now=START + timedelta(minutes=i),
            force=True,
        )


def _post_market_rows() -> None:
    late = datetime(2026, 8, 16, 15, 50, tzinfo=IST)
    record_market_observations(
        {"NIFTY": _snap(call=90.0, alerts=[_alert()])}, source="rest_snapshot", now=late, force=True,
    )
    record_funnel_event(
        {"event": "GATED", "symbol": "NIFTY", "side": "CALL", "strike": 24500.0,
         "reason": "outside_entry_window"},
        now=late,
    )


def _zip_tape() -> bytes:
    with zipfile.ZipFile(archive_path(DATE), "r") as z:
        return z.read("premium_tape.jsonl")


def test_finalize_runs_before_the_server_stops() -> None:
    s = Settings()
    at = (s.radar_archive_finalize_hour, s.radar_archive_finalize_minute)
    assert at == (15, 40)
    assert (15, 35) <= at < (16, 0)  # after the 15:05 last entry + 30-min follow-ups


def test_post_market_rows_after_finalize_do_not_split_the_tape(tmp_path) -> None:
    with _patch_settings(_settings(tmp_path)):
        _session()
        finalize_daily_review(DATE)
        full = _zip_tape()
        assert not premium_tape_path(DATE).exists()  # purged into the ZIP

        _post_market_rows()

        assert not premium_tape_path(DATE).exists()
        assert not funnel_path(DATE).exists()
        rows = read_premium_tape(DATE)  # falls back to the ZIP: the whole day
        assert len(rows) == len(full.decode().strip().splitlines()) == 3


def test_refinalize_keeps_the_full_tape(tmp_path) -> None:
    with _patch_settings(_settings(tmp_path)):
        _session()
        finalize_daily_review(DATE)
        full = _zip_tape()
        _post_market_rows()
        finalize_daily_review(DATE)  # e.g. the 5-minute retry after a ZIP change
        assert _zip_tape() == full


def test_seal_survives_a_restart(tmp_path) -> None:
    with _patch_settings(_settings(tmp_path)):
        _session()
        finalize_daily_review(DATE)
        reset_learning_state_for_tests()  # process restart: in-memory seal gone
        assert telemetry_sealed(DATE)  # the finalize's backup-status file is on disk
        _post_market_rows()
        assert not premium_tape_path(DATE).exists()


def test_seal_is_per_day_and_telemetry_only(tmp_path) -> None:
    with _patch_settings(_settings(tmp_path)):
        seal_session_telemetry(DATE)
        assert telemetry_sealed(DATE)
        assert not telemetry_sealed("2026-08-17")
        nxt = datetime(2026, 8, 17, 10, 0, tzinfo=IST)
        record_market_observations(
            {"NIFTY": _snap(alerts=[_alert()])}, source="rest_snapshot", now=nxt, force=True,
        )
        assert premium_tape_path("2026-08-17").exists()

        from app.services.radar_learning import _append_jsonl

        other = tmp_path / f"{DATE}.notes.jsonl"  # same date, not in telemetry/
        _append_jsonl(other, {"ok": True})
        assert json.loads(other.read_text()) == {"ok": True}


def test_before_finalize_the_day_still_records(tmp_path) -> None:
    with _patch_settings(_settings(tmp_path)):
        _session(n_rows=2)
        assert not telemetry_sealed(DATE)
        assert premium_tape_path(DATE).exists()
        assert len(read_premium_tape(DATE)) == 2
