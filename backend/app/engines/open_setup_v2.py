"""Open Setup V2 — SHADOW / REPLAY ONLY. Never places orders.

The live open book stays disabled (``open_setup_policy.OPEN_SETUP_POLICY_ID`` =
2026-11-open-off; live entries start 10:00). This module is the research engine for a
possible future opening book. It is pure: the offline replay
(``scripts/open_setup_v2_replay.py``) and the live shadow hook (``observe_tape_batch``)
run exactly the same code on the same premium-tape batches.

What it does, per index (NIFTY and SENSEX independently), using ONLY current-session data
(state resets on every new date, the opening price is the first spot at/after 09:15:00,
pre-open prints are ignored, out-of-order batches are dropped):

1. **Opening windows** (IST): 09:15–09:20 observation · 09:20–09:25 early setup ·
   09:25–09:35 primary · 09:35–09:45 continuation/exhaustion · 09:45–10:00 transition.
   Opening classification is separate from the normal-session classifiers.
2. **Classifier** (symmetric CALL/PUT): whipsaw (WAIT) · V-reversal / inverted-V ·
   flat-then-vertical up/down · bullish / bearish drive · opening-range break.
   No fixed directional lock: every batch re-classifies; fresh reversal evidence can flip
   the direction, and the open position's structural level exits it.
3. **Candidates — filter BEFORE ranking**: affordability (one lot within the per-trade
   capital), risk (stop × lot size within the risk budget — the stop may be tightened to
   fit, never widened; no rank-1 override), liquidity (open interest vs peers), quote
   freshness, premium not already expanded (≤ max % above its session low), not fading
   (lift-confirm mirror). Then rank.
4. **Revalidate on the next batch** (immediately before the simulated entry): direction
   must still hold; the ranked candidates are re-checked in order and the first that still
   passes is entered (the leader failing does not stop the next one).
5. **One exit authority**, fixed precedence: planned stop → structural invalidation →
   adaptive profit protection → time limit → session flat. Peaks update on every price
   the module sees for the open contract (tape batch or ``on_tick``), independent of any
   candidate list.

Strategies (``params.strategy``): ``drive925`` · ``orb`` · ``ftv`` (fresh local-base
flat-then-vertical on the option itself, index-confirmed) · ``reversal`` · ``adaptive``
(combined classifier). Costs: spread (wider in the observation window), slippage,
brokerage and Indian option charges.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, fields
from datetime import datetime
from typing import Any, Iterable, Mapping, Optional
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")
STRIKE_STEP = {"NIFTY": 50.0, "SENSEX": 100.0, "BANKNIFTY": 100.0}
LOT_SIZE = {"NIFTY": 65, "SENSEX": 20, "BANKNIFTY": 30}
STRATEGIES = ("drive925", "orb", "ftv", "reversal", "adaptive")
OPENING_WINDOWS = (
    ("09:15", "09:20", "observation"),
    ("09:20", "09:25", "early_setup"),
    ("09:25", "09:35", "primary"),
    ("09:35", "09:45", "continuation"),
    ("09:45", "10:00", "transition"),
)
CALL, PUT, WAIT = "CALL", "PUT", "WAIT"


def opening_window(hm: str) -> Optional[str]:
    for start, end, name in OPENING_WINDOWS:
        if start <= hm < end:
            return name
    return None


@dataclass(frozen=True)
class OpenV2Params:
    strategy: str = "adaptive"
    open_hm: str = "09:15"
    entry_start_hm: str = "09:20"
    entry_end_hm: str = "10:00"
    # index structure (percent of the session open)
    drive_hm: str = "09:25"
    drive_min_pct: float = 0.25
    drive_range_position: float = 0.60
    orb_end_hm: str = "09:20"
    orb_buffer_pct: float = 0.03
    reversal_min_leg_pct: float = 0.20
    reversal_retrace_frac: float = 0.50
    reversal_momentum_seconds: float = 120.0
    flat_min_seconds: float = 240.0
    flat_max_range_pct: float = 0.12
    vertical_max_seconds: float = 180.0
    vertical_min_pct: float = 0.15
    whipsaw_lookback_seconds: float = 600.0
    whipsaw_min_crosses: int = 3
    whipsaw_cross_band_pct: float = 0.03
    whipsaw_max_net_pct: float = 0.10
    # option candidates
    itm_min_steps: float = -1.0
    itm_max_steps: float = 1.5
    itm_target_steps: float = 0.4
    premium_min: float = 30.0
    max_premium_ext_pct: float = 35.0
    ftv_base_seconds: float = 120.0
    ftv_base_max_range_pct: float = 8.0
    ftv_lift_min_pct: float = 6.0
    ftv_lift_max_pct: float = 25.0
    ftv_index_confirm_pct: float = 0.05
    fade_from_high_pct: float = 10.0
    fade_lift_off_low_pct: float = 12.0
    fade_lookback_seconds: float = 300.0
    min_oi_frac: float = 0.10
    max_quote_age_seconds: float = 30.0
    pending_max_seconds: float = 30.0
    signal_cooldown_seconds: float = 60.0
    # capital / risk — mandatory, never overridden by rank
    capital_inr: float = 18000.0
    per_trade_frac: float = 0.90
    risk_budget_inr: float = 1440.0
    max_trades_per_index: int = 2
    # exits
    stop_frac: float = 0.18
    stop_floor_points: float = 9.0
    stop_cap_points: float = 40.0
    stop_min_hold_seconds: float = 0.0
    trail_arm_pct: float = 15.0
    trail_keep_low: float = 0.50
    trail_keep_high: float = 0.70
    trail_keep_high_at_pct: float = 60.0
    max_hold_seconds: float = 2700.0
    flat_hm: str = "15:15"
    feed_gap_seconds: float = 60.0
    # fills and charges
    slippage_frac: float = 0.005
    half_spread_frac: float = 0.0025
    half_spread_min: float = 0.05
    observation_spread_mult: float = 2.0
    brokerage_per_order: float = 20.0
    stt_sell_frac: float = 0.001
    txn_frac_nse: float = 0.0003503
    txn_frac_bse: float = 0.000325
    stamp_buy_frac: float = 0.00003
    sebi_frac: float = 0.000001
    gst_frac: float = 0.18


def params_from_settings(settings: Any) -> OpenV2Params:
    base = OpenV2Params()
    kw: dict[str, Any] = {}
    for f in fields(base):
        attr = f"open_setup_v2_shadow_{f.name}"
        if hasattr(settings, attr):
            kw[f.name] = type(getattr(base, f.name))(getattr(settings, attr))
    return OpenV2Params(**{**base.__dict__, **kw})


def _num(v: Any) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


# ------------------------------------------------------------------ fills and charges
def half_spread(ltp: float, hm: str, p: OpenV2Params) -> float:
    hs = max(p.half_spread_min, p.half_spread_frac * ltp)
    if opening_window(hm) == "observation":
        hs *= p.observation_spread_mult
    return hs


def entry_fill(ltp: float, hm: str, p: OpenV2Params) -> float:
    return ltp + half_spread(ltp, hm, p) + p.slippage_frac * ltp


def exit_fill(ltp: float, hm: str, p: OpenV2Params) -> float:
    return max(0.05, ltp - half_spread(ltp, hm, p) - p.slippage_frac * ltp)


def round_trip_charges(symbol: str, entry_px: float, exit_px: float, qty: int, p: OpenV2Params) -> float:
    buy, sell = entry_px * qty, exit_px * qty
    brokerage = 2.0 * p.brokerage_per_order
    txn = (buy + sell) * (p.txn_frac_bse if symbol == "SENSEX" else p.txn_frac_nse)
    sebi = (buy + sell) * p.sebi_frac
    return brokerage + txn + sebi + sell * p.stt_sell_frac + buy * p.stamp_buy_frac + p.gst_frac * (brokerage + txn + sebi)


def size_position(symbol: str, entry_px: float, p: OpenV2Params) -> tuple[int, float, str]:
    """(lots, stop_points, reason). lots == 0 → rejected; the reason names the limit."""
    lot = LOT_SIZE.get(symbol, 65)
    budget = p.capital_inr * p.per_trade_frac
    lots = int(budget // (entry_px * lot)) if entry_px > 0 else 0
    if lots <= 0:
        return 0, 0.0, f"unaffordable_one_lot:{entry_px * lot:.0f}>{budget:.0f}"
    stop = max(p.stop_floor_points, min(p.stop_cap_points, p.stop_frac * entry_px))
    risk_lots = int(p.risk_budget_inr // (stop * lot))
    if risk_lots >= 1:
        return min(lots, risk_lots), stop, "ok"
    tightened = p.risk_budget_inr / lot
    if tightened < p.stop_floor_points:
        return 0, 0.0, f"risk_over_budget:{stop * lot:.0f}>{p.risk_budget_inr:.0f}"
    return 1, tightened, "ok_stop_tightened_to_budget"


# ------------------------------------------------------------------ index state
class IndexTape:
    """Current-session spot path for one index (no prior-session data ever enters)."""

    def __init__(self, ts: float, px: float) -> None:
        self.open = px
        self.open_ts = ts
        self.pts: deque[tuple[float, float]] = deque(maxlen=4000)
        self.hi = self.lo = px
        self.hi_ts = self.lo_ts = ts
        self.orb_hi = self.orb_lo = px
        self.orb_done = False
        self.pts.append((ts, px))

    def add(self, ts: float, px: float, hm: str, orb_end_hm: str) -> None:
        if self.pts and ts <= self.pts[-1][0]:
            return
        self.pts.append((ts, px))
        if px > self.hi:
            self.hi, self.hi_ts = px, ts
        if px < self.lo:
            self.lo, self.lo_ts = px, ts
        if hm < orb_end_hm:
            self.orb_hi, self.orb_lo = max(self.orb_hi, px), min(self.orb_lo, px)
        else:
            self.orb_done = True

    def pct(self, px: float) -> float:
        return (px / self.open - 1.0) * 100.0

    @property
    def last(self) -> float:
        return self.pts[-1][1]

    def window(self, start: float, end: float) -> list[float]:
        return [px for t, px in self.pts if start <= t <= end]


@dataclass
class Classification:
    label: str
    direction: str
    invalidation: Optional[float] = None
    detail: Optional[dict[str, Any]] = None


def classify(tape: IndexTape, t: float, hm: str, p: OpenV2Params, only: Optional[str] = None) -> Classification:
    """Opening classifier on current-session spot. ``only`` restricts to one strategy family."""
    if hm < p.entry_start_hm:
        return Classification("OBSERVE", WAIT)
    cur = tape.last
    o = tape.open

    want = (lambda fam: only is None or only == fam)

    if only is None:  # whipsaw guard belongs to the combined classifier
        recent = [px for ts, px in tape.pts if ts >= t - p.whipsaw_lookback_seconds]
        band = o * p.whipsaw_cross_band_pct / 100.0
        crosses, state = 0, 0
        for px in recent:
            s = 1 if px > o + band else (-1 if px < o - band else 0)
            if s and state and s != state:
                crosses += 1
            if s:
                state = s
        if crosses >= p.whipsaw_min_crosses and abs(tape.pct(cur)) < p.whipsaw_max_net_pct:
            return Classification("WHIPSAW", WAIT, detail={"crosses": crosses})

    if want("reversal"):
        mom = [px for ts, px in tape.pts if t - p.reversal_momentum_seconds <= ts < t]
        # V: a down-leg to the session low, then a retrace with fresh 2-min momentum.
        pre_high = max((px for ts, px in tape.pts if ts <= tape.lo_ts), default=o)
        leg = (pre_high - tape.lo) / o * 100.0
        if (
            tape.lo_ts < t
            and leg >= p.reversal_min_leg_pct
            and (cur - tape.lo) >= p.reversal_retrace_frac * (pre_high - tape.lo)
            and mom
            and cur >= max(mom)
        ):
            return Classification("V_REVERSAL", CALL, tape.lo, {"legPct": round(leg, 3)})
        pre_low = min((px for ts, px in tape.pts if ts <= tape.hi_ts), default=o)
        leg = (tape.hi - pre_low) / o * 100.0
        if (
            tape.hi_ts < t
            and leg >= p.reversal_min_leg_pct
            and (tape.hi - cur) >= p.reversal_retrace_frac * (tape.hi - pre_low)
            and mom
            and cur <= min(mom)
        ):
            return Classification("INVERTED_V", PUT, tape.hi, {"legPct": round(leg, 3)})

    if want("ftv_index"):
        base = tape.window(t - p.vertical_max_seconds - p.flat_min_seconds, t - p.vertical_max_seconds)
        if len(base) >= 3 and (base[0] > 0):
            b_hi, b_lo = max(base), min(base)
            if (b_hi - b_lo) / o * 100.0 <= p.flat_max_range_pct:
                if (cur / b_hi - 1.0) * 100.0 >= p.vertical_min_pct:
                    return Classification("FLAT_THEN_VERTICAL_UP", CALL, b_lo)
                if (1.0 - cur / b_lo) * 100.0 >= p.vertical_min_pct:
                    return Classification("FLAT_THEN_VERTICAL_DOWN", PUT, b_hi)

    if want("drive") and hm >= p.drive_hm:
        move = tape.pct(cur)
        rng = tape.hi - tape.lo
        pos = (cur - tape.lo) / rng if rng > 0 else 0.5
        if move >= p.drive_min_pct and pos >= p.drive_range_position:
            return Classification("BULL_DRIVE", CALL, o, {"drivePct": round(move, 3)})
        if move <= -p.drive_min_pct and pos <= 1.0 - p.drive_range_position:
            return Classification("BEAR_DRIVE", PUT, o, {"drivePct": round(move, 3)})

    if want("orb") and tape.orb_done:
        mid = (tape.orb_hi + tape.orb_lo) / 2.0
        if cur > tape.orb_hi * (1 + p.orb_buffer_pct / 100.0):
            return Classification("ORB_UP", CALL, mid)
        if cur < tape.orb_lo * (1 - p.orb_buffer_pct / 100.0):
            return Classification("ORB_DOWN", PUT, mid)

    return Classification("NONE", WAIT)


# ------------------------------------------------------------------ option state
class OptionTrack:
    __slots__ = ("pts", "low", "low_ts", "last", "last_change_ts")

    def __init__(self, ts: float, px: float) -> None:
        self.pts: deque[tuple[float, float]] = deque()
        self.low, self.low_ts = px, ts
        self.last, self.last_change_ts = px, ts
        self.pts.append((ts, px))

    def add(self, ts: float, px: float, keep_seconds: float) -> None:
        if px != self.last:
            self.last_change_ts = ts
        self.last = px
        self.pts.append((ts, px))
        while self.pts and self.pts[0][0] < ts - keep_seconds:
            self.pts.popleft()
        if px < self.low:
            self.low, self.low_ts = px, ts


class OpenSetupV2:
    """Feed tape batches in time order; returns events (SIGNAL/SKIP/ENTRY/EXIT/...)."""

    def __init__(self, params: Optional[OpenV2Params] = None) -> None:
        self.p = params or OpenV2Params()
        if self.p.strategy not in STRATEGIES:
            raise ValueError(f"unknown strategy {self.p.strategy!r}")
        self._day: Optional[str] = None
        self._last_ts: float = 0.0
        self._reset()

    def _reset(self) -> None:
        self._index: dict[str, IndexTape] = {}
        self._opt: dict[str, OptionTrack] = {}
        self._pos: dict[str, dict[str, Any]] = {}  # by symbol
        self._pending: dict[str, dict[str, Any]] = {}  # by symbol
        self._trades: dict[str, int] = {}
        self._label: dict[str, str] = {}
        self._last_signal_dir: dict[str, str] = {}
        self._last_entry_dir: dict[str, str] = {}
        self._cool: dict[tuple[str, str], float] = {}

    # ---------------------------------------------------------------- helpers
    def _itm_steps(self, sym: str, side: str, spot: float, strike: float) -> float:
        step = STRIKE_STEP.get(sym, 50.0)
        return ((spot - strike) if side == CALL else (strike - spot)) / step

    def _strategy_classify(self, sym: str, tape: IndexTape, t: float, hm: str) -> Classification:
        s = self.p.strategy
        if s == "adaptive":
            return classify(tape, t, hm, self.p)
        if s == "reversal":
            return classify(tape, t, hm, self.p, only="reversal")
        if s == "orb":
            return classify(tape, t, hm, self.p, only="orb")
        if s == "drive925":
            # Opening-drive rule: decide once at the first batch at/after drive_hm.
            if hm < self.p.drive_hm or self._label.get(f"{sym}:drive_decided"):
                return Classification("NONE", WAIT)
            self._label[f"{sym}:drive_decided"] = "1"
            move = tape.pct(tape.last)
            if move >= self.p.drive_min_pct:
                return Classification("BULL_DRIVE", CALL, tape.open, {"drivePct": round(move, 3)})
            if move <= -self.p.drive_min_pct:
                return Classification("BEAR_DRIVE", PUT, tape.open, {"drivePct": round(move, 3)})
            return Classification("NONE", WAIT)
        return Classification("NONE", WAIT)  # ftv is option-led (see _ftv_signals)

    def _check_contract(
        self, c: Mapping[str, Any], sym: str, side: str, spot: float, t: float, oi_max: float
    ) -> tuple[bool, str, dict[str, Any]]:
        """Filters applied BEFORE ranking and again at revalidation. (ok, reason, meta)."""
        p = self.p
        prem, strike = _num(c.get("premium")), _num(c.get("strike"))
        key = str(c.get("key") or "")
        meta = {"key": key, "premium": prem}
        if prem < p.premium_min:
            return False, f"premium_below_min:{prem:.1f}<{p.premium_min:.0f}", meta
        itm = self._itm_steps(sym, side, spot, strike)
        meta["itmSteps"] = round(itm, 2)
        if not (p.itm_min_steps <= itm <= p.itm_max_steps):
            return False, f"moneyness_out_of_band:{itm:.2f}", meta
        tr = self._opt.get(key)
        if tr is None:
            return False, "no_session_history", meta
        if t - tr.last_change_ts > p.max_quote_age_seconds:
            return False, f"stale_quote:{t - tr.last_change_ts:.0f}s>{p.max_quote_age_seconds:.0f}s", meta
        oi = _num(c.get("oi"))
        if oi_max > 0 and oi < p.min_oi_frac * oi_max:
            return False, f"illiquid_oi:{oi:.0f}<{p.min_oi_frac * oi_max:.0f}", meta
        ext = (prem / tr.low - 1.0) * 100.0 if tr.low > 0 else 0.0
        meta["extPct"] = round(ext, 1)
        if ext > p.max_premium_ext_pct:
            return False, f"premium_already_expanded:{ext:.1f}%>{p.max_premium_ext_pct:.0f}%", meta
        recent = [(ts, px) for ts, px in tr.pts if ts >= t - p.fade_lookback_seconds]
        if recent:
            hi_ts, hi = max(recent, key=lambda x: x[1])
            if prem <= hi * (1 - p.fade_from_high_pct / 100.0):
                low_after = min(px for ts, px in recent if ts >= hi_ts)
                if prem < low_after * (1 + p.fade_lift_off_low_pct / 100.0):
                    return False, f"premium_fading:{(prem / hi - 1) * 100:.1f}%_off_5m_high", meta
        lots, stop, why = size_position(sym, entry_fill(prem, "10:00", p), p)
        if lots <= 0:
            return False, why, meta
        meta.update({"lots": lots, "stopPoints": round(stop, 2), "sizing": why})
        return True, "ok", meta

    def _ranked(self, sym: str, side: str, spot: float, t: float, rows: list[Mapping[str, Any]]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        same = [c for c in rows if str(c.get("symbol") or "").upper() == sym and str(c.get("side") or "").upper() == side]
        band = [c for c in same if self.p.itm_min_steps <= self._itm_steps(sym, side, spot, _num(c.get("strike"))) <= self.p.itm_max_steps]
        oi_max = max((_num(c.get("oi")) for c in band), default=0.0)
        ok, rejected = [], []
        for c in band:
            good, reason, meta = self._check_contract(c, sym, side, spot, t, oi_max)
            (ok if good else rejected).append({**meta, "reason": reason})
        ok.sort(key=lambda m: (abs(m["itmSteps"] - self.p.itm_target_steps), m.get("extPct", 0.0)))
        return ok, rejected

    def _ftv_signals(self, sym: str, tape: IndexTape, t: float, rows: list[Mapping[str, Any]]) -> list[tuple[str, Classification, str]]:
        """Option-led fresh local base → lift, confirmed by the index in the same direction."""
        p = self.p
        out = []
        spot = tape.last
        for c in rows:
            if str(c.get("symbol") or "").upper() != sym:
                continue
            side = str(c.get("side") or "").upper()
            if side not in (CALL, PUT):
                continue
            itm = self._itm_steps(sym, side, spot, _num(c.get("strike")))
            if not (p.itm_min_steps <= itm <= p.itm_max_steps):
                continue
            key = str(c.get("key") or "")
            tr = self._opt.get(key)
            if tr is None:
                continue
            base = [(ts, px) for ts, px in tr.pts if t - 90 - p.ftv_base_seconds <= ts <= t - 30]
            if len(base) < 3 or base[0][0] < tape.open_ts:
                continue
            b_hi = max(px for _, px in base)
            b_lo = min(px for _, px in base)
            if b_lo <= 0 or (b_hi / b_lo - 1.0) * 100.0 > p.ftv_base_max_range_pct:
                continue
            cur = _num(c.get("premium"))
            lift = (cur / b_lo - 1.0) * 100.0
            if cur <= b_hi or not (p.ftv_lift_min_pct <= lift <= p.ftv_lift_max_pct):
                continue
            idx_then = [px for ts, px in tape.pts if ts >= base[0][0]]
            if not idx_then:
                continue
            idx_move = (spot / idx_then[0] - 1.0) * 100.0
            if (side == CALL and idx_move < p.ftv_index_confirm_pct) or (side == PUT and idx_move > -p.ftv_index_confirm_pct):
                continue
            out.append((side, Classification("FTV_LOCAL_BASE", side, None, {"baseLow": b_lo, "liftPct": round(lift, 1), "indexMovePct": round(idx_move, 3)}), key))
        return out

    # ---------------------------------------------------------------- exits
    def on_tick(self, key: str, ltp: float, ts: float) -> None:
        """Tick-level peak monitoring for an open shadow position (no candidate list needed)."""
        for pos in self._pos.values():
            if pos["key"] == key and ltp > 0:
                pos["peak"] = max(pos["peak"], ltp)
                pos["trough"] = min(pos["trough"], ltp)
                pos["lastSeenTs"] = ts

    def exit_reason(self, pos: Mapping[str, Any], ltp: float, spot: Optional[float], t: float, hm: str) -> Optional[str]:
        """Unified exit authority — precedence is fixed and mandatory stop always wins."""
        p = self.p
        e = pos["entryLtp"]
        if t - pos["entryTs"] >= p.stop_min_hold_seconds and ltp <= e - pos["stopPoints"]:
            return "planned_stop"
        inv = pos.get("invalidation")
        if inv is not None:
            if pos.get("invalidationKind") == "premium":
                if ltp < inv:
                    return "structural_invalidation"
            elif spot is not None and ((pos["side"] == CALL and spot < inv) or (pos["side"] == PUT and spot > inv)):
                return "structural_invalidation"
        gain = (pos["peak"] / e - 1.0) * 100.0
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

    def _close(self, sym: str, pos: dict[str, Any], ltp: float, now: datetime, hm: str, reason: str) -> dict[str, Any]:
        p = self.p
        px = exit_fill(ltp, hm, p)
        qty = pos["qty"]
        gross = (px - pos["entryFill"]) * qty
        charges = round_trip_charges(sym, pos["entryFill"], px, qty, p)
        del self._pos[sym]
        e = pos["entryLtp"]
        return {
            "event": "EXIT", "symbol": sym, "side": pos["side"], "key": pos["key"], "label": pos["label"],
            "entryAt": pos["entryAt"], "exitAt": now.isoformat(), "reason": reason,
            "entryFill": round(pos["entryFill"], 2), "exitFill": round(px, 2), "qty": qty, "lots": pos["lots"],
            "grossInr": round(gross, 2), "chargesInr": round(charges, 2), "netInr": round(gross - charges, 2),
            "returnPct": round((px / pos["entryFill"] - 1.0) * 100.0, 2),
            "mfePct": round((pos["peak"] / e - 1.0) * 100.0, 2), "maePct": round((pos["trough"] / e - 1.0) * 100.0, 2),
            "peakLtp": round(pos["peak"], 2),
        }

    # ---------------------------------------------------------------- main
    def observe(self, now: datetime, contracts: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
        p = self.p
        cur_dt = now.astimezone(IST) if now.tzinfo else now.replace(tzinfo=IST)
        day = cur_dt.strftime("%Y-%m-%d")
        t = cur_dt.timestamp()
        if day != self._day:
            self._day = day
            self._last_ts = 0.0
            self._reset()
        if t <= self._last_ts:
            return []  # out-of-order / duplicate batch
        self._last_ts = t
        hm = cur_dt.strftime("%H:%M")
        if hm < p.open_hm:
            return []  # pre-open prints never seed the session
        rows = [c for c in contracts if _num(c.get("premium")) > 0]
        events: list[dict[str, Any]] = []
        prices = {str(c.get("key") or ""): _num(c.get("premium")) for c in rows}

        spots: dict[str, float] = {}
        for c in rows:
            sym = str(c.get("symbol") or "").upper()
            s = _num(c.get("spot"))
            if sym and s > 0 and sym not in spots:
                spots[sym] = s
        for sym, s in spots.items():
            tape = self._index.get(sym)
            if tape is None:
                self._index[sym] = IndexTape(t, s)
            else:
                tape.add(t, s, hm, p.orb_end_hm)

        # ---- open positions first: exits never depend on the candidate list
        for sym, pos in list(self._pos.items()):
            ltp = prices.get(pos["key"])
            if ltp is None:
                if t - pos["lastSeenTs"] >= p.feed_gap_seconds and not pos.get("gapFlagged"):
                    pos["gapFlagged"] = True
                    events.append({"event": "PRICE_FEED_GAP", "symbol": sym, "key": pos["key"], "seconds": round(t - pos["lastSeenTs"], 1)})
                continue
            pos["gapFlagged"] = False
            self.on_tick(pos["key"], ltp, t)
            reason = self.exit_reason(pos, ltp, spots.get(sym), t, hm)
            if reason:
                events.append(self._close(sym, pos, ltp, cur_dt, hm, reason))

        in_entry = p.entry_start_hm <= hm < p.entry_end_hm
        if hm >= p.entry_end_hm and not self._pending:
            return events
        # ---- option tracks (current session, in-band only)
        if hm < p.entry_end_hm:
            keep = max(p.fade_lookback_seconds, p.ftv_base_seconds + 120.0)
            for c in rows:
                sym = str(c.get("symbol") or "").upper()
                side = str(c.get("side") or "").upper()
                spot = spots.get(sym)
                if spot is None or side not in (CALL, PUT):
                    continue
                if not (p.itm_min_steps - 1 <= self._itm_steps(sym, side, spot, _num(c.get("strike"))) <= p.itm_max_steps + 1):
                    continue
                key = str(c.get("key") or "")
                tr = self._opt.get(key)
                if tr is None:
                    self._opt[key] = OptionTrack(t, _num(c.get("premium")))
                else:
                    tr.add(t, _num(c.get("premium")), keep)

        # ---- revalidate pending signals → simulated entry
        for sym, pend in list(self._pending.items()):
            del self._pending[sym]
            tape = self._index.get(sym)
            if tape is None or sym in self._pos or t - pend["signalTs"] > p.pending_max_seconds or not in_entry:
                events.append({"event": "SKIP", "symbol": sym, "side": pend["side"], "reason": "pending_expired"})
                continue
            # Fresh index structure: the index must not have turned against the side since
            # the signal (all strategies), and index-led strategies must still classify the same way.
            since = (tape.last / pend["signalSpot"] - 1.0) * 100.0
            if (pend["side"] == CALL and since <= -p.ftv_index_confirm_pct) or (pend["side"] == PUT and since >= p.ftv_index_confirm_pct):
                events.append({"event": "SKIP", "symbol": sym, "side": pend["side"], "reason": f"revalidate_index_turned:{since:+.3f}%"})
                continue
            if p.strategy != "ftv":
                cls = self._strategy_classify_revalidate(sym, tape, t, hm)
                if cls.direction != pend["side"]:
                    events.append({"event": "SKIP", "symbol": sym, "side": pend["side"], "reason": f"revalidate_direction_changed:{cls.label}"})
                    continue
            ok, rejected = self._ranked(sym, pend["side"], tape.last, t, rows)
            order = [m for k in pend["candidates"] for m in ok if m["key"] == k] + [m for m in ok if m["key"] not in pend["candidates"]]
            if not order:
                events.append({"event": "SKIP", "symbol": sym, "side": pend["side"], "reason": "no_candidate_passed_revalidation",
                               "rejected": rejected[:6]})
                continue
            m = order[0]
            fallback_rank = pend["candidates"].index(m["key"]) if m["key"] in pend["candidates"] else len(pend["candidates"])
            ltp = prices[m["key"]]
            fill = entry_fill(ltp, hm, p)
            lots, stop, sizing = size_position(sym, fill, p)
            if lots <= 0:
                events.append({"event": "SKIP", "symbol": sym, "side": pend["side"], "reason": sizing})
                continue
            qty = lots * LOT_SIZE.get(sym, 65)
            inv, inv_kind = pend["invalidation"], pend["invalidationKind"]
            self._pos[sym] = {
                "key": m["key"], "symbol": sym, "side": pend["side"], "label": pend["label"],
                "entryAt": cur_dt.isoformat(), "entryTs": t, "entryLtp": ltp, "entryFill": fill,
                "lots": lots, "qty": qty, "stopPoints": stop, "peak": ltp, "trough": ltp, "lastSeenTs": t,
                "invalidation": inv, "invalidationKind": inv_kind,
            }
            self._trades[sym] = self._trades.get(sym, 0) + 1
            self._last_entry_dir[sym] = pend["side"]
            events.append({"event": "ENTRY", "symbol": sym, "side": pend["side"], "key": m["key"], "label": pend["label"],
                           "window": opening_window(hm), "signalAt": pend["signalAt"], "entryAt": cur_dt.isoformat(),
                           "entryLtp": ltp, "entryFill": round(fill, 2), "lots": lots, "qty": qty, "stopPoints": round(stop, 2),
                           "sizing": sizing, "fallbackRank": fallback_rank, "invalidation": inv, "invalidationKind": inv_kind,
                           "extPct": m.get("extPct"), "itmSteps": m.get("itmSteps")})

        if not in_entry:
            return events

        # ---- classify and raise new signals
        for sym, tape in self._index.items():
            if self.p.strategy == "ftv":
                sigs = self._ftv_signals(sym, tape, t, rows)
                if not sigs:
                    continue
                side, cls, key = sigs[0]
                cls.invalidation = cls.detail["baseLow"] if cls.detail else None
                inv_kind = "premium"
            else:
                cls = self._strategy_classify(sym, tape, t, hm)
                inv_kind = "index"
                if self._label.get(sym) != cls.label:
                    self._label[sym] = cls.label
                    events.append({"event": "CLASSIFY", "symbol": sym, "label": cls.label, "direction": cls.direction,
                                   "window": opening_window(hm), "at": cur_dt.isoformat(), "indexPct": round(tape.pct(tape.last), 3)})
                if cls.direction == WAIT:
                    continue
                side = cls.direction
            pos = self._pos.get(sym)
            if pos is not None:
                continue  # one shadow position per index; opposite evidence exits via its structure level
            if sym in self._pending or self._trades.get(sym, 0) >= p.max_trades_per_index:
                continue
            if self._last_entry_dir.get(sym) == side:
                continue  # re-entry only on a fresh direction (flip), never same-side chase
            if self._cool.get((sym, side), 0.0) > t:
                continue
            ok, rejected = self._ranked(sym, side, tape.last, t, rows)
            self._last_signal_dir[sym] = side
            self._cool[(sym, side)] = t + p.signal_cooldown_seconds
            sig = {"event": "SIGNAL", "symbol": sym, "side": side, "label": cls.label, "window": opening_window(hm),
                   "at": cur_dt.isoformat(), "indexPct": round(tape.pct(tape.last), 3), "detail": cls.detail or {},
                   "candidates": [m["key"] for m in ok[:4]], "rejected": rejected[:6]}
            events.append(sig)
            if not ok:
                events.append({"event": "SKIP", "symbol": sym, "side": side, "reason": "no_eligible_candidate", "rejected": rejected[:6]})
                continue
            if p.strategy == "ftv":
                cands = [key] + [m["key"] for m in ok if m["key"] != key]
                cands = [k for k in cands if any(m["key"] == k for m in ok)]
                if not cands:
                    events.append({"event": "SKIP", "symbol": sym, "side": side, "reason": "ftv_contract_failed_filters"})
                    continue
                invalidation = cls.invalidation if cands[0] == key else None
                inv_kind = "premium" if invalidation is not None else "index"
                if invalidation is None:
                    invalidation = tape.open
            else:
                cands = [m["key"] for m in ok[:4]]
                invalidation = cls.invalidation
            self._pending[sym] = {"side": side, "label": cls.label, "signalTs": t, "signalAt": cur_dt.isoformat(),
                                  "signalSpot": tape.last,
                                  "candidates": cands, "invalidation": invalidation, "invalidationKind": inv_kind}
        return events

    def _strategy_classify_revalidate(self, sym: str, tape: IndexTape, t: float, hm: str) -> Classification:
        if self.p.strategy == "drive925":
            move = tape.pct(tape.last)
            if move >= self.p.drive_min_pct * 0.8:
                return Classification("BULL_DRIVE", CALL, tape.open)
            if move <= -self.p.drive_min_pct * 0.8:
                return Classification("BEAR_DRIVE", PUT, tape.open)
            return Classification("NONE", WAIT)
        return self._strategy_classify(sym, tape, t, hm)


# ------------------------------------------------------------------ summaries
def summarize(events: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    ev = list(events)
    exits = [e for e in ev if e.get("event") == "EXIT"]
    nets = [_num(e.get("netInr")) for e in exits]
    eq, peak, dd = 0.0, 0.0, 0.0
    for n in nets:
        eq += n
        peak = max(peak, eq)
        dd = min(dd, eq - peak)
    wins = [n for n in nets if n > 0]
    losses = [n for n in nets if n <= 0]
    return {
        "signals": sum(1 for e in ev if e.get("event") == "SIGNAL"),
        "entries": sum(1 for e in ev if e.get("event") == "ENTRY"),
        "skips": sum(1 for e in ev if e.get("event") == "SKIP"),
        "closed": len(exits),
        "wins": len(wins),
        "netInr": round(sum(nets), 2),
        "expectancyInr": round(sum(nets) / len(nets), 2) if nets else 0.0,
        "profitFactor": round(sum(wins) / -sum(losses), 2) if losses and sum(losses) < 0 else None,
        "maxDrawdownInr": round(dd, 2),
        "exitReasons": {r: sum(1 for e in exits if e.get("reason") == r) for r in sorted({str(e.get("reason")) for e in exits})},
    }


# ------------------------------------------------------------------ live shadow hook
_live: Optional[OpenSetupV2] = None


def shadow_status(settings: Any = None) -> dict[str, Any]:
    if settings is None:
        from app.config import get_settings

        settings = get_settings()
    return {
        "enabled": bool(getattr(settings, "open_setup_v2_shadow_enabled", False)),
        "strategy": str(getattr(settings, "open_setup_v2_shadow_strategy", "adaptive")),
        "ordersEnabled": False,
        "requiresOpenBook": False,
        "note": "Shadow only — records simulated opening signals/exits; never places orders.",
    }


def observe_tape_batch(now: datetime, contracts: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Called after each archived premium-tape batch. Independent of the open-book master
    switch (shadow observation is not live authorization). Never trades."""
    global _live
    from app.config import get_settings

    settings = get_settings()
    if not bool(getattr(settings, "open_setup_v2_shadow_enabled", False)):
        return []
    if _live is None:
        _live = OpenSetupV2(params_from_settings(settings))
    return _live.observe(now, contracts)
