"""In-memory LTP cache from Upstox WebSocket ticks."""

from __future__ import annotations

import asyncio
import time
from collections import defaultdict, deque
from dataclasses import dataclass
from typing import Any, Callable, Optional

from app.services.upstox import INDEX_KEYS

# symbol -> index instrument key
_SYMBOL_BY_INDEX_KEY = {v: k for k, v in INDEX_KEYS.items()}

TickWakeCallback = Callable[[], None]
TickObserver = Callable[[str, float], None]

_tick_wake_event: Optional[asyncio.Event] = None
_tick_wake_callbacks: list[TickWakeCallback] = []
_tick_observers: list[TickObserver] = []


@dataclass
class Tick:
    instrument_key: str
    ltp: float
    received_mono: float
    ltt_ms: int = 0
    volume: int = 0


_ticks: dict[str, Tick] = {}
_tick_history: dict[str, deque[Tick]] = defaultdict(deque)
_tick_count: int = 0
_last_tick_mono: float = 0.0
_HISTORY_SECONDS = 15.0


def _norm_key(key: str) -> str:
    return key.replace(":", "|")


def set_tick_wake_event(event: asyncio.Event) -> None:
    """Register asyncio.Event — set on every recorded tick for low-latency monitor wake."""
    global _tick_wake_event
    _tick_wake_event = event


def on_tick_wake(callback: TickWakeCallback) -> None:
    _tick_wake_callbacks.append(callback)


def on_tick(callback: TickObserver) -> None:
    """Register a lightweight observer for every accepted LTP tick."""
    if callback not in _tick_observers:
        _tick_observers.append(callback)


def _signal_tick_wake() -> None:
    if _tick_wake_event and not _tick_wake_event.is_set():
        _tick_wake_event.set()
    for cb in _tick_wake_callbacks:
        try:
            cb()
        except Exception:
            pass


def record_tick(
    instrument_key: str,
    ltp: float,
    *,
    ltt_ms: int = 0,
    volume: int = 0,
) -> None:
    """Store latest tick for an instrument."""
    global _tick_count, _last_tick_mono
    if not instrument_key or ltp is None or ltp <= 0:
        return
    key = _norm_key(instrument_key)
    now = time.monotonic()
    tick = Tick(
        instrument_key=key,
        ltp=float(ltp),
        received_mono=now,
        ltt_ms=ltt_ms,
        volume=volume,
    )
    _ticks[key] = tick
    history = _tick_history[key]
    history.append(tick)
    cutoff = now - _HISTORY_SECONDS
    while history and history[0].received_mono < cutoff:
        history.popleft()
    _tick_count += 1
    _last_tick_mono = now
    for observer in _tick_observers:
        try:
            observer(key, float(ltp))
        except Exception:
            pass
    # Accumulate CVD (trade authenticity) from the same tick stream — best-effort.
    try:
        from app.config import get_settings
        from app.services.cvd_store import record_cvd_tick

        cumulative = str(getattr(get_settings(), "upstox_ws_mode", "ltpc") or "ltpc") != "ltpc"
        record_cvd_tick(key, float(ltp), float(volume or 0), cumulative=cumulative)
    except Exception:
        pass
    # Footprint bars (research only) for near-the-money contracts — best-effort.
    try:
        from app.config import get_settings
        from app.services.footprint_recorder import record_footprint_tick

        settings = get_settings()
        if bool(getattr(settings, "footprint_recorder_enabled", False)):
            record_footprint_tick(
                key,
                float(ltp),
                float(volume or 0),
                ltt_ms=int(ltt_ms or 0),
                cumulative=str(getattr(settings, "upstox_ws_mode", "ltpc") or "ltpc") != "ltpc",
                price_step=float(getattr(settings, "footprint_price_step", 0.5) or 0.5),
                max_levels=int(getattr(settings, "footprint_max_levels", 120) or 120),
            )
    except Exception:
        pass
    _signal_tick_wake()


def get_tick(instrument_key: str, max_age_seconds: float = 30.0) -> Optional[Tick]:
    key = _norm_key(instrument_key)
    tick = _ticks.get(key)
    if not tick:
        return None
    if time.monotonic() - tick.received_mono > max_age_seconds:
        return None
    return tick


def get_ltp(instrument_key: str, max_age_seconds: float = 30.0) -> Optional[float]:
    tick = get_tick(instrument_key, max_age_seconds)
    return tick.ltp if tick else None


def recent_option_ltps(
    instrument_key: str,
    *,
    window_seconds: float = 12.0,
) -> list[float]:
    """Recent accepted WS prints for median / spike confirmation."""
    key = _norm_key(instrument_key)
    history = _tick_history.get(key)
    if not history:
        return []
    now = time.monotonic()
    cutoff = now - max(0.5, float(window_seconds))
    out: list[float] = []
    for tick in history:
        if tick.received_mono >= cutoff and tick.ltp > 0:
            out.append(float(tick.ltp))
    return out


def get_velocity_pct(
    instrument_key: str,
    *,
    window_seconds: float = 3.0,
    max_age_seconds: float = 3.0,
    min_span_seconds: float = 0.75,
) -> Optional[float]:
    """Return fresh option-tape velocity instead of a slow snapshot velocity.

    Uses up to ``window_seconds`` of WebSocket ticks. A minimum observed span is
    required so two near-simultaneous ticks cannot masquerade as a 3-second move.
    """
    key = _norm_key(instrument_key)
    latest = get_tick(key, max_age_seconds=max_age_seconds)
    history = _tick_history.get(key)
    if latest is None or not history or len(history) < 2:
        return None

    target = latest.received_mono - max(0.1, float(window_seconds))
    base = history[0]
    for tick in history:
        if tick.received_mono <= target:
            base = tick
        else:
            break
    span = latest.received_mono - base.received_mono
    if span < max(0.1, float(min_span_seconds)) or base.ltp <= 0:
        return None
    return round((latest.ltp - base.ltp) / base.ltp * 100.0, 4)


def get_index_spot(symbol: str, max_age_seconds: float = 30.0) -> Optional[float]:
    key = INDEX_KEYS.get(symbol.upper())
    if not key:
        return None
    return get_ltp(key, max_age_seconds)


def overlay_chain_ltps(chain: list[dict[str, Any]], max_age_seconds: float = 30.0) -> list[dict[str, Any]]:
    """Merge fresher WebSocket LTPs into option chain rows."""
    if not chain or not _ticks:
        return chain

    out: list[dict[str, Any]] = []
    for row in chain:
        row = dict(row)
        ce = dict(row.get("call_options") or row.get("CE") or {})
        pe = dict(row.get("put_options") or row.get("PE") or {})

        ce_key = ce.get("instrument_key")
        pe_key = pe.get("instrument_key")
        ce_ltp = get_ltp(ce_key, max_age_seconds) if ce_key else None
        pe_ltp = get_ltp(pe_key, max_age_seconds) if pe_key else None

        if ce_ltp is not None:
            ce["ltp"] = ce_ltp
            ce["last_price"] = ce_ltp
        if pe_ltp is not None:
            pe["ltp"] = pe_ltp
            pe["last_price"] = pe_ltp

        if ce:
            row["call_options"] = ce
            row["CE"] = ce
        if pe:
            row["put_options"] = pe
            row["PE"] = pe
        out.append(row)
    return out


def overlay_index_ltp(symbol: str, rest_ltp: float, max_age_seconds: float = 30.0) -> float:
    """Prefer WebSocket index spot when tick is fresh."""
    ws_ltp = get_index_spot(symbol, max_age_seconds)
    return ws_ltp if ws_ltp is not None else rest_ltp


def collect_option_keys_from_chain(
    chain: list[dict[str, Any]],
    atm: float,
    scan_range: float,
) -> list[str]:
    """Instrument keys for ATM ± scan_range strikes (call + put)."""
    keys: list[str] = []
    for row in chain:
        strike = row.get("strike_price") or row.get("strike", 0)
        if abs(float(strike) - atm) > scan_range:
            continue
        ce = row.get("call_options") or row.get("CE") or {}
        pe = row.get("put_options") or row.get("PE") or {}
        for leg in (ce, pe):
            ik = leg.get("instrument_key")
            if ik:
                keys.append(_norm_key(ik))
    return keys


def status() -> dict[str, Any]:
    now = time.monotonic()
    age_ms = int((now - _last_tick_mono) * 1000) if _last_tick_mono else None
    return {
        "tickCount": _tick_count,
        "instrumentCount": len(_ticks),
        "lastTickAgeMs": age_ms,
        "hasRecentTicks": age_ms is not None and age_ms < 3000,
    }


def clear() -> None:
    global _tick_count, _last_tick_mono
    _ticks.clear()
    _tick_history.clear()
    _tick_count = 0
    _last_tick_mono = 0.0
