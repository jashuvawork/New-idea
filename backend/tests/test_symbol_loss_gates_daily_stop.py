"""Owner rule: a loss below the 25 % daily loss stop never blocks the next trade; the
symbol post-loss gates (cooldown, breadth alignment, score penalty) arm only once today's
realized loss crosses it. CALL and PUT paired."""

from __future__ import annotations

from unittest.mock import patch

import pytest

from app.engines import symbol_cooldown as sc
from app.engines.capital_allocator import resolve_daily_loss_stop_inr
from app.engines.symbol_cooldown import (
    entry_score_penalty,
    loss_gates_active,
    record_symbol_result,
    requires_breadth_alignment,
    reset_symbol_cooldowns,
    side_aligned_with_breadth,
    symbol_in_cooldown,
)


@pytest.fixture(autouse=True)
def _clean():
    reset_symbol_cooldowns()
    yield
    reset_symbol_cooldowns()


def _settings(**kw):
    s = sc.get_settings().model_copy()
    s.auto_trading_enabled = True
    for k, v in kw.items():
        setattr(s, k, v)
    return s


def test_daily_stop_is_25pct_of_book():
    s = sc.get_settings()
    assert s.daily_loss_stop_capital_pct == 0.25
    assert s.symbol_loss_gates_require_daily_loss_stop is True
    assert resolve_daily_loss_stop_inr() > 0


@pytest.mark.parametrize("side,against", [("CALL", "BEARISH"), ("PUT", "BULLISH")])
def test_small_loss_does_not_block_next_trade(side, against):
    with patch("app.engines.symbol_cooldown.get_settings", return_value=_settings()):
        record_symbol_result("NIFTY", -182, "explosion_peak_keep_trail")
        assert side_aligned_with_breadth(side, against) is False  # breadth disagrees...
        assert requires_breadth_alignment("NIFTY") is False       # ...but no gate below 25 %
        assert entry_score_penalty("NIFTY") == 0
        assert symbol_in_cooldown("NIFTY") == (False, "ok")
        assert loss_gates_active() is False


@pytest.mark.parametrize("side", ["CALL", "PUT"])
def test_several_losses_still_under_25pct_do_not_block(side):
    stop = resolve_daily_loss_stop_inr()
    with patch("app.engines.symbol_cooldown.get_settings", return_value=_settings()):
        for _ in range(3):
            record_symbol_result("SENSEX", -(stop * 0.3), "adaptive_stop_loss")  # 90 % of stop
        assert requires_breadth_alignment("SENSEX") is False
        assert symbol_in_cooldown("SENSEX")[0] is False


@pytest.mark.parametrize("side,against", [("CALL", "BEARISH"), ("PUT", "BULLISH")])
def test_loss_past_25pct_arms_the_gates(side, against):
    stop = resolve_daily_loss_stop_inr()
    with patch("app.engines.symbol_cooldown.get_settings", return_value=_settings()):
        record_symbol_result("NIFTY", -(stop + 1), "adaptive_stop_loss")
        assert loss_gates_active() is True
        assert requires_breadth_alignment("NIFTY") is True
        assert side_aligned_with_breadth(side, against) is False
        assert entry_score_penalty("NIFTY") == 5
        assert symbol_in_cooldown("NIFTY")[0] is True


def test_wins_offset_losses_toward_the_stop():
    stop = resolve_daily_loss_stop_inr()
    with patch("app.engines.symbol_cooldown.get_settings", return_value=_settings()):
        record_symbol_result("NIFTY", stop * 0.5, "explosion_tp_rung_floor")
        record_symbol_result("NIFTY", -(stop + 1), "adaptive_stop_loss")  # net −50 % of stop
        assert loss_gates_active() is False


def test_switch_off_restores_any_loss_gates():
    with patch("app.engines.symbol_cooldown.get_settings",
               return_value=_settings(symbol_loss_gates_require_daily_loss_stop=False)):
        record_symbol_result("NIFTY", -182, "explosion_peak_keep_trail")
        assert requires_breadth_alignment("NIFTY") is True
        assert entry_score_penalty("NIFTY") == 5
