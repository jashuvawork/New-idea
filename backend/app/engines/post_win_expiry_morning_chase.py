"""Post-win expiry morning chase — 26 Nov SENSEX 84400 after NIFTY 25800 win (CE/PE symmetric)."""

from __future__ import annotations

from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from app.config import get_settings
from app.engines.capital_allocator import resolve_post_win_material_win_inr
from app.engines.session_intent_authority import _local_pad_from_candidate, _side_u

IST = ZoneInfo("Asia/Kolkata")


def _in_morning_pre_afternoon_window(settings: Any) -> bool:
    now = datetime.now(IST)
    start_m = int(settings.entry_earliest_hour) * 60 + int(settings.entry_earliest_minute)
    sh = int(getattr(settings, "session_post_win_afternoon_start_hour", 11) or 11)
    sm = int(getattr(settings, "session_post_win_afternoon_start_minute", 30) or 30)
    end_m = sh * 60 + sm
    cur = now.hour * 60 + now.minute
    return start_m <= cur < end_m


def _last_closed_session_win_same_side(
    state: Any,
    side_u: str,
    *,
    min_pnl_inr: float,
) -> tuple[Any | None, dict[str, Any]]:
    meta: dict[str, Any] = {}
    if state is None:
        return None, meta
    try:
        from app.engines.explosion_entry_guards import _collect_session_trades_safe
        from app.engines.session_mode_feedback import _side_key

        trades = list(_collect_session_trades_safe(state) or [])
    except Exception:
        return None, meta

    for trade in reversed(trades):
        pnl = float(getattr(trade, "pnl_inr", 0) or getattr(trade, "pnlInr", 0) or 0)
        if pnl < min_pnl_inr - 1e-6:
            continue
        tside = _side_key(getattr(trade, "side", None))
        if tside != side_u:
            continue
        sym = str(getattr(trade, "symbol", "") or "").upper()
        meta.update(
            lastWinSymbol=sym,
            lastWinPnlInr=round(pnl, 2),
            lastWinSide=tside,
            lastWinStrike=float(getattr(trade, "strike", 0) or 0),
        )
        return trade, meta
    return None, meta


def post_win_expiry_morning_aligned_chase_blocked(
    candidate: Any,
    state: Any,
    snapshots: dict[str, Any],
    *,
    settings: Any = None,
) -> tuple[bool, str, dict[str, Any]]:
    """
    After a material session win on expiry, block aligned same-side re-chase in the
    morning band before the 11:30 afternoon latch — cross-index stack or shallow pad @ extreme.
    """
    settings = settings or get_settings()
    meta: dict[str, Any] = {"postWinExpiryMorningChase": True}
    if not bool(
        getattr(settings, "session_post_win_expiry_morning_chase_block_enabled", True)
    ):
        meta["postWinExpiryMorningChase"] = False
        return False, "ok", meta

    if not _in_morning_pre_afternoon_window(settings):
        meta["reason"] = "outside_morning_band"
        return False, "ok", meta

    from app.engines.expiry_day_guards import is_expiry_session

    if not is_expiry_session(snapshots):
        meta["reason"] = "not_expiry_session"
        return False, "ok", meta

    sym = str(getattr(candidate, "symbol", "") or "").upper()
    snap = snapshots.get(sym) or getattr(candidate, "snap", None)
    if snap is None:
        meta["reason"] = "no_snapshot"
        return False, "ok", meta

    side_u = _side_u(getattr(candidate, "side", None))
    if side_u not in ("CALL", "PUT"):
        return False, "ok", meta

    min_win = resolve_post_win_material_win_inr(settings=settings)
    meta["postWinMaterialMinInr"] = min_win

    from app.engines.explosion_entry_guards import _post_session_win

    post_win, pw = _post_session_win(state)
    meta.update(pw)
    if not post_win or float(pw.get("lastPnlInr") or 0) < min_win - 1e-6:
        meta["reason"] = "no_material_post_win"
        return False, "ok", meta

    if str(pw.get("lastWinSide") or "").upper() != side_u:
        meta["reason"] = "opposite_side_last_close"
        return False, "ok", meta

    _trade, win_meta = _last_closed_session_win_same_side(
        state, side_u, min_pnl_inr=min_win,
    )
    meta.update(win_meta)
    if _trade is None:
        meta["reason"] = "no_same_side_win"
        return False, "ok", meta

    local_pad = _local_pad_from_candidate(candidate)
    meta["localPadPct"] = round(local_pad, 2)
    waive_pad = float(
        getattr(settings, "session_post_win_expiry_morning_near_base_waive_pad_pct", 3.5) or 3.5
    )
    if local_pad <= waive_pad + 1e-6:
        meta["reason"] = "near_base_waive"
        return False, "ok", meta

    win_sym = str(win_meta.get("lastWinSymbol") or "").upper()
    cross_index = bool(
        getattr(settings, "session_post_win_expiry_morning_chase_cross_index", True)
    ) and win_sym and sym and win_sym != sym

    shallow_block = False
    if bool(
        getattr(settings, "session_post_win_expiry_morning_chase_shallow_at_extreme", True)
    ):
        from app.engines.index_extreme_launch_block import session_extreme_mid_pad_chase_blocked

        alert = getattr(candidate, "alert", None)
        if not isinstance(alert, dict):
            alert = {}
        shallow_min = float(
            getattr(settings, "session_post_win_expiry_morning_shallow_pad_min_pct", 4.0) or 4.0
        )
        shallow_max = float(
            getattr(settings, "session_post_win_expiry_morning_shallow_pad_max_pct", 8.0) or 8.0
        )
        blocked, pre_reason, ext_meta = session_extreme_mid_pad_chase_blocked(
            side_u, snap, alert=alert, settings=settings,
        )
        pad = float(ext_meta.get("localPadPct") or local_pad)
        if (
            not blocked
            and shallow_min < pad <= shallow_max + 1e-6
            and (
                (side_u == "CALL" and float(ext_meta.get("offSessionHighPct", 999)) <= 1.01)
                or (side_u == "PUT" and float(ext_meta.get("offSessionLowPct", 999)) <= 1.01)
            )
        ):
            shallow_block = True
            meta["shallowAtSessionExtreme"] = ext_meta

    if cross_index:
        meta["crossIndexPostWin"] = True
        return True, "session_post_win_expiry_morning_cross_index_chase", meta

    if shallow_block and win_sym == sym:
        meta["sameIndexShallowExtreme"] = True
        return True, "session_post_win_expiry_morning_shallow_extreme_chase", meta

    meta["reason"] = "no_chase_pattern"
    return False, "ok", meta