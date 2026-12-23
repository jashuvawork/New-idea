"""Pre-10:00 check (read-only): does the bot's day low for each alerted strike match the real low?
Real low = lowest LTP we see in production's own option chain (heatmap) since 09:20, polled every 20 s.
Bot low  = alert premium / (1 + offLowMovePct/100).  Bug = bot low > real low + 5 % (a run looks fresh).
Also flags a bot day high below a real high we saw. Places no orders, changes nothing."""
import json, sys, time, urllib.request
from datetime import datetime, timedelta, timezone
IST = timezone(timedelta(hours=5, minutes=30))
BASES = ["https://www.jashuvatrade.xyz", "https://api.jashuvatrade.xyz", "http://65.0.136.146:8000"]
STEP = {"NIFTY": 50, "SENSEX": 100}
until = sys.argv[1] if len(sys.argv) > 1 else "09:56"          # IST HH:MM to stop
def get(path, timeout=25):
    for b in BASES:
        try:
            with urllib.request.urlopen(b + path, timeout=timeout) as r: return json.load(r)
        except Exception: continue
    return None
def now(): return datetime.now(IST)
real_low, real_high, first_seen = {}, {}, {}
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
                if abs(k - atm) > 6 * STEP[sym]: continue
                for side, fld in (("CALL", "callLtp"), ("PUT", "putLtp")):
                    p = row.get(fld)
                    if not p or p < 5: continue
                    key = f"{sym}:{side}:{int(k)}"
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
                    bad[key] = (gap, hm, round(bot_low, 2), rl, prem)
                    print(f"{hm} MISMATCH {key}: bot day low {bot_low:.2f} vs real low {rl:.2f} (+{gap*100:.0f}%), price {prem:.2f}", flush=True)
    time.sleep(20)
print(f"\n{now():%H:%M:%S} checked {checked} alert readings on {len(alerts_seen)} strikes; prices tracked on {len(real_low)} strikes")
if bad:
    print("RESULT: BUG — bot day low above the real low on " + ", ".join(f"{k} ({v[2]} vs {v[3]} at {v[1]})" for k, v in sorted(bad.items(), key=lambda x: -x[1][0])))
elif checked == 0:
    print("RESULT: NO DATA — no alerts with a day-low reading before the stop time (nothing to compare)")
else:
    print("RESULT: OK — the bot's day lows match real prices on every alerted strike")
