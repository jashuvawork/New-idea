#!/usr/bin/env python3
"""Absorption reversal study — read-only replay of footprint bars from radar ZIPs.

Replays ``app.engines.absorption_shadow`` over each session's ``footprint.jsonl`` with
the production defaults and a few variants, then reports, per variant:

* signals (CE / PE, inside the 10:00–15:05 entry window), target / stop / time exits
* win rate and net ₹ for one lot AFTER Indian F&O charges (``compute_charges_inr``)
* per-day net and leave-one-day-out net (a rule that only works because of one day
  is not a rule)
* a CONTROL variant — same "dropped into a high-volume zone" test with the absorption
  conditions switched off — so we can see whether absorption itself adds anything
* parity: replayed default signals vs the live ``shadow_absorption.jsonl`` rows

Usage (from backend/):
    .venv/bin/python scripts/absorption_study.py /path/radar-2026-12-21.zip [more.zip ...] \
        [--out report.md] [--in-window-only]

Never touches production; never places orders.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import zipfile
from collections import defaultdict
from dataclasses import replace
from typing import Any

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from app.engines.absorption_shadow import AbsorptionDetector, AbsorptionParams  # noqa: E402

LOT_UNITS = {"NIFTY": 65, "SENSEX": 20, "BANKNIFTY": 30, "FINNIFTY": 65, "MIDCPNIFTY": 120}


def _charges(entry: float, exit_px: float, lot_units: int) -> float:
    try:
        from app.engines.paper_slippage import compute_charges_inr

        return float(compute_charges_inr(entry, exit_px, 1, lot_units))
    except Exception:
        return 40.0 + 0.0011 * (entry + exit_px) * lot_units


def variants(base: AbsorptionParams) -> dict[str, AbsorptionParams]:
    return {
        "default": base,
        "strict_volume_3x": replace(base, volume_mult=3.0),
        "strict_sellers_70": replace(base, min_sell_share=0.70),
        "deeper_drop_12": replace(base, min_drop_into_pct=12.0),
        "target_r_1.2": replace(base, target_r=1.2),
        "control_no_absorption": replace(
            base, volume_mult=0.0, min_sell_share=0.0, close_off_low_frac=0.0,
        ),
    }


def load_session(path: str) -> tuple[str, list[dict], list[dict]]:
    z = zipfile.ZipFile(path)
    names = set(z.namelist())
    date = os.path.basename(path).replace("radar-", "").replace(".zip", "")[:10]

    def rows(member: str) -> list[dict]:
        if member not in names:
            return []
        out = []
        for line in z.open(member):
            line = line.strip()
            if line:
                try:
                    out.append(json.loads(line))
                except ValueError:
                    pass
        return out

    return date, rows("footprint.jsonl"), rows("shadow_absorption.jsonl")


def run(sessions, params: AbsorptionParams, in_window_only: bool) -> list[dict[str, Any]]:
    trades: list[dict[str, Any]] = []
    for date, bars, _live in sessions:
        det = AbsorptionDetector(params)
        events = det.observe_bars(bars)
        sig = {(e["key"], e["barAt"]): e for e in events if e["event"] == "ABSORPTION_SIGNAL"}
        for e in events:
            if e["event"] != "ABSORPTION_EXIT":
                continue
            s = sig.get((e["key"], e["signalAt"]))
            if s is None or (in_window_only and not s.get("inWindow")):
                continue
            units = LOT_UNITS.get(e["symbol"], 65)
            gross = (e["exit"] - e["entry"]) * units
            net = gross - _charges(e["entry"], e["exit"], units)
            trades.append({**e, "date": date, "inWindow": s.get("inWindow"), "netInr": round(net, 2),
                           "targetKind": s.get("targetKind"), "rewardRisk": s.get("rewardRisk")})
    return trades


def summarize(name: str, trades: list[dict[str, Any]]) -> list[str]:
    lines = [f"### {name}"]
    if not trades:
        return lines + ["No signals.", ""]
    n = len(trades)
    wins = sum(1 for t in trades if t["netInr"] > 0)
    net = sum(t["netInr"] for t in trades)
    reasons = defaultdict(int)
    for t in trades:
        reasons[t["reason"]] += 1
    r_vals = [t["rMultiple"] for t in trades if t.get("rMultiple") is not None]
    lines.append(
        f"signals {n} | CE {sum(t['side'] == 'CALL' for t in trades)} / PE {sum(t['side'] == 'PUT' for t in trades)}"
        f" | in-window {sum(bool(t['inWindow']) for t in trades)} | wins after charges {wins} ({100 * wins / n:.0f}%)"
        f" | net ₹{net:,.0f} (1 lot) | avg R {sum(r_vals) / max(len(r_vals), 1):.2f}"
        f" | exits {dict(reasons)}"
    )
    for side in ("CALL", "PUT"):
        x = [t for t in trades if t["side"] == side]
        if x:
            lines.append(f"- {side}: {len(x)} signals, {sum(t['netInr'] > 0 for t in x)} wins, net ₹{sum(t['netInr'] for t in x):,.0f}")
    by_day = defaultdict(list)
    for t in trades:
        by_day[t["date"]].append(t)
    lines.append("| day | signals | wins | net ₹ | net without this day ₹ |")
    lines.append("|---|---|---|---|---|")
    for d in sorted(by_day):
        x = by_day[d]
        lines.append(f"| {d} | {len(x)} | {sum(t['netInr'] > 0 for t in x)} | {sum(t['netInr'] for t in x):,.0f} | {net - sum(t['netInr'] for t in x):,.0f} |")
    return lines + [""]


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("zips", nargs="+")
    ap.add_argument("--out")
    ap.add_argument("--in-window-only", action="store_true")
    args = ap.parse_args()

    sessions = [load_session(p) for p in sorted(args.zips)]
    report = ["# Absorption reversal study", ""]
    report.append("| session | footprint bars | contracts | live shadow rows |")
    report.append("|---|---|---|---|")
    for date, bars, live in sessions:
        report.append(f"| {date} | {len(bars)} | {len({b.get('key') for b in bars})} | {len(live)} |")
    report.append("")
    if not any(bars for _, bars, _ in sessions):
        report.append("No footprint bars in these archives — the recorder produced nothing; check it first.")
    base = AbsorptionParams()
    for name, params in variants(base).items():
        report += summarize(name, run(sessions, params, args.in_window_only))

    # Parity: live shadow signals vs replayed defaults (same bars, same code).
    report.append("### Parity (live shadow vs replay, default params)")
    for date, bars, live in sessions:
        replay = {(e["key"], e["barAt"]) for e in AbsorptionDetector(base).observe_bars(bars)
                  if e["event"] == "ABSORPTION_SIGNAL"}
        logged = {(e.get("key"), e.get("barAt")) for e in live if e.get("event") == "ABSORPTION_SIGNAL"}
        report.append(f"- {date}: replay {len(replay)}, live {len(logged)}, both {len(replay & logged)}")
    text = "\n".join(report) + "\n"
    if args.out:
        with open(args.out, "w") as fh:
            fh.write(text)
    print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
