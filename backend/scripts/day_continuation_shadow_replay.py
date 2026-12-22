#!/usr/bin/env python3
"""Replay the shadow day-continuation lane over radar ZIPs (same module the live hook runs).

Usage (from backend/):
  .venv/bin/python scripts/day_continuation_shadow_replay.py --zips DIR [--from D --to D]
  .venv/bin/python scripts/day_continuation_shadow_replay.py --zips DIR --checkpoints 11:30,12:00 --hold 30,60

Streams premium_tape.jsonl from each radar-YYYY-MM-DD.zip through DayContinuationShadow and
prints the 09:45 direction, every entry/exit and grouped totals (checkpoint | confirmed or
control | hold). Read-only; never touches production.
"""

from __future__ import annotations

import argparse
import json
import sys
import zipfile
from dataclasses import replace
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.engines.day_continuation_shadow import (  # noqa: E402
    DayContinuationParams,
    DayContinuationShadow,
    summarize,
)


def replay_zip(path: Path, params: DayContinuationParams) -> list[dict]:
    lane = DayContinuationShadow(params)
    events: list[dict] = []
    with zipfile.ZipFile(path) as archive:
        if "premium_tape.jsonl" not in archive.namelist():
            return events
        with archive.open("premium_tape.jsonl") as fh:
            for raw in fh:
                try:
                    batch = json.loads(raw)
                    now = datetime.fromisoformat(batch["ts"])
                except (ValueError, KeyError):
                    continue
                if now.strftime("%H:%M") > "15:20":
                    break
                for e in lane.observe(now, batch.get("contracts") or []):
                    events.append({"date": path.name[6:16], **e})
    return events


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--zips", required=True)
    ap.add_argument("--from", dest="date_from", default="0000-00-00")
    ap.add_argument("--to", dest="date_to", default="9999-99-99")
    ap.add_argument("--checkpoints", default=None, help="comma list of HH:MM (default 12:00,13:30)")
    ap.add_argument("--hold", default=None, help="comma list of hold minutes (default 30,60)")
    ap.add_argument("--min-move", type=float, default=None)
    ap.add_argument("--json", dest="json_out", default=None, help="write all events to this file")
    a = ap.parse_args()
    params = DayContinuationParams()
    if a.checkpoints:
        params = replace(params, checkpoints=a.checkpoints)
    if a.hold:
        params = replace(params, hold_minutes=a.hold)
    if a.min_move is not None:
        params = replace(params, min_move_pct=a.min_move, bias_min_pct=a.min_move)
    seen: dict[str, Path] = {}
    for p in sorted(Path(a.zips).rglob("radar-*.zip")):
        d = p.name[6:16]
        if a.date_from <= d <= a.date_to and d not in seen:
            seen[d] = p
    if not seen:
        print("no radar ZIPs found", file=sys.stderr)
        return 1
    all_ev: list[dict] = []
    for d, path in sorted(seen.items()):
        ev = replay_zip(path, params)
        all_ev += ev
        for e in ev:
            if e["event"] == "DAY_BIAS":
                print(f"{d} {e['symbol']:6} 09:45 bias {e['direction']:8} move {e['movePct']:+.2f}%")
            elif e["event"] == "CONT_ENTRY":
                print(f"{d} {e['checkpoint']} {e['group']:9} {e['key']:22} @ {e['entryPremium']:8.2f} move {e['movePct']:+.2f}%")
            elif e["event"] == "CONT_EXIT":
                print(f"{d} {e['checkpoint']}   exit {e['hold']}m {e['reason']:13} net {e['netInr']:+9.2f}{' FEEDGAP' if e['feedGap'] else ''}")
    if a.json_out:
        Path(a.json_out).write_text(json.dumps(all_ev, default=str))
    print(f"\nTOTAL {len(seen)} sessions: {json.dumps(summarize(all_ev), indent=1)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
