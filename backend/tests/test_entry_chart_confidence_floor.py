"""Entry floor on chart confidence: same for CE and PE, off before 09:45, missing data never blocks."""

from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from app.config import Settings
from app.engines.auto_trader import entry_chart_confidence_floor_blocks
from app.models.schemas import Side

IST = ZoneInfo("Asia/Kolkata")
NOON = datetime(2026, 12, 21, 12, 0, tzinfo=IST)


@pytest.mark.parametrize("side", [Side.CALL, Side.PUT])
@pytest.mark.parametrize(
    "conf,blocked",
    [(40.0, True), (69.8, True), (74.9, True), (75.0, False), (75.8, False), (99.0, False)],
)
def test_floor_blocks_below_75(side, conf, blocked):
    # Rule has no side input: CE and PE get the identical verdict.
    got, reason = entry_chart_confidence_floor_blocks(conf, NOON, Settings())
    assert got is blocked
    if blocked:
        assert reason.startswith("chart_confidence_below_entry_min")


@pytest.mark.parametrize("side", [Side.CALL, Side.PUT])
def test_open_book_window_untouched(side):
    open_time = datetime(2026, 12, 21, 9, 30, tzinfo=IST)
    assert entry_chart_confidence_floor_blocks(50.0, open_time, Settings())[0] is False
    at_945 = datetime(2026, 12, 21, 9, 45, tzinfo=IST)
    assert entry_chart_confidence_floor_blocks(50.0, at_945, Settings())[0] is True


@pytest.mark.parametrize("side", [Side.CALL, Side.PUT])
def test_missing_confidence_never_blocks(side):
    assert entry_chart_confidence_floor_blocks(0.0, NOON, Settings())[0] is False


@pytest.mark.parametrize("side", [Side.CALL, Side.PUT])
def test_switch_off(side):
    s = Settings(entry_min_chart_confidence_enabled=False)
    assert entry_chart_confidence_floor_blocks(50.0, NOON, s)[0] is False


# ── half size between the floor and 90 ──────────────────────────────────────

from app.engines.auto_trader import entry_chart_confidence_lots


@pytest.mark.parametrize("side", [Side.CALL, Side.PUT])
@pytest.mark.parametrize(
    "lots,conf,expected",
    [(4, 80.0, 2), (5, 89.9, 2), (2, 75.0, 1), (1, 80.0, 1), (4, 90.0, 4), (4, 99.0, 4), (4, 0.0, 4)],
)
def test_half_size_band(side, lots, conf, expected):
    assert entry_chart_confidence_lots(lots, conf, NOON, Settings(entry_half_size_chart_confidence_enabled=True)) == expected


@pytest.mark.parametrize("side", [Side.CALL, Side.PUT])
def test_half_size_off_in_open_window_and_by_switch(side):
    open_time = datetime(2026, 12, 21, 9, 30, tzinfo=IST)
    on = Settings(entry_half_size_chart_confidence_enabled=True)
    assert entry_chart_confidence_lots(4, 80.0, open_time, on) == 4
    off = Settings()
    assert entry_chart_confidence_lots(4, 80.0, NOON, off) == 4


@pytest.mark.parametrize("side", [Side.CALL, Side.PUT])
def test_half_size_off_by_default_full_budget(side):
    assert Settings().entry_half_size_chart_confidence_enabled is False
    assert entry_chart_confidence_lots(4, 80.0, NOON, Settings()) == 4
