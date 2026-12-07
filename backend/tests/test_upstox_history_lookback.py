"""1m history must reach the previous trading session (Mon Dec 7 2026: a 2-day lookback
reached Saturday, so index 5m RSI/MACD read 50/0 until ~12:10)."""

from __future__ import annotations

import asyncio
from datetime import datetime
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

import pytest

import app.services.upstox as up
from tests.mock_defaults import settings_mock

IST = ZoneInfo("Asia/Kolkata")


class _Monday(datetime):
    @classmethod
    def now(cls, tz=None):
        return datetime(2026, 12, 7, 10, 15, tzinfo=IST)


def _from_date(settings) -> str:
    client = up.UpstoxClient.__new__(up.UpstoxClient)
    client.settings = settings
    client._get = AsyncMock(return_value={"candles": []})
    with patch.object(up, "datetime", _Monday):
        asyncio.run(client.get_historical_candles("NSE_INDEX|Nifty 50", count=300, force_refresh=True))
    url = client._get.call_args.args[0]
    to_date, from_date = url.rstrip("/").split("/")[-2:]
    assert to_date == "2026-12-07"
    return from_date


def test_monday_lookback_reaches_previous_friday() -> None:
    s = settings_mock(upstox_candles_chronological_enabled=False)
    assert _from_date(s) <= "2026-12-04"


@pytest.mark.parametrize("days,expected", [(2, "2026-12-05"), (6, "2026-12-01")])
def test_lookback_is_configurable(days: int, expected: str) -> None:
    s = settings_mock(upstox_candles_chronological_enabled=False, upstox_historical_lookback_days=days)
    assert _from_date(s) == expected


def test_default_setting_covers_weekend_plus_holidays() -> None:
    from app.config import Settings

    assert Settings().upstox_historical_lookback_days >= 5
