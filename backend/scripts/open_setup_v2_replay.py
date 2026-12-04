#!/usr/bin/env python3
"""Chronological replay of Open Setup V2 strategies on recorded option premium tape.

Usage (from backend/):
  .venv/bin/python scripts/open_setup_v2_replay.py --zips DIR [--hist DIR] [--split YYYY-MM-DD]
        [--out-json F] [--out-md F] [--grid]

Read-only research. For each radar-YYYY-MM-DD.zip it streams premium_tape.jsonl batches in
time order (the tape is ~10 s batches of every strike's last traded price, spot and OI —
no bid/ask, so the spread is modelled) and runs, side by side:

  A  existing book: open entries disabled (no trades 09:15–10:00)
  B  existing 09:25 opening-drive shadow (app.engines.opening_drive_shadow, unchanged),
     costed with the same fills / sizing / charges
  B2 the same 09:25 drive rule inside V2 (V2 filters, revalidation and exits)
  C  opening-range break · D fresh local-base FTV · E structural reversal · F adaptive

"Truth" opening moves come from the same tape (never from the strategy): an ATM±2 option
that rises ≥ 30 % off its session low (low and trigger before 10:00) while the index moves
≥ 0.15 % the same way. Early = signal at or before the option is +15 % off that low.

Fills: entry = LTP + half-spread + 0.5 % slippage, exit = LTP − half-spread − 0.5 %
(spread doubled 09:15–09:20); brokerage ₹20/order + STT/exchange/GST/stamp/SEBI; one lot
must fit 90 % of ₹18k capital and stop × lot within the ₹1,440 risk budget (never overridden).

--grid tunes the adaptive strategy on the in-sample half only and reports it on the
out-of-sample half.
"""

from __future__ import annotations

import argparse
import collections
import glob
import json
import statistics as st
import sys
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.engines.open_setup_v2 import (  # noqa: E402
    LOT_SIZE,
    STRIKE_STEP,
    OpenSetupV2,
    OpenV2Params,
    half_spread,
    round_trip_charges,
    size_position,
)
from app.engines.opening_drive_shadow import OpeningDriveShadow  # noqa: E402

STRATS = {"B2": "drive925", "C": "orb", "D": "ftv", "E": "reversal", "F": "adaptive"}
NAMES = {
    "A": "Existing disabled open (baseline)",
    "B": "Existing 09:25 opening-drive shadow",
    "B2": "09:25 drive rule in V2 execution",
    "C": "Opening-range breakout",
    "D": "Fresh local-base FTV",
    "E": "Structural reversal (V / inverted-V)",
    "F": "Combined adaptive classifier",
}
NIFTY_EXPIRY_WD, SENSEX_EXPIRY_WD = 1, 3  # Tue / Thu weekly expiries


def load_batches(path: Path, until_hm: str = "15:16") -> list[tuple[datetime, list[dict]]]:
    out = []
    with zipfile.ZipFile(path) as z:
        if "premium_tape.jsonl" not in z.namelist():
            return out
        with z.open("premium_tape.jsonl") as fh:
            for raw in fh:
                head = raw[:40].decode("utf-8", "ignore")
                hm = head[18:23] if '"ts":"' in head else ""
                if hm and hm > until_hm:
                    break
                try:
                    b = json.loads(raw)
                    out.append((datetime.fromisoformat(b["ts"]), b.get("contracts") or []))
                except (ValueError, KeyError):
                    continue
    return out


def load_hist(hist_dir: Optional[str]) -> dict[str, dict[str, dict[str, list]]]:
    days: dict[str, dict[str, dict[str, list]]] = {"NIFTY": collections.defaultdict(dict), "SENSEX": collections.defaultdict(dict)}
    if not hist_dir:
        return days
    for sym in days:
        for p in glob.glob(f"{hist_dir}/{sym}_*.json"):
            for c in json.load(open(p)).get("data", {}).get("candles", []):
                days[sym][c[0][:10]][c[0][11:16]] = c
    return days


def gap_bucket(hist: dict, sym: str, day: str, open_px: float) -> str:
    ds = sorted(d for d in hist[sym] if d < day and "15:29" in hist[sym][d])
    if not ds or open_px <= 0:
        return "unknown"
    g = (open_px / hist[sym][ds[-1]]["15:29"][4] - 1) * 100
    return "gap_up" if g >= 0.2 else ("gap_down" if g <= -0.2 else "flat_open")


def day_type(spots: list[tuple[datetime, float]]) -> str:
    if len(spots) < 10:
        return "unknown"
    o, c = spots[0][1], spots[-1][1]
    hi, lo = max(s for _, s in spots), min(s for _, s in spots)
    net = (c / o - 1) * 100
    first = [s for t, s in spots if t.strftime("%H:%M") <= "09:45"]
    m45 = (first[-1] / o - 1) * 100 if first else 0.0
    pos = (c - lo) / (hi - lo) if hi > lo else 0.5
    if abs(net) >= 0.5 and ((net > 0 and pos >= 0.7) or (net < 0 and pos <= 0.3)):
        return "trending"
    if abs(m45) >= 0.2 and abs(net) >= 0.2 and (m45 > 0) != (net > 0):
        return "reversal"
    return "choppy"


def truth_moments(batches, min_rise=30.0, early_rise=15.0, index_min=0.15):
    """Opening moves from the tape itself (ATM±2, low and trigger before 10:00)."""
    paths: dict[str, list] = collections.defaultdict(list)
    spot: dict[str, list] = collections.defaultdict(list)
    meta: dict[str, tuple] = {}
    for dt, cs in batches:
        hm = dt.strftime("%H:%M")
        if hm < "09:15" or hm > "11:00":
            continue
        seen = set()
        for c in cs:
            sym, side = str(c.get("symbol") or "").upper(), str(c.get("side") or "").upper()
            sp, prem, k = float(c.get("spot") or 0), float(c.get("premium") or 0), c.get("key")
            if sym and sp > 0 and sym not in seen:
                spot[sym].append((dt, sp))
                seen.add(sym)
            if prem <= 0 or sym not in STRIKE_STEP:
                continue
            steps = ((sp - float(c["strike"])) if side == "CALL" else (float(c["strike"]) - sp)) / STRIKE_STEP[sym]
            if -2.5 <= steps <= 2.5:
                paths[k].append((dt, prem))
                meta[k] = (sym, side)

    def spot_at(sym, dt):
        best = None
        for t, s in spot[sym]:
            if t <= dt:
                best = s
            else:
                break
        return best

    moments = []
    for k, path in paths.items():
        sym, side = meta[k]
        low, low_t = None, None
        for dt, p in path:
            hm = dt.strftime("%H:%M")
            if hm >= "10:00":
                break
            if low is None or p < low:
                low, low_t = p, dt
                continue
            if p >= low * (1 + min_rise / 100):
                s0, s1 = spot_at(sym, low_t), spot_at(sym, dt)
                if not s0 or not s1:
                    break
                im = (s1 / s0 - 1) * 100 * (1 if side == "CALL" else -1)
                if im < index_min:
                    break
                early = next((t for t, q in path if t > low_t and q >= low * (1 + early_rise / 100)), dt)
                after = [(t, q) for t, q in path if dt <= t and (t - dt).total_seconds() <= 2700]
                pk_t, pk = max(after, key=lambda x: x[1])
                moments.append({"key": k, "symbol": sym, "side": side, "baseAt": low_t, "base": low, "earlyAt": early,
                                "triggerAt": dt, "peakAt": pk_t, "peak": pk, "risePct": round((pk / low - 1) * 100, 1)})
                break
    # one moment per symbol+side cluster (strikes of the same move)
    moments.sort(key=lambda m: m["earlyAt"])
    out: list[dict] = []
    for m in moments:
        if any(o["symbol"] == m["symbol"] and o["side"] == m["side"] and m["baseAt"] <= o["peakAt"] for o in out):
            continue
        out.append(m)
    return out, spot


def cost_existing_b(events, spot_series):
    """Cost the unchanged opening-drive shadow trades with V2 sizing and charges."""
    p = OpenV2Params()
    rows = []
    sigs = {e["key"]: e for e in events if e.get("event") == "SHADOW_SIGNAL"}
    for e in events:
        if e.get("event") != "SHADOW_EXIT":
            continue
        sym = e["symbol"]
        sig = sigs.get(e["key"], {})
        entry_ltp = e["entryPremium"] / (1 + 0.005)
        hm_in = str(e["entryAt"])[11:16]
        fill_in = entry_ltp + half_spread(entry_ltp, hm_in, p) + 0.005 * entry_ltp
        lots, stop, why = size_position(sym, fill_in, p)
        if lots <= 0:
            rows.append({"event": "SKIP", "symbol": sym, "side": e["side"], "reason": why, "entryAt": e["entryAt"]})
            continue
        exit_ltp = e["exitPremium"] / (1 - 0.005)
        fill_out = max(0.05, exit_ltp - half_spread(exit_ltp, str(e["exitAt"])[11:16], p) - 0.005 * exit_ltp)
        qty = lots * LOT_SIZE[sym]
        gross = (fill_out - fill_in) * qty
        ch = round_trip_charges(sym, fill_in, fill_out, qty, p)
        rows.append({"event": "ENTRY", "symbol": sym, "side": e["side"], "key": e["key"], "entryAt": e["entryAt"],
                     "entryFill": fill_in, "label": "BULL_DRIVE" if e["side"] == "CALL" else "BEAR_DRIVE", "signalAt": sig.get("at", e["entryAt"])})
        rows.append({"event": "SIGNAL", "symbol": sym, "side": e["side"], "at": sig.get("at", e["entryAt"])})
        rows.append({"event": "EXIT", "symbol": sym, "side": e["side"], "key": e["key"], "entryAt": e["entryAt"], "exitAt": e["exitAt"],
                     "reason": e["reason"], "entryFill": fill_in, "exitFill": fill_out, "qty": qty, "netInr": round(gross - ch, 2),
                     "returnPct": round((fill_out / fill_in - 1) * 100, 2),
                     "mfePct": round((e["peakPremium"] / e["entryPremium"] - 1) * 100, 2), "maePct": None})
    return rows


def run_session(path: Path, strategies: dict[str, OpenV2Params]):
    batches = load_batches(path)
    res: dict[str, list] = {}
    lanes = {code: OpenSetupV2(prm) for code, prm in strategies.items()}
    for code in lanes:
        res[code] = []
    b_lane = OpeningDriveShadow()
    b_ev: list = []
    for dt, cs in batches:
        for code, lane in lanes.items():
            res[code] += lane.observe(dt, cs)
        b_ev += b_lane.observe(dt, cs)
    moments, spot = truth_moments(batches)
    full_spot: dict[str, list] = collections.defaultdict(list)
    for dt, cs in batches:
        seen = set()
        for c in cs:
            sym = str(c.get("symbol") or "").upper()
            if sym and sym not in seen and float(c.get("spot") or 0) > 0:
                full_spot[sym].append((dt, float(c["spot"])))
                seen.add(sym)
    res["B"] = cost_existing_b(b_ev, spot)
    res["A"] = []
    return res, moments, full_spot


def _ts(x):
    return x if isinstance(x, datetime) else datetime.fromisoformat(str(x))


def score(day_rows, day_moments, spot_by_day, classes):
    """Aggregate one strategy over many sessions."""
    trades, sig_match = [], []
    m_total = m_detect = m_early = m_entered = 0
    e_total = e_detect = e_early = 0  # moves still enterable at 09:20 (+15 % mark at/after entry start)
    delays, wrong = [], 0
    by_class: dict[str, list] = collections.defaultdict(list)
    for day, rows in day_rows.items():
        moms = day_moments.get(day, [])
        sigs = [r for r in rows if r.get("event") in ("SIGNAL", "ENTRY")]
        entries = [r for r in rows if r.get("event") == "ENTRY"]
        exits = [r for r in rows if r.get("event") == "EXIT"]
        for m in moms:
            m_total += 1
            enterable = m["earlyAt"].strftime("%H:%M") >= "09:20"
            e_total += int(enterable)
            s = [r for r in sigs if r["symbol"] == m["symbol"] and r["side"] == m["side"]
                 and m["baseAt"] <= _ts(r.get("at") or r.get("signalAt") or r.get("entryAt")) <= m["peakAt"]]
            if s:
                m_detect += 1
                e_detect += int(enterable)
                if min(_ts(r.get("at") or r.get("signalAt") or r.get("entryAt")) for r in s) <= m["earlyAt"]:
                    m_early += 1
                    e_early += int(enterable)
            en = [r for r in entries if r["symbol"] == m["symbol"] and r["side"] == m["side"] and m["baseAt"] <= _ts(r["entryAt"]) <= m["peakAt"]]
            if en:
                m_entered += 1
                delays.append((_ts(en[0]["entryAt"]) - m["baseAt"]).total_seconds() / 60)
        for x in exits:
            sym, side = x["symbol"], x["side"]
            t0 = _ts(x["entryAt"])
            sp = spot_by_day.get(day, {}).get(sym, [])
            s0 = next((s for t, s in sp if t >= t0), None)
            s30 = next((s for t, s in sp if (t - t0).total_seconds() >= 1800), None)
            idx30 = ((s30 / s0 - 1) * 100 * (1 if side == "CALL" else -1)) if s0 and s30 else None
            matched = any(m["symbol"] == sym and m["side"] == side and m["baseAt"] <= t0 <= m["peakAt"] for m in moms)
            is_wrong = idx30 is not None and idx30 <= -0.15
            wrong += int(is_wrong)
            row = {**x, "day": day, "matchedMove": matched, "index30Pct": None if idx30 is None else round(idx30, 3), "wrongSide": is_wrong,
                   "falseSignal": (not matched) and (x.get("mfePct") or 0) < 10}
            trades.append(row)
            for cl in classes.get((day, sym), []):
                by_class[cl].append(row)
    nets = [t["netInr"] for t in sorted(trades, key=lambda r: str(r["exitAt"]))]
    eq = pk = dd = 0.0
    for n in nets:
        eq += n
        pk = max(pk, eq)
        dd = min(dd, eq - pk)
    wins = [n for n in nets if n > 0]
    loss = [n for n in nets if n <= 0]
    caps = [t["returnPct"] / t["mfePct"] for t in trades if t.get("mfePct") and t["mfePct"] > 5]
    return {
        "moves": m_total,
        "detected": m_detect,
        "earlyDetected": m_early,
        "entered": m_entered,
        "earlyRecallPct": round(100 * m_early / m_total, 1) if m_total else None,
        "detectionRecallPct": round(100 * m_detect / m_total, 1) if m_total else None,
        "enterableMoves": e_total,
        "enterableEarlyRecallPct": round(100 * e_early / e_total, 1) if e_total else None,
        "enterableDetectRecallPct": round(100 * e_detect / e_total, 1) if e_total else None,
        "missedWinners": m_total - m_entered,
        "trades": len(trades),
        "wins": len(wins),
        "winRatePct": round(100 * len(wins) / len(trades), 1) if trades else None,
        "netInr": round(sum(nets), 0),
        "expectancyInr": round(sum(nets) / len(nets), 0) if nets else None,
        "profitFactor": round(sum(wins) / -sum(loss), 2) if loss and sum(loss) < 0 else None,
        "maxDrawdownInr": round(dd, 0),
        "falseSignals": sum(1 for t in trades if t["falseSignal"]),
        "wrongSide": wrong,
        "avgEntryDelayMin": round(st.mean(delays), 1) if delays else None,
        "avgMfePct": round(st.mean(t["mfePct"] for t in trades if t.get("mfePct") is not None), 1) if trades else None,
        "avgMaePct": round(st.mean(t["maePct"] for t in trades if t.get("maePct") is not None), 1) if any(t.get("maePct") is not None for t in trades) else None,
        "profitCapturePct": round(100 * st.mean(caps), 1) if caps else None,
        "byClass": {k: {"trades": len(v), "netInr": round(sum(r["netInr"] for r in v), 0),
                        "wins": sum(1 for r in v if r["netInr"] > 0)} for k, v in sorted(by_class.items())},
        "exitReasons": dict(collections.Counter(t["reason"] for t in trades)),
        "tradeList": trades,
    }


def fmt(v):
    return "—" if v is None else (f"{v:,.0f}" if isinstance(v, (int, float)) and abs(v) >= 100 else str(v))


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--zips", required=True)
    ap.add_argument("--hist", default=None, help="dir of {SYM}_YYYYMM.json 1-min index candles (gap classes)")
    ap.add_argument("--split", default=None, help="first OOS date (default: midpoint)")
    ap.add_argument("--out-json", default=None)
    ap.add_argument("--out-md", default=None)
    ap.add_argument("--grid", action="store_true")
    a = ap.parse_args()
    zips = sorted(Path(a.zips).glob("radar-*.zip"))
    days = [z.name[6:16] for z in zips]
    split = a.split or days[len(days) // 2]
    hist = load_hist(a.hist)
    base = OpenV2Params()
    strategies = {code: OpenV2Params(**{**base.__dict__, "strategy": s}) for code, s in STRATS.items()}
    grid = []
    if a.grid:
        for ext in (25.0, 35.0, 50.0):
            for drive in (0.20, 0.25, 0.30):
                code = f"F_ext{int(ext)}_drv{int(drive * 100)}"
                strategies[code] = OpenV2Params(**{**base.__dict__, "strategy": "adaptive", "max_premium_ext_pct": ext, "drive_min_pct": drive})
                grid.append(code)

    per: dict[str, dict] = collections.defaultdict(dict)
    moments: dict[str, list] = {}
    spots: dict[str, dict] = {}
    classes: dict[tuple, list] = {}
    for z in zips:
        day = z.name[6:16]
        res, moms, sp = run_session(z, strategies)
        moments[day] = moms
        spots[day] = sp
        wd = datetime.strptime(day, "%Y-%m-%d").weekday()
        for sym in ("NIFTY", "SENSEX"):
            ss = sp.get(sym, [])
            exp = wd == (NIFTY_EXPIRY_WD if sym == "NIFTY" else SENSEX_EXPIRY_WD)
            classes[(day, sym)] = ["expiry" if exp else "non_expiry",
                                   gap_bucket(hist, sym, day, ss[0][1] if ss else 0),
                                   day_type([(t, s) for t, s in ss if t.strftime("%H:%M") <= "15:15"]), sym]
        for code, rows in res.items():
            per[code][day] = rows
        print(f"{day}: moves {len(moms):2d} | " + " ".join(
            f"{c}:{sum(1 for r in res[c] if r.get('event') == 'EXIT')}t/{sum(r.get('netInr', 0) for r in res[c] if r.get('event') == 'EXIT'):+.0f}"
            for c in ["B", *STRATS]), flush=True)

    report: dict[str, Any] = {"sessions": days, "split": split, "params": base.__dict__, "strategies": {}}
    for code in ["A", "B", *STRATS, *grid]:
        rows = per[code]
        full = score(rows, moments, spots, classes)
        ins = score({d: r for d, r in rows.items() if d < split}, moments, spots, classes)
        oos = score({d: r for d, r in rows.items() if d >= split}, moments, spots, classes)
        report["strategies"][code] = {"name": NAMES.get(code, code), "all": full, "inSample": ins, "outOfSample": oos}

    if grid:
        best = max(grid, key=lambda c: report["strategies"][c]["inSample"]["netInr"])
        report["gridBestInSample"] = best

    sessions_with_moves = sum(1 for d in days if moments.get(d))
    md = [f"# Open Setup V2 — replay ({days[0]} → {days[-1]}, {len(days)} sessions)\n",
          f"In-sample < {split} ≤ out-of-sample. Truth moves (tape): {sum(len(v) for v in moments.values())} "
          f"on {sessions_with_moves} sessions.\n",
          "| Strategy | Trades | Win% | Net ₹ | Exp ₹ | PF | Max DD ₹ | Early recall (all / enterable) | Detect recall (all / enterable) | Entered moves | Missed | False | Wrong side | Delay min | MFE% | MAE% | Capture% |",
          "|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|"]
    for code in ["A", "B", *STRATS, *grid]:
        s = report["strategies"][code]["all"]
        md.append(f"| {code} {NAMES.get(code, '')} | {s['trades']} | {fmt(s['winRatePct'])} | {fmt(s['netInr'])} | {fmt(s['expectancyInr'])} | "
                  f"{fmt(s['profitFactor'])} | {fmt(s['maxDrawdownInr'])} | {fmt(s['earlyRecallPct'])} / {fmt(s['enterableEarlyRecallPct'])} | {fmt(s['detectionRecallPct'])} / {fmt(s['enterableDetectRecallPct'])} | "
                  f"{s['entered']}/{s['moves']} | {s['missedWinners']} | {s['falseSignals']} | {s['wrongSide']} | {fmt(s['avgEntryDelayMin'])} | "
                  f"{fmt(s['avgMfePct'])} | {fmt(s['avgMaePct'])} | {fmt(s['profitCapturePct'])} |")
    md += ["\n## In-sample vs out-of-sample\n", "| Strategy | IS trades | IS net ₹ | IS PF | OOS trades | OOS net ₹ | OOS PF | OOS win% |", "|---|---|---|---|---|---|---|---|"]
    for code in ["B", *STRATS, *grid]:
        i, o = report["strategies"][code]["inSample"], report["strategies"][code]["outOfSample"]
        md.append(f"| {code} | {i['trades']} | {fmt(i['netInr'])} | {fmt(i['profitFactor'])} | {o['trades']} | {fmt(o['netInr'])} | {fmt(o['profitFactor'])} | {fmt(o['winRatePct'])} |")
    if grid:
        md.append(f"\nGrid winner on in-sample only: **{report['gridBestInSample']}** → its out-of-sample row above is the honest test.")
    md += ["\n## By session class (all sessions)\n", "| Strategy | " + " | ".join(
        ["expiry", "non_expiry", "gap_up", "gap_down", "flat_open", "trending", "reversal", "choppy", "NIFTY", "SENSEX"]) + " |", "|---" * 11 + "|"]
    for code in ["B", *STRATS]:
        bc = report["strategies"][code]["all"]["byClass"]
        cells = []
        for k in ["expiry", "non_expiry", "gap_up", "gap_down", "flat_open", "trending", "reversal", "choppy", "NIFTY", "SENSEX"]:
            v = bc.get(k)
            cells.append(f"{v['trades']}t {v['netInr']:+,.0f}" if v else "—")
        md.append(f"| {code} | " + " | ".join(cells) + " |")
    md += ["\n## Trades (F adaptive)\n", "| Day | Index | Side | Label | Entry | Exit | Reason | Net ₹ | MFE% | Matched move | Wrong side |", "|---|---|---|---|---|---|---|---|---|---|---|"]
    for t in report["strategies"]["F"]["all"]["tradeList"]:
        md.append(f"| {t['day']} | {t['symbol']} | {t['side']} | {t.get('label', '')} | {str(t['entryAt'])[11:19]} | {str(t['exitAt'])[11:19]} | "
                  f"{t['reason']} | {t['netInr']:+,.0f} | {t.get('mfePct')} | {t['matchedMove']} | {t['wrongSide']} |")
    md += ["\n## Truth opening moves\n", "| Day | Contract | Base | Base at | +15% at | Peak | Rise% |", "|---|---|---|---|---|---|---|"]
    for d in days:
        for m in moments[d]:
            md.append(f"| {d} | {m['key']} | {m['base']:.1f} | {m['baseAt'].strftime('%H:%M:%S')} | {m['earlyAt'].strftime('%H:%M:%S')} | {m['peak']:.1f} | {m['risePct']} |")
    text = "\n".join(md)
    print("\n" + text)
    if a.out_md:
        Path(a.out_md).write_text(text)
    if a.out_json:
        Path(a.out_json).write_text(json.dumps(report, default=str, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
