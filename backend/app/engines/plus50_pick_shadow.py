"""+50 % pick shadow lane — SHADOW ONLY, never orders.

Follows the selector picks that a past-session study found most likely to run +50 % before
falling 25 %. A pick qualifies when, at the moment the selector chose it:

* the index sits in the top ``min_index_pos`` of its day range **in the trade's direction**
  (CALL: near the day high; PUT: near the day low — a PUT gets stronger the lower the index falls);
* the option costs under ``max_premium``;
* the causal rank score is at least ``min_causal_rank``;
* the clock is inside ``start_hm``–``end_hm`` (IST).

The order-time checks that come after the selector (premium fading, chop guards, chart
confidence …) are **not** applied: the lane takes the pick on its own rules.

Exit: target +``target_pct`` % (limit at the target), stop −``stop_pct`` %, flat at ``flat_hm``.
Fill = first tape premium after the pick + entry slippage; P&L is for one lot after real Indian
charges, plus the lots the per-trade budget would buy.

Every qualifying pick is followed (up to ``max_open_per_index`` at once per index). Rows with
``solo=True`` form the realistic one-position-per-index book — a pick is solo when no other solo
position on that index is open. Qualifying picks cluster inside strong moves, so the two books
differ; the summary reports both.

Module replay on past tapes (Nov 2 – Dec 22 2026, 1 lot): every pick 55 trades +Rs 21,352
(PF 1.9, +Rs 15,345 without the best two); one-at-a-time 36 trades +Rs 10,296 (PF 1.6,
+Rs 4,289 without the best two, Dec 14–22 −Rs 1,829).

Telemetry ``telemetry/{date}.shadow_plus50.jsonl``; API ``/api/ai/plus50-shadow/{date}``;
HUD ``/api/deployment/status`` → ``flags.plus50Shadow``. Nothing is logged inside a quiet
shadow run (``shadow_context.quiet()``). Open shadow positions do not survive a restart.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Iterable, Mapping, Optional
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)

IST = ZoneInfo("Asia/Kolkata")
EVENT = "PLUS50_SHADOW"
LANE = "plus50"


@dataclass(frozen=True)
class Plus50Params:
    min_index_pos: float = 0.85
    max_premium: float = 100.0
    min_causal_rank: float = 90.0
    start_hm: str = "10:00"
    end_hm: str = "14:45"
    target_pct: float = 50.0
    stop_pct: float = 25.0
    flat_hm: str = "15:15"
    entry_slip_pct: float = 0.5
    exit_slip_pct: float = 0.5
    max_fill_lag_seconds: float = 60.0
    # Same contract picked again within this long is the same signal.
    dedupe_minutes: float = 30.0
    max_open_per_index: int = 4


def _num(v: Any) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def _side(v: Any) -> str:
    s = str(getattr(v, "value", v) or "").upper()
    return s if s in ("CALL", "PUT") else ""


def _ist(now: datetime) -> datetime:
    return now.astimezone(IST) if now.tzinfo else now.replace(tzinfo=IST)


def _hm(now: datetime) -> str:
    return _ist(now).strftime("%H:%M")


def _settings() -> Any:
    from app.config import get_settings

    return get_settings()


def params_from_settings(settings: Any = None) -> Plus50Params:
    s = settings or _settings()
    d = Plus50Params()
    return Plus50Params(
        min_index_pos=float(getattr(s, "plus50_shadow_min_index_pos", d.min_index_pos)),
        max_premium=float(getattr(s, "plus50_shadow_max_premium", d.max_premium)),
        min_causal_rank=float(getattr(s, "plus50_shadow_min_causal_rank", d.min_causal_rank)),
        start_hm=str(getattr(s, "plus50_shadow_start_hm", d.start_hm)),
        end_hm=str(getattr(s, "plus50_shadow_end_hm", d.end_hm)),
        target_pct=float(getattr(s, "plus50_shadow_target_pct", d.target_pct)),
        stop_pct=float(getattr(s, "plus50_shadow_stop_pct", d.stop_pct)),
        max_open_per_index=int(getattr(s, "plus50_shadow_max_open_per_index", d.max_open_per_index)),
    )


def enabled(settings: Any = None) -> bool:
    s = settings or _settings()
    return bool(getattr(s, "plus50_shadow_enabled", True))


def index_position(side: str, spot: float, day_high: float, day_low: float) -> Optional[float]:
    """0..1 — how far the index is toward the day extreme the trade wants (CALL: high, PUT: low)."""
    if spot <= 0 or day_high <= 0 or day_low <= 0 or day_high <= day_low:
        return None
    up = (spot - day_low) / (day_high - day_low)
    up = max(0.0, min(1.0, up))
    return up if side == "CALL" else 1.0 - up


def qualify(
    p: Plus50Params,
    *,
    now: datetime,
    side: str,
    premium: float,
    causal_rank: float,
    index_pos: Optional[float],
) -> str:
    """'' when the pick qualifies, else the first failing rule."""
    hm = _hm(now)
    if hm < p.start_hm or hm > p.end_hm:
        return "outside_window"
    if side not in ("CALL", "PUT"):
        return "bad_side"
    if premium <= 0 or premium >= p.max_premium:
        return "premium"
    if causal_rank < p.min_causal_rank:
        return "causal_rank"
    if index_pos is None:
        return "no_index_range"
    if index_pos < p.min_index_pos:
        return "index_not_at_extreme"
    return ""


class Plus50Book:
    """Pick → fill on the next tape premium → +target / −stop / flat. One open per index."""

    def __init__(self, params: Optional[Plus50Params] = None) -> None:
        self.p = params or Plus50Params()
        self._day: Optional[str] = None
        self._reset()

    def _reset(self) -> None:
        self._pending: list[dict[str, Any]] = []
        self._open: list[dict[str, Any]] = []
        self._last_seen: dict[str, datetime] = {}
        self.stats: dict[str, Any] = {"evaluated": 0, "qualified": 0, "failed": {}}
        self.closed: list[dict[str, Any]] = []

    def _roll(self, now: datetime) -> None:
        day = now.strftime("%Y-%m-%d")
        if day != self._day:
            self._day = day
            self._reset()

    def _held(self, symbol: str) -> list[dict[str, Any]]:
        return [x for x in self._pending + self._open if x["symbol"] == symbol]

    def note_pick(self, now: datetime, pick: Mapping[str, Any]) -> list[dict[str, Any]]:
        now = _ist(now)
        self._roll(now)
        side = _side(pick.get("side"))
        sym = str(pick.get("symbol") or "").upper()
        key = str(pick.get("key") or "")
        self.stats["evaluated"] += 1
        why = qualify(
            self.p,
            now=now,
            side=side,
            premium=_num(pick.get("premium")),
            causal_rank=_num(pick.get("causalRankScore")),
            index_pos=pick.get("indexPos"),
        )
        if not why and (not sym or not key):
            why = "bad_key"
        if why:
            f = self.stats["failed"]
            f[why] = f.get(why, 0) + 1
            return []
        last = self._last_seen.get(key)
        if last is not None and (now - last).total_seconds() < self.p.dedupe_minutes * 60:
            return []
        self._last_seen[key] = now
        self.stats["qualified"] += 1
        row = {
            **{k: v for k, v in pick.items() if k not in ("premium",)},
            "key": key,
            "symbol": sym,
            "side": side,
            "pickedAt": now.isoformat(),
            "signalPremium": round(_num(pick.get("premium")), 2),
            "lotUnits": int(_num(pick.get("lotUnits"))),
            "budgetInr": round(_num(pick.get("budgetInr")), 2),
        }
        held = self._held(sym)
        row["solo"] = not any(x.get("solo") for x in held)
        if len(held) >= max(1, int(self.p.max_open_per_index)):
            return [self._row(row, "dropped_busy")]
        units = row["lotUnits"]
        if units <= 0 or (row["budgetInr"] > 0 and row["signalPremium"] * units > row["budgetInr"]):
            return [self._row(row, "unaffordable")]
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
                lag = (now - datetime.fromisoformat(pend["pickedAt"])).total_seconds()
                if lag > self.p.max_fill_lag_seconds:
                    out.append(self._row(pend, "no_tape"))
                else:
                    still.append(pend)
                continue
            fill = px * (1 + self.p.entry_slip_pct / 100)
            budget = pend["budgetInr"]
            lots = int(budget // (fill * pend["lotUnits"])) if budget > 0 else 1
            if lots < 1:
                out.append(self._row(pend, "unaffordable"))
                continue
            self._open.append({
                **pend,
                "enteredAt": now.isoformat(),
                "entryPremium": round(px, 2),
                "fillPremium": round(fill, 2),
                "targetPremium": round(fill * (1 + self.p.target_pct / 100), 2),
                "stopPremium": round(fill * (1 - self.p.stop_pct / 100), 2),
                "lots": lots,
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
            flat = _hm(now) >= self.p.flat_hm
            if px is None:
                if not flat:
                    keep.append(pos)
                    continue
                px = pos.get("last") or pos["entryPremium"]
            pos["last"] = px
            pos["peak"] = max(pos["peak"], px)
            if px >= pos["targetPremium"]:
                out.append(self._closed(pos, now, pos["targetPremium"], "target", slip=False))
            elif px <= pos["stopPremium"]:
                out.append(self._closed(pos, now, px, "stop"))
            elif flat:
                out.append(self._closed(pos, now, px, "flat_15_15"))
            else:
                keep.append(pos)
        self._open = keep
        return out

    def _closed(
        self, pos: Mapping[str, Any], now: datetime, px: float, reason: str, *, slip: bool = True,
    ) -> dict[str, Any]:
        from app.engines.paper_slippage import compute_charges_inr

        exit_fill = px * (1 - self.p.exit_slip_pct / 100) if slip else px
        units = int(pos["lotUnits"])
        lots = int(pos["lots"])
        entry = float(pos["fillPremium"])
        one = (exit_fill - entry) * units - compute_charges_inr(entry, exit_fill, 1, units)
        sized = (exit_fill - entry) * units * lots - compute_charges_inr(entry, exit_fill, lots, units)
        row = self._row(pos, "closed")
        row.update({
            "enteredAt": pos["enteredAt"],
            "entryPremium": pos["entryPremium"],
            "fillPremium": pos["fillPremium"],
            "targetPremium": pos["targetPremium"],
            "stopPremium": pos["stopPremium"],
            "lots": lots,
            "exit": {
                "reason": reason,
                "at": now.isoformat(),
                "premium": round(exit_fill, 2),
                "peak": round(float(pos["peak"]), 2),
                "peakPct": round((float(pos["peak"]) / float(pos["entryPremium"]) - 1) * 100, 2),
            },
            "pnlPct": round((exit_fill / entry - 1) * 100, 2),
            "pnlOneLotInr": round(one, 2),
            "pnlInr": round(sized, 2),
        })
        self.closed.append(row)
        return row

    @staticmethod
    def _row(st: Mapping[str, Any], status: str) -> dict[str, Any]:
        drop = ("enteredAt", "entryPremium", "fillPremium", "targetPremium", "stopPremium", "peak", "last")
        return {
            **{k: v for k, v in st.items() if k not in drop},
            "event": EVENT,
            "lane": LANE,
            "status": status,
            "lots": 0,
            "exit": None,
            "pnlPct": 0.0,
            "pnlOneLotInr": 0.0,
            "pnlInr": 0.0,
        }

    def status(self) -> dict[str, Any]:
        pnl = [float(r["pnlOneLotInr"]) for r in self.closed]
        solo = [float(r["pnlOneLotInr"]) for r in self.closed if r.get("solo")]
        return {
            "date": self._day,
            "evaluated": self.stats["evaluated"],
            "qualified": self.stats["qualified"],
            "failedBy": dict(self.stats["failed"]),
            "open": [
                {
                    "key": x["key"], "side": x["side"], "fill": x.get("fillPremium"),
                    "target": x.get("targetPremium"), "stop": x.get("stopPremium"),
                    "last": x.get("last"), "pending": "fillPremium" not in x,
                    "solo": bool(x.get("solo")),
                }
                for x in self._pending + self._open
            ],
            "closed": len(pnl),
            "wins": sum(1 for v in pnl if v > 0),
            "pnlOneLotInr": round(sum(pnl), 2),
            "oneAtATime": {
                "closed": len(solo),
                "wins": sum(1 for v in solo if v > 0),
                "pnlOneLotInr": round(sum(solo), 2),
            },
        }


_book: Optional[Plus50Book] = None


def _instance() -> Plus50Book:
    global _book
    if _book is None:
        _book = Plus50Book(params_from_settings())
    return _book


def reset_for_tests() -> None:
    global _book
    _book = None


def note_selected(
    candidate: Any,
    *,
    causal_rank: Any,
    now: Optional[datetime] = None,
) -> list[dict[str, Any]]:
    """Feed one selector pick (never raises, never orders). Returns any immediate rows."""
    try:
        from app.engines.shadow_context import quiet

        if quiet() or not enabled():
            return []
        sym = str(getattr(candidate, "symbol", "") or "").upper()
        side = _side(getattr(candidate, "side", None))
        strike = _num(getattr(candidate, "strike", None))
        if not sym or not side or strike <= 0:
            return []
        from app.engines.capital_allocator import get_capital_snapshot, lot_multiplier
        from app.engines.index_tick_helpers import resolve_index_session

        sess = resolve_index_session(sym, getattr(candidate, "snap", None))
        pos = index_position(side, sess.get("last", 0.0), sess.get("hi", 0.0), sess.get("lo", 0.0))
        cap = get_capital_snapshot()
        pick = {
            "key": f"{sym}:{side}:{strike:g}",
            "symbol": sym,
            "side": side,
            "strike": strike,
            "premium": _num(getattr(candidate, "premium", None)),
            "tier": getattr(candidate, "tier", None),
            "selectionScore": round(_num(getattr(candidate, "score", None)), 2),
            "causalRankScore": round(_num(causal_rank), 2),
            "indexPos": round(pos, 3) if pos is not None else None,
            "indexSpot": round(_num(sess.get("last")), 2),
            "indexDayHigh": round(_num(sess.get("hi")), 2),
            "indexDayLow": round(_num(sess.get("lo")), 2),
            "lotUnits": lot_multiplier(sym),
            "budgetInr": _num(cap.perTradeCapitalInr),
        }
        when = now or datetime.now(IST)
        rows = _instance().note_pick(when, pick)
        if rows:
            _record(rows, when)
        return rows
    except Exception as exc:  # pragma: no cover - shadow must never break trading
        logger.debug("plus50 shadow note failed: %s", exc)
        return []


def observe_tape_batch(now: datetime, contracts: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    if not enabled():
        return []
    return _instance().observe(now, contracts)


def _record(rows: list[dict[str, Any]], now: datetime) -> None:
    try:
        from app.services.radar_learning import record_plus50_shadow

        record_plus50_shadow(_ist(now).strftime("%Y-%m-%d"), rows, now)
    except Exception as exc:  # pragma: no cover
        logger.debug("plus50 shadow record failed: %s", exc)


def status_summary(settings: Any = None) -> dict[str, Any]:
    s = settings or _settings()
    p = params_from_settings(s)
    out: dict[str, Any] = {
        "enabled": enabled(s),
        "shadowOnly": True,
        "rule": {
            "minIndexPos": p.min_index_pos,
            "maxPremium": p.max_premium,
            "minCausalRank": p.min_causal_rank,
            "window": f"{p.start_hm}-{p.end_hm}",
            "targetPct": p.target_pct,
            "stopPct": p.stop_pct,
            "flat": p.flat_hm,
        },
    }
    if _book is not None:
        out["today"] = _book.status()
    return out


def _book_summary(rows: list[Mapping[str, Any]]) -> dict[str, Any]:
    closed = [r for r in rows if r.get("status") == "closed"]
    one = [_num(r.get("pnlOneLotInr")) for r in closed]
    sized = [_num(r.get("pnlInr")) for r in closed]
    by_exit: dict[str, int] = {}
    for r in closed:
        reason = str((r.get("exit") or {}).get("reason") or "unknown")
        by_exit[reason] = by_exit.get(reason, 0) + 1
    return {
        "picks": len(rows),
        "traded": len(closed),
        "tradedCall": sum(1 for r in closed if r.get("side") == "CALL"),
        "tradedPut": sum(1 for r in closed if r.get("side") == "PUT"),
        "wins": sum(1 for v in one if v > 0),
        "hitTarget": by_exit.get("target", 0),
        "byExit": by_exit,
        "pnlOneLotInr": round(sum(one), 2),
        "pnlSizedInr": round(sum(sized), 2),
        "unaffordable": sum(1 for r in rows if r.get("status") == "unaffordable"),
        "droppedBusy": sum(1 for r in rows if r.get("status") == "dropped_busy"),
        "noTape": sum(1 for r in rows if r.get("status") == "no_tape"),
    }


def summarize(events: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    """Every qualifying pick, plus the realistic one-position-per-index book (``solo`` rows)."""
    rows = [e for e in events if e.get("event") == EVENT]
    out = _book_summary(rows)
    out["oneAtATime"] = _book_summary([r for r in rows if r.get("solo")])
    return out
