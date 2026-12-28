"""AI/ML strategy and learning API."""

import asyncio
import logging
from datetime import datetime
from typing import Any, Optional
from zoneinfo import ZoneInfo

from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel, Field

from app.engines.ai_learning import get_ai_learning
from app.engines.composer_market_monitor import (
    get_brief_history,
    get_latest_brief,
    monitor_status,
    run_monitor_cycle,
)
from app.engines.ml_engine import get_ml_engine
from app.engines.strategy_orchestrator import ALL_STRATEGIES
from app.services.cursor_composer_client import get_composer_client

router = APIRouter(prefix="/api/ai", tags=["ai"])
IST = ZoneInfo("Asia/Kolkata")
logger = logging.getLogger(__name__)


@router.get("/strategies")
async def list_strategies():
    return {
        "count": len(ALL_STRATEGIES),
        "strategies": [
            {
                "id": s.id,
                "name": s.name,
                "preferredSessions": s.preferred_sessions,
                "preferredRegimes": [r.value for r in s.preferred_regimes],
            }
            for s in ALL_STRATEGIES
        ],
    }


@router.get("/ml/status")
async def ml_status():
    ml = get_ml_engine()
    return {
        "trained": ml._trained,
        "featureImportance": ml.get_feature_importance(),
        "featureNames": ml.FEATURE_NAMES if hasattr(ml, 'FEATURE_NAMES') else [],
    }


@router.get("/learning/report")
async def learning_report():
    return get_ai_learning().get_learning_report()


@router.get("/eod-learning")
async def eod_learning():
    """Accumulated EOD FTV/V knowledge profile (per symbol:side:tier) + learned dates."""
    from app.engines.eod_ftv_learning import load_learned_params

    return load_learned_params()


@router.post("/eod-learning/run/{date}")
async def eod_learning_run(date: str):
    """Force-learn a specific date's archive (e.g. backfill)."""
    import asyncio

    from app.engines.eod_ftv_learning import run_eod_learning_cycle

    return await asyncio.to_thread(run_eod_learning_cycle, date, force=True)


@router.get("/eod-trade-report/{date}")
async def eod_trade_report(date: str):
    """Would-have-traded report: replay the day's tape with re-entries (hindsight sim)."""
    import asyncio

    from app.engines.eod_trade_report import generate_eod_trade_report

    return await asyncio.to_thread(generate_eod_trade_report, date)


@router.get("/eod-nx-exit-audit/{date}")
async def eod_nx_exit_audit(date: str):
    """Compare in-trade N× LTP captures vs premium tape after each exit (early-exit flags)."""
    from app.engines.nx_exit_audit import generate_nx_exit_audit

    return await asyncio.to_thread(generate_nx_exit_audit, date)


@router.get("/eod-local-base-replay/{date}")
async def eod_local_base_replay(date: str):
    """Replay EOD tape with production local-base gates (FTV/V/ELITE/EXPLODING + first-lift)."""
    import asyncio

    from app.engines.eod_local_base_replay import generate_eod_local_base_replay

    return await asyncio.to_thread(generate_eod_local_base_replay, date)


@router.get("/window-replay/{date}")
async def window_replay(
    date: str,
    start: str = "12:07:00",
    end: str = "13:40:00",
    side: str | None = None,
):
    """Replay a premium-tape IST window with production entry/exit gates."""
    import asyncio

    from app.engines.eod_local_base_replay import generate_window_replay

    try:
        return await asyncio.to_thread(
            generate_window_replay,
            date,
            start=start,
            end=end,
            side=side,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        logger.exception("window_replay failed for %s", date)
        return {
            "date": date,
            "status": "error",
            "errorType": type(exc).__name__,
            "error": str(exc),
            "windowStart": start,
            "windowEnd": end,
            "sideFilter": side,
        }


@router.get("/historical-setup-analysis/{date}")
async def historical_setup_analysis(
    date: str,
    at: str = "10:50:00",
    symbol: str = "NIFTY",
    side: str = "PUT",
    instrument_key: str | None = None,
):
    """Point-in-time index/option MTF + base-rip heuristics from Upstox historical candles."""
    from app.engines.historical_upstox_analysis import analyze_historical_setup
    from app.services.upstox import UpstoxClient, UpstoxError

    if side.upper() not in ("CALL", "PUT"):
        raise HTTPException(status_code=400, detail="side must be CALL or PUT")
    try:
        client = UpstoxClient()
        return await analyze_historical_setup(
            client,
            symbol=symbol.upper(),
            session_date=date,
            at_ist=at,
            side=side.upper(),
            instrument_key=instrument_key,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except UpstoxError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@router.get("/years-index-analysis")
async def years_index_analysis(
    symbol: str = "NIFTY",
    minute_from: str = "2022-01-01",
    minute_to: str | None = None,
    max_minute_chunks: int | None = None,
    include_yahoo_daily: bool = True,
    include_upstox_minutes: bool = True,
):
    """Multi-year index pull (Upstox 1m + Yahoo daily max) and FTV-style profile."""
    from app.engines.upstox_years_analysis import run_years_analysis
    from app.services.upstox import UpstoxError

    try:
        return await run_years_analysis(
            symbol=symbol.upper(),
            minute_from=minute_from,
            minute_to=minute_to,
            include_yahoo_daily=include_yahoo_daily,
            include_upstox_minutes=include_upstox_minutes,
            max_minute_chunks=max_minute_chunks,
            out_dir=None,
        )
    except UpstoxError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


_five_year_task: asyncio.Task | None = None


@router.post("/upstox-five-year-analysis/start")
async def upstox_five_year_analysis_start(
    symbol: str = "NIFTY",
    years: int = 5,
    resume: bool = True,
):
    """Start background 5y Upstox download + analysis (EC2; uses live token)."""
    global _five_year_task
    from app.engines.upstox_five_year_pipeline import (
        get_five_year_job_status,
        run_five_year_pipeline,
    )

    years = max(1, min(int(years or 5), 15))
    st = get_five_year_job_status(symbol)
    if st.get("status") == "running":
        return {"status": "already_running", **st}
    if _five_year_task and not _five_year_task.done():
        return {"status": "already_running", "detail": "background task active"}

    async def _run() -> None:
        await run_five_year_pipeline(symbol=symbol, years=years, resume=resume)

    _five_year_task = asyncio.create_task(_run())
    return {
        "status": "started",
        "symbol": symbol.upper(),
        "years": years,
        "resume": resume,
        "hint": "Poll GET /api/ai/upstox-five-year-analysis/status",
    }


@router.get("/upstox-five-year-analysis/status")
async def upstox_five_year_analysis_status(symbol: str = "NIFTY"):
    """Job progress and paths under TRADE_STORE_DIR/upstox_history/{symbol}."""
    from app.engines.upstox_five_year_pipeline import get_five_year_job_status

    out = get_five_year_job_status(symbol)
    if _five_year_task is not None:
        out["backgroundTaskDone"] = _five_year_task.done()
        if _five_year_task.done() and _five_year_task.exception():
            out["backgroundTaskError"] = str(_five_year_task.exception())
    return out


class OptionsDataLinkBody(BaseModel):
    url: str = Field(..., min_length=8, description="HTTPS link to options 1m .csv or .zip (Drive ok)")
    persist: bool = True


@router.post("/options-data/from-link")
async def options_data_from_link(body: OptionsDataLinkBody):
    """Download options history from URL, analyze, persist training priors under TRADE_STORE_DIR."""
    from app.engines.options_upload_from_link import run_options_upload_from_link

    try:
        return await asyncio.to_thread(
            run_options_upload_from_link, body.url, persist=body.persist
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        logger.exception("options_data_from_link failed")
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@router.get("/options-data/training-results")
async def options_data_training_results():
    """Latest options upload training profile (from POST /options-data/from-link)."""
    from app.engines.options_upload_from_link import load_latest_training

    out = load_latest_training()
    if not out:
        raise HTTPException(status_code=404, detail="no training results yet")
    return out


@router.get("/upstox-five-year-analysis/report")
async def upstox_five_year_analysis_report(symbol: str = "NIFTY", years: int = 5):
    """Return completed analysis JSON from disk (no new Upstox calls)."""
    from pathlib import Path

    from app.config import get_settings
    from app.engines.upstox_history_store import history_root

    path = history_root(Path(get_settings().trade_store_dir), symbol) / f"analysis_{years}y.json"
    if not path.is_file():
        raise HTTPException(status_code=404, detail="analysis not found; run start job first")
    try:
        import json

        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@router.get("/lever-replay-compare/{date}")
async def lever_replay_compare(
    date: str,
    start: str | None = None,
    end: str | None = None,
    side: str | None = None,
):
    """Replay premium tape twice — production levers OFF vs ON."""
    import asyncio

    from app.engines.eod_local_base_replay import generate_lever_replay_compare

    try:
        return await asyncio.to_thread(
            generate_lever_replay_compare,
            date,
            start=start,
            end=end,
            side=side,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/eod-local-base-replay/week/{start_date}")
async def eod_local_base_replay_week(start_date: str, days: int = 5):
    """Roll up local-base replays across a validation week."""
    import asyncio

    from app.engines.eod_local_base_replay import generate_eod_local_base_replay_week

    if not 1 <= days <= 7:
        raise HTTPException(status_code=400, detail="days must be in [1, 7]")
    return await asyncio.to_thread(
        generate_eod_local_base_replay_week,
        start_date,
        days=days,
    )


@router.get("/composer/status")
async def composer_status():
    from app.engines.auto_trader import get_state
    from app.engines.expiry_day_guards import is_expiry_session
    from app.routers.market import get_multi_snapshot

    status = monitor_status()
    state = get_state()
    skipped = state.skipped or []
    status["tradingBlockers"] = [
        {
            "symbol": s.get("symbol"),
            "reason": s.get("reason"),
            "message": s.get("message"),
        }
        for s in skipped
        if s.get("symbol") == "SESSION" or s.get("reason", "").startswith(
            ("whipsaw_", "last_n_", "loss_streak", "controlled_", "daily_", "STAGE", "TRAIL", "expiry")
        )
    ]
    status["composerAdvisoryOnly"] = True
    try:
        multi = await get_multi_snapshot(force=False)
        status["isExpirySession"] = is_expiry_session(multi.snapshots) if multi else None
    except Exception:
        status["isExpirySession"] = None
    ping = await get_composer_client().ping()
    status["apiPing"] = ping
    return status


@router.get("/composer/brief")
async def composer_brief_latest():
    latest = get_latest_brief()
    if not latest:
        raise HTTPException(status_code=404, detail="No composer brief yet — wait for next monitor cycle")
    return latest


@router.get("/composer/history")
async def composer_brief_history(limit: int = 12):
    return {"briefs": get_brief_history(limit=limit)}


@router.post("/composer/refresh")
async def composer_refresh():
    """Force a new market brief (rules + Composer 2.5 when API key set)."""
    from app.routers.market import get_multi_snapshot
    from app.services.upstox import rate_limit_active, rate_limit_recovery_active

    force = not rate_limit_active() and not rate_limit_recovery_active()
    snapshots = (await get_multi_snapshot(force=force)).snapshots
    brief = await run_monitor_cycle(snapshots, force=True)
    return brief.to_dict()


@router.get("/missed-trades")
async def missed_trades_explainer():
    """Per-alert gate-by-gate explainer — why radar rips did not become trades."""
    from app.engines.auto_trader import get_state
    from app.engines.missed_trade_explainer import build_missed_trade_report
    from app.routers.market import get_multi_snapshot_fast

    from app.services.offloop_report import MISSED_TRADES

    # Built in a worker thread, shared 15 s: ON the loop it stalled trading 5-7 s (Dec 9-10).
    body = await MISSED_TRADES.get(
        lambda multi: build_missed_trade_report(multi.snapshots, get_state()),
        prepare=get_multi_snapshot_fast,
    )
    return Response(content=body, media_type="application/json")


@router.get("/radar-archives")
async def radar_archives(limit: int = 30):
    """List compressed daily top-radar archives available for future review."""
    from app.services.radar_archive import list_archives

    return {"archives": await asyncio.to_thread(list_archives, limit=min(max(limit, 1), 365))}


@router.get("/radar-archives/{date}")
async def download_radar_archive(date: str):
    """Download one YYYY-MM-DD top-radar ZIP archive."""
    from app.services.radar_archive import archive_path

    try:
        path = archive_path(date)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not path.exists():
        raise HTTPException(status_code=404, detail="Radar archive not found")
    return FileResponse(
        path,
        media_type="application/zip",
        filename=path.name,
    )


@router.get("/radar-health")
async def radar_health():
    """Detector sampling, archive, replay, funnel, and backup health."""
    from app.services.radar_health import health_status

    return health_status()


@router.get("/radar-pipeline/{date}")
async def radar_pipeline(date: str):
    """Durable startup, cache, option-subscription, and premium-sampling timeline."""
    from app.services.radar_learning import pipeline_history_summary

    try:
        return await asyncio.to_thread(pipeline_history_summary, date)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/radar-scorecard/{date}")
async def radar_scorecard(date: str):
    """Daily precision/recall, lead-time, missed-winner, and outcome scorecard."""
    from app.services.radar_learning import analyze_hindsight

    try:
        return await asyncio.to_thread(analyze_hindsight, date)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/radar-funnel/{date}")
async def radar_funnel(date: str):
    """Detection → gate blocker → entry → outcome funnel for one session."""
    from app.services.radar_learning import build_funnel_report

    try:
        return await asyncio.to_thread(build_funnel_report, date)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/steady-climb-shadow/{date}")
async def steady_climb_shadow(date: str):
    """Shadow-only steady-climb lane: simulated signals, exits and summary (no orders)."""
    from app.engines.steady_climb_shadow import summarize
    from app.services.radar_learning import read_steady_climb_shadow

    try:
        events = await asyncio.to_thread(read_steady_climb_shadow, date)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"date": date, "shadowOnly": True, "summary": summarize(events), "events": events}


@router.get("/shadow-exit/{date}")
async def shadow_exit(date: str):
    """Shadow-only context exit: per trade, what the context exit would have done vs actual."""
    from app.engines.shadow_exit import summarize
    from app.services.radar_learning import read_shadow_exit

    try:
        events = await asyncio.to_thread(read_shadow_exit, date)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"date": date, "shadowOnly": True, "summary": summarize(events), "events": events}


@router.get("/opening-drive-shadow/{date}")
async def opening_drive_shadow(date: str):
    """Shadow-only opening-drive lane (09:25 drive ≥ 0.25 %): simulated signals and exits."""
    from app.engines.opening_drive_shadow import summarize
    from app.services.radar_learning import read_opening_drive_shadow

    try:
        events = await asyncio.to_thread(read_opening_drive_shadow, date)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"date": date, "shadowOnly": True, "summary": summarize(events), "events": events}


@router.get("/day-continuation-shadow/{date}")
async def day_continuation_shadow(date: str):
    """Shadow-only day continuation: 09:45 direction memory, 12:00/13:30 agreeing vs control."""
    from app.engines.day_continuation_shadow import status_summary, summarize
    from app.services.radar_learning import read_day_continuation_shadow

    try:
        events = await asyncio.to_thread(read_day_continuation_shadow, date)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {
        "date": date, "shadowOnly": True, "params": status_summary(),
        "summary": summarize(events), "events": events,
    }


@router.get("/dip-entry-shadow/{date}")
async def dip_entry_shadow(date: str):
    """Shadow-only dip entry after a spike on a choppy index vs buying at the signal: no orders."""
    from app.engines.dip_entry_shadow import params_summary, summarize
    from app.services.radar_learning import read_dip_entry_shadow

    try:
        events = await asyncio.to_thread(read_dip_entry_shadow, date)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {
        "date": date, "shadowOnly": True, "params": params_summary(),
        "summary": summarize(events), "events": events,
    }


@router.get("/against-trend-shadow/{date}")
async def against_trend_shadow(date: str):
    """Shadow-only: trades the 'against the index move, low in the day range' rule would skip."""
    from app.engines.against_trend_shadow import params_summary, summarize
    from app.services.radar_learning import read_against_trend_shadow

    try:
        events = await asyncio.to_thread(read_against_trend_shadow, date)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {
        "date": date, "shadowOnly": True, "params": params_summary(),
        "summary": summarize(events), "events": events,
    }


@router.get("/early-window-shadow/{date}")
async def early_window_shadow(date: str):
    """Shadow-only: what the selector would have bought 09:45 to the first-order clock, and how it did."""
    from app.engines.early_window_shadow import params_summary, summarize
    from app.services.radar_learning import read_early_window_shadow

    try:
        events = await asyncio.to_thread(read_early_window_shadow, date)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {
        "date": date, "shadowOnly": True, "params": params_summary(),
        "summary": summarize(events), "events": events,
    }


@router.get("/plus50-shadow/{date}")
async def plus50_shadow(date: str):
    """Shadow-only: +50 % pick lane (index at its extreme our way, option < Rs 100, rank >= 90)."""
    from app.engines.plus50_pick_shadow import summarize
    from app.services.radar_learning import read_plus50_shadow

    try:
        events = await asyncio.to_thread(read_plus50_shadow, date)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"date": date, "shadowOnly": True, "summary": summarize(events), "events": events}


@router.get("/twox-signal")
async def twox_signal_live():
    """2x signal (never orders): today's 2X breakouts and latest launches of every shape, live."""
    from app.engines.twox_signal import live_view, status_summary

    return {"rule": status_summary()["rule"], **live_view()}


@router.get("/twox-signal/{date}")
async def twox_signal(date: str):
    """2x signal (never orders) for one session: every launch, its shape and paper outcome."""
    from app.engines.twox_signal import summarize
    from app.services.radar_learning import read_twox_signal

    try:
        events = await asyncio.to_thread(read_twox_signal, date)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"date": date, "ordersPlaced": False, "summary": summarize(events), "events": events}


@router.get("/directional-v2")
async def directional_v2_live():
    """Directional V2 shadow (never orders): index direction states, open paper trades, books."""
    from app.engines.directional.shadow import status_summary

    return {"ordersPlaced": False, **status_summary()}


@router.get("/directional-v2/{date}")
async def directional_v2(date: str):
    """Directional V2 shadow for one session: CE/PE signals, rejects, paper trades, outcomes."""
    from app.engines.directional.shadow import summarize
    from app.services.radar_learning import read_directional_v2

    try:
        events = await asyncio.to_thread(read_directional_v2, date)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"date": date, "ordersPlaced": False, "summary": summarize(events), "events": events}


@router.get("/index-turn-lift-shadow/{date}")
async def index_turn_lift_shadow(date: str):
    """Shadow-only: picks the index-already-turned waivers lifted (or would have), on the tape."""
    from app.engines.index_turn_lift_shadow import summarize
    from app.services.radar_learning import read_index_turn_lift_shadow

    try:
        events = await asyncio.to_thread(read_index_turn_lift_shadow, date)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"date": date, "shadowOnly": True, "summary": summarize(events), "events": events}


@router.get("/with-day-gate-shadow/{date}")
async def with_day_gate_shadow(date: str):
    """Shadow-only: picks the switched-off with-the-day gate would have blocked (never blocks)."""
    from app.engines.with_day_gate_shadow import status_summary, summarize
    from app.services.radar_learning import read_with_day_gate_shadow

    try:
        events = await asyncio.to_thread(read_with_day_gate_shadow, date)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {
        "date": date, "shadowOnly": True, "params": status_summary(),
        "summary": summarize(events), "events": events,
    }


@router.get("/base-depth-shadow/{date}")
async def base_depth_shadow(date: str):
    """Shadow-only: top-tier picks at their base with order-book readings, followed for an hour."""
    from app.engines.base_depth_shadow import status_summary, summarize
    from app.services.radar_learning import read_base_depth_shadow

    try:
        events = await asyncio.to_thread(read_base_depth_shadow, date)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {
        "date": date, "shadowOnly": True, "params": status_summary(),
        "summary": summarize(events), "events": events,
    }


@router.get("/chase-shadow/{date}")
async def chase_shadow(date: str):
    """Shadow-only: top picks blocked only by a chase gate, re-checked and followed on the tape."""
    from app.engines.chase_shadow import status_summary, summarize
    from app.services.radar_learning import read_chase_shadow

    try:
        events = await asyncio.to_thread(read_chase_shadow, date)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {
        "date": date, "shadowOnly": True, "params": status_summary(),
        "summary": summarize(events), "events": events,
    }


@router.get("/strong-index-shadow/{date}")
async def strong_index_shadow(date: str):
    """Shadow-only strong-index lane (CE near day high / PE mirror, after 11:30): no orders."""
    from app.engines.strong_index_shadow import summarize
    from app.services.radar_learning import read_strong_index_shadow

    try:
        events = await asyncio.to_thread(read_strong_index_shadow, date)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"date": date, "shadowOnly": True, "summary": summarize(events), "events": events}


@router.get("/open-setup-v2-shadow/{date}")
async def open_setup_v2_shadow(date: str):
    """Shadow-only Open Setup V2 (opening classifier + unified exit): simulated events, no orders."""
    from app.engines.open_setup_v2 import shadow_status, summarize
    from app.services.radar_learning import read_open_setup_v2_shadow

    try:
        events = await asyncio.to_thread(read_open_setup_v2_shadow, date)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"date": date, "shadowOnly": True, "status": shadow_status(), "summary": summarize(events), "events": events}


@router.get("/local-base-audit/{date}")
async def local_base_audit(date: str):
    """5-layer local-base proof scorecard for one session (detection → MFE capture)."""
    from app.engines.local_base_week_audit import build_local_base_audit

    try:
        return await asyncio.to_thread(build_local_base_audit, date)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/local-base-audit/week/{start_date}")
async def local_base_audit_week(start_date: str, days: int = 5):
    """Roll up local-base audit scores across a validation week (default Mon–Fri)."""
    from app.engines.local_base_week_audit import build_local_base_audit_week

    if not 1 <= days <= 7:
        raise HTTPException(status_code=400, detail="days must be in [1, 7]")
    try:
        return await asyncio.to_thread(
            build_local_base_audit_week,
            start_date,
            days=days,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc



@router.get("/peak-prediction/preview")
async def peak_prediction_preview(
    symbol: str,
    side: str,
    strike: float,
    entry_premium: float,
    tier: str = "BUILDING",
    base_premium: float = 0.0,
    base_rel_pct: float = 0.0,
):
    """Preview peak LTP / % forecast for a strike (NIFTY + SENSEX)."""
    from app.engines.peak_prediction import predict_peak
    from app.routers.market import get_multi_snapshot

    sym = str(symbol or "").upper()
    if sym not in ("NIFTY", "SENSEX"):
        raise HTTPException(status_code=400, detail="symbol must be NIFTY or SENSEX")
    multi = await get_multi_snapshot()
    snap = (multi.snapshots or {}).get(sym)
    if snap is None:
        raise HTTPException(status_code=404, detail=f"No snapshot for {sym}")

    return predict_peak(
        symbol=sym,
        side=side,
        strike=strike,
        entry_premium=entry_premium,
        snap=snap,
        tier=tier,
        base_premium=base_premium,
        base_rel_pct=base_rel_pct,
    )


@router.post("/radar-replay/{date}")
async def radar_replay(
    date: str,
    flat_max_range_pct: float | None = None,
    vertical_min_move_pct: float | None = None,
    lookahead_seconds: int | None = None,
):
    """Replay archived premium tape with optional hindsight threshold overrides."""
    from app.services.radar_learning import analyze_hindsight

    if flat_max_range_pct is not None and not 0 < flat_max_range_pct <= 50:
        raise HTTPException(status_code=400, detail="flat_max_range_pct must be in (0, 50]")
    if vertical_min_move_pct is not None and not 1 <= vertical_min_move_pct <= 1000:
        raise HTTPException(status_code=400, detail="vertical_min_move_pct must be in [1, 1000]")
    if lookahead_seconds is not None and not 60 <= lookahead_seconds <= 14400:
        raise HTTPException(status_code=400, detail="lookahead_seconds must be in [60, 14400]")
    try:
        return await asyncio.to_thread(
            analyze_hindsight,
            date,
            flat_max_range_pct=flat_max_range_pct,
            vertical_min_move_pct=vertical_min_move_pct,
            lookahead_seconds=lookahead_seconds,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/radar-finalize/{date}")
async def finalize_radar_review(date: str):
    """Build scorecard/funnel artifacts and run configured durable backup."""
    from app.config import get_settings
    from app.services.radar_archive import archive_path
    from app.services.radar_learning import (
        RadarOperationBusyError,
        finalize_daily_review,
    )

    try:
        target_date = datetime.strptime(date, "%Y-%m-%d").date()
        now = datetime.now(IST)
        if target_date > now.date():
            raise HTTPException(status_code=400, detail="Cannot finalize a future radar session")
        if target_date == now.date():
            settings = get_settings()
            finalize_at = (
                int(settings.radar_archive_finalize_hour),
                int(settings.radar_archive_finalize_minute),
            )
            if (now.hour, now.minute) < finalize_at:
                raise HTTPException(
                    status_code=409,
                    detail=(
                        "Current radar session is still active; finalize after "
                        f"{finalize_at[0]:02d}:{finalize_at[1]:02d} IST"
                    ),
                )
        if not archive_path(date).exists():
            raise HTTPException(status_code=404, detail="Radar archive not found")
        return await asyncio.to_thread(finalize_daily_review, date)
    except RadarOperationBusyError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/radar-detector-replay/{date}")
async def radar_detector_replay(date: str):
    """Replay premium tape through an isolated production-detector subprocess."""
    from app.services.radar_learning import (
        RadarOperationBusyError,
        run_detector_replay_isolated,
    )

    try:
        return await asyncio.to_thread(run_detector_replay_isolated, date)
    except RadarOperationBusyError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@router.get("/snapshot-analysis")
async def snapshot_analysis_rules():
    """Rules-based gap report: radar vs entry gates, misleading UI flags."""
    from app.engines.auto_trader import get_state
    from app.engines.snapshot_lag_analyzer import analyze_snapshot_lag
    from app.routers.market import get_multi_snapshot_fast

    from app.services.offloop_report import SNAPSHOT_ANALYSIS

    # Built in a worker thread, shared 15 s: ON the loop it stalled trading 5 s (Dec 9).
    body = await SNAPSHOT_ANALYSIS.get(
        lambda multi: analyze_snapshot_lag(multi.snapshots, get_state()),
        prepare=get_multi_snapshot_fast,
    )
    return Response(content=body, media_type="application/json")


@router.post("/snapshot-analysis")
async def snapshot_analysis_ai():
    """Rules + Composer audit of where monitoring lags execution."""
    from app.engines.auto_trader import get_state
    from app.engines.snapshot_lag_analyzer import analyze_with_ai
    from app.routers.market import get_multi_snapshot
    from app.services.upstox import rate_limit_active, rate_limit_recovery_active

    force = not rate_limit_active() and not rate_limit_recovery_active()
    multi = await get_multi_snapshot(force=force)
    return await analyze_with_ai(multi.snapshots, get_state())


@router.get("/trade-reports")
async def trade_reports(limit: int = 30, days: int = 7):
    from app.services import trade_store

    return {
        "reports": trade_store.get_trade_reports_range(days=min(days, 30), limit=min(limit, 200)),
    }


@router.get("/analysis-monitor/status")
async def analysis_monitor_status():
    from app.engines.ai_market_analysis_monitor import monitor_status

    return monitor_status()


@router.get("/analysis-reports/latest")
async def analysis_reports_latest():
    from app.engines.ai_market_analysis_monitor import get_latest_report

    latest = get_latest_report()
    if not latest:
        from app.services import trade_store

        stored = trade_store.get_analysis_reports(limit=1)
        if stored:
            return stored[0]
        return {
            "waiting": True,
            "summary": "No analysis report yet — wait for next monitor cycle or POST /analysis-monitor/refresh",
            "reports": [],
        }
    return latest


@router.get("/analysis-reports")
async def analysis_reports(limit: int = 30, days: int = 7):
    from app.services import trade_store

    return {
        "reports": trade_store.get_analysis_reports_range(days=min(days, 30), limit=min(limit, 200)),
    }


@router.post("/analysis-monitor/refresh")
async def analysis_monitor_refresh():
    """Force a full market analysis cycle (rules + Composer when API key set)."""
    from app.engines.ai_market_analysis_monitor import run_analysis_cycle
    from app.routers.market import get_multi_snapshot
    from app.services.upstox import rate_limit_active, rate_limit_recovery_active

    force = not rate_limit_active() and not rate_limit_recovery_active()
    multi = await get_multi_snapshot(force=force)
    return await run_analysis_cycle(multi.snapshots, source="manual")
