"""Empty / partly restored dailyStrategy must not drop a known day mode or tier."""

from __future__ import annotations

from unittest.mock import patch


def test_empty_daily_strategy_keeps_session_day_mode_and_tier():
    from types import SimpleNamespace

    from app.engines import entry_day_adaptive as eda

    limits = SimpleNamespace(dayMode="CHOP DAY", confidenceTier="LOW")
    state = SimpleNamespace(dailyStrategy={})
    with patch("app.engines.daily_18pct_strategy.get_session_limits", return_value=limits):
        assert eda._resolve_day_mode("", state) == "CHOP DAY"
        assert eda._resolve_confidence_tier("", state) == "LOW"
    state = SimpleNamespace(dailyStrategy={"dayMode": "trend day", "confidenceTier": "high"})
    with patch("app.engines.daily_18pct_strategy.get_session_limits", return_value=limits):
        assert eda._resolve_day_mode("", state) == "TREND DAY"
        assert eda._resolve_confidence_tier("", state) == "HIGH"


