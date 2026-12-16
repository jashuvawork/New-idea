"""Pre-clock entry window (09:15 → first-order clock, 10:00) — SHADOW ONLY.

Since #1028 (Nov 27) the first order is allowed at 10:00 IST. Before that, entries opened at
09:45. Evidence so far is thin and mixed:

* Live, Nov 16–27: 6 trades opened 09:45–10:00 — 3 small wins, 3 losses, −Rs 6,065 net.
* Tape, 28 sessions (Nov 02–Dec 11), selected picks one at a time at Rs 20k: 21 trades in the
  window, 6 wins, −Rs 4.4k — and +Rs 15.6k of that is one Nov 27 PUT.

This module collects forward evidence without trading. While the 10:00 clock blocks entries
and the time is at or after ``early_window_shadow_start_hm`` (09:15 since Dec 16; was 09:45), every
``scan_interval_seconds`` the live loop asks the real selector (``find_best_entry`` with the
loop's trading limits) for its best pick, then runs the cheap open-book guards the live path
runs next (``validate_open_setup_entry``, ``open_side_confirmation``). A pick that survives is
sized with the live per-trade budget and followed on the premium tape, one position at a time:

* fill = first tape premium after the pick + 0.75 % slippage;
* planned stop = 18 % of premium, clamped to 9–40 points;
* exit model follows live: with the wide trailing exit on (``wide_trail_exit_*``) the trail
  arms at +30 % and the floor is the peak −25 %; otherwise (legacy) it arms at +20 % with
  floor = min(entry + 1/3 of the gain, 75 % of the peak);
* flat at 15:15; exit fill −0.5 % slippage; Rs 80 charges per lot.

With-the-day tag (Dec 16): every pick carries where the index sits in today's range in the
trade's direction (``index_with_day_position``; CALL 1.0 = at the day high, PUT 1.0 = at the
day low) and whether it clears ``index_with_day_entry_min_position`` (0.70). With
``early_window_shadow_with_day_only`` (default on) only picks that clear it are followed —
the same rule the live book applies after 09:45 — and the others are logged once per contract
per ``not_with_day_log_seconds`` as ``not_with_day`` rows so both sides stay visible.

Not modelled: pre-order checks that need a broker call (execution chart, quote spread), so a
row is an upper bound on what a 09:45 clock would have filled. One EARLY_WINDOW_SHADOW row per
pick (closed, unaffordable or no_tape). Never places orders and never writes trading state.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Iterable, Mapping, Optional
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")


@dataclass(frozen=True)
class EarlyWindowParams:
    start_hm: str = "09:15"
    scan_interval_seconds: float = 10.0
    stop_frac: float = 0.18
    stop_floor_points: float = 9.0
    stop_cap_points: float = 40.0
    trail_arm_pct: float = 20.0
    flat_hm: str = "15:15"
    entry_slip_pct: float = 0.75
    exit_slip_pct: float = 0.5
    charges_per_lot_inr: float = 80.0
    # A pick that never shows up on the premium tape within this long is dropped as no_tape.
    max_fill_lag_seconds: float = 60.0
    # "legacy" (arm +20 %, keep 1/3 or 75 % of peak) or "wide" (arm +wide_arm_pct, peak −giveback).
    trail_mode: str = "legacy"
    wide_arm_pct: float = 30.0
    wide_giveback_pct: float = 25.0
    # Follow only picks that clear the with-the-day position rule; log the rest as not_with_day.
    with_day_only: bool = False
    not_with_day_log_seconds: float = 300.0
    # Open-window split for the summary (picks before this vs from this to the clock).
    split_hm: str = "09:45"


def _num(v: Any) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def _hm(now: datetime) -> str:
    return now.strftime("%H:%M")


def _ist(now: datetime) -> datetime:
    return now.astimezone(IST) if now.tzinfo else now.replace(tzinfo=IST)


def _side(v: Any) -> str:
    return str(getattr(v, "value", v) or "").upper()


def stop_points(premium: float, p: EarlyWindowParams) -> float:
    return max(p.stop_floor_points, min(p.stop_cap_points, p.stop_frac * premium))


def trail_floor(entry: float, peak: float) -> float:
    return min(entry + (peak - entry) / 3.0, peak * 0.75)


class EarlyWindowShadow:
    """Pick → follow on tape → one row per pick. ``note_pick`` from the loop, ``observe`` per tape batch."""

    def __init__(self, params: Optional[EarlyWindowParams] = None) -> None:
        self.p = params or EarlyWindowParams()
        self._day: Optional[str] = None
        self._reset()

    def _reset(self) -> None:
        self._pending: Optional[dict[str, Any]] = None
        self._pos: Optional[dict[str, Any]] = None
        self._last_scan: Optional[datetime] = None
        self._unaffordable_logged: set[str] = set()
        self._not_with_day_logged: dict[str, datetime] = {}

    def _roll(self, now: datetime) -> None:
        day = now.strftime("%Y-%m-%d")
        if day != self._day:
            self._day = day
            self._reset()

    @property
    def busy(self) -> bool:
        return self._pending is not None or self._pos is not None

    def want_scan(self, now: datetime, entry_earliest_hm: str) -> bool:
        """True when the clock alone blocks entries, the window is open and nothing is held."""
        now = _ist(now)
        self._roll(now)
        hm = _hm(now)
        if not (self.p.start_hm <= hm < entry_earliest_hm) or self.busy:
            return False
        if self._last_scan and (now - self._last_scan).total_seconds() < self.p.scan_interval_seconds:
            return False
        self._last_scan = now
        return True

    def note_pick(self, now: datetime, pick: Mapping[str, Any]) -> list[dict[str, Any]]:
        """Record the selector's pick. Returns an immediate row when it cannot be filled."""
        now = _ist(now)
        self._roll(now)
        if self.busy:
            return []
        row = {
            "key": str(pick.get("key") or ""),
            "symbol": str(pick.get("symbol") or "").upper(),
            "side": _side(pick.get("side")),
            "strike": _num(pick.get("strike")),
            "pickedAt": now.isoformat(),
            "signalPremium": round(_num(pick.get("premium")), 2),
            "score": round(_num(pick.get("score")), 2),
            "tier": pick.get("tier"),
            "mode": pick.get("mode"),
            "momentType": pick.get("momentType"),
            "lotUnits": int(_num(pick.get("lotUnits"))),
            "budgetInr": round(_num(pick.get("budgetInr")), 2),
            "withDay": pick.get("withDay"),
        }
        if row["side"] not in ("CALL", "PUT") or not row["key"]:
            return []
        if row["lotUnits"] <= 0 or row["signalPremium"] <= 0:
            return []
        one_lot = row["signalPremium"] * row["lotUnits"]
        if one_lot > row["budgetInr"]:
            if row["key"] in self._unaffordable_logged:
                return []
            self._unaffordable_logged.add(row["key"])
            return [self._row(row, status="unaffordable", lots=0, split_hm=self.p.split_hm)]
        self._pending = row
        return []

    def note_not_with_day(self, now: datetime, pick: Mapping[str, Any]) -> list[dict[str, Any]]:
        """A pick the with-the-day rule would block: logged (throttled per contract), never held."""
        now = _ist(now)
        self._roll(now)
        key = str(pick.get("key") or "")
        side = _side(pick.get("side"))
        if not key or side not in ("CALL", "PUT"):
            return []
        last = self._not_with_day_logged.get(key)
        if last is not None and (now - last).total_seconds() < self.p.not_with_day_log_seconds:
            return []
        self._not_with_day_logged[key] = now
        st = {
            "key": key, "symbol": str(pick.get("symbol") or "").upper(), "side": side,
            "strike": _num(pick.get("strike")), "pickedAt": now.isoformat(),
            "signalPremium": round(_num(pick.get("premium")), 2), "score": round(_num(pick.get("score")), 2),
            "tier": pick.get("tier"), "mode": pick.get("mode"), "momentType": pick.get("momentType"),
            "lotUnits": int(_num(pick.get("lotUnits"))), "budgetInr": round(_num(pick.get("budgetInr")), 2),
            "withDay": pick.get("withDay"),
        }
        return [self._row(st, status="not_with_day", lots=0, split_hm=self.p.split_hm)]

    def _exit_reason(self, e: float, peak: float, px: float, stop_pts: float) -> Optional[str]:
        if self.p.trail_mode == "wide":
            if peak >= e * (1 + self.p.wide_arm_pct / 100):
                return "trail" if px <= peak * (1 - self.p.wide_giveback_pct / 100) else None
            return "planned_stop" if px <= e - stop_pts else None
        if peak >= e * (1 + self.p.trail_arm_pct / 100):
            return "trail" if px <= trail_floor(e, peak) else None
        return "planned_stop" if px <= e - stop_pts else None

    def observe(self, now: datetime, contracts: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
        """Advance the pending fill / open position on one premium-tape batch."""
        now = _ist(now)
        self._roll(now)
        if not self.busy:
            return []
        prices: dict[str, float] = {}
        for c in contracts or []:
            k = str(c.get("key") or "")
            v = _num(c.get("premium"))
            if k and v > 0:
                prices[k] = v
        out: list[dict[str, Any]] = []
        if self._pending is not None:
            pend = self._pending
            px = prices.get(pend["key"])
            picked = datetime.fromisoformat(pend["pickedAt"])
            if px is None:
                if (now - picked).total_seconds() > self.p.max_fill_lag_seconds:
                    self._pending = None
                    out.append(self._row(pend, status="no_tape", lots=0, split_hm=self.p.split_hm))
                return out
            fill = px * (1 + self.p.entry_slip_pct / 100)
            lots = int(pend["budgetInr"] // (fill * pend["lotUnits"]))
            self._pending = None
            if lots < 1:
                out.append(self._row(pend, status="unaffordable", lots=0, split_hm=self.p.split_hm))
                return out
            self._pos = {
                **pend,
                "enteredAt": now.isoformat(),
                "entryPremium": round(px, 2),
                "fillPremium": round(fill, 2),
                "lots": lots,
                "stopPoints": round(stop_points(px, self.p), 2),
                "peak": px,
            }
            return out
        pos = self._pos
        px = prices.get(pos["key"])
        if px is None:
            if _hm(now) >= self.p.flat_hm:
                px = pos.get("last") or pos["entryPremium"]
            else:
                return out
        pos["last"] = px
        pos["peak"] = max(pos["peak"], px)
        e = pos["entryPremium"]
        reason = self._exit_reason(e, pos["peak"], px, pos["stopPoints"])
        if reason is None and _hm(now) >= self.p.flat_hm:
            reason = "flat_15_15"
        if reason:
            self._pos = None
            out.append(self._closed_row(pos, now, px, reason))
        return out

    def _closed_row(self, pos: Mapping[str, Any], now: datetime, px: float, reason: str) -> dict[str, Any]:
        exit_fill = px * (1 - self.p.exit_slip_pct / 100)
        lots = int(pos["lots"])
        units = lots * int(pos["lotUnits"])
        pnl = (exit_fill - pos["fillPremium"]) * units - self.p.charges_per_lot_inr * lots
        row = self._row(pos, status="closed", lots=lots, split_hm=self.p.split_hm)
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
            "exitModel": self.p.trail_mode,
        })
        return row

    @staticmethod
    def _row(st: Mapping[str, Any], *, status: str, lots: int, split_hm: str = "09:45") -> dict[str, Any]:
        try:
            window = "09:15-09:45" if _hm(datetime.fromisoformat(st["pickedAt"])) < split_hm else "09:45-clock"
        except (TypeError, ValueError):
            window = None
        return {
            "event": "EARLY_WINDOW_SHADOW", "lane": "early_window", "status": status,
            "key": st["key"], "symbol": st["symbol"], "side": st["side"], "strike": st["strike"],
            "pickedAt": st["pickedAt"], "signalPremium": st["signalPremium"],
            "score": st["score"], "tier": st.get("tier"), "mode": st.get("mode"),
            "momentType": st.get("momentType"), "lotUnits": st["lotUnits"],
            "budgetInr": st["budgetInr"], "lots": lots,
            "enteredAt": None, "entryPremium": None, "fillPremium": None, "stopPoints": None,
            "exit": None, "pnlPct": 0.0, "pnlInr": 0.0,
            "withDay": st.get("withDay"), "window": window,
        }


def summarize(events: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    rows = [e for e in events if e.get("event") == "EARLY_WINDOW_SHADOW"]
    closed = [r for r in rows if r.get("status") == "closed"]
    pnl = [_num(r.get("pnlInr")) for r in closed]

    def _bucket(win: str) -> dict[str, Any]:
        v = [_num(r.get("pnlInr")) for r in closed if r.get("window") == win]
        return {"traded": len(v), "wins": sum(1 for x in v if x > 0), "pnlInr": round(sum(v), 2)}

    return {
        "notWithDay": sum(1 for r in rows if r.get("status") == "not_with_day"),
        "byWindow": {w: _bucket(w) for w in ("09:15-09:45", "09:45-clock")},
        "picks": len(rows),
        "traded": len(closed),
        "tradedCall": sum(1 for r in closed if r.get("side") == "CALL"),
        "tradedPut": sum(1 for r in closed if r.get("side") == "PUT"),
        "unaffordable": sum(1 for r in rows if r.get("status") == "unaffordable"),
        "noTape": sum(1 for r in rows if r.get("status") == "no_tape"),
        "wins": sum(1 for v in pnl if v > 0),
        "losses": sum(1 for v in pnl if v <= 0),
        "pnlInr": round(sum(pnl), 2),
        "bestInr": round(max(pnl), 2) if pnl else 0.0,
        "worstInr": round(min(pnl), 2) if pnl else 0.0,
    }


def params_summary() -> dict[str, Any]:
    from app.config import get_settings

    s = get_settings()
    p = params_from_settings(s)
    return {
        "enabled": bool(getattr(s, "early_window_shadow_enabled", False)),
        "shadowOnly": True,
        "windowStart": p.start_hm,
        "windowEnd": f"{int(s.entry_earliest_hour):02d}:{int(s.entry_earliest_minute):02d}",
        "scanIntervalSeconds": p.scan_interval_seconds,
        "exit": (
            f"stop 18% (9-40 pts), trail arms +{p.wide_arm_pct:g}% then exits {p.wide_giveback_pct:g}% "
            "off the peak (live wide trail), flat 15:15"
            if p.trail_mode == "wide"
            else "stop 18% (9-40 pts), trail arms +20% keeps 1/3 gain or 75% of peak, flat 15:15"
        ),
        "exitModel": p.trail_mode,
        "withDayOnly": p.with_day_only,
        "withDayMinPosition": float(getattr(s, "index_with_day_entry_min_position", 0.70) or 0.0),
        "rule": f"what the real selector would have bought between {p.start_hm} and the first-order "
                "clock, followed on the premium tape (one at a time, live per-trade budget)"
                + ("; only picks trading with the day are followed" if p.with_day_only else ""),
    }


def params_from_settings(settings: Any) -> EarlyWindowParams:
    start = str(getattr(settings, "early_window_shadow_start_hm", "09:15") or "09:15")
    wide = bool(getattr(settings, "wide_trail_exit_enabled", False))
    return EarlyWindowParams(
        start_hm=start,
        trail_mode="wide" if wide else "legacy",
        wide_arm_pct=float(getattr(settings, "wide_trail_exit_arm_pct", 30.0) or 30.0),
        wide_giveback_pct=float(getattr(settings, "wide_trail_exit_giveback_pct", 25.0) or 25.0),
        with_day_only=bool(getattr(settings, "early_window_shadow_with_day_only", True)),
    )


# ----------------------------------------------------------------- live wiring
_live: Optional[EarlyWindowShadow] = None


def _instance() -> EarlyWindowShadow:
    global _live
    if _live is None:
        from app.config import get_settings

        _live = EarlyWindowShadow(params_from_settings(get_settings()))
    return _live


def reset_for_tests() -> None:
    global _live
    _live = None


def _pick_from_candidate(best: Any) -> dict[str, Any]:
    from app.engines.capital_allocator import get_capital_snapshot, lot_multiplier

    alert = best.alert if isinstance(getattr(best, "alert", None), dict) else {}
    side = _side(best.side)
    symbol = str(best.symbol or "").upper()
    cap = get_capital_snapshot()
    return {
        "key": f"{symbol}:{side}:{float(best.strike):g}",
        "symbol": symbol,
        "side": side,
        "strike": float(best.strike),
        "premium": _num(best.premium),
        "score": _num(best.score),
        "tier": getattr(best, "tier", None),
        "mode": getattr(best, "mode", None),
        "momentType": alert.get("momentType"),
        "lotUnits": lot_multiplier(symbol),
        "budgetInr": _num(cap.perTradeCapitalInr),
    }


def scan_live(
    now: datetime,
    snapshots: Mapping[str, Any],
    state: Any,
    trading_limits: Any,
    *,
    entries_would_be_allowed: bool,
) -> list[dict[str, Any]]:
    """Called by the live loop while the first-order clock blocks entries. Reads only."""
    from app.config import get_settings

    settings = get_settings()
    if not bool(getattr(settings, "early_window_shadow_enabled", False)) or not entries_would_be_allowed:
        return []
    shadow = _instance()
    earliest = f"{int(settings.entry_earliest_hour):02d}:{int(settings.entry_earliest_minute):02d}"
    if not shadow.want_scan(now, earliest):
        return []
    from app.engines.trade_selector import find_best_entry

    best = find_best_entry(dict(snapshots or {}), state, trading_limits)
    if best is None:
        return []
    from app.engines.open_setup_guards import validate_open_setup_entry
    from app.engines.open_side_confirmation import open_side_confirmation

    ok, _reason, _meta = validate_open_setup_entry(best, settings=settings, snapshots=snapshots)
    if not ok:
        return []
    blocked, _r, _m = open_side_confirmation(
        best.symbol, best.side, (snapshots or {}).get(best.symbol), settings=settings,
    )
    if blocked:
        return []
    pick = _pick_from_candidate(best)
    pick["withDay"] = _with_day_tag(best.symbol, best.side, (snapshots or {}).get(best.symbol), settings)
    if shadow.p.with_day_only and not pick["withDay"]["passes"]:
        return shadow.note_not_with_day(now, pick)
    return shadow.note_pick(now, pick)


def _with_day_tag(symbol: Any, side: Any, snap: Any, settings: Any) -> dict[str, Any]:
    """Live with-the-day rule read for the pick (fails open like the live gate when unknown)."""
    min_pos = float(getattr(settings, "index_with_day_entry_min_position", 0.70) or 0.0)
    read = None
    if snap is not None:
        try:
            from app.engines.index_lift_turn_guards import index_with_day_position

            read = index_with_day_position(str(symbol or ""), side, snap)
        except Exception:  # pragma: no cover - research tag must never break the scan
            read = None
    if read is None:
        return {"positionInDirection": None, "minPosition": min_pos, "passes": True, "known": False}
    pos = float(read["positionInDirection"])
    return {
        "positionInDirection": round(pos, 3),
        "minPosition": min_pos,
        "passes": pos + 1e-9 >= min_pos,
        "known": True,
        "spot": read["spot"],
        "dayHigh": read["dayHigh"],
        "dayLow": read["dayLow"],
        "dayRangePct": round(float(read["dayRangePct"]), 3),
    }


def observe_tape_batch(now: datetime, contracts: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Called after each archived premium-tape batch: fills and exits the shadow position."""
    from app.config import get_settings

    if not bool(getattr(get_settings(), "early_window_shadow_enabled", False)):
        return []
    return _instance().observe(now, contracts)
