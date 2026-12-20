"""One-minute bars per option contract, built causally from three sources.

* premium tape  — price samples every few seconds; ``volume`` is the CUMULATIVE day
  volume refreshed every ~1–2 min (None on websocket ticks). The first reading of the
  day may still be the previous session's total, so it only seeds the baseline. A
  volume increase is spread over the prices seen since the previous increase and
  credited to the bar in which it became known (never to an earlier bar).
* footprint     — one-minute bars with tick-rule buy / sell volume at each price. When a
  contract has footprint bars they replace the tape's volume for that minute; buy /
  sell stay labelled as tick-rule ESTIMATES (Upstox does not publish the aggressor).
* depth         — sampled top-5 book every ~20 s, attached to the bar of its minute.

Identity is the broker instrument key when known (else the contract label), so two
expiries of the same strike never share a bar or a profile. Duplicate and out-of-order
samples are dropped and counted.
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Iterable, Mapping, Optional

LEVEL_PRICE_VOLUME = "L2_PRICE_VOLUME"        # tape price + aggregate volume
LEVEL_PRICE_VOLUME_DEPTH = "L2_PRICE_VOLUME_DEPTH"
LEVEL_FOOTPRINT = "L3_TICK_RULE_FOOTPRINT"
LEVEL_FOOTPRINT_DEPTH = "L3_TICK_RULE_FOOTPRINT_DEPTH"
LEVEL_PRICE_ONLY = "L1_PRICE_ONLY"


def contract_id(c: Mapping[str, Any]) -> str:
    return str(c.get("instrumentKey") or c.get("key") or "").replace(":", "|") if c.get("instrumentKey") else str(c.get("key") or "")


@dataclass
class Bar:
    minute: datetime
    o: float
    h: float
    l: float
    c: float
    samples: int = 0
    volume: float = 0.0
    volume_known: bool = False
    buy: Optional[float] = None               # tick-rule estimate (footprint only)
    sell: Optional[float] = None
    levels: dict[float, list[float]] = field(default_factory=dict)  # price -> [buy, sell, unknown]
    oi_first: float = 0.0
    oi_last: float = 0.0
    spot_first: float = 0.0
    spot_last: float = 0.0
    depth: list[dict[str, Any]] = field(default_factory=list)
    footprint: bool = False

    @property
    def delta(self) -> Optional[float]:
        if self.buy is None or self.sell is None:
            return None
        return self.buy - self.sell

    @property
    def rng(self) -> float:
        return max(0.0, self.h - self.l)

    def evidence_level(self) -> str:
        if self.footprint:
            return LEVEL_FOOTPRINT_DEPTH if self.depth else LEVEL_FOOTPRINT
        if self.volume_known:
            return LEVEL_PRICE_VOLUME_DEPTH if self.depth else LEVEL_PRICE_VOLUME
        return LEVEL_PRICE_ONLY

    def to_row(self) -> dict[str, Any]:
        return {
            "t": self.minute.isoformat(), "o": self.o, "h": self.h, "l": self.l, "c": self.c,
            "v": round(self.volume, 1), "buy": self.buy, "sell": self.sell,
            "delta": self.delta, "spot": self.spot_last, "level": self.evidence_level(),
        }


@dataclass
class ContractMeta:
    cid: str
    key: str
    symbol: str
    side: str
    strike: float
    instrument_key: str = ""


@dataclass
class _ContractBuild:
    meta: ContractMeta
    bar: Optional[Bar] = None
    pending: dict[datetime, Bar] = field(default_factory=dict)  # closed by tape, waiting for footprint
    last_ts: Optional[datetime] = None
    last_px: float = 0.0
    last_vol: Optional[float] = None
    px_since_vol: list[float] = field(default_factory=list)
    footprint_active: bool = False
    finished: set = field(default_factory=set)
    last_spread_pct: Optional[float] = None
    recent: deque = field(default_factory=lambda: deque(maxlen=400))  # (ts, premium) quotes


def _minute(ts: datetime) -> datetime:
    return ts.replace(second=0, microsecond=0)


def _bucket(px: float, step: float = 0.05) -> float:
    return round(round(px / step) * step, 2)


class BarBuilder:
    """Feeds per-contract bars. ``finalized`` returns bars in time order once complete."""

    def __init__(self, footprint_wait_seconds: float = 120.0) -> None:
        self.footprint_wait = timedelta(seconds=footprint_wait_seconds)
        self.contracts: dict[str, _ContractBuild] = {}
        self.key_to_cid: dict[str, str] = {}
        self.dropped_duplicates = 0
        self.dropped_out_of_order = 0
        self._ready: list[tuple[str, Bar]] = []

    # -- tape ------------------------------------------------------------------------------
    def on_tape(self, ts: datetime, contracts: Iterable[Mapping[str, Any]]) -> None:
        for c in contracts or ():
            side = str(c.get("side") or "").upper()
            try:
                px = float(c.get("premium") or 0)
                strike = float(c.get("strike") or 0)
            except (TypeError, ValueError):
                continue
            if side not in ("CALL", "PUT") or px <= 0 or strike <= 0:
                continue
            cid = contract_id(c)
            if not cid:
                continue
            st = self.contracts.get(cid)
            if st is None:
                st = _ContractBuild(ContractMeta(
                    cid=cid, key=str(c.get("key") or ""), symbol=str(c.get("symbol") or "").upper(),
                    side=side, strike=strike, instrument_key=str(c.get("instrumentKey") or ""),
                ))
                self.contracts[cid] = st
            if st.meta.key:
                self.key_to_cid[st.meta.key] = cid
            if st.last_ts is not None:
                if ts == st.last_ts and px == st.last_px:
                    self.dropped_duplicates += 1
                    continue
                if ts < st.last_ts:
                    self.dropped_out_of_order += 1
                    continue
            self._tape_point(st, ts, px, c)
        self._release_waiting(ts)

    def _tape_point(self, st: _ContractBuild, ts: datetime, px: float, c: Mapping[str, Any]) -> None:
        m = _minute(ts)
        if st.bar is not None and st.bar.minute != m:
            self._close(st, st.bar)
            st.bar = None
        if st.bar is None:
            if m in st.finished:
                return
            st.bar = Bar(minute=m, o=px, h=px, l=px, c=px)
        bar = st.bar
        bar.h, bar.l, bar.c = max(bar.h, px), min(bar.l, px), px
        bar.samples += 1
        spot = float(c.get("spot") or 0)
        if spot > 0:
            bar.spot_first = bar.spot_first or spot
            bar.spot_last = spot
        oi = float(c.get("oi") or 0)
        if oi > 0:
            bar.oi_first = bar.oi_first or oi
            bar.oi_last = oi
        st.last_ts, st.last_px = ts, px
        st.recent.append((ts, px))
        st.px_since_vol.append(px)
        raw = c.get("volume")
        if raw is None or st.footprint_active:
            return
        try:
            v = float(raw)
        except (TypeError, ValueError):
            return
        if st.last_vol is None:
            st.last_vol = v               # seed only: may be the previous session's total
            st.px_since_vol = [px]
            return
        delta = v - st.last_vol if v >= st.last_vol else v
        st.last_vol = v
        if delta <= 0:
            return
        prices = st.px_since_vol or [px]
        share = delta / len(prices)
        for p in prices:
            lv = bar.levels.setdefault(_bucket(p), [0.0, 0.0, 0.0])
            lv[2] += share
        bar.volume += delta
        bar.volume_known = True
        st.px_since_vol = [px]

    # -- footprint ---------------------------------------------------------------------------
    def on_footprint(self, row: Mapping[str, Any]) -> None:
        try:
            m = _minute(datetime.fromisoformat(str(row.get("ts"))))
        except (TypeError, ValueError):
            return
        key = str(row.get("key") or "")
        ik = str(row.get("instrumentKey") or "").replace(":", "|")
        cid = ik if ik in self.contracts else self.key_to_cid.get(key, "")
        st = self.contracts.get(cid)
        if st is None or m in st.finished:
            return
        st.footprint_active = True
        bar = st.pending.get(m) or (st.bar if st.bar is not None and st.bar.minute == m else None)
        if bar is None:
            bar = Bar(minute=m, o=float(row["o"]), h=float(row["h"]), l=float(row["l"]), c=float(row["c"]))
        bar.o, bar.h, bar.l, bar.c = float(row["o"]), float(row["h"]), float(row["l"]), float(row["c"])
        bar.buy = float(row.get("buy") or 0)
        bar.sell = float(row.get("sell") or 0)
        bar.volume = bar.buy + bar.sell + float(row.get("neutral") or 0)
        bar.volume_known = True
        bar.footprint = True
        bar.levels = {}
        for lv in row.get("levels") or []:
            try:
                bar.levels[float(lv[0])] = [float(lv[1]), float(lv[2]), 0.0]
            except (TypeError, ValueError, IndexError):
                continue
        if m in st.pending:
            del st.pending[m]
            self._finish(st, bar)
        elif st.bar is not None and st.bar.minute == m:
            pass  # completes when the tape moves into the next minute
        else:
            self._finish(st, bar)

    # -- depth -------------------------------------------------------------------------------
    def on_depth(self, ts: datetime, row: Mapping[str, Any]) -> None:
        for d in row.get("contracts") or []:
            cid = self.key_to_cid.get(str(d.get("key") or ""))
            st = self.contracts.get(cid or "")
            if st is None:
                continue
            snap = {
                "ts": ts, "bid": d.get("bid"), "ask": d.get("ask"), "spreadPct": d.get("spreadPct"),
                "bidQty1": d.get("bidQty1"), "askQty1": d.get("askQty1"),
                "bidQty5": d.get("bidQty5"), "askQty5": d.get("askQty5"),
                "bookImbalance": d.get("bookImbalance"), "depthImbalance5": d.get("depthImbalance5"),
                "ltp": d.get("ltp"),
            }
            if d.get("spreadPct") is not None:
                st.last_spread_pct = float(d["spreadPct"])
            if st.bar is not None and st.bar.minute == _minute(ts):
                st.bar.depth.append(snap)

    # -- closing -----------------------------------------------------------------------------
    def _close(self, st: _ContractBuild, bar: Bar) -> None:
        if st.footprint_active and not bar.footprint:
            st.pending[bar.minute] = bar
        else:
            self._finish(st, bar)

    def _finish(self, st: _ContractBuild, bar: Bar) -> None:
        if bar.minute in st.finished:
            return
        st.finished.add(bar.minute)
        if len(st.finished) > 600:
            for old in sorted(st.finished)[:-400]:
                st.finished.discard(old)
        self._ready.append((st.meta.cid, bar))

    def _release_waiting(self, now: datetime) -> None:
        for st in self.contracts.values():
            for m in sorted(st.pending):
                if now - (m + timedelta(minutes=1)) >= self.footprint_wait:
                    bar = st.pending.pop(m)
                    self._finish(st, bar)

    def flush_all(self) -> None:
        """Session end: close every open bar."""
        for st in self.contracts.values():
            if st.bar is not None:
                self._finish(st, st.bar)
                st.bar = None
            for m in sorted(st.pending):
                self._finish(st, st.pending.pop(m))

    def finalized(self) -> list[tuple[str, Bar]]:
        out = sorted(self._ready, key=lambda x: x[1].minute)
        self._ready = []
        return out

    def last_quote(self, cid: str) -> tuple[Optional[datetime], float]:
        st = self.contracts.get(cid)
        if st is None:
            return None, 0.0
        return st.last_ts, st.last_px

    def quote_at_or_after(self, cid: str, t: datetime) -> tuple[Optional[datetime], float]:
        st = self.contracts.get(cid)
        if st is None:
            return None, 0.0
        for ts, px in st.recent:
            if ts >= t:
                return ts, px
        return None, 0.0

    def spread_pct(self, cid: str) -> Optional[float]:
        st = self.contracts.get(cid)
        return st.last_spread_pct if st else None
