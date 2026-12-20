"""Footprint recorder — RESEARCH ONLY, never orders, never trader state.

Builds one-minute footprint bars for the option contracts near the money from the live
WebSocket tick stream we already receive (no extra broker calls):

* open / high / low / close of the traded price
* buy and sell volume by the tick rule (uptick = buyer lifted the offer, downtick = seller
  hit the bid, same price = keeps the last side)
* delta (buy − sell), the instrument's session cumulative delta, trade count
* volume at each price level, split buy / sell (the "footprint" itself)

Finished bars go to ``telemetry/{date}.footprint.jsonl`` and into the daily radar ZIP, so
solid bases (sellers absorbed at the low, buyers stepping in) can be studied against the
moves that followed. Every call here is best-effort: a failure is swallowed so the live
loop is never disturbed.
"""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable, Mapping, Optional

logger = logging.getLogger(__name__)

IST = timezone(timedelta(hours=5, minutes=30))

# instrument key -> contract key ("NIFTY:CALL:25800"); refreshed from every premium-tape sample.
_labels: dict[str, str] = {}
_labels_by_symbol: dict[str, dict[str, str]] = {}


@dataclass
class _Bar:
    minute: datetime
    open: float
    high: float
    low: float
    close: float
    buy: float = 0.0
    sell: float = 0.0
    neutral: float = 0.0
    trades: int = 0
    levels: dict[float, list[float]] = field(default_factory=dict)  # price -> [buy, sell]


@dataclass
class _State:
    day: str = ""
    prev_ltp: float = 0.0
    prev_ltt: int = 0
    prev_qty: float = 0.0
    prev_raw_vol: float = 0.0
    last_sign: int = 0
    cum_delta: float = 0.0
    bar: Optional[_Bar] = None


_states: dict[str, _State] = {}
_pending: list[dict[str, Any]] = []
_MAX_PENDING = 20000


def note_contracts(contracts: Iterable[Mapping[str, Any]], *, strikes_each_side: int = 3) -> None:
    """Watch ATM ± N strikes (CALL and PUT) for each symbol in the latest tape sample."""
    by_symbol: dict[str, list[Mapping[str, Any]]] = {}
    for c in contracts or ():
        sym = str(c.get("symbol") or "").upper()
        if sym and c.get("instrumentKey") and c.get("key"):
            by_symbol.setdefault(sym, []).append(c)
    changed = False
    for sym, rows in by_symbol.items():
        strikes = sorted({float(r.get("strike") or 0) for r in rows if r.get("strike")})
        if len(strikes) < 2:
            continue
        step = min((b - a for a, b in zip(strikes, strikes[1:]) if b > a), default=0.0)
        atm = float(rows[0].get("atmStrike") or 0)
        if step <= 0 or atm <= 0:
            continue
        lo, hi = atm - strikes_each_side * step, atm + strikes_each_side * step
        picked = {
            _norm_key(str(r["instrumentKey"])): str(r["key"])
            for r in rows
            if lo - 1e-6 <= float(r.get("strike") or 0) <= hi + 1e-6
            and str(r.get("side") or "").upper() in ("CALL", "PUT")
        }
        if picked and picked != _labels_by_symbol.get(sym):
            _labels_by_symbol[sym] = picked
            changed = True
    if changed:
        merged: dict[str, str] = {}
        for rows in _labels_by_symbol.values():
            merged.update(rows)
        # Keep labels of contracts with an open bar so a strike that drifts out of the
        # window still closes its last minute cleanly.
        for ik, st in _states.items():
            if st.bar is not None and ik in _labels and ik not in merged:
                merged[ik] = _labels[ik]
        _labels.clear()
        _labels.update(merged)


def watched_contracts() -> dict[str, str]:
    return dict(_labels)


def _norm_key(key: str) -> str:
    return key.replace(":", "|")


def _bucket(price: float, step: float) -> float:
    if step <= 0:
        return round(price, 2)
    return round(round(price / step) * step, 2)


def _minute_of(ltt_ms: int, now: Optional[datetime]) -> datetime:
    if ltt_ms and ltt_ms > 0:
        ts = datetime.fromtimestamp(ltt_ms / 1000.0, tz=IST)
    else:
        ts = (now or datetime.now(IST)).astimezone(IST)
    return ts.replace(second=0, microsecond=0)


def _bar_row(ikey: str, st: _State, bar: _Bar, max_levels: int) -> dict[str, Any]:
    levels = sorted(bar.levels.items(), key=lambda kv: -(kv[1][0] + kv[1][1]))[: max(1, max_levels)]
    poc = levels[0][0] if levels else bar.close
    delta = bar.buy - bar.sell
    return {
        "ts": bar.minute.isoformat(),
        "key": _labels.get(ikey, ""),
        "instrumentKey": ikey,
        "o": bar.open,
        "h": bar.high,
        "l": bar.low,
        "c": bar.close,
        "buy": round(bar.buy, 2),
        "sell": round(bar.sell, 2),
        "neutral": round(bar.neutral, 2),
        "delta": round(delta, 2),
        "cumDelta": round(st.cum_delta, 2),
        "trades": bar.trades,
        "poc": poc,
        # [price, buy, sell] sorted by price, low → high
        "levels": [[p, round(v[0], 2), round(v[1], 2)] for p, v in sorted(levels)],
    }


def _close_bar(ikey: str, st: _State, max_levels: int) -> None:
    bar = st.bar
    st.bar = None
    if bar is None or bar.trades <= 0:
        return
    if len(_pending) >= _MAX_PENDING:
        del _pending[: len(_pending) - _MAX_PENDING + 1]
    _pending.append(_bar_row(ikey, st, bar, max_levels))


def record_footprint_tick(
    instrument_key: str,
    ltp: float,
    volume: float,
    *,
    ltt_ms: int = 0,
    cumulative: bool = False,
    price_step: float = 0.5,
    max_levels: int = 120,
    now: Optional[datetime] = None,
) -> None:
    """Add one WS tick to the instrument's current minute bar (watched contracts only).

    ``cumulative`` = True when ``volume`` is the running traded total (full feed vtt);
    otherwise it is the tick's last-traded quantity (ltpc ltq, the default feed).
    """
    if not instrument_key or ltp is None or ltp <= 0:
        return
    key = _norm_key(instrument_key)
    if key not in _labels:
        return
    price = float(ltp)
    raw = float(volume or 0)
    minute = _minute_of(int(ltt_ms or 0), now)
    day = minute.strftime("%Y-%m-%d")
    st = _states.get(key)
    if st is None or st.day != day:
        if st is not None:
            _close_bar(key, st, max_levels)
        st = _State(day=day, prev_ltp=price, prev_raw_vol=raw)
        _states[key] = st
        if cumulative:
            return  # need a prior total to know this tick's quantity
    if cumulative:
        qty = max(0.0, raw - st.prev_raw_vol)
        st.prev_raw_vol = raw
    else:
        qty = max(0.0, raw)
        # A resubscribe replays the last trade: same trade time, price and quantity.
        if ltt_ms and int(ltt_ms) == st.prev_ltt and price == st.prev_ltp and qty == st.prev_qty:
            return
        st.prev_qty = qty
    st.prev_ltt = int(ltt_ms or 0)

    if st.bar is not None and st.bar.minute != minute:
        if minute < st.bar.minute:
            return  # late tick from an older minute — already written
        _close_bar(key, st, max_levels)
    if st.bar is None:
        st.bar = _Bar(minute=minute, open=price, high=price, low=price, close=price)
    bar = st.bar
    bar.high = max(bar.high, price)
    bar.low = min(bar.low, price)
    bar.close = price

    if st.prev_ltp > 0 and price > st.prev_ltp:
        st.last_sign = 1
    elif st.prev_ltp > 0 and price < st.prev_ltp:
        st.last_sign = -1
    st.prev_ltp = price
    if qty <= 0:
        return
    bar.trades += 1
    level = bar.levels.setdefault(_bucket(price, price_step), [0.0, 0.0])
    if st.last_sign > 0:
        bar.buy += qty
        level[0] += qty
        st.cum_delta += qty
    elif st.last_sign < 0:
        bar.sell += qty
        level[1] += qty
        st.cum_delta -= qty
    else:
        bar.neutral += qty


def take_finished_bars(*, now: Optional[datetime] = None, max_levels: int = 120) -> list[dict[str, Any]]:
    """Close bars whose minute has ended and return every finished row (clears the queue)."""
    current = (now or datetime.now(IST)).astimezone(IST).replace(second=0, microsecond=0)
    for ikey, st in _states.items():
        if st.bar is not None and st.bar.minute < current:
            _close_bar(ikey, st, max_levels)
    rows = list(_pending)
    _pending.clear()
    return rows


def write_rows(rows: list[dict[str, Any]]) -> int:
    """Append finished bars to each day's footprint file. Runs off the event loop."""
    if not rows:
        return 0
    from app.services.radar_learning import _append_jsonl_lines, footprint_path

    by_day: dict[str, list[str]] = {}
    for row in rows:
        by_day.setdefault(str(row.get("ts", ""))[:10], []).append(
            json.dumps(row, default=str, separators=(",", ":"))
        )
    written = 0
    for day, lines in by_day.items():
        try:
            _append_jsonl_lines(footprint_path(day), lines)
            written += len(lines)
        except Exception as exc:  # research only
            logger.debug("footprint write skipped for %s: %s", day, exc)
    return written


def _observe_absorption(rows: list[dict[str, Any]]) -> None:
    """Absorption reversal shadow on finished bars (log only). Never raises."""
    try:
        from app.engines.absorption_shadow import observe_footprint_bars
        from app.services.radar_learning import record_absorption_shadow

        record_absorption_shadow(observe_footprint_bars(rows))
    except Exception as exc:  # research only
        logger.debug("absorption shadow skipped: %s", exc)


async def footprint_flush_loop() -> None:
    """Background task: write finished minute bars every few seconds. Never raises."""
    from app.config import get_settings

    while True:
        settings = get_settings()
        interval = max(5.0, float(getattr(settings, "footprint_flush_seconds", 15) or 15))
        try:
            rows = take_finished_bars(max_levels=int(getattr(settings, "footprint_max_levels", 120) or 120))
            if rows:
                await asyncio.to_thread(write_rows, rows)
                await asyncio.to_thread(_observe_absorption, rows)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # research data must never disturb the live loop
            logger.debug("footprint flush skipped: %s", exc)
        await asyncio.sleep(interval)


def read_footprint_rows(lines: Iterable[str]) -> list[dict]:
    out: list[dict] = []
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            out.append(json.loads(line))
        except ValueError:
            continue
    return out


def reset_for_tests() -> None:
    _labels.clear()
    _labels_by_symbol.clear()
    _states.clear()
    _pending.clear()
