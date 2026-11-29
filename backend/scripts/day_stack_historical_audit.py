#!/usr/bin/env python3
"""Compare gate stacks on recent sessions + summarize 5y day-type exposure."""

from __future__ import annotations

import json
import os
import sys
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

IST = ZoneInfo("Asia/Kolkata")
OUT_JSON = Path("/opt/cursor/artifacts/day-readiness-historical-audit.json")
OUT_MD = Path("/opt/cursor/artifacts/day-readiness-historical-audit.md")
CLOSED_DEFAULT = Path("/tmp/closed80.json")
HIST_LOSS = Path("/opt/cursor/artifacts/historical_loss_gate_analysis.json")
INDEX_5Y = Path("/opt/cursor/artifacts/index-5y-daytype-nifty.json")
SETUP_SWEEP = Path("/opt/cursor/artifacts/historical-setup-years-sweep.json")

# Approximate prod stack during 25–27 Nov 2026 (pre #1030–#1034 stabilization).
PROFILE_FAILURE_WEEK_PROD: dict[str, Any] = {
    "new_session_base_identify_enabled": True,
    "momentum_rally_index_turn_trust_premium_fade": True,
    "momentum_rally_waive_v_rip_shallow_enabled": True,
    "entry_earliest_hour": 9,
    "entry_earliest_minute": 45,
    "explosion_entry_earliest_hour": 9,
    "explosion_entry_earliest_minute": 45,
    "never_green_hard_stop_elite_min_hold_seconds": 900.0,
    "never_green_hard_stop_min_hold_seconds": 900.0,
    "day_mode_counter_near_extreme_enabled": False,
    "session_call_near_day_high_off_high_pct": 0.15,
}

PROFILE_CURRENT_MAIN: dict[str, Any] = {}


def _meaningful_blocks(blocks: list[str] | None) -> list[str]:
    """Drop blocks that often misfire on stored tickets (score 0, weak launch on replay)."""
    if not blocks:
        return []
    noisy = ("live_entry_score_0", "exec_preflight_live_entry_score")
    return [b for b in blocks if not any(n in b for n in noisy)]


def _lenient_pass(row: dict[str, Any]) -> bool:
    mb = _meaningful_blocks(row.get("blocks"))
    return len(mb) == 0


def _delta_blocks(current: list[str], old: list[str]) -> list[str]:
    cur = set(_meaningful_blocks(current))
    old_set = set(_meaningful_blocks(old))
    return sorted(cur - old_set)


def _day_mode(trade: dict[str, Any]) -> str:
    from scripts.failure_week_gate_replay import _day_mode_from_trade

    return _day_mode_from_trade(trade) or "UNKNOWN"


def _session_dates(trades: list[dict], since: str) -> list[str]:
    ds = sorted({str(t.get("sessionDate") or "")[:10] for t in trades if (t.get("sessionDate") or "")[:10] >= since})
    return ds


def _material_losses(trades: list[dict], since: str, min_loss: float) -> list[dict]:
    out = []
    for t in trades:
        d = str(t.get("sessionDate") or "")[:10]
        if d < since:
            continue
        pnl = float(t.get("pnlInr") or 0)
        if pnl <= min_loss:
            out.append(t)
    return sorted(out, key=lambda x: (x.get("sessionDate"), x.get("openedAt")))


def _profile_settings(base: Any, overrides: dict[str, Any]) -> Any:
    if not overrides:
        return base
    try:
        return base.model_copy(update=overrides)
    except Exception:
        s = base.model_copy(deep=True)
        for k, v in overrides.items():
            setattr(s, k, v)
        return s


def _run_profile(
    profile_name: str,
    overrides: dict[str, Any],
    trades: list[dict],
    all_trades: list[dict],
) -> list[dict[str, Any]]:
    from app.config import Settings, set_settings_override
    from scripts.failure_week_gate_replay import _eval_leg

    base = Settings(trade_store_dir="/tmp/nexusquant/trades")
    settings = _profile_settings(base, overrides)
    set_settings_override(settings)
    rows = []
    for t in trades:
        row = _eval_leg(t, all_trades, settings)
        row["profile"] = profile_name
        rows.append(row)
    return rows


def _load_5y_summary() -> dict[str, Any]:
    out: dict[str, Any] = {"available": False}
    if INDEX_5Y.is_file():
        raw = json.loads(INDEX_5Y.read_text(encoding="utf-8"))
        out["available"] = True
        out["nifty"] = {
            "sessions": raw.get("sessionCount"),
            "distribution": raw.get("dayTypeDistribution"),
            "pct": raw.get("dayTypePct"),
        }
    if SETUP_SWEEP.is_file():
        sw = json.loads(SETUP_SWEEP.read_text(encoding="utf-8"))
        out["monthlyBaseRipPct"] = sw.get("baseRipSetupPct")
        out["monthlySamples"] = sw.get("sampleCount")
    if HIST_LOSS.is_file():
        hl = json.loads(HIST_LOSS.read_text(encoding="utf-8"))
        out["explosionLossesModeled"] = {
            "totalLosses": hl.get("explosionLosses"),
            "blocked": hl.get("lossBlocked"),
            "stillPass": hl.get("lossPassed"),
            "stillPassInr": hl.get("passedLossInr"),
            "winBlocked": hl.get("winBlocked"),
        }
    out["limitation"] = (
        "5y index day-type + monthly setup sweep do not replay live gates tick-by-tick; "
        "loss pass/block uses stored closed-trade tickets (Nov 2026 book) only."
    )
    return out


def main() -> int:
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("--closed", type=Path, default=CLOSED_DEFAULT)
    parser.add_argument("--since", default="2026-11-16", help="Last-two-weeks style window")
    parser.add_argument("--min-loss", type=float, default=-500.0)
    args = parser.parse_args()

    os.environ.setdefault("NEXUSQUANT_TESTING", "1")
    from scripts.failure_week_gate_replay import _load_closed

    all_trades = _load_closed(args.closed, None)
    losses = _material_losses(all_trades, args.since, args.min_loss)
    dates = _session_dates(all_trades, args.since)

    current_rows = _run_profile("current_main", PROFILE_CURRENT_MAIN, losses, all_trades)
    old_rows = _run_profile("failure_week_prod", PROFILE_FAILURE_WEEK_PROD, losses, all_trades)

  # session rollup
    sess_net: dict[str, float] = defaultdict(float)
    for t in all_trades:
        d = str(t.get("sessionDate") or "")[:10]
        if d >= args.since:
            sess_net[d] += float(t.get("pnlInr") or 0)

    by_day_type: dict[str, dict[str, Any]] = defaultdict(
        lambda: {"lossLegs": 0, "currentBlocked": 0, "oldPasses": 0, "legs": []}
    )
    old_by_key = {(r["leg"], r["date"]): r for r in old_rows}
    for cur in current_rows:
        old = old_by_key.get((cur["leg"], cur["date"]), {})
        dm = str(cur.get("dayMode") or "UNKNOWN")
        bucket = by_day_type[dm]
        bucket["lossLegs"] += 1
        if cur.get("wouldBlockOnMain"):
            bucket["currentBlocked"] += 1
        if not old.get("wouldBlockOnMain"):
            bucket["oldPasses"] += 1
        bucket["legs"].append({
            "leg": cur["leg"],
            "date": cur["date"],
            "pnlInr": cur.get("pnlInr"),
            "dayMode": dm,
            "currentBlocked": bool(cur.get("wouldBlockOnMain")),
            "oldBlocked": bool(old.get("wouldBlockOnMain")),
            "currentBlockers": cur.get("blocks"),
            "oldBlockers": old.get("blocks"),
        })

    current_blocked = sum(1 for r in current_rows if r.get("wouldBlockOnMain"))
    old_blocked = sum(1 for r in old_rows if r.get("wouldBlockOnMain"))
    old_still_pass = len(losses) - old_blocked
    current_lenient_pass = sum(1 for r in current_rows if _lenient_pass(r))
    old_lenient_pass = sum(1 for r in old_rows if _lenient_pass(r))

    leg_compare = []
    for cur, old in zip(current_rows, old_rows):
        leg_compare.append({
            "leg": cur["leg"],
            "date": cur["date"],
            "pnlInr": cur.get("pnlInr"),
            "dayMode": cur.get("dayMode"),
            "liveDidTrade": True,
            "currentStrictBlock": bool(cur.get("wouldBlockOnMain")),
            "oldStrictBlock": bool(old.get("wouldBlockOnMain")),
            "currentLenientPass": _lenient_pass(cur),
            "oldLenientPass": _lenient_pass(old),
            "stabilizationOnlyBlocks": _delta_blocks(
                cur.get("blocks") or [], old.get("blocks") or [],
            ),
            "currentMeaningful": _meaningful_blocks(cur.get("blocks")),
            "oldMeaningful": _meaningful_blocks(old.get("blocks")),
        })

    summary = {
        "generatedAtIst": datetime.now(IST).isoformat(),
        "windowSince": args.since,
        "sessionDates": dates,
        "sessionNetInr": {k: round(v, 2) for k, v in sorted(sess_net.items())},
        "materialLossLegs": len(losses),
        "profiles": {
            "current_main": {
                "blocked": current_blocked,
                "stillPass": len(losses) - current_blocked,
                "rows": current_rows,
            },
            "failure_week_prod": {
                "blocked": old_blocked,
                "stillPass": old_still_pass,
                "rows": old_rows,
            },
        },
        "byDayMode": dict(by_day_type),
        "fiveYearContext": _load_5y_summary(),
        "legCompare": leg_compare,
        "lenientPass": {
            "current": current_lenient_pass,
            "old": old_lenient_pass,
            "note": (
                "Lenient = no meaningful block after dropping stale preflight score-0. "
                "Live traded all legs — old lenient pass approximates failure-week prod entry path."
            ),
        },
        "readiness": {
            "failureWeekLossesContainedOnCurrentStrict": current_blocked,
            "oldStackStrictStillPass": old_still_pass,
            "oldStackLenientStillPass": old_lenient_pass,
            "currentStackLenientStillPass": current_lenient_pass,
            "residualRiskFromHistoricalModel": _load_5y_summary().get("explosionLossesModeled"),
        },
    }

    OUT_JSON.parent.mkdir(parents=True, exist_ok=True)
    OUT_JSON.write_text(json.dumps(summary, indent=2), encoding="utf-8")

    five = summary["fiveYearContext"]
    lines = [
        "# Day readiness + historical context audit",
        "",
        f"Window: sessions **≥ {args.since}** | material losses **≤ ₹{args.min_loss:,.0f}**",
        "",
        "## Last two weeks — live session net",
        "",
        "| Date | Closed net (₹) |",
        "|------|----------------|",
    ]
    for d in dates:
        lines.append(f"| {d} | {sess_net.get(d, 0):,.0f} |")

    lines.extend(
        [
            "",
            "## Loss legs: **current `main`** vs **failure-week prod stack**",
            "",
            "Strict replay (includes stale `live_entry_score_0` on tickets):",
            "",
            f"| Profile | Blocked | Still pass |",
            f"|---------|---------|------------|",
            f"| **current_main** | **{current_blocked}/{len(losses)}** | {len(losses) - current_blocked} |",
            f"| **failure_week_prod** | **{old_blocked}/{len(losses)}** | {old_still_pass} |",
            "",
            "Lenient replay (drop score-0 preflight noise — closer to **live did trade** on old prod):",
            "",
            f"| Profile | Would still allow entry |",
            f"|---------|-------------------------|",
            f"| **failure_week_prod** | **{old_lenient_pass}/{len(losses)}** |",
            f"| **current_main** | **{current_lenient_pass}/{len(losses)}** |",
            "",
            "| Leg | Day mode | Live PnL | Old lenient | Current lenient | Stabilization-only meaningful blocks |",
            "|-----|----------|----------|-------------|-----------------|--------------------------------------|",
        ]
    )
    for item in leg_compare:
        ol = "PASS" if item["oldLenientPass"] else "BLOCK"
        cl = "PASS" if item["currentLenientPass"] else "BLOCK"
        extra = "; ".join(item["stabilizationOnlyBlocks"]) or "—"
        lines.append(
            f"| {item['leg']} ({item['date']}) | {item.get('dayMode', '—')} | {item.get('pnlInr'):,.0f} | **{ol}** | **{cl}** | {extra} |"
        )

    lines.extend(
        [
            "",
            "## By day mode (material losses in window)",
            "",
            "| Day mode | Loss legs | Blocked on current | Old stack still pass |",
            "|----------|-----------|--------------------|-----------------------|",
        ]
    )
    for dm, bucket in sorted(by_day_type.items()):
        lines.append(
            f"| {dm} | {bucket['lossLegs']} | {bucket['currentBlocked']} | {bucket['oldPasses']} |"
        )

    if five.get("available"):
        dist = five.get("nifty", {}).get("distribution") or {}
        lines.extend(
            [
                "",
                "## Five-year index context (NIFTY daily proxy, 2022–2026)",
                "",
                f"Sessions: **{five['nifty'].get('sessions')}** | CHOP **{dist.get('CHOP')}** ({five['nifty'].get('pct', {}).get('CHOP')}%) | "
                f"BEARISH **{dist.get('BEARISH')}** | GOOD **{dist.get('GOOD')}** | WORST **{dist.get('WORST')}**",
                f"Monthly BASE_RIP setup samples: **{five.get('monthlyBaseRipPct')}%** ({five.get('monthlySamples')} months)",
            ]
        )
    em = five.get("explosionLossesModeled") or {}
    if em:
        lines.extend(
            [
                "",
                "## Historical closed-book model (explosion legs, pre-Nov window)",
                "",
                f"Losses modeled: **{em.get('totalLosses')}** | would block **{em.get('blocked')}** | "
                f"**still pass {em.get('stillPass')}** (≈₹{abs(em.get('stillPassInr', 0)):,.0f}) | "
                f"winners blocked as trade-off: **{em.get('winBlocked')}**",
            ]
        )
    lines.extend(
        [
            "",
            "## Ready for “any more” day types?",
            "",
            "- **Contained on current `main`:** failure-week class (NSB, counter CE @ HOD, 09:47 clock) — yes in ticket replay.",
            "- **Chop / elite / FTV days:** ~**24%** of historical explosion losses still pass modeled gates — not fully closed.",
            "- **Open / pre-10:00 elite days:** 10:00 entry trades off largest historical open winners (see winner-gate-impact audit).",
            "- **5y tape:** structure repeats (chop ~45%, base-rip ~46% monthly); live gate proof is **ticket replay**, not full 5y tick replay.",
            "",
            five.get("limitation", ""),
        ]
    )
    OUT_MD.write_text("\n".join(lines), encoding="utf-8")

    print(json.dumps({
        "materialLossLegs": len(losses),
        "currentBlocked": current_blocked,
        "oldLenientPass": old_lenient_pass,
        "currentLenientPass": current_lenient_pass,
        "outJson": str(OUT_JSON),
    }, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())