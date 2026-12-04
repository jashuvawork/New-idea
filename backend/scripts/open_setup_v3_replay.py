#!/usr/bin/env python3
"""Open Setup V3 research replay — lanes alone and combined, ablations, exit variants,
diagnostics, leave-one-day-out, chronological IS / validation / test and walk-forward.

Usage (from backend/):
  .venv/bin/python scripts/open_setup_v3_replay.py --zips DIR [--hist DIR] --out-json F --out-md F

Read-only. Everything is causal: models only see tape batches up to "now"; truth moves and
forward horizons are computed separately, after the fact, for scoring only.

Common execution model for EVERY model (B included, as a second costing of the same B trades):
entry at the batch after the signal; exit decided on one batch fills on the next batch;
fills = LTP ± half-spread (0.25 %, min ₹0.05, ×2 in 09:15–09:20) ∓ 0.5 % slippage;
₹20/order + STT/exchange/GST/stamp/SEBI; ₹18k capital, total open exposure ≤ ₹16.2k across
indices, stop × lot ≤ ₹1,440, daily loss stop ₹6,300.
"""

from __future__ import annotations

import argparse
import collections
import json
import statistics as st
import sys
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
for p in (ROOT, ROOT / "scripts"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

import open_setup_v2_replay as r2  # noqa: E402

from app.engines.open_setup_v2 import (  # noqa: E402
    LOT_SIZE,
    OpenSetupV2,
    OpenV2Params,
    exit_fill,
    half_spread,
    round_trip_charges,
    size_position,
)
from app.engines.open_setup_v3 import OpenSetupV3, OpenV3Params  # noqa: E402
from app.engines.opening_drive_shadow import OpeningDriveShadow  # noqa: E402

HORIZONS = (5, 15, 30, 60)
V3 = OpenV3Params()
ALL5 = ("reversal", "pullback", "failed_breakout", "fresh_base", "first_lift")


def model_specs() -> dict[str, Any]:
    m: dict[str, Any] = {
        "V2_B2_drive": OpenV2Params(strategy="drive925"),
        "V2_F_adaptive": OpenV2Params(strategy="adaptive"),
    }
    for lane in ("early", "drive", "reversal", "first_lift", "failed_breakout", "pullback", "fresh_base"):
        m[f"L_{lane}"] = replace(V3, lanes=(lane,))
    m["V3_all"] = replace(V3, lanes=ALL5)
    m["V3_all+early"] = replace(V3, lanes=ALL5 + ("early",))
    m["V3_all+drive"] = replace(V3, lanes=ALL5 + ("drive",))
    m["V3_rev+pull"] = replace(V3, lanes=("reversal", "pullback"))
    for lane in ALL5:
        m[f"abl_no_{lane}"] = replace(V3, lanes=tuple(x for x in ALL5 if x != lane))
    m["abl_no_whipsaw_wait"] = replace(V3, lanes=ALL5, wait_on_whipsaw=False)
    m["abl_no_conflict_wait"] = replace(V3, lanes=ALL5, wait_on_conflict=False)
    m["abl_no_shared_capital"] = replace(V3, lanes=ALL5, shared_capital=False)
    m["abl_no_exit_latency"] = replace(V3, lanes=ALL5, exit_latency_batches=0)
    m["abl_no_expansion_filter"] = replace(V3, lanes=ALL5, expansion_filter=False)
    m["abl_rev_no_hold_confirm"] = replace(V3, lanes=("reversal",), rev_hold_seconds=0.0, rev_option_confirm_pct=0.0)
    m["exit_arm10"] = replace(V3, lanes=ALL5, trail_arm_pct=10.0)
    m["exit_arm20"] = replace(V3, lanes=ALL5, trail_arm_pct=20.0)
    m["exit_breakeven10"] = replace(V3, lanes=ALL5, breakeven_after_pct=10.0)
    m["exit_hold20m"] = replace(V3, lanes=ALL5, max_hold_seconds=1200.0)
    m["exit_hold30m"] = replace(V3, lanes=ALL5, max_hold_seconds=1800.0)
    m["exit_keep80"] = replace(V3, lanes=ALL5, trail_keep_high=0.8, trail_keep_low=0.6)
    return m


# ------------------------------------------------------------------ tape lookups
class DayTape:
    def __init__(self, batches):
        self.key: dict[str, list] = collections.defaultdict(list)
        self.spot: dict[str, list] = collections.defaultdict(list)
        for dt, cs in batches:
            seen = set()
            for c in cs:
                sym = str(c.get("symbol") or "").upper()
                sp = float(c.get("spot") or 0)
                if sym and sp > 0 and sym not in seen:
                    self.spot[sym].append((dt, sp))
                    seen.add(sym)
                pr = float(c.get("premium") or 0)
                if pr > 0 and "11:59" >= dt.strftime("%H:%M"):
                    self.key[str(c.get("key"))].append((dt, pr))

    @staticmethod
    def at(path, dt):
        v = None
        for t, x in path:
            if t <= dt:
                v = x
            else:
                break
        return v

    @staticmethod
    def next_after(path, dt):
        for t, x in path:
            if t > dt:
                return t, x
        return None


def _ts(x):
    return x if isinstance(x, datetime) else datetime.fromisoformat(str(x))


def enrich(tr: dict, tape: DayTape) -> dict:
    """Forward horizons (index + executable option return), post-exit path, stop diagnosis."""
    sym, side, key = tr["symbol"], tr["side"], tr["key"]
    sgn = 1 if side == "CALL" else -1
    t0, t1 = _ts(tr["entryAt"]), _ts(tr["exitAt"])
    sp, kp = tape.spot.get(sym, []), tape.key.get(key, [])
    s0 = tape.at(sp, t0)
    p = OpenV2Params()
    for h in HORIZONS:
        sh = tape.at(sp, t0 + timedelta(minutes=h))
        tr[f"idx{h}"] = round(sgn * (sh / s0 - 1) * 100, 3) if s0 and sh else None
        kh = tape.at(kp, t0 + timedelta(minutes=h))
        tr[f"opt{h}"] = round((exit_fill(kh, "10:00", p) / tr["entryFill"] - 1) * 100, 2) if kh else None
    held = [x for t, x in kp if t0 <= t <= t1]
    if tr.get("maePct") is None and held:
        base = tr["entryFill"]
        tr["maePct"] = round((min(held) / base - 1) * 100, 2)
    post = [x for t, x in kp if t1 < t <= t1 + timedelta(minutes=30)]
    entry_ltp = tr["entryFill"]
    tr["post30Max"] = max(post) if post else None
    tr["post30Min"] = min(post) if post else None
    if tr["reason"] == "planned_stop":
        idx30 = tr.get("idx30")
        if post and max(post) >= entry_ltp * 1.10 and (idx30 is None or idx30 > -0.10):
            tr["stopDiagnosis"] = "stop_too_tight"  # recovered ≥ 10 % above entry, direction held
        elif idx30 is not None and idx30 <= -0.10 and (not post or max(post) < entry_ltp):
            tr["stopDiagnosis"] = "wrong_entry"  # index went the other way, option never recovered
        elif post and min(post) <= tr["exitFill"] * 0.90:
            tr["stopDiagnosis"] = "valid_protective"  # kept falling ≥ 10 % below the stop fill
        else:
            tr["stopDiagnosis"] = "chop_neutral"
    return tr


def b_trades(events, tape: DayTape, common: bool) -> list[dict]:
    """Existing opening-drive shadow (B, unchanged). common=True re-costs the same trades with
    the V3 execution model (exit fills on the next batch)."""
    p = OpenV2Params()
    sigs = {e["key"]: e for e in events if e.get("event") == "SHADOW_SIGNAL"}
    out = []
    for e in events:
        if e.get("event") != "SHADOW_EXIT":
            continue
        sym = e["symbol"]
        entry_ltp = e["entryPremium"] / 1.005
        fin = entry_ltp + half_spread(entry_ltp, str(e["entryAt"])[11:16], p) + 0.005 * entry_ltp
        lots, stop, why = size_position(sym, fin, p)
        if lots <= 0:
            continue
        ex_t = _ts(e["exitAt"])
        ex_ltp = e["exitPremium"] / 0.995
        if common:
            nx = tape.next_after(tape.key.get(e["key"], []), ex_t)
            if nx:
                ex_t, ex_ltp = nx
        fout = exit_fill(ex_ltp, ex_t.strftime("%H:%M"), p)
        qty = lots * LOT_SIZE[sym]
        net = (fout - fin) * qty - round_trip_charges(sym, fin, fout, qty, p)
        out.append({"event": "EXIT", "symbol": sym, "side": e["side"], "key": e["key"], "lane": "B", "label": "DRIVE_0925",
                    "entryAt": e["entryAt"], "exitAt": ex_t.isoformat(), "reason": {"trail": "profit_protect"}.get(e["reason"], e["reason"]),
                    "entryFill": round(fin, 2), "exitFill": round(fout, 2), "qty": qty, "netInr": round(net, 2),
                    "mfePct": round((e["peakPremium"] / e["entryPremium"] - 1) * 100, 2), "maePct": None,
                    "signalAt": sigs.get(e["key"], {}).get("at", e["entryAt"])})
    return out


def executable_potential(m, tape: DayTape) -> float:
    """₹ available on a truth move: buy at the first batch at/after max(+15 % mark, 09:20),
    sell at the move's peak, both with executable fills, sized by capital/risk."""
    p = OpenV2Params()
    path = tape.key.get(m["key"], [])
    start = max(m["earlyAt"], m["earlyAt"].replace(hour=9, minute=20, second=0, microsecond=0))
    buy = next(((t, x) for t, x in path if t >= start), None)
    if not buy or buy[0] >= m["peakAt"]:
        return 0.0
    fin = buy[1] + half_spread(buy[1], buy[0].strftime("%H:%M"), p) + 0.005 * buy[1]
    lots, _, _ = size_position(m["symbol"], fin, p)
    if lots <= 0:
        return 0.0
    qty = lots * LOT_SIZE[m["symbol"]]
    fout = exit_fill(m["peak"], m["peakAt"].strftime("%H:%M"), p)
    return max(0.0, (fout - fin) * qty - round_trip_charges(m["symbol"], fin, fout, qty, p))


def day_type_v3(spots) -> str:
    if len(spots) < 10:
        return "unknown"
    o, c = spots[0][1], spots[-1][1]
    first = [s for t, s in spots if t.strftime("%H:%M") <= "09:45"]
    m45 = (first[-1] / o - 1) * 100 if first else 0.0
    after = (c / first[-1] - 1) * 100 if first else 0.0
    hi, lo = max(s for _, s in spots), min(s for _, s in spots)
    net = (c / o - 1) * 100
    pos = (c - lo) / (hi - lo) if hi > lo else 0.5
    # reversal checked first: opening move ≥ 0.2 % then the rest of the day ≥ 0.3 % the other way
    if abs(m45) >= 0.2 and abs(after) >= 0.3 and (m45 > 0) != (after > 0):
        return "reversal"
    if abs(net) >= 0.5 and ((net > 0 and pos >= 0.7) or (net < 0 and pos <= 0.3)):
        return "trending"
    return "choppy"


# ------------------------------------------------------------------ metrics
def metrics(trades, days, moves_by_day, potential_by_day):
    days = list(days)
    tr = [t for t in trades if t["day"] in days]
    nets = [t["netInr"] for t in sorted(tr, key=lambda r: str(r["exitAt"]))]
    n = len(nets)
    eq = pk = dd = 0.0
    for x in nets:
        eq += x
        pk = max(pk, eq)
        dd = min(dd, eq - pk)
    wins = [x for x in nets if x > 0]
    loss = [x for x in nets if x <= 0]
    mean = st.mean(nets) if nets else 0.0
    sd = st.pstdev(nets) if n > 1 else 0.0
    by_day = collections.defaultdict(float)
    for t in tr:
        by_day[t["day"]] += t["netInr"]
    total = sum(nets)
    lodo = [total - by_day.get(d, 0.0) for d in days]
    moves = [m for d in days for m in moves_by_day.get(d, [])]
    enter = [m for m in moves if m["earlyAt"].strftime("%H:%M") >= "09:20"]
    sigs = [t for t in tr]
    early = sum(1 for m in enter if any(s["symbol"] == m["symbol"] and s["side"] == m["side"]
                                         and m["baseAt"] <= _ts(s.get("signalAt") or s["entryAt"]) <= m["earlyAt"] for s in sigs))
    matched_net = sum(t["netInr"] for t in tr if t.get("matchedMove"))
    pot = sum(potential_by_day.get(d, 0.0) for d in days)
    stops = [t for t in tr if t["reason"] == "planned_stop"]
    diag = collections.Counter(t.get("stopDiagnosis") for t in stops)

    def acc(h):
        xs = [t[f"idx{h}"] for t in tr if t.get(f"idx{h}") is not None]
        return round(100 * sum(1 for x in xs if x > 0) / len(xs), 1) if xs else None

    return {
        "trades": n, "wins": len(wins), "winRatePct": round(100 * len(wins) / n, 1) if n else None,
        "netInr": round(total, 0), "expectancyInr": round(mean, 0) if n else None,
        "riskAdjExpectancy": round(mean / sd * (n ** 0.5), 2) if sd > 0 else None,
        "profitFactor": round(sum(wins) / -sum(loss), 2) if loss and sum(loss) < 0 else None,
        "maxDrawdownInr": round(dd, 0), "calmar": round(total / -dd, 2) if dd < 0 else None,
        "lodoMinNet": round(min(lodo), 0) if lodo else None, "lodoPositivePct": round(100 * sum(1 for x in lodo if x > 0) / len(lodo), 0) if lodo else None,
        "bestDayShare": round(max(by_day.values()) / total, 2) if total > 0 and by_day else None,
        "enterableMoves": len(enter), "earlyRecallPct": round(100 * early / len(enter), 1) if enter else None,
        "capturePct": round(100 * matched_net / pot, 1) if pot > 0 else None,
        "dirAcc5": acc(5), "dirAcc15": acc(15), "dirAcc30": acc(30), "dirAcc60": acc(60),
        "plannedStops": len(stops), "plannedStopInr": round(sum(t["netInr"] for t in stops), 0),
        "stopDiagnosis": dict(diag),
    }


def rank(table: dict[str, dict], min_trades: int = 5) -> list[tuple[str, float]]:
    keys = [k for k, v in table.items() if v["trades"] >= min_trades]
    crits = [("riskAdjExpectancy", True), ("maxDrawdownInr", True), ("lodoMinNet", True), ("earlyRecallPct", True), ("capturePct", True)]
    score = {k: 0.0 for k in keys}
    for c, hi_better in crits:
        vals = sorted(keys, key=lambda k: (table[k].get(c) if table[k].get(c) is not None else -1e18), reverse=hi_better)
        for i, k in enumerate(vals):
            score[k] += i + 1
    return sorted(((k, round(s / len(crits), 2)) for k, s in score.items()), key=lambda x: x[1])


# ------------------------------------------------------------------ main
def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--zips", required=True)
    ap.add_argument("--hist", default=None)
    ap.add_argument("--out-json", required=True)
    ap.add_argument("--out-md", required=True)
    a = ap.parse_args()
    zips = sorted(Path(a.zips).glob("radar-*.zip"))
    days = [z.name[6:16] for z in zips]
    hist = r2.load_hist(a.hist)
    specs = model_specs()
    trades: dict[str, list] = collections.defaultdict(list)
    decisions = collections.Counter()
    moves_by_day: dict[str, list] = {}
    pot_by_day: dict[str, float] = {}
    classes: dict[tuple, list] = {}
    expansion = collections.Counter()
    for z in zips:
        day = z.name[6:16]
        batches = r2.load_batches(z)
        if not batches:
            print(f"{day}: no premium tape, skipped", flush=True)
            continue
        tape = DayTape(batches)
        moves, _ = r2.truth_moments(batches)
        moves_by_day[day] = moves
        pot_by_day[day] = sum(executable_potential(m, tape) for m in moves)
        for m in moves:
            expansion["total"] += 1
            expansion[f"total:{m['symbol']}"] += 1
            if m["earlyAt"].strftime("%H:%M") < "09:20":
                expansion["pre0920"] += 1
                expansion[f"pre0920:{m['symbol']}"] += 1
            if m["earlyAt"].strftime("%H:%M") < "09:25":
                expansion["pre0925"] += 1
                expansion[f"pre0925:{m['symbol']}"] += 1
        wd = datetime.strptime(day, "%Y-%m-%d").weekday()
        for sym in ("NIFTY", "SENSEX"):
            ss = [(t, s) for t, s in tape.spot.get(sym, []) if t.strftime("%H:%M") <= "15:15"]
            classes[(day, sym)] = ["expiry" if wd == (1 if sym == "NIFTY" else 3) else "non_expiry",
                                   r2.gap_bucket(hist, sym, day, ss[0][1] if ss else 0), day_type_v3(ss)]
        lanes = {name: (OpenSetupV2(prm) if not isinstance(prm, OpenV3Params) else OpenSetupV3(prm)) for name, prm in specs.items()}
        b = OpeningDriveShadow()
        b_ev = []
        evs = collections.defaultdict(list)
        for dt, cs in batches:
            if dt.strftime("%H:%M") > "11:30":
                break
            for name, eng in lanes.items():
                evs[name] += eng.observe(dt, cs)
            b_ev += b.observe(dt, cs)
        per = {name: [e for e in ev if e.get("event") == "EXIT"] for name, ev in evs.items()}
        for name, ev in evs.items():
            for e in ev:
                if e.get("event") == "DECISION":
                    decisions[(name, e["reason"])] += 1
            sig_at = {}
            for e in ev:
                if e.get("event") == "ENTRY":
                    sig_at[(e["symbol"], e["entryAt"])] = e.get("signalAt") or e["entryAt"]
            for x in per[name]:
                x["signalAt"] = sig_at.get((x["symbol"], x["entryAt"]), x["entryAt"])
                x.setdefault("lane", x.get("label"))
        per["B_recorded"] = b_trades(b_ev, tape, common=False)
        per["B_common_exec"] = b_trades(b_ev, tape, common=True)
        for name, xs in per.items():
            for x in xs:
                x["day"] = day
                x["matchedMove"] = any(m["symbol"] == x["symbol"] and m["side"] == x["side"] and m["baseAt"] <= _ts(x["entryAt"]) <= m["peakAt"] for m in moves)
                x["classes"] = classes[(day, x["symbol"])]
                trades[name].append(enrich(x, tape))
        print(f"{day}: moves {len(moves)} | " + " ".join(f"{n}:{len(per[n])}/{sum(t['netInr'] for t in per[n]):+.0f}"
                                                         for n in ("B_recorded", "V2_F_adaptive", "V3_all", "L_reversal", "L_early")), flush=True)

    days = [d for d in days if d in moves_by_day]
    n_is, n_val = 11, 6
    split = {"inSample": days[:n_is], "validation": days[n_is:n_is + n_val], "test": days[n_is + n_val:]}
    names = ["B_recorded", "B_common_exec", *specs]
    out: dict[str, Any] = {"sessions": days, "splits": split, "expansion": dict(expansion),
                           "decisions": {f"{k[0]}|{k[1]}": v for k, v in decisions.items()}, "models": {}}
    for name in names:
        out["models"][name] = {s: metrics(trades[name], ds, moves_by_day, pot_by_day) for s, ds in {"all": days, **split}.items()}
    # selection protocol: rank on IS → top 3 → best on validation → report test once
    is_tab = {n: out["models"][n]["inSample"] for n in names if n not in ("B_recorded",)}
    is_rank = rank(is_tab)
    top3 = [k for k, _ in is_rank[:3]]
    val_pick = max(top3, key=lambda k: (out["models"][k]["validation"]["riskAdjExpectancy"] or -1e9)) if top3 else None
    out["selection"] = {"inSampleRank": is_rank, "top3": top3, "validationPick": val_pick}
    # walk-forward: train on all days before the fold, pick by composite rank, test next 3 days
    wf = []
    k = 8
    while k < len(days):
        train, test = days[:k], days[k:k + 3]
        tab = {n: metrics(trades[n], train, moves_by_day, pot_by_day) for n in names if n != "B_recorded"}
        rk = rank(tab)
        pick = rk[0][0] if rk else None
        res = metrics(trades[pick], test, moves_by_day, pot_by_day) if pick else None
        bres = metrics(trades["B_recorded"], test, moves_by_day, pot_by_day)
        wf.append({"train": f"{train[0]}..{train[-1]}", "test": test, "pick": pick, "pickNet": res["netInr"] if res else None,
                   "pickTrades": res["trades"] if res else 0, "bNet": bres["netInr"]})
        k += 3
    out["walkForward"] = wf
    # symmetry + labels + classes
    sym = {}
    for name in names:
        g = collections.defaultdict(list)
        for t in trades[name]:
            g[f"{t['symbol']}:{t['side']}"].append(t)
            g[f"label:{t.get('label')}"].append(t)
            for c in t["classes"]:
                g[f"class:{c}"].append(t)
        sym[name] = {k2: {"n": len(v), "net": round(sum(x["netInr"] for x in v), 0),
                          "wrong15": sum(1 for x in v if (x.get("idx15") or 0) <= -0.10),
                          "wrong30": sum(1 for x in v if (x.get("idx30") or 0) <= -0.10),
                          "dirAcc30": round(100 * sum(1 for x in v if (x.get("idx30") or 0) > 0) / len(v), 0)} for k2, v in g.items()}
    out["breakdowns"] = sym
    out["trades"] = {n: trades[n] for n in names}
    Path(a.out_json).write_text(json.dumps(out, default=str, indent=1))
    write_md(out, a.out_md, names)
    print(Path(a.out_md).read_text())
    return 0


def f(v):
    if v is None:
        return "—"
    if isinstance(v, float) and abs(v) < 100:
        return f"{v:g}"
    return f"{v:,.0f}" if isinstance(v, (int, float)) else str(v)


def write_md(out, path, names):
    M = out["models"]
    L = [f"# Open Setup V3 — research replay ({out['sessions'][0]} → {out['sessions'][-1]}, {len(out['sessions'])} sessions)\n",
         "**Statistically weak:** 23 sessions of option tape exist (Nov 02 → Dec 04). Splits are chronological: "
         f"in-sample {len(out['splits']['inSample'])} · validation {len(out['splits']['validation'])} · untouched test {len(out['splits']['test'])} sessions. "
         "Forward shadow: 0 sessions yet (V2 shadow records from merge).\n"]
    e = out["expansion"]
    L.append(f"Truth opening moves: {e.get('total')} — already +15 % before 09:20: {e.get('pre0920')} "
             f"(NIFTY {e.get('pre0920:NIFTY', 0)}/{e.get('total:NIFTY', 0)}, SENSEX {e.get('pre0920:SENSEX', 0)}/{e.get('total:SENSEX', 0)}); before 09:25: {e.get('pre0925')}.\n")
    cols = ["trades", "winRatePct", "netInr", "expectancyInr", "riskAdjExpectancy", "profitFactor", "maxDrawdownInr", "lodoMinNet",
            "lodoPositivePct", "bestDayShare", "earlyRecallPct", "capturePct", "dirAcc5", "dirAcc15", "dirAcc30", "dirAcc60", "plannedStops", "plannedStopInr"]
    L.append("## All sessions — every model\n")
    L.append("| Model | " + " | ".join(cols) + " |")
    L.append("|---" * (len(cols) + 1) + "|")
    for n in names:
        L.append(f"| {n} | " + " | ".join(f(M[n]['all'].get(c)) for c in cols) + " |")
    L.append("\n## Chronological splits (net ₹ / trades / PF / risk-adj)\n")
    L.append("| Model | In-sample | Validation | Untouched test |")
    L.append("|---|---|---|---|")
    for n in names:
        cells = []
        for s in ("inSample", "validation", "test"):
            m = M[n][s]
            cells.append(f"{f(m['netInr'])} / {m['trades']}t / PF {f(m['profitFactor'])} / RA {f(m['riskAdjExpectancy'])}")
        L.append(f"| {n} | " + " | ".join(cells) + " |")
    sel = out["selection"]
    L.append(f"\n**Selection protocol:** rank on in-sample (composite of risk-adjusted expectancy, drawdown, leave-one-day-out minimum, early recall, capture) → top 3 {sel['top3']} → best on validation: **{sel['validationPick']}** → untouched test reported once in the table above.")
    L.append("\nIn-sample composite rank (lower = better, ≥5 trades): " + ", ".join(f"{k} {s}" for k, s in sel["inSampleRank"][:10]))
    L.append("\n## Walk-forward (expanding train, pick by composite rank, test next 3 sessions)\n")
    L.append("| Train | Test sessions | Picked | Picked net ₹ (trades) | B net ₹ |")
    L.append("|---|---|---|---|---|")
    tot_p = tot_b = 0.0
    for w in out["walkForward"]:
        tot_p += w["pickNet"] or 0
        tot_b += w["bNet"] or 0
        L.append(f"| {w['train']} | {', '.join(w['test'])} | {w['pick']} | {f(w['pickNet'])} ({w['pickTrades']}) | {f(w['bNet'])} |")
    L.append(f"| **total** | | | **{f(tot_p)}** | **{f(tot_b)}** |")
    L.append("\n## Planned-stop diagnosis (all sessions)\n")
    L.append("| Model | Stops | ₹ | stop_too_tight | wrong_entry | valid_protective | chop_neutral |")
    L.append("|---|---|---|---|---|---|---|")
    for n in names:
        m = M[n]["all"]
        d = m["stopDiagnosis"]
        if m["plannedStops"]:
            L.append(f"| {n} | {m['plannedStops']} | {f(m['plannedStopInr'])} | {d.get('stop_too_tight', 0)} | {d.get('wrong_entry', 0)} | {d.get('valid_protective', 0)} | {d.get('chop_neutral', 0)} |")
    L.append("\n## Symmetry and labels (trades / net ₹ / wrong side @30m)\n")
    for n in ["B_recorded", "V2_F_adaptive", "V3_all", "L_reversal", "L_pullback", "L_failed_breakout", "L_first_lift", "L_fresh_base", "L_early"]:
        b = out["breakdowns"][n]
        cells = [f"{k}: {v['n']}t {v['net']:+,.0f} w{v['wrong30']}" for k, v in sorted(b.items()) if not k.startswith("class:")]
        L.append(f"- **{n}** — " + " · ".join(cells))
    L.append("\n## Session classes (trades / net ₹)\n")
    for n in ["B_recorded", "V2_F_adaptive", "V3_all", "L_reversal"]:
        b = out["breakdowns"][n]
        cells = [f"{k[6:]}: {v['n']}t {v['net']:+,.0f}" for k, v in sorted(b.items()) if k.startswith("class:")]
        L.append(f"- **{n}** — " + " · ".join(cells))
    dec = collections.Counter()
    for k, v in out["decisions"].items():
        if k.startswith("V3_all|"):
            dec[k.split("|")[1]] += v
    L.append(f"\nV3_all decision authority WAIT outcomes (batches): {dict(dec)}")
    Path(path).write_text("\n".join(L))


if __name__ == "__main__":
    raise SystemExit(main())
