"""Entry against the index's day move, low in the day range — SHADOW ONLY.

Dec 14 NIFTY 25750 CE: bought 13:37 with NIFTY −0.53 % on the day and only 35 % up from the
day low (lower third of the range). The index-extreme guard (#1069) only blocks the bottom
20 %, so it let the CALL through; the stop hit 20 min later (−Rs 1,898).

Tape study (257 picks passing current rules, Nov 02–Dec 11, one trade at a time, Rs 20k):
skipping picks where the index is already >= 0.3 % against the trade since the open AND in
the worst 50 % of its day range took the book from +Rs 67.5k to +Rs 77.9k (both halves
better, 4 days better / 1 worse) — but it touches only ~8–13 picks in 28 sessions, far too
few to change live entries. This module collects forward evidence.

For every real trade, read the index the way the live guard does
(``index_tick_helpers.resolve_index_session``: today's open / high / low / last):

* ``indexMovePct``  — index move since the open, signed WITH the trade
  (CALL: up is +, PUT mirror: down is +).
* ``positionPct``   — where the index sits in today's range, from the extreme AGAINST the
  trade (CALL: 0 = day low, 100 = day high; PUT mirror: 0 = day high, 100 = day low).
* ``wouldSkip``     — indexMovePct <= −0.3 and positionPct < 50.

Skipping a trade means Rs 0 instead of the real result, so ``deltaInr`` = −actual INR when the
rule would skip, else 0. One AGAINST_TREND_SHADOW row per trade once it has closed. Never
places orders and never writes trading state.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable, Iterable, Mapping, Optional
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")


@dataclass(frozen=True)
class AgainstTrendParams:
    min_against_pct: float = 0.3
    max_position_pct: float = 50.0
    # A trade first seen this long after its open (e.g. after a restart) is not scored:
    # the index has moved on and the reading would not be what the rule saw at entry.
    max_first_seen_lag_seconds: float = 180.0


def _num(v: Any) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def _aware(ts: Any) -> Optional[datetime]:
    if isinstance(ts, datetime):
        return ts if ts.tzinfo else ts.replace(tzinfo=IST)
    try:
        dt = datetime.fromisoformat(str(ts))
    except (TypeError, ValueError):
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=IST)


def _side(v: Any) -> str:
    return str(getattr(v, "value", v) or "").upper()


def trade_view(trade: Any) -> dict[str, Any]:
    """Plain-dict view of a PaperTrade (or dict) with only the fields this module reads."""
    get = trade.get if isinstance(trade, Mapping) else (lambda k, d=None: getattr(trade, k, d))
    return {
        "id": str(get("id") or ""),
        "symbol": str(get("symbol") or "").upper(),
        "side": _side(get("side")),
        "strike": _num(get("strike")),
        "entryPremium": _num(get("entryPremium")),
        "lots": int(_num(get("lots")) or 1),
        "openedAt": get("openedAt"),
        "closedAt": get("closedAt"),
        "exitReason": get("exitReason"),
        "pnlPoints": _num(get("pnlPoints")),
        "pnlInr": _num(get("pnlInr")),
    }


def evaluate(
    side: str,
    session: Mapping[str, Any],
    params: Optional[AgainstTrendParams] = None,
) -> dict[str, Any]:
    """Score one entry against today's index open / high / low / last (CALL and PUT mirrored)."""
    p = params or AgainstTrendParams()
    side = _side(side)
    day_open = _num(session.get("open"))
    hi = _num(session.get("hi"))
    lo = _num(session.get("lo"))
    spot = _num(session.get("last"))
    out: dict[str, Any] = {
        "index": {
            "open": round(day_open, 2), "high": round(hi, 2),
            "low": round(lo, 2), "spot": round(spot, 2),
        },
        "indexMovePct": None, "positionPct": None, "wouldSkip": False,
        "notEligibleReason": None,
    }
    if side not in ("CALL", "PUT"):
        out["notEligibleReason"] = "unknown_side"
        return out
    if day_open <= 0 or spot <= 0 or hi <= lo:
        out["notEligibleReason"] = "no_index_session"
        return out
    sign = 1.0 if side == "CALL" else -1.0
    move = sign * (spot / day_open - 1) * 100
    pos = (spot - lo) / (hi - lo) * 100 if side == "CALL" else (hi - spot) / (hi - lo) * 100
    out["indexMovePct"] = round(move, 3)
    out["positionPct"] = round(pos, 1)
    out["wouldSkip"] = move <= -p.min_against_pct and pos < p.max_position_pct
    return out


SessionReader = Callable[[str], Optional[Mapping[str, Any]]]


class AgainstTrendShadow:
    """Feed the bot's trades plus an index-session reader; returns AGAINST_TREND_SHADOW rows."""

    def __init__(self, params: Optional[AgainstTrendParams] = None) -> None:
        self.p = params or AgainstTrendParams()
        self._day: Optional[str] = None
        self._tracked: dict[str, dict[str, Any]] = {}
        self._done: set[str] = set()

    def observe(
        self,
        now: datetime,
        session_for: SessionReader,
        open_trades: Iterable[Mapping[str, Any]] = (),
        closed_trades: Iterable[Mapping[str, Any]] = (),
    ) -> list[dict[str, Any]]:
        current = now.astimezone(IST) if now.tzinfo else now.replace(tzinfo=IST)
        day = current.strftime("%Y-%m-%d")
        if day != self._day:
            self._day = day
            self._tracked = {}
            self._done = set()
        closed_trades = list(closed_trades)

        for tr in list(open_trades) + closed_trades:
            tid = str(tr.get("id") or "")
            if not tid or tid in self._tracked or tid in self._done:
                continue
            opened = _aware(tr.get("openedAt"))
            if opened is None or opened.strftime("%Y-%m-%d") != day or opened > current:
                continue
            self._tracked[tid] = self._start(tr, opened, current, session_for)

        events: list[dict[str, Any]] = []
        for tr in closed_trades:
            tid = str(tr.get("id") or "")
            st = self._tracked.get(tid)
            if st is None or not tr.get("closedAt"):
                continue
            closed = _aware(tr.get("closedAt"))
            st["actual"] = {
                "reason": tr.get("exitReason"),
                "at": closed.isoformat() if closed else None,
                "pts": round(_num(tr.get("pnlPoints")), 2),
                "inr": round(_num(tr.get("pnlInr")), 2),
            }
            events.append(self._row(self._tracked.pop(tid)))
            self._done.add(tid)
        return events

    def _start(
        self,
        tr: Mapping[str, Any],
        opened: datetime,
        current: datetime,
        session_for: SessionReader,
    ) -> dict[str, Any]:
        lag = (current - opened).total_seconds()
        st: dict[str, Any] = {
            "tradeId": str(tr.get("id")),
            "key": f"{tr.get('symbol')}:{_side(tr.get('side'))}:{int(_num(tr.get('strike')))}",
            "symbol": str(tr.get("symbol") or "").upper(),
            "side": _side(tr.get("side")),
            "openedAt": opened.isoformat(),
            "scoredAt": current.isoformat(),
            "entryPremium": _num(tr.get("entryPremium")),
            "lots": int(_num(tr.get("lots")) or 1),
            "actual": None,
        }
        if lag > self.p.max_first_seen_lag_seconds:
            st.update({
                "index": None, "indexMovePct": None, "positionPct": None,
                "wouldSkip": False, "notEligibleReason": "seen_late",
            })
            return st
        try:
            session = session_for(st["symbol"]) or {}
        except Exception:  # shadow research must never disturb the live loop
            session = {}
        st.update(evaluate(st["side"], session, self.p))
        return st

    @staticmethod
    def _row(st: Mapping[str, Any]) -> dict[str, Any]:
        actual_inr = _num((st.get("actual") or {}).get("inr"))
        return {
            "event": "AGAINST_TREND_SHADOW", "lane": "against_trend",
            "tradeId": st["tradeId"], "key": st["key"], "side": st["side"],
            "openedAt": st["openedAt"], "scoredAt": st["scoredAt"],
            "entryPremium": st["entryPremium"], "lots": st["lots"],
            "index": st.get("index"),
            "indexMovePct": st.get("indexMovePct"), "positionPct": st.get("positionPct"),
            "eligible": st.get("notEligibleReason") is None,
            "notEligibleReason": st.get("notEligibleReason"),
            "wouldSkip": bool(st.get("wouldSkip")),
            "actual": st.get("actual"),
            "deltaInr": round(-actual_inr, 2) if st.get("wouldSkip") else 0.0,
        }


def summarize(events: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    rows: list[Mapping[str, Any]] = []
    seen: set[str] = set()
    for e in events:  # first row per trade
        if e.get("event") != "AGAINST_TREND_SHADOW" or str(e.get("tradeId")) in seen:
            continue
        seen.add(str(e.get("tradeId")))
        rows.append(e)
    scored = [r for r in rows if r.get("eligible")]
    skip = [r for r in scored if r.get("wouldSkip")]
    not_elig: dict[str, int] = {}
    for r in rows:
        if not r.get("eligible"):
            k = str(r.get("notEligibleReason"))
            not_elig[k] = not_elig.get(k, 0) + 1
    return {
        "trades": len(rows),
        "scored": len(scored),
        "wouldSkip": len(skip),
        "wouldSkipCall": sum(1 for r in skip if r.get("side") == "CALL"),
        "wouldSkipPut": sum(1 for r in skip if r.get("side") == "PUT"),
        "skippedActualInr": round(sum(_num((r.get("actual") or {}).get("inr")) for r in skip), 2),
        "deltaInr": round(sum(_num(r.get("deltaInr")) for r in scored), 2),
        "better": sum(1 for r in skip if _num(r.get("deltaInr")) > 0.5),
        "worse": sum(1 for r in skip if _num(r.get("deltaInr")) < -0.5),
        "notEligible": dict(sorted(not_elig.items())),
    }


def params_summary() -> dict[str, Any]:
    from app.config import get_settings

    p = AgainstTrendParams()
    return {
        "enabled": bool(getattr(get_settings(), "against_trend_shadow_enabled", False)),
        "shadowOnly": True,
        "minAgainstPct": p.min_against_pct,
        "maxPositionPct": p.max_position_pct,
        "rule": "skip if index >= 0.3% against the trade since open AND in the worst 50% "
                "of today's range (CALL and PUT mirrored)",
    }


# ----------------------------------------------------------------- live wiring
_live: Optional[AgainstTrendShadow] = None


def observe_tape_batch(now: datetime, snapshots: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Called after each archived premium-tape batch. Reads trader state; never writes it."""
    global _live
    from app.config import get_settings

    if not bool(getattr(get_settings(), "against_trend_shadow_enabled", False)):
        return []
    from app.engines.auto_trader import get_state
    from app.engines.index_tick_helpers import resolve_index_session

    def session_for(symbol: str) -> Mapping[str, Any]:
        return resolve_index_session(symbol, (snapshots or {}).get(symbol))

    state = get_state()
    open_trades = [trade_view(t) for t in list(state.openPaperTrades or [])]
    closed = [trade_view(t) for t in list(state.closedPaperTrades or [])]
    if _live is None:
        _live = AgainstTrendShadow()
    return _live.observe(now, session_for, open_trades, closed)
