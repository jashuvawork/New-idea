#!/usr/bin/env python3
"""Blocked-moments audit — real index + option moves the bot saw but did not trade, and why.

Read-only analysis over daily radar ZIPs (premium tape + funnel events). No orders, no config.

A MOMENT is an ATM±2 option whose premium rises ≥ ``--min-rise`` % (default 30) off its
30-min low while the index moves the same way (CE: spot up, PE: spot down) by ≥
``--index-min`` % (default 0.15) over the same stretch. One moment per index+side per
overlapping window (the biggest strike wins).

For each moment: was it DETECTED on the radar, was it ENTERED (any strike, same index+side),
and if detected-but-not-entered, which blockers fired between the base and the trigger
(first blocker, most frequent blocker, and their timestamps).

BLOCKER SCORECARD: for every block reason, each first block per index+side per 30 min
(ATM±2) is replayed from the tape price at that moment with one fixed exit (18 % stop clamped
9–40 pts, trail arms at +20 % keeping half, 30-min limit, 15:15 flat, 0.5 % slippage,
₹18k per trade). Positive average = the blocker mostly stopped winners (costing money);
negative = it mostly stopped losers (protecting). Downstream gates (lift-confirm, preorder)
are not replayed, so a positive blocker is a candidate to investigate, not a proven fix.

Usage (from backend/):
  .venv/bin/python scripts/blocked_moments_audit.py --zips DIR [--dates 2026-12-01,...]
      [--api-base https://api.jashuvatrade.xyz [--last 15]]  # download missing ZIPs (read-only GET)
      [--out-json out.json] [--out-md out.md]
"""

from __future__ import annotations

import argparse
import collections
import json
import statistics as st
import sys
import time
import urllib.request
import zipfile
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Optional

P = datetime.fromisoformat
STEP = {"NIFTY": 50.0, "SENSEX": 100.0}
CAPITAL = 18000.0
NOISE_REASONS = {"elite_signal", "exploding_signal"}  # routing labels, not blockers
RANK_LABELS = ("positive_", "building_rip_bullish", "negative_")  # ranking notes on rank-cut rows


def norm_reason(r: Any) -> str:
    """Collapse numeric variants; ranking notes logged as GATED mean 'ranked below the cut'."""
    import re

    r = str(r or "")
    if r.startswith(RANK_LABELS):
        return "rank_below_cut"
    r = re.sub(r"_local_\d+pct$", "_local_N%", r)
    r = re.sub(r"_\d+(\.\d+)?%$", "_N%", r)
    r = re.sub(r"chop_live_extended_chase_pad_[\d.]+%", "chop_live_extended_chase_pad_N%", r)
    r = re.sub(r"daily_trade_cap_\d+>=\d+", "daily_trade_cap_N", r)
    r = re.sub(r"^instrument_cooldown_.*$", "instrument_cooldown", r)
    r = re.sub(r"^symbol_cooldown_.*$", "symbol_cooldown", r)
    r = re.sub(r"_v3_-?[\d.]+$", "_v3_N", r)
    r = re.sub(r"^ict_late_fade_chase_peak_.*$", "ict_late_fade_chase_peak", r)
    r = re.sub(r"^coil_top_elite_position_.*$", "coil_top_elite_position", r)
    return r


FAMILIES = [
    ("chase (FVQ / past base / explosive / post-peak)", ("elite_fvq_chase", "chase_past_local_base", "explosive_chase_local",
     "post_peak_chase", "late_chase", "extended_chase", "perfect_score_chase", "chase_blocked", "rip_fall_entry",
     "late_fade_chase", "coil_top_elite_position")),
    ("explosion near-miss / entry check", ("explosion_near_miss", "explosion_entry_check_failed")),
    ("elite score below cut", ("elite_score_below_",)),
    ("elite timing / setup", ("elite_timing_", "elite_setup_not_", "elite_v_rip_shallow", "elite_shallow_first_lift", "immature_base")),
    ("premium fading at order", ("premium_fading", "premium_5m_fading", "premium_1m_fading")),
    ("open book 09:15-10:00", ("open_", "before_entry_window")),
    ("expiry book (OTM/ITM rules)", ("best_trade_block_expiry", "call_not_itm", "put_not_itm", "moneyness_")),
    ("cooldown after a trade (instrument / symbol)", ("instrument_cooldown", "symbol_cooldown")),
    ("session loss / caps", ("session_same_", "DAILY_LOSS_STOP", "daily_trade_cap", "reentry_")),
    ("ranking below cut", ("rank_below_cut",)),
]


def family(r: str) -> str:
    for name, keys in FAMILIES:
        if any(k in r for k in keys):
            return name
    return "other"


def sim_exit(path: list[tuple[datetime, float]], t0: datetime, px: float) -> float:
    """Fixed test exit — return fraction."""
    en = px * 1.005
    stop = max(9.0, min(40.0, 0.18 * en))
    peak = en
    for ts, p in path:
        if ts <= t0:
            continue
        peak = max(peak, p)
        if peak >= en * 1.2 and p <= en * (1 + 0.5 * (peak / en - 1)):
            return p * 0.995 / en - 1
        if (ts - t0).total_seconds() >= 10 and p <= en - stop:
            return p * 0.995 / en - 1
        if (ts - t0).total_seconds() >= 1800 or ts.strftime("%H:%M") >= "15:15":
            return p * 0.995 / en - 1
    return (path[-1][1] * 0.995 / en - 1) if path else 0.0


def load_day(zpath: Path) -> tuple[dict, dict, list[dict]]:
    paths: dict[str, list] = collections.defaultdict(list)
    spot: dict[str, list] = collections.defaultdict(list)
    with zipfile.ZipFile(zpath) as z:
        with z.open("premium_tape.jsonl") as fh:
            for raw in fh:
                b = json.loads(raw)
                ts = P(b["ts"])
                seen = set()
                for c in b.get("contracts") or []:
                    sym = str(c.get("symbol") or "")
                    if sym not in STEP:
                        continue
                    if sym not in seen and c.get("spot"):
                        seen.add(sym)
                        spot[sym].append((ts, float(c["spot"])))
                    atm, prem = c.get("atmStrike"), c.get("premium")
                    if not atm or not prem:
                        continue
                    if abs(float(c["strike"]) - float(atm)) <= 2 * STEP[sym] + 1e-6:
                        paths[c["key"]].append((ts, float(prem)))
        events = []
        with z.open("funnel_events.jsonl") as fh:
            for raw in fh:
                e = json.loads(raw)
                if e.get("event") in ("DETECTED", "GATED", "ORDER_REJECTED", "ENTERED", "SELECTED", "RANKED_OUT"):
                    if e.get("reason"):
                        e["reason"] = norm_reason(e["reason"])
                    events.append(e)
    return paths, spot, events


def spot_at(series: list, t: datetime) -> Optional[float]:
    v = None
    for ts, p in series:
        if ts > t:
            break
        v = p
    return v


def find_moments(paths: dict, spot: dict, min_rise: float, index_min: float) -> list[dict]:
    cands = []
    for key, pth in paths.items():
        sym, side, _ = key.split(":")
        win: collections.deque = collections.deque()
        skip_until: Optional[datetime] = None
        for i, (ts, p) in enumerate(pth):
            while win and (ts - win[0][0]).total_seconds() > 1800:
                win.popleft()
            while win and win[-1][1] >= p:
                win.pop()
            win.append((ts, p))
            if skip_until and ts < skip_until:
                continue
            base_t, base = win[0]
            if base <= 0 or p < base * (1 + min_rise / 100):
                continue
            # trigger at ts; peak within 60 min of the trigger
            peak_t, peak = ts, p
            for ts2, p2 in pth[i:]:
                if (ts2 - ts).total_seconds() > 3600:
                    break
                if p2 > peak:
                    peak_t, peak = ts2, p2
            s0, s1 = spot_at(spot[sym], base_t), spot_at(spot[sym], ts)
            idx = ((s1 / s0 - 1) * 100 * (1 if side == "CALL" else -1)) if s0 and s1 else 0.0
            if idx >= index_min:
                cands.append(dict(key=key, symbol=sym, side=side, baseAt=base_t, base=base,
                                  triggerAt=ts, trigger=p, peakAt=peak_t, peak=peak,
                                  risePct=(peak / base - 1) * 100, indexMovePct=idx))
            skip_until = peak_t + timedelta(minutes=30)
    # one per symbol+side per overlapping window — biggest rise wins
    cands.sort(key=lambda m: -m["risePct"])
    kept: list[dict] = []
    for m in cands:
        if any(k["symbol"] == m["symbol"] and k["side"] == m["side"]
               and not (m["peakAt"] < k["baseAt"] or m["baseAt"] > k["peakAt"]) for k in kept):
            continue
        kept.append(m)
    return sorted(kept, key=lambda m: m["baseAt"])


def classify(m: dict, events: list[dict], paths: dict) -> dict:
    sym, side = m["symbol"], m["side"]
    lo, hi = m["baseAt"], m["peakAt"]
    same = [e for e in events if e.get("symbol") == sym and e.get("side") == side and lo <= P(e["ts"]) <= hi]
    sess = [e for e in events if e.get("key") == "SESSION" and lo <= P(e["ts"]) <= m["triggerAt"]]
    det = [e for e in same if e["event"] == "DETECTED"]
    ent = [e for e in same if e["event"] == "ENTERED"]
    out = dict(m)
    out["detected"] = bool(det)
    out["firstDetectedAt"] = P(det[0]["ts"]) if det else None
    out["entered"] = bool(ent)
    out["enteredAt"] = P(ent[0]["ts"]) if ent else None
    # blockers in the catchable window: base → trigger (+5 min grace), this key first
    w_hi = m["triggerAt"] + timedelta(minutes=5)
    blk = [e for e in events if e.get("event") in ("GATED", "ORDER_REJECTED")
           and e.get("key") == m["key"] and lo <= P(e["ts"]) <= w_hi
           and e.get("reason") not in NOISE_REASONS]
    if not blk:
        blk = [e for e in events if e.get("event") in ("GATED", "ORDER_REJECTED")
               and e.get("symbol") == sym and e.get("side") == side and lo <= P(e["ts"]) <= w_hi
               and e.get("reason") not in NOISE_REASONS]
    blk += sess
    cnt = collections.Counter(e.get("reason") for e in blk)
    out["blockers"] = dict(cnt.most_common(8))
    out["firstBlocker"] = (blk[0].get("reason"), P(blk[0]["ts"])) if blk else None
    out["mainBlocker"] = cnt.most_common(1)[0][0] if cnt else None
    out["preorderRejects"] = [(e.get("reason"), e["ts"][11:19]) for e in blk if e["event"] == "ORDER_REJECTED"][:4]
    if out["entered"]:
        out["status"] = "ENTERED"
    elif not out["detected"]:
        out["status"] = "NOT_DETECTED"
    elif sess and not [e for e in blk if e.get("key") != "SESSION"]:
        out["status"] = "SESSION_WINDOW"
    else:
        out["status"] = "DETECTED_BLOCKED"
    # what a trade at first detection after the base would have made (fixed exit)
    pth = paths.get(m["key"], [])
    t0 = (out["firstBlocker"][1] if out["firstBlocker"] else None) or out["firstDetectedAt"] or m["baseAt"]
    a = [(ts, p) for ts, p in pth if ts >= t0]
    out["potentialPct"] = round(sim_exit(pth, a[0][0], a[0][1]) * 100, 1) if a else None
    return out


def blocker_episodes(events: list[dict], paths: dict, day: str) -> list[dict]:
    blk = sorted((e for e in events if e.get("event") in ("GATED", "ORDER_REJECTED")
                  and e.get("reason") and e.get("reason") not in NOISE_REASONS
                  and e.get("key") in paths), key=lambda e: e["ts"])
    last: dict = {}
    rows = []
    for e in blk:
        k = (e["reason"], e["symbol"], e["side"])
        t = P(e["ts"])
        if k in last and t - last[k] < timedelta(minutes=30):
            continue
        last[k] = t
        pth = paths[e["key"]]
        a = [(ts, p) for ts, p in pth if ts >= t]
        if not a:
            continue
        r = sim_exit(pth, a[0][0], a[0][1])
        rows.append(dict(day=day, reason=e["reason"], key=e["key"], side=e["side"], at=e["ts"][11:16], ret=r))
    return rows


def fetch(api: str, day: str, dest: Path) -> bool:
    try:
        with urllib.request.urlopen(f"{api.rstrip('/')}/api/ai/radar-archives/{day}", timeout=120) as r:
            dest.write_bytes(r.read())
        return True
    except Exception as exc:  # noqa: BLE001
        print(f"  {day}: download failed ({exc})", file=sys.stderr)
        return False


def fmt_t(t: Optional[datetime]) -> str:
    return t.strftime("%H:%M") if t else "-"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--zips", required=True)
    ap.add_argument("--dates", default="")
    ap.add_argument("--api-base", default="")
    ap.add_argument("--last", type=int, default=0, help="with --api-base: newest N archived sessions")
    ap.add_argument("--min-rise", type=float, default=30.0)
    ap.add_argument("--index-min", type=float, default=0.15)
    ap.add_argument("--split", default="", help="first day of the second half (default: midpoint)")
    ap.add_argument("--out-json", default="")
    ap.add_argument("--out-md", default="")
    args = ap.parse_args()
    zdir = Path(args.zips)
    zdir.mkdir(parents=True, exist_ok=True)
    days = [d for d in args.dates.split(",") if d]
    if not days and args.api_base and args.last > 0:
        with urllib.request.urlopen(f"{args.api_base.rstrip('/')}/api/ai/radar-archives?limit={args.last}", timeout=60) as r:
            days = sorted(a["date"] for a in json.load(r).get("archives") or [])
    days = days or sorted(p.stem[6:] for p in zdir.glob("radar-*.zip"))
    if not args.split and days:
        args.split = days[len(days) // 2]
    moments: list[dict] = []
    episodes: list[dict] = []
    for day in days:
        zp = zdir / f"radar-{day}.zip"
        if not zp.exists():
            if not args.api_base or not fetch(args.api_base, day, zp):
                continue
            time.sleep(2)
        paths, spot, events = load_day(zp)
        for m in find_moments(paths, spot, args.min_rise, args.index_min):
            moments.append({"day": day, **classify(m, events, paths)})
        episodes += blocker_episodes(events, paths, day)

    lines = [f"# Blocked moments audit — {days[0]} → {days[-1]} ({len(days)} sessions)", "",
             f"Moment = ATM±2 option ≥ +{args.min_rise:g}% off its 30-min low with the index ≥ "
             f"{args.index_min:g}% the same way. Fixed test exit, ₹{CAPITAL:,.0f}/trade. "
             f"Halves split at {args.split}.", ""]
    stc = collections.Counter(m["status"] for m in moments)
    lines += ["## Moments", "", "| Status | Count |", "|---|---|"]
    lines += [f"| {k} | {v} |" for k, v in stc.most_common()]
    lines += ["", "| Day | Contract | Base → peak | Rise | Index | Status | First blocker | Main blocker | If bought at first block |",
              "|---|---|---|---|---|---|---|---|---|"]
    for m in moments:
        fb = f"{m['firstBlocker'][0]} {fmt_t(m['firstBlocker'][1])}" if m["firstBlocker"] else "-"
        lines.append(
            f"| {m['day']} | {m['key']} | {m['base']:.0f} @{fmt_t(m['baseAt'])} → {m['peak']:.0f} @{fmt_t(m['peakAt'])} "
            f"| +{m['risePct']:.0f}% | {m['indexMovePct']:+.2f}% | {m['status']} | {fb} | {m['mainBlocker'] or '-'} "
            f"| {m['potentialPct'] if m['potentialPct'] is not None else '-'}% |")
    blocked = [m for m in moments if m["status"] == "DETECTED_BLOCKED"]
    mb = collections.Counter(m["mainBlocker"] for m in blocked)
    fbc = collections.Counter(m["firstBlocker"][0] for m in blocked if m["firstBlocker"])
    lines += ["", "## Which blocker stopped detected moments", "", "| Blocker | Main blocker of | First blocker of |", "|---|---|---|"]
    for r in sorted(set(mb) | set(fbc), key=lambda r: -(mb[r] + fbc[r])):
        lines.append(f"| {r} | {mb[r]} | {fbc[r]} |")

    fam = collections.Counter(family(m["mainBlocker"] or "") for m in blocked)
    lines += ["", "## By blocker family (main blocker of detected-but-blocked moments)", "",
              "| Family | Moments | Avg if bought at first block |", "|---|---|---|"]
    for f_, n in fam.most_common():
        pots = [m["potentialPct"] for m in blocked if family(m["mainBlocker"] or "") == f_ and m["potentialPct"] is not None]
        lines.append(f"| {f_} | {n} | {st.mean(pots):+.1f}% |" if pots else f"| {f_} | {n} | - |")
    fb = collections.defaultdict(list)
    for e in episodes:
        fb[family(e["reason"])].append(e)
    lines += ["", "## Blocker family scorecard (every blocked setup replayed, ₹18k each)", "",
              "| Family | Blocked setups | Avg | Win | ₹ total | 1st half | 2nd half |", "|---|---|---|---|---|---|---|"]
    for f_, L in sorted(fb.items(), key=lambda kv: -sum(e["ret"] for e in kv[1])):
        h1 = [e["ret"] for e in L if e["day"] < args.split]
        h2 = [e["ret"] for e in L if e["day"] >= args.split]
        hh = lambda v: f"{100 * st.mean(v):+.1f}% ({len(v)})" if v else "-"  # noqa: E731
        lines.append(f"| {f_} | {len(L)} | {100 * st.mean(e['ret'] for e in L):+.1f}% | "
                     f"{100 * sum(e['ret'] > 0 for e in L) / len(L):.0f}% | ₹{CAPITAL * sum(e['ret'] for e in L):+,.0f} | {hh(h1)} | {hh(h2)} |")
    by = collections.defaultdict(list)
    for e in episodes:
        by[e["reason"]].append(e)
    score = []
    for reason, L in by.items():
        h1 = [e["ret"] for e in L if e["day"] < args.split]
        h2 = [e["ret"] for e in L if e["day"] >= args.split]
        score.append(dict(reason=reason, n=len(L), avgPct=100 * st.mean(e["ret"] for e in L),
                          winPct=100 * sum(e["ret"] > 0 for e in L) / len(L),
                          inr=CAPITAL * sum(e["ret"] for e in L),
                          h1Pct=100 * st.mean(h1) if h1 else None, h2Pct=100 * st.mean(h2) if h2 else None,
                          n1=len(h1), n2=len(h2), moments=mb[reason]))
    score.sort(key=lambda s: -s["inr"])
    lines += ["", "## Blocker scorecard (blocked setups replayed, ₹18k each)", "",
              "Positive = the block mostly stopped winners. Negative = it mostly stopped losers.", "",
              "| Blocker | Blocked setups | Avg | Win | ₹ total | 1st half | 2nd half | Moments it stopped |",
              "|---|---|---|---|---|---|---|---|"]
    for s in score:
        if s["n"] < 5:
            continue
        h = lambda v, n: f"{v:+.1f}% ({n})" if v is not None else "-"  # noqa: E731
        lines.append(f"| {s['reason']} | {s['n']} | {s['avgPct']:+.1f}% | {s['winPct']:.0f}% | ₹{s['inr']:+,.0f} "
                     f"| {h(s['h1Pct'], s['n1'])} | {h(s['h2Pct'], s['n2'])} | {s['moments']} |")
    costly = [s for s in score if s["n"] >= 8 and s["avgPct"] > 1.0
              and (s["h1Pct"] or 0) > 0 and (s["h2Pct"] or 0) > 0 and s["n1"] >= 3 and s["n2"] >= 3]
    lines += ["", "## Candidates (blocked winners in BOTH halves, ≥8 setups)", ""]
    lines += [f"- **{s['reason']}**: {s['n']} setups, avg {s['avgPct']:+.1f}%, win {s['winPct']:.0f}%, "
              f"₹{s['inr']:+,.0f}; stopped {s['moments']} moments" for s in costly] or ["- none met the bar"]
    md = "\n".join(lines) + "\n"
    print(md)
    if args.out_md:
        Path(args.out_md).write_text(md)
    if args.out_json:
        Path(args.out_json).write_text(json.dumps({"moments": moments, "scorecard": score}, default=str, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
