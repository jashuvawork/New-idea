"""First top pick of the day — PAPER ONLY, never orders (owner, Dec 30 2026: puts).

Rule: the first PUT that the main bot's selector ranks top of its cycle, from ``start_hm`` on.
One pick per side per day, bought once and only if one lot fits the per-trade budget; no second
try that day. Replay over 39 recorded days (Nov 02 - Dec 29, Rs 10,625 a trade, after charges):

* half at +75 %, rest at 2x: 31 trades, 11 won, +Rs 5,927 (Nov 02-20 +16,069, Nov 23-30 -2,125,
  Dec -8,018; without its two best days -10,096);
* everything at +50 %: 31 trades, 13 won, +Rs 9,902 (without its two best days +468).

It made its money in the first weeks only, so it is followed on paper to see whether it repeats.

How it works: PUT entries are paused (``entry_sides_csv``), so the live selector never ranks them.
After the live attempt loop, at most every ``scan_seconds`` until the day's pick is found, the
selector is re-run in ``shadow_context.shadow_run(ignore_side_pause=True)``: same gates, both sides
competing, no funnel rows, no waiver memory. Only the selector's own drop of a paused side is
skipped there; the pause checks before an order (auto_trader, order_executor) never look at it.

``first_pick_shadow_sides_csv`` holds the followed sides. The code treats CALL and PUT the same;
the default is PUT because CALLs trade live and the owner asked for puts.

Fill = first tape premium after the pick + entry slippage; stop -25 %; flat 15:15. Half of an odd
number of lots is counted as a fraction, like the 2x tracker. Telemetry
``telemetry/{date}.shadow_first_pick.jsonl`` (also what restores the day after a restart);
API ``/api/ai/first-pick-shadow/{date}``; HUD ``flags.firstPickShadow``.
"""

from __future__ import annotations

import logging
import threading
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Iterable, Mapping, Optional

from app.engines.early_window_shadow import IST, _hm, _ist, _num, _side

logger = logging.getLogger(__name__)

EVENT = "FIRST_PICK_SHADOW"
PLANS = ("h75", "50")   # half at +75 % then 2x (stop to entry) / everything at +50 %
_ORDER_FEE_INR = 20.0 * 1.18


@dataclass(frozen=True)
class FirstPickParams:
    sides: tuple[str, ...] = ("PUT",)
    start_hm: str = "10:00"
    end_hm: str = "15:05"
    flat_hm: str = "15:15"
    scan_seconds: float = 10.0
    stop_pct: float = 25.0
    entry_slip_pct: float = 0.5
    max_fill_lag_seconds: float = 45.0


def _settings() -> Any:
    from app.config import get_settings

    return get_settings()


def params_from_settings(settings: Any = None) -> FirstPickParams:
    s = settings or _settings()
    d = FirstPickParams()
    raw = str(getattr(s, "first_pick_shadow_sides_csv", ",".join(d.sides)) or "")
    return FirstPickParams(
        sides=tuple(x for x in ("CALL", "PUT") if x in {t.strip().upper() for t in raw.split(",")}),
        start_hm=str(getattr(s, "first_pick_shadow_start_hm", d.start_hm)),
        end_hm=str(getattr(s, "first_pick_shadow_end_hm", d.end_hm)),
        scan_seconds=float(getattr(s, "first_pick_shadow_scan_seconds", d.scan_seconds)),
    )


def enabled(settings: Any = None) -> bool:
    return bool(getattr(settings or _settings(), "first_pick_shadow_enabled", True))


def _charges(symbol: str, entry: float, exit_px: float, qty: int, sells: int) -> float:
    from app.engines.open_setup_v2 import OpenV2Params, round_trip_charges

    return round_trip_charges(symbol, entry, exit_px, qty, OpenV2Params()) + (sells - 1) * _ORDER_FEE_INR


class FirstPickBook:
    """One pick per side per day; follows it in both exit plans."""

    def __init__(self, params: Optional[FirstPickParams] = None) -> None:
        self.p = params or FirstPickParams()
        self.day: Optional[str] = None
        self.picks: dict[str, dict[str, Any]] = {}

    def roll(self, now: datetime) -> bool:
        day = _ist(now).strftime("%Y-%m-%d")
        if day == self.day:
            return False
        self.day, self.picks = day, {}
        return True

    def restore(self, rows: Iterable[Mapping[str, Any]]) -> None:
        """Rebuild today's picks from telemetry: each row carries the whole pick, last one wins."""
        for r in rows:
            if r.get("event") == EVENT and r.get("side") and str(r.get("pickedAt"))[:10] == self.day:
                self.picks[str(r["side"])] = {k: v for k, v in r.items() if k not in ("ts", "event")}

    def waiting_sides(self) -> list[str]:
        return [s for s in self.p.sides if s not in self.picks]

    def _row(self, x: Mapping[str, Any]) -> dict[str, Any]:
        return {"event": EVENT, **x, "plans": {k: dict(v) for k, v in x.get("plans", {}).items()}}

    def note_pick(self, now: datetime, pick: Mapping[str, Any]) -> list[dict[str, Any]]:
        now = _ist(now)
        self.roll(now)
        side = _side(pick.get("side"))
        if side not in self.waiting_sides() or not pick.get("key"):
            return []
        x = {**pick, "side": side, "pickedAt": now.isoformat(), "status": "picked", "plans": {}}
        self.picks[side] = x
        return [self._row(x)]

    def observe(self, now: datetime, contracts: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
        now = _ist(now)
        self.roll(now)
        live = [x for x in self.picks.values() if x["status"] in ("picked", "open")]
        if not live:
            return []
        keys = {x["key"] for x in live}
        px = {
            str(c.get("key")): _num(c.get("premium")) for c in contracts or []
            if c.get("key") in keys and _num(c.get("premium")) > 0 and not c.get("archivedTickFallback")
        }
        out: list[dict[str, Any]] = []
        for x in live:
            before = (x["status"], [dict(v) for v in x["plans"].values()])
            self._fill(x, px.get(x["key"]), now) if x["status"] == "picked" else self._follow(
                x, px.get(x["key"]), now)
            if before != (x["status"], [dict(v) for v in x["plans"].values()]):
                out.append(self._row(x))
        return out

    def _fill(self, x: dict[str, Any], px: Optional[float], now: datetime) -> None:
        if (now - datetime.fromisoformat(x["pickedAt"])).total_seconds() > self.p.max_fill_lag_seconds:
            x["status"] = "no_price"
            return
        if px is None:
            return
        fill = round(px * (1 + self.p.entry_slip_pct / 100), 2)
        lots = int(_num(x.get("budgetInr")) // (fill * _num(x["lotUnits"]))) if _num(x.get("lotUnits")) else 0
        x.update(fillPremium=fill, filledAt=now.isoformat(), lots=lots)
        if lots < 1:
            x["status"] = "unaffordable"
            return
        x.update(
            status="open", stopPremium=round(fill * (1 - self.p.stop_pct / 100), 2), last=px, peak=px,
            plans={k: {"done": False, "half": False} for k in PLANS},
        )

    def _follow(self, x: dict[str, Any], px: Optional[float], now: datetime) -> None:
        flat = _hm(now) >= self.p.flat_hm
        if px is None:
            if not flat:
                return
            px = _num(x.get("last"))
        x["last"], x["peak"] = px, max(_num(x.get("peak")), px)
        fill = x["fillPremium"]
        gain = px / fill - 1.0
        for name, t in x["plans"].items():
            if t["done"]:
                continue
            res = why = None
            if name == "h75" and t["half"]:
                if gain >= 1.0:
                    res, why = 0.875, "target_2x"
                elif gain <= 0:
                    res, why = 0.375 + 0.5 * gain, "breakeven_stop"
                elif flat:
                    res, why = 0.375 + 0.5 * gain, "flat_15_15"
            elif px <= x["stopPremium"]:
                res, why = gain, "stop"
            elif name == "h75" and gain >= 0.75:
                t.update(half=True, halfAt=now.isoformat())
            elif name == "50" and gain >= 0.5:
                res, why = 0.5, "target_50"
            elif flat:
                res, why = gain, "flat_15_15"
            if why is None:
                continue
            qty = int(_num(x["lotUnits"])) * int(x["lots"])
            net = res * fill * qty - _charges(x["symbol"], fill, fill * (1 + res), qty, 2 if t["half"] else 1)
            t.update(done=True, reason=why, at=now.isoformat(), resultPct=round(res * 100, 2), pnlInr=round(net, 2))
        if all(t["done"] for t in x["plans"].values()):
            x["status"] = "closed"


_book: Optional[FirstPickBook] = None
_last_scan: Optional[datetime] = None
_lock = threading.RLock()   # the scan runs in the live loop, the tape batch in a worker thread


def reset_for_tests() -> None:
    global _book, _last_scan
    _book = _last_scan = None


def _today(now: datetime) -> FirstPickBook:
    """The book for today; the first call of a day reads back what was already written."""
    global _book
    if _book is None:
        _book = FirstPickBook(params_from_settings())
    if _book.roll(now):
        from app.services.radar_learning import read_first_pick_shadow

        _book.restore(read_first_pick_shadow(str(_book.day)))
    return _book


def want_scan(now: datetime, settings: Any = None) -> bool:
    global _last_scan
    s = settings or _settings()
    if not enabled(s):
        return False
    now = _ist(now)
    with _lock:
        book = _today(now)
        if not (book.p.start_hm <= _hm(now) <= book.p.end_hm) or not book.waiting_sides():
            return False
        if _last_scan is not None and 0 <= (now - _last_scan).total_seconds() < book.p.scan_seconds:
            return False
        _last_scan = now
        return True


def scan_pick(now: datetime, snapshots: Mapping[str, Any], state: Any, limits: Any) -> Optional[dict[str, Any]]:
    """Quiet selector re-run with both sides competing: the top pick when it is on a followed side."""
    from app.engines.auto_trader import _is_ranked_ftv_candidate
    from app.engines.early_window_shadow import _pick_from_candidate
    from app.engines.open_setup_guards import validate_open_setup_entry
    from app.engines.open_side_confirmation import open_side_confirmation
    from app.engines.shadow_context import shadow_run
    from app.engines.trade_selector import find_best_entry

    s = _settings()
    with shadow_run(ignore_side_pause=True):
        best = find_best_entry(dict(snapshots or {}), state, limits)
        if best is None or _side(best.side) not in _today(now).waiting_sides():
            return None
        if getattr(s, "ftv_allocation_require_ftv", True) and not _is_ranked_ftv_candidate(best):
            return None
        if not validate_open_setup_entry(best, settings=s, snapshots=snapshots)[0]:
            return None
        if open_side_confirmation(best.symbol, best.side, (snapshots or {}).get(best.symbol), settings=s)[0]:
            return None
        return _pick_from_candidate(best)


async def scan_live(snapshots: Mapping[str, Any], state: Any, limits: Any, *, now: Optional[datetime] = None) -> None:
    """Live-loop hook, after the real attempt loop. Never raises, never orders."""
    try:
        current = now or datetime.now(IST)
        if not want_scan(current):
            return
        pick = scan_pick(current, snapshots, state, limits)
        if pick:
            with _lock:
                rows = _today(current).note_pick(current, pick)
            _record(rows, current)
    except Exception as exc:  # paper research must never disturb the live loop
        logger.debug("first-pick shadow scan skipped: %s", exc)


def _record(rows: list[dict[str, Any]], now: datetime) -> None:
    from app.services.radar_learning import record_first_pick_shadow

    record_first_pick_shadow(_ist(now).strftime("%Y-%m-%d"), rows, now)


def observe_tape_batch(now: datetime, contracts: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    if not enabled():
        return []
    with _lock:
        return _today(now).observe(now, contracts)


def summarize(events: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    """The day's pick per side (its latest row) and each exit plan's result."""
    last: dict[str, dict[str, Any]] = {}
    for r in events:
        if r.get("event") == EVENT and r.get("side"):
            last[str(r["side"])] = {k: v for k, v in r.items() if k not in ("event", "ts")}
    return {"picks": last}


def status_summary(settings: Any = None) -> dict[str, Any]:
    s = settings or _settings()
    p = params_from_settings(s)
    with _lock:
        picks = dict(_book.picks) if _book is not None else {}
    return {
        "enabled": enabled(s),
        "paperOnly": True,
        "sides": list(p.sides),
        "rule": f"first top-ranked pick of the day per side, {p.start_hm}-{p.end_hm}, one trade; "
                f"stop -{p.stop_pct:g}%; exits: half at +75% then 2x / all at +50%; flat {p.flat_hm}",
        "today": {
            side: {k: x.get(k) for k in ("key", "status", "pickedAt", "fillPremium", "last", "lots", "plans")}
            for side, x in picks.items()
        },
    }
