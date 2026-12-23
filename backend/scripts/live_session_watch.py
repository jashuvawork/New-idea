"""NexusQuant full-session watcher (read-only GETs). Prints one line per event worth acting on.
State persists in state-<date>.json so a re-armed run continues where the last stopped."""
import json, os, subprocess, sys, time
from datetime import datetime, timedelta, timezone

IST = timezone(timedelta(hours=5, minutes=30))
BASE = ["https://www.jashuvatrade.xyz", "http://65.0.136.146:8000"]
LOT = {"NIFTY": 65, "SENSEX": 20}
STEP = {"NIFTY": 50, "SENSEX": 100}
MAX_LOT_INR = 17000 * 1.02          # per-trade cap (85% of the ₹20k book) + risk tolerance
MIN_PREM = 18.0
DIR = os.path.dirname(os.path.abspath(__file__))

def now(): return datetime.now(IST)
def hm(t=None): return (t or now()).strftime("%H:%M")
def say(msg): print(f"[{hm()}] {msg}", flush=True)

def get(path, timeout=25):
    for b in BASE:
        try:
            r = subprocess.run(["curl", "-s", "--max-time", str(timeout), b + path], capture_output=True, timeout=timeout + 5)
            if r.returncode == 0 and r.stdout: return json.loads(r.stdout)
        except Exception: pass
    return None

def charges(buy, sell, qty):
    b, s = buy * qty, sell * qty; txn = 0.00035 * (b + s)
    return 40 + 0.001 * s + txn + 0.18 * (40 + txn) + 0.00003 * b

def ctr(sym, side, k): return f"{sym} {int(k)} {'CE' if str(side).upper().startswith('C') else 'PE'}"

today = now().strftime("%Y-%m-%d")
SF = os.path.join(DIR, f"state-{today}.json")
st = json.load(open(SF)) if os.path.exists(SF) else {"low": {}, "high": {}, "moveSaid": {}, "open": {}, "closedSeen": [], "health": "ok", "broker": "ok", "session": [], "token": None}
def save():
    tmp = SF + ".tmp"; json.dump(st, open(tmp, "w")); os.replace(tmp, SF)

tick = 0
while True:
    t = now(); m = t.hour * 60 + t.minute
    if m >= 15 * 60 + 36:
        say("SESSION WATCH DONE for today"); save(); break
    # 1. health
    h = get("/health", 15)
    hs = "down" if not h else ("ok" if h.get("status") == "ok" and (h.get("loopWatchdog") or {}).get("lastBeatAgeSeconds", 0) < 20 else f"bad status={h.get('status')} beat={(h.get('loopWatchdog') or {}).get('lastBeatAgeSeconds')}s")
    if hs != st["health"]:
        say(("ALERT backend " + hs) if hs != "ok" else "backend OK again"); st["health"] = hs
    if hs == "down": save(); time.sleep(30); tick += 1; continue
    # 2. token (every 10 min)
    if tick % 20 == 0:
        u = get("/api/upstox/status", 15) or {}
        ok = bool(u.get("validToday")) and not u.get("expired")
        if ok != st["token"]:
            say("Upstox token valid" if ok else "ALERT Upstox token NOT valid — login needed at /api/upstox/login-url"); st["token"] = ok
    # 3. open trades, session blocks
    s = get("/api/auto-trader/status", 25)
    if s:
        if not s.get("running") or not s.get("autoTradingEnabled") or not s.get("liveTradingEnabled"):
            key = f"run={s.get('running')} auto={s.get('autoTradingEnabled')} live={s.get('liveTradingEnabled')}"
            if st.get("runflags") != key: say(f"NOTE trader flags changed: {key}"); st["runflags"] = key
        cur = {}
        for tr in s.get("openPaperTrades") or []:
            tid = str(tr.get("id")); sym = tr.get("symbol"); q = int(tr.get("lots") or 1) * LOT.get(sym, 1)
            e = float(tr.get("entryPremium") or 0); c = float(tr.get("currentPremium") or e)
            net = (c - e) * q - charges(e, c, q)
            o = st["open"].get(tid) or {"best": -1e9, "green": False, "giveback": False, "label": f"{ctr(sym, tr.get('side'), tr.get('strike'))} x{tr.get('lots')} @{e:.2f}"}
            if tid not in st["open"]:
                say(f"ENTRY {o['label']} (₹{e*q:,.0f}) opened {str(tr.get('openedAt'))[11:16]}")
            o["best"] = max(o["best"], net)
            if net >= 500 and not o["green"]:
                o["green"] = True; say(f"GREEN {o['label']} now {c:.2f}, +₹{net:,.0f} after charges")
            if o["green"] and not o["giveback"] and c <= e:
                o["giveback"] = True; say(f"GIVE-BACK {o['label']} was +₹{o['best']:,.0f}, now {c:.2f} (₹{net:,.0f})")
            cur[tid] = o
        gone = [k for k in st["open"] if k not in cur]
        st["open"] = cur
        sess = sorted({f"{x.get('reason')}" for x in (s.get("skipped") or []) if x.get("symbol") == "SESSION" and m >= 10 * 60})
        if sess != st["session"]:
            say("SESSION BLOCK now: " + (", ".join(sess) if sess else "none")); st["session"] = sess
        # 4. exits
        if gone or tick % 10 == 0:
            cl = get("/api/auto-trader/history/trades/closed?limit=40", 30) or {}
            for tr in cl.get("trades") or []:
                if str(tr.get("openedAt"))[:10] != today or str(tr.get("id")) in st["closedSeen"]: continue
                st["closedSeen"].append(str(tr.get("id")))
                sym = tr.get("symbol"); q = int(tr.get("lots") or 1) * LOT.get(sym, 1)
                e = float(tr.get("entryPremium") or 0); x = float(tr.get("currentPremium") or 0); pk = float(tr.get("maxLtp") or e)
                say(f"EXIT {ctr(sym, tr.get('side'), tr.get('strike'))} x{tr.get('lots')} {str(tr.get('openedAt'))[11:16]}→{str(tr.get('closedAt'))[11:16]} "
                    f"{e:.2f}→{x:.2f} peak {pk:.2f} (best +₹{(pk-e)*q-charges(e,pk,q):,.0f}) | P&L ₹{(x-e)*q-charges(e,x,q):,.0f} after charges | {tr.get('exitReason')}")
    # 5. broker vs bot (every 2 min)
    if tick % 4 == 0:
        ov = get("/api/upstox-trading/overview", 30)
        if ov:
            rc = ov.get("reconciliation") or {}
            bs = "ok" if rc.get("safe", True) and not rc.get("untrackedBrokerInstrumentKeys") and not rc.get("missingBrokerInstrumentKeys") else \
                 f"MISMATCH untracked={rc.get('untrackedBrokerInstrumentKeys')} missing={rc.get('missingBrokerInstrumentKeys')}"
            if bs != st["broker"]:
                say(("ALERT broker and bot disagree: " + bs) if bs != "ok" else "broker and bot agree again"); st["broker"] = bs
    # 6. moves the system is not taking (every 60 s, 09:20–15:05 track, report 10:00–15:05)
    if tick % 2 == 0 and 9 * 60 + 20 <= m <= 15 * 60 + 5:
        snap = get("/api/market/snapshots/cached", 30) or {}
        held = {(st["open"][k]["label"].split()[0], st["open"][k]["label"].split()[2]) for k in st["open"]}
        best = {}
        for sym, sn in (snap.get("snapshots") or {}).items():
            if sym not in LOT or not sn.get("atmStrike"): continue
            atm = float(sn["atmStrike"])
            for row in sn.get("heatmap") or []:
                k = float(row.get("strike") or 0)
                if abs(k - atm) > 4 * STEP[sym]: continue
                for sd, fld in (("CE", "callLtp"), ("PE", "putLtp")):
                    p = row.get(fld)
                    if not p or p <= 0: continue
                    key = f"{sym}:{sd}:{int(k)}"
                    st["low"][key] = min(st["low"].get(key, p), p); st["high"][key] = max(st["high"].get(key, p), p)
                    lo = st["low"][key]
                    if m < 10 * 60 or lo < MIN_PREM or p * LOT[sym] > MAX_LOT_INR or (sym, sd) in held: continue
                    lift = p / lo - 1
                    if lift >= 0.5 and p >= 0.9 * st["high"][key] and lift > best.get((sym, sd), ("", 0, 0, 0))[1]:
                        best[(sym, sd)] = (key, lift, lo, p)
        for (sym, sd), (key, lift, lo, p) in best.items():
            said = st["moveSaid"].get(f"{sym}:{sd}") or {"t": 0, "step": 0}
            step = int(lift / 0.5)
            if time.time() - said["t"] >= 1200 or step > said["step"]:
                te = (snap["snapshots"][sym].get("topExplosion") or {})
                radar = f" | radar top: {te.get('key') or te.get('strike')} {te.get('grade') or te.get('tier') or ''} score {te.get('score') or te.get('explosionScore') or ''}" if te else ""
                say(f"MOVE NOT TAKEN {key.replace(':', ' ')} {lo:.2f}→{p:.2f} (+{lift*100:.0f}% off its post-09:20 low), no position{radar}")
                st["moveSaid"][f"{sym}:{sd}"] = {"t": time.time(), "step": step}
    save(); tick += 1; time.sleep(30)
