"""Explosion detector — captures premium velocity moments like NIFTY CE +67% runs."""

import functools
import logging
import threading
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from collections.abc import Mapping
from typing import Any, Optional
from zoneinfo import ZoneInfo

from app.engines.premium_filter import premium_in_band
from app.models.schemas import Side

logger = logging.getLogger(__name__)
IST = ZoneInfo("Asia/Kolkata")

# Rolling premium history: symbol -> strike_key -> deque of (timestamp, premium, volume)
_history: dict[str, dict[str, deque]] = {}
# Session open premium: symbol:side:strike -> first seen premium today
_session_open: dict[str, float] = {}
# Intraday low premium — backfill baseline when first tick was mid-rip
_session_low: dict[str, float] = {}
# Intraday low seen only after the opening-auction window (09:15 + N min) — the
# trough late-chase anchor. Never seeded from day-OHLC / pre-cutoff history.
_session_low_post_open: dict[str, float] = {}
# Intraday peak premium — survives pullbacks so faded rips still show as signals
_session_peak: dict[str, float] = {}
# Highest premium seen AFTER the current session low (the run off the low), plus the low
# it was measured from. ``_session_peak`` keeps no order: a 09:50 peak of 250 before a
# collapse to 25 reads as "+900 %" at 26 (Dec 29 25200 CE). Absent key = unknown (a
# restore lowered the low without telling us what printed after it) -> callers fall
# back to the session peak, i.e. the old behaviour.
_post_low_anchor: dict[str, float] = {}
_post_low_peak: dict[str, float] = {}
# Max premium this process has seen per contract (every one came after any earlier
# low merged in later from the tape or from candles).
_live_seen_max: dict[str, float] = {}
# Peak 3s velocity retained briefly after spike fades
_peak_velocity: dict[str, tuple[float, datetime]] = {}
# Hold BUILDING+ tier briefly after velocity fades (vertical 1-min candle gaps)
_tier_sticky: dict[str, tuple[str, datetime]] = {}
# Hold peak explosion score briefly — velocity is bursty so raw score oscillates
# (27→71→36 during one sustained rip). Peak-hold stops the score≥gate check from
# flickering below the cutoff mid-move (missed SENSEX 76500 PE Jul23).
_score_sticky: dict[str, tuple[float, datetime]] = {}
_session_date: Optional[str] = None
MAX_HISTORY = 240
PREMIUM_POLL_WINDOW_SECONDS = 120
# Medium-horizon local base: the recent swing-low / support the current leg launched
# from. The 2-min poll history + full-session low can't see it — the session low is the
# far morning dip (overstates the move as a chase), and ICT flat-base needs a tight base.
# This trailing-window low (~30 min, excluding the last breakout seconds) is the true
# "local base" for entry/chase timing (Aug5 24500 PE: 72 vs ~66 local base = ~9%, not
# ~80% off the ~40 session low).
_local_base_hist: dict[str, deque] = {}
# Written from the chain scan, which also runs in worker threads (asyncio.to_thread in the
# market router), and read by the chase guards. Reading a deque in a Python loop while
# another thread appends raises "deque mutated during iteration"; the guards then fell back
# silently to the far session low (a false "too far" chase). Every write and every read
# goes through this lock; readers get a copy (Mumbai diagnostic report, Dec 27).
_local_base_lock = threading.RLock()


def _local_base_rows(full_key: str) -> tuple:
    """A stable copy of one contract's local-base history (thread-safe)."""
    with _local_base_lock:
        dq = _local_base_hist.get(full_key)
        return tuple(dq) if dq else ()


def _with_local_base_lock(fn):
    # Run a whole base-state read/update atomically under the detector lock.
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        with _local_base_lock:
            return fn(*args, **kwargs)
    return wrapper


_armed_base_anchors: dict[str, "ArmedBaseAnchor"] = {}
_armed_candidate_evidence: dict[str, dict[str, Any]] = {}
_armed_base_reset_after: dict[str, datetime] = {}
# REST chain day OHLC cached for WS rescans (heatmap rows carry LTP only).
_chain_day_ohlc: dict[str, tuple[float, float]] = {}
LOCAL_BASE_HIST_MAXLEN = 1200  # ~60 min at 3s
LOCAL_BASE_WINDOW_SECONDS = 1800  # 30 min lookback for the local swing low
LOCAL_BASE_EXCLUDE_RECENT_SECONDS = 45  # drop the live breakout tail so base != the rip
LOCAL_BASE_SAMPLE_MIN_SECONDS = 1.5
_TIER_RANK = {"WATCH": 1, "BUILDING": 2, "EXPLODING": 3, "ELITE": 4}


def _tier_at_least(current: str, minimum: str) -> str:
    return minimum if _TIER_RANK.get(current, 0) < _TIER_RANK.get(minimum, 0) else current


def apply_ict_near_base_tier_promotion(
    e: "ExplosionEvent",
    ict: Any,
    settings: Any,
) -> None:
    """Promote tier when ICT near-base structure fires before velocity/peak catches up."""
    if not bool(getattr(settings, "near_base_ict_tier_promotion_enabled", True)):
        return

    appear_lo = float(
        getattr(settings, "ict_first_lift_appear_min_move_pct", 8.0) or 8.0
    )
    appear_hi = float(
        getattr(settings, "elite_local_base_max_move_pct", 40.0) or 40.0
    )
    min_quality = float(
        getattr(settings, "near_base_tier_promotion_min_quality", 65.0) or 65.0
    )
    base_rel = float(getattr(ict, "base_relative_move_pct", 0) or 0)
    if base_rel + 1e-6 < appear_lo or base_rel > appear_hi + 1e-6:
        return

    first_lift = bool(getattr(ict, "first_lift", False))
    flat_vertical = bool(getattr(ict, "flat_then_vertical", False))
    active = bool(getattr(ict, "active", False))
    armed_launch = bool(getattr(ict, "armed_base_launch", False))
    elite_base_ready = bool(getattr(ict, "elite_base_ready", False))
    v_rip_ready = bool(getattr(ict, "v_rip_ready", False))
    building_rip_ready = bool(getattr(ict, "building_rip_ready", False))
    sustained = bool(getattr(ict, "armed_base_sustained_lift", False))

    structural = (
        first_lift
        or flat_vertical
        or armed_launch
        or elite_base_ready
        or v_rip_ready
        or building_rip_ready
        or sustained
        or (active and float(getattr(ict, "score", 0) or 0) >= 28.0)
    )
    if not structural:
        return

    fv_quality = float(getattr(ict, "flat_vertical_quality", 0) or 0)
    quality_ok = (
        fv_quality >= min_quality
        or first_lift
        or armed_launch
        or elite_base_ready
        or v_rip_ready
    )
    v3 = float(e.velocity_3s or 0)
    vol_awaken = bool(getattr(ict, "volume_awakening", False))
    heat = v3 >= 1.0 or vol_awaken or float(e.volume_surge or 0) >= 1.6

    prev_tier = e.tier
    if first_lift or armed_launch or elite_base_ready or v_rip_ready:
        if quality_ok and heat:
            e.tier = _tier_at_least(e.tier, "EXPLODING")
            e.explosion_score = max(float(e.explosion_score or 0), 58.0)
        else:
            e.tier = _tier_at_least(e.tier, "BUILDING")
            e.explosion_score = max(float(e.explosion_score or 0), 42.0)
    elif flat_vertical or building_rip_ready or sustained or active:
        e.tier = _tier_at_least(e.tier, "BUILDING")
        e.explosion_score = max(float(e.explosion_score or 0), 38.0)

    if e.tier != prev_tier:
        tag = "ictNearBaseTierPromotion"
        e.reason = f"{e.reason} {tag}".strip() if e.reason else tag


@dataclass
class ArmedBaseAnchor:
    premium: float
    armed_at: datetime
    expires_at: datetime
    first_sample_at: datetime
    last_support_at: datetime
    sample_count: int
    span_seconds: float
    range_pct: float
    # Session low when this base was armed. A lower low that already existed then (e.g.
    # an older day low below a newer coil) is not a break of this base.
    session_low_at_arm: float = 0.0

    def to_dict(self, premium: float = 0.0) -> dict[str, Any]:
        move = (
            max(0.0, (float(premium) - self.premium) / self.premium * 100.0)
            if premium > 0 and self.premium > 0
            else 0.0
        )
        return {
            "armed": True,
            "basePremium": round(self.premium, 2),
            "baseRelativeMovePct": round(move, 3),
            "armedAt": self.armed_at.isoformat(),
            "expiresAt": self.expires_at.isoformat(),
            "firstSampleAt": self.first_sample_at.isoformat(),
            "lastSupportAt": self.last_support_at.isoformat(),
            "sampleCount": self.sample_count,
            "spanSeconds": round(self.span_seconds, 1),
            "rangePct": round(self.range_pct, 3),
        }


def _roll_session(now: Optional[datetime] = None) -> None:
    global _session_date, _session_open, _session_low, _session_peak, _tier_sticky, _peak_velocity
    current = now or datetime.now(IST)
    if current.tzinfo is None:
        current = current.replace(tzinfo=IST)
    today = current.astimezone(IST).strftime("%Y-%m-%d")
    if _session_date != today:
        _session_date = today
        _history.clear()
        _session_open.clear()
        _session_low.clear()
        _session_low_post_open.clear()
        _session_peak.clear()
        _post_low_anchor.clear()
        _post_low_peak.clear()
        _live_seen_max.clear()
        _tier_sticky.clear()
        _score_sticky.clear()
        _peak_velocity.clear()
        with _local_base_lock:
            _local_base_hist.clear()
            _armed_base_anchors.clear()
            _armed_candidate_evidence.clear()
            _armed_base_reset_after.clear()
        _chain_day_ohlc.clear()


def reset_local_base_state_for_symbol(symbol: str) -> None:
    """Drop local-base / armed-anchor state when the weekly option chain rolls."""
    sym = str(symbol or "").strip().upper()
    if not sym:
        return
    prefix = f"{sym}:"
    with _local_base_lock:
        for store in (
            _local_base_hist,
            _armed_base_anchors,
            _armed_candidate_evidence,
            _armed_base_reset_after,
        ):
            for key in list(store.keys()):
                if str(key).startswith(prefix):
                    store.pop(key, None)


def reset_detector_state_for_tests() -> None:
    """Clear module globals so pytest order does not leak session premiums across tests."""
    global _history, _session_date
    _history.clear()
    _session_open.clear()
    _session_low.clear()
    _session_low_post_open.clear()
    _session_peak.clear()
    _post_low_anchor.clear()
    _post_low_peak.clear()
    _live_seen_max.clear()
    _tier_sticky.clear()
    _score_sticky.clear()
    _peak_velocity.clear()
    with _local_base_lock:
        _local_base_hist.clear()
        _armed_base_anchors.clear()
        _armed_candidate_evidence.clear()
        _armed_base_reset_after.clear()
    _chain_day_ohlc.clear()
    # Keep today's session date so seeded lows are not wiped by the next _roll_session().
    _session_date = datetime.now(IST).strftime("%Y-%m-%d")


def post_open_cutoff_reached(when: datetime, settings: Any = None) -> bool:
    """True once ``when`` (IST) is past 09:15 + ``explosion_session_trough_ignore_open_minutes``."""
    if settings is None:
        from app.config import get_settings

        settings = get_settings()
    minutes = float(getattr(settings, "explosion_session_trough_ignore_open_minutes", 0) or 0)
    if when.tzinfo is None:
        when = when.replace(tzinfo=IST)
    local = when.astimezone(IST)
    return local.hour * 60 + local.minute + local.second / 60.0 >= 9 * 60 + 15 + minutes


def _update_session_low_post_open(key: str, premium: float, when: datetime) -> None:
    from app.config import get_settings

    settings = get_settings()
    if not _is_meaningful_premium(premium, settings) or not post_open_cutoff_reached(when, settings):
        return
    low = _session_low_post_open.get(key)
    if low is None or premium < low:
        _session_low_post_open[key] = float(premium)


def _update_chain_day_ohlc(
    symbol: str,
    strike: float,
    side: Side | str,
    day_low: float,
    day_high: float,
) -> None:
    """Remember chain day extremes from REST rebuilds for WS-only rescans."""
    key = _open_key(symbol, strike, side)
    prev_low, prev_high = _chain_day_ohlc.get(key, (0.0, 0.0))
    new_low = float(day_low or 0)
    new_high = float(day_high or 0)
    out_low = prev_low
    out_high = prev_high
    if new_low > 0 and (prev_low <= 0 or new_low < prev_low):
        out_low = new_low
    if new_high > 0 and (prev_high <= 0 or new_high > prev_high):
        out_high = new_high
    if out_low > 0 or out_high > 0:
        _chain_day_ohlc[key] = (out_low, out_high)


def _note_unscanned_day_extremes(
    symbol: str,
    strike: float,
    side: Side | str,
    premium: float,
    *,
    settings: Any = None,
) -> None:
    """Keep the day low/high of a strike the entry scan skips (OTM), CE and PE alike.

    Dec 23 SENSEX 83000 CE: OTM all morning while it ran ₹114→₹230, so it was never
    scanned. It joined near the money at ~₹230 and its session low started there:
    a +127% run read as a fresh +12% (sessionMovePct 12.5, localBase 0%), the
    session-trough chase check saw no chase, and it was bought at the day high
    (never green, −₹2,436). The chain carries no day OHLC for these legs, so the
    observed LTP is remembered here and seeds the true low/high when the strike
    becomes eligible (same path as chain day OHLC: merge-only, never raises a low).
    """
    if settings is None:
        from app.config import get_settings

        settings = get_settings()
    if not bool(getattr(settings, "explosion_track_unscanned_day_extremes_enabled", True)):
        return
    if side is None or not symbol or float(strike or 0) <= 0:
        return
    if not _is_meaningful_premium(premium, settings):
        return
    side_v = side if isinstance(side, Side) else Side(str(side).upper())
    _update_chain_day_ohlc(symbol, strike, side_v, premium, premium)
    _update_session_low_post_open(
        _open_key(symbol, strike, side_v), float(premium), datetime.now(IST),
    )


def _cached_day_extremes(
    symbol: str,
    strike: float,
    side: Side | str,
) -> tuple[float, float]:
    return _chain_day_ohlc.get(_open_key(symbol, strike, side), (0.0, 0.0))


def _open_key(symbol: str, strike: float, side: Side) -> str:
    return f"{symbol.upper()}:{_strike_key(strike, side)}"


def _hist_min_premium(hist: Optional[deque]) -> Optional[float]:
    if not hist:
        return None
    vals = [h[1] for h in hist if h[1] and h[1] > 0]
    return min(vals) if vals else None


def session_move_min_baseline(settings: Any = None) -> float:
    """Minimum premium allowed as open/low baseline (blocks fake +8873% ticks)."""
    if settings is None:
        from app.config import get_settings

        settings = get_settings()
    return float(getattr(settings, "session_move_min_baseline_premium", 5.0) or 5.0)


def _is_meaningful_premium(premium: float, settings: Any = None) -> bool:
    return float(premium or 0) >= session_move_min_baseline(settings)


def _hist_min_meaningful_premium(hist: Optional[deque], settings: Any = None) -> Optional[float]:
    floor = session_move_min_baseline(settings)
    if not hist:
        return None
    vals = [float(p) for _, p, *_ in hist if float(p or 0) >= floor]
    return min(vals) if vals else None


def _hist_earliest_premium(hist: Optional[deque], *, meaningful_only: bool = False) -> Optional[float]:
    if not hist:
        return None
    floor = session_move_min_baseline() if meaningful_only else 0.0
    for _, prem, _ in hist:
        if prem and prem > 0 and float(prem) >= floor:
            return float(prem)
    return None


def _retrofit_baseline_from_spike(
    key: str,
    premium: float,
    hist: Optional[deque],
    v3: float,
    vol_surge: float = 1.0,
) -> None:
    """Lower session open when a single poll shows a vertical spike — fixes 36% vs 68% peak."""
    from app.config import get_settings

    settings = get_settings()
    if premium <= 0:
        return

    earliest = _hist_earliest_premium(hist, meaningful_only=True)
    if earliest is not None:
        open_prem = _session_open.get(key)
        if open_prem is None or earliest < open_prem:
            _session_open[key] = earliest

    spike_min = float(getattr(settings, "spike_velocity_baseline_min_pct", 12.0) or 12.0)
    if hist and len(hist) >= 2 and v3 >= spike_min:
        prior = float(hist[-2][1] or 0)
        if _is_meaningful_premium(prior, settings) and prior < premium:
            open_prem = _session_open.get(key, premium)
            if prior < open_prem:
                _session_open[key] = prior
            low = _session_low.get(key, prior)
            if prior < low:
                _session_low[key] = prior

    if not getattr(settings, "volume_spike_baseline_enabled", True):
        return
    min_surge = float(getattr(settings, "volume_spike_baseline_min_surge", 3.5) or 3.5)
    if vol_surge < min_surge:
        return
    hist_min = _hist_min_meaningful_premium(hist, settings)
    if hist_min is None or hist_min <= 0:
        return
    open_prem = _session_open.get(key, premium)
    if hist_min < open_prem:
        _session_open[key] = hist_min
    low = _session_low.get(key, hist_min)
    if hist_min < low:
        _session_low[key] = hist_min

def _update_session_low(key: str, premium: float, hist: Optional[deque] = None) -> None:
    from app.config import get_settings

    settings = get_settings()
    if not _is_meaningful_premium(premium, settings):
        # Still allow hist to supply a meaningful low; ignore micro-tick prints.
        hist_min = _hist_min_meaningful_premium(hist, settings)
        if hist_min is not None:
            low = _session_low.get(key)
            if low is None or hist_min < low:
                _session_low[key] = hist_min
        return
    low = _session_low.get(key)
    if low is None or premium < low:
        _session_low[key] = premium
    hist_min = _hist_min_meaningful_premium(hist, settings)
    if hist_min is not None:
        low = _session_low.get(key, hist_min)
        if hist_min < low:
            _session_low[key] = hist_min


def _effective_session_baseline(key: str, premium: float, hist: Optional[deque] = None) -> float:
    """Use intraday low as open baseline when first tick arrived mid-rip."""
    from app.config import get_settings

    settings = get_settings()
    floor = session_move_min_baseline(settings)
    open_prem = _session_open.get(key, premium)
    if open_prem < floor:
        hist_min = _hist_min_meaningful_premium(hist, settings)
        if hist_min is not None:
            open_prem = hist_min
            _session_open[key] = hist_min
        elif _is_meaningful_premium(premium, settings):
            open_prem = premium
            _session_open[key] = premium
        else:
            return 0.0
    _update_session_low(key, premium, hist)
    low = _session_low.get(key, open_prem)
    if low < floor:
        low = open_prem
    if not getattr(settings, "session_open_use_intraday_low", True):
        return open_prem
    if low >= open_prem:
        return open_prem
    drop_pct = ((open_prem - low) / open_prem) * 100
    threshold = float(getattr(settings, "session_open_low_backfill_pct", 8.0) or 8.0)
    if drop_pct >= threshold:
        return low
    return open_prem


def session_low_relative_move_pct(
    symbol: str,
    strike: float,
    side: Side | str,
    premium: float,
) -> float:
    """% above today's meaningful session low — V-bottom / reclaim timing metric."""
    _roll_session()
    if not _is_meaningful_premium(premium):
        return 0.0
    if side is None or not symbol:
        return 0.0
    side_val = side if isinstance(side, Side) else Side(str(side).upper())
    key = _open_key(symbol, strike, side_val)
    low = float(_session_low.get(key) or 0)
    if not _is_meaningful_premium(low):
        return 0.0
    return ((float(premium) - low) / low) * 100.0


def get_session_low_premium(symbol: str, strike: float, side: Side | str) -> float:
    _roll_session()
    if side is None or not symbol:
        return 0.0
    side_val = side if isinstance(side, Side) else Side(str(side).upper())
    key = _open_key(symbol, strike, side_val)
    low = float(_session_low.get(key) or 0)
    return low if _is_meaningful_premium(low) else 0.0


def get_session_low_premium_post_open(symbol: str, strike: float, side: Side | str) -> float:
    """Session low after the opening-auction window (0 when none seen yet)."""
    _roll_session()
    if side is None or not symbol:
        return 0.0
    side_val = side if isinstance(side, Side) else Side(str(side).upper())
    low = float(_session_low_post_open.get(_open_key(symbol, strike, side_val)) or 0)
    return low if _is_meaningful_premium(low) else 0.0


def restore_session_post_open_lows(
    lows: Mapping[str, float],
    *,
    now: Optional[datetime] = None,
) -> int:
    """Merge post-open lows rebuilt from today's tape after a restart (only lowers)."""
    _roll_session(now)
    changed = 0
    for key, value in (lows or {}).items():
        try:
            low = float(value or 0)
        except (TypeError, ValueError):
            continue
        if not _is_meaningful_premium(low):
            continue
        cur = _session_low_post_open.get(key)
        if cur is None or low < cur:
            _session_low_post_open[key] = low
            changed += 1
    return changed


def get_session_peak_premium(symbol: str, strike: float, side: Side | str) -> float:
    _roll_session()
    if side is None or not symbol:
        return 0.0
    side_val = side if isinstance(side, Side) else Side(str(side).upper())
    key = _open_key(symbol, strike, side_val)
    peak = float(_session_peak.get(key) or 0)
    return peak if _is_meaningful_premium(peak) else 0.0


def prior_close_from_option_leg(opt: dict[str, Any] | None) -> float:
    """Extract previous-session close / day open from a normalized option leg."""
    if not isinstance(opt, dict):
        return 0.0
    ohlc = opt.get("ohlc") or opt.get("OHLC") or {}
    for key in (
        "prev_close",
        "prevClose",
        "close",
        "previous_close",
        "day_close",
    ):
        raw = opt.get(key)
        if raw is None:
            raw = ohlc.get(key) if isinstance(ohlc, dict) else None
        try:
            val = float(raw or 0)
        except (TypeError, ValueError):
            val = 0.0
        if val > 0:
            return val
    for key in ("open", "day_open"):
        raw = opt.get(key)
        if raw is None:
            raw = ohlc.get("open") if isinstance(ohlc, dict) else None
        try:
            val = float(raw or 0)
        except (TypeError, ValueError):
            val = 0.0
        if val > 0:
            return val
    return 0.0


def day_extremes_from_option_leg(opt: dict[str, Any] | None) -> tuple[float, float]:
    """Extract session day low/high from a normalized option leg (chain OHLC).

    Sparse LTP polls miss V-bottom troughs and spike peaks (Aug12 SENSEX 77800 PE
    ~120→238). Chain day low/high survive those gaps.
    """
    if not isinstance(opt, dict):
        return 0.0, 0.0
    ohlc = opt.get("ohlc") or opt.get("OHLC") or {}
    low = 0.0
    high = 0.0
    for key in ("day_low", "low", "dayLow"):
        raw = opt.get(key)
        if raw is None and isinstance(ohlc, dict):
            raw = ohlc.get("low") if key != "dayLow" else ohlc.get("low")
        try:
            val = float(raw or 0)
        except (TypeError, ValueError):
            val = 0.0
        if val > 0:
            low = val
            break
    for key in ("day_high", "high", "dayHigh"):
        raw = opt.get(key)
        if raw is None and isinstance(ohlc, dict):
            raw = ohlc.get("high")
        try:
            val = float(raw or 0)
        except (TypeError, ValueError):
            val = 0.0
        if val > 0:
            high = val
            break
    return low, high


def apply_day_extremes_baseline(
    key: str,
    premium: float,
    day_low: float,
    day_high: float,
) -> bool:
    """Deepen session low / raise session peak from chain day OHLC extremes.

    Never raises the low or lowers the peak. Ignores micro-tick extremes.
    """
    from app.config import get_settings

    settings = get_settings()
    if not bool(getattr(settings, "session_day_ohlc_extremes_enabled", True)):
        return False
    changed = False
    floor = session_move_min_baseline(settings)
    # Sanity: day extreme must be near the live premium band (reject bad chain ticks).
    max_dev = float(getattr(settings, "session_day_ohlc_max_dev_mult", 8.0) or 8.0)
    prem = float(premium or 0)

    if day_low >= floor and (prem <= 0 or day_low <= prem * max_dev):
        # Also reject absurd lows far below live premium (stale/wrong contract).
        if prem <= 0 or day_low >= prem / max_dev:
            cur_low = _session_low.get(key)
            if cur_low is None or day_low < cur_low:
                _session_low[key] = float(day_low)
                changed = True
            # If open was seeded mid-rip above the true trough, backfill open toward low
            # when the dump is meaningful (same spirit as session_open_use_intraday_low).
            open_prem = _session_open.get(key)
            if open_prem is not None and day_low < open_prem:
                drop_pct = ((open_prem - day_low) / open_prem) * 100.0
                threshold = float(getattr(settings, "session_open_low_backfill_pct", 8.0) or 8.0)
                if drop_pct >= threshold:
                    _session_open[key] = float(day_low)
                    changed = True

    if day_high >= floor and (prem <= 0 or day_high >= prem / max_dev):
        if prem <= 0 or day_high <= prem * max_dev:
            cur_peak = _session_peak.get(key)
            if cur_peak is None or day_high > cur_peak:
                _session_peak[key] = float(day_high)
                changed = True
    return changed



def restore_session_extremes(
    extremes: Mapping[str, tuple[float, float, float]],
    *,
    now: Optional[datetime] = None,
) -> int:
    """Re-hydrate session open/low/peak after a mid-session process restart.

    ``extremes`` maps detector key -> (first, low, high) premium seen earlier today
    (from ``scan_session_extremes_from_tape``). Merge-only: never raises an open/low,
    never lowers a peak, ignores micro prints — so it can only restore state the
    process had before the restart, never invent a bigger move than was observed.
    Returns the number of contracts whose state changed.
    """
    _roll_session(now)
    floor = session_move_min_baseline()
    changed = 0
    for key, values in extremes.items():
        try:
            first, low, high = (float(v or 0) for v in values)
        except (TypeError, ValueError):
            continue
        touched = False
        if first >= floor:
            cur = _session_open.get(key)
            if cur is None or first < cur:
                _session_open[key] = first
                touched = True
        if low >= floor:
            cur = _session_low.get(key)
            if cur is None or low < cur:
                _session_low[key] = low
                touched = True
        if high >= floor:
            cur = _session_peak.get(key)
            if cur is None or high > cur:
                _session_peak[key] = high
                touched = True
        if touched:
            changed += 1
    return changed


def apply_session_gap_backfill(
    entries: Mapping[str, tuple[float, ...]],
    *,
    now: Optional[datetime] = None,
) -> int:
    """Merge a late start's missed morning (from 1m candles) into session state.

    ``entries`` maps detector key -> (first, low, high, post_open_low[, high_after_low])
    over the minutes before the process saw its first premium (``session_gap_backfill``).
    ``high_after_low`` (optional) feeds the run-off-the-low tracker. The open is
    replaced by ``first`` — the process never saw an earlier price, so its own open is
    a late first poll. Low / post-open low only ever go down and the peak only up.
    Returns the number of contracts whose state changed.
    """
    _roll_session(now)
    floor = session_move_min_baseline()
    changed = 0
    for key, values in (entries or {}).items():
        try:
            nums = [float(v or 0) for v in values]
            first, low, high, post_low = nums[:4]
            after_low = nums[4] if len(nums) > 4 else 0.0
        except (TypeError, ValueError):
            continue
        touched = False
        if first >= floor and _session_open.get(key) != first:
            _session_open[key] = first
            touched = True
        if low >= floor:
            cur = _session_low.get(key)
            if cur is None or low < cur:
                _session_low[key] = low
                touched = True
        if high >= floor:
            cur = _session_peak.get(key)
            if cur is None or high > cur:
                _session_peak[key] = high
                touched = True
        if post_low >= floor:
            cur = _session_low_post_open.get(key)
            if cur is None or post_low < cur:
                _session_low_post_open[key] = post_low
                touched = True
        if low >= floor and after_low > 0:
            merge_post_low_peak(key, low, after_low)
        if touched:
            changed += 1
    return changed


def restore_post_low_peaks(entries: Mapping[str, tuple[float, float]]) -> int:
    """After a restart: (low, high_after_low) per key from today's tape, in tape order.

    Call after ``restore_session_extremes``. Returns how many contracts now know the run
    off their session low.
    """
    floor = session_move_min_baseline()
    merged = 0
    for key, values in (entries or {}).items():
        try:
            low, after_low = (float(v or 0) for v in values)
        except (TypeError, ValueError):
            continue
        if low >= floor and merge_post_low_peak(key, low, after_low):
            merged += 1
    return merged


def _seed_session_baseline_from_first_poll(
    key: str,
    premium: float,
    *,
    day_low: float = 0.0,
    day_high: float = 0.0,
) -> None:
    """First poll for a strike — keep chain OHLC trough/peak if already seeded."""
    ohlc_low = _session_low.get(key)
    ohlc_peak = _session_peak.get(key)
    if ohlc_low is not None and ohlc_low < premium:
        _session_open[key] = float(ohlc_low)
        _session_low[key] = float(ohlc_low)
    else:
        _session_open[key] = premium
        if ohlc_low is None or premium < float(ohlc_low):
            _session_low[key] = premium
    if ohlc_peak is not None and ohlc_peak > premium:
        _session_peak[key] = float(ohlc_peak)
    else:
        _session_peak[key] = max(premium, float(ohlc_peak or premium))
    apply_day_extremes_baseline(key, premium, day_low, day_high)


def apply_prior_close_baseline(
    key: str,
    premium: float,
    prior_close: float,
) -> bool:
    """
    Seed/lower session baseline from option prev-close on open-gap rips.

    First LTP after a gap (90→270) must not become the baseline — that under-reports
    session move as ~0–8% and hides ELITE ITM CE/PE.
    """
    from app.config import get_settings

    settings = get_settings()
    if not bool(getattr(settings, "open_gap_prev_close_baseline_enabled", True)):
        return False
    if prior_close <= 0 or premium <= 0:
        return False
    # Micro prev-close seeds invent fake mega-rips (₹0.28 → ₹25 = +8873%).
    if not _is_meaningful_premium(prior_close, settings):
        return False
    min_gap = float(getattr(settings, "open_gap_baseline_min_gap_pct", 15.0) or 15.0)
    gap_pct = ((premium - prior_close) / prior_close) * 100.0
    if gap_pct < min_gap:
        return False

    cur = _session_open.get(key)
    changed = False
    if cur is None or prior_close < cur:
        _session_open[key] = prior_close
        changed = True
    low = _session_low.get(key, prior_close)
    candidates = [low, prior_close]
    if _is_meaningful_premium(premium, settings):
        candidates.append(premium)
    _session_low[key] = min(candidates)
    peak = _session_peak.get(key, premium)
    _session_peak[key] = max(peak, premium)
    return changed


def _update_peak_velocity(key: str, v3: float) -> float:
    """Retain peak 3s velocity for scoring after vertical spike fades."""
    from app.config import get_settings

    settings = get_settings()
    if not getattr(settings, "velocity_peak_score_boost_enabled", True):
        return v3
    now = datetime.now(IST)
    prev = _peak_velocity.get(key)
    if v3 > 0 and (not prev or v3 >= prev[0]):
        _peak_velocity[key] = (v3, now)
        return v3
    if not prev:
        return v3
    age = (now - prev[1]).total_seconds()
    decay_s = float(getattr(settings, "velocity_peak_decay_seconds", 180) or 180)
    if age <= decay_s:
        return max(v3, prev[0])
    faded = prev[0] * max(0.25, 1.0 - (age - decay_s) / decay_s)
    return max(v3, faded)


def _session_open_move_pct(
    symbol: str,
    strike: float,
    side: Side,
    premium: float,
    hist: Optional[deque] = None,
    *,
    v3: float = 0.0,
    vol_surge: float = 1.0,
    prior_close: float = 0.0,
    day_low: float = 0.0,
    day_high: float = 0.0,
) -> float:
    """Premium % change since session baseline — catches 60→160 open rips."""
    _roll_session()
    key = _open_key(symbol, strike, side)
    seeded = apply_prior_close_baseline(key, premium, prior_close)
    apply_day_extremes_baseline(key, premium, day_low, day_high)
    if key not in _session_open and premium > 0:
        # Never seed open/low from illiquid micro-ticks.
        if not _is_meaningful_premium(premium):
            return 0.0
        _seed_session_baseline_from_first_poll(
            key, premium, day_low=day_low, day_high=day_high,
        )
        # First sample with no prior-close seed → 0% until next tick unless
        # day-low backfilled the open (then report live vs trough immediately).
        baseline = float(_session_open.get(key) or premium)
        if baseline > 0 and premium > baseline:
            peak = max(_session_peak.get(key, premium), premium)
            _session_peak[key] = peak
            return ((premium - baseline) / baseline) * 100
        return 0.0
    if seeded and prior_close > 0 and _is_meaningful_premium(prior_close):
        # Immediate open-gap read on first poll that carries prev-close.
        baseline = float(_session_open.get(key) or prior_close)
        peak = max(_session_peak.get(key, premium), premium)
        _session_peak[key] = peak
        return ((premium - baseline) / baseline) * 100
    _retrofit_baseline_from_spike(key, premium, hist, v3, vol_surge)
    apply_day_extremes_baseline(key, premium, day_low, day_high)
    baseline = _effective_session_baseline(key, premium, hist)
    if baseline <= 0:
        return 0.0
    peak = _session_peak.get(key, premium)
    if premium > peak:
        _session_peak[key] = premium
    return ((premium - baseline) / baseline) * 100


def _session_peak_move_pct(
    symbol: str,
    strike: float,
    side: Side,
    premium: float,
    hist: Optional[deque] = None,
    *,
    v3: float = 0.0,
    vol_surge: float = 1.0,
    prior_close: float = 0.0,
    day_low: float = 0.0,
    day_high: float = 0.0,
) -> float:
    """Peak premium vs session baseline — keeps rip visible after pullback."""
    _roll_session()
    key = _open_key(symbol, strike, side)
    seeded = apply_prior_close_baseline(key, premium, prior_close)
    apply_day_extremes_baseline(key, premium, day_low, day_high)
    if key not in _session_open and premium > 0:
        if not _is_meaningful_premium(premium):
            return 0.0
        _seed_session_baseline_from_first_poll(
            key, premium, day_low=day_low, day_high=day_high,
        )
        baseline = float(_session_open.get(key) or premium)
        peak = max(_session_peak.get(key, premium), premium)
        _session_peak[key] = peak
        if baseline > 0 and peak > baseline:
            return ((peak - baseline) / baseline) * 100
        return 0.0
    if seeded and prior_close > 0 and _is_meaningful_premium(prior_close):
        baseline = float(_session_open.get(key) or prior_close)
        peak = max(_session_peak.get(key, premium), premium)
        _session_peak[key] = peak
        return ((peak - baseline) / baseline) * 100
    _retrofit_baseline_from_spike(key, premium, hist, v3, vol_surge)
    apply_day_extremes_baseline(key, premium, day_low, day_high)
    baseline = _effective_session_baseline(key, premium, hist)
    if baseline <= 0:
        return 0.0
    peak = max(_session_peak.get(key, premium), premium)
    _session_peak[key] = peak
    note_post_low_peak(key, premium)
    return ((peak - baseline) / baseline) * 100


def note_post_low_peak(key: str, premium: float) -> None:
    """Track the highest premium printed after the current session low (call each tick).

    A new low printing now restarts the run at that low. A lower low that appeared
    without printing now (restored from the tape / candles) leaves the run unknown
    until ``merge_post_low_peak`` supplies it.
    """
    try:
        price = float(premium or 0)
        low = float(_session_low.get(key) or 0)
    except (TypeError, ValueError):
        return
    if price <= 0 or low <= 0:
        return
    _live_seen_max[key] = max(float(_live_seen_max.get(key) or 0), price)
    anchor = _post_low_anchor.get(key)
    if anchor is None:
        _post_low_anchor[key] = low
        # Nothing above this print was ever recorded -> the whole run off the low is seen.
        if float(_session_peak.get(key) or 0) <= price * 1.0001:
            _post_low_peak[key] = max(price, low)
        return
    if low < float(anchor) - 1e-9:
        _post_low_anchor[key] = low
        if price <= low * 1.02:
            # The new low is printing now: the run off it starts here.
            _post_low_peak[key] = max(price, low)
        elif low >= float(anchor) * 0.97 and key in _post_low_peak:
            # Small wick between polls: keep the run seen so far (it can only read
            # larger from the lower low -> stricter, never looser).
            _post_low_peak[key] = max(float(_post_low_peak[key]), price)
        else:
            _post_low_peak.pop(key, None)
        return
    if key in _post_low_peak:
        _post_low_peak[key] = max(float(_post_low_peak[key]), price)


def merge_post_low_peak(key: str, low: float, high_after_low: float) -> bool:
    """Merge the run off a low from an earlier window (today's tape / 1m candles).

    Applied after the earlier window's low is merged into ``_session_low``. When that
    low is the session low, every live print this process saw came after it, so the run
    off the low is the max of the window's post-low high and everything seen live.
    """
    try:
        low_v = float(low or 0)
        high_v = float(high_after_low or 0)
    except (TypeError, ValueError):
        return False
    if low_v <= 0:
        return False
    session_low = float(_session_low.get(key) or 0)
    if session_low > 0 and low_v > session_low * 1.0001:
        return False  # a lower low came later; live tracking owns the run after it
    _post_low_anchor[key] = low_v
    _post_low_peak[key] = max(low_v, high_v, float(_live_seen_max.get(key) or 0))
    return True


def session_peak_move_since_low_pct(symbol: str, strike: float, side: Side | str) -> Optional[float]:
    """% from the session low to the highest print AFTER it; None when not known."""
    _roll_session()
    if side is None or not symbol:
        return None
    try:
        side_val = side if isinstance(side, Side) else Side(str(side).upper())
    except ValueError:
        return None
    key = _open_key(symbol, float(strike or 0), side_val)
    low = float(_post_low_anchor.get(key) or 0)
    peak = _post_low_peak.get(key)
    if low <= 0 or peak is None or not _is_meaningful_premium(low):
        return None
    if abs(low - float(_session_low.get(key) or low)) > 1e-9:
        return None
    return max(0.0, (float(peak) - low) / low * 100.0)


def late_move_off_low(
    event: Any, session_move: float, settings: Any = None
) -> tuple[float, str, Optional[float]]:
    """The move "late / already ran" rules should judge, with its basis.

    When the day's peak came BEFORE the current session low (round trip), the run off
    that low is the live move — not peak/low, which can read +900 % at a fresh base.
    Returns (move, "since_low" | "session", run_off_low_or_None). Unknown order or the
    switch off -> the session move unchanged (old behaviour).
    """
    if settings is None:
        from app.config import get_settings

        settings = get_settings()
    session = float(session_move or 0)
    if event is None or not bool(getattr(settings, "late_peak_since_low_enabled", True)):
        return session, "session", None
    try:
        since_low = session_peak_move_since_low_pct(
            str(getattr(event, "symbol", "") or ""),
            float(getattr(event, "strike", 0) or 0),
            getattr(event, "side", None),
        )
    except Exception:
        return session, "session", None
    if since_low is None:
        return session, "session", None
    if since_low + 1e-6 < session:
        return since_low, "since_low", since_low
    return session, "session", since_low


def _apply_sticky_tier(strike_key: str, tier: str) -> str:
    """Retain BUILDING+ for ~90s so fast vertical candles are not lost between polls."""
    now = datetime.now(IST)
    sticky = _tier_sticky.get(strike_key)
    if sticky:
        sticky_tier, until = sticky
        if now < until and _TIER_RANK.get(sticky_tier, 0) > _TIER_RANK.get(tier, 0):
            tier = sticky_tier
    if _TIER_RANK.get(tier, 0) >= _TIER_RANK["BUILDING"]:
        hold_s = 90 if tier in ("EXPLODING", "ELITE") else 45
        prev = _tier_sticky.get(strike_key)
        best = tier
        if prev and now < prev[1] and _TIER_RANK.get(prev[0], 0) > _TIER_RANK.get(tier, 0):
            best = prev[0]
        _tier_sticky[strike_key] = (best, now + timedelta(seconds=hold_s))
        tier = best
    return tier


def _apply_sticky_score(strike_key: str, score: float, tier: str) -> float:
    """Peak-hold explosion score for a short window so bursty velocity doesn't
    flicker it below entry gates during a sustained rip. Holds for BUILDING+
    (early ICT window) and EXPLODING/ELITE; decays after the window."""
    from app.config import get_settings

    settings = get_settings()
    if not getattr(settings, "explosion_score_sticky_enabled", True):
        return score
    hold_s = float(getattr(settings, "explosion_score_sticky_seconds", 45.0) or 45.0)
    now = datetime.now(IST)
    prev = _score_sticky.get(strike_key)
    held = score
    if prev and now < prev[1]:
        held = max(score, prev[0])
    # Retain for BUILDING+ so early ICT flat→vertical doesn't flicker below gates.
    if _TIER_RANK.get(str(tier or "").upper(), 0) >= _TIER_RANK["BUILDING"] or held > score:
        _score_sticky[strike_key] = (held, now + timedelta(seconds=hold_s))
    # Tier floor only during an active sticky window (not on unrelated fresh reads).
    if prev and now < prev[1]:
        try:
            from app.engines.index_flip_session_low_capture import tier_explosion_score_floor

            tier_floor = tier_explosion_score_floor(tier)
            if tier_floor > 0:
                held = max(held, tier_floor)
        except Exception:
            pass
    return round(held, 1)


def _effective_session_move(open_move: float, peak_move: float) -> float:
    """Use peak move when price faded but intraday rip was material."""
    if peak_move <= open_move:
        return open_move
    if peak_move >= 15 and open_move < peak_move * 0.45:
        return peak_move
    return max(open_move, peak_move * 0.65)


def retained_peak_velocity_3s(symbol: str, strike: float, side: Side) -> float:
    """Public accessor — peak 3s velocity retained after vertical spike fades."""
    _roll_session()
    key = _open_key(symbol, strike, side)
    prev = _peak_velocity.get(key)
    if not prev:
        return 0.0
    from app.config import get_settings

    settings = get_settings()
    now = datetime.now(IST)
    age = (now - prev[1]).total_seconds()
    decay_s = float(getattr(settings, "velocity_peak_decay_seconds", 180) or 180)
    if age <= decay_s:
        return float(prev[0])
    return float(prev[0]) * max(0.25, 1.0 - (age - decay_s) / decay_s)


def effective_breakout_velocities(
    event: Any,
) -> tuple[float, float, dict[str, Any]]:
    """
  Live vs retained peak velocities for worst-day breakout gate.
    Uses peak velocity when session peak rip qualifies and live v3 faded.
    """
    from app.config import get_settings

    settings = get_settings()
    meta: dict[str, Any] = {}
    if event is None:
        return 0.0, 0.0, meta

    vel3 = float(getattr(event, "velocity_3s", 0) or 0)
    vel9 = float(getattr(event, "velocity_9s", 0) or 0)
    peak_move = float(getattr(event, "peak_move_pct", 0) or 0)
    peak_v3 = retained_peak_velocity_3s(
        str(getattr(event, "symbol", "") or ""),
        float(getattr(event, "strike", 0) or 0),
        getattr(event, "side", Side.CALL),
    )
    meta.update({
        "liveVelocity3s": vel3,
        "liveVelocity9s": vel9,
        "peakVelocity3s": peak_v3,
        "peakMovePct": peak_move,
    })

    min_peak = float(getattr(settings, "peak_move_explosion_min_pct", 35.0) or 35.0)
    min_vel = float(settings.worst_day_breakout_min_velocity_3s)
    if (
        getattr(settings, "worst_day_breakout_peak_velocity_bypass_enabled", True)
        and peak_move >= min_peak
        and peak_v3 >= min_vel
    ):
        eff3 = max(vel3, peak_v3)
        eff9 = max(vel9, peak_v3 * 1.1)
        meta["peakVelocityBypass"] = True
        meta["effectiveVelocity3s"] = eff3
        meta["effectiveVelocity9s"] = eff9
        return eff3, eff9, meta

    meta["effectiveVelocity3s"] = vel3
    meta["effectiveVelocity9s"] = vel9
    return vel3, vel9, meta


def peak_move_tier_ok(tier: str) -> bool:
    from app.config import get_settings

    settings = get_settings()
    min_tier = str(getattr(settings, "peak_move_explosion_min_tier", "ELITE") or "ELITE").upper()
    return _TIER_RANK.get(str(tier or "").upper(), 0) >= _TIER_RANK.get(min_tier, 4)


def apply_peak_move_score_boost(score: float, peak_move: float, tier: str) -> float:
    """Boost composite score when session peak rip was large but velocity cooled."""
    from app.config import get_settings

    settings = get_settings()
    if not getattr(settings, "peak_move_explosion_bypass_enabled", True):
        return score
    if peak_move < float(getattr(settings, "peak_move_explosion_min_pct", 35.0) or 35.0):
        return score
    if not peak_move_tier_ok(tier):
        return score
    floor = float(getattr(settings, "peak_move_explosion_score_floor", 38.0) or 38.0)
    per_pct = float(getattr(settings, "peak_move_explosion_score_boost_per_pct", 0.12) or 0.12)
    boosted = max(floor, peak_move * per_pct)
    return max(score, min(100.0, boosted))


def apply_velocity_peak_score_boost(
    score: float,
    *,
    v3: float,
    peak_v3: float,
    tier: str,
    peak_move: float = 0.0,
) -> float:
    """Boost score using retained spike velocity when live v3 has faded."""
    from app.config import get_settings

    settings = get_settings()
    if not getattr(settings, "velocity_peak_score_boost_enabled", True):
        return score
    min_v3 = float(getattr(settings, "velocity_peak_min_3s", 2.5) or 2.5)
    if peak_v3 < min_v3:
        return score
    if _TIER_RANK.get(str(tier or "").upper(), 0) < _TIER_RANK["BUILDING"]:
        return score
    blend = float(getattr(settings, "velocity_peak_score_blend", 0.55) or 0.55)
    vel_bonus = min(40.0, max(0.0, peak_v3) * 8.0) * blend
    if peak_move >= float(getattr(settings, "peak_move_explosion_min_pct", 35.0) or 35.0):
        vel_bonus += min(12.0, peak_move * 0.08)
    boosted = score + vel_bonus
    floor = float(getattr(settings, "velocity_peak_score_floor", 42.0) or 42.0)
    return max(score, min(100.0, max(boosted, floor)))


def first_lift_pad_capture_lane(
    *,
    tier: str,
    peak_move_pct: float,
    first_lift_ready: bool,
    local_base_move_pct: float,
    v_rip_ready: bool = False,
) -> bool:
    """ICT-confirmed first-lift or V-rip at 2–25% local base with peak ≥25%."""
    from app.config import get_settings

    settings = get_settings()
    if not bool(getattr(settings, "first_lift_pad_explosion_bypass_enabled", True)):
        return False
    if not (first_lift_ready or v_rip_ready):
        return False
    tier_u = str(tier or "").upper()
    if tier_u not in ("ELITE", "EXPLODING"):
        return False
    lb = float(local_base_move_pct or 0.0)
    if lb < float(getattr(settings, "first_lift_pad_local_base_min_pct", 2.0) or 2.0):
        return False
    if lb > float(getattr(settings, "first_lift_pad_local_base_max_pct", 25.0) or 25.0):
        return False
    return peak_move_pct >= float(
        getattr(settings, "first_lift_pad_explosion_min_peak_pct", 25.0) or 25.0
    )


def effective_first_lift_trade_min_score(
    *,
    tier: str,
    peak_move_pct: float,
    first_lift_ready: bool,
    local_base_move_pct: float,
    default_min: float,
    v_rip_ready: bool = False,
) -> float:
    """Align FTV first-lift sleeve with explosion pad bypass floors."""
    from app.config import get_settings

    if not first_lift_pad_capture_lane(
        tier=tier,
        peak_move_pct=peak_move_pct,
        first_lift_ready=first_lift_ready,
        local_base_move_pct=local_base_move_pct,
        v_rip_ready=v_rip_ready,
    ):
        return default_min
    settings = get_settings()
    return min(
        default_min,
        float(getattr(settings, "first_lift_pad_explosion_min_score", 24.0) or 24.0),
    )


def effective_explosion_min_score(
    *,
    tier: str,
    peak_move_pct: float = 0.0,
    daily_move_pct: float = 0.0,
    first_lift_ready: bool = False,
    local_base_move_pct: float = 0.0,
    v_rip_ready: bool = False,
) -> float:
    """Lower min score when a material session peak rip qualifies for bypass."""
    from app.config import get_settings

    settings = get_settings()
    base = float(settings.aggressive_min_explosion_score)
    if daily_move_pct >= settings.all_day_explosion_session_move_min_pct:
        base = min(base, float(settings.all_day_explosion_min_score))
    if first_lift_pad_capture_lane(
        tier=str(tier or ""),
        peak_move_pct=float(peak_move_pct or 0.0),
        first_lift_ready=first_lift_ready,
        local_base_move_pct=float(local_base_move_pct or 0.0),
        v_rip_ready=v_rip_ready,
    ):
        base = min(
            base,
            float(getattr(settings, "first_lift_pad_explosion_min_score", 24.0) or 24.0),
        )
    if not getattr(settings, "peak_move_explosion_bypass_enabled", True):
        return base
    if peak_move_pct < float(getattr(settings, "peak_move_explosion_min_pct", 35.0) or 35.0):
        return base
    if not peak_move_tier_ok(tier):
        return base
    return min(base, float(getattr(settings, "peak_move_explosion_score_floor", 38.0) or 38.0))


@dataclass
class ExplosionEvent:
    symbol: str
    side: Side
    strike: float
    premium: float
    velocity_3s: float  # % change last poll
    velocity_9s: float  # % change last 3 polls
    velocity_15s: float  # % change last 5 polls
    volume_surge: float  # ratio vs prior avg
    explosion_score: float  # 0-100 composite
    tier: str  # WATCH | BUILDING | EXPLODING | ELITE
    reason: str
    daily_move_pct: float = 0.0
    peak_move_pct: float = 0.0
    # Absolute chain volume at detection (0 when unknown). Forwarded to ICT analyze.
    volume: float = 0.0
    # ATM | ITM | OTM ("" when spot/atm unknown). Shallow-OTM strikes are monitored on
    # radar but must never be tradeable until they rotate to ATM/ITM.
    moneyness: str = ""
    expiry_fast_vertical_burst: bool = False


def _strike_key(strike: float, side: Side) -> str:
    # Normalize so 24400 and 24400.0 share one history key.
    return f"{side.value}:{float(strike)}"


def _last_known_volume(history: deque) -> float:
    for _, _, prev_vol in reversed(history):
        if prev_vol and float(prev_vol) > 0:
            return float(prev_vol)
    return 0.0


def _record(symbol: str, strike: float, side: Side, premium: float, volume: float = 0) -> None:
    if not premium or premium <= 0:
        return
    symbol = symbol.upper()
    # Roll before reading/appending history so the first tick of a new session cannot
    # calculate "3s" velocity against yesterday's final premium.
    _roll_session()
    if symbol not in _history:
        _history[symbol] = {}
    key = _strike_key(strike, side)
    if key not in _history[symbol]:
        _history[symbol][key] = deque(maxlen=MAX_HISTORY)
    hist = _history[symbol][key]
    # WS heatmap rescans pass volume=0 (no bar volume). Do NOT zero the series —
    # that collapses volume_surge and drops ICT volume_awakening mid-rip (Jul23).
    vol = float(volume or 0)
    if vol <= 0 and hist:
        vol = _last_known_volume(hist)
    now = datetime.now(IST)
    hist.append((now, premium, vol))
    _update_session_low_post_open(f"{symbol}:{key}", premium, now)
    _record_local_base(key_for_symbol(symbol, key), now, premium)


def key_for_symbol(symbol: str, strike_key: str) -> str:
    return f"{symbol.upper()}:{strike_key}"


def _record_local_base(full_key: str, ts: datetime, premium: float) -> None:
    """Append to the medium-horizon local-base history and evict stale entries."""
    if not premium or premium <= 0:
        return
    with _local_base_lock:
        dq = _local_base_hist.get(full_key)
        if dq is None:
            dq = deque(maxlen=LOCAL_BASE_HIST_MAXLEN)
            _local_base_hist[full_key] = dq
        elapsed = (ts - dq[-1][0]).total_seconds() if dq else LOCAL_BASE_SAMPLE_MIN_SECONDS
        if dq and 0 <= elapsed < LOCAL_BASE_SAMPLE_MIN_SECONDS:
            # Keep the bucket's start time. Re-stamping it with ``ts`` meant updates
            # faster than the bucket (live scans every 0.5–1 s) never closed it, so a
            # whole move collapsed into one row and coils / hold-time could not form.
            dq[-1] = (dq[-1][0], min(float(dq[-1][1]), float(premium)))
        else:
            dq.append((ts, float(premium)))
        cutoff = ts - timedelta(seconds=LOCAL_BASE_WINDOW_SECONDS + 300)
        while dq and dq[0][0] < cutoff:
            dq.popleft()


def mid_rip_armed_coil(
    *,
    session_low: float,
    armed_base: float,
    premium: float,
    session_peak: float = 0.0,
    settings: Any = None,
) -> bool:
    """True when an armed coil is a mid-move pause, not the true launch pad.

    Aug19 SENSEX 76900 PE: chart base ~80–100 ripped toward ~240, then a tight
    coil near ~162 re-armed after horizon expiry. ICT treated pad 2.6% as
    elite_base_ready while session was already ~42% off the trough.
    """
    settings = settings or __import__("app.config", fromlist=["get_settings"]).get_settings()
    if not bool(getattr(settings, "ict_armed_base_block_mid_rip_coil_enabled", True)):
        return False
    low = float(session_low or 0)
    base = float(armed_base or 0)
    live = float(premium or 0)
    if low <= 0 or base <= 0 or live <= 0:
        return False
    min_above = float(
        getattr(settings, "ict_armed_base_mid_rip_min_above_session_low_pct", 25.0)
        or 25.0
    )
    min_off = float(
        getattr(settings, "ict_armed_base_mid_rip_min_off_low_pct", 30.0) or 30.0
    )
    min_pullback = float(
        getattr(settings, "ict_armed_base_mid_rip_min_peak_pullback_pct", 35.0)
        or 35.0
    )
    above_low = (base - low) / low * 100.0
    off_low = (live - low) / low * 100.0
    if above_low < min_above or off_low < min_off:
        return False
    peak = float(session_peak or 0)
    pullback = 0.0
    if peak > live > 0:
        pullback = (peak - live) / peak * 100.0
    # Deep pullback after a completed rip can form a genuine higher base.
    if pullback >= min_pullback:
        return False
    return True


def mid_session_armed_coil_radar_retain(
    *,
    symbol: str,
    premium: float,
    armed_samples: int,
    armed_range_pct: float,
    base_relative_move_pct: float,
    session_peak: float = 0.0,
    settings: Any = None,
) -> bool:
    """Keep a flat ICT armed coil on BUILDING radar outside the momentum-rally window."""
    settings = settings or __import__("app.config", fromlist=["get_settings"]).get_settings()
    if not bool(getattr(settings, "mid_session_armed_coil_radar_enabled", True)):
        return False
    min_samples = int(
        getattr(settings, "mid_session_armed_coil_min_samples", 6) or 6
    )
    if armed_samples < min_samples:
        return False
    max_range = float(
        getattr(settings, "mid_session_armed_coil_max_armed_range_pct", 8.0) or 8.0
    )
    if armed_range_pct > max_range + 1e-6:
        return False
    try:
        from app.engines.premium_filter import premium_in_band

        if not premium_in_band(symbol, float(premium), settings=settings):
            return False
    except Exception:
        return False
    pad_lo = float(
        getattr(settings, "building_armed_prelaunch_min_base_rel_pct", 5.0) or 5.0
    )
    pad_hi = float(
        getattr(settings, "mid_session_armed_coil_max_local_move_pct", 18.0) or 18.0
    )
    base_rel = float(base_relative_move_pct or 0)
    pad_ok = pad_lo <= base_rel <= pad_hi + 1e-6
    peak = float(session_peak or 0)
    live = float(premium or 0)
    pullback_ok = False
    if peak > live > 0:
        pullback = (peak - live) / peak * 100.0
        min_pb = float(
            getattr(settings, "mid_session_armed_coil_min_peak_pullback_pct", 22.0)
            or 22.0
        )
        pullback_ok = pullback >= min_pb
    return pad_ok or pullback_ok


def mid_rip_false_early_pad(
    *,
    session_low: float,
    armed_base: float,
    premium: float,
    armed_pad_pct: float,
    session_peak: float = 0.0,
    settings: Any = None,
) -> bool:
    """Tiny 'early' pad off a mid-rip coil while far above the session trough."""
    settings = settings or __import__("app.config", fromlist=["get_settings"]).get_settings()
    if not mid_rip_armed_coil(
        session_low=session_low,
        armed_base=armed_base,
        premium=premium,
        session_peak=session_peak,
        settings=settings,
    ):
        return False
    early_hi = float(
        getattr(settings, "ict_elite_base_ready_max_move_pct", 5.0) or 5.0
    )
    # Also catch armed-launch band false early (≤15%) mid-rip.
    launch_hi = float(
        getattr(settings, "ict_armed_base_launch_max_move_pct", 15.0) or 15.0
    )
    pad = float(armed_pad_pct or 0)
    return 0 < pad <= max(early_hi, launch_hi) + 1e-6


def _session_low_proof(
    rows: list[tuple[datetime, float]],
    sess_low: float,
    live: float,
    now: datetime,
    settings: Any,
    reset_after: Optional[datetime] = None,
) -> tuple[bool, dict[str, Any]]:
    """Has the session low earned "base" status? Real proof from the tape near the low.

    Earned when no print at/below the low for ``hold`` seconds, or the premium has already
    bounced ``proven_bounce`` % off it, AND the tape shows at least ``min_samples`` prints
    within 2% of the low. Only prints after ``reset_after`` (base break / trade close)
    count. Proof fields are what the tape actually shows (never invented).

    ``proof["timingOk"]`` is the hold/bounce half alone; ``proof["supported"]`` is the
    sample half alone, so callers can tell a fresh undercut from an unseen old low.
    """
    if reset_after is not None:
        rows = [(ts, v) for ts, v in rows if ts > reset_after]
    min_support = max(
        1, int(getattr(settings, "ict_armed_base_session_low_min_samples", 1) or 1)
    )
    hold = max(0.0, float(getattr(settings, "ict_armed_base_session_low_hold_seconds", 60.0) or 0.0))
    bounce_pct = max(0.0, float(getattr(settings, "ict_armed_base_session_low_proven_bounce_pct", 5.0) or 0.0))
    near = [(ts, v) for ts, v in rows if 0 < v <= sess_low * 1.02]
    at_low = [ts for ts, v in rows if 0 < v <= sess_low * 1.0005]
    last_low_at = max(at_low) if at_low else None
    held_s = (now - last_low_at).total_seconds() if last_low_at is not None else float("inf")
    bounced = live >= sess_low * (1.0 + bounce_pct / 100.0) if sess_low > 0 else False
    if near:
        first_ts, last_ts = near[0][0], near[-1][0]
        hi = max(v for _, v in near)
        proof = {
            "first_sample_at": first_ts,
            "last_support_at": last_ts,
            "sample_count": len(near),
            "span_seconds": max(0.0, (last_ts - first_ts).total_seconds()),
            "range_pct": (hi - sess_low) / sess_low * 100.0 if sess_low > 0 else 0.0,
        }
    else:  # low is older than the tape window: it has held for the whole window
        proof = {
            "first_sample_at": now,
            "last_support_at": now,
            "sample_count": 0,
            "span_seconds": 0.0,
            "range_pct": 0.0,
        }
    proof["held_seconds"] = held_s
    timing_ok = held_s >= hold or bounced
    supported = int(proof["sample_count"]) >= min_support
    proof["timingOk"] = timing_ok
    proof["supported"] = supported
    return (timing_ok and supported), proof


@_with_local_base_lock
def armed_base_anchor(
    symbol: str,
    strike: float,
    side: Side | str,
    premium: float = 0.0,
    *,
    settings: Any = None,
) -> dict[str, Any]:
    """Return/update the causal sticky launch base for one contract and session.

    A base is armed only from samples old enough to precede the current observation.
    Once armed, it never moves upward; a repeatedly confirmed lower base may ratchet it
    down. Session roll, explicit test reset, or horizon expiry clears the contract state.
    Restored medium-horizon tape can causally rebuild this state after process startup.

    When the session/day trough is known and live premium is still near it, the
    trough itself may arm as a V-bottom pad — sparse LTP coils often miss the
    chart base (Aug19 SENSEX 76900 PE ~125).
    """
    settings = settings or __import__("app.config", fromlist=["get_settings"]).get_settings()
    if not bool(getattr(settings, "ict_armed_base_enabled", True)):
        return {"armed": False}
    if not symbol or side is None or float(strike or 0) <= 0:
        return {"armed": False}
    side_v = side if isinstance(side, Side) else Side(str(side).upper())
    key = _open_key(symbol, strike, side_v)
    rows = list(_local_base_rows(key))
    sess_low = float(_session_low.get(key) or 0)
    sess_peak = float(_session_peak.get(key) or 0)
    live = float(premium or 0)
    now = rows[-1][0] if rows else datetime.now(IST)
    horizon = max(
        60.0,
        float(getattr(settings, "ict_armed_base_horizon_seconds", 1800.0) or 1800.0),
    )
    current = _armed_base_anchors.get(key)
    if current is not None and now >= current.expires_at:
        _armed_base_anchors.pop(key, None)
        _armed_candidate_evidence.pop(key, None)
        _armed_base_reset_after[key] = current.expires_at
        current = None

    honest = bool(getattr(settings, "ict_armed_base_honest_enabled", True))
    unproven_low = False
    base_broken = False
    if honest and current is not None and sess_low > 0:
        brk = max(0.0, float(getattr(settings, "ict_armed_base_break_pct", 2.0) or 2.0))
        new_low_since_arm = not (
            current.session_low_at_arm > 0
            and sess_low >= current.session_low_at_arm - 1e-9
        )
        if new_low_since_arm and sess_low < current.premium * (1.0 - brk / 100.0):
            # Support failed: drop the base and its proof. A replacement must earn its own.
            _armed_base_anchors.pop(key, None)
            _armed_candidate_evidence.pop(key, None)
            at_low = [ts for ts, v in rows if 0 < v <= sess_low * 1.0005]
            _armed_base_reset_after[key] = (min(at_low) if at_low else now) - timedelta(microseconds=1)
            current = None
            base_broken = True

    lookback = max(
        60.0,
        float(getattr(settings, "ict_armed_base_lookback_seconds", 900.0) or 900.0),
    )
    exclude = max(
        0.0,
        float(getattr(settings, "ict_armed_base_exclude_recent_seconds", 3.0) or 3.0),
    )
    lo_cut = now - timedelta(seconds=lookback)
    reset_after = _armed_base_reset_after.get(key)
    if reset_after is not None and reset_after > lo_cut:
        lo_cut = reset_after
    hi_cut = now - timedelta(seconds=exclude)
    samples = [
        (ts, float(value))
        for ts, value in rows
        if (
            lo_cut <= ts <= hi_cut
            and (reset_after is None or ts > reset_after)
            and _is_meaningful_premium(value, settings)
        )
    ]
    min_samples = max(
        3,
        int(getattr(settings, "ict_armed_base_min_samples", 6) or 6),
    )
    min_span = max(
        0.0,
        float(getattr(settings, "ict_armed_base_min_span_seconds", 15.0) or 15.0),
    )
    max_range = max(
        0.5,
        float(getattr(settings, "ict_armed_base_max_range_pct", 5.0) or 5.0),
    )

    candidate: Optional[ArmedBaseAnchor] = None
    if len(samples) >= min_samples:
        # Use the newest qualifying coil. This can establish a genuinely new base after
        # horizon expiry without allowing an old low to contaminate the new session leg.
        for start in range(len(samples) - min_samples, -1, -1):
            cluster = samples[start:]
            low = min(value for _, value in cluster)
            high = max(value for _, value in cluster)
            span = (cluster[-1][0] - cluster[0][0]).total_seconds()
            range_pct = ((high - low) / low * 100.0) if low > 0 else 999.0
            if span >= min_span and range_pct <= max_range:
                candidate = ArmedBaseAnchor(
                    premium=low,
                    armed_at=now,
                    expires_at=now + timedelta(seconds=horizon),
                    first_sample_at=cluster[0][0],
                    last_support_at=cluster[-1][0],
                    sample_count=len(cluster),
                    span_seconds=span,
                    range_pct=range_pct,
                )
                break

    mid_rip_rejected = False
    if candidate is not None and mid_rip_armed_coil(
        session_low=sess_low,
        armed_base=candidate.premium,
        premium=live or candidate.premium,
        session_peak=sess_peak,
        settings=settings,
    ):
        # Mid-rip pause after a real trough expansion is not a launch pad.
        candidate = None
        mid_rip_rejected = True

    # Already-armed mid-rip coils (horizon kept them sticky) must not keep minting
    # false early entries — drop them so structure falls back to session/swing low.
    if current is not None and mid_rip_armed_coil(
        session_low=sess_low,
        armed_base=current.premium,
        premium=live or current.premium,
        session_peak=sess_peak,
        settings=settings,
    ):
        _armed_base_anchors.pop(key, None)
        _armed_candidate_evidence.pop(key, None)
        current = None
        mid_rip_rejected = True

    # V-bottom session/day trough: arm while still near the low so elite/armed
    # launch can fire off ~125 instead of waiting for a tight poll coil (or a
    # later mid-rip pause).
    if (
        current is None
        and candidate is None
        and bool(getattr(settings, "ict_armed_base_session_low_arm_enabled", True))
        and sess_low > 0
        and live > 0
        and _is_meaningful_premium(sess_low, settings)
    ):
        max_near = float(
            getattr(settings, "ict_armed_base_session_low_arm_max_move_pct", 12.0)
            or 12.0
        )
        off_low = (live - sess_low) / sess_low * 100.0
        if 0.0 <= off_low <= max_near and not mid_rip_armed_coil(
            session_low=sess_low,
            armed_base=sess_low,
            premium=live,
            session_peak=sess_peak,
            settings=settings,
        ):
            if honest:
                earned, proof = _session_low_proof(
                    rows, sess_low, live, now, settings, reset_after=reset_after
                )
                if earned:
                    candidate = ArmedBaseAnchor(
                        premium=float(sess_low),
                        armed_at=now,
                        expires_at=now + timedelta(seconds=horizon),
                        first_sample_at=proof["first_sample_at"],
                        last_support_at=proof["last_support_at"],
                        sample_count=int(proof["sample_count"]),
                        span_seconds=float(proof["span_seconds"]),
                        range_pct=float(proof["range_pct"]),
                    )
                else:
                    unproven_low = True
            else:
                candidate = ArmedBaseAnchor(
                    premium=float(sess_low),
                    armed_at=now,
                    expires_at=now + timedelta(seconds=horizon),
                    first_sample_at=now - timedelta(seconds=max(min_span, 15.0)),
                    last_support_at=now - timedelta(seconds=exclude + 1.0),
                    sample_count=max(min_samples, 6),
                    span_seconds=max(min_span, 15.0),
                    range_pct=0.0,
                )

    if current is None and candidate is not None:
        # Prefer the deeper session trough over a higher poll coil while still
        # near the V-base (chart 125 vs a noisy 126–128 coil).
        max_near = float(
            getattr(settings, "ict_armed_base_session_low_arm_max_move_pct", 12.0)
            or 12.0
        )
        swap_proof: Optional[dict[str, Any]] = None
        swap_ok = True
        if (
            honest
            and sess_low > 0
            and live > 0
            and candidate.premium > sess_low
        ):
            swap_ok, swap_proof = _session_low_proof(
                rows, sess_low, live, now, settings, reset_after=reset_after
            )
        if (
            swap_ok
            and bool(getattr(settings, "ict_armed_base_session_low_arm_enabled", True))
            and sess_low > 0
            and live > 0
            and candidate.premium > sess_low
            and (live - sess_low) / sess_low * 100.0 <= max_near
            and not mid_rip_armed_coil(
                session_low=sess_low,
                armed_base=sess_low,
                premium=live,
                session_peak=sess_peak,
                settings=settings,
            )
        ):
            if swap_proof is not None:
                candidate = ArmedBaseAnchor(
                    premium=float(sess_low),
                    armed_at=candidate.armed_at,
                    expires_at=candidate.expires_at,
                    first_sample_at=min(candidate.first_sample_at, swap_proof["first_sample_at"]),
                    last_support_at=max(candidate.last_support_at, swap_proof["last_support_at"]),
                    sample_count=max(candidate.sample_count, int(swap_proof["sample_count"])),
                    span_seconds=max(candidate.span_seconds, float(swap_proof["span_seconds"])),
                    range_pct=max(
                        candidate.range_pct,
                        (candidate.premium - sess_low) / sess_low * 100.0,
                    ),
                )
            else:
                candidate = ArmedBaseAnchor(
                    premium=float(sess_low),
                    armed_at=candidate.armed_at,
                    expires_at=candidate.expires_at,
                    first_sample_at=candidate.first_sample_at,
                    last_support_at=candidate.last_support_at,
                    sample_count=max(candidate.sample_count, min_samples),
                    span_seconds=max(candidate.span_seconds, min_span),
                    range_pct=0.0,
                )
        elif not swap_ok and not (swap_proof or {}).get("timingOk", False):
            # (An old low with no supporting prints is not an undercut: keep the coil.)
            brk = max(0.0, float(getattr(settings, "ict_armed_base_break_pct", 2.0) or 2.0))
            if sess_low < candidate.premium * (1.0 - brk / 100.0):
                # A fresh low has already undercut this coil: it is not support.
                candidate = None
                unproven_low = True
    if current is None and candidate is not None:
        current = candidate
        current.session_low_at_arm = sess_low
        _armed_base_anchors[key] = current
    elif current is not None and candidate is not None:
        ratchet = max(
            0.0,
            float(getattr(settings, "ict_armed_base_min_ratchet_pct", 2.0) or 2.0),
        )
        if candidate.premium <= current.premium * (1.0 - ratchet / 100.0):
            candidate.armed_at = current.armed_at
            candidate.expires_at = now + timedelta(seconds=horizon)
            candidate.session_low_at_arm = sess_low
            current = candidate
            _armed_base_anchors[key] = current

    # Session/day trough can deepen after the first arm print — always pull the
    # sticky base down to the true V-low while live is still near it.
    if (
        current is not None
        and bool(getattr(settings, "ict_armed_base_session_low_arm_enabled", True))
        and sess_low > 0
        and live > 0
        and sess_low < current.premium - 1e-9
    ):
        max_near = float(
            getattr(settings, "ict_armed_base_session_low_arm_max_move_pct", 12.0)
            or 12.0
        )
        off_low = (live - sess_low) / sess_low * 100.0
        if 0.0 <= off_low <= max_near and not mid_rip_armed_coil(
            session_low=sess_low,
            armed_base=sess_low,
            premium=live,
            session_peak=sess_peak,
            settings=settings,
        ):
            proof: Optional[dict[str, Any]] = None
            if honest:
                # A small fresh undercut, or an older lower low. Pull the base down only
                # when the tape actually shows prints near that low (never zero support).
                _, proof = _session_low_proof(
                    rows, sess_low, live, now, settings, reset_after=reset_after
                )
            if proof is not None and not proof.get("supported"):
                pass  # unseen low: keep the armed coil as it is
            elif proof is not None:
                current = ArmedBaseAnchor(
                    premium=float(sess_low),
                    armed_at=current.armed_at,
                    expires_at=now + timedelta(seconds=horizon),
                    first_sample_at=min(current.first_sample_at, proof["first_sample_at"]),
                    last_support_at=max(current.last_support_at, proof["last_support_at"]),
                    sample_count=max(current.sample_count, int(proof["sample_count"])),
                    span_seconds=max(current.span_seconds, float(proof["span_seconds"])),
                    range_pct=max(
                        float(proof["range_pct"]),
                        (current.premium - sess_low) / sess_low * 100.0,
                    ),
                    session_low_at_arm=sess_low,
                )
            else:
                current = ArmedBaseAnchor(
                    premium=float(sess_low),
                    armed_at=current.armed_at,
                    expires_at=now + timedelta(seconds=horizon),
                    first_sample_at=current.first_sample_at,
                    last_support_at=now - timedelta(seconds=exclude + 1.0),
                    sample_count=max(current.sample_count, min_samples),
                    span_seconds=max(current.span_seconds, min_span),
                    range_pct=0.0,
                )
            _armed_base_anchors[key] = current

    if current is None and not rows and not mid_rip_rejected:
        return {"armed": False}

    out = current.to_dict(premium) if current is not None else {"armed": False}
    if current is None and unproven_low:
        out["unprovenLow"] = True
    if base_broken:
        out["baseBroken"] = True
    if sess_low > 0:
        out["sessionLow"] = round(sess_low, 2)
    if mid_rip_rejected:
        out["midRipCoil"] = True
    if current is not None and sess_low > 0 and abs(
        current.premium - sess_low
    ) <= max(0.01, sess_low * 0.005):
        out["sessionLowArmed"] = True
    return out


def enrich_alert_armed_evidence(alert: dict[str, Any] | None) -> dict[str, Any]:
    """Merge persisted armed-candidate tape into a live alert when fields are stale.

    Radar alerts often carry ``volume=0`` on a later poll while ``ictArmedEvidence``
    still holds the causal volume/velocity proof from the pre-arm window.
    """
    if not isinstance(alert, dict):
        return {}
    row = dict(alert)
    persisted = (
        dict(row.get("ictArmedEvidence") or {})
        if row.get("ictBaseArmed")
        and str((row.get("ictArmedEvidence") or {}).get("armedAt") or "")
        == str(row.get("ictBaseArmedAt") or "")
        else {}
    )
    if not persisted:
        return row

    vol = float(persisted.get("volume") or 0)
    flow_denied = any(
        name in row and row.get(name) is False
        for name in ("orderflowConfirmed", "optionCvdBuying")
    )
    if vol > 0 and not flow_denied:
        if float(row.get("volume") or 0) <= 0:
            row["volume"] = vol
        if float(row.get("absoluteVolume") or 0) <= 0:
            row["absoluteVolume"] = vol
    for field in ("velocity3s", "velocity9s", "explosionScore", "flatVerticalQuality"):
        try:
            persisted_val = float(persisted.get(field) or 0)
        except (TypeError, ValueError):
            persisted_val = 0.0
        if persisted_val > 0:
            try:
                current_val = float(row.get(field) or 0)
            except (TypeError, ValueError):
                current_val = 0.0
            if current_val < persisted_val:
                row[field] = persisted_val
    if persisted.get("orderflowConfirmed") and not flow_denied:
        row["orderflowConfirmed"] = True
    if persisted.get("volumeAwakening") and row.get("volumeAwaken") is not False:
        row["ictVolumeAwakening"] = True
        row["volumeAwaken"] = True
    return row


@_with_local_base_lock
def align_armed_candidate_evidence(
    symbol: str,
    strike: float,
    side: Side | str,
    evidence: dict[str, Any],
) -> dict[str, Any]:
    """Persist causal prearmed proof while the same launch anchor is active."""
    side_v = side if isinstance(side, Side) else Side(str(side).upper())
    key = _open_key(symbol, strike, side_v)
    anchor = _armed_base_anchors.get(key)
    if anchor is None:
        _armed_candidate_evidence.pop(key, None)
        return {}
    armed_at = anchor.armed_at.isoformat()
    current = _armed_candidate_evidence.get(key)
    if current is None or current.get("armedAt") != armed_at:
        current = {"armedAt": armed_at}
    numeric_fields = (
        "explosionScore",
        "flatVerticalQuality",
        "tradeQualityScore",
        "velocity3s",
        "velocity9s",
        "volume",
        "helperCount",
        "sampleCount",
        "spanSeconds",
    )
    for name in numeric_fields:
        try:
            current[name] = max(
                float(current.get(name) or 0),
                float(evidence.get(name) or 0),
            )
        except (TypeError, ValueError):
            continue
    for name in (
        "orderflowConfirmed",
        "volumeAwakening",
        "firstLift",
        "armedLaunch",
        "eliteBaseReady",
        "flatThenVertical",
        "activeBreakout",
    ):
        current[name] = bool(current.get(name) or evidence.get(name))
    _armed_candidate_evidence[key] = current
    return dict(current)


@_with_local_base_lock
def consume_armed_base_anchor(
    symbol: str,
    strike: float,
    side: Side | str,
    *,
    closed_at: datetime,
) -> dict[str, Any]:
    """Consume one contract anchor after its FTV trade closes.

    The medium-horizon tape remains available to the exhausted-peak guard, but a
    replacement anchor can only be built from samples strictly after the close.
    """
    side_v = side if isinstance(side, Side) else Side(str(side).upper())
    key = _open_key(symbol, strike, side_v)
    reset_after = closed_at
    if reset_after.tzinfo is None:
        reset_after = reset_after.replace(tzinfo=IST)
    else:
        reset_after = reset_after.astimezone(IST)
    consumed = _armed_base_anchors.pop(key, None)
    _armed_candidate_evidence.pop(key, None)
    prior_reset = _armed_base_reset_after.get(key)
    if prior_reset is None or reset_after > prior_reset:
        _armed_base_reset_after[key] = reset_after
    return {
        "consumed": consumed is not None,
        "key": key,
        "resetAfter": _armed_base_reset_after[key].isoformat(),
    }


def local_base_premium(
    symbol: str,
    strike: float,
    side: Side | str,
    *,
    window_seconds: Optional[int] = None,
    exclude_recent_seconds: Optional[int] = None,
) -> float:
    """Recent swing-low / support the current leg launched from (local base).

    Trailing-window minimum over ~30 min, excluding the last breakout seconds so the
    base is the consolidation, not the rip itself. This is the local pad for entry/chase
    timing — far more accurate than the full-session low on a choppy base.
    """
    if side is None or not symbol:
        return 0.0
    side_val = side if isinstance(side, Side) else Side(str(side).upper())
    full_key = _open_key(symbol, strike, side_val)
    dq = _local_base_rows(full_key)
    if not dq:
        return 0.0
    if window_seconds is None:
        try:
            from app.engines.expiry_cycle_local_base import resolve_local_base_window_seconds

            window = resolve_local_base_window_seconds(symbol=symbol.upper())
        except Exception:
            window = LOCAL_BASE_WINDOW_SECONDS
    else:
        window = int(window_seconds)
    excl = int(
        exclude_recent_seconds
        if exclude_recent_seconds is not None
        else LOCAL_BASE_EXCLUDE_RECENT_SECONDS
    )
    now = dq[-1][0]
    lo_cut = now - timedelta(seconds=window)
    hi_cut = now - timedelta(seconds=excl)
    vals = [p for (ts, p) in dq if lo_cut <= ts <= hi_cut and _is_meaningful_premium(p)]
    if not vals:
        # The only samples are in the live breakout tail, so the launch pad is unknown.
        # Treating the rip itself as its base understates chase distance.
        return 0.0
    return min(vals) if vals else 0.0


def recent_premium_run(
    symbol: str,
    strike: float,
    side: Side | str,
    *,
    lookback_seconds: float,
) -> dict[str, float]:
    """Recent premium run over ``lookback_seconds`` from detector history.

    Returns {run, low, high, current, off_low}: the fraction the premium ran (high-low)/low
    within the window, the window low/high, the latest premium, and how far the latest is off
    the window low. Used to detect chasing the EXHAUSTION of a completed move — a near-base
    entry has current≈low (off_low≈0), a chase has current near the window high after a big run.
    """
    out = {"run": 0.0, "low": 0.0, "high": 0.0, "current": 0.0, "off_low": 0.0}
    if side is None or not symbol:
        return out
    side_val = side if isinstance(side, Side) else Side(str(side).upper())
    dq = _local_base_rows(_open_key(symbol, strike, side_val))
    if not dq:
        return out
    now = dq[-1][0]
    lo_cut = now - timedelta(seconds=float(lookback_seconds))
    vals = [p for (ts, p) in dq if ts >= lo_cut and _is_meaningful_premium(p)]
    if len(vals) < 2:
        return out
    low = min(vals)
    high = max(vals)
    current = float(dq[-1][1])
    if low <= 0:
        return out
    out["low"] = low
    out["high"] = high
    out["current"] = current
    out["run"] = (high - low) / low
    out["off_low"] = (current - low) / low
    return out


def option_premium_series(
    symbol: str,
    strike: float,
    side: Side | str,
    *,
    lookback_seconds: float = 900.0,
) -> list[tuple[float, float]]:
    """Recent (epoch_seconds, premium) samples for one contract, for OHLC bucketing.

    Used by the option-level decisive-breakout (GainzAlgo) signal — the premium tape is the
    only per-contract candle source we have (indices carry no option-level candles).
    """
    if side is None or not symbol:
        return []
    side_val = side if isinstance(side, Side) else Side(str(side).upper())
    dq = _local_base_rows(_open_key(symbol, strike, side_val))
    if not dq:
        return []
    now = dq[-1][0]
    lo_cut = now - timedelta(seconds=float(lookback_seconds))
    return [
        (ts.timestamp(), float(p))
        for (ts, p) in dq
        if ts >= lo_cut and _is_meaningful_premium(p)
    ]


def post_close_base_reacceleration(
    symbol: str,
    strike: float,
    side: Side | str,
    *,
    closed_at: datetime,
    current_premium: float,
    velocity_3s: float,
    min_base_samples: int = 3,
    min_base_span_seconds: float = 6.0,
    base_cluster_tolerance_pct: float = 5.0,
    min_reacceleration_pct: float = 8.0,
    min_velocity_3s: float = 1.5,
) -> tuple[bool, dict[str, float | int | bool]]:
    """Prove a fresh post-close base and renewed acceleration from detector history."""
    side_val = side if isinstance(side, Side) else Side(str(side).upper())
    samples = list(_local_base_rows(_open_key(symbol, strike, side_val)))
    if closed_at.tzinfo is None:
        closed_at = closed_at.replace(tzinfo=IST)
    fresh = [
        (ts if ts.tzinfo else ts.replace(tzinfo=IST), float(premium))
        for ts, premium in samples
        if (ts if ts.tzinfo else ts.replace(tzinfo=IST)) > closed_at
        and float(premium or 0) > 0
    ]
    meta: dict[str, float | int | bool] = {
        "freshSamples": len(fresh),
        "newBaseReacceleration": False,
    }
    if len(fresh) < max(2, int(min_base_samples)):
        return False, meta

    base = min(premium for _, premium in fresh)
    tolerance = base * (1.0 + max(0.0, base_cluster_tolerance_pct) / 100.0)
    base_samples = [(ts, premium) for ts, premium in fresh if premium <= tolerance]
    base_span = (
        (base_samples[-1][0] - base_samples[0][0]).total_seconds()
        if len(base_samples) >= 2
        else 0.0
    )
    reacceleration = (
        (float(current_premium or 0) - base) / base * 100.0
        if base > 0
        else 0.0
    )
    proven = bool(
        len(base_samples) >= max(2, int(min_base_samples))
        and base_span >= max(0.0, float(min_base_span_seconds))
        and reacceleration >= max(0.0, float(min_reacceleration_pct))
        and float(velocity_3s or 0) >= float(min_velocity_3s)
    )
    meta.update(
        {
            "basePremium": round(base, 2),
            "baseSamples": len(base_samples),
            "baseSpanSeconds": round(base_span, 1),
            "reaccelerationPct": round(reacceleration, 2),
            "velocity3s": round(float(velocity_3s or 0), 3),
            "newBaseReacceleration": proven,
        }
    )
    return proven, meta


def post_close_local_base_consolidation(
    symbol: str,
    strike: float,
    side: Side | str,
    *,
    closed_at: datetime,
    current_premium: float,
    exclude_recent_seconds: int = LOCAL_BASE_EXCLUDE_RECENT_SECONDS,
    min_consolidation_span_seconds: float = 90.0,
    base_cluster_tolerance_pct: float = 8.0,
) -> tuple[bool, dict[str, float | int | bool]]:
    """Midday post-win base: swing low after close + minimum chop span before the lift tail."""
    side_val = side if isinstance(side, Side) else Side(str(side).upper())
    samples = list(_local_base_rows(_open_key(symbol, strike, side_val)))
    if closed_at.tzinfo is None:
        closed_at = closed_at.replace(tzinfo=IST)
    post: list[tuple[datetime, float]] = []
    for ts, premium in samples:
        ts_ist = ts if ts.tzinfo else ts.replace(tzinfo=IST)
        if ts_ist <= closed_at or float(premium or 0) <= 0:
            continue
        post.append((ts_ist, float(premium)))
    meta: dict[str, float | int | bool] = {
        "postCloseSamples": len(post),
        "postCloseLocalPadFallback": False,
    }
    if len(post) < 4:
        return False, meta

    now_ts = post[-1][0]
    hi_cut = now_ts - timedelta(seconds=int(exclude_recent_seconds))
    base_vals = [p for ts, p in post if ts <= hi_cut]
    if not base_vals:
        return False, meta
    base = min(base_vals)
    tolerance = base * (1.0 + max(0.0, float(base_cluster_tolerance_pct)) / 100.0)
    base_times = [ts for ts, p in post if ts <= hi_cut and p <= tolerance]
    span = (
        (max(base_times) - min(base_times)).total_seconds()
        if len(base_times) >= 2
        else 0.0
    )
    reacceleration = (
        (float(current_premium or 0) - base) / base * 100.0
        if base > 0
        else 0.0
    )
    proven = bool(
        span >= max(0.0, float(min_consolidation_span_seconds))
        and base > 0
    )
    meta.update(
        {
            "basePremium": round(base, 2),
            "consolidationSpanSeconds": round(span, 1),
            "reaccelerationPct": round(reacceleration, 2),
            "postCloseLocalPadFallback": proven,
            "newBaseReacceleration": proven,
        }
    )
    return proven, meta


def local_base_relative_move_pct(
    symbol: str,
    strike: float,
    side: Side | str,
    premium: float,
    *,
    window_seconds: Optional[int] = None,
    exclude_recent_seconds: Optional[int] = None,
) -> float:
    """% the premium is above its recent local base (swing low)."""
    if not _is_meaningful_premium(premium):
        return 0.0
    base = local_base_premium(
        symbol, strike, side,
        window_seconds=window_seconds, exclude_recent_seconds=exclude_recent_seconds,
    )
    if not _is_meaningful_premium(base) or premium <= base:
        return 0.0
    return ((float(premium) - base) / base) * 100.0


def _velocity(history: deque, polls_back: int) -> float:
    if len(history) < 2 or polls_back <= 0:
        return 0.0
    current_row = history[-1]
    try:
        target = current_row[0] - timedelta(seconds=float(polls_back * 3))
        prior_row = next(
            row for row in reversed(list(history)[:-1])
            if row[0] <= target
        )
    except (AttributeError, TypeError, StopIteration):
        return 0.0
    current = current_row[1]
    prior = prior_row[1]
    if not prior or prior <= 0:
        return 0.0
    # Poll-count velocity is only valid while samples are fresh. After a feed/network
    # pause, treating a multi-minute move as 3s/9s heat creates false explosions.
    try:
        elapsed = (current_row[0] - prior_row[0]).total_seconds()
    except (AttributeError, TypeError):
        return 0.0
    max_elapsed = max(12.0, float(polls_back * 6 + 6))
    if elapsed < 0 or elapsed > max_elapsed:
        return 0.0
    return ((current - prior) / prior) * 100


def _volume_surge(history: deque) -> float:
    if len(history) < 4:
        return 1.0
    recent_vol = sum(h[2] for h in list(history)[-2:]) / 2
    prior_vol = sum(h[2] for h in list(history)[-6:-2]) / max(1, len(list(history)[-6:-2]))
    if prior_vol <= 0:
        return 1.0 if recent_vol > 0 else 1.0
    return recent_vol / prior_vol


def _volume_surge_with_chain(volume: float, history: deque, settings) -> float:
    """Blend poll history with chain volume — catches flat-then-vertical rips at 14:00."""
    hist_surge = _volume_surge(history)
    min_vol = int(getattr(settings, "explosion_volume_awaken_min", 25000) or 25000)
    min_v3 = float(
        getattr(settings, "explosion_volume_awaken_min_velocity_3s", 1.0) or 1.0
    )
    live_v3 = _velocity(history, 1)
    # Option-chain volume is cumulative for the day. High absolute volume alone is not
    # a new surge; require either measurable premium heat or expansion in poll history.
    chain_volume_live = live_v3 >= min_v3 or hist_surge > 1.2
    if volume >= min_vol and chain_volume_live:
        if hist_surge <= 1.2:
            return max(hist_surge, 2.5)
        return max(hist_surge, 1.8)
    if volume >= min_vol * 0.4 and hist_surge >= 1.5:
        return max(hist_surge, 2.0)
    return hist_surge


def _volume_awakening(
    volume: float,
    v3: float,
    open_move: float,
    settings,
) -> bool:
    """Flat base all session then sudden volume bar — wake before full velocity builds."""
    min_vol = int(getattr(settings, "explosion_volume_awaken_min", 25000) or 25000)
    min_v3 = float(getattr(settings, "explosion_volume_awaken_min_velocity_3s", 1.0) or 1.0)
    if volume < min_vol:
        return False
    return v3 >= min_v3 or open_move >= settings.open_premium_min_move_pct


def _apply_min_strike_half_width_scan(symbol: str, settings: Any, base: float) -> float:
    """Floor ATM±scan in strike steps so WS/radar never clip to <N listed strikes."""
    min_steps = int(getattr(settings, "explosion_scan_strike_half_width_min", 0) or 0)
    if min_steps <= 0:
        return base
    try:
        from app.engines.moneyness import strike_step

        return max(base, float(strike_step(symbol)) * min_steps)
    except Exception:
        return base


def resolve_explosion_scan_range(
    symbol: str,
    settings=None,
    *,
    tight_scan: bool | None = None,
    expiry_day: bool | None = None,
) -> float:
    """
    ATM ± range for chain scan — wider on SENSEX.

    On expiry with ITM monitor enabled, keep a wide enough band to cover most
    ITM CE/PE (not the old worst-day 500pt clamp that missed deep ITM rips).
    Worst-day tight scan only applies when expiry ITM monitor is off.

    When ``expiry_day`` is True for a symbol, always use the ITM monitor band
    for that scan — do not rely on the global ``any_expiry_session_active`` cache
    (Aug26 afternoon: ATM 77600 detected 77600–77800 but 78200+ clipped at 500pt).
    """
    from app.config import get_settings

    settings = settings or get_settings()
    if expiry_day:
        itm_monitor = bool(getattr(settings, "expiry_itm_monitor_enabled", True))
        if itm_monitor:
            try:
                from app.engines.expiry_day_guards import resolve_expiry_itm_scan_range

                return _apply_min_strike_half_width_scan(
                    symbol, settings, resolve_expiry_itm_scan_range(symbol),
                )
            except Exception:
                if symbol.upper() == "SENSEX":
                    base = float(getattr(settings, "expiry_sensex_itm_scan_range", 1200) or 1200)
                else:
                    base = float(getattr(settings, "expiry_itm_scan_range", 800) or 800)
                return _apply_min_strike_half_width_scan(symbol, settings, base)
        if symbol.upper() == "SENSEX":
            base = float(getattr(settings, "explosion_sensex_worst_day_scan_range", 500) or 500)
        else:
            base = float(getattr(settings, "explosion_worst_day_scan_range", 500) or 500)
        return _apply_min_strike_half_width_scan(symbol, settings, base)

    if tight_scan is None:
        try:
            from app.engines.expiry_day_guards import any_expiry_session_active

            tight_scan = any_expiry_session_active()
        except Exception:
            tight_scan = False

    if tight_scan:
        itm_monitor = bool(getattr(settings, "expiry_itm_monitor_enabled", True))
        if itm_monitor:
            try:
                from app.engines.expiry_day_guards import resolve_expiry_itm_scan_range

                return _apply_min_strike_half_width_scan(
                    symbol, settings, resolve_expiry_itm_scan_range(symbol),
                )
            except Exception:
                if symbol.upper() == "SENSEX":
                    base = float(getattr(settings, "expiry_sensex_itm_scan_range", 1200) or 1200)
                else:
                    base = float(getattr(settings, "expiry_itm_scan_range", 800) or 800)
                return _apply_min_strike_half_width_scan(symbol, settings, base)
        if symbol.upper() == "SENSEX":
            base = float(getattr(settings, "explosion_sensex_worst_day_scan_range", 500) or 500)
        else:
            base = float(getattr(settings, "explosion_worst_day_scan_range", 500) or 500)
        return _apply_min_strike_half_width_scan(symbol, settings, base)

    base = float(getattr(settings, "explosion_scan_range", 800) or 800)
    if symbol.upper() == "SENSEX":
        sensex_range = float(getattr(settings, "explosion_sensex_scan_range", 1500) or 1500)
        base = max(base, sensex_range)
    try:
        from app.engines.morning_premium_capture import in_all_day_explosion_window

        if in_all_day_explosion_window():
            base *= 1.15
    except Exception:
        pass
    return _apply_min_strike_half_width_scan(symbol, settings, base)


def _expiry_open_near_atm_shallow_otm(
    symbol: str,
    strike: float,
    spot: float,
    atm: float,
    moneyness: str,
    settings: Any,
) -> bool:
    """One listed strike beyond ATM — 22800 PE when spot/ATM ~22850 at open."""
    from app.engines.moneyness import strike_step

    if str(moneyness or "").upper() != "OTM":
        return True
    if not bool(getattr(settings, "expiry_open_shallow_otm_trough_enabled", True)):
        return False
    step = strike_step(symbol)
    tolerance = float(
        getattr(settings, "moneyness_atm_tolerance_points", step) or step
    )
    shallow_steps = int(
        getattr(settings, "explosion_shallow_otm_history_steps", 1) or 1
    )
    return abs(float(strike) - float(atm)) <= tolerance + step * max(0, shallow_steps)


def _open_premium_move_threshold(
    settings: Any,
    *,
    open_window: bool,
    expiry_day: bool,
    near_atm: bool,
) -> float:
    base = float(getattr(settings, "open_premium_min_move_pct", 25.0) or 25.0)
    if not (open_window and expiry_day and near_atm):
        return base
    relax = float(
        getattr(settings, "expiry_open_premium_relax_move_pct", 15.0) or 15.0
    )
    return min(base, relax)


def _premium_ok_for_scan(
    premium: float,
    open_move: float,
    settings,
    *,
    symbol: str = "",
    expiry_day: bool = False,
    moneyness: str = "",
    open_window: bool = False,
    near_atm: bool = False,
    peak_move: float = 0.0,
    trough_off_low: float = 0.0,
) -> bool:
    """Allow sub-min premium when session move is explosive (deep OTM rips).

    When ATM+ITM-only scan is on, never bypass the main premium band — cheap
    deep-OTM noise must not dominate radar over near-base ATM/ITM.
    """
    lift = max(open_move, peak_move, float(trough_off_low or 0))
    sym = str(symbol or "").upper()
    if premium_in_band(
        premium,
        mode="explosion",
        peak_move_pct=lift,
        symbol=sym or None,
        expiry_day_hint=bool(expiry_day and sym == "NIFTY"),
    ):
        return True
    if open_window and expiry_day and near_atm:
        floor = float(
            getattr(settings, "expiry_open_cheap_premium_min_inr", 10.0) or 10.0
        )
        relax_peak = float(
            getattr(settings, "expiry_open_cheap_rip_min_peak_pct", 15.0) or 15.0
        )
        max_prem = max(
            float(settings.explosion_max_premium_inr or settings.max_option_premium_inr),
            float(getattr(settings, "explosion_ict_max_premium_inr", 0) or 0),
        )
        if premium >= floor and lift >= relax_peak and premium <= max_prem:
            return True
    # Expiry deep ITM — intrinsic premium exceeds ₹650 before the vertical prints.
    if expiry_day and str(moneyness or "").upper() == "ITM":
        itm_ceil = float(
            getattr(settings, "expiry_itm_explosion_scan_max_premium_inr", 900.0) or 900.0
        )
        floor = float(getattr(settings, "expiry_day_min_option_premium_inr", 15.0) or 15.0)
        if open_window and near_atm:
            floor = min(
                floor,
                float(getattr(settings, "expiry_open_cheap_premium_min_inr", 10.0) or 10.0),
            )
        if floor <= premium <= itm_ceil:
            return True
    if bool(getattr(settings, "explosion_scan_atm_itm_only", True)):
        return False
    min_deep = float(getattr(settings, "explosion_deep_otm_min_premium_inr", 18.0))
    if premium < min_deep:
        return False
    max_prem = settings.explosion_max_premium_inr or settings.max_option_premium_inr
    if open_move >= settings.all_day_explosion_session_move_min_pct:
        return premium <= max(max_prem, 500.0)
    if open_move >= settings.open_premium_min_move_pct:
        return premium <= max_prem
    return False


def _expiry_trough_first_tick_scan_ok(
    *,
    symbol: str,
    strike: float,
    side: Side,
    premium: float,
    hist: Optional[deque],
    expiry_day: bool,
    near_atm: bool,
    moneyness: str,
    day_low: float,
    settings: Any,
) -> tuple[bool, float]:
    """First-tick radar when chain day-low seeds a trough and LTP lifts off it.

    Aug26 SENSEX 77800 PE: V from ~₹95 at 10:00 was invisible until 10:55 because
    hist < 2 required open_move >= 25% while off-low was only ~5–12%.
    """
    if not bool(getattr(settings, "expiry_trough_scan_enabled", True)):
        return False, 0.0
    from app.engines.session_timing import in_open_premium_window

    open_window = in_open_premium_window()
    open_all = open_window and bool(
        getattr(settings, "open_premium_shallow_otm_all_sessions_enabled", True)
    )
    money_u = str(moneyness or "").upper()
    if money_u == "OTM":
        expiry_otm = expiry_day and bool(
            getattr(settings, "expiry_open_shallow_otm_trough_enabled", True)
        )
        if not (expiry_otm or open_all):
            return False, 0.0
    elif not near_atm:
        return False, 0.0
    if not expiry_day and not (open_all and (near_atm or money_u == "OTM")):
        return False, 0.0
    if hist and len(hist) >= 2:
        return False, 0.0

    chain_low = float(day_low or 0)
    key = _open_key(symbol, strike, side)
    if chain_low <= 0:
        chain_low = float(_session_low.get(key) or 0)
    if chain_low <= 0:
        return False, 0.0

    apply_day_extremes_baseline(key, premium, float(day_low or 0), 0.0)
    trough = float(_session_low.get(key) or chain_low)
    if trough <= 0 or premium <= trough:
        return False, 0.0

    off_low = ((float(premium) - trough) / trough) * 100.0
    min_off = float(
        getattr(settings, "expiry_trough_first_tick_min_off_low_pct", 3.0) or 3.0
    )
    max_off = float(
        getattr(settings, "expiry_trough_first_tick_max_off_low_pct", 35.0) or 35.0
    )
    if not (min_off <= off_low <= max_off + 1e-6):
        return False, 0.0
    return True, off_low


def _expiry_trough_recent_run_scan_ok(
    *,
    symbol: str,
    strike: float,
    side: Side,
    premium: float,
    expiry_day: bool,
    near_atm: bool,
    moneyness: str,
    settings: Any,
) -> tuple[bool, float]:
    """Vertical off local run window when first-tick trough is disabled (hist >= 2).

    WS path: no chain day_low on heatmap rows — use recent_premium_run off the local pad.
    Sep15 NIFTY 23350 PE ₹20→₹28 mid-rip invisible until post-peak REST OHLC.
    """
    if not bool(getattr(settings, "expiry_trough_recent_run_scan_enabled", True)):
        return False, 0.0
    if not expiry_day or not near_atm:
        return False, 0.0
    if str(moneyness or "").upper() == "OTM":
        return False, 0.0

    from app.engines.expiry_fast_vertical_burst import projected_premium_run

    lookback = float(
        getattr(settings, "expiry_fast_vertical_burst_lookback_seconds", 180.0) or 180.0
    )
    run_info = recent_premium_run(
        symbol, float(strike), side, lookback_seconds=lookback,
    )
    run_info = projected_premium_run(run_info, float(premium))
    run_pct = float(run_info.get("run") or 0) * 100.0
    off_low = float(run_info.get("off_low") or 0) * 100.0
    min_run = float(
        getattr(settings, "expiry_fast_vertical_burst_min_run_pct", 28.0) or 28.0
    )
    min_off = float(
        getattr(settings, "expiry_trough_first_tick_min_off_low_pct", 3.0) or 3.0
    )
    max_off = float(
        getattr(settings, "expiry_trough_first_tick_max_off_low_pct", 35.0) or 35.0
    )
    if run_pct < min_run - 1e-6:
        return False, 0.0
    if not (min_off <= off_low <= max_off + 1e-6):
        return False, 0.0
    trough = float(run_info.get("low") or 0)
    key = _open_key(symbol, strike, side)
    if trough <= 0:
        trough = float(_session_low.get(key) or 0)
    if trough <= 0 or float(premium) <= trough:
        return False, 0.0
    return True, off_low


def _shallow_otm_local_base_tradeable(
    e: ExplosionEvent,
    ict: Any,
    *,
    structure_pad: float,
    snap: Optional[Any],
    settings: Any,
) -> bool:
    """1-step OTM may trade on ELITE flat→vertical lift at the local base pad.

    Aug27 SENSEX PUT 77200: ELITE +8.5% off base, peak +54%, blocked not_tradeable_tier.
    """
    from app.engines.sep917_legacy_profile import cheap_otm_stack_disabled

    if cheap_otm_stack_disabled(settings):
        return False
    if str(getattr(e, "moneyness", "") or "").upper() != "OTM":
        return False
    if e.tier not in ("ELITE", "EXPLODING", "BUILDING"):
        return False
    flat_vertical = bool(
        getattr(ict, "flat_then_vertical", False) and getattr(ict, "active", False)
    )
    vol_awaken = bool(getattr(ict, "volume_awakening", False))
    base_armed = bool(getattr(ict, "base_armed", False))
    if e.tier == "BUILDING":
        from app.engines.session_timing import in_open_premium_window

        if not (
            in_open_premium_window()
            and (flat_vertical or vol_awaken or base_armed)
        ):
            return False
    elif not flat_vertical:
        return False
    min_lb = float(getattr(settings, "shallow_otm_local_base_min_move_pct", 2.0) or 2.0)
    max_lb = float(getattr(settings, "shallow_otm_local_base_max_move_pct", 25.0) or 25.0)
    pad = float(structure_pad or 0)
    if not (min_lb <= pad <= max_lb + 1e-6):
        return False
    if snap is None:
        return False
    spot = float(getattr(snap, "spot", 0) or 0)
    atm = float(getattr(snap, "atmStrike", 0) or 0) or spot
    if spot <= 0:
        return False
    return _shallow_otm_monitor_eligible(
        e.side,
        e.strike,
        spot,
        atm,
        e.premium,
        e.volume,
        e.symbol,
        settings,
    )


def _shallow_otm_monitor_eligible(
    side: Side,
    strike: float,
    spot: float,
    atm: float,
    premium: float,
    volume: float,
    symbol: str,
    settings: Any,
) -> bool:
    """Retain liquid tape one listed strike beyond the configured ATM band."""
    from app.engines.moneyness import classify_moneyness, strike_step

    if classify_moneyness(side, strike, spot, symbol=symbol, atm=atm) != "OTM":
        return False
    step = strike_step(symbol)
    tolerance = float(
        getattr(settings, "moneyness_atm_tolerance_points", step) or step
    )
    max_steps = int(
        getattr(settings, "explosion_shallow_otm_history_steps", 1) or 1
    )
    if abs(float(strike) - float(atm)) > tolerance + step * max(0, max_steps):
        return False
    from app.engines.session_timing import in_open_premium_window

    open_floor = float(
        getattr(settings, "expiry_open_cheap_premium_min_inr", 10.0) or 10.0
    )
    if in_open_premium_window() and float(premium or 0) >= open_floor:
        max_prem = max(
            float(getattr(settings, "max_option_premium_inr", 300.0) or 300.0),
            float(getattr(settings, "explosion_max_premium_inr", 650.0) or 650.0),
        )
        if float(premium) <= max_prem:
            min_volume = float(
                getattr(settings, "explosion_shallow_otm_history_min_volume", 25000)
                or 25000
            )
            return float(volume or 0) <= 0 or float(volume) >= min_volume
    if not premium_in_band(premium, mode="explosion"):
        return False
    min_volume = float(
        getattr(settings, "explosion_shallow_otm_history_min_volume", 25000) or 25000
    )
    # WS heatmap overlays do not carry volume. Zero therefore means unknown, not
    # illiquid; an explicit REST volume below the floor remains excluded.
    return float(volume or 0) <= 0 or float(volume) >= min_volume


def scan_chain_explosions(
    symbol: str,
    chain: list[dict[str, Any]],
    spot: float,
    atm: float,
    *,
    expiry_day: bool = False,
) -> list[ExplosionEvent]:
    """
    Scan full chain for premium explosions.
    Matches chart pattern: sudden 3-8% moves in 1-3 min with volume spike.
    """
    from app.config import get_settings
    from app.engines.session_timing import in_open_premium_window

    settings = get_settings()
    symbol = symbol.upper()
    open_window = in_open_premium_window()
    events: list[ExplosionEvent] = []
    step = 100
    scan_range = resolve_explosion_scan_range(symbol, settings, expiry_day=expiry_day)
    atm_mult = float(settings.expiry_atm_tier_velocity_mult) if expiry_day else 1.0

    chain_rows = list(chain)
    if expiry_day:
        chain_rows.sort(key=lambda r: abs(float(r.get("strike_price") or r.get("strike") or 0) - atm))

    atm_itm_only = bool(getattr(settings, "explosion_scan_atm_itm_only", True))

    for row in chain_rows:
        strike = row.get("strike_price") or row.get("strike", 0)
        if abs(strike - atm) > scan_range:
            continue
        near_atm = expiry_day and abs(float(strike) - atm) <= step

        for side, key, alt in [
            (Side.CALL, "call_options", "CE"),
            (Side.PUT, "put_options", "PE"),
        ]:
            opt = row.get(key, {}) or row.get(alt, {})
            if not opt:
                continue

            premium = opt.get("ltp") or opt.get("last_price") or 0
            volume = opt.get("volume", 0) or 0
            if not premium or premium <= 0:
                continue

            money = ""
            if spot and atm:
                from app.engines.moneyness import classify_moneyness

                money = classify_moneyness(
                    side, float(strike), float(spot), symbol=symbol, atm=float(atm),
                )
            if atm_itm_only and spot and atm:
                if money == "OTM" and not _shallow_otm_monitor_eligible(
                    side,
                    float(strike),
                    float(spot),
                    float(atm),
                    float(premium),
                    float(volume),
                    symbol,
                    settings,
                ):
                    _note_unscanned_day_extremes(
                        symbol, float(strike), side, float(premium), settings=settings,
                    )
                    continue

            prior_close = prior_close_from_option_leg(opt)
            day_low, day_high = day_extremes_from_option_leg(opt)
            if day_low <= 0 and day_high <= 0:
                day_low, day_high = _cached_day_extremes(
                    symbol, float(strike), side,
                )
            _update_chain_day_ohlc(
                symbol, float(strike), side, day_low, day_high,
            )

            key_h = _strike_key(strike, side)
            hist_before = _history.get(symbol, {}).get(key_h)
            fast_burst_ok = False
            fast_burst_off = 0.0
            fast_burst_run = 0.0
            if expiry_day and near_atm and str(money or "").upper() != "OTM":
                from app.engines.expiry_fast_vertical_burst import (
                    expiry_fast_vertical_burst_from_run,
                    projected_premium_run,
                )

                lookback = float(
                    getattr(settings, "expiry_fast_vertical_burst_lookback_seconds", 180.0)
                    or 180.0
                )
                run_info = recent_premium_run(
                    symbol, float(strike), side, lookback_seconds=lookback,
                )
                run_info = projected_premium_run(run_info, float(premium))
                fast_burst_ok, fast_burst_off, fast_burst_run = (
                    expiry_fast_vertical_burst_from_run(
                        run_info,
                        hist=hist_before,
                        effective_volume=float(volume or 0)
                        or (_last_known_volume(hist_before) if hist_before else 0.0),
                        settings=settings,
                    )
                )

            _record(symbol, strike, side, premium, volume)
            hist = _history.get(symbol, {}).get(key_h)
            vel_key = _open_key(symbol, strike, side)
            # WS heatmap rows carry volume=0 (unknown). _record preserves the latest
            # authoritative REST volume in history; use that same effective value for
            # volume awakening and ICT so price heat and volume proof coexist.
            effective_volume = _last_known_volume(hist) if hist else float(volume or 0)

            if not hist or len(hist) < 2:
                v3_probe = 0.0
                vol_surge_probe = 1.0
            else:
                v3_probe = _velocity(hist, 1)
                vol_surge_probe = _volume_surge_with_chain(
                    effective_volume, hist, settings,
                )

            open_move = _session_open_move_pct(
                symbol, strike, side, premium, hist,
                v3=v3_probe, vol_surge=vol_surge_probe,
                prior_close=prior_close,
                day_low=day_low,
                day_high=day_high,
            )
            peak_move = _session_peak_move_pct(
                symbol, strike, side, premium, hist,
                v3=v3_probe, vol_surge=vol_surge_probe,
                prior_close=prior_close,
                day_low=day_low,
                day_high=day_high,
            )
            session_move = _effective_session_move(open_move, peak_move)
            trough_scan_ok, trough_off_low = _expiry_trough_first_tick_scan_ok(
                symbol=symbol,
                strike=float(strike),
                side=side,
                premium=float(premium),
                hist=hist,
                expiry_day=expiry_day,
                near_atm=near_atm,
                moneyness=money,
                day_low=float(day_low or 0),
                settings=settings,
            )
            if not trough_scan_ok:
                trough_scan_ok, trough_off_low = _expiry_trough_recent_run_scan_ok(
                    symbol=symbol,
                    strike=float(strike),
                    side=side,
                    premium=float(premium),
                    expiry_day=expiry_day,
                    near_atm=near_atm,
                    moneyness=money,
                    settings=settings,
                )
            scan_lift = max(
                open_move,
                session_move,
                peak_move,
                trough_off_low if trough_scan_ok else 0.0,
                fast_burst_off if fast_burst_ok else 0.0,
            )
            if not _premium_ok_for_scan(
                premium,
                scan_lift,
                settings,
                symbol=symbol,
                expiry_day=expiry_day,
                moneyness=money,
                open_window=open_window,
                near_atm=near_atm,
                peak_move=peak_move,
                trough_off_low=trough_off_low if trough_scan_ok else 0.0,
            ):
                continue

            if not hist or len(hist) < 2:
                move_floor = _open_premium_move_threshold(
                    settings,
                    open_window=open_window,
                    expiry_day=expiry_day,
                    near_atm=near_atm,
                )
                open_gate = (
                    settings.open_premium_explosion_enabled
                    and open_move >= move_floor
                )
                if not open_gate and not trough_scan_ok and not fast_burst_ok:
                    continue
                if trough_scan_ok:
                    lift_pct = max(trough_off_low, open_move, 0.0)
                    v3 = max(lift_pct * 0.35, 0.15)
                    v9 = max(lift_pct * 0.55, 0.08)
                    v15 = min(lift_pct * 0.25, 8.0)
                    vol_surge = 1.5
                    peak_v3 = _update_peak_velocity(vel_key, v3)
                    v3_score = max(v3, peak_v3)
                elif fast_burst_ok:
                    lift_pct = max(fast_burst_off, fast_burst_run * 0.45, open_move, 0.0)
                    v3 = max(lift_pct * 0.42, 1.8)
                    v9 = max(lift_pct * 0.65, 1.0)
                    v15 = min(lift_pct * 0.35, 12.0)
                    vol_surge = max(2.0, vol_surge_probe)
                    peak_v3 = _update_peak_velocity(vel_key, v3)
                    v3_score = max(v3, peak_v3)
                else:
                    v3 = open_move * 0.35
                    v9 = open_move * 0.65
                    v15 = min(open_move * 0.35, 12.0)
                    vol_surge = 1.5
                    peak_v3 = _update_peak_velocity(vel_key, v3)
                    v3_score = max(v3, peak_v3)
            else:
                v3 = _velocity(hist, 1)
                v9 = _velocity(hist, 3)
                v15 = _velocity(hist, 5)
                peak_v3 = _update_peak_velocity(vel_key, v3)
                v3_score = max(v3, peak_v3)
                vol_surge = _volume_surge_with_chain(
                    effective_volume, hist, settings,
                )
                if open_window and open_move >= settings.open_premium_min_move_pct:
                    v3 = max(v3, open_move * 0.25)
                    v9 = max(v9, open_move * 0.65)
                    v15 = max(v15, min(open_move * 0.35, float(getattr(settings, "explosion_exhaustion_v15_pct", 18.0) or 18.0) - 0.5))
                    v3_score = max(v3_score, v3)

            # Composite explosion score — peak velocity retained after fade
            score = (
                min(40, max(0, v3_score) * 8)
                + min(30, max(0, v9) * 5)
                + min(20, max(0, v15) * 3)
                + min(10, (vol_surge - 1) * 10)
            )
            if session_move >= settings.open_premium_min_move_pct:
                score = min(100, score + min(30, session_move * 0.35))
            elif trough_scan_ok:
                boost = float(
                    getattr(settings, "expiry_trough_first_tick_min_score_boost", 10.0)
                    or 10.0
                )
                score = min(100, max(score, boost + trough_off_low * 1.8))
            elif fast_burst_ok:
                score = min(100, max(score, 22.0 + fast_burst_run * 0.55))
            elif peak_move >= 20:
                score = min(100, score + min(18, peak_move * 0.22))

            # Tier classification — relaxed thresholds at open for premium-led rips
            tier = "WATCH"
            v3_build = 1.5 if open_window else 2.0
            v9_build = 2.5 if open_window else 3.5
            v3_explode = 2.8 if open_window else 3.5
            v9_explode = 4.0 if open_window else 5.0
            if near_atm:
                v3_build *= atm_mult
                v9_build *= atm_mult
                v3_explode *= atm_mult
                v9_explode *= atm_mult
            if session_move >= settings.all_day_explosion_session_move_min_pct:
                v3_build = min(v3_build, 1.8)
                v3_explode = min(v3_explode, 2.5)
                v9_explode = min(v9_explode, 3.5)
            if fast_burst_ok and fast_burst_run >= 28.0:
                v3_build = min(v3_build, 1.5)
                v3_explode = min(v3_explode, 2.0)
                v9_explode = min(v9_explode, 3.0)
            peak_min = float(getattr(settings, "peak_move_explosion_min_pct", 35.0) or 35.0)
            if peak_move >= peak_min or (
                fast_burst_ok and fast_burst_run >= peak_min
            ):
                if peak_move >= 80 or fast_burst_run >= 80:
                    tier = "ELITE" if _TIER_RANK.get(tier, 0) < _TIER_RANK["ELITE"] else tier
                elif _TIER_RANK.get(tier, 0) < _TIER_RANK["EXPLODING"]:
                    tier = "EXPLODING"
            elif fast_burst_ok and fast_burst_run >= 28.0:
                if _TIER_RANK.get(tier, 0) < _TIER_RANK["BUILDING"]:
                    tier = "BUILDING"
                if (
                    fast_burst_run >= 35.0
                    and _TIER_RANK.get(tier, 0) < _TIER_RANK["EXPLODING"]
                ):
                    tier = "EXPLODING"
            # Tier is monotonic — velocity votes UPGRADE only, never downgrade a
            # higher tier already set by peak-move (previously BUILDING/EXPLODING here
            # clobbered a peak-move ELITE/EXPLODING).
            if (v3 >= v3_build or v9 >= v9_build) and _TIER_RANK.get(tier, 0) < _TIER_RANK["BUILDING"]:
                tier = "BUILDING"
            if (
                (v3 >= v3_explode or v9 >= v9_explode or (v3 >= 2.0 and vol_surge >= 1.8))
                and _TIER_RANK.get(tier, 0) < _TIER_RANK["EXPLODING"]
            ):
                tier = "EXPLODING"
            if v3 >= 5.0 or v9 >= 8.0 or (v3 >= 4.0 and vol_surge >= 2.0):
                tier = "ELITE"
            if session_move >= settings.open_premium_min_move_pct:
                _tier_rank = {"WATCH": 1, "BUILDING": 2, "EXPLODING": 3, "ELITE": 4}

                def _tier_at_least(current: str, minimum: str) -> str:
                    return minimum if _tier_rank.get(current, 0) < _tier_rank.get(minimum, 0) else current

                if session_move >= 80:
                    tier = "ELITE"
                elif session_move >= 40:
                    tier = _tier_at_least(tier, "EXPLODING")
                elif session_move >= 25:
                    tier = _tier_at_least(tier, "BUILDING")
                reason_parts_open = [f"open+{session_move:.0f}%"]
                if peak_move > session_move + 5:
                    reason_parts_open.append(f"peak+{peak_move:.0f}%")
                if fast_burst_ok:
                    reason_parts_open.append(f"fastVerticalBurst+{fast_burst_run:.0f}%")
            elif trough_scan_ok:
                reason_parts_open = [f"trough+{trough_off_low:.0f}%"]
            elif fast_burst_ok:
                reason_parts_open = [
                    f"fastVerticalBurst+{fast_burst_run:.0f}%",
                    f"off+{fast_burst_off:.0f}%",
                ]
            else:
                reason_parts_open = []

            awakened = _volume_awakening(
                effective_volume, v3, max(open_move, session_move), settings,
            )
            if awakened:
                vol_surge = max(vol_surge, 2.0)
                score = min(100, score + 12)
                if tier == "WATCH":
                    tier = "BUILDING"
                if expiry_day and near_atm and v3 >= 1.5:
                    tier = "EXPLODING" if _TIER_RANK.get(tier, 0) < _TIER_RANK["EXPLODING"] else tier
                elif session_move >= settings.open_premium_min_move_pct:
                    tier = "EXPLODING" if tier == "BUILDING" else tier
                reason_parts_open.append(
                    f"volAwaken×{effective_volume // 1000:.0f}k"
                )

            # Solid bullish BUILDING rip → promote to EXPLODING so radar is
            # tradeable while still expanding (mid-rip OK). Cold/negative v3 stays.
            # Local-base little lift uses a softer live-velocity floor.
            _rip_move = max(session_move, peak_move)
            _local_lift_v3 = float(
                getattr(settings, "building_rip_local_base_min_velocity_3s", 1.2)
                or 1.2
            )
            _local_lift_hi = float(
                getattr(settings, "building_rip_local_base_max_move_pct", 15.0)
                or 15.0
            )
            _promote_v3 = float(
                getattr(settings, "building_rip_min_velocity_3s", 1.5) or 1.5
            )
            if (
                bool(getattr(settings, "building_rip_local_base_lift_enabled", True))
                and _rip_move <= _local_lift_hi
            ):
                _promote_v3 = min(_promote_v3, _local_lift_v3)
            if (
                bool(getattr(settings, "building_rip_promote_to_exploding", True))
                and tier == "BUILDING"
                and near_atm
                and v3 >= _promote_v3
                and (
                    v9 >= float(
                        getattr(settings, "building_rip_min_velocity_9s", 0.8) or 0.8
                    )
                    or awakened
                    or vol_surge
                    >= float(
                        getattr(settings, "building_rip_min_volume_surge", 1.8) or 1.8
                    )
                )
                and (
                    awakened
                    or vol_surge
                    >= float(
                        getattr(settings, "building_rip_min_volume_surge", 1.8) or 1.8
                    )
                )
                and _rip_move
                >= float(getattr(settings, "building_rip_min_move_pct", 2.0) or 2.0)
                and _rip_move
                <= float(getattr(settings, "building_rip_max_move_pct", 55.0) or 55.0)
            ):
                tier = "EXPLODING"
                reason_parts_open.append(f"buildingRip+v3_{v3:.1f}")
                # Sticky stamp so LTP monitor / FTV path keep the BUILDING sleeve
                # after promote (Aug19: helpers still apply on EXPLODING).
                # Consumers read via alert_has_building_rip_signal / ICT reason.

            tier = _apply_sticky_tier(f"{symbol}:{key_h}", tier)

            if tier == "WATCH" and score < 25 and not awakened:
                keep_first_lift = False
                keep_armed_base = False
                keep_flat_vertical = False
                keep_active_breakout = False
                ict_probe = None
                if bool(getattr(settings, "ict_first_lift_appear_enabled", True)):
                    # The ICT first-lift threshold is intentionally softer than BUILDING.
                    # Probe before dropping WATCH so a slow lift off a real flat/V base
                    # reaches radar at ~8% appear; selection still requires score/tier/chart
                    # gates before this can become an order.
                    try:
                        from app.engines.ict_breakout_monitor import analyze_ict_breakout

                        ict_probe = analyze_ict_breakout(
                            symbol=symbol,
                            side=side,
                            strike=float(strike),
                            premium=float(premium),
                            session_move_pct=float(session_move),
                            peak_move_pct=float(peak_move),
                            velocity_3s=float(v3),
                            velocity_9s=float(v9),
                            volume_surge=float(vol_surge),
                            volume=float(effective_volume or 0),
                            tier=tier,
                            reason=" ".join(reason_parts_open),
                        )
                        keep_first_lift = ict_probe.first_lift
                        keep_armed_base = ict_probe.base_armed
                        keep_flat_vertical = bool(
                            ict_probe.flat_then_vertical and ict_probe.active
                        )
                        appear_lo = float(
                            getattr(
                                settings,
                                "ict_first_lift_appear_min_move_pct",
                                8.0,
                            )
                            or 8.0
                        )
                        appear_hi = float(
                            getattr(settings, "elite_local_base_max_move_pct", 40.0)
                            or 40.0
                        )
                        base_rel_probe = float(
                            getattr(ict_probe, "base_relative_move_pct", 0) or 0
                        )
                        keep_active_breakout = bool(
                            ict_probe.active
                            and appear_lo <= base_rel_probe <= appear_hi
                        )
                        if keep_first_lift or keep_flat_vertical or keep_active_breakout:
                            tier = "BUILDING"
                            score = max(score, 40.0)
                            reason_parts_open.append("ictNearBaseWatchProbe")
                    except Exception:
                        keep_first_lift = False
                        keep_armed_base = False
                        keep_flat_vertical = False
                        keep_active_breakout = False
                # An armed base with no live lift yet needs no standalone radar row: the
                # anchor persists in _armed_base_anchors and re-surfaces the event the moment
                # the premium lifts. Emitting a dead-flat (0 move / 0 velocity) WATCH just
                # adds noise, so only keep an armed base once something is actually moving.
                # Exception: momentum-rally cold coil (Aug31 NIFTY 24200 CE @ ₹25–27).
                if (
                    keep_armed_base
                    and not keep_first_lift
                    and session_move <= 0
                    and peak_move <= 0
                    and v3 <= 0
                ):
                    retain_coil = False
                    if bool(getattr(settings, "momentum_rally_armed_coil_radar_enabled", True)):
                        from app.engines.chop_day_guards import in_momentum_rally_window

                        if in_momentum_rally_window():
                            prem_lo = float(
                                getattr(settings, "momentum_rally_armed_coil_min_premium", 18.0)
                                or 18.0
                            )
                            prem_hi = float(
                                getattr(settings, "momentum_rally_armed_coil_max_premium", 45.0)
                                or 45.0
                            )
                            min_samples = int(
                                getattr(settings, "momentum_rally_armed_coil_min_samples", 4)
                                or 4
                            )
                            armed_samples = int(
                                getattr(ict_probe, "armed_base_samples", 0) or 0
                            ) if ict_probe is not None else 0
                            if (
                                prem_lo <= float(premium) <= prem_hi
                                and armed_samples >= min_samples
                            ):
                                retain_coil = True
                                tier = "BUILDING"
                                score = max(score, float(
                                    getattr(settings, "momentum_rally_armed_coil_min_score", 18.0)
                                    or 18.0
                                ))
                                reason_parts_open.append("momentumRallyArmedCoil")
                    if not retain_coil and keep_armed_base and ict_probe is not None:
                        sess_peak = float(_session_peak.get(vel_key) or 0)
                        armed_samples = int(
                            getattr(ict_probe, "armed_base_samples", 0) or 0
                        )
                        armed_range = float(
                            getattr(ict_probe, "armed_base_range_pct", 0) or 0
                        )
                        base_rel = float(
                            getattr(ict_probe, "base_relative_move_pct", 0) or 0
                        )
                        if mid_session_armed_coil_radar_retain(
                            symbol=symbol,
                            premium=float(premium),
                            armed_samples=armed_samples,
                            armed_range_pct=armed_range,
                            base_relative_move_pct=base_rel,
                            session_peak=sess_peak,
                            settings=settings,
                        ):
                            retain_coil = True
                            tier = "BUILDING"
                            score = max(
                                score,
                                float(
                                    getattr(
                                        settings,
                                        "mid_session_armed_coil_min_score",
                                        22.0,
                                    )
                                    or 22.0
                                ),
                            )
                            reason_parts_open.append("midSessionArmedCoil")
                    if not retain_coil:
                        keep_armed_base = False
                if (
                    not keep_first_lift
                    and not keep_armed_base
                    and not keep_flat_vertical
                    and not keep_active_breakout
                    and not trough_scan_ok
                    and not fast_burst_ok
                    and not (peak_move >= 20 and v3 >= 1.2)
                ):
                    continue

            # Reward ATM proximity; penalize deep OTM (delta + IV crush risk)
            from app.engines.moneyness import strike_step

            strike_inc = strike_step(symbol)
            dist_steps = abs(strike - atm) / strike_inc if strike_inc else 0
            atm_bonus = 0.0
            if dist_steps <= 1:
                atm_bonus = float(getattr(settings, "explosion_atm_proximity_bonus_max", 8.0))
            elif dist_steps <= 2:
                atm_bonus = float(getattr(settings, "explosion_atm_proximity_bonus_max", 8.0)) * 0.5
            otm_penalty = 0.0
            if (side == Side.CALL and strike > atm) or (side == Side.PUT and strike < atm):
                otm_penalty = min(
                    30.0,
                    dist_steps * float(getattr(settings, "explosion_otm_depth_penalty_per_step", 3.0)),
                )
            score = min(100, max(0, score + atm_bonus - otm_penalty))
            score = apply_velocity_peak_score_boost(
                score, v3=v3, peak_v3=peak_v3, tier=tier, peak_move=peak_move,
            )
            score = apply_peak_move_score_boost(score, peak_move, tier)
            # Peak-hold to stop the score flickering below entry gates mid-rip.
            score = _apply_sticky_score(f"{symbol}:{key_h}", score, tier)

            reason_parts = []
            if v3 >= 2:
                reason_parts.append(f"+{v3:.1f}%/3s")
            if peak_v3 >= 2.5 and peak_v3 > v3 + 0.5:
                reason_parts.append(f"peakV3={peak_v3:.1f}%")
            if v9 >= 3:
                reason_parts.append(f"+{v9:.1f}%/9s")
            if vol_surge >= 1.5:
                reason_parts.append(f"vol×{vol_surge:.1f}")
            reason_parts.extend(reason_parts_open)

            report_move = session_move
            if trough_scan_ok:
                report_move = max(session_move, trough_off_low, open_move)
            elif fast_burst_ok:
                report_move = max(session_move, fast_burst_off, fast_burst_run, open_move)
            events.append(ExplosionEvent(
                symbol=symbol,
                side=side,
                strike=strike,
                premium=premium,
                velocity_3s=round(v3, 2),
                velocity_9s=round(v9, 2),
                velocity_15s=round(v15, 2),
                volume_surge=round(vol_surge, 2),
                explosion_score=round(score, 1),
                tier=tier,
                reason=" ".join(reason_parts) or "momentum building",
                daily_move_pct=round(report_move, 2),
                peak_move_pct=round(max(peak_move, report_move, fast_burst_run if fast_burst_ok else 0), 2),
                volume=float(effective_volume or 0),
                expiry_fast_vertical_burst=fast_burst_ok,
                moneyness=str(money or ""),
            ))

    events.sort(key=lambda e: ({"ELITE": 4, "EXPLODING": 3, "BUILDING": 2, "WATCH": 1}[e.tier], e.explosion_score), reverse=True)
    return events


def scan_snapshot_explosions(
    snap: Any,
    *,
    expiry_day: bool = False,
) -> list[ExplosionEvent]:
    """Rescan explosions from WS-overlaid heatmap — runs between full REST rebuilds."""
    if not snap or not getattr(snap, "heatmap", None) or not float(getattr(snap, "spot", 0) or 0):
        return []
    try:
        from app.engines.expiry_cycle_local_base import refresh_symbol_chain_expiry

        refresh_symbol_chain_expiry(
            str(getattr(snap, "symbol", "") or ""),
            getattr(snap, "optionExpiry", None),
        )
    except Exception:
        pass
    atm = float(getattr(snap, "atmStrike", None) or snap.spot)
    chain: list[dict[str, Any]] = []
    for row in snap.heatmap:
        call_low, call_high = _cached_day_extremes(snap.symbol, row.strike, Side.CALL)
        put_low, put_high = _cached_day_extremes(snap.symbol, row.strike, Side.PUT)
        call_vol = float(getattr(row, "callVolume", 0) or 0)
        put_vol = float(getattr(row, "putVolume", 0) or 0)
        # Heatmap OI is not bar volume — pass REST-cached volume when present; else 0
        # (fast-burst treats vol=0 as unknown, not illiquid).
        chain.append({
            "strike_price": row.strike,
            "strike": row.strike,
            "call_options": {
                "ltp": row.callLtp,
                "last_price": row.callLtp,
                "volume": call_vol,
                "day_low": call_low,
                "low": call_low,
                "day_high": call_high,
                "high": call_high,
            },
            "put_options": {
                "ltp": row.putLtp,
                "last_price": row.putLtp,
                "volume": put_vol,
                "day_low": put_low,
                "low": put_low,
                "day_high": put_high,
                "high": put_high,
            },
        })
    return scan_chain_explosions(
        snap.symbol, chain, float(snap.spot), atm, expiry_day=expiry_day,
    )


def refresh_snapshot_explosion_alerts(snap: Any, *, expiry_day: bool = False) -> None:
    """Update explosionAlerts on a cached snapshot using fresh WS LTPs."""
    events = scan_snapshot_explosions(snap, expiry_day=expiry_day)
    # Keep BUILDING+ visible even when many WATCH rows compete for the top slice.
    limit = 25
    hot = [
        e for e in events
        if str(getattr(e, "tier", "") or "").upper() in ("BUILDING", "EXPLODING", "ELITE")
    ]
    cold = [
        e for e in events
        if str(getattr(e, "tier", "") or "").upper() not in ("BUILDING", "EXPLODING", "ELITE")
    ]
    ordered = hot + cold
    alerts = [event_to_dict(e, snap) for e in ordered[:limit]]
    # Stamp index-level (spot tape) confirmation onto hot alerts so the selector, must-take
    # and UI all see the same "the index is thrusting" evidence — the causal driver behind a
    # sudden strike lift. Bounded to BUILDING+ and wrapped so a tape hiccup never breaks scan.
    try:
        from app.config import get_settings as _gs2

        if bool(getattr(_gs2(), "index_tick_helpers_enabled", True)):
            from app.engines.index_tick_helpers import (
                evaluate_index_tick_helpers,
                stamp_index_tick_helpers,
            )

            for i, a in enumerate(alerts):
                if str(a.get("tier") or "").upper() not in (
                    "BUILDING", "EXPLODING", "ELITE",
                ):
                    continue
                side = str(a.get("side") or "").upper()
                if side not in ("CALL", "PUT"):
                    continue
                board = evaluate_index_tick_helpers(snap=snap, side=side, alert=a)
                alerts[i] = stamp_index_tick_helpers(a, board)
            from app.engines.building_rip_capture import (
                apply_helper_confirmed_building_rip_boost,
            )

            for i, a in enumerate(alerts):
                alerts[i] = apply_helper_confirmed_building_rip_boost(dict(a))
    except Exception as exc:
        logger.warning(
            "index/building-rip alert stamp failed for %s: %s",
            getattr(snap, "symbol", ""),
            exc,
            exc_info=True,
        )
    snap.explosionAlerts = alerts
    snap.topExplosion = alerts[0] if alerts else None


def event_to_dict(e: ExplosionEvent, snap: Optional[Any] = None) -> dict[str, Any]:
    from app.engines.ict_breakout_monitor import analyze_explosion_event_ict
    from app.engines.morning_premium_capture import (
        is_afternoon_capture_event,
        is_all_day_explosion_event,
        is_morning_capture_event,
        is_premium_capture_event,
    )

    morning = is_morning_capture_event(e)
    afternoon = is_afternoon_capture_event(e)
    all_day = is_all_day_explosion_event(e)
    capture = is_premium_capture_event(e)
    ict = analyze_explosion_event_ict(e, snap)
    from app.config import get_settings as _gs

    _settings = _gs()
    apply_ict_near_base_tier_promotion(e, ict, _settings)
    sustained_armed_lift = bool(
        getattr(ict, "armed_base_sustained_lift", False)
    )
    if sustained_armed_lift:
        if _TIER_RANK.get(e.tier, 0) < _TIER_RANK["BUILDING"]:
            e.tier = "BUILDING"
        e.explosion_score = max(50.0, float(e.explosion_score or 0))
    from app.engines.bullish_local_base import bullish_local_base_prediction

    bullish_base = bullish_local_base_prediction(snap, e, ict)
    from app.engines.coil_breakout_predictor import coil_breakout_prediction

    try:
        _coil_pred = coil_breakout_prediction(snap, e, ict)
    except Exception:
        _coil_pred = {"coiling": False, "readinessScore": 0.0, "predictedSide": None}
    move = max(float(e.daily_move_pct or 0), float(e.peak_move_pct or 0), float(ict.session_move_pct or 0))
    immature_floor = float(
        getattr(_settings, "explosion_immature_min_session_move_pct", 28.0) or 28.0
    )
    # Pad floor — arm tradeable at the real base (₹40), not after the rip (₹160).
    pad_floor = float(
        getattr(_settings, "ict_structured_early_min_move_pct", 15.0) or 15.0
    )
    pad_ceil = float(
        getattr(_settings, "ict_structured_early_max_move_pct", 65.0) or 65.0
    )
    from app.engines.explosion_entry_guards import effective_local_base_move_pct

    pad_move = effective_local_base_move_pct(e, ict)
    off_low_move = session_low_relative_move_pct(e.symbol, e.strike, e.side, e.premium)
    structure_pad = max(float(pad_move or 0), float(off_low_move or 0))
    vol_awaken = (
        "volAwaken" in (e.reason or "")
        or ict.volume_awakening
        or float(e.volume_surge or 0) >= 3.0
    )
    # EXPLODING/ELITE still need a real rip — tiny displacement spikes are not tradeable.
    tradeable = (e.tier in ("EXPLODING", "ELITE") and move >= immature_floor) or capture
    # First print inside the near-base pad is tradeable even before the 28% immature floor.
    if e.tier in ("EXPLODING", "ELITE") and pad_floor <= pad_move <= pad_ceil:
        tradeable = True
    if ict.mega_rip or (ict.active and (ict.flat_then_vertical or ict.premium_fvg)):
        tradeable = True
    # First lift off the lowest local base (15–40%) must appear as tradeable immediately —
    # do not wait for day-move / chase tiers (Aug14 FTV only showed after ~47%).
    first_lift = bool(getattr(ict, "first_lift", False))
    if first_lift:
        tradeable = True
    armed_launch = bool(getattr(ict, "armed_base_launch", False))
    elite_base_ready = bool(getattr(ict, "elite_base_ready", False))
    v_rip_ready = bool(getattr(ict, "v_rip_ready", False)) or (
        "v_rip_session_low" in str(e.reason or "")
    )
    building_rip_ready = bool(getattr(ict, "building_rip_ready", False))
    armed_evidence: dict[str, Any] = {}
    causal_band_max = float(
        getattr(_settings, "elite_local_base_max_move_pct", 40.0) or 40.0
    )
    if (
        bool(getattr(ict, "base_armed", False))
        and 0 < float(getattr(ict, "base_relative_move_pct", 0) or 0)
        <= causal_band_max
        and (
            first_lift
            or armed_launch
            or elite_base_ready
            or v_rip_ready
            or building_rip_ready
        )
    ):
        armed_evidence = align_armed_candidate_evidence(
            e.symbol,
            e.strike,
            e.side,
            {
                "explosionScore": e.explosion_score,
                "flatVerticalQuality": getattr(ict, "flat_vertical_quality", 0),
                "tradeQualityScore": getattr(snap, "tradeQualityScore", 0)
                if snap is not None
                else 0,
                "velocity3s": e.velocity_3s,
                "velocity9s": e.velocity_9s,
                "volume": e.volume,
                "sampleCount": getattr(ict, "armed_base_samples", 0),
                "spanSeconds": getattr(ict, "armed_base_span_seconds", 0),
                "orderflowConfirmed": bool(
                    float(e.volume or 0)
                    >= float(
                        getattr(
                            _settings,
                            "ict_armed_base_launch_min_absolute_volume",
                            25_000.0,
                        )
                        or 25_000.0
                    )
                ),
                "volumeAwakening": bool(getattr(ict, "volume_awakening", False)),
                "firstLift": first_lift,
                "armedLaunch": armed_launch,
                "eliteBaseReady": elite_base_ready,
                "flatThenVertical": bool(getattr(ict, "flat_then_vertical", False)),
                "activeBreakout": bool(getattr(ict, "active", False)),
            },
        )
    if armed_launch:
        tradeable = True
    if elite_base_ready:
        tradeable = True
    if v_rip_ready:
        tradeable = True
    if building_rip_ready:
        tradeable = True
    fast_vertical_burst = bool(getattr(e, "expiry_fast_vertical_burst", False)) or (
        "fastVerticalBurst" in str(e.reason or "")
    )
    if fast_vertical_burst and e.tier in ("BUILDING", "EXPLODING", "ELITE"):
        burst_ceil = pad_ceil + float(
            getattr(_settings, "expiry_fast_vertical_burst_max_off_extreme_pct", 50.0)
            or 50.0
        )
        if pad_floor <= structure_pad <= burst_ceil:
            tradeable = True
    # BUILDING + early flat break must be tradeable (26→45 before EXPLODING).
    if e.tier == "BUILDING" and ict.active and ict.flat_then_vertical:
        tradeable = True
    # First confirmed CE/PE turn may occur at 8-15% off the local pad, before the normal
    # structured floor. The predictor requires the actual base, index turn, premium
    # acceleration and volume (+ ICT confirms), so expose it to radar and revalidate.
    if bullish_base.get("active"):
        tradeable = True
    # BUILDING + volume awakening inside the early pad — Aug12 SENSEX 77800 PE
    # stayed not_tradeable while volumeAwaken=true (ICT watch after missed trough).
    if (
        e.tier == "BUILDING"
        and vol_awaken
        and pad_floor <= structure_pad <= pad_ceil
    ):
        tradeable = True
    # BUILDING mid-rip with solid live bullish heat — expose as tradeable.
    if (
        e.tier == "BUILDING"
        and building_rip_ready
        and float(e.velocity_3s or 0)
        >= float(
            getattr(_settings, "building_rip_min_velocity_3s", 1.5) or 1.5
        )
    ):
        tradeable = True
    # WATCH at session trough — expose as tradeable before ELITE/EXPLODING promotion.
    if e.tier == "WATCH":
        from app.engines.early_radar_pad_capture import watch_local_base_pad_structure

        watch_probe = {
            "tier": e.tier,
            "offLowMovePct": round(off_low_move, 1),
            "localBaseMovePct": round(float(pad_move or 0), 1),
            "ictBaseRelativeMovePct": round(float(pad_move or 0), 1),
            "explosionScore": e.explosion_score,
            "velocity3s": e.velocity_3s,
            "velocity9s": e.velocity_9s,
            "volumeAwaken": vol_awaken,
            "ictVolumeAwakening": bool(getattr(ict, "volume_awakening", False)),
            "ictBaseArmed": bool(getattr(ict, "base_armed", False)),
            "ictArmedBaseSamples": int(getattr(ict, "armed_base_samples", 0) or 0),
            "ictArmedBaseLaunch": armed_launch,
            "ictBuildingRipReady": building_rip_ready,
            "buildingRipHelpersOk": building_rip_ready,
        }
        if watch_local_base_pad_structure(watch_probe):
            tradeable = True
    # Near-base ATM/ITM top explosions must be tradeable even when day-move < floor
    # (Aug5 24500 PE ~10–65% off local base while session % still immature).
    if not tradeable and e.tier in ("ELITE", "EXPLODING"):
        try:
            from app.engines.elite_never_block import top_explosion_must_take_active

            alert_probe = {
                "tier": e.tier,
                "side": e.side.value if hasattr(e.side, "value") else str(e.side),
                "strike": e.strike,
                "premium": e.premium,
                "explosionScore": e.explosion_score,
                "dailyMovePct": e.daily_move_pct,
                "peakMovePct": e.peak_move_pct,
                "ictBaseRelativeMovePct": float(getattr(ict, "base_relative_move_pct", 0) or 0),
                "ictFlatThenVertical": bool(getattr(ict, "flat_then_vertical", False)),
                "ictBreakout": bool(getattr(ict, "active", False)),
                "tradeable": True,
            }
            if top_explosion_must_take_active(
                event=e, alert=alert_probe, snap=snap, ict=ict,
            ):
                tradeable = True
        except Exception:
            pass
    reported_volume = float(e.volume or 0)
    if reported_volume <= 0 and armed_evidence:
        reported_volume = max(
            reported_volume,
            float(armed_evidence.get("volume") or 0),
        )
    alert_out = {
        "symbol": e.symbol,
        "side": e.side.value,
        "strike": e.strike,
        "premium": e.premium,
        "velocity3s": e.velocity_3s,
        "velocity9s": e.velocity_9s,
        "velocity15s": e.velocity_15s,
        "volumeSurge": e.volume_surge,
        "volume": reported_volume,
        "explosionScore": e.explosion_score,
        "tier": e.tier,
        "reason": e.reason,
        "dailyMovePct": e.daily_move_pct,
        "peakMovePct": e.peak_move_pct,
        "openPremiumMove": e.daily_move_pct,
        "offLowMovePct": round(
            session_low_relative_move_pct(e.symbol, e.strike, e.side, e.premium),
            1,
        ),
        "localBaseMovePct": round(float(pad_move or 0), 1),
        "volumeAwaken": vol_awaken,
        "tradeable": tradeable,
        "morningCapture": morning,
        "afternoonCapture": afternoon,
        "allDayExplosion": all_day,
        "premiumCapture": capture,
        "ictBreakout": ict.active,
        "ictPattern": ict.pattern,
        "ictScore": round(ict.score, 1),
        "ictMegaRip": ict.mega_rip,
        "ictPremiumFvg": ict.premium_fvg,
        "ictFlatThenVertical": ict.flat_then_vertical,
        "ictFirstLift": first_lift,
        "ictBaseArmed": bool(getattr(ict, "base_armed", False)),
        "ictEliteBaseReady": elite_base_ready,
        "ictVRipReady": v_rip_ready,
        "ictBuildingRipReady": bool(
            building_rip_ready or "buildingRip" in str(e.reason or "")
        ),
        "ictArmedBaseLaunch": armed_launch,
        "ictArmedBaseSustainedLift": sustained_armed_lift,
        "ictMidRipCoil": bool(
            any(
                isinstance(r, str)
                and (
                    r == "mid_rip_coil_rejected"
                    or r.startswith("mid_rip_coil_rejected_")
                )
                for r in (getattr(ict, "reasons", None) or [])
            )
        ),
        "ictArmedBaseSamples": int(getattr(ict, "armed_base_samples", 0) or 0),
        "ictArmedBaseSpanSeconds": round(
            float(getattr(ict, "armed_base_span_seconds", 0) or 0),
            1,
        ),
        "ictArmedBaseRangePct": round(
            float(getattr(ict, "armed_base_range_pct", 0) or 0),
            2,
        ),
        "ictBaseArmedAt": str(getattr(ict, "armed_at", "") or ""),
        "ictBaseExpiresAt": str(
            getattr(ict, "armed_base_expires_at", "") or ""
        ),
        "ictArmedEvidence": armed_evidence,
        "ictVolumeAwakening": ict.volume_awakening,
        "ictDisplacement": ict.displacement,
        "ictLocalSwingBase": ict.local_swing_base,
        "ictBaseRelativeMovePct": round(ict.base_relative_move_pct, 1),
        "ictBasePremium": round(ict.base_premium, 2),
        "flatVerticalQuality": round(
            float(getattr(ict, "flat_vertical_quality", 0) or 0),
            1,
        ),
        "flatVerticalGrade": str(getattr(ict, "flat_vertical_grade", "") or ""),
        "bullishLocalBasePrediction": bullish_base,
        "bullishLocalBaseActive": bool(bullish_base.get("active")),
        "bullishLocalBaseConfidence": float(bullish_base.get("confidence") or 0),
        "coilBreakoutPrediction": _coil_pred,
        "coilCoiling": bool(_coil_pred.get("coiling")),
        "coilReadinessScore": float(_coil_pred.get("readinessScore") or 0),
        "coilPredictedSide": _coil_pred.get("predictedSide"),
        "localBaseReversalPrediction": bullish_base,
        "localBaseReversalActive": bool(bullish_base.get("active")),
        "localBaseReversalConfidence": float(bullish_base.get("confidence") or 0),
        "localBaseReversalSide": bullish_base.get("side") or e.side.value,
        "expiryFastVerticalBurst": fast_vertical_burst,
        "momentType": (
            "armed_base_launch"
            if armed_launch
            else (
                "ELITE_BASE_READY"
                if elite_base_ready
                else (
                    "v_rip_session_low"
                    if v_rip_ready
                    else (
                        "building_rip_bullish"
                        if building_rip_ready
                        else (
                            "ict_base_armed"
                            if getattr(ict, "base_armed", False)
                            else (
                                "first_lift_local_base"
                                if first_lift
                                else (
                                    ict.pattern
                                    if ict.active
                                    else ("volume_awaken" if vol_awaken else e.tier)
                                )
                            )
                        )
                    )
                )
            )
        ),
        "ictReasons": ict.reasons,
    }
    from app.engines.early_radar_pad_capture import (
        building_coil_pad_lift_signal,
        stamp_early_radar_pad_capture,
    )

    if building_coil_pad_lift_signal(alert_out, _settings):
        alert_out["buildingCoilPadArmed"] = True

    if stamp_early_radar_pad_capture(alert_out, snap):
        tradeable = True
        alert_out["tradeable"] = True
    from app.engines.early_radar_pad_capture import building_armed_prelaunch_pad_lane

    if building_armed_prelaunch_pad_lane(alert_out, _settings):
        tradeable = True
        alert_out["tradeable"] = True
        alert_out["buildingArmedPrelaunchPad"] = True
    from app.engines.index_confirmed_local_base import stamp_index_confirmed_local_base

    if snap is not None:
        stamp_index_confirmed_local_base(alert_out, snap)
    from app.engines.sep917_legacy_profile import cheap_otm_stack_disabled

    if not cheap_otm_stack_disabled(_settings):
        from app.engines.near_base_session_capture import stamp_cheap_base_otm_tradeable

        if stamp_cheap_base_otm_tradeable(alert_out, snap=snap, settings=_settings):
            tradeable = True
        if _shallow_otm_local_base_tradeable(
            e,
            ict,
            structure_pad=structure_pad,
            snap=snap,
            settings=_settings,
        ):
            tradeable = True
            alert_out["tradeable"] = True
            alert_out["shallowOtmLocalBaseTradeable"] = True
    # Shallow OTM is history-only unless pad / cheap-base / index-confirmed capture stamped.
    if str(getattr(e, "moneyness", "") or "").upper() == "OTM":
        from app.engines.near_base_session_capture import otm_tradeable_preserved

        if cheap_otm_stack_disabled(_settings) or not otm_tradeable_preserved(
            alert_out, settings=_settings
        ):
            tradeable = False
            first_lift = False
            alert_out["tradeable"] = False
            alert_out["ictFirstLift"] = False
    from app.engines.live_entry_score import stamp_alert_live_entry_scores

    alert_out = stamp_alert_live_entry_scores(alert_out)
    return alert_out
