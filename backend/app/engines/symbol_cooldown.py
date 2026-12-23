"""Per-symbol cooldown and re-entry quality after losses."""

from datetime import datetime, timedelta
from typing import Optional
from zoneinfo import ZoneInfo

from app.config import get_settings

IST = ZoneInfo("Asia/Kolkata")

_cooldown_until: dict[str, datetime] = {}
_consecutive_losses: dict[str, int] = {}
_last_win_at: dict[str, Optional[datetime]] = {}
_session_date: Optional[str] = None
_session_realized_pnl: float = 0.0


def _roll_session() -> None:
    """Loss streaks, cooldowns and win stamps are per session (IST day).

    Every sibling brake (whipsaw, chop, directional lock, instrument cooldown, pre-order
    suppression) already rolls at the day boundary; this one did not. A process that lived
    across midnight kept yesterday's streak: Dec 21's one −₹182 NIFTY loss made every
    NIFTY CALL on Dec 22 require bullish breadth (1,007 blocks from 10:00) plus a +5
    score penalty, with no trade taken that day. Startup replay already scopes to today.
    """
    global _session_date, _session_realized_pnl
    today = datetime.now(IST).strftime("%Y-%m-%d")
    if _session_date != today:
        _session_date = today
        _session_realized_pnl = 0.0
        _cooldown_until.clear()
        _consecutive_losses.clear()
        _last_win_at.clear()

_EMERGENCY_EXITS = frozenset({
    "simple_emergency_inr_stop",
    "explosion_emergency_stop",
    "explosion_stop_loss",
    "adaptive_stop_loss",
    "explosion_planned_stop_hit",
    "simple_stop_loss",
    "adaptive_sl",
})


def record_symbol_result(
    symbol: str,
    pnl_inr: float,
    exit_reason: str = "",
    *,
    at: Optional[datetime] = None,
) -> None:
    """Track wins/losses per symbol for cooldown and re-entry gates.

    ``at`` = when the trade closed (startup replay); defaults to now.
    """
    global _session_realized_pnl
    _roll_session()
    settings = get_settings()
    sym = symbol.upper()
    now = at or datetime.now(IST)
    _session_realized_pnl += float(pnl_inr or 0)

    if pnl_inr < 0:
        streak = _consecutive_losses.get(sym, 0) + 1
        _consecutive_losses[sym] = streak
        cooldown = settings.symbol_loss_cooldown_seconds
        if exit_reason in _EMERGENCY_EXITS:
            cooldown = max(cooldown, settings.symbol_emergency_cooldown_seconds)
        if streak >= 2:
            cooldown = max(cooldown, settings.symbol_streak_cooldown_seconds)
        _cooldown_until[sym] = now + timedelta(seconds=cooldown)
    elif pnl_inr > 0:
        _consecutive_losses[sym] = 0
        _last_win_at[sym] = now


def loss_gates_active(settings=None) -> bool:
    """Post-loss symbol gates (cooldown, breadth alignment, score penalty) apply only once
    today's realized loss has crossed the daily loss stop (25 % of the sizing book).

    Owner rule (Dec 22): a loss below the 25 % daily limit must not stop the next trade —
    Dec 21's −₹182 NIFTY loss had locked every NIFTY CALL out of the Dec 22 rally.
    ``symbol_loss_gates_require_daily_loss_stop=false`` restores the old any-loss gates.
    """
    _roll_session()
    settings = settings or get_settings()
    if not bool(getattr(settings, "symbol_loss_gates_require_daily_loss_stop", True)):
        return True
    return _past_daily_loss_stop()


def _past_daily_loss_stop() -> bool:
    """True once today's realized PnL (wins offset losses) has crossed the daily loss stop."""
    from app.engines.capital_allocator import resolve_daily_loss_stop_inr

    stop = float(resolve_daily_loss_stop_inr() or 0)
    if stop <= 0:
        return False
    return _session_realized_pnl <= -stop


def post_loss_brakes_active(settings=None) -> bool:
    """Session post-loss brakes apply only past the 25 % daily loss stop (owner rule, CE+PE).

    Covers the brakes #1125 left on any loss: the same-side re-entry cooldown (15 min), the
    same-side elevated bar (to 60 min) and the longer after-loss entry gap. Dec 23: a
    −₹2,436 loss (12 % of the book) blocked every CALL pick 12:48–13:47 and every PUT
    pick 12:48–12:53. The normal post-exit gap and the same-strike block are unchanged.
    ``session_loss_brakes_require_daily_loss_stop=false`` restores the any-loss brakes.
    """
    _roll_session()
    settings = settings or get_settings()
    if not bool(getattr(settings, "session_loss_brakes_require_daily_loss_stop", True)):
        return True
    return _past_daily_loss_stop()


def session_realized_pnl() -> float:
    _roll_session()
    return _session_realized_pnl


def symbol_in_cooldown(symbol: str) -> tuple[bool, str]:
    _roll_session()
    if not loss_gates_active():
        return False, "ok"
    sym = symbol.upper()
    until = _cooldown_until.get(sym)
    if not until:
        return False, "ok"
    now = datetime.now(IST)
    if until.tzinfo is None:
        until = until.replace(tzinfo=IST)
    if now < until.astimezone(IST):
        secs = int((until.astimezone(IST) - now).total_seconds())
        return True, f"symbol_cooldown_{sym}_{secs}s"
    return False, "ok"


def entry_score_penalty(symbol: str) -> int:
    """Extra explosion/TQS points required after recent losses on this symbol."""
    _roll_session()
    settings = get_settings()
    if not loss_gates_active(settings):
        return 0
    streak = _consecutive_losses.get(symbol.upper(), 0)
    return streak * settings.reentry_score_penalty_per_loss


def recent_win_rank_bonus(symbol: str) -> float:
    """Prefer symbols that just produced a winner."""
    _roll_session()
    settings = get_settings()
    won = _last_win_at.get(symbol.upper())
    if not won:
        return 0.0
    if won.tzinfo is None:
        won = won.replace(tzinfo=IST)
    age = (datetime.now(IST) - won.astimezone(IST)).total_seconds()
    if age <= settings.recent_win_window_seconds:
        return settings.recent_win_rank_bonus
    return 0.0


def requires_breadth_alignment(symbol: str) -> bool:
    """After a loss on this symbol today, demand breadth alignment before re-entry —
    only once the day's loss has crossed the daily loss stop (see ``loss_gates_active``)."""
    _roll_session()
    if not loss_gates_active():
        return False
    return _consecutive_losses.get(symbol.upper(), 0) >= 1


def side_aligned_with_breadth(side: str, breadth_bias: str) -> bool:
    """CALL needs BULLISH/NEUTRAL; PUT needs BEARISH/NEUTRAL."""
    bias = (breadth_bias or "NEUTRAL").upper()
    if bias == "NEUTRAL":
        return True
    if side.upper() == "CALL":
        return bias == "BULLISH"
    return bias == "BEARISH"


def reset_symbol_cooldowns() -> None:
    global _session_date, _session_realized_pnl
    _session_date = None
    _session_realized_pnl = 0.0
    _cooldown_until.clear()
    _consecutive_losses.clear()
    _last_win_at.clear()
    from app.engines.instrument_cooldown import reset_instrument_cooldowns

    reset_instrument_cooldowns()
    from app.engines.whipsaw_guards import reset_whipsaw_guards

    reset_whipsaw_guards()
    from app.engines.directional_lock import reset_directional_lock

    reset_directional_lock()
    from app.engines.confidence_hold import reset_confidence_hold_state

    reset_confidence_hold_state()
