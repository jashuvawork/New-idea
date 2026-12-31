"""Late-start option backfill: rebuild the morning the bot never saw from Upstox 1m candles.

Dec 29: the server came up at 12:16 and Upstox logged in at 12:17. The index day
high/low came back from candles, but every option's session open/low/peak started at
12:17 — the option chain carries no day OHLC. NIFTY 25200 CE had run ₹190 → ~₹250 at
09:50 and collapsed to ~₹25 by 12:31; the bot saw only ₹25 → ₹43 and called the
bounce a mid-rip coil (``mid_rip_armed_coil`` keys off the session peak), and the
radar showed "open +66%" on a contract down 77% on the day.

This fills only the gap at the start of the session — 09:15 up to the first premium
tape batch of today (or now, when there is no tape) — for the contracts on the current
chain, CE and PE alike, with what a running bot would have recorded:

* every minute counts, OTM ones included, while ``explosion_track_unscanned_day_extremes_enabled``
  is on (default): a running bot remembers a skipped strike's day low/high too. With it
  off a minute counts only while the strike sat inside the entry scan (the same ATM band
  and ATM/ITM + shallow-OTM rule as ``scan_chain_explosions``);
* open = first scanned minute's open (the bot never saw an earlier price);
* low / peak / post-open low merge only (never raise a low, never lower a peak).

Runs once per day per process in the background; a failed or partial pass retries a
few times. Never raises into the trading loop.
"""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, timedelta
from typing import Any, Mapping, Optional

from app.config import get_settings

logger = logging.getLogger(__name__)

_CASH_OPEN_MINUTES = 9 * 60 + 15

_state: dict[str, Any] = {"date": None, "done": False, "tries": 0, "lastTry": None}
_task: Optional[asyncio.Task] = None


def reset_session_gap_backfill_for_tests() -> None:
    global _task
    _state.update({"date": None, "done": False, "tries": 0, "lastTry": None})
    _task = None


def _ist_now(now: Optional[datetime] = None) -> datetime:
    from app.engines.explosion_detector import IST

    current = now or datetime.now(IST)
    if current.tzinfo is None:
        current = current.replace(tzinfo=IST)
    return current.astimezone(IST)


def first_tape_ts(date: str) -> Optional[datetime]:
    """Timestamp of today's first premium-tape batch (first readable line only)."""
    from app.services.radar_learning import _parse_ts, premium_tape_path

    path = premium_tape_path(date)
    if not path.exists():
        return None
    try:
        with path.open("rb") as handle:
            for _ in range(50):
                raw = handle.readline()
                if not raw:
                    break
                if not raw.strip():
                    continue
                try:
                    batch = json.loads(raw)
                except (json.JSONDecodeError, UnicodeDecodeError):
                    continue
                ts = _parse_ts(batch.get("ts")) if isinstance(batch, dict) else None
                if ts is not None:
                    return ts
    except OSError:
        return None
    return None


def session_gap_window(
    now: Optional[datetime] = None,
    *,
    tape_start: Optional[datetime] = None,
    settings: Any = None,
) -> Optional[tuple[datetime, datetime]]:
    """(09:15, end) when the bot missed the start of today's session, else None."""
    settings = settings or get_settings()
    current = _ist_now(now)
    start = current.replace(hour=9, minute=15, second=0, microsecond=0)
    end = _ist_now(tape_start) if tape_start is not None else current
    if end.date() != current.date():
        end = current
    end = min(end, current)
    min_gap = float(getattr(settings, "session_gap_candle_backfill_min_gap_minutes", 5.0) or 5.0)
    if (end - start).total_seconds() < min_gap * 60.0:
        return None
    return start, end


def strike_in_entry_scan(
    symbol: str,
    side: str,
    strike: float,
    spot: float,
    *,
    expiry_day: bool,
    premium: float = 0.0,
    volume: float = 0.0,
    when: Optional[datetime] = None,
    settings: Any = None,
) -> bool:
    """Would ``scan_chain_explosions`` have scanned this strike at this price and minute?

    Mirrors the chain scan: ATM ± scan range; with ATM/ITM-only on, an OTM strike only
    inside the shallow-OTM band and then only like ``_shallow_otm_monitor_eligible``
    (open-window cheap-premium path, else explosion premium band, plus the day-volume
    floor; ``volume`` 0 = unknown, as live). ``premium`` 0 skips the price checks.
    """
    from app.engines.explosion_detector import resolve_explosion_scan_range
    from app.engines.moneyness import atm_strike, classify_moneyness, strike_step
    from app.engines.premium_filter import premium_in_band
    from app.engines.session_timing import in_open_premium_window_at

    settings = settings or get_settings()
    if spot <= 0 or strike <= 0:
        return False
    atm = atm_strike(spot, symbol)
    scan_range = resolve_explosion_scan_range(symbol, settings, expiry_day=expiry_day)
    if abs(float(strike) - atm) > scan_range:
        return False
    if not bool(getattr(settings, "explosion_scan_atm_itm_only", True)):
        return True
    if classify_moneyness(side, float(strike), float(spot), symbol=symbol, atm=atm) != "OTM":
        return True
    step = strike_step(symbol)
    tolerance = float(getattr(settings, "moneyness_atm_tolerance_points", step) or step)
    max_steps = int(getattr(settings, "explosion_shallow_otm_history_steps", 1) or 1)
    if abs(float(strike) - atm) > tolerance + step * max(0, max_steps):
        return False
    prem = float(premium or 0)
    if prem <= 0:
        return True
    min_volume = float(getattr(settings, "explosion_shallow_otm_history_min_volume", 25000) or 25000)
    volume_ok = float(volume or 0) <= 0 or float(volume) >= min_volume
    if when is not None and in_open_premium_window_at(when):
        open_floor = float(getattr(settings, "expiry_open_cheap_premium_min_inr", 10.0) or 10.0)
        max_prem = max(
            float(getattr(settings, "max_option_premium_inr", 300.0) or 300.0),
            float(getattr(settings, "explosion_max_premium_inr", 650.0) or 650.0),
        )
        if open_floor <= prem <= max_prem:
            return volume_ok
    if not premium_in_band(prem, mode="explosion"):
        return False
    return volume_ok


def _candle_volume(row: Any) -> float:
    try:
        raw = row[5] if isinstance(row, (list, tuple)) else row.get("volume")
        return max(0.0, float(raw or 0))
    except (IndexError, AttributeError, TypeError, ValueError):
        return 0.0


def _minute_rows(candles: list[Any], start: datetime, end: datetime) -> list[tuple]:
    """(ts, open, high, low, close, cumulative day volume) for minutes in [start, end)."""
    from app.engines.index_tick_helpers import _candle_fields

    rows = []
    for row in candles or []:
        f = _candle_fields(row)
        if f is None:
            continue
        ts = _ist_now(f[0])
        if ts < end:
            rows.append((ts, *f[1:], _candle_volume(row)))
    rows.sort(key=lambda r: r[0])
    out, cum = [], 0.0
    for ts, o, h, lo, c, vol in rows:
        cum += vol
        if ts >= start:
            out.append((ts, o, h, lo, c, cum))
    return out


def extremes_from_candles(
    candles: list[Any],
    *,
    start: datetime,
    end: datetime,
    scanned_at: Optional[Any] = None,
    settings: Any = None,
) -> Optional[tuple[float, float, float, float, float]]:
    """(first, low, high, post_open_low, high_after_low) over the gap's scanned minutes.

    ``scanned_at(ts, price, day_volume) -> bool`` says whether the strike was inside the
    entry scan at that minute and price (None = always). Micro prints below the session
    baseline floor never count. ``post_open_low`` is 0 when no scanned minute fell after
    the post-open cutoff. ``high_after_low`` is the highest scanned print from the minute
    of the gap's low onward (that minute's own high included — order inside one minute is
    unknown, so this errs toward an earlier, stricter read). None when nothing counted.
    """
    from app.engines.explosion_detector import post_open_cutoff_reached, session_move_min_baseline

    settings = settings or get_settings()
    floor = session_move_min_baseline(settings)

    def _ok(ts: datetime, price: float, vol: float) -> bool:
        return price >= floor and (scanned_at is None or scanned_at(ts, price, vol))

    first = low = high = post_low = after_low = 0.0
    for ts, o, h, lo, _c, vol in _minute_rows(candles, start, end):
        if first <= 0 and _ok(ts, o, vol):
            first = float(o)
        low_ok = _ok(ts, lo, vol)
        high_ok = _ok(ts, h, vol)
        if low_ok and (low <= 0 or lo < low):
            low = float(lo)
            after_low = float(h) if high_ok else float(lo)
        elif low > 0 and high_ok and h > after_low:
            after_low = float(h)
        if h > high and high_ok:
            high = float(h)
        # The minute's low printed somewhere inside it; count it post-open only when the
        # whole minute is past the cutoff (never anchors to the opening auction print).
        if low_ok and post_open_cutoff_reached(ts, settings) and (post_low <= 0 or lo < post_low):
            post_low = float(lo)
    if first <= 0 and low <= 0 and high <= 0:
        return None
    return first, low, high, post_low, after_low


def _index_spot_by_minute(candles: list[Any], start: datetime, end: datetime) -> dict[datetime, float]:
    out: dict[datetime, float] = {}
    for ts, o, _h, _lo, c, _v in _minute_rows(candles, start, end):
        out[ts.replace(second=0, microsecond=0)] = float(c or o)
    return out


def chain_contracts(snapshots: Mapping[str, Any], settings: Any = None) -> list[dict[str, Any]]:
    """Option legs on the current chains nearest the money first, capped per symbol."""
    settings = settings or get_settings()
    cap = max(0, int(getattr(settings, "session_gap_candle_backfill_max_contracts_per_symbol", 40) or 0))
    out: list[dict[str, Any]] = []
    for symbol, snap in (snapshots or {}).items():
        sym = str(symbol or getattr(snap, "symbol", "") or "").upper()
        spot = float(getattr(snap, "spot", 0) or 0)
        heat = list(getattr(snap, "heatmap", None) or [])
        if not sym or spot <= 0 or not heat:
            continue
        legs: list[dict[str, Any]] = []
        for row in heat:
            get = row.get if isinstance(row, dict) else (lambda k, _r=row: getattr(_r, k, None))
            strike = float(get("strike") or 0)
            for side, field in (("CALL", "callInstrumentKey"), ("PUT", "putInstrumentKey")):
                key = str(get(field) or "")
                if strike > 0 and key:
                    legs.append({"symbol": sym, "side": side, "strike": strike, "instrumentKey": key})
        legs.sort(key=lambda leg: (abs(leg["strike"] - spot), leg["side"]))
        out.extend(legs[:cap] if cap else legs)
    return out


def _expiry_today(snap: Any, current: datetime) -> bool:
    expiry = str(getattr(snap, "optionExpiry", "") or "")[:10]
    return bool(expiry) and expiry == current.strftime("%Y-%m-%d")


async def backfill_session_gap(
    client: Any,
    snapshots: Mapping[str, Any],
    *,
    now: Optional[datetime] = None,
    tape_start: Optional[datetime] = None,
    settings: Any = None,
) -> dict[str, Any]:
    """Fetch 1m candles for the chain and merge the missed morning into detector state."""
    from app.engines.explosion_detector import _open_key, apply_session_gap_backfill
    from app.models.schemas import Side
    from app.services.upstox import INDEX_KEYS

    settings = settings or get_settings()
    current = _ist_now(now)
    date = current.strftime("%Y-%m-%d")
    if tape_start is None:
        tape_start = first_tape_ts(date)
    window = session_gap_window(current, tape_start=tape_start, settings=settings)
    summary: dict[str, Any] = {"enabled": True, "date": date, "gap": None}
    if window is None:
        summary["skipped"] = "no_gap"
        return summary
    start, end = window
    summary["gap"] = [start.strftime("%H:%M"), end.strftime("%H:%M")]
    # Every Upstox REST call shares one throttle, and a 429 pauses all of them (orders
    # included). One candle request at a time with a pause leaves the live loop most of
    # the throughput; the first rate-limit sign stops the pass (retried a minute later).
    pause = max(0.0, float(getattr(settings, "session_gap_candle_backfill_pause_seconds", 0.25) or 0.0))
    sem = asyncio.Semaphore(1)
    halted = {"rateLimited": False}

    async def _candles(key: str) -> Optional[list[Any]]:
        async with sem:
            if halted["rateLimited"]:
                return None
            try:
                return await client.get_intraday_candles_v3(key, unit="minutes", interval=1)
            except Exception as exc:  # one leg failing must not drop the rest
                text = str(exc).lower()
                if "rate limit" in text or "cooling down" in text or "429" in text:
                    halted["rateLimited"] = True
                logger.debug("gap backfill candles failed for %s: %s", key, exc)
                return None
            finally:
                if pause:
                    await asyncio.sleep(pause)

    spots: dict[str, dict[datetime, float]] = {}
    expiry: dict[str, bool] = {}
    for symbol, snap in (snapshots or {}).items():
        sym = str(symbol or "").upper()
        expiry[sym] = _expiry_today(snap, current)
        key = INDEX_KEYS.get(sym)
        if key:
            idx = await _candles(key)
            if idx:
                spots[sym] = _index_spot_by_minute(idx, start, end)

    all_minutes = bool(getattr(settings, "explosion_track_unscanned_day_extremes_enabled", True))
    legs = [leg for leg in chain_contracts(snapshots, settings) if spots.get(leg["symbol"])]
    results = await asyncio.gather(*(_candles(leg["instrumentKey"]) for leg in legs))
    entries: dict[str, tuple[float, float, float, float]] = {}
    failed = 0
    for leg, candles in zip(legs, results):
        if candles is None:
            failed += 1
            continue
        sym, side, strike = leg["symbol"], leg["side"], leg["strike"]
        spot_map = spots.get(sym) or {}

        def _scanned(ts: datetime, price: float, vol: float, _s=sym, _sd=side, _k=strike, _m=spot_map) -> bool:
            spot = _m.get(ts.replace(second=0, microsecond=0))
            return spot is not None and strike_in_entry_scan(
                _s, _sd, _k, spot, expiry_day=expiry.get(_s, False),
                premium=price, volume=vol, when=ts, settings=settings,
            )

        ext = extremes_from_candles(
            candles, start=start, end=end,
            scanned_at=None if all_minutes else _scanned, settings=settings,
        )
        if ext is not None:
            entries[_open_key(sym, strike, Side(side))] = ext
    changed = apply_session_gap_backfill(entries, now=current)
    summary.update(
        {
            "symbols": sorted(spots),
            "contracts": len(legs),
            "withScannedMinutes": len(entries),
            "changed": changed,
            "failed": failed,
            "rateLimited": halted["rateLimited"],
        }
    )
    return summary


def schedule_session_gap_backfill(client: Any, snapshots: Mapping[str, Any]) -> None:
    """Once a day per process, in the background: fill a late start's missed morning."""
    global _task
    settings = get_settings()
    if client is None or not bool(getattr(settings, "session_gap_candle_backfill_enabled", True)):
        return
    current = _ist_now()
    if current.hour * 60 + current.minute < _CASH_OPEN_MINUTES + 1:
        return
    date = current.strftime("%Y-%m-%d")
    if _state.get("date") != date:
        _state.update({"date": date, "done": False, "tries": 0, "lastTry": None})
    if _state["done"] or _state["tries"] >= 3:
        return
    if _task is not None and not _task.done():
        return
    last = _state.get("lastTry")
    if last is not None and (current - last).total_seconds() < 60.0:
        return
    if not any(getattr(s, "heatmap", None) for s in (snapshots or {}).values()):
        return
    _state["tries"] += 1
    _state["lastTry"] = current
    snaps = dict(snapshots)

    async def _run() -> None:
        try:
            summary = await asyncio.wait_for(
                backfill_session_gap(client, snaps, settings=settings),
                timeout=float(getattr(settings, "session_gap_candle_backfill_timeout_seconds", 120.0) or 120.0),
            )
        except Exception as exc:  # never disturb the live loop
            logger.warning("session gap backfill failed: %s", exc)
            return
        if summary.get("skipped") == "no_gap" or (
            summary.get("contracts") and not summary.get("failed")
        ):
            _state["done"] = True
        summary["tries"] = _state["tries"]
        if summary.get("gap"):
            logger.info("Session gap backfill from candles: %s", summary)
        try:
            from app.process_info import record_startup_restore

            record_startup_restore("sessionGapBackfill", summary)
        except Exception:
            pass

    try:
        _task = asyncio.create_task(_run())
    except RuntimeError as exc:
        logger.debug("session gap backfill not scheduled: %s", exc)
