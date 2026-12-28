"""Report for a Directional V2 replay (doc 10 "required reporting").

    python backend/scripts/directional_report.py REPLAY_DIR [--out report.md] [--in-sample-before 2026-12-01]

Per variant: CE / PE, NIFTY / SENSEX, open (entry < 09:45) / regular, expiry / non-expiry,
index day type, in-sample (before the split date) / out-of-sample, win rate, profit factor, net
after charges, expectancy, max drawdown, result without the 3 largest winners, missed doubles
(in-band options that doubled from a low: signalled? traded?), wrong-direction entries (index
went against the trade over the next 30 min), late entries (fill past half of the base -> peak).
"""

from __future__ import annotations

import glob
import json
import os
import sys
from collections import defaultdict
from datetime import date, datetime
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")
EXPIRY_WEEKDAY = {"NIFTY": 1, "SENSEX": 3}     # Tuesday, Thursday


def _hm_of(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, IST).strftime("%H:%M")


def _stats(trades: list[dict]) -> dict:
    pnl = [t["pnl"] for t in trades]
    wins = [x for x in pnl if x > 0]
    gl = -sum(x for x in pnl if x <= 0)
    eq = peak = dd = 0.0
    for x in pnl:
        eq += x
        peak = max(peak, eq)
        dd = max(dd, peak - eq)
    top = sorted(wins, reverse=True)
    return {
        "n": len(pnl),
        "win": round(len(wins) / len(pnl) * 100, 1) if pnl else None,
        "pf": round(sum(wins) / gl, 2) if gl > 0 else None,
        "net": round(sum(pnl)),
        "exp": round(sum(pnl) / len(pnl)) if pnl else None,
        "dd": round(dd),
        "noTop2": round(sum(pnl) - sum(top[:2])),
        "noTop3": round(sum(pnl) - sum(top[:3])),
    }


def _day_type(ix: list) -> str:
    o, _h, _l, last = ix
    mv = (last / o - 1.0) * 100.0
    return "up" if mv >= 0.5 else ("down" if mv <= -0.5 else "flat")


def load(replay_dir: str) -> tuple[dict, dict]:
    days = {}
    for f in sorted(glob.glob(os.path.join(replay_dir, "*.json"))):
        day = os.path.basename(f)[:10]
        days[day] = json.load(open(f))
    return days, {}


def trades_for(days: dict, v: str, split: str) -> list[dict]:
    out = []
    for day, d in days.items():
        rows = d["rows"].get(v, [])
        mspot = d.get("minuteSpot", {})
        for r in rows:
            if r.get("status") != "closed":
                continue
            sym, side = r["symbol"], r["side"]
            entry_hm = _hm_of(r["entryAt"])
            wd = date.fromisoformat(day).weekday()
            sp = mspot.get(sym, {})
            wrong = None
            mins = sorted(sp)
            at = [m for m in mins if m >= entry_hm]
            if at:
                h, m = map(int, at[0].split(":"))
                later = f"{(h * 60 + m + 30) // 60:02d}:{(h * 60 + m + 30) % 60:02d}"
                fut = [x for x in mins if x >= later]
                if fut:
                    mv = sp[fut[0]] / sp[at[0]] - 1.0
                    wrong = (mv < 0) if side == "CALL" else (mv > 0)
            peak = r["fill"] * (1 + r["mfePct"] / 100.0)
            base = r["basePrice"]
            late = (r["fill"] - base) / (peak - base) > 0.5 if peak > base else True
            consumed = (r["fill"] / base - 1.0) * 100.0 if base > 0 else None
            ix = d.get("index", {}).get(sym)
            out.append({
                "day": day, "pnl": r["pnlInr"], "side": side, "symbol": sym, "setup": r.get("setup"),
                "open": entry_hm < "09:45", "expiry": wd == EXPIRY_WEEKDAY.get(sym),
                "dayType": _day_type(ix) if ix else "?", "sample": "in" if day < split else "out",
                "wrong": wrong, "late": late, "key": r["key"], "entry": entry_hm, "consumed": consumed,
                "stopped": bool(r.get("exits")) and r["exits"][0]["reason"] == "stop",
            })
    return out


def missed(days: dict, v: str) -> dict:
    res = defaultdict(lambda: {"doubles": 0, "signalled": 0, "traded": 0})
    for day, d in days.items():
        rows = d["rows"].get(v, [])
        sig = defaultdict(list)
        ent = defaultdict(list)
        for r in rows:
            if r.get("status") == "signal":
                sig[r["key"]].append(r["confirmedAt"])
            elif r.get("status") == "entry":
                ent[r["key"]].append(datetime.fromisoformat(r["ts"]).timestamp())
        for e in d.get("doubles", []):
            side = e["key"].split(":")[1]
            lo = datetime.fromisoformat(e["lowAt"]).timestamp()
            hi = datetime.fromisoformat(e["doubledAt"]).timestamp()
            c = res[side]
            c["doubles"] += 1
            c["signalled"] += any(lo <= x <= hi for x in sig[e["key"]])
            c["traded"] += any(lo <= x <= hi for x in ent[e["key"]])
    return dict(res)


def _line(name: str, s: dict) -> str:
    def f(x, suf=""):
        return "—" if x is None else f"{x:,}{suf}" if isinstance(x, int) else f"{x}{suf}"

    return (f"| {name} | {s['n']} | {f(s['win'], '%')} | {f(s['pf'])} | {s['net']:+,} | "
            f"{f(s['exp'])} | {s['dd']:,} | {s['noTop2']:+,} | {s['noTop3']:+,} |")


HEAD = ("| slice | trades | win | PF | net Rs | per trade | max DD | without top 2 | without top 3 |\n"
        "|---|---|---|---|---|---|---|---|---|")


def report(replay_dir: str, split: str = "2026-12-01") -> str:
    days, _ = load(replay_dir)
    variants = sorted({v for d in days.values() for v in d["rows"]})
    lines = [f"# Directional V2 replay — {len(days)} sessions ({min(days)} to {max(days)})", "",
             f"In-sample: before {split}. Out-of-sample: {split} onward. Net is after Indian charges; "
             "exits: 25 % stop, half at +75 %, rest at 2x (stop to entry), flat 15:15; "
             "one trade at a time per side; fill on the batch after the signal.", ""]
    lines += ["## All variants", "", HEAD]
    allt = {v: trades_for(days, v, split) for v in variants}
    for v in variants:
        lines.append(_line(v, _stats(allt[v])))
    for v in variants:
        t = allt[v]
        lines += ["", f"## {v}", "", HEAD]
        slices = [
            ("in-sample (Nov)", lambda x: x["sample"] == "in"),
            ("out-of-sample (Dec)", lambda x: x["sample"] == "out"),
            ("CE", lambda x: x["side"] == "CALL"), ("PE", lambda x: x["side"] == "PUT"),
            ("CE out-of-sample", lambda x: x["side"] == "CALL" and x["sample"] == "out"),
            ("PE out-of-sample", lambda x: x["side"] == "PUT" and x["sample"] == "out"),
            ("NIFTY", lambda x: x["symbol"] == "NIFTY"), ("SENSEX", lambda x: x["symbol"] == "SENSEX"),
            ("open (< 09:45)", lambda x: x["open"]), ("regular", lambda x: not x["open"]),
            ("expiry", lambda x: x["expiry"]), ("non-expiry", lambda x: not x["expiry"]),
            ("day up", lambda x: x["dayType"] == "up"), ("day down", lambda x: x["dayType"] == "down"),
            ("day flat", lambda x: x["dayType"] == "flat"),
        ]
        for setup in sorted({x["setup"] for x in t}):
            slices.append((f"setup {setup}", lambda x, s=setup: x["setup"] == s))
        for name, pred in slices:
            sub = [x for x in t if pred(x)]
            if sub:
                lines.append(_line(name, _stats(sub)))
        known = [x for x in t if x["wrong"] is not None]
        wrong = sum(1 for x in known if x["wrong"])
        late = sum(1 for x in t if x["late"])
        cons = sorted(x["consumed"] for x in t if x["consumed"] is not None)
        flips = [x for x in t if x["setup"] in ("reversal", "failed_breakout")]
        false_flips = sum(1 for x in flips if x["stopped"])
        lines += ["", f"- wrong-direction entries (index against over the next 30 min): {wrong} of {len(known)}"
                  + (f" ({wrong / len(known) * 100:.0f} %)" if known else ""),
                  f"- late entries (fill past half of base -> later peak): {late} of {len(t)}"
                  + (f" ({late / len(t) * 100:.0f} %)" if t else ""),
                  f"- premium already used before the fill (fill vs base low): median "
                  + (f"{cons[len(cons) // 2]:.1f} %, worst {cons[-1]:.1f} %" if cons else "—"),
                  f"- false reversals (reversal / failed-breakout trades stopped out): {false_flips} of {len(flips)}"]
        for side, m in sorted(missed(days, v).items()):
            lines.append(f"- {side} in-band doubles: {m['doubles']}; signalled before the double: "
                         f"{m['signalled']}; traded: {m['traded']}")
    return "\n".join(lines) + "\n"


def main(argv: list[str]) -> None:
    out, split = None, "2026-12-01"
    if "--out" in argv:
        i = argv.index("--out")
        out = argv[i + 1]
        argv = argv[:i] + argv[i + 2:]
    if "--in-sample-before" in argv:
        i = argv.index("--in-sample-before")
        split = argv[i + 1]
        argv = argv[:i] + argv[i + 2:]
    text = report(argv[0], split)
    if out:
        with open(out, "w") as fh:
            fh.write(text)
    print(text)


if __name__ == "__main__":
    main(sys.argv[1:])
