#!/usr/bin/env python3
"""Replay the shadow opening-drive lane over radar ZIPs (same module the live hook runs).

Usage (from backend/):
  .venv/bin/python scripts/opening_drive_shadow_replay.py --zips DIR [--from D --to D]
  .venv/bin/python scripts/opening_drive_shadow_replay.py --zips DIR --min-drive 0.3 --decision 09:30

Streams only the 09:14-15:20 batches of premium_tape.jsonl from each radar-YYYY-MM-DD.zip
through OpeningDriveShadow; prints signals/skips/exits per day and totals. Read-only.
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

from app.engines.opening_drive_shadow import OpeningDriveParams, OpeningDriveShadow, summarize  # noqa: E402


def replay_zip(path: Path, params: OpeningDriveParams) -> list[dict]:
    lane = OpeningDriveShadow(params)
    events: list[dict] = []
    with zipfile.ZipFile(path) as archive:
        if "premium_tape.jsonl" not in archive.namelist():
            return events
        with archive.open("premium_tape.jsonl") as fh:
            for raw in fh:
                head = raw[:40].decode("utf-8", "ignore")
                hm = head[18:23] if '"ts":"' in head else ""
                if hm and hm > "15:20":
                    break
                try:
                    batch = json.loads(raw)
                    now = datetime.fromisoformat(batch["ts"])
                except (ValueError, KeyError):
                    continue
                events += lane.observe(now, batch.get("contracts") or [])
    return events


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--zips", required=True)
    ap.add_argument("--from", dest="date_from", default="0000-00-00")
    ap.add_argument("--to", dest="date_to", default="9999-99-99")
    ap.add_argument("--min-drive", type=float, default=None)
    ap.add_argument("--decision", default=None, help="HH:MM decision time (default 09:25)")
    a = ap.parse_args()
    base = OpeningDriveParams()
    params = OpeningDriveParams(**{
        **base.__dict__,
        **({"min_drive_pct": a.min_drive} if a.min_drive is not None else {}),
        **({"decision_hm": a.decision} if a.decision else {}),
    })
    zips = sorted(p for p in Path(a.zips).glob("radar-*.zip") if a.date_from <= p.name[6:16] <= a.date_to)
    if not zips:
        print("no radar ZIPs found", file=sys.stderr)
        return 1
    all_ev: list[dict] = []
    for path in zips:
        ev = replay_zip(path, params)
        all_ev += ev
        for e in ev:
            if e["event"] == "SHADOW_SIGNAL":
                print(f"{path.name[6:16]} {e['symbol']:6} drive {e['drivePct']:+.2f}% -> {e['side']:4} {e['key']} @ {e['entryPremium']}")
            elif e["event"] == "SHADOW_EXIT":
                print(f"{path.name[6:16]} {e['symbol']:6}   exit {e['reason']:12} {e['returnPct']:+6.2f}%")
    print(f"\nTOTAL {len(zips)} sessions: {json.dumps(summarize(all_ev))}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
