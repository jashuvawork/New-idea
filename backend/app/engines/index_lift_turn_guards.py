"""Hard blocks for counter-trend entries during index V-reversal turns.

When spot is rallying off the session low (visible CE lift), new PUT entries are blocked
at a lower point threshold than full index_rally_side_flip unlock. Mirror: slide off
session high blocks CALL.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Mapping, Optional
from zoneinfo import ZoneInfo

from app.config import get_settings
from app.models.schemas import Side, SymbolSnapshot
from app.engines.index_rally_side_flip import index_rally_metrics

IST = ZoneInfo("Asia/Kolkata")


def _side_val(side: Side | str) -> str:
    return side.value if isinstance(side, Side) else str(side or "").upper()


def _block_put_min_pts(symbol: str, settings: Any) -> float:
    sym = symbol.upper()
    if sym == "NIFTY":
        return float(
            getattr(settings, "index_lift_turn_block_put_min_pts_nifty", 35.0) or 35.0
        )
    if sym == "BANKNIFTY":
        return float(
            getattr(settings, "index_lift_turn_block_put_min_pts_banknifty", 60.0) or 60.0
        )
    return float(getattr(settings, "index_lift_turn_block_put_min_pts", 70.0) or 70.0)


def _block_call_min_pts(symbol: str, settings: Any) -> float:
    sym = symbol.upper()
    if sym == "NIFTY":
        return float(
            getattr(settings, "index_lift_turn_block_call_min_pts_nifty", 35.0) or 35.0
        )
    if sym == "BANKNIFTY":
        return float(
            getattr(settings, "index_lift_turn_block_call_min_pts_banknifty", 60.0) or 60.0
        )
    return float(getattr(settings, "index_lift_turn_block_call_min_pts", 70.0) or 70.0)


def index_session_rally_turn_active(
    symbol: str,
    snap: SymbolSnapshot,
    *,
    settings: Any = None,
) -> tuple[bool, dict[str, Any]]:
    """Spot has lifted meaningfully off today's low — CE lift regime."""
    settings = settings or get_settings()
    if not bool(getattr(settings, "index_lift_turn_block_put_enabled", True)):
        return False, {}
    sym = str(symbol or "").upper()
    allowed = {
        s.strip().upper()
        for s in str(
            getattr(settings, "index_lift_turn_symbols_csv", "SENSEX,NIFTY,BANKNIFTY") or ""
        ).split(",")
        if s.strip()
    }
    if allowed and sym not in allowed:
        return False, {}

    metrics = index_rally_metrics(sym, snap, settings=settings)
    rally_pts = float(metrics.get("rallyPoints") or 0)
    min_pts = _block_put_min_pts(sym, settings)
    if rally_pts < min_pts:
        return False, {**metrics, "rallyPoints": rally_pts, "minPts": min_pts}

    chart = snap.spotChart
    if chart is None:
        return False, metrics

    min_mom5 = float(getattr(settings, "index_lift_turn_min_mom5_pct", 0.02) or 0.02)
    mom5 = float(getattr(chart, "momentum5Pct", 0) or 0)

    # Index 5m actively falling — PE allowed even if still far above session low.
    if mom5 <= -min_mom5:
        return False, {
            **metrics,
            "rallyPoints": rally_pts,
            "mom5": mom5,
            "waiver": "index_mom5_bearish_put_ok",
        }

    from app.engines.spot_direction import index_trough_momentum_turn

    trough_turn = index_trough_momentum_turn(Side.CALL, chart, settings=settings)
    mom_ok = mom5 >= min_mom5
    if not mom_ok and not trough_turn:
        return False, {**metrics, "mom5": mom5, "troughTurn": trough_turn}

    return True, {
        **metrics,
        "rallyPoints": rally_pts,
        "minPts": min_pts,
        "mom5": mom5,
        "troughTurn": trough_turn,
        "mode": "index_session_rally_turn",
    }


def index_session_slide_turn_active(
    symbol: str,
    snap: SymbolSnapshot,
    *,
    settings: Any = None,
) -> tuple[bool, dict[str, Any]]:
    """Spot has slid meaningfully off today's high — PE slide regime."""
    settings = settings or get_settings()
    if not bool(getattr(settings, "index_lift_turn_block_call_enabled", True)):
        return False, {}
    sym = str(symbol or "").upper()
    allowed = {
        s.strip().upper()
        for s in str(
            getattr(settings, "index_lift_turn_symbols_csv", "SENSEX,NIFTY,BANKNIFTY") or ""
        ).split(",")
        if s.strip()
    }
    if allowed and sym not in allowed:
        return False, {}

    metrics = index_rally_metrics(sym, snap, settings=settings)
    slide_pts = float(metrics.get("slidePoints") or 0)
    min_pts = _block_call_min_pts(sym, settings)
    if slide_pts < min_pts:
        return False, {**metrics, "slidePoints": slide_pts, "minPts": min_pts}

    chart = snap.spotChart
    if chart is None:
        return False, metrics

    min_mom5 = float(getattr(settings, "index_lift_turn_min_mom5_pct", 0.02) or 0.02)
    mom5 = float(getattr(chart, "momentum5Pct", 0) or 0)

    from app.engines.spot_direction import index_trough_momentum_turn

    peak_turn = index_trough_momentum_turn(Side.PUT, chart, settings=settings)
    mom_ok = mom5 <= -min_mom5
    if not mom_ok and not peak_turn:
        return False, {**metrics, "mom5": mom5, "peakTurn": peak_turn}

    if mom5 >= min_mom5:
        return False, {
            **metrics,
            "slidePoints": slide_pts,
            "mom5": mom5,
            "waiver": "index_mom5_bullish_call_ok",
        }

    return True, {
        **metrics,
        "slidePoints": slide_pts,
        "minPts": min_pts,
        "mom5": mom5,
        "peakTurn": peak_turn,
        "mode": "index_session_slide_turn",
    }


_PUT_OPTION_RIP_MOMENTS = frozenset({
    "first_lift_local_base",
    "armed_base_launch",
    "mega_rip",
    "flat_then_vertical",
    "v_rip_session_low",
    "ict_base_armed",
})


def _coerce_mapping(obj: Any) -> dict[str, Any]:
    if isinstance(obj, Mapping):
        return dict(obj)
    if isinstance(obj, dict):
        return obj
    return {}


def index_lift_turn_option_rip_waiver(
    side: Side | str,
    *,
    explosion_event: Any = None,
    alert: Optional[Mapping[str, Any]] = None,
    settings: Any = None,
) -> tuple[bool, str, dict[str, Any]]:
    """Allow PE/CALL when the option book is ripping even if index turn guard is on."""
    settings = settings or get_settings()
    side_v = _side_val(side)
    if not bool(getattr(settings, "index_lift_turn_option_rip_waiver_enabled", True)):
        return False, "", {}
    tier_u = str(getattr(explosion_event, "tier", "") or "").upper()
    alert_d = _coerce_mapping(alert)
    if not tier_u:
        tier_u = str(alert_d.get("tier") or alert_d.get("bestTier") or "").upper()
    allowed_tiers = {
        t.strip().upper()
        for t in str(
            getattr(settings, "index_lift_turn_option_rip_tiers_csv", "ELITE,EXPLODING") or ""
        ).split(",")
        if t.strip()
    }
    if tier_u not in allowed_tiers:
        return False, "", {}

    v3 = float(
        getattr(explosion_event, "velocity_3s", 0)
        or alert_d.get("velocity3s")
        or alert_d.get("velocity_3s")
        or 0
    )
    min_v3 = float(getattr(settings, "index_lift_turn_option_rip_min_velocity_3s", 1.2) or 1.2)
    if v3 < min_v3:
        return False, "", {}

    moment = str(alert_d.get("momentType") or alert_d.get("pattern") or "").lower()
    if moment and moment not in {m.lower() for m in _PUT_OPTION_RIP_MOMENTS}:
        pass  # velocity + tier still enough for live pad rip

    meta = {
        "tier": tier_u,
        "velocity3s": round(v3, 2),
        "momentType": moment or None,
        "waiver": "index_lift_turn_option_rip",
    }
    if side_v == "PUT":
        return True, "index_lift_turn_put_option_rip_waiver", meta
    return True, "index_lift_turn_call_option_rip_waiver", meta


def _near_extreme_max_slide(symbol: str, settings: Any) -> float:
    sym = symbol.upper()
    if sym == "NIFTY":
        return float(
            getattr(settings, "moment_capture_index_extreme_call_max_slide_pts_nifty", 22.0)
            or 22.0
        )
    if sym == "BANKNIFTY":
        return float(
            getattr(settings, "moment_capture_index_extreme_call_max_slide_pts_banknifty", 35.0)
            or 35.0
        )
    if sym == "SENSEX":
        return float(
            getattr(settings, "moment_capture_index_extreme_call_max_slide_pts_sensex", 45.0)
            or 45.0
        )
    return float(
        getattr(settings, "moment_capture_index_extreme_call_max_slide_pts", 70.0) or 70.0
    )


def _near_extreme_min_rally_for_call_detect(symbol: str, settings: Any) -> float:
    sym = symbol.upper()
    if sym == "NIFTY":
        return float(
            getattr(settings, "moment_capture_index_extreme_call_min_rally_pts_nifty", 150.0)
            or 150.0
        )
    if sym == "BANKNIFTY":
        return float(
            getattr(settings, "moment_capture_index_extreme_call_min_rally_pts_banknifty", 200.0)
            or 200.0
        )
    if sym == "SENSEX":
        return float(
            getattr(settings, "moment_capture_index_extreme_call_min_rally_pts_sensex", 250.0)
            or 250.0
        )
    return float(
        getattr(settings, "moment_capture_index_extreme_call_min_rally_pts", 300.0) or 300.0
    )


def _near_extreme_max_rally_for_put_detect(symbol: str, settings: Any) -> float:
    sym = symbol.upper()
    if sym == "NIFTY":
        return float(
            getattr(settings, "moment_capture_index_extreme_put_max_rally_pts_nifty", 22.0) or 22.0
        )
    if sym == "BANKNIFTY":
        return float(
            getattr(settings, "moment_capture_index_extreme_put_max_rally_pts_banknifty", 35.0)
            or 35.0
        )
    if sym == "SENSEX":
        return float(
            getattr(settings, "moment_capture_index_extreme_put_max_rally_pts_sensex", 45.0)
            or 45.0
        )
    return float(
        getattr(settings, "moment_capture_index_extreme_put_max_rally_pts", 70.0) or 70.0
    )


def _near_extreme_min_slide_for_put_detect(symbol: str, settings: Any) -> float:
    sym = symbol.upper()
    if sym == "NIFTY":
        return float(
            getattr(settings, "moment_capture_index_extreme_put_min_slide_pts_nifty", 150.0)
            or 150.0
        )
    if sym == "BANKNIFTY":
        return float(
            getattr(settings, "moment_capture_index_extreme_put_min_slide_pts_banknifty", 200.0)
            or 200.0
        )
    if sym == "SENSEX":
        return float(
            getattr(settings, "moment_capture_index_extreme_put_min_slide_pts_sensex", 250.0)
            or 250.0
        )
    return float(
        getattr(settings, "moment_capture_index_extreme_put_min_slide_pts", 300.0) or 300.0
    )


def index_near_extreme_chase_active(
    symbol: str,
    side: Side | str,
    snap: SymbolSnapshot,
    *,
    settings: Any = None,
) -> tuple[bool, dict[str, Any]]:
    """CALL near session high or PUT near session low — tags entry for scoped TP anchor."""
    settings = settings or get_settings()
    if not bool(
        getattr(settings, "moment_capture_tp_anchor_scope_near_index_extreme_enabled", True)
    ):
        return False, {}
    sym = str(symbol or "").upper()
    allowed = {
        s.strip().upper()
        for s in str(
            getattr(settings, "index_lift_turn_symbols_csv", "SENSEX,NIFTY,BANKNIFTY") or ""
        ).split(",")
        if s.strip()
    }
    if allowed and sym not in allowed:
        return False, {}

    metrics = index_rally_metrics(sym, snap, settings=settings)
    side_v = _side_val(side)
    rally = float(metrics.get("rallyPoints") or 0)
    slide = float(metrics.get("slidePoints") or 0)

    if side_v == "CALL":
        max_slide = _near_extreme_max_slide(sym, settings)
        min_rally = _near_extreme_min_rally_for_call_detect(sym, settings)
        if slide <= max_slide + 1e-6 and rally >= min_rally:
            return True, {
                **metrics,
                "mode": "index_near_session_high_call_chase",
                "maxSlidePts": max_slide,
                "minRallyPts": min_rally,
            }
    elif side_v == "PUT":
        max_rally = _near_extreme_max_rally_for_put_detect(sym, settings)
        min_slide = _near_extreme_min_slide_for_put_detect(sym, settings)
        if rally <= max_rally + 1e-6 and slide >= min_slide:
            return True, {
                **metrics,
                "mode": "index_near_session_low_put_chase",
                "maxRallyPts": max_rally,
                "minSlidePts": min_slide,
            }
    return False, metrics


def _extreme_hm(raw: Any, default: int) -> int:
    try:
        h, m = str(raw).strip().split(":")
        return int(h) * 60 + int(m)
    except (TypeError, ValueError):
        return default


def index_extreme_entry_blocked(
    symbol: str,
    side: Side | str,
    snap: SymbolSnapshot,
    *,
    settings: Any = None,
    now: Optional[datetime] = None,
) -> tuple[bool, str, dict[str, Any]]:
    """Block an entry while the index is still pinned at its day extreme against the trade.

    CALL: spot in the bottom ``range_pct`` of today's high–low range and below today's open.
    PUT (mirror): spot in the top ``range_pct`` of the range and above today's open.
    Fails open (no block) when today's open/high/low are unknown.
    """
    settings = settings or get_settings()
    if not bool(getattr(settings, "index_extreme_entry_block_enabled", True)):
        return False, "ok", {}
    side_v = _side_val(side)
    if side_v not in ("CALL", "PUT"):
        return False, "ok", {}
    sym = str(symbol or getattr(snap, "symbol", "") or "").upper()
    allowed = {
        s.strip().upper()
        for s in str(
            getattr(settings, "index_lift_turn_symbols_csv", "SENSEX,NIFTY,BANKNIFTY") or ""
        ).split(",")
        if s.strip()
    }
    if allowed and sym not in allowed:
        return False, "ok", {}
    local = (now or datetime.now(IST)).astimezone(IST)
    minute = local.hour * 60 + local.minute
    start = _extreme_hm(getattr(settings, "index_extreme_entry_block_start_hm", "10:00"), 600)
    end = _extreme_hm(getattr(settings, "index_extreme_entry_block_end_hm", "15:30"), 930)
    if not (start <= minute < end):
        return False, "ok", {}

    from app.engines.index_tick_helpers import resolve_index_session

    sess = resolve_index_session(sym, snap)
    day_open = float(sess.get("open") or 0)
    hi = float(sess.get("hi") or 0)
    lo = float(sess.get("lo") or 0)
    spot = float(sess.get("last") or 0)
    if day_open <= 0 or spot <= 0 or hi <= lo:
        return False, "ok", {}
    range_pct = float(getattr(settings, "index_extreme_entry_block_range_pct", 20.0) or 20.0)
    if side_v == "CALL":
        pos = (spot - lo) / (hi - lo) * 100.0
        against_open = spot < day_open
        reason = "index_at_day_low_blocks_call"
    else:
        pos = (hi - spot) / (hi - lo) * 100.0
        against_open = spot > day_open
        reason = "index_at_day_high_blocks_put"
    meta = {
        "mode": "index_extreme_entry_block",
        "symbol": sym,
        "side": side_v,
        "spot": round(spot, 2),
        "dayOpen": round(day_open, 2),
        "dayHigh": round(hi, 2),
        "dayLow": round(lo, 2),
        "positionFromExtremePct": round(pos, 1),
        "rangePct": range_pct,
    }
    if pos < range_pct and against_open:
        return True, reason, meta
    return False, "ok", meta


def index_flat_day_entry_blocked(
    symbol: str,
    side: Side | str,
    snap: SymbolSnapshot,
    *,
    settings: Any = None,
    now: Optional[datetime] = None,
) -> tuple[bool, str, dict[str, Any]]:
    """Stand aside on a going-nowhere day — CE and PE alike.

    Blocks a new entry while the index is still within ±``index_flat_day_band_pct`` % of
    today's open AND its 1-minute closes have crossed that open at least
    ``index_flat_day_min_open_crosses`` times. Once the index breaks out of the band (either
    way) the day is no longer flat and both sides are free again; the other gates decide.
    It also steps aside when the day starts to flip: the index has moved at least
    ``index_flat_day_flip_release_pct`` % in the trade's direction over the last
    ``index_flat_day_flip_release_seconds`` (CALL: up, PUT: down).
    Fails open (no block) when today's open, spot or the cross count is unknown; an unknown
    recent move (restart, feed gap) does not release.
    """
    settings = settings or get_settings()
    if not bool(getattr(settings, "index_flat_day_entry_block_enabled", True)):
        return False, "ok", {}
    side_v = _side_val(side)
    if side_v not in ("CALL", "PUT"):
        return False, "ok", {}
    sym = str(symbol or getattr(snap, "symbol", "") or "").upper()
    allowed = {
        s.strip().upper()
        for s in str(
            getattr(settings, "index_lift_turn_symbols_csv", "SENSEX,NIFTY,BANKNIFTY") or ""
        ).split(",")
        if s.strip()
    }
    if allowed and sym not in allowed:
        return False, "ok", {}
    local = (now or _with_day_now()).astimezone(IST)
    minute = local.hour * 60 + local.minute
    start = _extreme_hm(getattr(settings, "index_flat_day_start_hm", "09:45"), 585)
    end = _extreme_hm(getattr(settings, "index_flat_day_end_hm", "15:30"), 930)
    if not (start <= minute < end):
        return False, "ok", {}

    from app.engines.index_tick_helpers import index_session_extremes, resolve_index_session

    sess = resolve_index_session(sym, snap)
    day_open = float(sess.get("open") or 0)
    spot = float(sess.get("last") or 0)
    crosses_raw = index_session_extremes(sym).get("openCrosses")
    if day_open <= 0 or spot <= 0 or crosses_raw is None:
        return False, "ok", {}
    crosses = int(crosses_raw)
    move_pct = (spot - day_open) / day_open * 100.0
    band = float(getattr(settings, "index_flat_day_band_pct", 0.15) or 0.0)
    min_crosses = int(getattr(settings, "index_flat_day_min_open_crosses", 3) or 0)
    reason = "index_flat_day_blocks_call" if side_v == "CALL" else "index_flat_day_blocks_put"
    meta = {
        "mode": "index_flat_day_entry_block",
        "symbol": sym,
        "side": side_v,
        "spot": round(spot, 2),
        "dayOpen": round(day_open, 2),
        "moveFromOpenPct": round(move_pct, 3),
        "openCrosses": crosses,
        "bandPct": band,
        "minOpenCrosses": min_crosses,
    }
    if abs(move_pct) < band and crosses >= min_crosses:
        flipped, flip_meta = _flat_day_flip_release(sym, side_v, settings)
        meta.update(flip_meta)
        if flipped:
            return False, "ok", meta
        return True, reason, meta
    return False, "ok", meta


def _flat_day_flip_release(sym: str, side_v: str, settings: Any) -> tuple[bool, dict[str, Any]]:
    """Has the index started to move the trade's way (CALL: up, PUT: down)? See the flat-day rule."""
    need = float(getattr(settings, "index_flat_day_flip_release_pct", 0.05) or 0.0)
    if need <= 0:
        return False, {}
    from app.engines.index_tick_helpers import index_net_move_pct

    seconds = float(getattr(settings, "index_flat_day_flip_release_seconds", 900.0) or 900.0)
    read = index_net_move_pct(sym, seconds)
    net = None if not read else float(read.get("netPct") or 0.0)
    signed = None if net is None else (net if side_v == "CALL" else -net)
    released = signed is not None and signed >= need
    return released, {
        "flipReleased": released,
        "flipMovePct": None if signed is None else round(signed, 3),
        "flipNeedPct": need,
    }


def index_flat_day_entry_block_summary(settings: Any = None) -> dict[str, Any]:
    settings = settings or get_settings()
    out: dict[str, Any] = {
        "enabled": bool(getattr(settings, "index_flat_day_entry_block_enabled", True)),
        "bandPct": float(getattr(settings, "index_flat_day_band_pct", 0.15) or 0.0),
        "minOpenCrosses": int(getattr(settings, "index_flat_day_min_open_crosses", 3) or 0),
        "window": (
            f"{getattr(settings, 'index_flat_day_start_hm', '09:45')}–"
            f"{getattr(settings, 'index_flat_day_end_hm', '15:30')} IST"
        ),
        "reasons": ["index_flat_day_blocks_call", "index_flat_day_blocks_put"],
        "flipReleasePct": float(getattr(settings, "index_flat_day_flip_release_pct", 0.05) or 0.0),
        "flipReleaseSeconds": float(
            getattr(settings, "index_flat_day_flip_release_seconds", 900.0) or 900.0
        ),
        "openCrosses": {},
    }
    try:
        from app.engines.index_tick_helpers import index_net_move_status, index_session_extremes

        out["indexMoveNow"] = index_net_move_status(out["flipReleaseSeconds"])

        for sym in ("NIFTY", "SENSEX"):
            ext = index_session_extremes(sym)
            if ext:
                out["openCrosses"][sym] = ext.get("openCrosses")
    except Exception:  # HUD only
        pass
    return out


def _with_day_now() -> datetime:
    """Wall clock for the with-the-day gate (the test suite freezes this)."""
    return datetime.now(IST)


def index_with_day_position(
    symbol: str,
    side: Side | str,
    snap: SymbolSnapshot,
) -> Optional[dict[str, Any]]:
    """Where the index sits in today's range, measured in the trade's direction (no clock, no gate).

    CALL: (spot − day low) / (day high − day low); PUT mirror: (day high − spot) / range.
    1.0 = at the day extreme the trade is betting on. None when high/low/spot are unknown.
    """
    side_v = _side_val(side)
    if side_v not in ("CALL", "PUT"):
        return None
    from app.engines.index_tick_helpers import resolve_index_session

    sym = str(symbol or getattr(snap, "symbol", "") or "").upper()
    sess = resolve_index_session(sym, snap)
    hi = float(sess.get("hi") or 0)
    lo = float(sess.get("lo") or 0)
    spot = float(sess.get("last") or 0)
    if spot <= 0 or hi <= lo:
        return None
    pos = (spot - lo) / (hi - lo) if side_v == "CALL" else (hi - spot) / (hi - lo)
    return {
        "positionInDirection": pos,
        "spot": round(spot, 2),
        "dayHigh": round(hi, 2),
        "dayLow": round(lo, 2),
        "dayRangePct": round((hi - lo) / spot * 100.0, 4),
    }


def index_with_day_entry_blocked(
    symbol: str,
    side: Side | str,
    snap: SymbolSnapshot,
    *,
    settings: Any = None,
    now: Optional[datetime] = None,
) -> tuple[bool, str, dict[str, Any]]:
    """Post-open entries must trade WITH the day: index near its extreme in the trade's direction.

    CALL: (spot − day low) / (day high − day low) must be ≥ ``min_position`` (1.0 = at the high).
    PUT (mirror): (day high − spot) / range must be ≥ ``min_position`` (1.0 = at the low).
    Fails open (no block) when today's high/low/spot are unknown.
    """
    settings = settings or get_settings()
    if not bool(getattr(settings, "index_with_day_entry_gate_enabled", False)):
        return False, "ok", {}
    return _with_day_evaluate(symbol, side, snap, settings=settings, now=now)


def index_with_day_entry_shadow(
    symbol: str,
    side: Side | str,
    snap: SymbolSnapshot,
    *,
    settings: Any = None,
    now: Optional[datetime] = None,
) -> dict[str, Any]:
    """Shadow of the with-the-day gate: same check, never blocks.

    Only runs while the live gate is OFF and ``index_with_day_entry_shadow_enabled`` is on.
    Returns ``{}`` when it does not apply (window, symbol, unknown range), else the gate meta
    plus ``wouldBlock`` and ``reason``. CE and PE mirrored, exactly as the live gate.
    """
    settings = settings or get_settings()
    if bool(getattr(settings, "index_with_day_entry_gate_enabled", False)):
        return {}
    if not bool(getattr(settings, "index_with_day_entry_shadow_enabled", True)):
        return {}
    blocked, reason, meta = _with_day_evaluate(symbol, side, snap, settings=settings, now=now)
    if not meta:
        return {}
    return {**meta, "shadowOnly": True, "wouldBlock": bool(blocked), "reason": reason if blocked else "ok"}


def _with_day_evaluate(
    symbol: str,
    side: Side | str,
    snap: SymbolSnapshot,
    *,
    settings: Any,
    now: Optional[datetime] = None,
) -> tuple[bool, str, dict[str, Any]]:
    side_v = _side_val(side)
    if side_v not in ("CALL", "PUT"):
        return False, "ok", {}
    sym = str(symbol or getattr(snap, "symbol", "") or "").upper()
    allowed = {
        s.strip().upper()
        for s in str(
            getattr(settings, "index_lift_turn_symbols_csv", "SENSEX,NIFTY,BANKNIFTY") or ""
        ).split(",")
        if s.strip()
    }
    if allowed and sym not in allowed:
        return False, "ok", {}
    local = (now or _with_day_now()).astimezone(IST)
    minute = local.hour * 60 + local.minute
    start = _extreme_hm(getattr(settings, "index_with_day_entry_start_hm", "09:45"), 585)
    end = _extreme_hm(getattr(settings, "index_with_day_entry_end_hm", "15:45"), 945)
    if not (start <= minute < end):
        return False, "ok", {}

    read = index_with_day_position(sym, side_v, snap)
    if read is None:
        return False, "ok", {}
    pos = float(read["positionInDirection"])
    min_pos = float(getattr(settings, "index_with_day_entry_min_position", 0.70) or 0.0)
    reason = "index_not_with_day_blocks_call" if side_v == "CALL" else "index_not_with_day_blocks_put"
    meta = {
        "mode": "index_with_day_entry_gate",
        "symbol": sym,
        "side": side_v,
        "spot": read["spot"],
        "dayHigh": read["dayHigh"],
        "dayLow": read["dayLow"],
        "positionInDirection": round(pos, 3),
        "minPosition": min_pos,
    }
    if pos + 1e-9 < min_pos:
        return True, reason, meta
    return False, "ok", meta


def index_with_day_entry_gate_summary(settings: Any = None) -> dict[str, Any]:
    settings = settings or get_settings()
    return {
        "enabled": bool(getattr(settings, "index_with_day_entry_gate_enabled", False)),
        "shadowEnabled": bool(
            not getattr(settings, "index_with_day_entry_gate_enabled", False)
            and getattr(settings, "index_with_day_entry_shadow_enabled", True)
        ),
        "minPosition": float(getattr(settings, "index_with_day_entry_min_position", 0.70) or 0.0),
        "window": (
            f"{getattr(settings, 'index_with_day_entry_start_hm', '09:45')}–"
            f"{getattr(settings, 'index_with_day_entry_end_hm', '15:45')} IST"
        ),
        "reasons": ["index_not_with_day_blocks_call", "index_not_with_day_blocks_put"],
    }


def index_extreme_entry_block_summary(settings: Any = None) -> dict[str, Any]:
    settings = settings or get_settings()
    return {
        "enabled": bool(getattr(settings, "index_extreme_entry_block_enabled", True)),
        "rangePct": float(getattr(settings, "index_extreme_entry_block_range_pct", 20.0) or 20.0),
        "window": (
            f"{getattr(settings, 'index_extreme_entry_block_start_hm', '10:00')}–"
            f"{getattr(settings, 'index_extreme_entry_block_end_hm', '15:30')} IST"
        ),
        "reasons": ["index_at_day_low_blocks_call", "index_at_day_high_blocks_put"],
    }


def index_lift_turn_blocks_side(
    symbol: str,
    side: Side | str,
    snap: SymbolSnapshot,
    *,
    settings: Any = None,
    explosion_event: Any = None,
    alert: Optional[Mapping[str, Any]] = None,
) -> tuple[bool, str, dict[str, Any]]:
    """Return (blocked, reason, meta) when side fights an active index V-turn."""
    settings = settings or get_settings()
    side_v = _side_val(side)

    # Going-nowhere day: stand aside on both sides, before every waiver.
    flat_blocked, flat_reason, flat_meta = index_flat_day_entry_blocked(
        symbol, side, snap, settings=settings,
    )
    if flat_blocked:
        return True, flat_reason, flat_meta

    # Before the option-rip waiver on purpose: the waiver is how flat-at-the-low V-rip CALLs
    # (and the PUT mirror) got through.
    ext_blocked, ext_reason, ext_meta = index_extreme_entry_blocked(
        symbol, side, snap, settings=settings,
    )
    if ext_blocked:
        return True, ext_reason, ext_meta

    # Trade with the day — also before every waiver (option rip, V-recovery).
    day_blocked, day_reason, day_meta = index_with_day_entry_blocked(
        symbol, side, snap, settings=settings,
    )
    if day_blocked:
        return True, day_reason, day_meta

    rip_ok, rip_reason, rip_meta = index_lift_turn_option_rip_waiver(
        side,
        explosion_event=explosion_event,
        alert=alert,
        settings=settings,
    )
    if rip_ok:
        return False, "ok", {"indexLiftTurnWaiver": rip_meta, "waiverReason": rip_reason}

    if side_v == "PUT":
        active, meta = index_session_rally_turn_active(symbol, snap, settings=settings)
        if active:
            v_ok, v_meta = index_v_recovery_waiver(symbol, side_v, meta, settings=settings)
            if v_ok:
                return False, "ok", {**meta, **v_meta}
            return True, "index_lift_turn_blocks_put", {**meta, **v_meta}
    elif side_v == "CALL":
        active, meta = index_session_slide_turn_active(symbol, snap, settings=settings)
        if active:
            v_ok, v_meta = index_v_recovery_waiver(symbol, side_v, meta, settings=settings)
            if v_ok:
                return False, "ok", {**meta, **v_meta}
            return True, "index_lift_turn_blocks_call", {**meta, **v_meta}
    return False, "ok", {}


def index_v_recovery_for_side(
    symbol: str,
    side: Side | str,
    snap: Any,
    *,
    enabled_key: str,
    settings: Any = None,
) -> tuple[bool, dict[str, Any]]:
    """Shared "index already turned for this side" check for other direction filters.

    Same condition as the lift-turn waiver (``index_v_recovery_waiver``), gated by its own
    ``enabled_key`` so each filter can be switched off independently. Never raises.
    """
    settings = settings or get_settings()
    switch_on = bool(getattr(settings, enabled_key, True))
    sym = str(symbol or getattr(snap, "symbol", "") or "").upper()
    if not sym or snap is None:
        return False, {}
    allowed = {
        s.strip().upper()
        for s in str(
            getattr(settings, "index_lift_turn_symbols_csv", "SENSEX,NIFTY,BANKNIFTY") or ""
        ).split(",")
        if s.strip()
    }
    if allowed and sym not in allowed:
        return False, {}
    try:
        metrics = index_rally_metrics(sym, snap, settings=settings)
    except Exception:
        return False, {}
    ok, meta = index_v_recovery_waiver(
        sym, side, metrics, settings=settings, enabled_key=None,
    )
    if not switch_on:
        # Switch off: never waive, but tell the filter-lift shadow it would have.
        return False, ({**meta, "vRecoveryWouldWaive": True} if ok else {})
    return ok, meta


def index_v_recovery_waiver(
    symbol: str,
    side: Side | str,
    metrics: Mapping[str, Any],
    *,
    settings: Any = None,
    enabled_key: Optional[str] = "index_lift_turn_v_recovery_waiver_enabled",
) -> tuple[bool, dict[str, Any]]:
    """The day already turned: a 5m dip inside the recovery is not the old slide/rally.

    CALL: today's high came first, the low came later, and spot is back up at least
    ``min_frac`` of the high–low range off that low (and ≥ the side-flip min points).
    PUT mirror: low first, high later, spot back down ≥ ``min_frac`` of the range off it.
    Dec 15 NIFTY: open 26017 / high 26050 → low 25815 → 25966; the CALL block kept firing
    on every 5m dip of the recovery (9 ELITE CE picks rejected 12:07–12:11).
    Unknown extreme order (restart, tape ≠ broker range) → no waiver.
    """
    settings = settings or get_settings()
    if enabled_key and not bool(getattr(settings, enabled_key, True)):
        # Switch off: never waive, but tell the filter-lift shadow it would have.
        would, meta = index_v_recovery_waiver(
            symbol, side, metrics, settings=settings, enabled_key=None,
        )
        return False, ({**meta, "vRecoveryWouldWaive": True} if would else {})
    side_v = _side_val(side)
    hi = float(metrics.get("sessionHigh") or 0)
    lo = float(metrics.get("sessionLow") or 0)
    spot = float(metrics.get("spot") or 0)
    rng = hi - lo
    if hi <= 0 or lo <= 0 or spot <= 0 or rng <= 0:
        return False, {}
    from app.engines.index_rally_side_flip import _min_move_pts
    from app.engines.index_tick_helpers import index_session_extreme_order

    sym = str(symbol or "").upper()
    order = index_session_extreme_order(sym, hi, lo)
    min_frac = float(getattr(settings, "index_lift_turn_v_recovery_min_frac", 0.5) or 0.5)
    min_pts = _min_move_pts(sym, settings)
    if side_v == "CALL":
        need_order, recovered = "high_first", spot - lo
    elif side_v == "PUT":
        need_order, recovered = "low_first", hi - spot
    else:
        return False, {}
    frac = recovered / rng
    meta = {
        "vRecoveryOrder": order,
        "vRecoveryPoints": round(recovered, 1),
        "vRecoveryFrac": round(frac, 3),
        "vRecoveryMinFrac": min_frac,
        "vRecoveryMinPoints": min_pts,
    }
    ok = order == need_order and recovered >= min_pts and frac >= min_frac - 1e-9
    if ok:
        meta["waiver"] = (
            "index_v_recovery_call_ok" if side_v == "CALL" else "index_v_recovery_put_ok"
        )
    return ok, meta


def index_turn_exec_premium_fade_waiver_active(
    symbol: str,
    side: Side | str,
    snap: SymbolSnapshot,
    *,
    explosion_event: Any = None,
    settings: Any = None,
) -> tuple[bool, dict[str, Any]]:
    """
  Allow shallow 1m premium-fade exec fills when index V-turn matches entry side.

  PUT: slide off session high (PE slide day). CALL: rally off session low.
  Does not bypass counter-trend entries — only mirrors turn direction.
  """
    settings = settings or get_settings()
    if not bool(getattr(settings, "index_turn_exec_fade_waiver_enabled", True)):
        return False, {}
    sym = str(symbol or getattr(snap, "symbol", "") or "").upper()
    allowed = {
        s.strip().upper()
        for s in str(
            getattr(settings, "index_lift_turn_symbols_csv", "SENSEX,NIFTY,BANKNIFTY") or ""
        ).split(",")
        if s.strip()
    }
    if allowed and sym not in allowed:
        return False, {}
    tier_u = str(getattr(explosion_event, "tier", "") or "").upper()
    allowed_tiers = {
        t.strip().upper()
        for t in str(
            getattr(settings, "index_turn_exec_fade_waiver_tiers_csv", "ELITE,EXPLODING") or ""
        ).split(",")
        if t.strip()
    }
    if tier_u not in allowed_tiers:
        return False, {}
    side_v = _side_val(side)
    if side_v == "PUT":
        active, meta = index_session_slide_turn_active(sym, snap, settings=settings)
        mode = "index_session_slide_turn"
    elif side_v == "CALL":
        active, meta = index_session_rally_turn_active(sym, snap, settings=settings)
        mode = "index_session_rally_turn"
    else:
        return False, {}
    if not active:
        return False, {}
    return True, {**meta, "waiver": "index_turn_exec_fade", "mode": mode, "tier": tier_u}
