#!/usr/bin/env python3
"""
Re-evaluate material failure-week legs with the current production gate stack.

Uses ticket entryContext (execution chart, day policy, causal ranking) plus
prior same-day closed trades for post-win state — closer to live than tape-only stubs.
"""

from __future__ import annotations

import argparse
import json
import sys
import urllib.request
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Iterator
from unittest.mock import patch
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

IST = ZoneInfo("Asia/Kolkata")
DEFAULT_DATES = ("2026-11-25", "2026-11-26", "2026-11-27")
DEFAULT_MIN_LOSS = -4000.0
OUT_JSON = Path("/opt/cursor/artifacts/failure-week-replay-latest.json")
OUT_MD = Path("/opt/cursor/artifacts/failure-week-replay-latest.md")

# Canonical legs from the Nov stabilization incident (overridden by --closed / --api).
DEFAULT_FAILURE_WEEK_LEGS = (
    "2026-11-27 NIFTY CALL 25750",
    "2026-11-26 NIFTY CALL 25850",
    "2026-11-26 SENSEX CALL 83900",
    "2026-11-26 SENSEX CALL 84400",
    "2026-11-25 SENSEX PUT 83600",
)


def _parse_ts(raw: Any) -> datetime | None:
    if not raw:
        return None
    try:
        s = str(raw).replace("Z", "+00:00")
        dt = datetime.fromisoformat(s)
        return dt.astimezone(IST) if dt.tzinfo else dt.replace(tzinfo=IST)
    except Exception:
        return None


def _day_mode_from_trade(trade: dict[str, Any]) -> str:
    ctx = trade.get("entryContext") or {}
    pre = ctx.get("pretrade") or {}
    ta = pre.get("timingAssessment") if isinstance(pre.get("timingAssessment"), dict) else {}
    policy = ta.get("entryDayPolicy") if isinstance(ta.get("entryDayPolicy"), dict) else {}
    mode = str(policy.get("dayMode") or "").strip()
    if mode:
        return mode
    ds = trade.get("dailyStrategy") or ctx.get("dailyStrategy") or {}
    if isinstance(ds, dict):
        return str(ds.get("dayMode") or "").strip()
    return ""


def snap_from_trade(trade: dict[str, Any], *, at: datetime) -> Any:
    from app.models.schemas import (
        Breadth,
        ChartAnalysis,
        MarketPhase,
        SpotChart,
        SymbolSnapshot,
        Side,
    )

    ctx = trade.get("entryContext") or {}
    pre = ctx.get("pretrade") or {}
    ex = ctx.get("executionChart") or {}
    sc_raw = ex.get("indexChartFull") or ex.get("indexChart") or ctx.get("spotChart") or {}
    if not isinstance(sc_raw, dict):
        sc_raw = {}
    ca_raw = ctx.get("chartAnalysis") if isinstance(ctx.get("chartAnalysis"), dict) else {}
    breadth_raw = ctx.get("breadth") or pre.get("breadth") or {}
    qctx = ex.get("quoteContext") if isinstance(ex.get("quoteContext"), dict) else {}

    side_s = str(trade.get("side") or "CALL").upper()
    if isinstance(breadth_raw, str):
        bias = breadth_raw
    else:
        bias = str(breadth_raw.get("bias") or ("BULLISH" if side_s == "CALL" else "BEARISH"))
    chart_dir = str(sc_raw.get("direction") or ca_raw.get("consensus") or ("BULLISH" if side_s == "CALL" else "BEARISH"))
    spot = float(
        ex.get("spot")
        or ctx.get("spot")
        or ctx.get("spotAtEntry")
        or sc_raw.get("spot")
        or 0
    )

    institutional: dict[str, Any] = {}
    if qctx:
        for src, dst in (
            ("dayOpen", "dayOpen"),
            ("dayHigh", "dayHigh"),
            ("dayLow", "dayLow"),
            ("prevClose", "prevClose"),
        ):
            val = qctx.get(src)
            if val is not None:
                institutional[dst] = float(val)

    chart_analysis = None
    if ca_raw or institutional:
        merged = dict(ca_raw)
        if institutional:
            merged["institutional"] = {**(merged.get("institutional") or {}), **institutional}
        try:
            chart_analysis = ChartAnalysis(**merged)
        except Exception:
            chart_analysis = ChartAnalysis(consensus=chart_dir, institutional=institutional)

    return SymbolSnapshot(
        symbol=str(trade.get("symbol") or "NIFTY").upper(),
        timestamp=at,
        marketPhase=MarketPhase.LIVE_MARKET,
        dataAvailable=True,
        spot=spot or None,
        atmStrike=float(pre.get("atmStrike") or ctx.get("atmStrike") or trade.get("strike") or 0),
        tradeQualityScore=float(ctx.get("tqs") or 55),
        breadth=Breadth(bias=bias),
        spotChart=SpotChart(
            direction=chart_dir,
            spot=spot,
            momentum5Pct=float(sc_raw.get("momentum5Pct") or 0),
            momentum10Pct=float(sc_raw.get("momentum10Pct") or 0),
            recommendedSide=Side.CALL if side_s == "CALL" else Side.PUT,
            rsi=float(sc_raw.get("rsi") or 50),
        ),
        chartAnalysis=chart_analysis,
    )


def _premium_chart_from_trade(trade: dict[str, Any]) -> Any | None:
    from app.models.schemas import PremiumChart

    ctx = trade.get("entryContext") or {}
    ex = ctx.get("executionChart") or {}
    pc = ex.get("premiumChart")
    if not isinstance(pc, dict):
        return None
    prem = float(trade.get("entryPremium") or ctx.get("premium") or pc.get("lastPremium") or 0)
    try:
        return PremiumChart(**{**pc, "lastPremium": prem or pc.get("lastPremium", 0)})
    except Exception:
        return PremiumChart(
            direction=str(pc.get("direction") or "NEUTRAL"),
            lastPremium=prem,
            momentum3Pct=float(pc.get("momentum3Pct") or 0),
            momentum5Pct=float(pc.get("momentum5Pct") or 0),
        )


def _chart_meta_from_trade(trade: dict[str, Any]) -> dict[str, Any]:
    ctx = trade.get("entryContext") or {}
    ex = dict(ctx.get("executionChart") or {})
    if ex and "source" not in ex:
        ex["source"] = ctx.get("executionChartSource") or "ticket"
    return ex


def _candidate_from_trade(trade: dict[str, Any], *, live_nsb: bool) -> Any:
    from app.models.schemas import Side

    ctx = trade.get("entryContext") or {}
    cr = ctx.get("causalRanking") or (ctx.get("pretrade") or {}).get("causalRanking") or {}
    if not isinstance(cr, dict):
        cr = {}
    prem = float(trade.get("entryPremium") or ctx.get("premium") or 0)
    sym = str(trade.get("symbol") or "").upper()
    side_s = str(trade.get("side") or "").upper()
    side = Side.CALL if side_s == "CALL" else Side.PUT
    strike = float(trade.get("strike") or 0)
    pad = float(
        cr.get("localBaseMovePct")
        or (cr.get("evidence") or {}).get("localBaseMovePct")
        or ctx.get("localBaseMovePct")
        or 0
    )
    alert = {
        "symbol": sym,
        "side": side_s,
        "strike": strike,
        "premium": prem,
        "localBaseMovePct": pad,
        "localPadPct": pad,
        "ictArmedBaseLaunch": bool(cr.get("ictArmedBaseLaunch") or (cr.get("evidence") or {}).get("armedBaseLaunch")),
        "newSessionBase": bool(live_nsb),
        "tier": str(cr.get("signalTier") or ctx.get("tier") or "ELITE"),
    }
    if isinstance(cr.get("evidence"), dict):
        alert["evidence"] = cr["evidence"]
    return SimpleNamespace(
        mode="explosion",
        tier=alert["tier"],
        symbol=sym,
        side=side,
        strike=strike,
        premium=prem,
        alert=alert,
        pretrade_meta={"causalRanking": cr} if cr else {},
        explosion_event=SimpleNamespace(symbol=sym, strike=strike, side=side, tier=alert["tier"]),
    )


def _state_for_trade(
    trade: dict[str, Any],
    all_trades: list[dict[str, Any]],
    at: datetime,
) -> Any:
    from app.models.schemas import AutoTraderState, PaperTrade, Side

    session = str(trade.get("sessionDate") or "")[:10]
    day_mode = _day_mode_from_trade(trade)
    state = AutoTraderState(
        dailyStrategy={"dayMode": day_mode} if day_mode else {},
    )
    prior: list[PaperTrade] = []
    for t in sorted(all_trades, key=lambda x: x.get("openedAt") or ""):
        if str(t.get("sessionDate") or "")[:10] != session:
            continue
        opened = _parse_ts(t.get("openedAt"))
        if opened is None or opened >= at:
            continue
        side_s = str(t.get("side") or "CALL").upper()
        prior.append(
            PaperTrade(
                id=str(t.get("id") or f"replay-{t.get('strike')}"),
                symbol=str(t.get("symbol") or ""),
                side=Side.CALL if side_s == "CALL" else Side.PUT,
                strike=float(t.get("strike") or 0),
                entryPremium=float(t.get("entryPremium") or 0),
                lots=int(t.get("lots") or 1),
                pnlInr=float(t.get("pnlInr") or 0),
                openedAt=opened,
                closedAt=_parse_ts(t.get("closedAt")) or opened,
                status="CLOSED",
                exitReason=str(t.get("exitReason") or ""),
                sessionDate=session,
                entryContext=t.get("entryContext") or {},
            )
        )
    state.closedPaperTrades = prior
    return state


@contextmanager
def _replay_clock(at: datetime) -> Iterator[None]:
    """Pin wall-clock gates to the historical fill time."""
    frozen = at.astimezone(IST)

    class _FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz=None):  # type: ignore[override]
            if tz is None:
                return frozen.replace(tzinfo=None)
            return frozen.astimezone(tz)

    patches = [
        patch("app.engines.session_intent_authority.datetime", _FrozenDatetime),
        patch("app.engines.pretrade_validator.datetime", _FrozenDatetime),
        patch("app.engines.explosion_entry_guards.datetime", _FrozenDatetime),
    ]
    for p in patches:
        p.start()
    try:
        yield
    finally:
        for p in patches:
            p.stop()


def _eval_leg(
    trade: dict[str, Any],
    all_trades: list[dict[str, Any]],
    settings: Any,
) -> dict[str, Any]:
    from app.engines.day_mode_counter_trap import (
        day_mode_counter_near_extreme_chase_blocked,
        index_rally_flip_denied_counter_day_at_extreme,
    )
    from app.engines.execution_order_preflight import execution_order_preflight_blocked
    from app.engines.index_rally_side_flip import index_rally_side_flip_bypass
    from app.engines.local_base_pullback_entry import local_base_pullback_blocks_entry
    from app.engines.order_time_entry_pass import order_time_entry_blocked
    from app.engines.session_intent_authority import (
        _local_pad_from_candidate,
        session_intent_blocks_entry,
    )

    at = _parse_ts(trade.get("openedAt"))
    sym = str(trade.get("symbol") or "").upper()
    side_s = str(trade.get("side") or "").upper()
    strike = float(trade.get("strike") or 0)
    pnl = float(trade.get("pnlInr") or 0)
    ctx = trade.get("entryContext") or {}
    cr = ctx.get("causalRanking") or {}
    live_nsb = bool(
        cr.get("newSessionBase")
        or ctx.get("newSessionBase")
        or (ctx.get("pretrade") or {}).get("newSessionBase")
    )

    verdict: dict[str, Any] = {
        "leg": f"{sym} {side_s} {int(strike)}",
        "date": str(trade.get("sessionDate") or "")[:10],
        "entryIst": at.strftime("%H:%M:%S") if at else None,
        "pnlInr": round(pnl, 2),
        "dayMode": _day_mode_from_trade(trade),
        "liveNewSessionBase": live_nsb,
        "hadOrderTimePass": bool(ctx.get("orderTimeEntryPass")),
    }

    if at is None:
        verdict["wouldBlockOnMain"] = None
        verdict["note"] = "no entry time"
        return verdict

    blocks: list[str] = []
    passes: list[str] = []
    meta: dict[str, Any] = {}

    earliest_m = settings.entry_earliest_hour * 60 + settings.entry_earliest_minute
    if at.hour * 60 + at.minute < earliest_m:
        blocks.append(
            f"entry_before_{settings.entry_earliest_hour:02d}:{settings.entry_earliest_minute:02d}_IST"
        )

    if live_nsb and not bool(getattr(settings, "new_session_base_identify_enabled", False)):
        blocks.append("new_session_base_identify_disabled")

    snap = snap_from_trade(trade, at=at)
    chart_meta = _chart_meta_from_trade(trade)
    from app.engines.order_time_entry_pass import hydrate_wire_snapshot_from_chart

    hydrated = hydrate_wire_snapshot_from_chart(snap, chart_meta, settings=settings)
    snapshots = {sym: hydrated}
    state = _state_for_trade(trade, all_trades, at)
    cand = _candidate_from_trade(trade, live_nsb=live_nsb)
    local_pad = _local_pad_from_candidate(cand)
    premium_chart = _premium_chart_from_trade(trade)

    with _replay_clock(at):
        dm_block, dm_reason, dm_meta = day_mode_counter_near_extreme_chase_blocked(
            cand.side, hydrated, state, local_pad=local_pad, settings=settings,
        )
        meta["dayModeCounter"] = dm_meta
        if dm_block:
            blocks.append(dm_reason)

        flip_block, flip_reason, flip_meta = index_rally_flip_denied_counter_day_at_extreme(
            sym, cand.side, hydrated, state, local_pad=local_pad, settings=settings,
        )
        if flip_block:
            blocks.append(flip_reason)
        meta["indexRallyFlipDeny"] = flip_meta

        intent_block, intent_reason, intent_meta = session_intent_blocks_entry(
            cand, state, snapshots, settings=settings,
        )
        meta["sessionIntent"] = intent_meta
        if intent_block:
            blocks.append(intent_reason)

        pre_block, pre_reason, pre_meta = execution_order_preflight_blocked(
            cand,
            hydrated,
            premium_chart=premium_chart,
            chart_meta=chart_meta,
            state=state,
            settings=settings,
        )
        meta["preflight"] = {
            k: pre_meta.get(k)
            for k in ("freshAlertLocalPadPct", "indexExtremeLaunch", "premiumDirection")
            if k in pre_meta
        }
        if pre_block:
            blocks.append(f"exec_preflight:{pre_reason}")

        lb_block, lb_reason, lb_meta = local_base_pullback_blocks_entry(
            cand, hydrated, premium_chart=premium_chart, settings=settings,
        )
        meta["localBase"] = {
            k: lb_meta.get(k)
            for k in ("localBasePullbackFill", "chaseAboveBasePct", "indexSessionExtremeMidPad")
            if k in lb_meta
        }
        if lb_block:
            blocks.append(f"local_base_pullback:{lb_reason}")
        elif lb_meta.get("localBasePullbackFill"):
            passes.append(f"local_base_pullback:{lb_meta['localBasePullbackFill']}")

        ot_block, ot_reason, ot_meta = order_time_entry_blocked(
            cand, state, snapshots, is_live=True, settings=settings, chart_meta=chart_meta,
        )
        meta["orderTime"] = ot_meta.get("checks") if isinstance(ot_meta, dict) else {}
        if ot_block:
            blocks.append(f"order_time:{ot_reason}")
        else:
            passes.append("order_time:ok")

        bypass_ok, bypass_reason, _ = index_rally_side_flip_bypass(
            sym, cand.side, hydrated, state=state, settings=settings,
        )
        if bypass_ok and any("day_mode_counter" in b for b in blocks):
            meta["indexRallyFlipWouldBypass"] = bypass_reason
        elif bypass_ok:
            passes.append(f"index_rally_flip_bypass:{bypass_reason}")

    verdict["blocks"] = blocks
    verdict["passes"] = passes
    verdict["wouldBlockOnMain"] = len(blocks) > 0
    verdict["meta"] = meta
    verdict["localPadPct"] = round(local_pad, 2)
    return verdict


def _load_closed(path: Path | None, api_base: str | None) -> list[dict[str, Any]]:
    def _unwrap(raw: Any) -> list[dict[str, Any]]:
        if isinstance(raw, list):
            return raw
        if isinstance(raw, dict):
            trades = raw.get("trades")
            if isinstance(trades, list):
                return trades
        return []

    if path and path.is_file():
        raw = json.loads(path.read_text(encoding="utf-8"))
        return _unwrap(raw)
    if api_base:
        url = api_base.rstrip("/") + "/api/trades/closed?limit=500"
        with urllib.request.urlopen(url, timeout=30) as resp:
            raw = json.loads(resp.read().decode())
        return _unwrap(raw)
    return []


def _select_legs(
    trades: list[dict[str, Any]],
    dates: tuple[str, ...],
    min_loss: float,
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for t in trades:
        d = str(t.get("sessionDate") or "")[:10]
        pnl = float(t.get("pnlInr") or 0)
        if d in dates and pnl <= min_loss + 1e-6:
            out.append(t)
    out.sort(key=lambda x: (x.get("sessionDate"), x.get("openedAt")))
    return out


def _settings_snapshot(settings: Any) -> dict[str, Any]:
    return {
        "newSessionBaseIdentify": bool(getattr(settings, "new_session_base_identify_enabled", False)),
        "entryEarliest": (
            f"{int(getattr(settings, 'entry_earliest_hour', 9)):02d}:"
            f"{int(getattr(settings, 'entry_earliest_minute', 0)):02d}"
        ),
        "dayModeCounterNearExtreme": bool(getattr(settings, "day_mode_counter_near_extreme_enabled", True)),
        "dayModeCounterOffPct": float(getattr(settings, "day_mode_counter_near_extreme_off_pct", 0.25)),
        "sessionCallNearDayHigh": bool(getattr(settings, "session_call_near_day_high_block_enabled", True)),
        "orderTimeHydration": bool(getattr(settings, "order_time_entry_pass_wire_hydration", True)),
    }


def _write_reports(summary: dict[str, Any], out_json: Path, out_md: Path) -> None:
    out_json.parent.mkdir(parents=True, exist_ok=True)
    out_json.write_text(json.dumps(summary, indent=2), encoding="utf-8")

    ss = summary["settingsSnapshot"]
    lines = [
        "# Failure-week gate replay (current `Settings()` stack)",
        "",
        f"- Entry earliest: **{ss['entryEarliest']}** IST",
        f"- `new_session_base_identify`: **{ss['newSessionBaseIdentify']}**",
        f"- Day-mode counter @ extreme: **{ss['dayModeCounterNearExtreme']}** "
        f"(off ≤ **{ss['dayModeCounterOffPct']}%**)",
        "",
        "| Leg | Entry | Day mode | Live PnL | Block on main? | Blockers |",
        "|-----|-------|----------|----------|----------------|----------|",
    ]
    for r in summary.get("legs") or []:
        blockers = "; ".join(r.get("blocks") or []) or "—"
        blocked = r.get("wouldBlockOnMain")
        blocked_s = "YES" if blocked else ("NO" if blocked is False else "?")
        lines.append(
            f"| {r['leg']} | {r.get('entryIst')} | {r.get('dayMode') or '—'} | "
            f"{r.get('pnlInr'):,.0f} | **{blocked_s}** | {blockers} |"
        )
    lines.extend(
        [
            "",
            f"**{summary['blockedCount']}/{summary['legCount']}** material loss legs "
            f"would be blocked; **{summary['stillPassCount']}** still pass.",
            "",
            "Run: `backend/.venv/bin/python backend/scripts/failure_week_gate_replay.py "
            "--closed /path/to/closed.json`",
        ]
    )
    out_md.write_text("\n".join(lines), encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(description="Replay failure-week legs against current gates.")
    parser.add_argument("--closed", type=Path, default=Path("/tmp/closed80.json"))
    parser.add_argument("--api-base", default="", help="Optional API base (e.g. https://api.jashuvatrade.xyz)")
    parser.add_argument("--dates", default=",".join(DEFAULT_DATES))
    parser.add_argument("--min-loss", type=float, default=DEFAULT_MIN_LOSS)
    parser.add_argument("--out-json", type=Path, default=OUT_JSON)
    parser.add_argument("--out-md", type=Path, default=OUT_MD)
    args = parser.parse_args()

    from app.config import Settings, set_settings_override

    settings = Settings(trade_store_dir="/tmp/nexusquant/trades")
    set_settings_override(settings)

    dates = tuple(d.strip() for d in args.dates.split(",") if d.strip())
    all_trades = _load_closed(args.closed if args.closed.is_file() else None, args.api_base or None)
    legs = _select_legs(all_trades, dates, args.min_loss)

    rows = [_eval_leg(t, all_trades, settings) for t in legs]
    summary = {
        "generatedAtIst": datetime.now(IST).isoformat(),
        "canonicalLegs": list(DEFAULT_FAILURE_WEEK_LEGS),
        "settingsSnapshot": _settings_snapshot(settings),
        "filters": {"dates": list(dates), "minLossInr": args.min_loss},
        "legCount": len(rows),
        "blockedCount": sum(1 for r in rows if r.get("wouldBlockOnMain")),
        "stillPassCount": sum(1 for r in rows if r.get("wouldBlockOnMain") is False),
        "legs": rows,
    }
    _write_reports(summary, args.out_json, args.out_md)
    print(json.dumps({k: summary[k] for k in ("legCount", "blockedCount", "stillPassCount", "settingsSnapshot")}, indent=2))
    for r in rows:
        flag = "BLOCK" if r.get("wouldBlockOnMain") else "PASS"
        print(r["leg"], flag, r.get("blocks"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())