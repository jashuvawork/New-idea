"""Multi-position shadow follower on the premium tape — SHADOW ONLY, never orders.

Same exit model as the early-window shadow (``EarlyWindowParams``):

* fill = first tape premium after the pick + 0.75 % slippage; lots = budget // (fill × lot);
* planned stop = 18 % of premium, clamped to 9–40 points;
* trail arms at +20 %; floor = min(entry + 1/3 of the gain, 75 % of the peak);
* flat at 15:15; exit fill −0.5 % slippage; Rs 80 charges per lot.

Unlike the early-window book it can follow several picks at once (``max_open``), and drops a
repeat of the same ``dedupe_key`` within ``dedupe_minutes``. One row per pick with status
closed / unaffordable / no_tape / dropped_busy, plus any extra fields the lane attaches.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Iterable, Mapping, Optional

from app.engines.early_window_shadow import (
    EarlyWindowParams,
    IST,
    _hm,
    _num,
    _side,
    stop_points,
    trail_floor,
)


def _ist(now: datetime) -> datetime:
    return now.astimezone(IST) if now.tzinfo else now.replace(tzinfo=IST)


class ShadowTapeBook:
    def __init__(
        self,
        event: str,
        lane: str,
        *,
        params: Optional[EarlyWindowParams] = None,
        max_open: int = 4,
        dedupe_minutes: float = 15.0,
    ) -> None:
        self.event = event
        self.lane = lane
        self.p = params or EarlyWindowParams()
        self.max_open = max(1, int(max_open))
        self.dedupe_minutes = float(dedupe_minutes)
        self._day: Optional[str] = None
        self._reset()

    def _reset(self) -> None:
        self._pending: list[dict[str, Any]] = []
        self._open: list[dict[str, Any]] = []
        self._last_seen: dict[str, datetime] = {}

    def _roll(self, now: datetime) -> None:
        day = now.strftime("%Y-%m-%d")
        if day != self._day:
            self._day = day
            self._reset()

    @property
    def open_count(self) -> int:
        return len(self._pending) + len(self._open)

    def holding(self, key: str) -> bool:
        return any(p["key"] == key for p in self._pending + self._open)

    def note_pick(
        self,
        now: datetime,
        pick: Mapping[str, Any],
        *,
        dedupe_key: Optional[str] = None,
    ) -> list[dict[str, Any]]:
        """Queue a pick; it fills on the next tape batch that carries its key."""
        now = _ist(now)
        self._roll(now)
        key = str(pick.get("key") or "")
        side = _side(pick.get("side"))
        if not key or side not in ("CALL", "PUT"):
            return []
        dk = str(dedupe_key or key)
        last = self._last_seen.get(dk)
        if last is not None and (now - last).total_seconds() < self.dedupe_minutes * 60:
            return []
        self._last_seen[dk] = now
        row = {
            **{k: v for k, v in pick.items() if k not in ("key", "side")},
            "key": key,
            "symbol": str(pick.get("symbol") or key.split(":")[0]).upper(),
            "side": side,
            "strike": _num(pick.get("strike")),
            "pickedAt": now.isoformat(),
            "signalPremium": round(_num(pick.get("premium")), 2),
            "lotUnits": int(_num(pick.get("lotUnits"))),
            "budgetInr": round(_num(pick.get("budgetInr")), 2),
        }
        row.pop("premium", None)
        if row["lotUnits"] <= 0 or row["budgetInr"] <= 0:
            return []
        if self.holding(key) or self.open_count >= self.max_open:
            return [self._row(row, status="dropped_busy", lots=0)]
        if row["signalPremium"] > 0 and row["signalPremium"] * row["lotUnits"] > row["budgetInr"]:
            return [self._row(row, status="unaffordable", lots=0)]
        self._pending.append(row)
        return []

    def observe(self, now: datetime, contracts: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
        now = _ist(now)
        self._roll(now)
        if not self._pending and not self._open:
            return []
        prices: dict[str, float] = {}
        for c in contracts or []:
            k = str(c.get("key") or "")
            v = _num(c.get("premium"))
            if k and v > 0:
                prices[k] = v
        out: list[dict[str, Any]] = []
        still: list[dict[str, Any]] = []
        for pend in self._pending:
            px = prices.get(pend["key"])
            if px is None:
                picked = datetime.fromisoformat(pend["pickedAt"])
                if (now - picked).total_seconds() > self.p.max_fill_lag_seconds:
                    out.append(self._row(pend, status="no_tape", lots=0))
                else:
                    still.append(pend)
                continue
            fill = px * (1 + self.p.entry_slip_pct / 100)
            lots = int(pend["budgetInr"] // (fill * pend["lotUnits"]))
            if lots < 1:
                out.append(self._row(pend, status="unaffordable", lots=0))
                continue
            self._open.append({
                **pend,
                "enteredAt": now.isoformat(),
                "entryPremium": round(px, 2),
                "fillPremium": round(fill, 2),
                "lots": lots,
                "stopPoints": round(stop_points(px, self.p), 2),
                "peak": px,
                "_fresh": True,
            })
        self._pending = still
        keep: list[dict[str, Any]] = []
        for pos in self._open:
            if pos.pop("_fresh", False):
                keep.append(pos)
                continue
            px = prices.get(pos["key"])
            if px is None:
                if _hm(now) >= self.p.flat_hm:
                    px = pos.get("last") or pos["entryPremium"]
                else:
                    keep.append(pos)
                    continue
            pos["last"] = px
            pos["peak"] = max(pos["peak"], px)
            e = pos["entryPremium"]
            reason = None
            if pos["peak"] >= e * (1 + self.p.trail_arm_pct / 100):
                if px <= trail_floor(e, pos["peak"]):
                    reason = "trail"
            elif px <= e - pos["stopPoints"]:
                reason = "planned_stop"
            if reason is None and _hm(now) >= self.p.flat_hm:
                reason = "flat_15_15"
            if reason:
                out.append(self._closed_row(pos, now, px, reason))
            else:
                keep.append(pos)
        self._open = keep
        return out

    def _closed_row(self, pos: Mapping[str, Any], now: datetime, px: float, reason: str) -> dict[str, Any]:
        exit_fill = px * (1 - self.p.exit_slip_pct / 100)
        lots = int(pos["lots"])
        units = lots * int(pos["lotUnits"])
        pnl = (exit_fill - pos["fillPremium"]) * units - self.p.charges_per_lot_inr * lots
        row = self._row(pos, status="closed", lots=lots)
        row.update({
            "enteredAt": pos["enteredAt"],
            "entryPremium": pos["entryPremium"],
            "fillPremium": pos["fillPremium"],
            "stopPoints": pos["stopPoints"],
            "exit": {
                "reason": reason,
                "at": now.isoformat(),
                "premium": round(px, 2),
                "peak": round(pos["peak"], 2),
                "peakPct": round((pos["peak"] / pos["entryPremium"] - 1) * 100, 2),
            },
            "pnlPct": round((exit_fill / pos["fillPremium"] - 1) * 100, 2),
            "pnlInr": round(pnl, 2),
        })
        return row

    def _row(self, st: Mapping[str, Any], *, status: str, lots: int) -> dict[str, Any]:
        extra = {
            k: v for k, v in st.items()
            if k not in ("enteredAt", "entryPremium", "fillPremium", "stopPoints", "peak", "last")
        }
        return {
            **extra,
            "event": self.event, "lane": self.lane, "status": status, "lots": lots,
            "enteredAt": None, "entryPremium": None, "fillPremium": None, "stopPoints": None,
            "exit": None, "pnlPct": 0.0, "pnlInr": 0.0,
        }


def summarize_rows(events: Iterable[Mapping[str, Any]], event: str, group_by: str = "") -> dict[str, Any]:
    rows = [e for e in events if e.get("event") == event]
    closed = [r for r in rows if r.get("status") == "closed"]

    def _agg(rs: list[Mapping[str, Any]]) -> dict[str, Any]:
        pnl = [_num(r.get("pnlInr")) for r in rs]
        return {
            "traded": len(rs),
            "tradedCall": sum(1 for r in rs if r.get("side") == "CALL"),
            "tradedPut": sum(1 for r in rs if r.get("side") == "PUT"),
            "wins": sum(1 for v in pnl if v > 0),
            "losses": sum(1 for v in pnl if v <= 0),
            "pnlInr": round(sum(pnl), 2),
            "bestInr": round(max(pnl), 2) if pnl else 0.0,
            "worstInr": round(min(pnl), 2) if pnl else 0.0,
        }

    out: dict[str, Any] = {
        "picks": len(rows),
        **_agg(closed),
        "unaffordable": sum(1 for r in rows if r.get("status") == "unaffordable"),
        "noTape": sum(1 for r in rows if r.get("status") == "no_tape"),
        "droppedBusy": sum(1 for r in rows if r.get("status") == "dropped_busy"),
    }
    if group_by:
        groups: dict[str, list[Mapping[str, Any]]] = {}
        for r in closed:
            groups.setdefault(str(r.get(group_by) or "unknown"), []).append(r)
        out["by" + group_by[:1].upper() + group_by[1:]] = {g: _agg(rs) for g, rs in sorted(groups.items())}
    return out
