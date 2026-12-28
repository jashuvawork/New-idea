"""Replay Directional V2 over radar ZIP premium tapes (timestamp order, no future data).

    python backend/scripts/directional_replay.py OUT_DIR radar-2026-11-02.zip [...] [--variants V1,V7]

Writes OUT_DIR/<day>.json with every variant's rows (one tape parse, all variants together).
Run with ``python -I`` on downloaded archives; the archives are data, never code.
"""

from __future__ import annotations

import io
import json
import os
import sys
import time
import zipfile
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

from app.engines.directional.params import VARIANTS, variant  # noqa: E402
from app.engines.directional.shadow import LOT, DirectionalEngine  # noqa: E402


def _fixed_lot_budget(symbol, p):
    return LOT.get(symbol, 65.0), p.budget_inr


class _Doubles:
    """Every in-band option that doubled from a low after 09:20 (the moves worth catching)."""

    def __init__(self, bands):
        self.bands = {sym: (lo, hi) for sym, lo, hi in bands}
        self.low: dict[str, tuple[float, str]] = {}
        self.events: list[dict] = []

    def add(self, hm: str, ts: str, cs) -> None:
        if hm < "09:20" or hm > "15:15":
            return
        for c in cs:
            if c.get("archivedTickFallback"):
                continue
            key, px = c.get("key"), float(c.get("premium") or 0)
            if not key or px <= 0:
                continue
            lo = self.low.get(key)
            if lo is None or px < lo[0]:
                band = self.bands.get(key.split(":")[0])
                if band and band[0] <= px <= band[1]:
                    self.low[key] = (px, ts)
                continue
            if px >= 2.0 * lo[0]:
                self.events.append({"key": key, "lowAt": lo[1], "low": lo[0], "doubledAt": ts, "price": px})
                self.low.pop(key, None)


def replay_zip(path: str, names: list[str]) -> dict:
    engines = {n: DirectionalEngine(variant(n), _fixed_lot_budget) for n in names}
    rows = {n: [] for n in names}
    batches, spent = 0, {n: 0.0 for n in names}
    doubles = _Doubles(next(iter(engines.values())).p.bands)
    index: dict[str, list] = {}
    minute_spot: dict[str, dict[str, float]] = {}
    with zipfile.ZipFile(path) as z, z.open("premium_tape.jsonl") as fh:
        for line in io.TextIOWrapper(fh, encoding="utf-8"):
            try:
                b = json.loads(line)
            except ValueError:
                continue
            ts = b.get("ts")
            if not ts:
                continue
            now = datetime.fromisoformat(ts)
            cs = b.get("contracts") or []
            batches += 1
            hm = ts[11:16]
            doubles.add(hm, ts, cs)
            for c in cs:
                sym = str(c.get("key", "")).split(":")[0]
                sp = float(c.get("spot") or 0)
                if sp > 0 and not c.get("archivedTickFallback") and "09:15" <= hm <= "15:30":
                    v = index.setdefault(sym, [sp, sp, sp, sp])     # open, high, low, last
                    v[1], v[2], v[3] = max(v[1], sp), min(v[2], sp), sp
                    m = minute_spot.setdefault(sym, {})
                    m.setdefault(hm, sp)
            for n, e in engines.items():
                t0 = time.perf_counter()
                rows[n] += e.observe(now, cs)
                spent[n] += time.perf_counter() - t0
    return {
        "batches": batches,
        "msPerBatch": {n: round(spent[n] / max(batches, 1) * 1000, 2) for n in names},
        "index": index,
        "minuteSpot": minute_spot,
        "doubles": doubles.events,
        "rows": rows,
    }


def main(argv: list[str]) -> None:
    names = list(VARIANTS)
    if "--variants" in argv:
        i = argv.index("--variants")
        names = argv[i + 1].split(",")
        argv = argv[:i] + argv[i + 2:]
    out_dir, zips = argv[0], argv[1:]
    os.makedirs(out_dir, exist_ok=True)
    for zp in zips:
        day = os.path.basename(zp).replace("radar-", "").replace(".zip", "")
        res = replay_zip(zp, names)
        with open(os.path.join(out_dir, f"{day}.json"), "w") as fh:
            json.dump(res, fh)
        print(day, res["batches"], res["msPerBatch"], {n: sum(1 for r in res["rows"][n] if r["status"] == "closed") for n in names}, flush=True)


if __name__ == "__main__":
    main(sys.argv[1:])
