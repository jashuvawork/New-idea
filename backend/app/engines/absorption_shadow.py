"""Absorption reversal shadow — LOG ONLY, never gates, never orders.

Idea (order-flow "HVN + heavy absorption" fade, adapted to a buy-only options book):
an option premium falls into a price zone where a lot of volume already traded today
(a high-volume node, HVN), sellers then hit the bid hard in one minute, yet the
premium refuses to break lower — the selling is being absorbed. That is a candidate
base to BUY that option. Because both books only buy premium, the same rule covers
CE (index dropped into support, the CALL is at its low) and PE (index pushed into
resistance, the PUT is at its low) without any side-specific code.

Input: one-minute footprint bars from ``footprint_recorder`` (tick-rule buy / sell
volume and volume at each price). Each finished bar first settles open shadow trades
for that contract, then is tested as a signal against the session profile built from
EARLIER bars only (no look-ahead), then joins the profile.

Each signal is followed on later bars of the same contract: stop just under the
absorption low, target at the next HVN above (or ``target_r`` × risk when none),
time limit. Rows go to ``telemetry/{date}.shadow_absorption.jsonl``.
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Iterable, Mapping, Optional

from app.config import get_settings


@dataclass
class AbsorptionParams:
    min_history_bars: int = 15
    volume_lookback_bars: int = 20
    volume_mult: float = 2.0
    min_sell_share: float = 0.60
    close_off_low_frac: float = 0.50
    drop_lookback_bars: int = 15
    min_drop_into_pct: float = 8.0
    zone_width_pct: float = 2.0
    hvn_top_share: float = 0.20
    stop_buffer_pct: float = 2.0
    target_r: float = 1.6
    max_hold_minutes: float = 30.0
    cooldown_minutes: float = 10.0
    window_start: str = "10:00"
    window_end: str = "15:05"


def params_from_settings(settings: Any = None) -> AbsorptionParams:
    settings = settings or get_settings()
    p = AbsorptionParams()
    for name in p.__dataclass_fields__:
        v = getattr(settings, f"absorption_shadow_{name}", None)
        if v is None or isinstance(v, bool):
            continue
        try:
            setattr(p, name, type(getattr(p, name))(v))
        except (TypeError, ValueError):
            pass
    return p


@dataclass
class _Trade:
    signal_at: datetime
    entry: float
    stop: float
    target: float
    peak: float
    trough: float


@dataclass
class _Contract:
    levels: dict[float, float] = field(default_factory=dict)  # price -> traded volume
    bars: deque = field(default_factory=lambda: deque(maxlen=60))  # (h, l, c, vol)
    open_trades: list[_Trade] = field(default_factory=list)
    last_signal: Optional[datetime] = None


class AbsorptionDetector:
    """Stateful detector; one instance per session (offline replays make their own)."""

    def __init__(self, params: Optional[AbsorptionParams] = None) -> None:
        self.p = params or AbsorptionParams()
        self.day: Optional[str] = None
        self.contracts: dict[str, _Contract] = {}

    # -- profile helpers -------------------------------------------------------
    def _zone_volume(self, st: _Contract, center: float, width: float) -> float:
        half = width / 2.0
        return sum(v for px, v in st.levels.items() if center - half <= px < center + half)

    def _zones(self, st: _Contract, width: float) -> list[tuple[float, float]]:
        if not st.levels or width <= 0:
            return []
        lo, hi = min(st.levels), max(st.levels)
        out: list[tuple[float, float]] = []
        c = lo
        while c <= hi + 1e-9:
            v = self._zone_volume(st, c, width)
            if v > 0:
                out.append((c, v))
            c += width
        return out

    # -- main entry ------------------------------------------------------------
    def observe_bars(self, rows: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
        events: list[dict[str, Any]] = []
        parsed = []
        for r in rows or ():
            try:
                ts = datetime.fromisoformat(str(r.get("ts")))
            except (TypeError, ValueError):
                continue
            if str(r.get("key") or "").count(":") != 2:
                continue
            parsed.append((ts, r))
        parsed.sort(key=lambda x: x[0])
        for ts, r in parsed:
            day = ts.strftime("%Y-%m-%d")
            if self.day != day:
                self.day = day
                self.contracts.clear()
            events.extend(self._step(ts, r))
        return events

    def _step(self, ts: datetime, r: Mapping[str, Any]) -> list[dict[str, Any]]:
        p = self.p
        key = str(r["key"])
        st = self.contracts.setdefault(key, _Contract())
        try:
            h, l, c = float(r.get("h") or 0), float(r.get("l") or 0), float(r.get("c") or 0)
        except (TypeError, ValueError):
            return []
        if h <= 0 or l <= 0 or c <= 0:
            return []
        buy = float(r.get("buy") or 0)
        sell = float(r.get("sell") or 0)
        vol = buy + sell + float(r.get("neutral") or 0)
        events = self._settle(ts, key, st, h, l, c)

        sig = self._signal(ts, key, st, h, l, c, buy, sell, vol, r)
        if sig is not None:
            events.append(sig)

        for lv in r.get("levels") or []:
            try:
                px, b, s = float(lv[0]), float(lv[1]), float(lv[2])
            except (TypeError, ValueError, IndexError):
                continue
            st.levels[px] = st.levels.get(px, 0.0) + b + s
        st.bars.append((h, l, c, vol))
        return events

    def _settle(self, ts, key, st, h, l, c) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        keep: list[_Trade] = []
        for t in st.open_trades:
            if ts <= t.signal_at:
                keep.append(t)
                continue
            t.peak = max(t.peak, h)
            t.trough = min(t.trough, l)
            reason, px = None, None
            if l <= t.stop:  # stop first when both print in one bar (conservative)
                reason, px = "stop", t.stop
            elif h >= t.target:
                reason, px = "target", t.target
            elif (ts - t.signal_at).total_seconds() >= self.p.max_hold_minutes * 60.0:
                reason, px = "time_limit", c
            if reason is None:
                keep.append(t)
                continue
            risk = t.entry - t.stop
            out.append({
                "event": "ABSORPTION_EXIT",
                **_ident(key),
                "signalAt": t.signal_at.isoformat(),
                "exitAt": ts.isoformat(),
                "reason": reason,
                "entry": round(t.entry, 2),
                "exit": round(px, 2),
                "returnPct": round((px - t.entry) / t.entry * 100.0, 2),
                "rMultiple": round((px - t.entry) / risk, 2) if risk > 0 else None,
                "mfePct": round((t.peak - t.entry) / t.entry * 100.0, 2),
                "maePct": round((t.trough - t.entry) / t.entry * 100.0, 2),
                "minutesHeld": round((ts - t.signal_at).total_seconds() / 60.0, 1),
            })
        st.open_trades = keep
        return out

    def _signal(self, ts, key, st, h, l, c, buy, sell, vol, r) -> Optional[dict[str, Any]]:
        p = self.p
        if len(st.bars) < p.min_history_bars or vol <= 0:
            return None
        if st.last_signal is not None and (ts - st.last_signal).total_seconds() < p.cooldown_minutes * 60.0:
            return None
        recent = list(st.bars)[-p.volume_lookback_bars:]
        avg = sum(b[3] for b in recent) / len(recent)
        if avg <= 0 or vol < p.volume_mult * avg:
            return None
        aggressive = buy + sell
        sell_share = sell / aggressive if aggressive > 0 else 0.0
        if sell_share < p.min_sell_share:
            return None
        rng = h - l
        off_low = (c - l) / rng if rng > 0 else 1.0
        if off_low < p.close_off_low_frac:
            return None
        prior_high = max(b[0] for b in list(st.bars)[-p.drop_lookback_bars:])
        drop_pct = (prior_high - l) / prior_high * 100.0 if prior_high > 0 else 0.0
        if drop_pct < p.min_drop_into_pct:
            return None
        width = max(0.5, l * p.zone_width_pct / 100.0)
        zones = self._zones(st, width)
        if len(zones) < 3:
            return None
        here = self._zone_volume(st, l, width)
        vols = sorted(v for _, v in zones)
        cutoff = vols[min(len(vols) - 1, int(len(vols) * (1.0 - p.hvn_top_share)))]
        if here <= 0 or here < cutoff:
            return None
        pctile = sum(1 for v in vols if v <= here) / len(vols)

        entry = c
        stop = l * (1.0 - p.stop_buffer_pct / 100.0)
        risk = entry - stop
        if risk <= 0:
            return None
        above = [z for z, v in zones if z - width / 2.0 > entry + risk and v >= cutoff]
        if above:
            target, target_kind = min(above), "next_hvn"
        else:
            target, target_kind = entry + p.target_r * risk, "r_multiple"
        st.last_signal = ts
        st.open_trades.append(_Trade(ts, entry, stop, target, entry, entry))
        hhmm = ts.strftime("%H:%M")
        return {
            "event": "ABSORPTION_SIGNAL",
            "shadowOnly": True,
            **_ident(key),
            "barAt": ts.isoformat(),
            "inWindow": p.window_start <= hhmm <= p.window_end,
            "entry": round(entry, 2),
            "stop": round(stop, 2),
            "target": round(target, 2),
            "targetKind": target_kind,
            "rewardRisk": round((target - entry) / risk, 2),
            "barLow": round(l, 2),
            "barHigh": round(h, 2),
            "volume": round(vol, 0),
            "avgVolume": round(avg, 1),
            "volumeMult": round(vol / avg, 2),
            "sellShare": round(sell_share, 3),
            "closeOffLowFrac": round(off_low, 3),
            "dropIntoPct": round(drop_pct, 2),
            "hvnZone": round(l, 2),
            "hvnZoneWidth": round(width, 2),
            "hvnZoneVolume": round(here, 0),
            "hvnPercentile": round(pctile, 3),
            "delta": r.get("delta"),
            "cumDelta": r.get("cumDelta"),
        }


def _ident(key: str) -> dict[str, Any]:
    sym, side, strike = (key.split(":") + ["", "", ""])[:3]
    try:
        k = float(strike)
    except ValueError:
        k = 0.0
    return {"key": key, "symbol": sym.upper(), "side": side.upper(), "strike": k}


_live = AbsorptionDetector()


def observe_footprint_bars(rows: list[dict[str, Any]], *, settings: Any = None) -> list[dict[str, Any]]:
    """Live hook: feed finished footprint bars; return shadow rows to log."""
    settings = settings or get_settings()
    if not bool(getattr(settings, "absorption_shadow_enabled", True)):
        return []
    _live.p = params_from_settings(settings)
    return _live.observe_bars(rows)


def reset_for_tests() -> None:
    global _live
    _live = AbsorptionDetector()
