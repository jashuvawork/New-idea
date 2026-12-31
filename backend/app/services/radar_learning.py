"""Premium tape, forward outcomes, hindsight scoring, funnel analytics, and backups."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import zipfile
from collections import Counter, defaultdict
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Iterator, Mapping
from zoneinfo import ZoneInfo

from app.config import get_settings
from app.services.radar_archive import (
    add_archive_artifacts,
    archive_path,
    get_archive_dir,
    read_archive_entries,
    update_archive_outcomes,
)

logger = logging.getLogger(__name__)
IST = ZoneInfo("Asia/Kolkata")
_lock = threading.RLock()
_finalize_lock = threading.Lock()
_detector_replay_lock = threading.Lock()
_last_tape_sample: dict[str, datetime] = {}
_last_pipeline_event: dict[str, datetime] = {}
_last_funnel_event: dict[str, datetime] = {}
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class RadarOperationBusyError(RuntimeError):
    """Raised instead of queueing duplicate heavy radar operations."""


@contextmanager
def _exclusive_operation(lock: threading.Lock, operation: str) -> Iterator[None]:
    if not lock.acquire(blocking=False):
        raise RadarOperationBusyError(f"{operation} is already running")
    try:
        yield
    finally:
        lock.release()


def _now() -> datetime:
    return datetime.now(IST)


def _aware(value: datetime | None = None) -> datetime:
    result = value or _now()
    if result.tzinfo is None:
        result = result.replace(tzinfo=IST)
    return result.astimezone(IST)


def _parse_ts(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=IST)
        return parsed.astimezone(IST)
    except (TypeError, ValueError):
        return None


def _number(value: Any) -> float:
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def _telemetry_dir() -> Path:
    path = get_archive_dir() / "telemetry"
    path.mkdir(parents=True, exist_ok=True)
    return path


def premium_tape_path(date: str) -> Path:
    if not _DATE_RE.fullmatch(date):
        raise ValueError("date must use YYYY-MM-DD")
    return _telemetry_dir() / f"{date}.premium.jsonl"


def alerts_tape_path(date: str) -> Path:
    if not _DATE_RE.fullmatch(date):
        raise ValueError("date must use YYYY-MM-DD")
    return _telemetry_dir() / f"{date}.alerts.jsonl"


def funnel_path(date: str) -> Path:
    if not _DATE_RE.fullmatch(date):
        raise ValueError("date must use YYYY-MM-DD")
    return _telemetry_dir() / f"{date}.funnel.jsonl"


def pipeline_history_path(date: str) -> Path:
    if not _DATE_RE.fullmatch(date):
        raise ValueError("date must use YYYY-MM-DD")
    return _telemetry_dir() / f"{date}.pipeline.jsonl"


def shadow_steady_climb_path(date: str) -> Path:
    if not _DATE_RE.fullmatch(date):
        raise ValueError("date must use YYYY-MM-DD")
    return _telemetry_dir() / f"{date}.shadow_steady_climb.jsonl"


def shadow_exit_path(date: str) -> Path:
    if not _DATE_RE.fullmatch(date):
        raise ValueError("date must use YYYY-MM-DD")
    return _telemetry_dir() / f"{date}.shadow_exit.jsonl"


def shadow_dip_entry_path(date: str) -> Path:
    if not _DATE_RE.fullmatch(date):
        raise ValueError("date must use YYYY-MM-DD")
    return _telemetry_dir() / f"{date}.shadow_dip_entry.jsonl"


def shadow_against_trend_path(date: str) -> Path:
    if not _DATE_RE.fullmatch(date):
        raise ValueError("date must use YYYY-MM-DD")
    return _telemetry_dir() / f"{date}.shadow_against_trend.jsonl"


def shadow_early_window_path(date: str) -> Path:
    if not _DATE_RE.fullmatch(date):
        raise ValueError("date must use YYYY-MM-DD")
    return _telemetry_dir() / f"{date}.shadow_early_window.jsonl"


def shadow_opening_drive_path(date: str) -> Path:
    if not _DATE_RE.fullmatch(date):
        raise ValueError("date must use YYYY-MM-DD")
    return _telemetry_dir() / f"{date}.shadow_opening_drive.jsonl"


def shadow_day_continuation_path(date: str) -> Path:
    if not _DATE_RE.fullmatch(date):
        raise ValueError("date must use YYYY-MM-DD")
    return _telemetry_dir() / f"{date}.shadow_day_continuation.jsonl"


def shadow_open_setup_v2_path(date: str) -> Path:
    if not _DATE_RE.fullmatch(date):
        raise ValueError("date must use YYYY-MM-DD")
    return _telemetry_dir() / f"{date}.shadow_open_setup_v2.jsonl"


def shadow_strong_index_path(date: str) -> Path:
    if not _DATE_RE.fullmatch(date):
        raise ValueError("date must use YYYY-MM-DD")
    return _telemetry_dir() / f"{date}.shadow_strong_index.jsonl"


def shadow_index_turn_lift_path(date: str) -> Path:
    if not _DATE_RE.fullmatch(date):
        raise ValueError("date must use YYYY-MM-DD")
    return _telemetry_dir() / f"{date}.shadow_index_turn_lift.jsonl"


def shadow_chase_path(date: str) -> Path:
    if not _DATE_RE.fullmatch(date):
        raise ValueError("date must use YYYY-MM-DD")
    return _telemetry_dir() / f"{date}.shadow_chase.jsonl"


def shadow_with_day_gate_path(date: str) -> Path:
    if not _DATE_RE.fullmatch(date):
        raise ValueError("date must use YYYY-MM-DD")
    return _telemetry_dir() / f"{date}.shadow_with_day_gate.jsonl"


def shadow_base_depth_path(date: str) -> Path:
    if not _DATE_RE.fullmatch(date):
        raise ValueError("date must use YYYY-MM-DD")
    return _telemetry_dir() / f"{date}.shadow_base_depth.jsonl"


def shadow_base_lifecycle_path(date: str) -> Path:
    if not _DATE_RE.fullmatch(date):
        raise ValueError("date must use YYYY-MM-DD")
    return _telemetry_dir() / f"{date}.shadow_base_lifecycle.jsonl"


def shadow_vwap_wave_path(date: str) -> Path:
    if not _DATE_RE.fullmatch(date):
        raise ValueError("date must use YYYY-MM-DD")
    return _telemetry_dir() / f"{date}.shadow_vwap_wave.jsonl"


def shadow_plus50_path(date: str) -> Path:
    if not _DATE_RE.fullmatch(date):
        raise ValueError("date must use YYYY-MM-DD")
    return _telemetry_dir() / f"{date}.shadow_plus50.jsonl"


def shadow_first_pick_path(date: str) -> Path:
    if not _DATE_RE.fullmatch(date):
        raise ValueError("date must use YYYY-MM-DD")
    return _telemetry_dir() / f"{date}.shadow_first_pick.jsonl"


def twox_signal_path(date: str) -> Path:
    if not _DATE_RE.fullmatch(date):
        raise ValueError("date must use YYYY-MM-DD")
    return _telemetry_dir() / f"{date}.twox_signal.jsonl"


def depth_tape_path(date: str) -> Path:
    if not _DATE_RE.fullmatch(date):
        raise ValueError("date must use YYYY-MM-DD")
    return _telemetry_dir() / f"{date}.depth_tape.jsonl"


def shadow_absorption_path(date: str) -> Path:
    if not _DATE_RE.fullmatch(date):
        raise ValueError("date must use YYYY-MM-DD")
    return _telemetry_dir() / f"{date}.shadow_absorption.jsonl"


def footprint_path(date: str) -> Path:
    if not _DATE_RE.fullmatch(date):
        raise ValueError("date must use YYYY-MM-DD")
    return _telemetry_dir() / f"{date}.footprint.jsonl"


def session_telemetry_paths(date: str) -> list[Path]:
    """Intraday JSONL files for one session (premium tape, funnel, optional tapes)."""
    if not _DATE_RE.fullmatch(date):
        raise ValueError("date must use YYYY-MM-DD")
    return [
        premium_tape_path(date),
        funnel_path(date),
        alerts_tape_path(date),
        pipeline_history_path(date),
        shadow_steady_climb_path(date),
        shadow_exit_path(date),
        shadow_dip_entry_path(date),
        shadow_against_trend_path(date),
        shadow_early_window_path(date),
        shadow_opening_drive_path(date),
        shadow_day_continuation_path(date),
        shadow_open_setup_v2_path(date),
        shadow_strong_index_path(date),
        shadow_index_turn_lift_path(date),
        shadow_chase_path(date),
        shadow_with_day_gate_path(date),
        shadow_base_depth_path(date),
        shadow_base_lifecycle_path(date),
        shadow_vwap_wave_path(date),
        shadow_plus50_path(date),
        shadow_first_pick_path(date),
        twox_signal_path(date),
        depth_tape_path(date),
        footprint_path(date),
        shadow_absorption_path(date),
    ]


def purge_session_telemetry(date: str) -> list[str]:
    """Remove intraday telemetry for a finalized session. Returns deleted filenames."""
    removed: list[str] = []
    for path in session_telemetry_paths(date):
        if path.exists():
            path.unlink()
            removed.append(path.name)
        path.with_suffix(path.suffix + ".lock").unlink(missing_ok=True)
    return removed


@contextmanager
def _file_lock(path: Path) -> Iterator[None]:
    lock_path = path.with_suffix(path.suffix + ".lock")
    with lock_path.open("a+") as handle:
        try:
            import fcntl
        except ImportError:
            yield
            return
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _append_jsonl(path: Path, payload: Mapping[str, Any]) -> None:
    _append_jsonl_lines(path, [json.dumps(payload, default=str, separators=(",", ":"))])


# Dates whose telemetry is sealed: the daily finalize has bundled it into the ZIP. Rows for a
# sealed date are dropped — otherwise post-market writes (the phase stays POST_MARKET until
# 16:00) recreate a small intraday file after the purge, and the EOD readers, which prefer
# the intraday file over the ZIP, would replay a 20-minute tape instead of the whole day.
_sealed_dates: set[str] = set()
_seal_disk_checked: dict[str, tuple[float, bool]] = {}
_SEAL_DISK_RECHECK_SECONDS = 30.0


def seal_session_telemetry(date: str) -> None:
    """Stop appending telemetry for ``date`` (called when its finalize starts)."""
    if _DATE_RE.fullmatch(str(date or "")):
        _sealed_dates.add(date)


def telemetry_sealed(date: str) -> bool:
    """True once ``date`` was finalized — in this process, or before a restart (the
    finalize's backup-status file is on disk)."""
    if date in _sealed_dates:
        return True
    now = time.monotonic()
    cached = _seal_disk_checked.get(date)
    if cached is not None and now - cached[0] < _SEAL_DISK_RECHECK_SECONDS:
        return cached[1]
    try:
        sealed = _backup_status_path(date).exists()
    except (OSError, ValueError):
        sealed = False
    _seal_disk_checked[date] = (now, sealed)
    if sealed:
        _sealed_dates.add(date)
    return sealed


def _telemetry_row_sealed(path: Path) -> bool:
    name = path.name
    if path.parent.name != "telemetry" or len(name) < 11 or name[10] != ".":
        return False
    date = name[:10]
    return bool(_DATE_RE.fullmatch(date)) and telemetry_sealed(date)


def _append_jsonl_lines(path: Path, lines: list[str]) -> None:
    # Telemetry is best-effort analysis data: a per-line fsync on a throttled EBS volume
    # turned hundreds of funnel/tape appends per minute into >20s event-loop stalls
    # (Oct 13 watchdog restart loop). flush() still hands the bytes to the OS page cache.
    if not lines:
        return
    if _telemetry_row_sealed(path):
        return
    with _file_lock(path):
        with path.open("a", encoding="utf-8") as handle:
            handle.write("\n".join(lines) + "\n")
            handle.flush()
            if bool(getattr(get_settings(), "radar_telemetry_fsync_enabled", False)):
                os.fsync(handle.fileno())


_deferred_funnel_lock = threading.Lock()
_deferred_funnel_rows: list[tuple[str, dict[str, Any]]] = []
_DEFERRED_FUNNEL_MAX_ROWS = 20_000


def _on_event_loop_thread() -> bool:
    import asyncio

    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return False
    return True


def _defer_funnel_row(date: str, row: dict[str, Any]) -> None:
    with _deferred_funnel_lock:
        if len(_deferred_funnel_rows) >= _DEFERRED_FUNNEL_MAX_ROWS:
            del _deferred_funnel_rows[: len(_deferred_funnel_rows) // 2]
        _deferred_funnel_rows.append((date, row))


def drain_deferred_funnel_rows() -> int:
    """Write funnel rows queued from the event loop. Call from a worker thread."""
    with _deferred_funnel_lock:
        rows = list(_deferred_funnel_rows)
        _deferred_funnel_rows.clear()
    by_date: dict[str, list[str]] = defaultdict(list)
    for date, row in rows:
        by_date[date].append(json.dumps(row, default=str, separators=(",", ":")))
    for date, lines in by_date.items():
        _append_jsonl_lines(funnel_path(date), lines)
    return len(rows)


def _read_bytes_locked(path: Path) -> bytes:
    if not path.exists():
        return b""
    with _file_lock(path):
        return path.read_bytes()


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    out: list[dict[str, Any]] = []
    with _file_lock(path):
        with path.open("r", encoding="utf-8") as handle:
            for line in handle:
                try:
                    row = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(row, dict):
                    out.append(row)
    return out


def _read_jsonl_tail(path: Path, *, max_bytes: int) -> list[dict[str, Any]]:
    """Parse only the last ``max_bytes`` of an append-only, time-ordered JSONL tape.

    Intraday tapes grow to hundreds of MB; a recent-window restore only needs the tail.
    Reading (and JSON-parsing) the whole file stalls startup and spikes memory — on a
    watchdog restart that turns into a restart loop that worsens as the tape grows. Seeking
    to the tail bounds the work regardless of file size. A generous cap keeps well more than
    the ~35-min restore window even at fast sampling.
    """
    if not path.exists():
        return []
    if max_bytes <= 0:
        return _read_jsonl(path)
    out: list[dict[str, Any]] = []
    with _file_lock(path):
        size = path.stat().st_size
        with path.open("rb") as handle:
            if size > max_bytes:
                handle.seek(size - max_bytes)
                handle.readline()  # discard the partial first line after the seek
            data = handle.read()
    for raw in data.split(b"\n"):
        if not raw:
            continue
        try:
            row = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if isinstance(row, dict):
            out.append(row)
    return out


def record_pipeline_event(
    event: str,
    *,
    source: str,
    detail: Mapping[str, Any] | None = None,
    now: datetime | None = None,
    throttle_key: str | None = None,
    throttle_seconds: float = 0.0,
) -> bool:
    """Persist non-secret service/data availability evidence across restarts."""
    if not bool(getattr(get_settings(), "radar_pipeline_history_enabled", False)):
        return False
    current = _aware(now)
    date = current.strftime("%Y-%m-%d")
    key = throttle_key or ""
    with _lock:
        previous = _last_pipeline_event.get(key) if key else None
        if (
            key
            and previous
            and (current - previous).total_seconds() < max(0.0, throttle_seconds)
        ):
            return False
        if key:
            _last_pipeline_event[key] = current
    _append_jsonl(
        pipeline_history_path(date),
        {
            "ts": current.isoformat(),
            "event": str(event).upper(),
            "source": source,
            "detail": dict(detail or {}),
        },
    )
    return True


def read_pipeline_history(date: str) -> list[dict[str, Any]]:
    return _read_jsonl(pipeline_history_path(date))


def pipeline_history_summary(date: str) -> dict[str, Any]:
    rows = read_pipeline_history(date)
    counts = Counter(str(row.get("event") or "UNKNOWN") for row in rows)
    return {
        "date": date,
        "eventCount": len(rows),
        "firstEventAt": rows[0].get("ts") if rows else None,
        "lastEventAt": rows[-1].get("ts") if rows else None,
        "byEvent": dict(counts),
        "recent": rows[-20:],
    }


def _contract_key(symbol: str, side: str, strike: float) -> str:
    return f"{symbol.upper()}:{side.upper()}:{strike:g}"


def _snapshot_contracts(snapshots: Mapping[str, Any]) -> list[dict[str, Any]]:
    contracts: list[dict[str, Any]] = []
    try:
        from app.engines.explosion_detector import (
            get_session_low_premium,
            session_low_relative_move_pct,
        )
        from app.engines.explosion_detector import _session_peak, _open_key
        from app.models.schemas import Side
    except Exception:
        get_session_low_premium = None  # type: ignore[assignment]
        session_low_relative_move_pct = None  # type: ignore[assignment]
        _session_peak = {}
        _open_key = None  # type: ignore[assignment]
        Side = None  # type: ignore[assignment]

    for symbol, snap in snapshots.items():
        if not bool(getattr(snap, "dataAvailable", False)):
            continue
        alert_by_key: dict[str, dict[str, Any]] = {}
        for alert in getattr(snap, "explosionAlerts", None) or []:
            if not isinstance(alert, Mapping):
                continue
            side = str(alert.get("side") or "").upper()
            strike = _number(alert.get("strike"))
            if side and strike > 0:
                alert_by_key[_contract_key(symbol, side, strike)] = dict(alert)
        for row in getattr(snap, "heatmap", None) or []:
            strike = _number(getattr(row, "strike", None))
            if strike <= 0:
                continue
            for side, ltp_name, oi_name, vol_name in (
                ("CALL", "callLtp", "callOi", "callVolume"),
                ("PUT", "putLtp", "putOi", "putVolume"),
            ):
                premium = _number(getattr(row, ltp_name, None))
                if premium <= 0:
                    continue
                key = _contract_key(symbol, side, strike)
                contract: dict[str, Any] = {
                    "key": key,
                    "symbol": symbol.upper(),
                    "side": side,
                    "strike": strike,
                    "premium": premium,
                    "oi": int(_number(getattr(row, oi_name, None))),
                    "spot": _number(getattr(snap, "spot", None)),
                    "atmStrike": _number(getattr(snap, "atmStrike", None)),
                    "instrumentKey": (
                        getattr(row, "callInstrumentKey", None)
                        if side == "CALL"
                        else getattr(row, "putInstrumentKey", None)
                    ),
                }
                # Cumulative day volume for every strike, not only alerted ones (an
                # alert's own volume still overrides below). The VWAP log needs it.
                leg_volume = _number(getattr(row, vol_name, None))
                if leg_volume > 0:
                    contract["volume"] = leg_volume
                if get_session_low_premium is not None and Side is not None:
                    try:
                        side_e = Side(side)
                        sess_low = float(
                            get_session_low_premium(symbol, strike, side_e) or 0
                        )
                        if sess_low > 0:
                            contract["sessionLow"] = round(sess_low, 4)
                        if session_low_relative_move_pct is not None:
                            contract["offLowMovePct"] = round(
                                float(
                                    session_low_relative_move_pct(
                                        symbol, strike, side_e, premium
                                    )
                                    or 0
                                ),
                                2,
                            )
                        if _open_key is not None:
                            peak = float(
                                _session_peak.get(_open_key(symbol, strike, side_e))
                                or 0
                            )
                            if peak > 0:
                                contract["sessionPeak"] = round(peak, 4)
                    except Exception:
                        pass
                alert = alert_by_key.get(key)
                if alert:
                    for field in (
                        "tier",
                        "tradeable",
                        "explosionScore",
                        "dailyMovePct",
                        "peakMovePct",
                        "localBaseMovePct",
                        "velocity3s",
                        "velocity9s",
                        "volumeSurge",
                        "volume",
                        "ictBaseArmed",
                        "ictEliteBaseReady",
                        "ictArmedBaseLaunch",
                        "ictFirstLift",
                        "ictFlatThenVertical",
                        "ictBasePremium",
                        "ictBaseRelativeMovePct",
                        "ictMidRipCoil",
                        "flatVerticalQuality",
                        "momentType",
                        "offLowMovePct",
                    ):
                        if field in alert and alert.get(field) is not None:
                            contract[field] = alert.get(field)
                contracts.append(contract)
    return contracts


def _snapshot_alerts(snapshots: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Flatten explosion alerts for the daily alerts tape / replay."""
    rows: list[dict[str, Any]] = []
    for symbol, snap in snapshots.items():
        if not bool(getattr(snap, "dataAvailable", False)):
            continue
        for alert in getattr(snap, "explosionAlerts", None) or []:
            if not isinstance(alert, Mapping):
                continue
            row = dict(alert)
            row["symbol"] = str(alert.get("symbol") or symbol).upper()
            row["spot"] = _number(getattr(snap, "spot", None))
            row["atmStrike"] = _number(getattr(snap, "atmStrike", None))
            row["tradeQualityScore"] = _number(
                getattr(snap, "tradeQualityScore", None)
            )
            rows.append(row)
    return rows


def _append_archived_tick_contracts(
    date: str,
    contracts: list[dict[str, Any]],
    *,
    max_age_seconds: float,
) -> None:
    """Keep tracking archived strikes after they rotate out of the live heatmap."""
    from app.services.tick_store import get_ltp

    current_keys = {str(row.get("key") or "") for row in contracts}
    for archived in read_archive_entries(date):
        key = str(archived.get("key") or "")
        if not key or key in current_keys:
            continue
        alert = dict(archived.get("alert") or {})
        instrument_key = str(alert.get("instrumentKey") or "")
        if not instrument_key:
            continue
        premium = get_ltp(instrument_key, max_age_seconds=max_age_seconds)
        if premium is None or premium <= 0:
            continue
        context = dict(archived.get("context") or {})
        contracts.append({
            "key": key,
            "symbol": str(archived.get("symbol") or "").upper(),
            "side": str(archived.get("side") or "").upper(),
            "strike": _number(archived.get("strike")),
            "premium": float(premium),
            "oi": 0,
            "spot": _number(context.get("spot")),
            "atmStrike": _number(context.get("atmStrike")),
            "instrumentKey": instrument_key,
            "archivedTickFallback": True,
        })
        current_keys.add(key)


def _outcome_horizons() -> list[int]:
    raw = str(get_settings().radar_outcome_horizons_seconds_csv or "")
    values: set[int] = set()
    for item in raw.split(","):
        try:
            value = int(item.strip())
        except ValueError:
            continue
        if value > 0:
            values.add(value)
    return sorted(values) or [60, 300, 900, 1800]


def _forward_outcomes(
    date: str,
    contracts: Mapping[str, Mapping[str, Any]],
    current: datetime,
) -> int:
    settings = get_settings()
    target_pct = float(settings.radar_outcome_target_pct)
    stop_pct = abs(float(settings.radar_outcome_stop_pct))
    updates: dict[str, dict[str, Any]] = {}
    for row in read_archive_entries(date):
        key = str(row.get("key") or "")
        contract = contracts.get(key)
        if not contract:
            continue
        first_seen = _parse_ts(row.get("firstSeenAt"))
        if first_seen is None or current < first_seen:
            continue
        outcome = dict(row.get("outcome") or {})
        # Measure every update from the price frozen at the first update (outcome.entryPremium).
        # Milestones are trimmed to the last 20, so milestones[0] moves later in the day; using it
        # as the base made lastMovePct / mfePct / maePct drift (Dec 16: 53 of 68 rows wrong).
        milestones = list(row.get("milestones") or [])
        entry_premium = _number(outcome.get("entryPremium")) or _number(
            (milestones[0].get("premium") if milestones else None)
            or (row.get("alert") or {}).get("premium")
        )
        premium = _number(contract.get("premium"))
        if entry_premium <= 0 or premium <= 0:
            continue
        elapsed = int((current - first_seen).total_seconds())
        move_pct = (premium - entry_premium) / entry_premium * 100.0
        outcome.setdefault("entryAt", first_seen.isoformat())
        outcome.setdefault("entryPremium", round(entry_premium, 4))
        outcome.setdefault("targetPct", target_pct)
        outcome.setdefault("stopPct", stop_pct)
        outcome["lastUpdatedAt"] = current.isoformat()
        outcome["lastPremium"] = round(premium, 4)
        outcome["lastMovePct"] = round(move_pct, 2)
        outcome["sampleCount"] = int(outcome.get("sampleCount") or 0) + 1
        outcome["mfePct"] = round(
            max(_number(outcome.get("mfePct")), move_pct),
            2,
        )
        outcome["maePct"] = round(
            min(_number(outcome.get("maePct")), move_pct),
            2,
        )
        if move_pct >= target_pct and not outcome.get("targetAt"):
            outcome["targetAt"] = current.isoformat()
        if move_pct <= -stop_pct and not outcome.get("stopAt"):
            outcome["stopAt"] = current.isoformat()

        horizons = dict(outcome.get("horizons") or {})
        for seconds in _outcome_horizons():
            label = str(seconds)
            if elapsed >= seconds and label not in horizons:
                horizons[label] = {
                    "at": current.isoformat(),
                    "elapsedSeconds": elapsed,
                    "premium": round(premium, 4),
                    "movePct": round(move_pct, 2),
                }
        outcome["horizons"] = horizons

        target_at = _parse_ts(outcome.get("targetAt"))
        stop_at = _parse_ts(outcome.get("stopAt"))
        if target_at and (not stop_at or target_at <= stop_at):
            outcome["status"] = "WINNER"
            outcome["targetBeforeStop"] = True
        elif stop_at:
            outcome["status"] = "LOSER"
            outcome["targetBeforeStop"] = False
        elif all(str(h) in horizons for h in _outcome_horizons()):
            outcome["status"] = "NO_TARGET"
            outcome["targetBeforeStop"] = None
        else:
            outcome["status"] = "TRACKING"
            outcome["targetBeforeStop"] = None
        updates[key] = outcome
    return update_archive_outcomes(date, updates, now=current)


def _observe_steady_climb_shadow(
    current: datetime,
    date: str,
    contracts: list[dict[str, Any]],
) -> None:
    """Shadow-only steady-climb detector: simulated signals to its own JSONL, never orders."""
    try:
        from app.engines.steady_climb_shadow import observe_tape_batch

        events = observe_tape_batch(current, contracts)
        if events:
            _append_jsonl_lines(
                shadow_steady_climb_path(date),
                [
                    json.dumps({"ts": current.isoformat(), **ev}, default=str, separators=(",", ":"))
                    for ev in events
                ],
            )
    except Exception as exc:  # shadow research must never disturb the live loop
        logger.debug("steady-climb shadow skipped: %s", exc)


def _observe_shadow_exit(
    current: datetime,
    date: str,
    contracts: list[dict[str, Any]],
) -> None:
    """Shadow-only context exit: shadow-vs-actual rows to its own JSONL, never orders."""
    try:
        from app.engines.shadow_exit import observe_tape_batch

        events = observe_tape_batch(current, contracts)
        if events:
            _append_jsonl_lines(
                shadow_exit_path(date),
                [
                    json.dumps({"ts": current.isoformat(), **ev}, default=str, separators=(",", ":"))
                    for ev in events
                ],
            )
    except Exception as exc:  # shadow research must never disturb the live loop
        logger.debug("shadow exit skipped: %s", exc)


def _observe_dip_entry_shadow(
    current: datetime,
    date: str,
    contracts: list[dict[str, Any]],
) -> None:
    """Shadow-only dip entry after a spike on a choppy index: compare rows, never orders."""
    try:
        from app.engines.dip_entry_shadow import observe_tape_batch

        events = observe_tape_batch(current, contracts)
        if events:
            _append_jsonl_lines(
                shadow_dip_entry_path(date),
                [
                    json.dumps({"ts": current.isoformat(), **ev}, default=str, separators=(",", ":"))
                    for ev in events
                ],
            )
    except Exception as exc:  # shadow research must never disturb the live loop
        logger.debug("dip-entry shadow skipped: %s", exc)


def _observe_against_trend_shadow(
    current: datetime,
    date: str,
    snapshots: Mapping[str, Any],
) -> None:
    """Shadow-only: would 'against the index move, low in the day range' skip each trade?"""
    try:
        from app.engines.against_trend_shadow import observe_tape_batch

        events = observe_tape_batch(current, snapshots)
        if events:
            _append_jsonl_lines(
                shadow_against_trend_path(date),
                [
                    json.dumps({"ts": current.isoformat(), **ev}, default=str, separators=(",", ":"))
                    for ev in events
                ],
            )
    except Exception as exc:  # shadow research must never disturb the live loop
        logger.debug("against-trend shadow skipped: %s", exc)


def _observe_early_window_shadow(
    current: datetime,
    date: str,
    contracts: list[dict[str, Any]],
) -> None:
    """Shadow-only 09:45 window: fill / exit the selector's pre-10:00 pick on the tape."""
    try:
        from app.engines.early_window_shadow import observe_tape_batch

        record_early_window_shadow(date, observe_tape_batch(current, contracts), current)
    except Exception as exc:  # shadow research must never disturb the live loop
        logger.debug("early-window shadow skipped: %s", exc)


def record_early_window_shadow(
    date: str,
    events: list[dict[str, Any]],
    current: datetime | None = None,
) -> None:
    """Append EARLY_WINDOW_SHADOW rows (from the tape hook or the live-loop pick)."""
    if not events:
        return
    stamp = (current or datetime.now(IST)).isoformat()
    _append_jsonl_lines(
        shadow_early_window_path(date),
        [
            json.dumps({"ts": stamp, **ev}, default=str, separators=(",", ":"))
            for ev in events
        ],
    )


def _append_shadow_rows(
    path: Path,
    events: list[dict[str, Any]],
    current: datetime | None = None,
) -> None:
    if not events:
        return
    stamp = (current or datetime.now(IST)).isoformat()
    _append_jsonl_lines(
        path,
        [
            json.dumps({"ts": stamp, **ev}, default=str, separators=(",", ":"))
            for ev in events
        ],
    )


def record_index_turn_lift_shadow(
    date: str,
    events: list[dict[str, Any]],
    current: datetime | None = None,
) -> None:
    """Append INDEX_TURN_LIFT_SHADOW rows (V-recovery filter lifts followed on the tape)."""
    _append_shadow_rows(shadow_index_turn_lift_path(date), events, current)


def record_plus50_shadow(
    date: str,
    events: list[dict[str, Any]],
    current: datetime | None = None,
) -> None:
    """Append PLUS50_SHADOW rows (+50 % pick lane followed on the tape)."""
    _append_shadow_rows(shadow_plus50_path(date), events, current)


def record_first_pick_shadow(
    date: str,
    events: list[dict[str, Any]],
    current: datetime | None = None,
) -> None:
    """Append FIRST_PICK_SHADOW rows (the day's first top pick per followed side, paper only)."""
    _append_shadow_rows(shadow_first_pick_path(date), events, current)


def record_chase_shadow(
    date: str,
    events: list[dict[str, Any]],
    current: datetime | None = None,
) -> None:
    """Append CHASE_SHADOW rows (picks only blocked by a chase gate, followed on the tape)."""
    _append_shadow_rows(shadow_chase_path(date), events, current)


def record_with_day_gate_shadow(
    date: str,
    events: list[dict[str, Any]],
    current: datetime | None = None,
) -> None:
    """Append WITH_DAY_GATE_SHADOW rows (picks the switched-off with-day gate would block)."""
    _append_shadow_rows(shadow_with_day_gate_path(date), events, current)


def record_base_depth_shadow(
    date: str,
    events: list[dict[str, Any]],
    current: datetime | None = None,
) -> None:
    """Append BASE_DEPTH_SHADOW rows (base picks with order-book readings, and their follow-ups)."""
    _append_shadow_rows(shadow_base_depth_path(date), events, current)


def _observe_base_depth_shadow(
    current: datetime,
    date: str,
    contracts: list[dict[str, Any]],
    snapshots: Mapping[str, Any] | None = None,
) -> None:
    """Log top-tier base picks with depth readings and follow them on the tape. Never orders."""
    try:
        from app.engines.base_depth_shadow import observe_tape_batch

        record_base_depth_shadow(date, observe_tape_batch(current, contracts, snapshots), current)
    except Exception as exc:  # shadow research must never disturb the live loop
        logger.debug("base-depth shadow skipped: %s", exc)


def _observe_base_lifecycle_shadow(
    current: datetime,
    date: str,
    contracts: list[dict[str, Any]],
    snapshots: Mapping[str, Any] | None = None,
) -> None:
    """Follow near-the-money premiums through the staged base lifecycle. Never orders."""
    try:
        from app.engines.base_lifecycle_shadow import observe_tape_batch

        _append_shadow_rows(
            shadow_base_lifecycle_path(date),
            observe_tape_batch(current, contracts, snapshots),
            current,
        )
    except Exception as exc:  # shadow research must never disturb the live loop
        logger.debug("base-lifecycle shadow skipped: %s", exc)


def _observe_vwap_wave_shadow(
    current: datetime,
    date: str,
    contracts: list[dict[str, Any]],
) -> None:
    """Track per-contract option VWAP for logging. Never gates or orders."""
    try:
        from app.engines.vwap_wave_shadow import observe_tape_batch

        _append_shadow_rows(shadow_vwap_wave_path(date), observe_tape_batch(current, contracts), current)
    except Exception as exc:  # shadow research must never disturb the live loop
        logger.debug("vwap-wave shadow skipped: %s", exc)


def _observe_plus50_shadow(
    current: datetime,
    date: str,
    contracts: list[dict[str, Any]],
) -> None:
    """Fill / exit the +50 % pick shadow lane on each tape batch. Never orders."""
    try:
        from app.engines.plus50_pick_shadow import observe_tape_batch

        record_plus50_shadow(date, observe_tape_batch(current, contracts), current)
    except Exception as exc:  # shadow research must never disturb the live loop
        logger.debug("plus50 shadow skipped: %s", exc)


def _observe_first_pick_shadow(
    current: datetime,
    date: str,
    contracts: list[dict[str, Any]],
) -> None:
    """Fill / follow the day's first top pick on each tape batch. Never orders."""
    try:
        from app.engines.first_pick_shadow import observe_tape_batch

        record_first_pick_shadow(date, observe_tape_batch(current, contracts), current)
    except Exception as exc:  # paper research must never disturb the live loop
        logger.debug("first-pick shadow skipped: %s", exc)


def record_twox_signal(
    date: str,
    events: list[dict[str, Any]],
    current: datetime | None = None,
) -> None:
    """Append TWOX_SIGNAL rows (premium launches, their shape and paper outcome)."""
    _append_shadow_rows(twox_signal_path(date), events, current)


def _observe_twox_signal(
    current: datetime,
    date: str,
    contracts: list[dict[str, Any]],
    snapshots: Mapping[str, Any],
) -> None:
    """Detect / follow 2x-signal launches on each tape batch. Never orders."""
    try:
        from app.engines.twox_signal import observe_tape_batch

        record_twox_signal(date, observe_tape_batch(current, contracts, snapshots), current)
    except Exception as exc:  # research must never disturb the live loop
        logger.debug("2x signal skipped: %s", exc)


def _observe_index_turn_lift_and_chase_shadows(
    current: datetime,
    date: str,
    contracts: list[dict[str, Any]],
) -> None:
    """Fill / exit the filter-lift and chase shadow books on each tape batch. Never orders."""
    try:
        from app.engines.index_turn_lift_shadow import observe_tape_batch as lift_observe

        record_index_turn_lift_shadow(date, lift_observe(current, contracts), current)
    except Exception as exc:  # shadow research must never disturb the live loop
        logger.debug("index-turn lift shadow skipped: %s", exc)
    try:
        from app.engines.chase_shadow import observe_tape_batch as chase_observe

        record_chase_shadow(date, chase_observe(current, contracts), current)
    except Exception as exc:  # shadow research must never disturb the live loop
        logger.debug("chase shadow skipped: %s", exc)


def _observe_opening_drive_shadow(
    current: datetime,
    date: str,
    contracts: list[dict[str, Any]],
) -> None:
    """Shadow-only opening-drive lane: simulated signals to its own JSONL, never orders."""
    try:
        from app.engines.opening_drive_shadow import observe_tape_batch

        events = observe_tape_batch(current, contracts)
        if events:
            _append_jsonl_lines(
                shadow_opening_drive_path(date),
                [
                    json.dumps({"ts": current.isoformat(), **ev}, default=str, separators=(",", ":"))
                    for ev in events
                ],
            )
    except Exception as exc:  # shadow research must never disturb the live loop
        logger.debug("opening-drive shadow skipped: %s", exc)


def _observe_day_continuation_shadow(
    current: datetime,
    date: str,
    contracts: list[dict[str, Any]],
) -> None:
    """Shadow-only day-continuation lane (09:45 bias → 12:00/13:30): JSONL only, never orders."""
    try:
        from app.engines.day_continuation_shadow import observe_tape_batch

        events = observe_tape_batch(current, contracts)
        if events:
            _append_jsonl_lines(
                shadow_day_continuation_path(date),
                [
                    json.dumps({"ts": current.isoformat(), **ev}, default=str, separators=(",", ":"))
                    for ev in events
                ],
            )
    except Exception as exc:  # shadow research must never disturb the live loop
        logger.debug("day-continuation shadow skipped: %s", exc)


def _observe_strong_index_shadow(
    current: datetime,
    date: str,
    contracts: list[dict[str, Any]],
) -> None:
    """Shadow-only strong-index lane (CE/PE mirrored): simulated signals/exits, never orders."""
    try:
        from app.engines.strong_index_shadow import observe_tape_batch

        events = observe_tape_batch(current, contracts)
        if events:
            _append_jsonl_lines(
                shadow_strong_index_path(date),
                [
                    json.dumps({"ts": current.isoformat(), **ev}, default=str, separators=(",", ":"))
                    for ev in events
                ],
            )
    except Exception as exc:  # shadow research must never disturb the live loop
        logger.debug("strong-index shadow skipped: %s", exc)


def _observe_open_setup_v2_shadow(
    current: datetime,
    date: str,
    contracts: list[dict[str, Any]],
) -> None:
    """Shadow-only Open Setup V2: simulated opening signals/exits to its own JSONL, never orders."""
    try:
        from app.engines.open_setup_v2 import observe_tape_batch

        events = observe_tape_batch(current, contracts)
        if events:
            _append_jsonl_lines(
                shadow_open_setup_v2_path(date),
                [
                    json.dumps({"ts": current.isoformat(), **ev}, default=str, separators=(",", ":"))
                    for ev in events
                ],
            )
    except Exception as exc:  # shadow research must never disturb the live loop
        logger.debug("open-setup-v2 shadow skipped: %s", exc)


def record_market_observations(
    snapshots: Mapping[str, Any],
    *,
    source: str,
    now: datetime | None = None,
    force: bool = False,
) -> int:
    """Persist an all-strike premium (+ alerts) sample and refresh radar outcomes.

    Default sample interval is 0 → write every observation cycle so V-local-base
    lifts can be reconstructed from the daily ZIP replay.
    """
    settings = get_settings()
    if not settings.radar_learning_enabled:
        return 0
    current = _aware(now)
    date = current.strftime("%Y-%m-%d")
    interval = max(0, int(settings.radar_premium_tape_sample_seconds))
    contracts = _snapshot_contracts(snapshots)
    _append_archived_tick_contracts(
        date,
        contracts,
        max_age_seconds=max(5.0, float(interval or 1) * 2.0),
    )
    if not contracts:
        record_pipeline_event(
            "PREMIUM_SAMPLE_EMPTY",
            source=source,
            detail={
                "symbols": sorted(str(symbol).upper() for symbol in snapshots),
                "dataAvailableSymbols": sorted(
                    str(symbol).upper()
                    for symbol, snap in snapshots.items()
                    if bool(getattr(snap, "dataAvailable", False))
                ),
            },
            now=current,
            throttle_key=f"premium-empty:{source}",
            throttle_seconds=max(1, interval or 1),
        )
        return 0
    sample_key = f"{date}:{','.join(sorted(str(symbol).upper() for symbol in snapshots))}"
    with _lock:
        previous = _last_tape_sample.get(sample_key)
        if (
            not force
            and interval > 0
            and previous
            and (current - previous).total_seconds() < interval
        ):
            return 0
        _last_tape_sample[sample_key] = current
    _append_jsonl(
        premium_tape_path(date),
        {
            "ts": current.isoformat(),
            "source": source,
            "volumeReliable": source != "ws_entry_scan",
            "contracts": contracts,
        },
    )
    _observe_steady_climb_shadow(current, date, contracts)
    _observe_shadow_exit(current, date, contracts)
    _observe_dip_entry_shadow(current, date, contracts)
    _observe_against_trend_shadow(current, date, snapshots)
    _observe_early_window_shadow(current, date, contracts)
    _observe_opening_drive_shadow(current, date, contracts)
    _observe_day_continuation_shadow(current, date, contracts)
    _observe_open_setup_v2_shadow(current, date, contracts)
    _observe_strong_index_shadow(current, date, contracts)
    _observe_index_turn_lift_and_chase_shadows(current, date, contracts)
    _observe_base_depth_shadow(current, date, contracts, snapshots)
    _observe_base_lifecycle_shadow(current, date, contracts, snapshots)
    _observe_vwap_wave_shadow(current, date, contracts)
    _observe_plus50_shadow(current, date, contracts)
    _observe_first_pick_shadow(current, date, contracts)
    _observe_twox_signal(current, date, contracts, snapshots)
    if bool(getattr(settings, "depth_recorder_enabled", False)):
        try:
            from app.services.depth_recorder import note_contracts

            note_contracts(
                contracts,
                strikes_each_side=int(getattr(settings, "depth_recorder_strikes_each_side", 2) or 2),
            )
        except Exception as exc:  # research only
            logger.debug("depth recorder watch-list skipped: %s", exc)
    if bool(getattr(settings, "footprint_recorder_enabled", False)):
        try:
            from app.services.footprint_recorder import note_contracts as note_footprint_contracts

            note_footprint_contracts(
                contracts,
                strikes_each_side=int(getattr(settings, "footprint_strikes_each_side", 3) or 3),
            )
        except Exception as exc:  # research only
            logger.debug("footprint watch-list skipped: %s", exc)
    if bool(getattr(settings, "radar_alerts_tape_enabled", True)):
        alerts = _snapshot_alerts(snapshots)
        if alerts:
            _append_jsonl(
                alerts_tape_path(date),
                {
                    "ts": current.isoformat(),
                    "source": source,
                    "alerts": alerts,
                },
            )
    record_pipeline_event(
        "PREMIUM_SAMPLE_WRITTEN",
        source=source,
        detail={
            "symbols": sorted(str(symbol).upper() for symbol in snapshots),
            "contractCount": len(contracts),
        },
        now=current,
        throttle_key=f"premium-written:{source}",
        throttle_seconds=max(1, interval or 1),
    )
    contract_map = {str(row["key"]): row for row in contracts}
    updated = _forward_outcomes(date, contract_map, current)
    try:
        from app.services.radar_health import record_component_success

        record_component_success(
            "premiumTape",
            detail={
                "date": date,
                "contractCount": len(contracts),
                "outcomesUpdated": updated,
                "source": source,
            },
            now=current,
        )
    except Exception:
        pass
    return len(contracts)


def _read_shadow_jsonl(path: Path, date: str, member: str) -> list[dict[str, Any]]:
    """Shadow rows for one session: live telemetry, else the finalized daily ZIP."""
    if path.exists():
        return _read_jsonl(path)
    from app.services.radar_archive import archive_path

    zip_path = archive_path(date)
    if not zip_path.exists():
        return []
    try:
        with zipfile.ZipFile(zip_path, "r") as archive:
            if member not in archive.namelist():
                return []
            data = archive.read(member).decode("utf-8")
    except (OSError, zipfile.BadZipFile):
        return []
    out: list[dict[str, Any]] = []
    for line in data.splitlines():
        try:
            out.append(json.loads(line))
        except ValueError:
            continue
    return out


def read_steady_climb_shadow(date: str) -> list[dict[str, Any]]:
    """Shadow steady-climb events for one session: live telemetry, else the daily ZIP."""
    return _read_shadow_jsonl(shadow_steady_climb_path(date), date, "shadow_steady_climb.jsonl")


def read_day_continuation_shadow(date: str) -> list[dict[str, Any]]:
    """Shadow day-continuation events for a date (live telemetry, or the archived ZIP)."""
    return _read_shadow_jsonl(shadow_day_continuation_path(date), date, "shadow_day_continuation.jsonl")


def read_opening_drive_shadow(date: str) -> list[dict[str, Any]]:
    """Shadow opening-drive events for one session: live telemetry, else the daily ZIP."""
    return _read_shadow_jsonl(shadow_opening_drive_path(date), date, "shadow_opening_drive.jsonl")


def read_open_setup_v2_shadow(date: str) -> list[dict[str, Any]]:
    """Shadow Open Setup V2 events for one session: live telemetry, else the daily ZIP."""
    return _read_shadow_jsonl(shadow_open_setup_v2_path(date), date, "shadow_open_setup_v2.jsonl")


def read_strong_index_shadow(date: str) -> list[dict[str, Any]]:
    """Shadow strong-index events for one session: live telemetry, else the daily ZIP."""
    return _read_shadow_jsonl(shadow_strong_index_path(date), date, "shadow_strong_index.jsonl")


def read_shadow_exit(date: str) -> list[dict[str, Any]]:
    """Shadow context-exit compare rows for one session: live telemetry, else the daily ZIP."""
    return _read_shadow_jsonl(shadow_exit_path(date), date, "shadow_exit.jsonl")


def read_dip_entry_shadow(date: str) -> list[dict[str, Any]]:
    """Shadow dip-entry compare rows for one session: live telemetry, else the daily ZIP."""
    return _read_shadow_jsonl(shadow_dip_entry_path(date), date, "shadow_dip_entry.jsonl")


def read_against_trend_shadow(date: str) -> list[dict[str, Any]]:
    """Shadow against-trend rows for one session: live telemetry, else the daily ZIP."""
    return _read_shadow_jsonl(
        shadow_against_trend_path(date), date, "shadow_against_trend.jsonl",
    )


def read_early_window_shadow(date: str) -> list[dict[str, Any]]:
    """Shadow 09:45-window rows for one session: live telemetry, else the daily ZIP."""
    return _read_shadow_jsonl(
        shadow_early_window_path(date), date, "shadow_early_window.jsonl",
    )


def read_index_turn_lift_shadow(date: str) -> list[dict[str, Any]]:
    """Shadow index-turn filter-lift rows for one session: live telemetry, else the daily ZIP."""
    return _read_shadow_jsonl(
        shadow_index_turn_lift_path(date), date, "shadow_index_turn_lift.jsonl",
    )


def read_chase_shadow(date: str) -> list[dict[str, Any]]:
    """Shadow chase-gate rows for one session: live telemetry, else the daily ZIP."""
    return _read_shadow_jsonl(shadow_chase_path(date), date, "shadow_chase.jsonl")


def read_base_depth_shadow(date: str) -> list[dict[str, Any]]:
    """Base-depth shadow rows for one session: live telemetry, else the daily ZIP."""
    return _read_shadow_jsonl(
        shadow_base_depth_path(date), date, "shadow_base_depth.jsonl",
    )


def read_base_lifecycle_shadow(date: str) -> list[dict[str, Any]]:
    """Base lifecycle shadow rows for one session: live telemetry, else the daily ZIP."""
    return _read_shadow_jsonl(
        shadow_base_lifecycle_path(date), date, "shadow_base_lifecycle.jsonl",
    )


def read_plus50_shadow(date: str) -> list[dict[str, Any]]:
    """+50 % pick shadow rows for one session: live telemetry, else the daily ZIP."""
    return _read_shadow_jsonl(shadow_plus50_path(date), date, "shadow_plus50.jsonl")


def read_first_pick_shadow(date: str) -> list[dict[str, Any]]:
    """First-pick-of-the-day paper rows for one session: live telemetry, else the daily ZIP."""
    return _read_shadow_jsonl(shadow_first_pick_path(date), date, "shadow_first_pick.jsonl")


def read_twox_signal(date: str) -> list[dict[str, Any]]:
    """2x-signal rows for one session: live telemetry, else the daily ZIP."""
    return _read_shadow_jsonl(twox_signal_path(date), date, "twox_signal.jsonl")


def read_vwap_wave_shadow(date: str) -> list[dict[str, Any]]:
    """VWAP wave rows for one session: live telemetry, else the daily ZIP."""
    return _read_shadow_jsonl(
        shadow_vwap_wave_path(date), date, "shadow_vwap_wave.jsonl",
    )


def read_absorption_shadow(date: str) -> list[dict[str, Any]]:
    """Absorption reversal shadow rows for one session: live telemetry, else the daily ZIP."""
    return _read_shadow_jsonl(
        shadow_absorption_path(date), date, "shadow_absorption.jsonl",
    )


def record_absorption_shadow(events: list[dict[str, Any]]) -> None:
    """Append absorption shadow rows to each event's own session file."""
    by_day: dict[str, list[dict[str, Any]]] = {}
    for ev in events or ():
        stamp = str(ev.get("exitAt") or ev.get("barAt") or "")
        if _DATE_RE.fullmatch(stamp[:10]):
            by_day.setdefault(stamp[:10], []).append(ev)
    for day, rows in by_day.items():
        _append_shadow_rows(shadow_absorption_path(day), rows)


def read_with_day_gate_shadow(date: str) -> list[dict[str, Any]]:
    """Shadow with-day gate rows for one session: live telemetry, else the daily ZIP."""
    return _read_shadow_jsonl(
        shadow_with_day_gate_path(date), date, "shadow_with_day_gate.jsonl",
    )


def _read_premium_tape_from_zip(date: str) -> list[dict[str, Any]]:
    """Read premium_tape.jsonl from the finalized daily ZIP (after telemetry purge).

    The daily finalize (15:40 IST) bundles the tape into radar-<date>.zip and PURGES the intraday
    JSONL, so post-finalize the telemetry file is gone. EOD replay must then read the ZIP —
    otherwise generate_eod_trade_report returns no_tape for the day that just closed.
    """
    from app.services.radar_archive import archive_path

    try:
        zip_path = archive_path(date)
    except ValueError:
        return []
    if not zip_path.exists():
        return []
    out: list[dict[str, Any]] = []
    try:
        with zipfile.ZipFile(zip_path, "r") as archive:
            if "premium_tape.jsonl" not in archive.namelist():
                return []
            data = archive.read("premium_tape.jsonl")
    except (OSError, zipfile.BadZipFile):
        return []
    for raw in data.split(b"\n"):
        if not raw:
            continue
        try:
            row = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if isinstance(row, dict):
            out.append(row)
    return out


def read_premium_tape(date: str, *, max_bytes: int = 0) -> list[dict[str, Any]]:
    """Read a day's premium tape. ``max_bytes>0`` tail-caps the parse.

    Pre-throttle tapes reach 1GB+; a full parse of one takes ~8s and the downstream replay
    another ~13s, which blows the EOD-report request timeout. A generous tail cap keeps
    replay endpoints responsive on pathological historical tapes and is a no-op for the
    (now 10s-sampled) tapes produced going forward.

    After the daily finalize (15:40 IST) purges the intraday JSONL, fall back to the finalized ZIP so the
    EOD report for the just-closed day still works (regression: Sep 1 EOD read no_tape at 4pm).
    """
    tape = premium_tape_path(date)
    if tape.exists():
        if max_bytes and max_bytes > 0:
            return _read_jsonl_tail(tape, max_bytes=max_bytes)
        return _read_jsonl(tape)
    return _read_premium_tape_from_zip(date)


def read_alerts_tape(date: str) -> list[dict[str, Any]]:
    return _read_jsonl(alerts_tape_path(date))

def restore_local_base_history(*, now: datetime | None = None) -> dict[str, Any]:
    """Restore only medium-horizon bases; live ticks must still confirm a trigger."""
    current = _aware(now)
    date = current.strftime("%Y-%m-%d")
    cutoff = current - timedelta(seconds=2100)
    # Tail-read only: this runs on every startup and only needs the last ~35 min. Parsing the
    # whole intraday tape (which can be hundreds of MB late in the day) stalled startup and,
    # on a watchdog restart, produced a restart loop. The tail cap bounds it to a fixed size.
    tail_bytes = int(
        getattr(get_settings(), "radar_restore_tail_max_bytes", 67_108_864) or 0
    )
    batches = _read_jsonl_tail(premium_tape_path(date), max_bytes=tail_bytes)
    restored = 0
    keys: set[str] = set()
    from app.engines.explosion_detector import (
        _open_key,
        _record_local_base,
        _roll_session,
    )
    from app.models.schemas import Side

    # Initialize the detector's session before hydrating it. Otherwise its first live
    # tick sees an unset session date and clears the bases restored moments earlier.
    _roll_session(current)
    for batch in batches:
        ts = _parse_ts(batch.get("ts"))
        if ts is None or ts < cutoff or ts > current + timedelta(minutes=1):
            continue
        for contract in batch.get("contracts") or []:
            symbol = str(contract.get("symbol") or "").upper()
            side = str(contract.get("side") or "").upper()
            strike = _number(contract.get("strike"))
            premium = _number(contract.get("premium"))
            if not symbol or side not in {"CALL", "PUT"} or strike <= 0 or premium <= 0:
                continue
            full_key = _open_key(symbol, strike, Side(side))
            _record_local_base(full_key, ts, premium)
            keys.add(full_key)
            restored += 1
    return {
        "date": date,
        "sampleCount": restored,
        "contractCount": len(keys),
        "cutoff": cutoff.isoformat(),
    }



def scan_session_extremes_from_tape(
    *, now: datetime | None = None
) -> dict[str, Any]:
    """Pure read: first/min/max meaningful premium per contract from today's tape.

    Streams line by line (no lock, append-only file; a torn last line is skipped) so a
    full-day tape (~300 MB) costs a few seconds and bounded memory. Safe to run in a
    worker thread — touches no detector state. Apply with ``restore_session_extremes``.
    """
    current = _aware(now)
    date = current.strftime("%Y-%m-%d")
    path = premium_tape_path(date)
    extremes: dict[str, tuple[float, float, float]] = {}
    out: dict[str, Any] = {
        "date": date,
        "extremes": extremes,
        "sampleCount": 0,
        "batchCount": 0,
        "lastTs": None,
    }
    if not path.exists():
        return out
    from app.engines.explosion_detector import _open_key, session_move_min_baseline
    from app.models.schemas import Side

    from app.engines.explosion_detector import post_open_cutoff_reached

    floor = session_move_min_baseline()
    latest = current + timedelta(minutes=1)
    acc: dict[str, list[float]] = {}
    post_open_lows: dict[str, float] = {}
    out["postOpenLows"] = post_open_lows
    # Highest print after each contract's running low (tape order) — lets the detector
    # tell a peak that came before the low from a run off it after a restart.
    high_after_low: dict[str, float] = {}
    out["highAfterLow"] = high_after_low
    samples = 0
    batches = 0
    last_ts: datetime | None = None
    with path.open("rb") as handle:
        for raw in handle:
            if not raw.strip():
                continue
            try:
                batch = json.loads(raw)
            except (json.JSONDecodeError, UnicodeDecodeError):
                continue
            if not isinstance(batch, dict):
                continue
            ts = _parse_ts(batch.get("ts"))
            if ts is None or ts.strftime("%Y-%m-%d") != date or ts > latest:
                continue
            batches += 1
            last_ts = ts
            after_open = post_open_cutoff_reached(ts)
            for contract in batch.get("contracts") or []:
                if not isinstance(contract, dict):
                    continue
                symbol = str(contract.get("symbol") or "").upper()
                side = str(contract.get("side") or "").upper()
                strike = _number(contract.get("strike"))
                premium = _number(contract.get("premium"))
                # Micro prints never seed a baseline (same floor the live detector uses).
                if not symbol or side not in {"CALL", "PUT"} or strike <= 0 or premium < floor:
                    continue
                key = _open_key(symbol, strike, Side(side))
                if after_open:
                    prev = post_open_lows.get(key)
                    if prev is None or premium < prev:
                        post_open_lows[key] = premium
                row = acc.get(key)
                if row is None:
                    acc[key] = [premium, premium, premium]
                    high_after_low[key] = premium
                else:
                    if premium < row[1]:
                        row[1] = premium
                        high_after_low[key] = premium
                    elif premium > high_after_low.get(key, 0.0):
                        high_after_low[key] = premium
                    if premium > row[2]:
                        row[2] = premium
                samples += 1
    for key, (first, low, high) in acc.items():
        extremes[key] = (first, low, high)
    out["sampleCount"] = samples
    out["batchCount"] = batches
    out["lastTs"] = last_ts.isoformat() if last_ts else None
    return out


def _premium_series(
    date: str,
) -> tuple[
    dict[str, list[tuple[datetime, float]]],
    dict[str, dict[datetime, dict[str, Any]]],
]:
    series: dict[str, list[tuple[datetime, float]]] = defaultdict(list)
    observations: dict[str, dict[datetime, dict[str, Any]]] = defaultdict(dict)
    for batch in read_premium_tape(date):
        ts = _parse_ts(batch.get("ts"))
        if ts is None:
            continue
        for contract in batch.get("contracts") or []:
            key = str(contract.get("key") or "")
            premium = _number(contract.get("premium"))
            if key and premium > 0:
                series[key].append((ts, premium))
                observations[key][ts] = dict(contract)
    for rows in series.values():
        rows.sort(key=lambda item: item[0])
    return series, observations


def _hindsight_policy_eligibility(
    event: Mapping[str, Any],
    observation: Mapping[str, Any] | None,
    settings: Any,
) -> tuple[bool, str, dict[str, Any]]:
    """Apply scanner premium/moneyness policy at the hindsight event's base."""
    contract = dict(observation or {})
    key_parts = str(event.get("key") or "").split(":")
    symbol = str(contract.get("symbol") or (key_parts[0] if key_parts else "")).upper()
    side = str(contract.get("side") or (key_parts[1] if len(key_parts) > 1 else "")).upper()
    strike = _number(
        contract.get("strike")
        or (key_parts[2] if len(key_parts) > 2 else 0)
    )
    premium = _number(event.get("basePremium"))
    spot = _number(contract.get("spot"))
    atm = _number(contract.get("atmStrike"))
    policy = {
        "symbol": symbol,
        "side": side,
        "strike": strike,
        "basePremium": premium,
        "spot": spot,
        "atmStrike": atm,
    }

    minimum = float(getattr(settings, "min_option_premium_inr", 18.0) or 18.0)
    maximum = max(
        float(getattr(settings, "max_option_premium_inr", 300.0) or 300.0),
        float(getattr(settings, "explosion_max_premium_inr", 650.0) or 650.0),
    )
    peak_move = _number(event.get("peakMovePct"))
    cheap_minimum = float(
        getattr(settings, "explosion_cheap_rip_min_premium_inr", 12.0) or 12.0
    )
    cheap_peak = float(
        getattr(settings, "explosion_cheap_rip_min_peak_pct", 28.0) or 28.0
    )
    try:
        from app.engines.session_timing import in_open_premium_window

        if in_open_premium_window():
            cheap_minimum = min(
                cheap_minimum,
                float(
                    getattr(settings, "expiry_open_cheap_premium_min_inr", 10.0) or 10.0
                ),
            )
            cheap_peak = min(
                cheap_peak,
                float(
                    getattr(settings, "expiry_open_cheap_rip_min_peak_pct", 15.0) or 15.0
                ),
            )
    except Exception:
        pass
    if peak_move >= cheap_peak:
        minimum = min(minimum, cheap_minimum)
        maximum = max(
            maximum,
            float(getattr(settings, "explosion_ict_max_premium_inr", 0.0) or 0.0),
        )
    policy["premiumBand"] = {"min": minimum, "max": maximum}
    if premium < minimum:
        return False, "premium_below_min", policy
    if premium > maximum:
        return False, "premium_above_max", policy
    if side not in {"CALL", "PUT"} or strike <= 0 or spot <= 0 or atm <= 0:
        return False, "missing_moneyness_context", policy

    from app.engines.moneyness import (
        classify_moneyness,
        steps_from_atm,
        strike_step,
    )

    money = classify_moneyness(side, strike, spot, symbol=symbol, atm=atm)
    steps = abs(steps_from_atm(strike, spot, symbol, atm=atm))
    policy.update({"moneyness": money, "strikeStepsFromAtm": steps})
    if money != "OTM" or not bool(
        getattr(settings, "explosion_scan_atm_itm_only", True)
    ):
        return True, "eligible", policy

    step = strike_step(symbol)
    tolerance = float(
        getattr(settings, "moneyness_atm_tolerance_points", step) or step
    )
    shallow_steps = int(
        getattr(settings, "explosion_shallow_otm_history_steps", 1) or 1
    )
    policy["maxShallowOtmDistance"] = tolerance + step * max(0, shallow_steps)
    if abs(strike - atm) > policy["maxShallowOtmDistance"]:
        return False, "deep_otm", policy
    return True, "eligible_shallow_otm_history", policy


def _maximum_tree(values: list[float]) -> tuple[list[float], int]:
    size = 1
    while size < len(values):
        size *= 2
    tree = [float("-inf")] * (size * 2)
    tree[size:size + len(values)] = values
    for index in range(size - 1, 0, -1):
        tree[index] = max(tree[index * 2], tree[index * 2 + 1])
    return tree, size


def _range_maximum(
    tree: list[float],
    size: int,
    left: int,
    right: int,
) -> float:
    """Return the inclusive range maximum in O(log n)."""
    left += size
    right += size
    maximum = float("-inf")
    while left <= right:
        if left % 2 == 1:
            maximum = max(maximum, tree[left])
            left += 1
        if right % 2 == 0:
            maximum = max(maximum, tree[right])
            right -= 1
        left //= 2
        right //= 2
    return maximum


def _first_at_least(
    tree: list[float],
    size: int,
    left: int,
    right: int,
    target: float,
) -> int | None:
    """Find the first inclusive range index reaching target in O(log n)."""
    def search(node: int, node_left: int, node_right: int) -> int | None:
        if node_right < left or node_left > right or tree[node] < target:
            return None
        if node_left == node_right:
            return node_left
        midpoint = (node_left + node_right) // 2
        found = search(node * 2, node_left, midpoint)
        if found is not None:
            return found
        return search(node * 2 + 1, midpoint + 1, node_right)

    return search(1, 0, size - 1)


def _truth_events(
    key: str,
    samples: list[tuple[datetime, float]],
    *,
    flat_seconds: int,
    flat_range_pct: float,
    vertical_pct: float,
    lookahead_seconds: int,
) -> list[dict[str, Any]]:
    if len(samples) < 5:
        return []
    events: list[dict[str, Any]] = []
    suppress_until: datetime | None = None
    base_start_index = 0
    future_right = 1
    premiums_all = [premium for _, premium in samples]
    maximum_tree, maximum_tree_size = _maximum_tree(premiums_all)
    for index in range(3, len(samples) - 1):
        future_right = max(future_right, index + 1)
        while (
            future_right < len(samples)
            and (samples[future_right][0] - samples[index][0]).total_seconds()
            <= lookahead_seconds
        ):
            future_right += 1
        base_end = samples[index][0]
        if suppress_until and base_end <= suppress_until:
            continue
        while (
            base_start_index < index
            and (base_end - samples[base_start_index][0]).total_seconds() > flat_seconds
        ):
            base_start_index += 1
        base_rows = samples[base_start_index: index + 1]
        if len(base_rows) < 4:
            continue
        premiums = [row[1] for row in base_rows]
        base_low = min(premiums)
        base_high = max(premiums)
        if base_low <= 0 or (base_high - base_low) / base_low * 100.0 > flat_range_pct:
            continue
        target = base_low * (1.0 + vertical_pct / 100.0)
        future_last = future_right - 1
        if (
            future_last <= index
            or _range_maximum(
                maximum_tree,
                maximum_tree_size,
                index + 1,
                future_last,
            ) < target
        ):
            continue
        crossing_index = _first_at_least(
            maximum_tree,
            maximum_tree_size,
            index + 1,
            future_last,
            target,
        )
        if crossing_index is None:
            continue
        crossing = samples[crossing_index]
        peak = _range_maximum(
            maximum_tree,
            maximum_tree_size,
            index + 1,
            future_last,
        )
        event = {
            "key": key,
            "baseStartAt": base_rows[0][0].isoformat(),
            "baseEndAt": base_end.isoformat(),
            "basePremium": round(base_low, 4),
            "verticalAt": crossing[0].isoformat(),
            "verticalPremium": round(crossing[1], 4),
            "baseToVerticalSeconds": round(
                (crossing[0] - base_end).total_seconds(),
                1,
            ),
            "peakPremium": round(peak, 4),
            "peakMovePct": round((peak - base_low) / base_low * 100.0, 2),
        }
        events.append(event)
        suppress_until = crossing[0] + timedelta(seconds=flat_seconds)
    return events


def _archive_was_tradeable(row: Mapping[str, Any]) -> bool:
    """Whether retained causal radar evidence ever exposed this contract to selection."""
    alert = row.get("alert")
    if isinstance(alert, Mapping) and bool(alert.get("tradeable")):
        return True
    return any(
        bool(item.get("tradeable"))
        for item in (row.get("milestones") or [])
        if isinstance(item, Mapping)
    )


def _causal_selected_keys(
    date: str,
    archived: Mapping[str, Mapping[str, Any]],
) -> tuple[set[str], int]:
    """Return archived contracts selected after their first retained detection."""
    selected: set[str] = set()
    event_count = 0
    drain_deferred_funnel_rows()
    for event in _read_jsonl(funnel_path(date)):
        if str(event.get("event") or "").upper() != "SELECTED":
            continue
        event_count += 1
        key = str(event.get("key") or "")
        archive_row = archived.get(key)
        if archive_row is None:
            continue
        selected_at = _parse_ts(event.get("ts"))
        first_seen_at = _parse_ts(archive_row.get("firstSeenAt"))
        if first_seen_at is not None and (
            selected_at is None or selected_at < first_seen_at
        ):
            continue
        selected.add(key)
    return selected, event_count


def _precision_pct(candidate_keys: set[str], truth_keys: set[str]) -> float:
    return (
        round(len(candidate_keys & truth_keys) / len(candidate_keys) * 100.0, 1)
        if candidate_keys
        else 0.0
    )


def analyze_hindsight(
    date: str,
    *,
    flat_max_range_pct: float | None = None,
    vertical_min_move_pct: float | None = None,
    lookahead_seconds: int | None = None,
) -> dict[str, Any]:
    """Find actual FTV winners and compare them with archived radar lead time."""
    settings = get_settings()
    flat_range = (
        float(flat_max_range_pct)
        if flat_max_range_pct is not None
        else float(settings.radar_hindsight_flat_max_range_pct)
    )
    vertical = (
        float(vertical_min_move_pct)
        if vertical_min_move_pct is not None
        else float(settings.radar_hindsight_vertical_min_move_pct)
    )
    lookahead = (
        int(lookahead_seconds)
        if lookahead_seconds is not None
        else int(settings.radar_hindsight_lookahead_seconds)
    )
    series, observations = _premium_series(date)
    archived = {
        str(row.get("key") or ""): row
        for row in read_archive_entries(date)
    }
    truths: list[dict[str, Any]] = []
    excluded_truths: list[dict[str, Any]] = []
    raw_truth_count = 0
    for key, samples in series.items():
        events = _truth_events(
            key,
            samples,
            flat_seconds=int(settings.radar_hindsight_flat_window_seconds),
            flat_range_pct=flat_range,
            vertical_pct=vertical,
            lookahead_seconds=lookahead,
        )
        for event in events:
            raw_truth_count += 1
            base_end = _parse_ts(event.get("baseEndAt"))
            observation = (
                observations.get(key, {}).get(base_end)
                if base_end is not None
                else None
            )
            eligible, eligibility_reason, policy = _hindsight_policy_eligibility(
                event,
                observation,
                settings,
            )
            event["policyEligible"] = eligible
            event["policyEligibilityReason"] = eligibility_reason
            event["policy"] = policy
            if not eligible:
                event["capture"] = "EXCLUDED"
                excluded_truths.append(event)
                continue
            archive_row = archived.get(key)
            vertical_at = _parse_ts(event["verticalAt"])
            detection_at: datetime | None = None
            if archive_row:
                base_start = _parse_ts(event["baseStartAt"])
                candidates = [
                    _parse_ts(item.get("seenAt"))
                    for item in archive_row.get("milestones") or []
                ]
                candidates = [
                    item for item in candidates
                    if item is not None
                    and (base_start is None or item >= base_start)
                ]
                detection_at = min(candidates) if candidates else None
                if detection_at is None:
                    first_seen = _parse_ts(archive_row.get("firstSeenAt"))
                    if first_seen and (base_start is None or first_seen >= base_start):
                        detection_at = first_seen
            if detection_at and vertical_at:
                lead = (vertical_at - detection_at).total_seconds()
                capture = "EARLY" if lead >= 0 else "LATE"
            else:
                lead = None
                capture = "MISSED"
            event.update({
                "capture": capture,
                "detectionAt": detection_at.isoformat() if detection_at else None,
                "leadSeconds": round(lead, 1) if lead is not None else None,
            })
            truths.append(event)

    counts = Counter(event["capture"] for event in truths)
    truth_keys = {event["key"] for event in truths}
    archived_keys = set(archived)
    executable_keys = {
        key for key, row in archived.items()
        if _archive_was_tradeable(row)
    }
    selected_keys, selection_event_count = _causal_selected_keys(date, archived)
    detected_truths = counts["EARLY"] + counts["LATE"]
    by_side: dict[str, dict[str, int]] = {}
    by_symbol: dict[str, dict[str, int]] = {}
    for event in truths:
        parts = event["key"].split(":")
        symbol = parts[0] if parts else ""
        side = parts[1] if len(parts) > 1 else ""
        for bucket, label in ((by_symbol, symbol), (by_side, side)):
            row = bucket.setdefault(label, {"truth": 0, "early": 0, "late": 0, "missed": 0})
            row["truth"] += 1
            row[event["capture"].lower()] += 1

    outcomes = [dict(row.get("outcome") or {}) for row in archived.values()]
    outcome_counts = Counter(str(row.get("status") or "UNRESOLVED") for row in outcomes)
    return {
        "date": date,
        "generatedAt": _now().isoformat(),
        "thresholds": {
            "flatWindowSeconds": int(settings.radar_hindsight_flat_window_seconds),
            "flatMaxRangePct": flat_range,
            "verticalMinMovePct": vertical,
            "lookaheadSeconds": lookahead,
            "policyScope": "explosion premium band plus ATM/ITM and shallow-OTM history",
        },
        "rawTruthCount": raw_truth_count,
        "excludedTruthCount": len(excluded_truths),
        "excludedByReason": dict(Counter(
            event["policyEligibilityReason"] for event in excluded_truths
        )),
        "truthCount": len(truths),
        "earlyDetected": counts["EARLY"],
        "lateDetected": counts["LATE"],
        "missed": counts["MISSED"],
        "recallPct": round(detected_truths / len(truths) * 100.0, 1) if truths else 0.0,
        "earlyRecallPct": round(counts["EARLY"] / len(truths) * 100.0, 1) if truths else 0.0,
        # Compatibility aliases retain the original all-archive visibility scope.
        "precisionPct": _precision_pct(archived_keys, truth_keys),
        "falseAlertCount": len(archived_keys - truth_keys),
        "archivedRadarCount": len(archived_keys),
        "radarPrecisionPct": _precision_pct(archived_keys, truth_keys),
        "radarFalseAlertCount": len(archived_keys - truth_keys),
        "radarAlertCount": len(archived_keys),
        "executablePrecisionPct": _precision_pct(executable_keys, truth_keys),
        "executableFalseAlertCount": len(executable_keys - truth_keys),
        "executableRadarCount": len(executable_keys),
        "executableDefinition": (
            "contract had tradeable=true in its retained best alert or causal milestone"
        ),
        "visibilityOnlyCount": len(archived_keys - executable_keys),
        "selectedPrecisionPct": _precision_pct(selected_keys, truth_keys),
        "selectedFalseAlertCount": len(selected_keys - truth_keys),
        "selectedRadarCount": len(selected_keys),
        "selectionEventCount": selection_event_count,
        "selectedTelemetryAvailable": selection_event_count > 0,
        "precisionUnit": "unique option contract",
        "outcomes": dict(outcome_counts),
        "bySymbol": by_symbol,
        "bySide": by_side,
        "events": sorted(
            truths,
            key=lambda row: (row["capture"] == "MISSED", -_number(row["peakMovePct"])),
        ),
        "excludedEvents": sorted(
            excluded_truths,
            key=lambda row: -_number(row["peakMovePct"]),
        ),
    }


def record_funnel_state(
    snapshots: Mapping[str, Any],
    skipped: list[Mapping[str, Any]],
    *,
    now: datetime | None = None,
    cycle_id: str | None = None,
) -> int:
    """Persist deduplicated gate blockers for radar-to-order funnel review."""
    settings = get_settings()
    if not settings.radar_learning_enabled:
        return 0
    current = _aware(now)
    date = current.strftime("%Y-%m-%d")
    dedupe_seconds = max(1, int(settings.radar_funnel_dedupe_seconds))
    drain_deferred_funnel_rows()
    lines: list[str] = []
    with _lock:
        for raw in skipped:
            row = dict(raw)
            symbol = str(row.get("symbol") or "").upper()
            if not symbol:
                continue
            side = str(row.get("side") or "").upper()
            strike = _number(row.get("strike"))
            if symbol != "SESSION" and (not side or strike <= 0):
                snap = snapshots.get(symbol)
                alerts = getattr(snap, "explosionAlerts", None) or []
                if alerts:
                    side = side or str(alerts[0].get("side") or "").upper()
                    strike = strike or _number(alerts[0].get("strike"))
            key = (
                "SESSION"
                if symbol == "SESSION"
                else _contract_key(symbol, side, strike)
            )
            reason = str(row.get("reason") or "unknown")
            signature = f"{date}:{key}:{reason}"
            previous = _last_funnel_event.get(signature)
            if previous and (current - previous).total_seconds() < dedupe_seconds:
                continue
            lines.append(json.dumps(
                {
                    "ts": current.isoformat(),
                    "key": key,
                    "event": "GATED",
                    "symbol": symbol,
                    "side": side or None,
                    "strike": strike or None,
                    "stage": "SESSION_BLOCK" if symbol == "SESSION" else "GATE_BLOCK",
                    "cycleId": cycle_id,
                    "reason": reason,
                    "message": row.get("message"),
                    "mode": row.get("mode"),
                    "score": row.get("score"),
                    "tier": row.get("tier"),
                },
                default=str,
                separators=(",", ":"),
            ))
            _last_funnel_event[signature] = current
    _append_jsonl_lines(funnel_path(date), lines)
    return len(lines)


def record_funnel_gate_block(
    symbol: str,
    side: str,
    strike: float,
    reason: str,
    *,
    stage: str = "SELECTOR_GATE",
    cycle_id: str | None = None,
    now: datetime | None = None,
    extra: Mapping[str, Any] | None = None,
    dedupe_seconds: int | None = None,
) -> bool:
    """Persist one contract-level gate block for funnel RCA (selector/pretrade rejects)."""
    from app.engines.shadow_context import quiet as _shadow_quiet

    if _shadow_quiet():  # a shadow re-run of the selector must not add funnel rows
        return False
    settings = get_settings()
    if not settings.radar_learning_enabled:
        return False
    sym = str(symbol or "").upper()
    sd = str(side or "").upper()
    stk = _number(strike)
    if not sym or not sd or stk <= 0:
        return False
    reason_s = str(reason or "unknown")
    current = _aware(now)
    date = current.strftime("%Y-%m-%d")
    key = _contract_key(sym, sd, stk)
    if dedupe_seconds is None:
        dedupe_seconds = max(1, int(settings.radar_funnel_dedupe_seconds))
    else:
        dedupe_seconds = max(1, int(dedupe_seconds))
    signature = f"{date}:{key}:{reason_s}"
    with _lock:
        previous = _last_funnel_event.get(signature)
        if previous and (current - previous).total_seconds() < dedupe_seconds:
            return False
        _last_funnel_event[signature] = current
    row = {
        "ts": current.isoformat(),
        "key": key,
        "event": "GATED",
        "symbol": sym,
        "side": sd,
        "strike": stk,
        "stage": stage,
        "cycleId": cycle_id,
        "reason": reason_s,
    }
    if extra:
        for k, v in dict(extra).items():
            if k not in row and v is not None:
                row[k] = v
    # The selector runs on the event loop; file I/O there is what froze it.
    if _on_event_loop_thread():
        _defer_funnel_row(date, row)
    else:
        _append_jsonl(funnel_path(date), row)
    return True


def record_funnel_event(
    event: Mapping[str, Any],
    *,
    now: datetime | None = None,
    date: str | None = None,
) -> bool:
    """Append one exact funnel transition such as DETECTED/SELECTED/ENTERED/CLOSED."""
    from app.engines.shadow_context import quiet as _shadow_quiet

    if _shadow_quiet():  # a shadow re-run of the selector must not add funnel rows
        return False
    current = _aware(now)
    target_date = date or current.strftime("%Y-%m-%d")
    row = dict(event)
    if str(row.get("event") or "").upper() == "RANKED_OUT":
        dedupe_seconds = max(
            1,
            int(getattr(get_settings(), "radar_funnel_dedupe_seconds", 60) or 60),
        )
        signature = (
            f"{target_date}:RANKED_OUT:{row.get('key')}:{row.get('leaderKey')}"
        )
        with _lock:
            previous = _last_funnel_event.get(signature)
            if previous and (current - previous).total_seconds() < dedupe_seconds:
                return False
            _last_funnel_event[signature] = current
        _append_jsonl(
            funnel_path(target_date),
            {"ts": current.isoformat(), **row},
        )
        return True
    payload = {
        "ts": current.isoformat(),
        **row,
    }
    _append_jsonl(funnel_path(target_date), payload)
    return True


def build_funnel_report(date: str) -> dict[str, Any]:
    from app.services import trade_store

    radars = read_archive_entries(date)
    drain_deferred_funnel_rows()
    # After the daily finalize (15:40 IST) the intraday file is purged into the ZIP — read it there,
    # or every finished day reports 0 blocked / 0 selected (Dec 22).
    blocked_rows = _read_shadow_jsonl(funnel_path(date), date, "funnel_events.jsonl")
    trades = list((trade_store.get_day_detail(date) or {}).get("trades") or [])
    blockers: dict[str, list[dict[str, Any]]] = defaultdict(list)
    events_by_key: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in blocked_rows:
        key = str(row.get("key") or "")
        events_by_key[key].append(row)
        if row.get("event") == "GATED" or str(row.get("stage") or "").endswith("BLOCK"):
            blockers[key].append(row)
    trades_by_key: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for trade in trades:
        symbol = str(trade.get("symbol") or "").upper()
        side = str(trade.get("side") or "").upper()
        strike = _number(trade.get("strike"))
        if symbol and side and strike > 0:
            trades_by_key[_contract_key(symbol, side, strike)].append(trade)

    rows: list[dict[str, Any]] = []
    for radar in radars:
        key = str(radar.get("key") or "")
        detected_at = _parse_ts(radar.get("firstSeenAt"))

        def is_causal(row: Mapping[str, Any], timestamp_key: str) -> bool:
            if detected_at is None:
                return True
            timestamp = _parse_ts(row.get(timestamp_key))
            return timestamp is not None and timestamp >= detected_at

        matched_trades = [
            trade for trade in trades_by_key.get(key) or []
            if is_causal(trade, "openedAt")
        ]
        matched_blocks = [
            item for item in blockers.get(key) or []
            if is_causal(item, "ts")
        ]
        matched_events = [
            item for item in events_by_key.get(key) or []
            if is_causal(item, "ts")
        ]
        closed = [trade for trade in matched_trades if str(trade.get("status")) == "CLOSED"]
        rows.append({
            "key": key,
            "detectedAt": radar.get("firstSeenAt"),
            "bestTier": radar.get("tier"),
            "blocked": bool(matched_blocks),
            "selected": any(item.get("event") == "SELECTED" for item in matched_events),
            "rankedOut": any(
                item.get("event") == "RANKED_OUT" for item in matched_events
            ),
            "orderRejected": any(
                item.get("event") == "ORDER_REJECTED" for item in matched_events
            ),
            "blockers": sorted({
                str(item.get("reason") or "unknown")
                for item in matched_blocks
            }),
            "entered": bool(matched_trades),
            "tradeCount": len(matched_trades),
            "closed": bool(closed),
            "pnlInr": round(sum(_number(item.get("pnlInr")) for item in closed), 2),
            "tradeOutcome": (
                "WIN" if sum(_number(item.get("pnlInr")) for item in closed) > 0
                else ("LOSS" if closed else None)
            ),
            "radarOutcome": radar.get("outcome") or {},
            "timeline": matched_events,
        })
    entered = sum(1 for row in rows if row["entered"])
    blocked = sum(1 for row in rows if row["blocked"])
    selected = sum(1 for row in rows if row["selected"])
    ranked_out = sum(1 for row in rows if row["rankedOut"])
    order_rejected = sum(1 for row in rows if row["orderRejected"])
    wins = sum(1 for row in rows if row["tradeOutcome"] == "WIN")
    return {
        "date": date,
        "detected": len(rows),
        "blocked": blocked,
        "selected": selected,
        "rankedOut": ranked_out,
        "orderRejected": order_rejected,
        "entered": entered,
        "closedWins": wins,
        "detectionToEntryPct": round(entered / len(rows) * 100.0, 1) if rows else 0.0,
        "detectionToSelectionPct": round(selected / len(rows) * 100.0, 1)
        if rows else 0.0,
        "selectionToEntryPct": round(entered / selected * 100.0, 1)
        if selected else 0.0,
        "entryWinRatePct": round(wins / entered * 100.0, 1) if entered else 0.0,
        "sessionBlocks": [
            row for row in blocked_rows if row.get("key") == "SESSION"
        ],
        "rows": rows,
    }


def backup_archive(path: Path) -> dict[str, Any]:
    """Copy a finalized archive to a mounted backup dir and/or S3."""
    settings = get_settings()
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    destinations: list[str] = []
    errors: list[str] = []
    attempts = 0
    backup_dir = str(settings.radar_backup_dir or "").strip()
    if backup_dir:
        try:
            target_dir = Path(backup_dir)
            target_dir.mkdir(parents=True, exist_ok=True)
            target = target_dir / path.name
            target_matches = (
                target.exists()
                and target.stat().st_size == path.stat().st_size
                and hashlib.sha256(target.read_bytes()).hexdigest() == digest
            )
            if not target_matches:
                shutil.copy2(path, target)
            if hashlib.sha256(target.read_bytes()).hexdigest() != digest:
                raise OSError("Local backup checksum verification failed")
            destinations.append(str(target))
        except OSError as exc:
            errors.append(f"directory: {exc}")

    bucket = str(settings.radar_backup_s3_bucket or "").strip()
    if bucket:
        prefix = str(settings.radar_backup_s3_prefix or "").strip("/")
        key = f"{prefix}/{path.name}" if prefix else path.name
        try:
            import boto3

            client = boto3.client("s3")
            remote = f"s3://{bucket}/{key}"
            verify_head = bool(
                getattr(settings, "radar_backup_verify_head", True)
            )
            already_uploaded = False
            if verify_head and hasattr(client, "head_object"):
                try:
                    head = client.head_object(Bucket=bucket, Key=key)
                    metadata = {
                        str(name).lower(): str(value)
                        for name, value in (head.get("Metadata") or {}).items()
                    }
                    already_uploaded = (
                        int(head.get("ContentLength") or -1) == path.stat().st_size
                        and metadata.get("sha256") == digest
                    )
                except Exception:
                    already_uploaded = False
            if already_uploaded:
                destinations.append(remote)
            else:
                retry_max = max(
                    1,
                    int(getattr(settings, "radar_backup_retry_max", 3) or 3),
                )
                retry_base = max(
                    0.0,
                    float(
                        getattr(settings, "radar_backup_retry_base_seconds", 1.0)
                        or 0.0
                    ),
                )
                last_error: Exception | None = None
                for attempt in range(1, retry_max + 1):
                    attempts = attempt
                    try:
                        client.upload_file(
                            str(path),
                            bucket,
                            key,
                            ExtraArgs={"Metadata": {"sha256": digest}},
                        )
                        if verify_head and hasattr(client, "head_object"):
                            head = client.head_object(Bucket=bucket, Key=key)
                            metadata = {
                                str(name).lower(): str(value)
                                for name, value in (head.get("Metadata") or {}).items()
                            }
                            if (
                                int(head.get("ContentLength") or -1) != path.stat().st_size
                                or metadata.get("sha256") != digest
                            ):
                                raise OSError("S3 upload checksum verification failed")
                        destinations.append(remote)
                        last_error = None
                        break
                    except Exception as exc:
                        last_error = exc
                        if attempt < retry_max and retry_base > 0:
                            time.sleep(retry_base * (2 ** (attempt - 1)))
                if last_error is not None:
                    raise last_error
        except Exception as exc:
            errors.append(f"s3: {exc}")

    try:
        from app.services.radar_health import record_backup

        record_backup(
            destination=", ".join(destinations) or "not_configured",
            file_name=path.name,
            success=not errors,
            error="; ".join(errors) or None,
        )
    except Exception:
        pass
    return {
        "success": not errors,
        "configured": bool(backup_dir or bucket),
        "destinations": destinations,
        "errors": errors,
        "attempts": attempts,
        "sha256": digest,
    }


def _prune_learning_files(
    now: datetime | None = None,
    *,
    protect_dates: frozenset[str] | None = None,
) -> None:
    current = _aware(now)
    retention_days = max(1, int(get_settings().radar_archive_retention_days))
    cutoff = current.date() - timedelta(days=retention_days)
    protected = protect_dates or frozenset()
    for path in _telemetry_dir().glob("*.jsonl"):
        date = path.name.split(".", 1)[0]
        if date in protected:
            continue
        try:
            parsed = datetime.strptime(date, "%Y-%m-%d").date()
        except ValueError:
            continue
        if parsed < cutoff:
            path.unlink(missing_ok=True)
            path.with_suffix(path.suffix + ".lock").unlink(missing_ok=True)


def _backup_status_path(date: str) -> Path:
    return archive_path(date).with_suffix(".backup.json")


def _write_backup_status(date: str, status: Mapping[str, Any]) -> None:
    path = _backup_status_path(date)
    fd, temporary_name = tempfile.mkstemp(
        prefix=f".{path.name}.",
        suffix=".tmp",
        dir=path.parent,
    )
    os.close(fd)
    temporary = Path(temporary_name)
    try:
        temporary.write_text(json.dumps(dict(status), indent=2), encoding="utf-8")
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def radar_review_is_current(date: str) -> bool:
    path = archive_path(date)
    status_path = _backup_status_path(date)
    if not path.exists() or not status_path.exists():
        return False
    try:
        status = json.loads(status_path.read_text(encoding="utf-8"))
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        return bool(status.get("success") and status.get("sha256") == digest)
    except (OSError, json.JSONDecodeError):
        return False


def finalize_daily_review(date: str) -> dict[str, Any]:
    with _exclusive_operation(_finalize_lock, "Radar finalization"):
        return _finalize_daily_review_unlocked(date)


def _finalize_daily_review_unlocked(date: str) -> dict[str, Any]:
    """Bundle tape, scorecard, funnel, and replay inputs into the canonical daily ZIP."""
    # Seal first: rows written while (or after) the tape is read would be purged unbundled,
    # or start a partial intraday file that later reads prefer over the ZIP.
    seal_session_telemetry(date)
    settings = get_settings()
    analysis_only = bool(
        getattr(settings, "radar_analysis_only_storage", True)
    )
    scorecard = analyze_hindsight(date)
    funnel = build_funnel_report(date)
    artifacts: dict[str, bytes | str] = {
        "scorecard.json": json.dumps(scorecard, indent=2),
        "funnel.json": json.dumps(funnel, indent=2),
    }
    if (
        not analysis_only
        and bool(getattr(settings, "ftv_premium_calibration_enabled", False))
    ):
        try:
            from app.engines.ftv_premium_calibration import (
                build_and_persist_premium_calibration,
            )

            calibration = build_and_persist_premium_calibration(force=True)
            artifacts["ftv_premium_calibration.json"] = json.dumps(
                calibration, indent=2,
            )
        except Exception as exc:
            logger.warning("FTV premium calibration refresh failed: %s", exc)
    tape = premium_tape_path(date)
    if tape.exists():
        artifacts["premium_tape.jsonl"] = _read_bytes_locked(tape)
    if not analysis_only:
        alerts_file = alerts_tape_path(date)
        if alerts_file.exists():
            artifacts["alerts_tape.jsonl"] = _read_bytes_locked(alerts_file)
        pipeline_file = pipeline_history_path(date)
        if pipeline_file.exists():
            artifacts["pipeline_history.jsonl"] = _read_bytes_locked(pipeline_file)
    shadow_file = shadow_steady_climb_path(date)
    if shadow_file.exists():
        artifacts["shadow_steady_climb.jsonl"] = _read_bytes_locked(shadow_file)
    shadow_exit_file = shadow_exit_path(date)
    if shadow_exit_file.exists():
        artifacts["shadow_exit.jsonl"] = _read_bytes_locked(shadow_exit_file)
    dip_entry_file = shadow_dip_entry_path(date)
    if dip_entry_file.exists():
        artifacts["shadow_dip_entry.jsonl"] = _read_bytes_locked(dip_entry_file)
    against_trend_file = shadow_against_trend_path(date)
    if against_trend_file.exists():
        artifacts["shadow_against_trend.jsonl"] = _read_bytes_locked(against_trend_file)
    early_window_file = shadow_early_window_path(date)
    if early_window_file.exists():
        artifacts["shadow_early_window.jsonl"] = _read_bytes_locked(early_window_file)
    lift_file = shadow_index_turn_lift_path(date)
    if lift_file.exists():
        artifacts["shadow_index_turn_lift.jsonl"] = _read_bytes_locked(lift_file)
    chase_file = shadow_chase_path(date)
    if chase_file.exists():
        artifacts["shadow_chase.jsonl"] = _read_bytes_locked(chase_file)
    with_day_gate_file = shadow_with_day_gate_path(date)
    if with_day_gate_file.exists():
        artifacts["shadow_with_day_gate.jsonl"] = _read_bytes_locked(with_day_gate_file)
    opening_drive_file = shadow_opening_drive_path(date)
    if opening_drive_file.exists():
        artifacts["shadow_opening_drive.jsonl"] = _read_bytes_locked(opening_drive_file)
    day_cont_file = shadow_day_continuation_path(date)
    if day_cont_file.exists():
        artifacts["shadow_day_continuation.jsonl"] = _read_bytes_locked(day_cont_file)
    open_v2_file = shadow_open_setup_v2_path(date)
    if open_v2_file.exists():
        artifacts["shadow_open_setup_v2.jsonl"] = _read_bytes_locked(open_v2_file)
    strong_index_file = shadow_strong_index_path(date)
    if strong_index_file.exists():
        artifacts["shadow_strong_index.jsonl"] = _read_bytes_locked(strong_index_file)
    base_depth_file = shadow_base_depth_path(date)
    if base_depth_file.exists():
        artifacts["shadow_base_depth.jsonl"] = _read_bytes_locked(base_depth_file)
    lifecycle_file = shadow_base_lifecycle_path(date)
    if lifecycle_file.exists():
        artifacts["shadow_base_lifecycle.jsonl"] = _read_bytes_locked(lifecycle_file)
    vwap_file = shadow_vwap_wave_path(date)
    if vwap_file.exists():
        artifacts["shadow_vwap_wave.jsonl"] = _read_bytes_locked(vwap_file)
    plus50_file = shadow_plus50_path(date)
    if plus50_file.exists():
        artifacts["shadow_plus50.jsonl"] = _read_bytes_locked(plus50_file)
    first_pick_file = shadow_first_pick_path(date)
    if first_pick_file.exists():
        artifacts["shadow_first_pick.jsonl"] = _read_bytes_locked(first_pick_file)
    twox_file = twox_signal_path(date)
    if twox_file.exists():
        artifacts["twox_signal.jsonl"] = _read_bytes_locked(twox_file)
    depth_file = depth_tape_path(date)
    if depth_file.exists():
        artifacts["depth_tape.jsonl"] = _read_bytes_locked(depth_file)
    footprint_file = footprint_path(date)
    if footprint_file.exists():
        artifacts["footprint.jsonl"] = _read_bytes_locked(footprint_file)
    absorption_file = shadow_absorption_path(date)
    if absorption_file.exists():
        artifacts["shadow_absorption.jsonl"] = _read_bytes_locked(absorption_file)
    drain_deferred_funnel_rows()
    funnel_file = funnel_path(date)
    if funnel_file.exists():
        artifacts["funnel_events.jsonl"] = _read_bytes_locked(funnel_file)
        if bool(getattr(settings, "rejection_followup_enabled", True)) and tape.exists():
            try:
                from app.services.rejection_followup import (
                    build_rejection_followups,
                    followups_jsonl,
                    iter_jsonl,
                )

                # Streams the tape once; only rejected contracts are kept in memory.
                followups = build_rejection_followups(
                    _read_jsonl(funnel_file), iter_jsonl(tape),
                )
                artifacts["rejection_followups.jsonl"] = followups_jsonl(followups)
            except Exception as exc:  # never block finalize on RCA extras
                logger.warning("Rejection follow-up build failed for %s: %s", date, exc)
    tape_present = tape.exists()
    path = add_archive_artifacts(date, artifacts)
    tape_bundled = False
    try:
        with zipfile.ZipFile(path, "r") as archive:
            tape_bundled = "premium_tape.jsonl" in archive.namelist()
    except (OSError, zipfile.BadZipFile):
        tape_bundled = False
    backup = backup_archive(path)
    _write_backup_status(
        date,
        {
            **backup,
            "date": date,
            "archive": path.name,
            "recordedAt": _now().isoformat(),
        },
    )
    purged: list[str] = []
    protect_from_prune = False
    if bool(getattr(settings, "radar_purge_telemetry_after_finalize", True)):
        require_tape = bool(
            getattr(settings, "radar_purge_requires_bundled_premium_tape", True)
        )
        if require_tape and tape_present and not tape_bundled:
            logger.warning(
                "Skipping telemetry purge for %s: premium tape exists on disk "
                "but was not bundled into %s",
                date,
                path.name,
            )
            protect_from_prune = True
        else:
            purged = purge_session_telemetry(date)
    _prune_learning_files(
        protect_dates=frozenset({date}) if protect_from_prune else None,
    )
    try:
        from app.services.radar_health import record_component_success

        record_component_success(
            "dailyRadarReview",
            detail={
                "date": date,
                "truthCount": scorecard["truthCount"],
                "recallPct": scorecard["recallPct"],
                "backup": backup,
            },
        )
    except Exception:
        pass
    return {
        "date": date,
        "archive": str(path),
        "scorecard": scorecard,
        "funnel": funnel,
        "backup": backup,
        "analysisOnly": analysis_only,
        "premiumTapeBundled": tape_bundled,
        "purgedTelemetry": purged,
    }


def finalize_pending_reviews(
    *,
    now: datetime | None = None,
    limit: int = 365,
) -> list[dict[str, Any]]:
    """Crash recovery: finalize recent prior-session ZIPs missing their scorecard."""
    current_date = _aware(now).strftime("%Y-%m-%d")
    pending: list[str] = []
    for path in sorted(get_archive_dir().glob("radar-*.zip"), reverse=True):
        date = path.stem.removeprefix("radar-")
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date) or date >= current_date:
            continue
        try:
            with zipfile.ZipFile(path, "r") as archive:
                archive.testzip()
            if radar_review_is_current(date):
                continue
        except (OSError, json.JSONDecodeError, zipfile.BadZipFile) as exc:
            try:
                from app.services.radar_health import record_component_error

                record_component_error("dailyRadarRecovery", exc)
            except Exception:
                pass
            continue
        pending.append(date)
        if len(pending) >= max(1, limit):
            break
    return [finalize_daily_review(date) for date in reversed(pending)]


def run_detector_replay_isolated(date: str) -> dict[str, Any]:
    with _exclusive_operation(_detector_replay_lock, "Detector replay"):
        return _run_detector_replay_isolated_unlocked(date)


def _run_detector_replay_isolated_unlocked(date: str) -> dict[str, Any]:
    """Replay via a subprocess so production detector globals cannot affect live state."""
    premium_tape_path(date)  # strict date validation
    backend_dir = Path(__file__).resolve().parents[2]
    script = backend_dir / "scripts" / "replay_radar_day.py"
    settings = get_settings()
    env = os.environ.copy()
    env["TRADE_STORE_DIR"] = str(settings.trade_store_dir)
    env["RADAR_ARCHIVE_DIR"] = str(settings.radar_archive_dir or "")
    env["PYTHONPATH"] = os.pathsep.join(
        value
        for value in (str(backend_dir), env.get("PYTHONPATH", ""))
        if value
    )
    with tempfile.TemporaryDirectory(prefix="radar-replay-") as directory:
        output = Path(directory) / "report.json"
        completed = subprocess.run(
            [
                sys.executable,
                str(script),
                "--date",
                date,
                "--output",
                str(output),
            ],
            cwd=backend_dir,
            check=False,
            capture_output=True,
            text=True,
            timeout=180,
            env=env,
        )
        if completed.returncode != 0:
            error = completed.stderr.strip() or completed.stdout.strip()
            raise RuntimeError(f"Detector replay failed: {error[:1000]}")
        return json.loads(output.read_text(encoding="utf-8"))


def reset_learning_state_for_tests() -> None:
    _sealed_dates.clear()
    _seal_disk_checked.clear()
    with _lock:
        _last_tape_sample.clear()
        _last_pipeline_event.clear()
        _last_funnel_event.clear()
    with _deferred_funnel_lock:
        _deferred_funnel_rows.clear()
