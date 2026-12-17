"""Base-depth shadow — SHADOW ONLY, never orders, never blocks.

Question it answers: when a top-tier (ELITE / EXPLODING) option sits at the base of a move —
within ``base_pct`` of its own 60-minute low — does the order book tell the real launches
(+30 % inside an hour) apart from the bases that fail?

Why: on 52 real trades (Nov 02–Dec 17) the bot rated the contract top-tier AT its base in 31,
then entered ~45 min later. But top-tier picks at a base become real moves only ~1 in 4–5, and
buying them lost money under every price/index filter tried. Dec 8–17 depth study (8 sessions,
3,498 base picks, 20 % real): the whole-book buy/sell imbalance was higher at real bases in
every time slot and index/side (median 0.74 vs 0.47); buy/sell ratio falling over 5 min,
premium still dropping hard and own OI building also leaned real. Not enough to trade — base
buying still lost on Dec 8–11 with the filters — so this logs the same picks forward until
~20 sessions can re-test it.

How it works:

1. ``observe_depth_row`` (depth recorder, every ~20 s): keeps ~45 min of depth samples per
   watched contract (ATM ± 2 strikes, CALL and PUT).
2. ``observe_tape_batch`` (premium tape): keeps each contract's minute lows for the last hour.
   A contract that is ELITE / EXPLODING, ATM or ITM, inside the window, within ``base_pct`` of
   its 60-min low and has a fresh depth sample → one ``pick`` row with the raw depth features
   and the study's four flags. At most once per contract per ``dedupe_minutes``.
3. Each pick is followed on the tape for ``followup_minutes`` → one ``followup`` row (best and
   worst move, premium change at +15 / +30 / +60 min, ``realMove`` = best ≥ +30 %).

Day type matters more than the book itself, so every pick carries its day context: the bot's live
``dayType`` / ``dayMode`` (same classifier the journal stamps), ``expiryDay`` for that index, and
the index read at that moment (position in today's range and move from the open in the pick's
direction, range so far, ``indexRead`` = trend_with / trend_against / chop). Dec 8–17 split:
base picks were real 47 % of the time on expiry days vs 14 % on other days, and on non-expiry
days the four depth signals barely moved the rate (8 % → 25 %). The summary reports every rate
by day type, expiry and index read, each broken down by signal count.

CALL and PUT are handled identically; "opposite side" is the same strike, other side.
Telemetry: ``telemetry/{date}.shadow_base_depth.jsonl`` (kept in the daily ZIP);
API ``/api/ai/base-depth-shadow/{date}``; HUD ``flags.baseDepthShadow``.
"""

from __future__ import annotations

import logging
import math
from collections import deque
from datetime import datetime
from typing import Any, Iterable, Mapping, Optional
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)

IST = ZoneInfo("Asia/Kolkata")
EVENT = "BASE_DEPTH_SHADOW"
DEPTH_KEEP_SECONDS = 2700.0  # 45 min: 35-min volume baseline + slack
FLAG_NAMES = ("bookImbalanceHigh", "buySellFalling", "droppingHard", "oiBuilding")
DAY_GROUPS = ("dayType", "expiryDay", "indexRead")

_day: str = ""
_depth: dict[str, deque] = {}            # key -> deque[(epoch, compact depth row)]
_mins: dict[str, dict[int, list[float]]] = {}  # key -> minute -> [low, last]
_last_pick: dict[str, datetime] = {}
_open: dict[str, dict[str, Any]] = {}    # pickId -> follow-up state
_day_cache: dict[tuple[str, int], dict[str, Any]] = {}  # (symbol, minute) -> day type / mode / expiry
_counts: dict[str, int] = {}
_last: Optional[dict[str, Any]] = None


def _settings() -> Any:
    from app.config import get_settings

    return get_settings()


def _zero_counts() -> dict[str, Any]:
    return {"picksCALL": 0, "picksPUT": 0, "followups": 0, "realCALL": 0, "realPUT": 0,
            "picksByDayType": {}, "picksExpiryDay": 0}


def reset_for_tests() -> None:
    global _day, _last, _counts
    _day = ""
    _depth.clear()
    _mins.clear()
    _last_pick.clear()
    _open.clear()
    _day_cache.clear()
    _counts = _zero_counts()
    _last = None


reset_for_tests()


def _roll(now: datetime) -> None:
    date = now.strftime("%Y-%m-%d")
    if date != _day:
        reset_for_tests()
        globals()["_day"] = date


def enabled(settings: Any = None) -> bool:
    s = settings or _settings()
    return bool(getattr(s, "base_depth_shadow_enabled", True))


def _ist(now: datetime) -> datetime:
    return now.astimezone(IST) if now.tzinfo else now.replace(tzinfo=IST)


def _minute(now: datetime) -> int:
    return now.hour * 60 + now.minute


def _hm_to_min(raw: Any, default: int) -> int:
    try:
        h, m = str(raw).strip().split(":")
        return int(h) * 60 + int(m)
    except (TypeError, ValueError):
        return default


def _num(v: Any) -> Optional[float]:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def _side(v: Any) -> str:
    return str(getattr(v, "value", v) or "").upper()


def _tolerances(settings: Any) -> dict[str, float]:
    out: dict[str, float] = {}
    for part in str(getattr(settings, "base_depth_shadow_otm_tolerance_csv", "") or "").split(","):
        if ":" in part:
            sym, val = part.split(":", 1)
            f = _num(val)
            if f is not None:
                out[sym.strip().upper()] = f
    return out


def _opposite_key(key: str) -> str:
    sym, side, strike = (key.split(":") + ["", "", ""])[:3]
    return f"{sym}:{'PUT' if side == 'CALL' else 'CALL'}:{strike}"


# ----------------------------------------------------------------------------- depth side


def observe_depth_row(now: datetime, row: Mapping[str, Any]) -> None:
    """Depth-recorder hook: keep recent depth samples per contract. Never raises."""
    try:
        if not enabled():
            return
        current = _ist(now)
        _roll(current)
        epoch = current.timestamp()
        for c in row.get("contracts") or ():
            key = str(c.get("key") or "")
            if not key:
                continue
            dq = _depth.setdefault(key, deque())
            dq.append((epoch, dict(c)))
            while dq and epoch - dq[0][0] > DEPTH_KEEP_SECONDS:
                dq.popleft()
    except Exception as exc:  # pragma: no cover - research must never disturb the live loop
        logger.debug("base-depth shadow depth sample skipped: %s", exc)


def _depth_at(key: str, epoch: float, *, max_age: float) -> Optional[dict[str, Any]]:
    """Latest depth sample at or before ``epoch`` and no older than ``max_age`` seconds."""
    dq = _depth.get(key)
    if not dq:
        return None
    for ts, c in reversed(dq):
        if ts <= epoch + 1e-6:
            return c if epoch - ts <= max_age else None
    return None


def _log_ratio(buy: Any, sell: Any) -> Optional[float]:
    b, s = _num(buy), _num(sell)
    if not b or not s or b <= 0 or s <= 0:
        return None
    return math.log(b / s)


def _pct(now_v: Any, then_v: Any) -> Optional[float]:
    a, b = _num(now_v), _num(then_v)
    if a is None or not b:
        return None
    return round((a / b - 1.0) * 100.0, 2)


def depth_features(key: str, now: datetime, settings: Any = None) -> Optional[dict[str, Any]]:
    """Raw depth features for ``key`` at ``now`` from samples already seen (no look-ahead)."""
    s = settings or _settings()
    epoch = _ist(now).timestamp()
    max_age = float(getattr(s, "base_depth_shadow_depth_max_age_seconds", 60.0) or 60.0)
    cur = _depth_at(key, epoch, max_age=max_age)
    if cur is None:
        return None
    ago5 = _depth_at(key, epoch - 300.0, max_age=120.0)
    ago35 = _depth_at(key, epoch - 2100.0, max_age=420.0)
    out: dict[str, Any] = {
        "bookImbalance": _num(cur.get("bookImbalance")),
        "depthImbalance5": _num(cur.get("depthImbalance5")),
        "spreadPct": _num(cur.get("spreadPct")),
        "depthLtp": _num(cur.get("ltp")),
        "vwapGapPct": _pct(cur.get("ltp"), cur.get("avgPrice")),
        "buySellChange5": None,
        "oiChange5Pct": None,
        "volumeSurge": None,
        "oppOiChange5Pct": None,
    }
    if ago5 is not None:
        r_now = _log_ratio(cur.get("totalBuyQty"), cur.get("totalSellQty"))
        r_then = _log_ratio(ago5.get("totalBuyQty"), ago5.get("totalSellQty"))
        if r_now is not None and r_then is not None:
            out["buySellChange5"] = round(r_now - r_then, 4)
        out["oiChange5Pct"] = _pct(cur.get("oi"), ago5.get("oi"))
        if ago35 is not None:
            v_now, v5, v35 = _num(cur.get("volume")), _num(ago5.get("volume")), _num(ago35.get("volume"))
            if v_now is not None and v5 is not None and v35 is not None:
                baseline = (v5 - v35) / 6.0
                if baseline > 0:
                    out["volumeSurge"] = round((v_now - v5) / baseline, 2)
    opp = _opposite_key(key)
    o_now = _depth_at(opp, epoch, max_age=max_age)
    o_then = _depth_at(opp, epoch - 300.0, max_age=120.0)
    if o_now is not None and o_then is not None:
        out["oppOiChange5Pct"] = _pct(o_now.get("oi"), o_then.get("oi"))
    return out


def study_flags(features: Mapping[str, Any], mom3_pct: Optional[float], settings: Any = None) -> dict[str, bool]:
    """The four Dec 8–17 study signals (thresholds learned on Dec 8–11; raw values logged too)."""
    s = settings or _settings()
    bi = _num(features.get("bookImbalance"))
    bs = _num(features.get("buySellChange5"))
    oi = _num(features.get("oiChange5Pct"))
    return {
        "bookImbalanceHigh": bi is not None
        and bi >= float(getattr(s, "base_depth_shadow_book_imbalance_min", 0.672)),
        "buySellFalling": bs is not None
        and bs <= float(getattr(s, "base_depth_shadow_buy_sell_change_max", -0.085)),
        "droppingHard": mom3_pct is not None
        and mom3_pct <= float(getattr(s, "base_depth_shadow_mom3_max_pct", -3.6)),
        "oiBuilding": oi is not None
        and oi >= float(getattr(s, "base_depth_shadow_oi5_min_pct", 5.6)),
    }


# ------------------------------------------------------------------------------- day side


def _session_day(symbol: str, snap: Any, minute: int, settings: Any) -> dict[str, Any]:
    """Live day type / mode (entry day policy) and expiry flag for one index, cached per minute."""
    ck = (symbol, minute)
    if ck in _day_cache:
        return _day_cache[ck]
    out: dict[str, Any] = {"dayType": None, "dayMode": None, "expiryDay": None}
    if snap is not None:
        try:
            from app.engines.auto_trader import get_state
            from app.engines.entry_day_adaptive import resolve_entry_day_policy

            policy = resolve_entry_day_policy(snapshots={symbol: snap}, state=get_state(), settings=settings)
            out["dayType"] = str(getattr(policy, "day_type", "") or "").upper() or None
            out["dayMode"] = str(getattr(policy, "day_mode", "") or "").upper() or None
        except Exception as exc:  # pragma: no cover - research only
            logger.debug("base-depth shadow day policy skipped: %s", exc)
        try:
            from app.engines.expiry_day_guards import is_symbol_expiry_day

            out["expiryDay"] = bool(is_symbol_expiry_day(snap))
        except Exception as exc:  # pragma: no cover - research only
            logger.debug("base-depth shadow expiry check skipped: %s", exc)
    if len(_day_cache) > 64:
        _day_cache.clear()
    _day_cache[ck] = out
    return out


def index_read(symbol: str, side: str, snap: Any, settings: Any = None) -> dict[str, Any]:
    """Index position / move in the pick's direction and a trend-or-chop read (CE/PE mirrored)."""
    s = settings or _settings()
    out: dict[str, Any] = {"indexPosition": None, "indexMoveFromOpenPct": None,
                           "indexRangePct": None, "indexRead": None}
    if snap is None:
        return out
    try:
        from app.engines.with_day_waivers import index_direction_read

        read = index_direction_read(symbol, side, snap)
    except Exception as exc:  # pragma: no cover - research only
        logger.debug("base-depth shadow index read skipped: %s", exc)
        read = None
    if not read:
        return out
    hi, lo, day_open = float(read["dayHigh"]), float(read["dayLow"]), float(read["dayOpen"])
    move = float(read["indexMoveFromOpenPct"])  # + = towards the pick's direction
    range_pct = (hi - lo) / day_open * 100.0
    net_share = abs(move) / range_pct if range_pct > 0 else 0.0
    trend = (
        net_share >= float(getattr(s, "base_depth_shadow_trend_net_share_min", 0.55))
        and range_pct >= float(getattr(s, "base_depth_shadow_trend_range_min_pct", 0.35))
    )
    out.update({
        "indexPosition": round(float(read["positionInDirection"]), 3),
        "indexMoveFromOpenPct": round(move, 3),
        "indexRangePct": round(range_pct, 3),
        "indexRead": ("trend_with" if move > 0 else "trend_against") if trend else "chop",
    })
    return out


# ------------------------------------------------------------------------------ tape side


def _note_minute(key: str, minute: int, premium: float, keep: int) -> None:
    d = _mins.get(key)
    if d is None:
        d = _mins[key] = {}
    cell = d.get(minute)
    if cell is None:
        d[minute] = [premium, premium]
        for old in [m for m in d if m < minute - keep]:
            del d[old]
    else:
        cell[0] = min(cell[0], premium)
        cell[1] = premium


def _base_read(key: str, minute: int, premium: float, settings: Any) -> Optional[dict[str, Any]]:
    """Where the premium sits vs its own trailing low (no look-ahead). None without history."""
    d = _mins.get(key) or {}
    lookback = int(getattr(settings, "base_depth_shadow_low_lookback_minutes", 60) or 60)
    need = int(getattr(settings, "base_depth_shadow_min_history_minutes", 15) or 0)
    window = [m for m in d if minute - lookback <= m <= minute]
    if not window or min(window) > minute - need:
        return None
    low = min(d[m][0] for m in window)
    if low <= 0:
        return None
    low_minute = max(m for m in window if d[m][0] == low)
    prior = [m for m in d if m <= minute - 3]
    mom3 = round((premium / d[max(prior)][1] - 1.0) * 100.0, 2) if prior and d[max(prior)][1] > 0 else None
    return {
        "low60": round(low, 2),
        "offLowPct": round((premium / low - 1.0) * 100.0, 2),
        "lowAgeMin": minute - low_minute,
        "mom3Pct": mom3,
    }


def _atm_or_itm(contract: Mapping[str, Any], settings: Any) -> bool:
    sym = str(contract.get("symbol") or "").upper()
    side = _side(contract.get("side"))
    strike, spot = _num(contract.get("strike")), _num(contract.get("spot"))
    if not strike or not spot:
        return False
    tol = _tolerances(settings).get(sym, 0.0)
    if side == "CALL":
        return strike <= spot + tol
    if side == "PUT":
        return strike >= spot - tol
    return False


def _maybe_pick(
    now: datetime,
    minute: int,
    contract: Mapping[str, Any],
    settings: Any,
    snapshots: Optional[Mapping[str, Any]] = None,
) -> Optional[dict[str, Any]]:
    global _last
    key = str(contract.get("key") or "")
    side = _side(contract.get("side"))
    premium = _num(contract.get("premium"))
    if not key or side not in ("CALL", "PUT") or not premium or premium <= 0:
        return None
    tiers = {t.strip().upper() for t in str(getattr(settings, "base_depth_shadow_tiers_csv", "ELITE,EXPLODING") or "").split(",") if t.strip()}
    tier = str(contract.get("tier") or "").upper()
    if not tier or (tiers and tier not in tiers):
        return None
    start = _hm_to_min(getattr(settings, "base_depth_shadow_start_hm", "09:45"), 585)
    end = _hm_to_min(getattr(settings, "base_depth_shadow_end_hm", "15:05"), 905)
    if not (start <= minute <= end) or not _atm_or_itm(contract, settings):
        return None
    dedupe = float(getattr(settings, "base_depth_shadow_dedupe_minutes", 5.0) or 0.0) * 60.0
    last = _last_pick.get(key)
    if last is not None and (now - last).total_seconds() < dedupe:
        return None
    base = _base_read(key, minute, premium, settings)
    if base is None or base["offLowPct"] > float(getattr(settings, "base_depth_shadow_base_pct", 10.0)):
        return None
    feats = depth_features(key, now, settings)
    if feats is None:
        return None  # contract not in the depth watch-list right now
    max_open = int(getattr(settings, "base_depth_shadow_max_open", 200) or 200)
    if len(_open) >= max_open:
        return None
    flags = study_flags(feats, base["mom3Pct"], settings)
    sym = str(contract.get("symbol") or "").upper()
    snap = (snapshots or {}).get(sym)
    day = {**_session_day(sym, snap, minute, settings), **index_read(sym, side, snap, settings)}
    pick_id = f"{key}@{now.strftime('%H:%M:%S')}"
    row = {
        "event": EVENT,
        "shadowOnly": True,
        "kind": "pick",
        "pickId": pick_id,
        "key": key,
        "symbol": sym,
        "side": side,
        "strike": _num(contract.get("strike")),
        "premium": round(premium, 2),
        "tier": tier,
        "explosionScore": _num(contract.get("explosionScore")),
        "momentType": contract.get("momentType"),
        "spot": _num(contract.get("spot")),
        **base,
        **feats,
        **day,
        "flags": flags,
        "signalCount": sum(1 for v in flags.values() if v),
    }
    _last_pick[key] = now
    _open[pick_id] = {
        "pickId": pick_id, "key": key, "side": side, "at": now, "premium": premium,
        "best": premium, "worst": premium, "bestAt": now, "checkpoints": {},
        "signalCount": row["signalCount"], "flags": flags,
        "day": {k: day.get(k) for k in DAY_GROUPS},
    }
    _counts[f"picks{side}"] = _counts.get(f"picks{side}", 0) + 1
    dt_key = str(day.get("dayType") or "unknown")
    _counts["picksByDayType"][dt_key] = _counts["picksByDayType"].get(dt_key, 0) + 1
    if day.get("expiryDay"):
        _counts["picksExpiryDay"] += 1
    _last = {"at": now.isoformat(), "key": key, "offLowPct": base["offLowPct"],
             "bookImbalance": feats.get("bookImbalance"), "signalCount": row["signalCount"],
             "dayType": day.get("dayType"), "expiryDay": day.get("expiryDay"), "indexRead": day.get("indexRead")}
    return row


def _followup_row(st: Mapping[str, Any], now: datetime, *, truncated: bool, settings: Any) -> dict[str, Any]:
    p0 = float(st["premium"])
    best_pct = round((st["best"] / p0 - 1.0) * 100.0, 2)
    real = best_pct >= float(getattr(settings, "base_depth_shadow_real_move_pct", 30.0) or 30.0)
    return {
        "event": EVENT,
        "shadowOnly": True,
        "kind": "followup",
        "pickId": st["pickId"],
        "key": st["key"],
        "side": st["side"],
        "pickedAt": st["at"].isoformat(),
        "premium": round(p0, 2),
        "bestPct": best_pct,
        "bestAfterMin": round((st["bestAt"] - st["at"]).total_seconds() / 60.0, 1),
        "worstPct": round((st["worst"] / p0 - 1.0) * 100.0, 2),
        **{f"chg{m}Pct": st["checkpoints"].get(m) for m in (15, 30, 60)},
        "minutesFollowed": round((now - st["at"]).total_seconds() / 60.0, 1),
        "truncated": truncated,
        "realMove": real,
        "signalCount": st["signalCount"],
        "flags": st["flags"],
        **(st.get("day") or {}),
    }


def _follow(now: datetime, prices: Mapping[str, float], settings: Any) -> list[dict[str, Any]]:
    horizon = float(getattr(settings, "base_depth_shadow_followup_minutes", 60) or 60) * 60.0
    end_min = _hm_to_min(getattr(settings, "base_depth_shadow_session_end_hm", "15:25"), 925)
    session_over = _minute(now) >= end_min
    rows: list[dict[str, Any]] = []
    for pick_id in list(_open):
        st = _open[pick_id]
        px = prices.get(st["key"])
        elapsed = (now - st["at"]).total_seconds()
        if px is not None and px > 0 and elapsed > 0:
            if px > st["best"]:
                st["best"], st["bestAt"] = px, now
            st["worst"] = min(st["worst"], px)
            for m in (15, 30, 60):
                if m not in st["checkpoints"] and elapsed >= m * 60.0:
                    st["checkpoints"][m] = round((px / st["premium"] - 1.0) * 100.0, 2)
        if elapsed >= horizon or session_over:
            row = _followup_row(st, now, truncated=elapsed < horizon, settings=settings)
            rows.append(row)
            _counts["followups"] = _counts.get("followups", 0) + 1
            if row["realMove"]:
                _counts[f"real{st['side']}"] = _counts.get(f"real{st['side']}", 0) + 1
            del _open[pick_id]
    return rows


def observe_tape_batch(
    now: datetime,
    contracts: Iterable[Mapping[str, Any]],
    snapshots: Optional[Mapping[str, Any]] = None,
) -> list[dict[str, Any]]:
    """Premium-tape hook: keep minute lows, log new base picks, close follow-ups. Never raises.

    ``snapshots`` (symbol → live snapshot) only feed the day context stamped on a pick.
    """
    try:
        s = _settings()
        if not enabled(s):
            return []
        current = _ist(now)
        _roll(current)
        minute = _minute(current)
        keep = int(getattr(s, "base_depth_shadow_low_lookback_minutes", 60) or 60) + 1
        rows: list[dict[str, Any]] = []
        prices: dict[str, float] = {}
        batch = list(contracts or ())
        for c in batch:
            key = str(c.get("key") or "")
            p = _num(c.get("premium"))
            if key and p and p > 0:
                prices[key] = p
        rows.extend(_follow(current, prices, s))
        for c in batch:
            key = str(c.get("key") or "")
            if key not in prices:
                continue
            _note_minute(key, minute, prices[key], keep)
            pick = _maybe_pick(current, minute, c, s, snapshots)
            if pick is not None:
                rows.append(pick)
        return rows
    except Exception as exc:  # pragma: no cover - research must never disturb the live loop
        logger.debug("base-depth shadow tape batch skipped: %s", exc)
        return []


# --------------------------------------------------------------------------- read-outs


def summarize(events: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    """Real-move rate by side, by signal count and by each study flag (picks joined to follow-ups)."""
    rows = [e for e in events if e.get("event") == EVENT]
    picks = {str(r.get("pickId")): r for r in rows if r.get("kind") == "pick"}
    done = {str(r.get("pickId")): r for r in rows if r.get("kind") == "followup"}

    def rate(ids: list[str]) -> dict[str, Any]:
        closed = [done[i] for i in ids if i in done]
        real = sum(1 for r in closed if r.get("realMove"))
        return {
            "picks": len(ids),
            "followedUp": len(closed),
            "realMoves": real,
            "realMovePct": round(real * 100.0 / len(closed), 1) if closed else None,
        }

    by_side = {side: rate([i for i, p in picks.items() if p.get("side") == side]) for side in ("CALL", "PUT")}
    by_count = {
        str(n): rate([i for i, p in picks.items() if int(p.get("signalCount") or 0) == n])
        for n in range(len(FLAG_NAMES) + 1)
    }
    by_flag = {
        f: {
            "on": rate([i for i, p in picks.items() if (p.get("flags") or {}).get(f)]),
            "off": rate([i for i, p in picks.items() if not (p.get("flags") or {}).get(f)]),
        }
        for f in FLAG_NAMES
    }
    def by_signals(ids: list[str]) -> dict[str, Any]:
        return {str(n): rate([i for i in ids if int(picks[i].get("signalCount") or 0) == n])
                for n in range(len(FLAG_NAMES) + 1)}

    by_day: dict[str, dict[str, Any]] = {}
    for field in DAY_GROUPS:
        groups: dict[str, list[str]] = {}
        for i, p in picks.items():
            groups.setdefault(str(p.get(field)) if p.get(field) is not None else "unknown", []).append(i)
        by_day[field] = {
            g: {**rate(ids), "bySignalCount": by_signals(ids)} for g, ids in sorted(groups.items())
        }
    return {
        "picks": len(picks),
        "followups": len(done),
        "all": rate(list(picks)),
        "bySide": by_side,
        "bySignalCount": by_count,
        "byFlag": by_flag,
        "byDayType": by_day["dayType"],
        "byExpiryDay": by_day["expiryDay"],
        "byIndexRead": by_day["indexRead"],
    }


def status_summary(settings: Any = None, now: Optional[datetime] = None) -> dict[str, Any]:
    s = settings or _settings()
    _roll(_ist(now or datetime.now(IST)))
    return {
        "enabled": enabled(s),
        "shadowOnly": True,
        "window": f"{getattr(s, 'base_depth_shadow_start_hm', '09:45')}–{getattr(s, 'base_depth_shadow_end_hm', '15:05')} IST",
        "tiers": str(getattr(s, "base_depth_shadow_tiers_csv", "ELITE,EXPLODING")),
        "basePct": float(getattr(s, "base_depth_shadow_base_pct", 10.0)),
        "followupMinutes": int(getattr(s, "base_depth_shadow_followup_minutes", 60) or 60),
        "depthRecorderOn": bool(getattr(s, "depth_recorder_enabled", False)),
        "thresholds": {
            "bookImbalanceMin": float(getattr(s, "base_depth_shadow_book_imbalance_min", 0.672)),
            "buySellChangeMax": float(getattr(s, "base_depth_shadow_buy_sell_change_max", -0.085)),
            "mom3MaxPct": float(getattr(s, "base_depth_shadow_mom3_max_pct", -3.6)),
            "oi5MinPct": float(getattr(s, "base_depth_shadow_oi5_min_pct", 5.6)),
        },
        "today": {**_counts, "picksByDayType": dict(_counts["picksByDayType"])},
        "openFollowups": len(_open),
        "contractsWithDepth": len(_depth),
        "last": _last,
    }
