"""Index-level tick helpers — NIFTY/SENSEX spot moves that lift strike premiums.

Strike LTP alone is lagging: sudden BUILDING/ELITE lifts are usually driven by
the *index* ticking (spot spike / squeeze / momentum turn). This module:

  1. Observes index WebSocket ticks (thin — not a second radar).
  2. Scores whether the index move confirms an option side.
  3. Wakes the BUILDING LTP cycle when the index spikes so we re-score helpers.

Aug19 lesson: SENSEX spot ticks + bearish chart/breadth helped 76900 PE lift
from the V-base — premium tape alone was too late.
"""

from __future__ import annotations

import json
import logging
import os
import time
from collections import defaultdict, deque
from dataclasses import asdict, dataclass, field
from datetime import date as _date_cls, datetime as _dt_cls
from pathlib import Path
from typing import Any, Optional

from app.config import get_settings
from app.services.upstox import INDEX_KEYS

# instrument_key -> symbol
_INDEX_SYMBOL_BY_KEY = {
    str(v).replace(":", "|"): k for k, v in INDEX_KEYS.items()
}

# Per-symbol last spike fingerprint (v3 at spike time).
_last_spike: dict[str, dict[str, Any]] = {}
# Per-symbol rolling history of recent spike moments: (monotonic_ts, v3).
_spike_history: dict[str, deque[tuple[float, float]]] = defaultdict(deque)
# Per-symbol rolling raw LTP history: (monotonic_ts, ltp) — every index tick, so a slow
# sustained drift (below the sharp 3s spike bar) is still measurable over 30-60s.
_ltp_history: dict[str, deque[tuple[float, float]]] = defaultdict(deque)
# Per-symbol index LTP sampled once per second over the last ~18 minutes: the with-day chase
# waiver's "index not moving against the trade over 5 minutes" read and the flat-day rule's
# 15-minute flip release (15 min + the 60 s start-sample gap + slack). Kept apart from
# _ltp_history (trimmed at index_drift_history_seconds = 120 s) so drift reads are untouched.
_ltp_1s: dict[str, deque[tuple[float, float]]] = defaultdict(deque)
_LTP_1S_KEEP_SECONDS = 1080.0
# Per-symbol intraday session extremes from the live index tape (no REST lag). Reset daily.
# {symbol: {"date": date, "open": float, "hi": float, "lo": float, "last": float}}
_session_extremes: dict[str, dict[str, Any]] = {}
# Pending wake flags — building_ltp_monitor_due consumes these.
_pending_wake_symbols: set[str] = set()
_observer_registered: bool = False
# Restart survival: today's extremes (with hiAt/loAt) are saved to
# {trade_store_dir}/index_session_extremes.json and restored on the first tick after a
# restart. Dec 15: two mid-session deploys wiped which extreme came first, so the
# index-already-turned waivers stayed off for the rest of the day.
_persist_last_mono: float = 0.0
_persist_dirty: bool = False
_restored_symbols: set[str] = set()

logger = logging.getLogger(__name__)


_CASH_OPEN_MINUTES = 9 * 60 + 15


def index_session_extremes(symbol: str) -> dict[str, Any]:
    """Live intraday index session open/high/low/last for one symbol (tick-maintained)."""
    return dict(_session_extremes.get(str(symbol or "").upper()) or {})


def record_index_session_extreme(
    symbol: str,
    ltp: float,
    *,
    now: Optional[Any] = None,
) -> None:
    """Track today's cash-session open from the first tick at or after 09:15 IST.

    A pre-open print is not today's open. Leaving it in place made the helper
    measure the move from the wrong price.
    """
    from datetime import datetime
    from zoneinfo import ZoneInfo

    sym = str(symbol or "").upper()
    if not sym:
        return
    price = float(ltp or 0)
    if price <= 0:
        return
    current = now or datetime.now(ZoneInfo("Asia/Kolkata"))
    if getattr(current, "tzinfo", None) is not None:
        current = current.astimezone(ZoneInfo("Asia/Kolkata"))
    minutes = current.hour * 60 + current.minute + current.second / 60.0
    if minutes < _CASH_OPEN_MINUTES:
        return
    today = current.date()
    ext = _session_extremes.get(sym)
    if ext is None:
        restored = _restore_symbol_extremes(sym, today)
        if restored is not None:
            _session_extremes[sym] = restored
            ext = restored
    if ext is None or ext.get("date") != today or not ext.get("fromCashOpen"):
        _session_extremes[sym] = {
            "date": today,
            "open": price,
            "hi": price,
            "lo": price,
            "last": price,
            "fromCashOpen": True,
            "hiAt": current,
            "loAt": current,
            "startedAt": current,
            # Crosses of the open are only known when the tape saw the open itself; a later
            # first tick (restart without a saved file) waits for the candle recount.
            "openCrosses": 0 if minutes < _CASH_OPEN_MINUTES + 2 else None,
            "closeSide": 0,
            "minKey": current.hour * 60 + current.minute,
            "minLast": price,
        }
        _mark_extremes_dirty()
        return
    _track_open_cross(ext, price, current)
    if price > float(ext["hi"]):
        ext["hi"] = price
        ext["hiAt"] = current
        _mark_extremes_dirty()
    if price < float(ext["lo"]):
        ext["lo"] = price
        ext["loAt"] = current
        _mark_extremes_dirty()
    ext["last"] = price
    if _persist_dirty:
        persist_index_session_extremes()


def _open_side(close: float, day_open: float) -> int:
    if day_open <= 0 or close <= 0 or close == day_open:
        return 0
    return 1 if close > day_open else -1


def count_open_crosses(closes: list[float], day_open: float) -> tuple[int, int]:
    """How often consecutive 1-minute closes switched sides of ``day_open``.

    Returns ``(crosses, side of the last close)``; a close exactly at the open keeps the
    previous side. Used for the flat-day stand-aside (going-nowhere day read).
    """
    crosses, side = 0, 0
    for close in closes:
        s = _open_side(float(close or 0), float(day_open or 0))
        if not s:
            continue
        if side and s != side:
            crosses += 1
        side = s
    return crosses, side


def _track_open_cross(ext: dict[str, Any], price: float, current: Any) -> None:
    """Close the previous minute on the first tick of a new one and count open crosses."""
    key = current.hour * 60 + current.minute
    prev_key = ext.get("minKey")
    if prev_key is not None and key != prev_key:
        s = _open_side(float(ext.get("minLast") or 0), float(ext.get("open") or 0))
        if s:
            prev_side = int(ext.get("closeSide") or 0)
            if prev_side and s != prev_side and ext.get("openCrosses") is not None:
                ext["openCrosses"] = int(ext["openCrosses"]) + 1
                _mark_extremes_dirty()
            ext["closeSide"] = s
    ext["minKey"] = key
    ext["minLast"] = price


# ------------------------------------------------------------- restart survival


def _persist_enabled() -> bool:
    return bool(getattr(get_settings(), "index_session_extremes_persist_enabled", True))


def _extremes_store_path() -> Optional[Path]:
    root = str(getattr(get_settings(), "trade_store_dir", "") or "")
    return Path(root) / "index_session_extremes.json" if root else None


def _mark_extremes_dirty() -> None:
    global _persist_dirty
    _persist_dirty = True


def _ser(v: Any) -> Any:
    return v.isoformat() if isinstance(v, (_dt_cls, _date_cls)) else v


def _serialize_extreme(ext: dict[str, Any]) -> dict[str, Any]:
    keys = (
        "date", "open", "hi", "lo", "last", "fromCashOpen", "hiAt", "loAt", "startedAt",
        "openSource", "openCrosses", "closeSide",
    )
    return {k: _ser(ext.get(k)) for k in keys if k in ext}


def _deserialize_extreme(raw: Any) -> Optional[dict[str, Any]]:
    if not isinstance(raw, dict):
        return None
    try:
        out = dict(raw)
        out["date"] = _date_cls.fromisoformat(str(raw["date"]))
        for k in ("hiAt", "loAt", "startedAt"):
            out[k] = _dt_cls.fromisoformat(str(raw[k])) if raw.get(k) else None
        for k in ("open", "hi", "lo", "last"):
            out[k] = float(raw[k])
    except (KeyError, TypeError, ValueError):
        return None
    if out["hi"] <= 0 or out["lo"] <= 0 or out["hi"] < out["lo"]:
        return None
    out["fromCashOpen"] = bool(raw.get("fromCashOpen"))
    out["restored"] = True
    return out


def persist_index_session_extremes(*, force: bool = False) -> bool:
    """Write today's extremes to disk (throttled, atomic, no fsync). Never raises."""
    global _persist_last_mono, _persist_dirty
    try:
        if not _persist_enabled():
            return False
        now_m = time.monotonic()
        interval = float(
            getattr(get_settings(), "index_session_extremes_persist_interval_seconds", 2.0) or 0.0
        )
        if not force and _persist_last_mono and now_m - _persist_last_mono < interval:
            return False
        path = _extremes_store_path()
        if path is None:
            return False
        payload = {
            sym: _serialize_extreme(ext)
            for sym, ext in list(_session_extremes.items())
            if ext.get("fromCashOpen")
        }
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload, separators=(",", ":")), encoding="utf-8")
        os.replace(tmp, path)
        _persist_last_mono = now_m
        _persist_dirty = False
        return True
    except Exception as exc:  # telemetry-grade: never disturb the tick path
        logger.debug("index session extremes persist failed: %s", exc)
        return False


def _restore_symbol_extremes(sym: str, today: Any) -> Optional[dict[str, Any]]:
    """First tick for ``sym`` in this process: today's saved extremes, else None."""
    if sym in _restored_symbols:
        return None
    _restored_symbols.add(sym)
    try:
        if not _persist_enabled():
            return None
        path = _extremes_store_path()
        if path is None or not path.exists():
            return None
        raw = json.loads(path.read_text(encoding="utf-8") or "{}")
        ext = _deserialize_extreme((raw or {}).get(sym))
    except Exception as exc:
        logger.debug("index session extremes restore failed: %s", exc)
        return None
    if ext is None or ext["date"] != today or not ext["fromCashOpen"]:
        return None
    logger.info(
        "Restored %s session extremes after restart: hi %.2f @ %s, lo %.2f @ %s",
        sym, ext["hi"], ext.get("hiAt"), ext["lo"], ext.get("loAt"),
    )
    return ext


def _candle_fields(row: Any) -> Optional[tuple[Any, float, float, float, float]]:
    """(ts, open, high, low, close) from an Upstox candle row (list or dict)."""
    from app.services.upstox import _candle_ts

    ts = _candle_ts(row)
    try:
        if isinstance(row, (list, tuple)):
            o, h, l, c = (float(row[i]) for i in (1, 2, 3, 4))
        elif isinstance(row, dict):
            o, h, l, c = (float(row[k]) for k in ("open", "high", "low", "close"))
        else:
            return None
    except (IndexError, KeyError, TypeError, ValueError):
        return None
    if ts is None or h <= 0 or l <= 0:
        return None
    return ts, o, h, l, c


def merge_index_session_extremes_from_candles(
    symbol: str,
    candles: list[Any],
    *,
    now: Optional[Any] = None,
) -> Optional[dict[str, Any]]:
    """Fill today's extremes from 1-minute index candles (after a restart / missed ticks).

    The candle high/low (and the minute it printed) replace the tape's only where the
    candles saw further: a high/low made while the process was down is then timed
    correctly. Ties keep the tick time (more precise). The 09:15 candle open replaces an
    open that came from a post-restart tick. Returns the merged extreme or None.
    """
    from zoneinfo import ZoneInfo

    ist = ZoneInfo("Asia/Kolkata")
    sym = str(symbol or "").upper()
    current = now or _dt_cls.now(ist)
    current = current.astimezone(ist) if getattr(current, "tzinfo", None) else current.replace(tzinfo=ist)
    today = current.date()
    rows = []
    for row in candles or []:
        f = _candle_fields(row)
        if f is None:
            continue
        ts = f[0].astimezone(ist)
        if ts.date() != today or ts.hour * 60 + ts.minute < _CASH_OPEN_MINUTES:
            continue
        rows.append((ts, *f[1:]))
    if not sym or not rows:
        return None
    rows.sort(key=lambda r: r[0])
    c_open = rows[0][1]
    c_hi_row = max(rows, key=lambda r: r[2])  # first minute that printed the high
    c_lo_row = min(rows, key=lambda r: r[3])
    ext = _session_extremes.get(sym)
    if ext is None:
        restored = _restore_symbol_extremes(sym, today)
        if restored is not None:
            _session_extremes[sym] = restored
            ext = restored
    if ext is None or ext.get("date") != today or not ext.get("fromCashOpen"):
        ext = {
            "date": today, "open": c_open, "hi": c_hi_row[2], "lo": c_lo_row[3],
            "last": rows[-1][4], "fromCashOpen": True,
            "hiAt": c_hi_row[0], "loAt": c_lo_row[0], "openSource": "candles",
        }
        _session_extremes[sym] = ext
    else:
        if c_hi_row[2] > float(ext["hi"]) + 1e-9:
            ext["hi"], ext["hiAt"] = c_hi_row[2], c_hi_row[0]
        if c_lo_row[3] < float(ext["lo"]) - 1e-9:
            ext["lo"], ext["loAt"] = c_lo_row[3], c_lo_row[0]
        started = ext.get("startedAt")
        if (
            ext.get("openSource") != "candles"
            and isinstance(started, _dt_cls)
            and started.astimezone(ist).hour * 60 + started.astimezone(ist).minute
            > _CASH_OPEN_MINUTES + 1
        ):
            # The tape started after 09:16 (restart without a saved file): its "open"
            # is a later tick, not today's cash open.
            ext["open"], ext["openSource"] = c_open, "candles"
    # Recount open crosses from completed 1-minute closes (authoritative after a restart or
    # a WebSocket gap). The minute still forming is left to the tick tracker.
    cur_key = current.hour * 60 + current.minute
    done = [r[4] for r in rows if r[0].hour * 60 + r[0].minute < cur_key]
    if done and float(ext.get("open") or 0) > 0:
        crosses, side = count_open_crosses(done, float(ext["open"]))
        ext["openCrosses"], ext["closeSide"] = crosses, side
        ext["minKey"], ext["minLast"] = cur_key, float(ext.get("last") or rows[-1][4])
    ext["candleSyncedAt"] = current
    _mark_extremes_dirty()
    persist_index_session_extremes(force=True)
    return dict(ext)


def index_session_extremes_summary() -> dict[str, Any]:
    """Deployment HUD: today's tape extremes per index and whether they survived a restart."""
    out: dict[str, Any] = {
        "persistEnabled": _persist_enabled(),
        "candleSyncEnabled": bool(
            getattr(get_settings(), "index_session_extremes_candle_sync_enabled", True)
        ),
        "symbols": {},
    }
    for sym, ext in sorted(_session_extremes.items()):
        hi_at, lo_at = ext.get("hiAt"), ext.get("loAt")
        first = None
        if hi_at is not None and lo_at is not None and hi_at != lo_at:
            first = "high" if hi_at < lo_at else "low"
        synced = ext.get("candleSyncedAt")
        out["symbols"][sym] = {
            "date": _ser(ext.get("date")),
            "hi": ext.get("hi"),
            "lo": ext.get("lo"),
            "hiAt": _ser(hi_at),
            "loAt": _ser(lo_at),
            "firstExtreme": first,
            "restoredAfterRestart": bool(ext.get("restored")),
            "openSource": ext.get("openSource") or "tick",
            "openCrosses": ext.get("openCrosses"),
            "candleSyncedAt": _ser(synced),
        }
    return out


_candle_sync_at: dict[str, Any] = {}


async def sync_index_session_extremes_from_candles(
    client: Any,
    *,
    symbols: Optional[list[str]] = None,
    now: Optional[Any] = None,
) -> dict[str, bool]:
    """Backfill / re-check today's extremes from Upstox 1m candles.

    Called from the live loop (after 09:16). Per symbol: right after start, then every
    ``index_session_extremes_candle_sync_minutes`` (one REST call each); a failed symbol
    is retried after a minute. Covers restarts and WebSocket gaps. Never raises.
    """
    from zoneinfo import ZoneInfo

    out: dict[str, bool] = {}
    settings = get_settings()
    if not bool(getattr(settings, "index_session_extremes_candle_sync_enabled", True)) or client is None:
        return out
    ist = ZoneInfo("Asia/Kolkata")
    current = now or _dt_cls.now(ist)
    current = current.astimezone(ist) if getattr(current, "tzinfo", None) else current.replace(tzinfo=ist)
    if current.hour * 60 + current.minute < _CASH_OPEN_MINUTES + 1:
        return out
    wanted = symbols or [
        s.strip().upper()
        for s in str(getattr(settings, "index_lift_turn_symbols_csv", "SENSEX,NIFTY,BANKNIFTY") or "").split(",")
        if s.strip()
    ]
    every_s = 60.0 * float(
        getattr(settings, "index_session_extremes_candle_sync_minutes", 10.0) or 10.0
    )
    for sym in wanted:
        last_ok, last_try = _candle_sync_at.get(sym, (None, None))
        if last_ok is not None and last_ok.date() == current.date() and (
            (current - last_ok).total_seconds() < every_s
        ):
            continue
        if last_try is not None and 0 <= (current - last_try).total_seconds() < 60.0:
            continue
        key = INDEX_KEYS.get(sym)
        if not key:
            continue
        try:
            candles = await client.get_intraday_candles_v3(key, unit="minutes", interval=1)
            merged = merge_index_session_extremes_from_candles(sym, candles, now=current)
        except Exception as exc:
            logger.debug("index extremes candle sync failed for %s: %s", sym, exc)
            _candle_sync_at[sym] = (last_ok, current)
            out[sym] = False
            continue
        _candle_sync_at[sym] = (current if merged is not None else last_ok, current)
        out[sym] = merged is not None
    return out


def index_session_extreme_order(
    symbol: str,
    hi: float,
    lo: float,
    *,
    tolerance_pct: float = 0.03,
) -> Optional[str]:
    """Which of today's extremes came first: ``"high_first"``, ``"low_first"`` or None.

    Uses the tick tape's timestamps, only when the tape's high/low match the resolved
    day high/low (within ``tolerance_pct`` %). After a restart, or when the broker range
    is wider than the tape saw, the order is unknown and callers must not assume one.
    """
    ext = index_session_extremes(symbol)
    if not ext.get("fromCashOpen"):
        return None
    hi_at, lo_at = ext.get("hiAt"), ext.get("loAt")
    if hi_at is None or lo_at is None or hi_at == lo_at:
        return None
    tape_hi, tape_lo = float(ext.get("hi") or 0), float(ext.get("lo") or 0)
    if hi <= 0 or lo <= 0 or tape_hi <= 0 or tape_lo <= 0:
        return None
    tol = max(hi, lo) * max(0.0, float(tolerance_pct)) / 100.0
    if abs(tape_hi - hi) > tol or abs(tape_lo - lo) > tol:
        return None
    return "high_first" if hi_at < lo_at else "low_first"


def broker_day_ohlc(snap: Any) -> tuple[float, float, float]:
    """Live today open/high/low stamped from the index quote. Not the chart window."""
    if snap is None:
        return 0.0, 0.0, 0.0
    try:
        ca = getattr(snap, "chartAnalysis", None)
        inst = getattr(ca, "institutional", None) if ca is not None else None
        if isinstance(inst, dict):
            return (
                float(inst.get("dayOpen") or 0),
                float(inst.get("dayHigh") or 0),
                float(inst.get("dayLow") or 0),
            )
    except Exception:
        pass
    return 0.0, 0.0, 0.0


def resolve_index_session(symbol: str, snap: Any = None) -> dict[str, float]:
    """Today's cash open/high/low/last.

    The live quote open wins over the tick tape. A pre-open print, or the
    first tick after a restart, is not today's open.
    """
    ext = index_session_extremes(symbol)
    cash_tape = bool(ext.get("fromCashOpen"))
    session_open = float(ext.get("open") or 0) if cash_tape else 0.0
    hi = float(ext.get("hi") or 0) if cash_tape else 0.0
    lo = float(ext.get("lo") or 0) if cash_tape else 0.0
    last = float(ext.get("last") or 0)
    day_open, day_high, day_low = broker_day_ohlc(snap)
    if day_open > 0:
        session_open = day_open
    if day_high > 0:
        hi = max(hi, day_high) if hi > 0 else day_high
    if day_low > 0:
        lo = min(lo, day_low) if lo > 0 else day_low
    spot = float(getattr(snap, "spot", 0) or 0) or last
    if spot > 0:
        hi = max(hi, spot) if hi > 0 else spot
        lo = min(lo, spot) if lo > 0 else spot
    return {
        "open": session_open,
        "hi": hi,
        "lo": lo,
        "last": spot if spot > 0 else last,
    }


def _snap_session_extremes(snap: Any) -> tuple[float, float]:
    """Live today high/low. A missing quote range stays missing.

    SMC sessionHigh/sessionLow are the chart window. At the open that window
    is yesterday, so they are not today's high and low.
    """
    if snap is None:
        return 0.0, 0.0
    try:
        ca = getattr(snap, "chartAnalysis", None)
        inst = getattr(ca, "institutional", None) if ca is not None else None
        if isinstance(inst, dict):
            day_hi = float(inst.get("dayHigh") or 0)
            day_lo = float(inst.get("dayLow") or 0)
            if day_hi > 0 and day_lo > 0:
                return day_hi, day_lo
    except Exception:
        pass
    return 0.0, 0.0


def record_index_ltp_1s(symbol: str, ltp: float, *, now_mono: Optional[float] = None) -> None:
    """Keep one index price per second (the latest tick in that second), ~18 minutes deep."""
    try:
        price = float(ltp)
    except (TypeError, ValueError):
        return
    if price <= 0:
        return
    now = time.monotonic() if now_mono is None else float(now_mono)
    buf = _ltp_1s[str(symbol or "").upper()]
    if buf and now - buf[-1][0] < 1.0:
        buf[-1] = (buf[-1][0], price)
        return
    buf.append((now, price))
    cutoff = now - _LTP_1S_KEEP_SECONDS
    while buf and buf[0][0] < cutoff:
        buf.popleft()


def index_net_move_pct(
    symbol: str,
    seconds: float,
    *,
    now_mono: Optional[float] = None,
    max_age_seconds: float = 30.0,
    max_gap_seconds: float = 60.0,
) -> Optional[dict[str, float]]:
    """Index % move over the last ``seconds`` (positive = index up), or None when unknown.

    Unknown means: no fresh tick in ``max_age_seconds`` (feed down), or no sample from at
    least ``seconds`` ago (restart / feed gap), so callers can fail closed.
    """
    buf = _ltp_1s.get(str(symbol or "").upper())
    if not buf or len(buf) < 2:
        return None
    now = time.monotonic() if now_mono is None else float(now_mono)
    last_ts, last = buf[-1]
    if now - last_ts > float(max_age_seconds):
        return None
    cutoff = now - float(seconds)
    start: Optional[tuple[float, float]] = None
    for ts, price in reversed(buf):
        if ts <= cutoff:
            start = (ts, price)
            break
    if start is None or cutoff - start[0] > float(max_gap_seconds) or start[1] <= 0:
        return None
    return {
        "netPct": round((last - start[1]) / start[1] * 100.0, 4),
        "fromSecondsAgo": round(now - start[0], 1),
        "ageSeconds": round(now - last_ts, 1),
    }


def index_net_move_status(seconds: float, symbols: tuple[str, ...] = ("NIFTY", "SENSEX")) -> dict[str, Any]:
    """Status-page read: each index's move over ``seconds`` (None = not enough live ticks yet)."""
    return {sym: index_net_move_pct(sym, seconds) for sym in symbols}


def recent_index_drift(
    symbol: str,
    side: Any,
    *,
    window_seconds: Optional[float] = None,
) -> dict[str, Any]:
    """Net same-direction spot move over a window — catches steady grinds, not just spikes.

    Some FTVs are driven by a slow index bleed rather than sharp 3s spikes (Aug19 SENSEX
    76900 PE: ~-99pts/90s, each 3s step below the spike bar). The NET move over the window
    naturally cancels chop (mean-reversion nets to ~0), so a modest threshold isolates a
    genuine directional grind that lifts the aligned option side.
    """
    settings = get_settings()
    out = {"net_pct": 0.0, "pts": 0.0, "aligned": False, "drift": False}
    if not bool(getattr(settings, "index_drift_enabled", True)):
        return out
    sym = str(symbol or "").upper()
    hist = _ltp_history.get(sym)
    if not hist or len(hist) < 2:
        return out
    if window_seconds is None:
        window_seconds = float(
            getattr(settings, "index_drift_window_seconds", 45.0) or 45.0
        )
    now = hist[-1][0]
    cutoff = now - float(window_seconds)
    start_ltp = None
    for ts, ltp in hist:
        if ts >= cutoff:
            start_ltp = ltp
            break
    last_ltp = hist[-1][1]
    if not start_ltp or start_ltp <= 0 or last_ltp <= 0:
        return out
    net_pct = (last_ltp - start_ltp) / start_ltp * 100.0
    out["net_pct"] = round(net_pct, 4)
    out["pts"] = round(last_ltp - start_ltp, 1)
    side_u = _side_str(side)
    min_move = float(getattr(settings, "index_drift_min_move_pct", 0.05) or 0.05)
    if side_u == "CALL":
        out["aligned"] = net_pct >= min_move
    elif side_u == "PUT":
        out["aligned"] = net_pct <= -min_move
    else:
        out["aligned"] = abs(net_pct) >= min_move
    out["drift"] = bool(out["aligned"])
    return out


def recent_index_spike_thrust(
    symbol: str,
    side: Any,
    *,
    window_seconds: Optional[float] = None,
) -> dict[str, Any]:
    """Summarise the recent history of index spike MOMENTS for one side.

    A cluster of same-direction spot spikes in a short window is a far stronger
    "the index is thrusting" signal than a single blip — it is what typically drags a
    coiled BUILDING strike into a flat->vertical lift. Returns the count of aligned
    spikes, their net %, and whether they form a burst.
    """
    settings = get_settings()
    out = {"count": 0, "aligned_count": 0, "net_pct": 0.0, "burst": False}
    if not bool(getattr(settings, "index_spike_history_enabled", True)):
        return out
    sym = str(symbol or "").upper()
    hist = _spike_history.get(sym)
    if not hist:
        return out
    if window_seconds is None:
        window_seconds = float(
            getattr(settings, "index_spike_history_window_seconds", 45.0) or 45.0
        )
    now = time.monotonic()
    cutoff = now - float(window_seconds)
    recent = [(ts, v3) for ts, v3 in hist if ts >= cutoff]
    if not recent:
        return out
    side_u = _side_str(side)
    if side_u == "CALL":
        aligned = [v3 for _ts, v3 in recent if v3 > 0]
    elif side_u == "PUT":
        aligned = [v3 for _ts, v3 in recent if v3 < 0]
    else:
        aligned = [v3 for _ts, v3 in recent]
    out["count"] = len(recent)
    out["aligned_count"] = len(aligned)
    out["net_pct"] = round(sum(aligned), 4)
    min_count = int(getattr(settings, "index_spike_burst_min_count", 3) or 3)
    out["burst"] = len(aligned) >= min_count
    return out


@dataclass
class IndexTickHelpers:
    """Index-level confirmation board for one symbol + option side."""

    symbol: str = ""
    side: str = ""
    velocity_3s: float = 0.0
    velocity_9s: float = 0.0
    tick_align: bool = False
    tick_spike: bool = False
    spike_burst: bool = False
    spike_burst_count: int = 0
    drift_align: bool = False
    drift_net_pct: float = 0.0
    mom_align: bool = False
    squeeze_align: bool = False
    breadth_align: bool = False
    helpers: list[str] = field(default_factory=list)
    helper_count: int = 0
    confirming: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def reset_index_tick_helpers_for_tests() -> None:
    global _observer_registered, _persist_last_mono, _persist_dirty
    _last_spike.clear()
    _spike_history.clear()
    _ltp_history.clear()
    _ltp_1s.clear()
    _session_extremes.clear()
    _pending_wake_symbols.clear()
    _restored_symbols.clear()
    _candle_sync_at.clear()
    _persist_last_mono = 0.0
    _persist_dirty = False
    # Keep observer registered across tests once installed.
    _ = _observer_registered


def ensure_index_tick_observer() -> None:
    """Idempotent: register thin index-tick observer on the WS tape."""
    global _observer_registered
    if _observer_registered:
        return
    settings = get_settings()
    if not bool(getattr(settings, "index_tick_helpers_enabled", True)):
        return
    from app.services.tick_store import on_tick

    on_tick(_on_index_tick)
    _observer_registered = True


def _norm_key(key: str) -> str:
    return str(key or "").replace(":", "|")


def _on_index_tick(instrument_key: str, ltp: float) -> None:
    """Lightweight: only act on NIFTY/SENSEX/BANKNIFTY index keys."""
    symbol = _INDEX_SYMBOL_BY_KEY.get(_norm_key(instrument_key))
    if not symbol:
        return
    record_index_ltp_1s(symbol, ltp)
    settings = get_settings()
    if not bool(getattr(settings, "index_tick_helpers_enabled", True)):
        return
    # Record EVERY index tick into the longer LTP buffer first (drift needs the full grind,
    # not only spikes). Bounded by the drift history window.
    if bool(getattr(settings, "index_drift_enabled", True)):
        lh = _ltp_history[symbol]
        lh.append((time.monotonic(), float(ltp)))
        hist_secs = float(
            getattr(settings, "index_drift_history_seconds", 120.0) or 120.0
        )
        cutoff = time.monotonic() - hist_secs
        while lh and lh[0][0] < cutoff:
            lh.popleft()
    # Today's cash open/high/low. Pre-open ticks are ignored so they cannot
    # become the open the helper measures from.
    try:
        record_index_session_extreme(symbol, float(ltp))
    except Exception:
        pass
    try:
        from app.services.tick_store import get_velocity_pct

        key = INDEX_KEYS.get(symbol)
        if not key:
            return
        v3 = get_velocity_pct(
            key,
            window_seconds=3.0,
            max_age_seconds=3.0,
            min_span_seconds=0.5,
        )
        v9 = get_velocity_pct(
            key,
            window_seconds=9.0,
            max_age_seconds=5.0,
            min_span_seconds=1.0,
        )
    except Exception:
        return
    if v3 is None:
        return
    spike_abs = float(
        getattr(settings, "index_tick_spike_abs_velocity_3s", 0.035) or 0.035
    )
    if abs(float(v3)) < spike_abs:
        return
    _last_spike[symbol] = {
        "v3": float(v3),
        "v9": float(v9 or 0.0),
        "ltp": float(ltp),
    }
    if bool(getattr(settings, "index_spike_history_enabled", True)):
        hist = _spike_history[symbol]
        hist.append((time.monotonic(), float(v3)))
        max_len = int(getattr(settings, "index_spike_history_max", 40) or 40)
        while len(hist) > max(1, max_len):
            hist.popleft()
    if bool(getattr(settings, "index_tick_wake_building_cycle", True)):
        _pending_wake_symbols.add(symbol)


def peek_index_spike_wake(
    symbols: Optional[set[str]] = None,
) -> tuple[bool, list[str]]:
    """True when an index spike should wake BUILDING re-score for watched symbols."""
    if not _pending_wake_symbols:
        return False, []
    if symbols is None:
        hit = sorted(_pending_wake_symbols)
        return bool(hit), hit
    hit = sorted(s for s in _pending_wake_symbols if s in symbols)
    return bool(hit), hit


def clear_index_spike_wake(symbols: Optional[set[str]] = None) -> None:
    if symbols is None:
        _pending_wake_symbols.clear()
        return
    for s in list(symbols):
        _pending_wake_symbols.discard(s)


def last_index_spike(symbol: str) -> dict[str, Any]:
    return dict(_last_spike.get(str(symbol).upper()) or {})


def _side_str(side: Any) -> str:
    if hasattr(side, "value"):
        return str(side.value).upper()
    return str(side or "").upper()


def evaluate_index_tick_helpers(
    *,
    snap: Any,
    side: Any,
    alert: Optional[dict[str, Any]] = None,
) -> IndexTickHelpers:
    """Score index-level helpers that typically precede a strike premium lift."""
    settings = get_settings()
    out = IndexTickHelpers()
    if not bool(getattr(settings, "index_tick_helpers_enabled", True)):
        return out

    symbol = str(
        getattr(snap, "symbol", "")
        or (alert or {}).get("symbol")
        or ""
    ).upper()
    side_u = _side_str(side) or _side_str((alert or {}).get("side"))
    out.symbol = symbol
    out.side = side_u
    if not symbol or side_u not in ("CALL", "PUT"):
        return out

    # Live index tape velocity (actual spot move, not strike premium).
    key = INDEX_KEYS.get(symbol)
    if key:
        try:
            from app.services.tick_store import get_velocity_pct

            v3 = get_velocity_pct(
                key,
                window_seconds=3.0,
                max_age_seconds=5.0,
                min_span_seconds=0.5,
            )
            v9 = get_velocity_pct(
                key,
                window_seconds=9.0,
                max_age_seconds=8.0,
                min_span_seconds=1.0,
            )
            if v3 is not None:
                out.velocity_3s = float(v3)
            if v9 is not None:
                out.velocity_9s = float(v9)
        except Exception:
            pass
    # Fall back to last spike stamp if live tape is quiet but we just saw a spike.
    if out.velocity_3s == 0.0:
        spike = last_index_spike(symbol)
        if spike:
            out.velocity_3s = float(spike.get("v3") or 0)
            out.velocity_9s = float(spike.get("v9") or out.velocity_9s)

    min_align = float(
        getattr(settings, "index_tick_align_abs_velocity_3s", 0.02) or 0.02
    )
    spike_abs = float(
        getattr(settings, "index_tick_spike_abs_velocity_3s", 0.035) or 0.035
    )
    if side_u == "CALL":
        out.tick_align = out.velocity_3s >= min_align
        out.tick_spike = out.velocity_3s >= spike_abs
    else:
        out.tick_align = out.velocity_3s <= -min_align
        out.tick_spike = out.velocity_3s <= -spike_abs

    # Chart momentum turn (5 vs 15) — index accelerating into the option side.
    chart = getattr(snap, "spotChart", None) if snap is not None else None
    if chart is not None:
        mom5 = float(getattr(chart, "momentum5Pct", 0) or 0)
        mom15 = float(getattr(chart, "momentum15Pct", 0) or 0)
        shift = float(
            getattr(settings, "index_tick_mom_shift_pct", 0.03) or 0.03
        )
        if side_u == "CALL":
            out.mom_align = mom5 >= mom15 + shift and mom5 > 0
        else:
            out.mom_align = mom5 <= mom15 - shift and mom5 < 0
        # Soft: chart already direction-aligned counts as mom helper too.
        if not out.mom_align:
            try:
                from app.engines.spot_direction import side_aligned_with_chart

                if side_aligned_with_chart(side_u, chart):
                    direction = str(getattr(chart, "direction", "") or "").upper()
                    if direction in ("BULLISH", "BEARISH"):
                        out.mom_align = True
            except Exception:
                pass

    # Squeeze release toward the side.
    try:
        from app.engines.advanced_indicators import index_squeeze_confirms_side

        out.squeeze_align = bool(index_squeeze_confirms_side(side_u, snap))
    except Exception:
        out.squeeze_align = False

    # Breadth bias (index constituents / session bias).
    try:
        from app.engines.symbol_cooldown import side_aligned_with_breadth

        bias = str(getattr(getattr(snap, "breadth", None), "bias", "") or "")
        out.breadth_align = bool(side_aligned_with_breadth(side_u, bias))
    except Exception:
        out.breadth_align = False

    # History of spike moments — a burst of same-direction spot spikes is a strong thrust.
    thrust = recent_index_spike_thrust(symbol, side_u)
    out.spike_burst = bool(thrust.get("burst"))
    out.spike_burst_count = int(thrust.get("aligned_count") or 0)

    # Sustained drift — a steady same-direction grind below the sharp spike bar.
    drift = recent_index_drift(symbol, side_u)
    out.drift_align = bool(drift.get("drift"))
    out.drift_net_pct = float(drift.get("net_pct") or 0.0)

    helpers: list[str] = []
    if out.tick_spike:
        helpers.append("index_tick_spike")
    elif out.tick_align:
        helpers.append("index_tick_align")
    if out.spike_burst:
        helpers.append("index_spike_burst")
    if out.drift_align:
        helpers.append("index_drift")
    if out.mom_align:
        helpers.append("index_mom_turn")
    if out.squeeze_align:
        helpers.append("index_squeeze")
    if out.breadth_align:
        helpers.append("index_breadth")

    out.helpers = helpers
    out.helper_count = len(helpers)
    min_needed = int(
        getattr(settings, "index_tick_min_helpers_confirm", 2) or 2
    )
    # Need tape or structure — never breadth alone. Spike burst / sustained drift both
    # count as tape thrust (the actual spot move behind a strike lift).
    has_tape = bool(
        {"index_tick_spike", "index_tick_align", "index_spike_burst", "index_drift"}
        & set(helpers)
    )
    has_structure = bool(
        {"index_mom_turn", "index_squeeze", "index_breadth"} & set(helpers)
    )
    out.confirming = (
        out.helper_count >= min_needed and (has_tape or (has_structure and out.mom_align))
    )
    # Single strong spike + one structure helper is enough (Aug19 shape).
    if out.tick_spike and has_structure:
        out.confirming = True
    # A confirmed same-direction spike burst plus any structure is a strong thrust.
    if out.spike_burst and has_structure:
        out.confirming = True
    # A sustained same-direction drift plus any structure confirms a grind-driven lift.
    if out.drift_align and has_structure:
        out.confirming = True
    return out


def stamp_index_tick_helpers(
    alert: dict[str, Any],
    helpers: IndexTickHelpers,
) -> dict[str, Any]:
    """Attach index helper board onto live alert for FTV / UI / archive replay."""
    out = dict(alert)
    out["indexSpotMove3s"] = round(helpers.velocity_3s, 4)
    out["indexSpotMove9s"] = round(helpers.velocity_9s, 4)
    out["indexTickAlign"] = bool(helpers.tick_align)
    out["indexTickSpike"] = bool(helpers.tick_spike)
    out["indexSpikeBurst"] = bool(helpers.spike_burst)
    out["indexSpikeBurstCount"] = int(helpers.spike_burst_count)
    out["indexDrift"] = bool(helpers.drift_align)
    out["indexDriftNetPct"] = round(float(helpers.drift_net_pct), 4)
    out["indexMomAlign"] = bool(helpers.mom_align)
    out["indexSqueezeAlign"] = bool(helpers.squeeze_align)
    out["indexHelpers"] = list(helpers.helpers)
    out["indexHelperCount"] = int(helpers.helper_count)
    out["indexHelpersConfirm"] = bool(helpers.confirming)
    return out


def index_helpers_confirm_from_alert(alert: Optional[dict[str, Any]]) -> bool:
    if not isinstance(alert, dict):
        return False
    if bool(alert.get("indexHelpersConfirm")):
        return True
    helpers = alert.get("indexHelpers") or []
    if isinstance(helpers, list) and len(helpers) >= 2:
        return "index_tick_spike" in helpers or "index_tick_align" in helpers
    return False


def index_trend_breakout(
    symbol: str,
    side: Any,
    snap: Any = None,
    *,
    settings: Any = None,
) -> dict[str, Any]:
    """Is the INDEX genuinely breaking out on this side right now?

    A morning "chop/worst day" verdict goes stale once the spot actually trends. This is
    True only when ALL hold: spot at/near a fresh session extreme (new high for CALL / low
    for PUT), aligned 5m momentum, AND a confirmed index thrust (sustained drift OR a
    same-direction spike burst). It requires a real session range + sustained thrust, so a
    single spike on a flat chop tape cannot trip it.
    """
    settings = settings or get_settings()
    out: dict[str, Any] = {"breakout": False, "reasons": []}
    if not bool(getattr(settings, "worst_day_intraday_trend_override_enabled", True)):
        return out
    sym = str(symbol or "").upper()
    side_u = _side_str(side)
    if side_u not in ("CALL", "PUT"):
        return out
    resolved = resolve_index_session(sym, snap)
    hi = float(resolved.get("hi") or 0)
    lo = float(resolved.get("lo") or 0)
    spot = float(getattr(snap, "spot", 0) or 0) or float(resolved.get("last") or 0)
    # Widen only with the live today range. A chart sessionHigh from the
    # multi-day window is not today's high.
    snap_hi, snap_lo = _snap_session_extremes(snap)
    if snap_hi > 0:
        hi = max(hi, snap_hi)
    if snap_lo > 0:
        lo = min(lo, snap_lo) if lo > 0 else snap_lo
    if spot <= 0 or hi <= 0 or lo <= 0:
        return out
    range_pct = (hi - lo) / lo * 100.0 if lo else 0.0
    min_range = float(getattr(settings, "index_trend_override_min_range_pct", 0.15) or 0.15)
    if range_pct < min_range:
        out["reasons"].append("range_too_tight")
        return out
    near_pct = float(getattr(settings, "index_trend_override_near_extreme_pct", 0.05) or 0.05)
    mom_min = float(getattr(settings, "index_trend_override_min_mom5_pct", 0.10) or 0.10)
    chart = getattr(snap, "spotChart", None) if snap is not None else None
    mom5 = float(getattr(chart, "momentum5Pct", 0) or 0) if chart is not None else 0.0
    drift = recent_index_drift(sym, side_u)
    thrust = recent_index_spike_thrust(sym, side_u)
    if side_u == "CALL":
        near = spot >= hi * (1.0 - near_pct / 100.0)
        mom_ok = mom5 >= mom_min
    else:
        near = spot <= lo * (1.0 + near_pct / 100.0)
        mom_ok = mom5 <= -mom_min
    thrust_ok = bool(drift.get("drift") or thrust.get("burst"))
    reasons: list[str] = []
    if near:
        reasons.append("near_session_%s" % ("high" if side_u == "CALL" else "low"))
    if mom_ok:
        reasons.append("mom5_%.2f" % mom5)
    if thrust_ok:
        reasons.append("index_thrust")
    out.update(
        {
            "breakout": bool(near and mom_ok and thrust_ok),
            "reasons": reasons,
            "side": side_u,
            "symbol": sym,
            "spot": round(spot, 2),
            "hi": round(hi, 2),
            "lo": round(lo, 2),
            "rangePct": round(range_pct, 3),
            "mom5": mom5,
            "driftNetPct": drift.get("net_pct"),
            "spikeBurst": bool(thrust.get("burst")),
        }
    )
    return out


def index_trend_override_active(
    snapshots: Optional[dict[str, Any]],
    *,
    settings: Any = None,
) -> tuple[bool, dict[str, Any]]:
    """Session-level: any index breaking out (either side) lifts the stale worst-day pause."""
    settings = settings or get_settings()
    if not bool(getattr(settings, "worst_day_intraday_trend_override_enabled", True)):
        return False, {}
    for sym, snap in (snapshots or {}).items():
        if snap is None or not getattr(snap, "dataAvailable", True):
            continue
        for side in ("CALL", "PUT"):
            bo = index_trend_breakout(sym, side, snap, settings=settings)
            if bo.get("breakout"):
                return True, bo
    return False, {}
