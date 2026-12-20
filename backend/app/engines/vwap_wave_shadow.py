"""VWAP wave read for option premiums — LOG ONLY, never gates or orders.

Builds an intraday volume-weighted average premium (VWAP) per contract from the
premium tape, plus a volume-free index stand-in (spot vs its time-average since
open, signed by side). The Dec 20 study showed winners rode above their VWAP
(share of the last 30 min above VWAP: winners 0.85, losers 0.49) but no
threshold survived leave-one-day-out, so this only records the read on funnel
rows, taken trades and a periodic shadow file for future study.

Tape ``volume`` is the cumulative day volume, refreshed every ~1–2 min and
``None`` on websocket ticks. The first reading of the day can still be the prior
session's total, so it only seeds the baseline. A drop (reset) counts the new
reading as the delta. Each delta is priced at the average premium seen since the
previous volume update.
"""
from __future__ import annotations

import math
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Iterable, Mapping, Optional

from app.config import get_settings

_SIDES = ("CALL", "PUT")
_HIST_SECONDS = 3600.0


def _cfg(settings: Any, name: str, default: float) -> float:
    try:
        v = getattr(settings, name, default)
        return float(default if v is None else v)
    except (TypeError, ValueError):
        return float(default)


def _f(v: Any) -> float:
    try:
        x = float(v)
    except (TypeError, ValueError):
        return 0.0
    return x if math.isfinite(x) else 0.0


@dataclass
class _Vwap:
    last_vol: Optional[float] = None
    px_sum: float = 0.0
    px_n: int = 0
    pv: float = 0.0
    pv2: float = 0.0
    vol: float = 0.0
    # (ts, premium, vwap-at-that-time)
    hist: deque = field(default_factory=deque)

    def vwap(self) -> float:
        return self.pv / self.vol if self.vol > 0 else 0.0

    def sd(self) -> float:
        if self.vol <= 0:
            return 0.0
        m = self.vwap()
        return math.sqrt(max(self.pv2 / self.vol - m * m, 0.0))


@dataclass
class _Index:
    spot_sum: float = 0.0
    n: int = 0
    last_spot: float = 0.0

    def mean(self) -> float:
        return self.spot_sum / self.n if self.n else 0.0


_state: dict[str, _Vwap] = {}
_index: dict[str, _Index] = {}
_meta: dict[str, Any] = {"day": None}
_last_log: dict[str, datetime] = {}  # per index, so one index never blocks another


def reset_state() -> None:
    _state.clear()
    _index.clear()
    _last_log.clear()
    _meta.update(day=None)


def _key(symbol: str, side: str, strike: float) -> str:
    return f"{str(symbol).upper()}:{str(side).upper()}:{float(strike):g}"


def _roll_day(now: datetime) -> None:
    day = now.strftime("%Y-%m-%d")
    if _meta["day"] != day:
        reset_state()
        _meta["day"] = day


def _update(st: _Vwap, now: datetime, premium: float, volume: Any) -> None:
    st.px_sum += premium
    st.px_n += 1
    v = None if volume is None else _f(volume)
    if v is not None and v >= 0:
        if st.last_vol is None:
            st.px_sum, st.px_n = 0.0, 0  # first reading may be yesterday's total: seed only
        else:
            delta = v - st.last_vol if v >= st.last_vol else v
            if delta > 0 and st.px_n > 0:
                px = st.px_sum / st.px_n
                st.pv += px * delta
                st.pv2 += px * px * delta
                st.vol += delta
            if delta > 0 or v < st.last_vol:
                st.px_sum, st.px_n = 0.0, 0
        st.last_vol = v
    st.hist.append((now, premium, st.vwap()))
    while st.hist and (now - st.hist[0][0]).total_seconds() > _HIST_SECONDS:
        st.hist.popleft()


def observe_contracts(now: datetime, contracts: Iterable[Mapping[str, Any]]) -> None:
    """Advance VWAP state with one tape sample (all contracts on the tape)."""
    _roll_day(now)
    seen_spot: dict[str, float] = {}
    for c in contracts or ():
        side = str(c.get("side") or "").upper()
        premium = _f(c.get("premium"))
        strike = _f(c.get("strike"))
        sym = str(c.get("symbol") or "").upper()
        if side not in _SIDES or premium <= 0 or strike <= 0 or not sym:
            continue
        st = _state.setdefault(_key(sym, side, strike), _Vwap())
        _update(st, now, premium, c.get("volume"))
        spot = _f(c.get("spot"))
        if spot > 0:
            seen_spot[sym] = spot
    for sym, spot in seen_spot.items():
        ix = _index.setdefault(sym, _Index())
        ix.spot_sum += spot
        ix.n += 1
        ix.last_spot = spot


def vwap_read(
    symbol: str,
    side: Any,
    strike: Any,
    premium: Any = None,
    now: Optional[datetime] = None,
    *,
    settings: Any = None,
) -> dict[str, Any]:
    """VWAP read for one contract. Empty dict when nothing is known yet."""
    settings = settings or get_settings()
    if not bool(getattr(settings, "vwap_wave_shadow_enabled", True)):
        return {}
    side_s = str(getattr(side, "value", side) or "").upper()
    sym = str(symbol or "").upper()
    out: dict[str, Any] = {}
    st = _state.get(_key(sym, side_s, _f(strike)))
    if st is not None and st.vol > 0:
        vwap = st.vwap()
        sd = st.sd()
        last_px = st.hist[-1][1] if st.hist else 0.0
        px = _f(premium) or last_px
        t = now or (st.hist[-1][0] if st.hist else None)
        out.update(
            vwap=round(vwap, 2),
            sd=round(sd, 2),
            premium=round(px, 2),
            distPct=round((px - vwap) / vwap * 100.0, 2) if vwap > 0 else None,
            z=round((px - vwap) / sd, 2) if sd > 0 else None,
            volume=round(st.vol, 0),
        )
        if t is not None:
            share_s = _cfg(settings, "vwap_wave_share_window_minutes", 30.0) * 60.0
            cross_s = _cfg(settings, "vwap_wave_cross_window_minutes", 60.0) * 60.0
            recent = [(p, w) for ts, p, w in st.hist if w > 0 and 0 <= (t - ts).total_seconds() <= share_s]
            if recent:
                out["shareAboveVwap"] = round(sum(1 for p, w in recent if p > w) / len(recent), 2)
                out["shareSamples"] = len(recent)
            signs = [p > w for ts, p, w in st.hist if w > 0 and 0 <= (t - ts).total_seconds() <= cross_s]
            out["vwapCrosses"] = sum(1 for a, b in zip(signs, signs[1:]) if a != b)
    ix = _index.get(sym)
    if ix is not None and ix.n > 0 and ix.mean() > 0 and ix.last_spot > 0:
        sign = 1.0 if side_s == "CALL" else -1.0 if side_s == "PUT" else 0.0
        if sign:
            out["indexVsAvgPct"] = round(sign * (ix.last_spot - ix.mean()) / ix.mean() * 100.0, 3)
    return out


def _near_atm(contracts: list[Mapping[str, Any]], each_side: int) -> list[Mapping[str, Any]]:
    by_sym: dict[str, list[Mapping[str, Any]]] = {}
    for c in contracts:
        if str(c.get("side") or "").upper() in _SIDES and _f(c.get("premium")) > 0:
            by_sym.setdefault(str(c.get("symbol") or "").upper(), []).append(c)
    out: list[Mapping[str, Any]] = []
    for rows in by_sym.values():
        strikes = sorted({_f(r.get("strike")) for r in rows if _f(r.get("strike")) > 0})
        step = min((b - a for a, b in zip(strikes, strikes[1:]) if b > a), default=0.0)
        atm = _f(rows[0].get("atmStrike"))
        if step <= 0 or atm <= 0:
            continue
        lo, hi = atm - each_side * step, atm + each_side * step
        out.extend(r for r in rows if lo - 1e-6 <= _f(r.get("strike")) <= hi + 1e-6)
    return out


def observe_tape_batch(
    current: datetime,
    contracts: list[dict[str, Any]],
    *,
    settings: Any = None,
) -> list[dict[str, Any]]:
    """Update VWAP state; every N minutes return near-the-money VWAP rows to log."""
    settings = settings or get_settings()
    if not bool(getattr(settings, "vwap_wave_shadow_enabled", True)):
        return []
    observe_contracts(current, contracts)
    every = _cfg(settings, "vwap_wave_log_minutes", 5.0) * 60.0
    if every <= 0:
        return []
    each_side = int(_cfg(settings, "vwap_wave_strikes_each_side", 2))
    rows: list[dict[str, Any]] = []
    logged: set[str] = set()
    for c in _near_atm(list(contracts or ()), each_side):
        sym = str(c.get("symbol") or "").upper()
        last = _last_log.get(sym)
        if last is not None and (current - last).total_seconds() < every:
            continue
        read = vwap_read(sym, c.get("side"), c.get("strike"), c.get("premium"), current, settings=settings)
        if "vwap" not in read:
            continue
        rows.append(
            {
                "event": "VWAP_WAVE",
                "symbol": sym,
                "side": str(c.get("side") or "").upper(),
                "strike": _f(c.get("strike")),
                **read,
            }
        )
        logged.add(sym)
    for sym in logged:
        _last_log[sym] = current
    return rows
