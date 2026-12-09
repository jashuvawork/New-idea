"""Process start time + what was restored from disk at startup (deployment HUD)."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Mapping
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")

STARTED_AT = datetime.now(IST)
_restores: dict[str, dict[str, Any]] = {}


def record_startup_restore(name: str, summary: Mapping[str, Any]) -> None:
    _restores[name] = {**dict(summary), "at": datetime.now(IST).isoformat()}


def process_status(now: datetime | None = None) -> dict[str, Any]:
    current = now or datetime.now(IST)
    return {
        "startedAt": STARTED_AT.isoformat(),
        "uptimeSeconds": int(max(0.0, (current - STARTED_AT).total_seconds())),
        "startupRestores": {k: dict(v) for k, v in _restores.items()},
    }
