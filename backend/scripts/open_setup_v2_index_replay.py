#!/usr/bin/env python3
"""Open Setup V2 — opening classifier on 5 years of 1-minute index candles (direction only).

Usage (from backend/):
  .venv/bin/python scripts/open_setup_v2_index_replay.py --hist DIR [--oos-from 2025-01-01]
        [--out-json F] [--out-md F]

Option premiums are only recorded since Nov 2026, so option P&L lives in
open_setup_v2_replay.py. This script answers the part the index can: does each opening
rule pick the right side, early, across ~1,200 sessions per index? It feeds the SAME
``classify`` function the shadow engine uses with each 1-minute close (current session only;
the 09:15 candle's open is the session open; no prior-day candle is ever fed).

Per session, index, strategy: first signal in 09:20–10:00 (adaptive/orb/reversal may flip
once on fresh opposite evidence). Outcome = index move in the signal's direction over the
next 30 minutes; hit ≥ +0.10 %, wrong side ≤ −0.15 %. Opening "move" truth = the largest
09:15–10:30 swing (pivot → extreme) of ≥ 0.40 %; early = signalled within the first 35 % of it.
Parameters are fixed defaults (no fitting); 2022–2024 = in-sample, 2025+ = out-of-sample.
"""

from __future__ import annotations

import argparse
import collections
import glob
import json
import statistics as st
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.engines.open_setup_v2 import CALL, PUT, WAIT, IndexTape, OpenV2Params, classify  # noqa: E402

FAMILIES = {"drive925": "drive", "orb": "orb", "reversal": "reversal", "adaptive": None}
EXPIRY_WD = {"NIFTY": 1, "SENSEX": 3}


def load(hist: str, sym: str):
    rows = {}
    for p in glob.glob(f"{hist}/{sym}_*.json"):
        for c in json.load(open(p)).get("data", {}).get("candles", []):
            rows[c[0]] = c
    days = collections.defaultdict(list)
    for ts in sorted(rows):
        days[ts[:10]].append(rows[ts])
    return days


def signals(day_rows, strategy, p):
    """Run the classifier minute by minute; return list of (hm, side, label, spot)."""
    first = day_rows[0]
    if first[0][11:16] != "09:15":
        return [], None
    o = float(first[1])
    t0 = datetime.fromisoformat(first[0]).timestamp()
    tape = IndexTape(t0, o)
    out, last_side, decided = [], None, False
    for c in day_rows:
        hm = c[0][11:16]
        if hm > "10:00":
            break
        ts = datetime.fromisoformat(c[0]).timestamp() + 59
        tape.add(ts, float(c[4]), hm, p.orb_end_hm)
        if hm < p.entry_start_hm or hm >= p.entry_end_hm:
            continue
        if strategy == "drive925":
            if decided or hm < p.drive_hm:
                continue
            decided = True
            mv = tape.pct(tape.last)
            side = CALL if mv >= p.drive_min_pct else (PUT if mv <= -p.drive_min_pct else WAIT)
            if side != WAIT:
                out.append((hm, side, "DRIVE", tape.last))
            continue
        cls = classify(tape, ts, hm, p, only=FAMILIES[strategy])
        if cls.direction == WAIT or cls.direction == last_side or len(out) >= 2:
            continue
        out.append((hm, cls.direction, cls.label, tape.last))
        last_side = cls.direction
    return out, o


def opening_swing(day_rows):
    pts = [(c[0][11:16], float(c[2]), float(c[3]), float(c[4])) for c in day_rows if "09:15" <= c[0][11:16] <= "10:30"]
    if len(pts) < 10:
        return None
    best = None
    lo_i = hi_i = 0
    for i, (hm, h, l, cl) in enumerate(pts):
        if l < pts[lo_i][2]:
            lo_i = i
        if h > pts[hi_i][1]:
            hi_i = i
        up = (h / pts[lo_i][2] - 1) * 100
        dn = (1 - l / pts[hi_i][1]) * 100
        if best is None or up > best[0]:
            best = (up, CALL, pts[lo_i][0], hm, pts[lo_i][2], h)
        if dn > best[0]:
            best = (dn, PUT, pts[hi_i][0], hm, pts[hi_i][1], l)
    return best  # (size%, side, pivotHm, extremeHm, pivotPx, extremePx)


def close_at(day_rows, hm_target):
    v = None
    for c in day_rows:
        if c[0][11:16] <= hm_target:
            v = float(c[4])
        else:
            break
    return v


def add_minutes(hm, m):
    h, mm = map(int, hm.split(":"))
    t = h * 60 + mm + m
    return f"{t // 60:02d}:{t % 60:02d}"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--hist", required=True)
    ap.add_argument("--oos-from", default="2025-01-01")
    ap.add_argument("--out-json")
    ap.add_argument("--out-md")
    a = ap.parse_args()
    p = OpenV2Params()
    agg = collections.defaultdict(lambda: collections.defaultdict(list))
    swings_tot = collections.Counter()
    whipsaw = collections.defaultdict(list)
    for sym in ("NIFTY", "SENSEX"):
        days = load(a.hist, sym)
        ds = sorted(days)
        prev_close = None
        for d in ds:
            rows = days[d]
            gap = "unknown"
            if prev_close and rows and rows[0][0][11:16] == "09:15":
                g = (float(rows[0][1]) / prev_close - 1) * 100
                gap = "gap_up" if g >= 0.2 else ("gap_down" if g <= -0.2 else "flat_open")
            last = [c for c in rows if c[0][11:16] == "15:29"]
            nxt_prev = float(last[0][4]) if last else prev_close
            period = "OOS" if d >= a.oos_from else "IS"
            expiry = "expiry" if datetime.strptime(d, "%Y-%m-%d").weekday() == EXPIRY_WD[sym] else "non_expiry"
            sw = opening_swing(rows)
            has_move = sw is not None and sw[0] >= 0.40
            if has_move:
                swings_tot[(period, sym)] += 1
            for strat in FAMILIES:
                sig, o = signals(rows, strat, p)
                det = early = False
                for hm, side, label, spot in sig:
                    s30 = close_at(rows, add_minutes(hm, 30))
                    if not s30:
                        continue
                    mv = (s30 / spot - 1) * 100 * (1 if side == CALL else -1)
                    seg = [c for c in rows if hm < c[0][11:16] <= add_minutes(hm, 30)]
                    mfe = max(((float(c[2]) / spot - 1) * 100 if side == CALL else (1 - float(c[3]) / spot) * 100) for c in seg) if seg else 0
                    mae = min(((float(c[3]) / spot - 1) * 100 if side == CALL else (1 - float(c[2]) / spot) * 100) for c in seg) if seg else 0
                    rec = {"day": d, "sym": sym, "hm": hm, "side": side, "label": label, "move30": mv, "mfe": mfe, "mae": mae,
                           "period": period, "year": d[:4], "gap": gap, "expiry": expiry}
                    for k in ("all", period, d[:4], gap, expiry, sym, f"window:{'09:20-09:25' if hm < '09:25' else ('09:25-09:35' if hm < '09:35' else ('09:35-09:45' if hm < '09:45' else '09:45-10:00'))}"):
                        agg[strat][k].append(rec)
                    if has_move and side == sw[1] and sw[2] <= hm <= sw[3]:
                        det = True
                        frac = abs(spot - sw[4]) / abs(sw[5] - sw[4]) if sw[5] != sw[4] else 1
                        early = early or frac <= 0.35
                if has_move:
                    agg[strat][f"_moves:{period}"].append({"det": det, "early": early})
                if strat == "adaptive":
                    pass
            # whipsaw label check (adaptive): how often WHIPSAW, and what followed
            tape = None
            for c in rows:
                hm = c[0][11:16]
                if hm > "10:00":
                    break
                ts = datetime.fromisoformat(c[0]).timestamp() + 59
                if tape is None:
                    if hm != "09:15":
                        break
                    tape = IndexTape(ts - 59, float(c[1]))
                tape.add(ts, float(c[4]), hm, p.orb_end_hm)
                if hm >= "09:20" and classify(tape, ts, hm, p).label == "WHIPSAW":
                    s30 = close_at(rows, add_minutes(hm, 30))
                    if s30:
                        whipsaw[period].append(abs(s30 / tape.last - 1) * 100)
                    break
            prev_close = nxt_prev

    def stats(recs):
        if not recs:
            return None
        mv = [r["move30"] for r in recs]
        return {"n": len(recs), "hitPct": round(100 * sum(1 for x in mv if x >= 0.10) / len(mv), 1),
                "wrongSidePct": round(100 * sum(1 for x in mv if x <= -0.15) / len(mv), 1),
                "avgMove30Pct": round(st.mean(mv), 3), "avgMfePct": round(st.mean(r["mfe"] for r in recs), 3),
                "avgMaePct": round(st.mean(r["mae"] for r in recs), 3)}

    out = {"params": p.__dict__, "strategies": {}, "whipsaw": {k: {"n": len(v), "avgAbsMove30Pct": round(st.mean(v), 3) if v else None} for k, v in whipsaw.items()}}
    for strat, groups in agg.items():
        res = {k: stats(v) for k, v in groups.items() if not k.startswith("_moves")}
        for per in ("IS", "OOS"):
            mv = groups.get(f"_moves:{per}", [])
            if mv:
                res[f"recall_{per}"] = {"moves": len(mv), "detectRecallPct": round(100 * sum(m["det"] for m in mv) / len(mv), 1),
                                        "earlyRecallPct": round(100 * sum(m["early"] for m in mv) / len(mv), 1)}
        out["strategies"][strat] = res
    md = ["# Open Setup V2 — opening classifier on 5-year index data\n",
          "Index direction only (no option prices). Hit = index ≥ +0.10 % in the signal direction 30 min later; wrong side = ≤ −0.15 %.\n",
          "| Strategy | Period | Signals | Hit % | Wrong side % | Avg 30-min move % | Avg MFE % | Avg MAE % | Opening moves | Detect recall % | Early recall % |",
          "|---|---|---|---|---|---|---|---|---|---|---|"]
    for strat in FAMILIES:
        r = out["strategies"].get(strat, {})
        for per in ("IS", "OOS"):
            s = r.get(per) or {}
            rc = r.get(f"recall_{per}") or {}
            md.append(f"| {strat} | {per} | {s.get('n', 0)} | {s.get('hitPct')} | {s.get('wrongSidePct')} | {s.get('avgMove30Pct')} | {s.get('avgMfePct')} | {s.get('avgMaePct')} | {rc.get('moves')} | {rc.get('detectRecallPct')} | {rc.get('earlyRecallPct')} |")
    keys = ["gap_up", "gap_down", "flat_open", "expiry", "non_expiry", "NIFTY", "SENSEX", "window:09:20-09:25", "window:09:25-09:35", "window:09:35-09:45", "window:09:45-10:00"]
    md += ["\n## Avg 30-min move % (n) by class\n", "| Strategy | " + " | ".join(keys) + " |", "|---" * (len(keys) + 1) + "|"]
    for strat in FAMILIES:
        r = out["strategies"].get(strat, {})
        md.append(f"| {strat} | " + " | ".join(f"{r[k]['avgMove30Pct']:+.3f} ({r[k]['n']})" if r.get(k) else "—" for k in keys) + " |")
    years = sorted(k for k in out["strategies"].get("adaptive", {}) if k.isdigit())
    md += ["\n## Avg 30-min move % by year\n", "| Strategy | " + " | ".join(years) + " |", "|---" * (len(years) + 1) + "|"]
    for strat in FAMILIES:
        r = out["strategies"].get(strat, {})
        md.append(f"| {strat} | " + " | ".join(f"{r[y]['avgMove30Pct']:+.3f} ({r[y]['n']})" if r.get(y) else "—" for y in years) + " |")
    md.append(f"\nWhipsaw (adaptive WAIT): {json.dumps(out['whipsaw'])} — average |index move| in the 30 min after the WHIPSAW label.")
    text = "\n".join(md)
    print(text)
    if a.out_md:
        Path(a.out_md).write_text(text)
    if a.out_json:
        Path(a.out_json).write_text(json.dumps(out, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
