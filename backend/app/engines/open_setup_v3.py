"""Open Setup V3 — RESEARCH / REPLAY ONLY. Never places orders and is not wired to live.

Builds on the V2 primitives (current-session ``IndexTape`` / ``OptionTrack``, fills, charges,
sizing) and adds what the V2 replay showed was missing:

* **Separate lanes**, each testable alone or combined:
  ``early`` (09:16–09:20, causal ticks only) · ``drive`` (the 09:25 drive rule in V3
  execution — the original ``opening_drive_shadow`` B lane is untouched) · ``reversal``
  (V / inverted-V with a hold-time and option-side confirmation) · ``first_lift`` ·
  ``failed_breakout`` · ``pullback`` · ``fresh_base``.
* **One opening decision authority per index** with WAIT as a valid outcome: whipsaw →
  WAIT, lanes disagreeing on side within the conflict window → WAIT, otherwise the
  highest-priority lane's proposal.
* **Shared capital across simultaneous positions**: total open exposure ≤ the per-trade
  cap (₹16.2k of ₹18k), stop risk per position ≤ the risk budget, daily loss stop.
  Unaffordable contracts never reach final ranking (affordability is checked against the
  capital still free at that moment, with the fill price of that moment).
* **Executable exits**: an exit decided on one batch fills at the NEXT batch's price
  (latency), minus spread and slippage. Peaks are only ever the highs seen so far.

Every rule is mirrored CALL/PUT and NIFTY/SENSEX are evaluated independently.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Iterable, Mapping, Optional

from app.engines.open_setup_v2 import (
    CALL,
    IST,
    LOT_SIZE,
    PUT,
    STRIKE_STEP,
    WAIT,
    IndexTape,
    OpenV2Params,
    OptionTrack,
    classify,
    entry_fill,
    exit_fill,
    opening_window,
    round_trip_charges,
)

LANES = ("early", "drive", "reversal", "first_lift", "failed_breakout", "pullback", "fresh_base")
DEFAULT_PRIORITY = ("reversal", "pullback", "failed_breakout", "fresh_base", "first_lift", "drive", "early")


@dataclass(frozen=True)
class OpenV3Params(OpenV2Params):
    lanes: tuple = ("reversal", "pullback", "failed_breakout", "fresh_base", "first_lift")
    priority: tuple = DEFAULT_PRIORITY
    # early lane (09:16–09:20)
    early_start_hm: str = "09:16"
    early_end_hm: str = "09:20"
    early_index_min_pct: float = 0.15
    early_lift_min_pct: float = 8.0
    early_lift_max_pct: float = 20.0
    early_max_crosses: int = 1
    # reversal v3
    rev_hold_seconds: float = 60.0
    rev_option_confirm_pct: float = 8.0
    # first lift (option-led)
    fl_lift_min_pct: float = 6.0
    fl_lift_max_pct: float = 15.0
    fl_low_max_age_seconds: float = 300.0
    fl_index_confirm_pct: float = 0.05
    # failed breakout
    fb_window_seconds: float = 300.0
    # pullback
    pb_drive_min_pct: float = 0.25
    pb_retrace_min: float = 0.30
    pb_retrace_max: float = 0.65
    pb_resume_frac: float = 0.50
    # decision authority
    wait_on_whipsaw: bool = True
    wait_on_conflict: bool = True
    conflict_window_seconds: float = 120.0
    # portfolio / risk (mandatory)
    shared_capital: bool = True
    max_open_positions: int = 2
    daily_loss_stop_inr: float = 6300.0
    # exits
    exit_latency_batches: int = 1
    breakeven_after_pct: float = 0.0  # 0 = off
    # filters
    expansion_filter: bool = True


@dataclass
class Proposal:
    lane: str
    side: str
    label: str
    invalidation: Optional[float]
    invalidation_kind: str = "index"
    key: Optional[str] = None
    detail: Optional[dict] = None


def _num(v: Any) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


class OpenSetupV3:
    def __init__(self, params: Optional[OpenV3Params] = None) -> None:
        self.p = params or OpenV3Params()
        for lane in self.p.lanes:
            if lane not in LANES:
                raise ValueError(f"unknown lane {lane!r}")
        self._day: Optional[str] = None
        self._last_ts = 0.0
        self._reset()

    def _reset(self) -> None:
        self._index: dict[str, IndexTape] = {}
        self._opt: dict[str, OptionTrack] = {}
        self._pos: dict[str, dict] = {}
        self._pending: dict[str, dict] = {}
        self._exit_pending: dict[str, str] = {}
        self._trades: dict[str, int] = {}
        self._last_entry_dir: dict[str, str] = {}
        self._cool: dict[tuple, float] = {}
        self._seen_side: dict[tuple, float] = {}
        self._rev_since: dict[tuple, float] = {}
        self._drive_done: set[str] = set()
        self._break: dict[tuple, tuple] = {}
        self._realized = 0.0

    # ------------------------------------------------------------ helpers
    def _itm(self, sym: str, side: str, spot: float, strike: float) -> float:
        step = STRIKE_STEP.get(sym, 50.0)
        return ((spot - strike) if side == CALL else (strike - spot)) / step

    def _band(self, rows, sym, side, spot):
        p = self.p
        return [c for c in rows if str(c.get("symbol") or "").upper() == sym and str(c.get("side") or "").upper() == side
                and p.itm_min_steps <= self._itm(sym, side, spot, _num(c.get("strike"))) <= p.itm_max_steps]

    def _free_capital(self) -> float:
        cap = self.p.capital_inr * self.p.per_trade_frac
        if not self.p.shared_capital:
            return cap
        return cap - sum(pos["entryFill"] * pos["qty"] for pos in self._pos.values())

    def _size(self, sym: str, fill: float) -> tuple[int, float, str]:
        p = self.p
        lot = LOT_SIZE.get(sym, 65)
        free = self._free_capital()
        lots = int(free // (fill * lot)) if fill > 0 else 0
        if lots <= 0:
            return 0, 0.0, f"unaffordable_with_free_capital:{fill * lot:.0f}>{free:.0f}"
        stop = max(p.stop_floor_points, min(p.stop_cap_points, p.stop_frac * fill))
        risk_lots = int(p.risk_budget_inr // (stop * lot))
        if risk_lots >= 1:
            return min(lots, risk_lots), stop, "ok"
        tight = p.risk_budget_inr / lot
        if tight < p.stop_floor_points:
            return 0, 0.0, f"risk_over_budget:{stop * lot:.0f}>{p.risk_budget_inr:.0f}"
        return 1, tight, "ok_stop_tightened_to_budget"

    def _check(self, c, sym, side, spot, t, hm, oi_max) -> tuple[bool, str, dict]:
        p = self.p
        prem = _num(c.get("premium"))
        key = str(c.get("key") or "")
        meta = {"key": key, "premium": prem, "itmSteps": round(self._itm(sym, side, spot, _num(c.get("strike"))), 2)}
        if prem < p.premium_min:
            return False, "premium_below_min", meta
        tr = self._opt.get(key)
        if tr is None:
            return False, "no_session_history", meta
        if t - tr.last_change_ts > p.max_quote_age_seconds:
            return False, "stale_quote", meta
        oi = _num(c.get("oi"))
        if oi_max > 0 and oi < p.min_oi_frac * oi_max:
            return False, "illiquid_oi", meta
        ext = (prem / tr.low - 1.0) * 100.0 if tr.low > 0 else 0.0
        meta["extPct"] = round(ext, 1)
        if p.expansion_filter and ext > p.max_premium_ext_pct:
            return False, "premium_already_expanded", meta
        recent = [(ts, px) for ts, px in tr.pts if ts >= t - p.fade_lookback_seconds]
        if recent:
            hi_ts, hi = max(recent, key=lambda x: x[1])
            if prem <= hi * (1 - p.fade_from_high_pct / 100.0):
                low_after = min(px for ts, px in recent if ts >= hi_ts)
                if prem < low_after * (1 + p.fade_lift_off_low_pct / 100.0):
                    return False, "premium_fading", meta
        lots, stop, why = self._size(sym, entry_fill(prem, hm, p))
        if lots <= 0:
            return False, why, meta  # unaffordable never reaches ranking
        meta.update({"lots": lots, "stopPoints": round(stop, 2)})
        return True, "ok", meta

    def _ranked(self, sym, side, spot, t, hm, rows, prefer: Optional[str] = None):
        band = self._band(rows, sym, side, spot)
        oi_max = max((_num(c.get("oi")) for c in band), default=0.0)
        ok, rej = [], []
        for c in band:
            good, why, meta = self._check(c, sym, side, spot, t, hm, oi_max)
            (ok if good else rej).append({**meta, "reason": why})
        tgt = self.p.itm_target_steps
        ok.sort(key=lambda m: (m["key"] != prefer, abs(m["itmSteps"] - tgt), m.get("extPct", 0.0)))
        return ok, rej

    def _crosses(self, tape: IndexTape, since: float) -> int:
        band = tape.open * self.p.whipsaw_cross_band_pct / 100.0
        n, state = 0, 0
        for ts, px in tape.pts:
            if ts < since:
                continue
            s = 1 if px > tape.open + band else (-1 if px < tape.open - band else 0)
            if s and state and s != state:
                n += 1
            if s:
                state = s
        return n

    def _best_option(self, rows, sym, side, spot):
        band = self._band(rows, sym, side, spot)
        if not band:
            return None
        return min(band, key=lambda c: abs(self._itm(sym, side, spot, _num(c.get("strike"))) - self.p.itm_target_steps))

    # ------------------------------------------------------------ lanes
    def _lane_early(self, sym, tape, t, hm, rows) -> Optional[Proposal]:
        p = self.p
        if not (p.early_start_hm <= hm < p.early_end_hm):
            return None
        mv = tape.pct(tape.last)
        side = CALL if mv >= p.early_index_min_pct else (PUT if mv <= -p.early_index_min_pct else None)
        if side is None or self._crosses(tape, tape.open_ts) > p.early_max_crosses:
            return None
        c = self._best_option(rows, sym, side, tape.last)
        tr = self._opt.get(str(c.get("key"))) if c else None
        if tr is None or tr.low <= 0:
            return None
        lift = (_num(c.get("premium")) / tr.low - 1) * 100
        if not (p.early_lift_min_pct <= lift <= p.early_lift_max_pct):
            return None
        return Proposal("early", side, "EARLY_DRIVE", tape.open, key=str(c.get("key")), detail={"liftPct": round(lift, 1)})

    def _lane_drive(self, sym, tape, t, hm, rows) -> Optional[Proposal]:
        p = self.p
        if hm < p.drive_hm or sym in self._drive_done:
            return None
        self._drive_done.add(sym)
        mv = tape.pct(tape.last)
        if mv >= p.drive_min_pct:
            return Proposal("drive", CALL, "BULL_DRIVE", tape.open)
        if mv <= -p.drive_min_pct:
            return Proposal("drive", PUT, "BEAR_DRIVE", tape.open)
        return None

    def _lane_reversal(self, sym, tape, t, hm, rows) -> Optional[Proposal]:
        p = self.p
        cls = classify(tape, t, hm, p, only="reversal")
        for side in (CALL, PUT):
            k = (sym, side)
            if cls.direction != side:
                self._rev_since.pop(k, None)
        if cls.direction == WAIT:
            return None
        side = cls.direction
        since = self._rev_since.setdefault((sym, side), t)
        if t - since < p.rev_hold_seconds:
            return None
        # option-side confirmation: the side's option is lifting off its post-extreme low
        ext_ts = tape.lo_ts if side == CALL else tape.hi_ts
        c = self._best_option(rows, sym, side, tape.last)
        tr = self._opt.get(str(c.get("key"))) if c else None
        if tr is None:
            return None
        post = [px for ts, px in tr.pts if ts >= ext_ts]
        if not post or _num(c.get("premium")) < min(post) * (1 + p.rev_option_confirm_pct / 100.0):
            return None
        return Proposal("reversal", side, cls.label, cls.invalidation, detail=cls.detail)

    def _lane_first_lift(self, sym, tape, t, hm, rows) -> Optional[Proposal]:
        p = self.p
        best = None
        for side in (CALL, PUT):
            for c in self._band(rows, sym, side, tape.last):
                key = str(c.get("key"))
                tr = self._opt.get(key)
                if tr is None or tr.low <= 0 or t - tr.low_ts > p.fl_low_max_age_seconds or tr.low_ts <= tape.open_ts:
                    continue
                cur = _num(c.get("premium"))
                lift = (cur / tr.low - 1) * 100
                if not (p.fl_lift_min_pct <= lift <= p.fl_lift_max_pct):
                    continue
                last60 = [px for ts, px in tr.pts if ts >= t - 60]
                if last60 and cur < max(last60):
                    continue
                idx0 = next((px for ts, px in tape.pts if ts >= tr.low_ts), None)
                if not idx0:
                    continue
                im = (tape.last / idx0 - 1) * 100
                if (side == CALL and im < p.fl_index_confirm_pct) or (side == PUT and im > -p.fl_index_confirm_pct):
                    continue
                if best is None or lift < best[0]:
                    best = (lift, Proposal("first_lift", side, "FIRST_LIFT", tr.low, "premium", key, {"liftPct": round(lift, 1)}))
        return best[1] if best else None

    def _lane_fresh_base(self, sym, tape, t, hm, rows) -> Optional[Proposal]:
        p = self.p
        for side in (CALL, PUT):
            for c in self._band(rows, sym, side, tape.last):
                key = str(c.get("key"))
                tr = self._opt.get(key)
                if tr is None:
                    continue
                base = [(ts, px) for ts, px in tr.pts if t - 90 - p.ftv_base_seconds <= ts <= t - 30]
                if len(base) < 3 or base[0][0] < tape.open_ts:
                    continue
                b_hi, b_lo = max(px for _, px in base), min(px for _, px in base)
                if b_lo <= 0 or (b_hi / b_lo - 1) * 100 > p.ftv_base_max_range_pct:
                    continue
                cur = _num(c.get("premium"))
                lift = (cur / b_lo - 1) * 100
                if cur <= b_hi or not (p.ftv_lift_min_pct <= lift <= p.ftv_lift_max_pct):
                    continue
                idx0 = next((px for ts, px in tape.pts if ts >= base[0][0]), None)
                if not idx0:
                    continue
                im = (tape.last / idx0 - 1) * 100
                if (side == CALL and im < p.ftv_index_confirm_pct) or (side == PUT and im > -p.ftv_index_confirm_pct):
                    continue
                return Proposal("fresh_base", side, "FRESH_LOCAL_BASE", b_lo, "premium", key, {"liftPct": round(lift, 1)})
        return None

    def _lane_failed_breakout(self, sym, tape, t, hm, rows) -> Optional[Proposal]:
        p = self.p
        if not tape.orb_done:
            return None
        buf = p.orb_buffer_pct / 100.0
        cur = tape.last
        mid = (tape.orb_hi + tape.orb_lo) / 2
        if cur > tape.orb_hi * (1 + buf):
            hi = max(self._break.get((sym, "up"), (t, cur))[1], cur)
            self._break[(sym, "up")] = (self._break.get((sym, "up"), (t, cur))[0], hi)
        if cur < tape.orb_lo * (1 - buf):
            lo = min(self._break.get((sym, "dn"), (t, cur))[1], cur)
            self._break[(sym, "dn")] = (self._break.get((sym, "dn"), (t, cur))[0], lo)
        up = self._break.get((sym, "up"))
        if up and t - up[0] <= p.fb_window_seconds and cur < mid:
            return Proposal("failed_breakout", PUT, "FAILED_BREAKOUT_UP", up[1])
        dn = self._break.get((sym, "dn"))
        if dn and t - dn[0] <= p.fb_window_seconds and cur > mid:
            return Proposal("failed_breakout", CALL, "FAILED_BREAKOUT_DOWN", dn[1])
        return None

    def _lane_pullback(self, sym, tape, t, hm, rows) -> Optional[Proposal]:
        p = self.p
        if hm < p.drive_hm:
            return None
        o, cur = tape.open, tape.last
        up = (tape.hi / o - 1) * 100
        if up >= p.pb_drive_min_pct and tape.hi_ts < t:
            after = [px for ts, px in tape.pts if ts >= tape.hi_ts]
            pb_lo = min(after)
            depth = (tape.hi - pb_lo) / (tape.hi - o)
            if p.pb_retrace_min <= depth <= p.pb_retrace_max and cur >= pb_lo + p.pb_resume_frac * (tape.hi - pb_lo):
                return Proposal("pullback", CALL, "PULLBACK_UP", pb_lo)
        dn = (1 - tape.lo / o) * 100
        if dn >= p.pb_drive_min_pct and tape.lo_ts < t:
            after = [px for ts, px in tape.pts if ts >= tape.lo_ts]
            pb_hi = max(after)
            depth = (pb_hi - tape.lo) / (o - tape.lo)
            if p.pb_retrace_min <= depth <= p.pb_retrace_max and cur <= pb_hi - p.pb_resume_frac * (pb_hi - tape.lo):
                return Proposal("pullback", PUT, "PULLBACK_DOWN", pb_hi)
        return None

    # ------------------------------------------------------------ authority
    def decide(self, sym: str, tape: IndexTape, t: float, hm: str, rows) -> tuple[Optional[Proposal], str]:
        p = self.p
        props = []
        for lane in p.lanes:
            if lane == "early" and hm >= p.early_end_hm:
                continue
            if lane != "early" and hm < p.entry_start_hm:
                continue
            fn = getattr(self, f"_lane_{lane}")
            pr = fn(sym, tape, t, hm, rows)
            if pr is not None:
                props.append(pr)
                self._seen_side[(sym, pr.side)] = t
        if not props:
            return None, "no_setup"
        if p.wait_on_whipsaw and hm >= p.entry_start_hm and classify(tape, t, hm, p).label == "WHIPSAW":
            return None, "wait_whipsaw"
        sides = {pr.side for pr in props}
        if p.wait_on_conflict:
            for side in (CALL, PUT):
                other = PUT if side == CALL else CALL
                if side in sides and t - self._seen_side.get((sym, other), -1e18) <= p.conflict_window_seconds:
                    return None, "wait_side_conflict"
        order = {lane: i for i, lane in enumerate(p.priority)}
        props.sort(key=lambda pr: order.get(pr.lane, 99))
        return props[0], "enter"

    # ------------------------------------------------------------ exits
    def exit_reason(self, pos, ltp, spot, t, hm) -> Optional[str]:
        p = self.p
        e = pos["entryLtp"]
        if ltp <= e - pos["stopPoints"]:
            return "planned_stop"
        inv = pos.get("invalidation")
        if inv is not None:
            if pos.get("invalidationKind") == "premium":
                if ltp < inv:
                    return "structural_invalidation"
            elif spot is not None and ((pos["side"] == CALL and spot < inv) or (pos["side"] == PUT and spot > inv)):
                return "structural_invalidation"
        gain = (pos["peak"] / e - 1) * 100
        if p.breakeven_after_pct > 0 and gain >= p.breakeven_after_pct and ltp <= e:
            return "breakeven"
        if gain >= p.trail_arm_pct:
            span = max(1e-9, p.trail_keep_high_at_pct - p.trail_arm_pct)
            keep = p.trail_keep_low + (p.trail_keep_high - p.trail_keep_low) * min(1.0, (gain - p.trail_arm_pct) / span)
            if ltp <= e + keep * (pos["peak"] - e):
                return "profit_protect"
        if t - pos["entryTs"] >= p.max_hold_seconds:
            return "time_limit"
        if hm >= p.flat_hm:
            return "session_flat"
        return None

    def _close(self, sym, pos, ltp, now, hm, reason) -> dict:
        p = self.p
        px = exit_fill(ltp, hm, p)
        gross = (px - pos["entryFill"]) * pos["qty"]
        ch = round_trip_charges(sym, pos["entryFill"], px, pos["qty"], p)
        net = gross - ch
        self._realized += net
        del self._pos[sym]
        e = pos["entryLtp"]
        return {"event": "EXIT", "symbol": sym, "side": pos["side"], "key": pos["key"], "lane": pos["lane"], "label": pos["label"],
                "entryAt": pos["entryAt"], "exitAt": now.isoformat(), "reason": reason, "entryFill": round(pos["entryFill"], 2),
                "exitFill": round(px, 2), "qty": pos["qty"], "lots": pos["lots"], "stopPoints": round(pos["stopPoints"], 2),
                "grossInr": round(gross, 2), "chargesInr": round(ch, 2), "netInr": round(net, 2),
                "returnPct": round((px / pos["entryFill"] - 1) * 100, 2), "mfePct": round((pos["peak"] / e - 1) * 100, 2),
                "maePct": round((pos["trough"] / e - 1) * 100, 2)}

    # ------------------------------------------------------------ main
    def observe(self, now: datetime, contracts: Iterable[Mapping[str, Any]]) -> list[dict]:
        p = self.p
        cur_dt = now.astimezone(IST) if now.tzinfo else now.replace(tzinfo=IST)
        day = cur_dt.strftime("%Y-%m-%d")
        t = cur_dt.timestamp()
        if day != self._day:
            self._day, self._last_ts = day, 0.0
            self._reset()
        if t <= self._last_ts:
            return []
        self._last_ts = t
        hm = cur_dt.strftime("%H:%M")
        if hm < p.open_hm:
            return []
        if hm >= p.entry_end_hm and not self._pos and not self._pending:
            return []
        rows = [c for c in contracts if _num(c.get("premium")) > 0]
        prices = {str(c.get("key") or ""): _num(c.get("premium")) for c in rows}
        ev: list[dict] = []
        spots: dict[str, float] = {}
        for c in rows:
            sym = str(c.get("symbol") or "").upper()
            if sym and sym not in spots and _num(c.get("spot")) > 0:
                spots[sym] = _num(c.get("spot"))
        for sym, s in spots.items():
            if sym not in self._index:
                self._index[sym] = IndexTape(t, s)
            else:
                self._index[sym].add(t, s, hm, p.orb_end_hm)

        # exits: decided earlier → fill now (latency); then evaluate open positions
        for sym, pos in list(self._pos.items()):
            ltp = prices.get(pos["key"])
            if ltp is None:
                continue
            if sym in self._exit_pending:
                ev.append(self._close(sym, pos, ltp, cur_dt, hm, self._exit_pending.pop(sym)))
                continue
            pos["peak"] = max(pos["peak"], ltp)
            pos["trough"] = min(pos["trough"], ltp)
            reason = self.exit_reason(pos, ltp, spots.get(sym), t, hm)
            if reason:
                if p.exit_latency_batches > 0:
                    self._exit_pending[sym] = reason
                else:
                    ev.append(self._close(sym, pos, ltp, cur_dt, hm, reason))

        if hm < p.entry_end_hm:
            keep = max(p.fade_lookback_seconds, p.ftv_base_seconds + 120.0, p.fl_low_max_age_seconds + 60)
            for c in rows:
                sym, side = str(c.get("symbol") or "").upper(), str(c.get("side") or "").upper()
                sp = spots.get(sym)
                if sp is None or side not in (CALL, PUT):
                    continue
                if not (p.itm_min_steps - 1 <= self._itm(sym, side, sp, _num(c.get("strike"))) <= p.itm_max_steps + 1):
                    continue
                key = str(c.get("key"))
                tr = self._opt.get(key)
                if tr is None:
                    self._opt[key] = OptionTrack(t, _num(c.get("premium")))
                else:
                    tr.add(t, _num(c.get("premium")), keep)

        lane_start = min(p.entry_start_hm, p.early_start_hm) if "early" in p.lanes else p.entry_start_hm
        in_entry = lane_start <= hm < p.entry_end_hm

        # pending entries: revalidate on this batch, fall back down the ranked list
        for sym, pend in list(self._pending.items()):
            del self._pending[sym]
            tape = self._index.get(sym)
            if tape is None or sym in self._pos or not in_entry or t - pend["ts"] > p.pending_max_seconds:
                ev.append({"event": "SKIP", "symbol": sym, "side": pend["side"], "lane": pend["lane"], "reason": "pending_expired"})
                continue
            since = (tape.last / pend["spot"] - 1) * 100
            if (pend["side"] == CALL and since <= -p.ftv_index_confirm_pct) or (pend["side"] == PUT and since >= p.ftv_index_confirm_pct):
                ev.append({"event": "SKIP", "symbol": sym, "side": pend["side"], "lane": pend["lane"], "reason": "revalidate_index_turned"})
                continue
            if self._realized <= -p.daily_loss_stop_inr:
                ev.append({"event": "SKIP", "symbol": sym, "side": pend["side"], "lane": pend["lane"], "reason": "daily_loss_stop"})
                continue
            ok, rej = self._ranked(sym, pend["side"], tape.last, t, hm, rows, prefer=pend.get("key"))
            if not ok:
                ev.append({"event": "SKIP", "symbol": sym, "side": pend["side"], "lane": pend["lane"], "reason": "no_candidate_passed_revalidation",
                           "rejected": [r["reason"] for r in rej][:6]})
                continue
            m = ok[0]
            ltp = prices[m["key"]]
            fill = entry_fill(ltp, hm, p)
            lots, stop, why = self._size(sym, fill)
            if lots <= 0:
                ev.append({"event": "SKIP", "symbol": sym, "side": pend["side"], "lane": pend["lane"], "reason": why})
                continue
            qty = lots * LOT_SIZE.get(sym, 65)
            inv, kind = pend["inv"], pend["kind"]
            if kind == "premium" and m["key"] != pend.get("key"):
                inv, kind = tape.open, "index"
            self._pos[sym] = {"key": m["key"], "side": pend["side"], "lane": pend["lane"], "label": pend["label"],
                              "entryAt": cur_dt.isoformat(), "entryTs": t, "entryLtp": ltp, "entryFill": fill,
                              "lots": lots, "qty": qty, "stopPoints": stop, "peak": ltp, "trough": ltp,
                              "invalidation": inv, "invalidationKind": kind}
            self._trades[sym] = self._trades.get(sym, 0) + 1
            self._last_entry_dir[sym] = pend["side"]
            ev.append({"event": "ENTRY", "symbol": sym, "side": pend["side"], "key": m["key"], "lane": pend["lane"], "label": pend["label"],
                       "window": opening_window(hm), "signalAt": pend["at"], "entryAt": cur_dt.isoformat(), "entryFill": round(fill, 2),
                       "lots": lots, "qty": qty, "stopPoints": round(stop, 2), "fallbackRank": 0 if m["key"] == pend.get("key") or not pend.get("key") else 1,
                       "freeCapitalAfter": round(self._free_capital(), 0)})

        if not in_entry:
            return ev
        for sym, tape in self._index.items():
            prop, why = self.decide(sym, tape, t, hm, rows)
            if prop is None:
                if why != "no_setup":
                    ev.append({"event": "DECISION", "symbol": sym, "action": "WAIT", "reason": why, "at": cur_dt.isoformat()})
                continue
            side = prop.side
            if sym in self._pos or sym in self._pending:
                continue
            if self._trades.get(sym, 0) >= p.max_trades_per_index or self._last_entry_dir.get(sym) == side:
                continue
            if len(self._pos) >= p.max_open_positions or self._cool.get((sym, side), 0) > t:
                continue
            self._cool[(sym, side)] = t + p.signal_cooldown_seconds
            ok, rej = self._ranked(sym, side, tape.last, t, hm, rows, prefer=prop.key)
            ev.append({"event": "SIGNAL", "symbol": sym, "side": side, "lane": prop.lane, "label": prop.label,
                       "window": opening_window(hm), "at": cur_dt.isoformat(), "indexPct": round(tape.pct(tape.last), 3),
                       "candidates": [m["key"] for m in ok[:4]], "rejected": [r["reason"] for r in rej][:6]})
            if not ok:
                ev.append({"event": "SKIP", "symbol": sym, "side": side, "lane": prop.lane, "reason": "no_eligible_candidate"})
                continue
            self._pending[sym] = {"side": side, "lane": prop.lane, "label": prop.label, "ts": t, "at": cur_dt.isoformat(),
                                  "spot": tape.last, "inv": prop.invalidation, "kind": prop.invalidation_kind,
                                  "key": prop.key if prop.key and any(m["key"] == prop.key for m in ok) else ok[0]["key"]}
        return ev
