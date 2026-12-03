#!/usr/bin/env python3
"""Replay the shadow context-exit over real trades using radar ZIP premium tape.

Usage (from backend/):
  .venv/bin/python scripts/shadow_exit_replay.py --zips DIR --closed closed.json
  (closed.json = GET /api/auto-trader/history/trades/closed)

For every recorded trade with tape: feed the day's premium-tape batches through ShadowExit,
treating the trade as open from openedAt to closedAt, then print shadow vs actual exits
in points and INR. Read-only; no network, no orders.
"""

from __future__ import annotations

import argparse
import json
import sys
import zipfile
from collections import defaultdict
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.engines.shadow_exit import (  # noqa: E402
    ShadowExit,
    WideTrailShadow,
    _aware,
    summarize,
    trade_key,
    trade_view,
)


def replay(zips: Path, trades: list[dict], wide: bool = False) -> list[dict]:
    by_day: dict[str, list[dict]] = defaultdict(list)
    for t in trades:
        by_day[str(t.get("sessionDate") or str(t.get("openedAt"))[:10])].append(t)
    rows: list[dict] = []
    for day, day_trades in sorted(by_day.items()):
        path = zips / f"radar-{day}.zip"
        if not path.exists():
            continue
        views = [trade_view(t) for t in day_trades]
        keys = {trade_key(v) for v in views}
        sx = WideTrailShadow() if wide else ShadowExit()
        with zipfile.ZipFile(path) as archive, archive.open("premium_tape.jsonl") as fh:
            for raw in fh:
                line = raw.decode("utf-8", "ignore")
                if not any(k in line for k in keys):
                    continue
                batch = json.loads(line)
                now = datetime.fromisoformat(batch["ts"])
                contracts = [c for c in batch.get("contracts") or [] if c.get("key") in keys]
                open_t = [v for v in views if _aware(v["openedAt"]) <= now and (not v["closedAt"] or now < _aware(v["closedAt"]))]
                closed_t = [v for v in views if v["closedAt"] and _aware(v["closedAt"]) <= now]
                if wide:  # the WIDE lane follows the option past the real exit
                    open_t = [v for v in views if _aware(v["openedAt"]) <= now]
                rows += sx.observe(now, contracts, open_t, closed_t)
        rows += sx.flush() if wide else sx.finish(views)
    return rows


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--zips", required=True)
    ap.add_argument("--closed", required=True)
    ap.add_argument("--live-only", action="store_true")
    ap.add_argument("--wide", action="store_true", help="replay the WIDE trail lane instead")
    args = ap.parse_args()
    trades = json.load(open(args.closed)).get("trades") or []
    if args.live_only:
        trades = [t for t in trades if t.get("executionMode") == "LIVE"]
    qty = {str(t["id"]): (round(t["pnlInr"] / t["pnlPoints"]) if t.get("pnlPoints") else 0) for t in trades}
    rows = replay(Path(args.zips), trades, wide=args.wide)
    inr = 0.0
    for r in sorted(rows, key=lambda r: r["openedAt"]):
        d_inr = r["deltaPts"] * qty.get(r["tradeId"], 0)
        inr += d_inr
        flag = "" if abs(r["deltaPts"]) < 0.05 else f"  Δ {r['deltaPts']:+.1f} pts ₹{d_inr:+,.0f}"
        print(
            f"{r['openedAt'][:16]} {r['key']:18} {r.get('mode', 'WIDE'):5} entry {r['entryPremium']:7.1f} | "
            f"actual {r['actual']['pts']:+7.1f} ({str(r['actual']['reason'])[:26]}) | "
            f"shadow {r['shadow']['pts']:+7.1f} ({str(r['shadow']['reason'])[:26]}){flag}"
        )
    s = summarize(rows)
    detail = s["wideTrail"] if args.wide else s["byMode"]
    print(f"\n{len(rows)} trades | total Δ {sum(r['deltaPts'] for r in rows):+.1f} pts, ₹{inr:+,.0f} | {json.dumps(detail)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
