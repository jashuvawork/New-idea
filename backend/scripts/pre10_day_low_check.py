"""Pre-10:00 check (read-only): does the bot's day low for each alerted strike match the real low?
Real low = lowest LTP we see in production's own option chain (heatmap) since 09:20, polled every 20 s.
Bot low  = alert premium / (1 + offLowMovePct/100).  Bug = bot low > real low + 5 % (a run looks fresh).
Each mismatch is split by where the strike was when its real low printed:
  scanned  = ATM/ITM or 1 step OTM then (the bot was watching it) -> a real BUG;
  late-join = 2+ steps OTM then (the scan skipped it). Expected by design when the day-low
              tracking flag is off (PR #1133, 2nd arg "late_join_expected=yes"); a BUG otherwise.
Places no orders, changes nothing."""
import json, sys, time, urllib.request
from datetime import datetime, timedelta, timezone
IST = timezone(timedelta(hours=5, minutes=30))
BASES = ["https://www.jashuvatrade.xyz", "https://api.jashuvatrade.xyz", "http://65.0.136.146:8000"]
STEP = {"NIFTY": 50, "SENSEX": 100}
until = sys.argv[1] if len(sys.argv) > 1 else "09:56"          # IST HH:MM to stop
late_ok = any(a.lower() == "late_join_expected=yes" for a in sys.argv[2:])
def get(path, timeout=25):
    for b in BASES:
        try:
            with urllib.request.urlopen(b + path, timeout=timeout) as r: return json.load(r)
        except Exception: continue
    return None
def now(): return datetime.now(IST)
real_low, real_high, first_seen, otm_at_low = {}, {}, {}, {}
checked, bad, alerts_seen = 0, {}, set()
h = get("/health", 15) or {}; st = get("/api/deployment/status", 25) or {}
print(f"{now():%H:%M:%S} health {h.get('status')} | commit {st.get('commit')} | live {((st.get('flags') or {}).get('enableLiveTrading'))}", flush=True)
while now().strftime("%H:%M") < until:
    snap = get("/api/market/snapshots/cached", 30) or {}
    t = now(); hm = t.strftime("%H:%M")
    for sym, sn in (snap.get("snapshots") or {}).items():
        if sym not in STEP or not sn.get("atmStrike"): continue
        atm = float(sn["atmStrike"])
        if hm >= "09:20":
            for row in sn.get("heatmap") or []:
                k = float(row.get("strike") or 0)
                if abs(k - atm) > 12 * STEP[sym]: continue
                for side, fld in (("CALL", "callLtp"), ("PUT", "putLtp")):
                    p = row.get(fld)
                    if not p or p < 5: continue
                    key = f"{sym}:{side}:{int(k)}"
                    if p < real_low.get(key, 1e18):
                        steps = (k - atm) / STEP[sym] if side == "CALL" else (atm - k) / STEP[sym]
                        otm_at_low[key] = steps
                    real_low[key] = min(real_low.get(key, p), p); real_high[key] = max(real_high.get(key, p), p)
                    first_seen.setdefault(key, t)
        alerts = list(sn.get("explosionAlerts") or [])
        if sn.get("topExplosion"): alerts.append(sn["topExplosion"])
        for a in alerts:
            try:
                side = str(a.get("side") or "").upper().replace("CE", "CALL").replace("PE", "PUT")
                key = f"{sym}:{side}:{int(float(a.get('strike')))}"; prem = float(a.get("premium") or 0)
                off = a.get("offLowMovePct")
            except Exception: continue
            if off is None or prem <= 0 or key not in real_low: continue
            if (t - first_seen[key]).total_seconds() < 300: continue          # need 5 min of our own prices first
            alerts_seen.add(key); checked += 1
            bot_low = prem / (1 + float(off) / 100)
            rl = real_low[key]
            if bot_low > rl * 1.05 + 0.5:
                gap = bot_low / rl - 1
                if gap > bad.get(key, (0,))[0]:
                    steps = otm_at_low.get(key, 0)
                    kind = "late-join" if steps >= 2 else "scanned"
                    bad[key] = (gap, hm, round(bot_low, 2), rl, prem, kind, steps)
                    print(f"{hm} MISMATCH {key}: bot day low {bot_low:.2f} vs real low {rl:.2f} (+{gap*100:.0f}%), price {prem:.2f} | {kind} ({steps:+.0f} steps OTM at its low)", flush=True)
    time.sleep(20)
print(f"\n{now():%H:%M:%S} checked {checked} alert readings on {len(alerts_seen)} strikes; prices tracked on {len(real_low)} strikes")
def fmt(items): return ", ".join(f"{k} ({v[2]} vs {v[3]} at {v[1]})" for k, v in sorted(items, key=lambda x: -x[1][0]))
real_bugs = [(k, v) for k, v in bad.items() if v[5] == "scanned" or not late_ok]
by_design = [(k, v) for k, v in bad.items() if v[5] == "late-join" and late_ok]
if real_bugs:
    print("RESULT: BUG — bot day low above the real low on " + fmt(real_bugs) + (f" | by design (late-join, #1133): {fmt(by_design)}" if by_design else ""))
elif checked == 0:
    print("RESULT: NO DATA — no alerts with a day-low reading before the stop time (nothing to compare)")
elif by_design:
    print(f"RESULT: OK — day lows match on every strike the bot was watching; {len(by_design)} late-joined strike(s) keep a higher low by design (#1133): " + fmt(by_design))
else:
    print("RESULT: OK — the bot's day lows match real prices on every alerted strike")
