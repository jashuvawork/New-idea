#!/usr/bin/env python3
"""Replay the shadow steady-climb lane over radar ZIPs (same module the live hook runs).

Usage (from backend/):
  .venv/bin/python scripts/steady_climb_shadow_replay.py --zips /path/to/radar-zips
  .venv/bin/python scripts/steady_climb_shadow_replay.py --zips DIR --from 2026-11-02 --to 2026-11-20
  .venv/bin/python scripts/steady_climb_shadow_replay.py --zips DIR --min-rise 12 --min-up 0.5

Reads premium_tape.jsonl from each radar-YYYY-MM-DD.zip, feeds every batch through
SteadyClimbShadow, and prints per-day and total simulated results. No network, no orders.
Download ZIPs from production with GET /api/ai/radar-archives/{date} (one at a time).
"""

from __future__ import annotations

import argparse
import json
import sys
import zipfile
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.engines.steady_climb_shadow import ClimbParams, SteadyClimbShadow, summarize  # noqa: E402


def replay_zip(path: Path, params: ClimbParams) -> list[dict]:
    detector = SteadyClimbShadow(params)
    events: list[dict] = []
    with zipfile.ZipFile(path, "r") as archive:
        if "premium_tape.jsonl" not in archive.namelist():
            return events
        with archive.open("premium_tape.jsonl") as handle:
            for raw in handle:
                try:
                    batch = json.loads(raw)
                    now = datetime.fromisoformat(batch["ts"])
                except (ValueError, KeyError):
                    continue
                events.extend(detector.observe(now, batch.get("contracts") or []))
    return events


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--zips", required=True, help="directory holding radar-YYYY-MM-DD.zip files")
    parser.add_argument("--from", dest="date_from", default="0000-00-00")
    parser.add_argument("--to", dest="date_to", default="9999-99-99")
    parser.add_argument("--min-rise", type=float, default=None)
    parser.add_argument("--min-up", type=float, default=None)
    parser.add_argument("--min-index", type=float, default=None)
    parser.add_argument("--json", action="store_true", help="print all events as JSON")
    args = parser.parse_args()

    base = ClimbParams()
    params = ClimbParams(**{
        **base.__dict__,
        **({"min_rise_pct": args.min_rise} if args.min_rise is not None else {}),
        **({"min_up_bar_share": args.min_up} if args.min_up is not None else {}),
        **({"min_index_move_pct": args.min_index} if args.min_index is not None else {}),
    })
    zips = sorted(
        p for p in Path(args.zips).glob("radar-*.zip")
        if args.date_from <= p.name[6:16] <= args.date_to
    )
    if not zips:
        print("no radar ZIPs found", file=sys.stderr)
        return 1
    all_events: list[dict] = []
    profitable = 0
    for path in zips:
        events = replay_zip(path, params)
        all_events.extend(events)
        summary = summarize(events)
        profitable += summary["sumReturnPct"] > 0
        print(
            f"{path.name[6:16]}  signals {summary['signals']:3}  closed {summary['closed']:3}  "
            f"win {summary['winRatePct']:5.1f}%  avg {summary['avgReturnPct']:+6.2f}%  "
            f"sum {summary['sumReturnPct']:+7.1f}%"
        )
    total = summarize(all_events)
    print(f"\nTOTAL {len(zips)} sessions, profitable {profitable}: {json.dumps(total)}")
    if args.json:
        print(json.dumps(all_events, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
