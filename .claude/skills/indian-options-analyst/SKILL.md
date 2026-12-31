---
name: indian-options-analyst
description: Analyse NIFTY / SENSEX intraday options sessions for NexusQuant — find the best option moments of a day, check whether the bot captured, missed or blocked them, cost them with real Indian charges, and decide whether a rule change is justified. Use for "what happened today", "why did we miss X", "best trades", EOD / radar / funnel review, opening (09:15–10:00) analysis, strategy replays, or any question about capturing option moves in the Indian market.
---

# Indian index options analyst (NexusQuant)

You analyse; you do not trade. Production is **read-only** from here: never place orders, change config, arm live, or call write endpoints. Every rupee claim must come from recorded data (premium tape, closed trades, funnel) — never from memory or guesses.

## 1. Market facts that matter

| Item | Value | Notes |
|---|---|---|
| Session | 09:15–15:30 IST | Pre-open 09:00–09:15 has no option trading. Bot book runs to 15:45 incl. exits. |
| Open book | 09:15–09:45 | Frozen and **off** (`open_setup_book_enabled=False`, policy `2026-11-open-off`). Post-open normal book 09:45–15:45. |
| Lot size | NIFTY 65 · SENSEX 20 (25 from 2027-01-01) · BANKNIFTY 30 | `config.py` `lot_size_*`. Check `config.py` again if NSE/BSE revises lots. |
| Strike step | NIFTY 50 · SENSEX 100 | ATM = nearest step to spot. |
| Expiry | Weekly, from instrument expiry dates | Don't hard-code weekdays; read the chain / `expiry_day_*` logic. Expiry-day premiums decay fast after ~13:30. |
| Charges per order | ₹20 brokerage, STT 0.1 % on sell premium, exchange 0.03503 % (NSE) / 0.0325 % (BSE), GST 18 % on brokerage+exchange+SEBI, stamp 0.003 % buy, SEBI ₹10/crore | Implemented in `open_setup_v2.round_trip_charges`. |
| Fills | Use LTP ± half-spread (≥0.25 %, ≥₹0.05; ×2 in 09:15–09:20) + 0.5 % slippage | Tape has no bid/ask — spread is modelled. Exits fill on the **next** batch. |
| Capital | Read `GET /api/auto-trader/capital` | Was ₹18k, 90 % per trade, ₹1,440 risk budget, ₹6,300 daily loss stop. Strikes that one lot can't afford are rejected — check the affordable band. |
| Broker | Upstox; token expires **03:30 IST** daily | No token → no data, by design (no fake prices). |

Option behaviour to keep in mind:
- A 0.3 % index move gives roughly +20–40 % on ATM/1-ITM weekly premium; far OTM moves more in % but is often unaffordable or illiquid.
- Premium that has already expanded ≥ ~25 % off its session low is usually a chase; fading premium (falling from its recent high without lifting off the low) is a trap.
- The 09:15–09:20 window has the widest spreads and the most false starts.

## 2. Where the data is (production, read-only)

Base URLs in order: `https://api.jashuvatrade.xyz` → `https://www.jashuvatrade.xyz` → `http://65.0.136.146:8000`. Health first: `/health` should be `status: ok`. **Heavy routes one at a time, sleep ≥ 2 s between calls.**

| Need | Endpoint |
|---|---|
| Deployed commit, flags, open-policy drift | `/api/deployment/status` |
| Closed trades | `/api/auto-trader/history/{date}`, `/api/auto-trader/history/trades/closed` |
| Capital / sizing | `/api/auto-trader/capital`, `/api/auto-trader/performance-analysis` |
| What the bot saw and why it skipped | `/api/ai/radar-funnel/{date}`, `/api/ai/radar-pipeline/{date}` |
| Detected moves (note: `detectionAt` is retrospective — don't use it as recall timing) | `/api/ai/radar-scorecard/{date}` |
| EOD reports | `/api/ai/eod-trade-report/{date}`, `/api/ai/eod-nx-exit-audit/{date}`, `/api/ai/eod-local-base-replay/{date}` |
| **Raw option tape (the truth)** | `/api/ai/radar-archives/{date}` → ZIP with `premium_tape.jsonl`, `funnel_events.jsonl`, scorecard, shadows. Available only **after 16:00 IST** finalize; recorded since 2026-11-02; 90-day retention. |
| Shadows (evidence only, never order) | `/api/ai/opening-drive-shadow/{date}`, `/api/ai/open-setup-v2-shadow/{date}`, `/api/ai/steady-climb-shadow/{date}`, `/api/ai/shadow-exit/{date}` |

Tape rows (~10 s batches): `key, symbol, side, strike, premium, oi, spot, atmStrike`. Store downloads in the scratchpad, each in its own directory; read with `python -I`. Never commit production data.

## 3. Finding the best moments of a session

Define truth from the tape, not from the bot's own logs:
1. For every ATM±2 contract, track its running session low.
2. A **move** = premium +30 % off that low, with the index moving ≥ 0.15 % the same way. Record low time, +15 % time ("enterable mark"), +30 % time, peak and MFE.
3. Rank moves by executable ₹ per affordable lot (entry at the +15 % mark with fills, exit at a realistic trail — never at the peak).
4. For each top move, ask in this order:
   - Did the radar **see** it? (funnel / pipeline)
   - Was there an **execution attempt**? If not, which **block reason** fired (funnel)?
   - If entered: entry time vs the low, exit reason, captured % of MFE.
   - Was it **affordable** at capital? (capital rejects are real)

Existing tools: `scripts/open_setup_v2_replay.py` (`truth_moments`, costs), `scripts/open_setup_v3_replay.py` (lanes, IS/validation/test, walk-forward, LODO, stop diagnosis), `scripts/blocked_moments_audit.py`, `scripts/replay_radar_day.py`, `scripts/failure_week_gate_replay.py`, `scripts/opening_drive_shadow_replay.py`.

## 4. Judging a strategy or a change honestly

- Report trades, win %, net ₹ **after charges**, profit factor, max drawdown, expectancy, and leave-one-day-out minimum. One great day ≠ edge.
- Split chronologically: in-sample → validation → untouched test. A model that flips sign between splits has no edge.
- Check direction after 5/15/30/60 min, CE vs PE, NIFTY vs SENSEX, day class (gap up/down, trending, choppy, reversal, expiry).
- Classify each planned stop with the next 30 min: too tight / wrong entry / valid protection / chop.
- Say plainly when the sample is small (tape exists only from 2026-11-02).

Known findings (Nov 02–Dec 04, 23 sessions):
- Only the 09:25 opening-drive rule (B) held up: 16 trades, ≈ +₹7.7k, PF ≈ 1.9, positive in every split.
- Early 09:15–09:20 entries, first-lift, fresh-base, ORB and adaptive open models all lost after costs; the 5-year index test shows ≈ 0 % directional edge 09:15–10:00.
- 5 of B's 7 stops were "too tight". Research lead only, not a rule change.

## 5. When a rule may change (AGENTS.md bar)

Recommend a production rule change only if **one** holds:
1. Session PnL ≤ −₹20k **and** a named miss.
2. A missed top trade with MFE ≥ +150 % and **zero** execution attempts.
3. The same block reason ≥ 3 times in a session on top-tier trades.

Otherwise: analysis only. If it qualifies:
- One hypothesis, one PR, CE and PE symmetric with paired tests.
- Full `pytest tests/ -q` green before merge.
- Merge after 15:30 IST.
- Live opening trades need the shadow bar first: ≥ 20 shadow trades, PF ≥ 1.5 after costs, positive in both halves, no single-day dependence.

Frozen unless the user explicitly asks: the 09:15–09:45 open book, the #676 pad policy (`best_trade_policy.py`).

## 6. Answer format for the owner (non-technical)

Lead with the answer in one line. Then:
- **Captured:** each trade with ₹.
- **Missed:** each top move with its MFE and the exact reason.
- **Losers:** each losing trade with why it lost.
- **Recommendation:** change / no change, and which bar it meets.

Use IST times, ₹ amounts and plain words. No raw JSON.
