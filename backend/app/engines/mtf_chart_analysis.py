"""Multi-timeframe chart analysis — 1m/5m/15m/1h/4h from Upstox for scalp pre-test."""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime
from typing import Any, Optional

from app.config import get_settings
from app.engines.chart_indicators import compute_macd, compute_rsi
from app.engines.spot_direction import _candle_rows, _ema, _pct_change
from app.models.schemas import Side, TimeframeChartRead
from app.services.upstox import UpstoxClient

logger = logging.getLogger(__name__)

# Scalp timeframes — V3 intraday unit/interval (Upstox direct)
SCALP_TIMEFRAMES: list[dict[str, Any]] = [
    {"label": "1m", "unit": "minutes", "interval": 1, "resample": 1},
    {"label": "5m", "unit": "minutes", "interval": 5, "resample": 5},
    {"label": "15m", "unit": "minutes", "interval": 15, "resample": 15},
    {"label": "1h", "unit": "hours", "interval": 1, "resample": 60},
    {"label": "4h", "unit": "hours", "interval": 4, "resample": 240},
]


def resample_ohlc_bars(candles: list, bars_per_bucket: int) -> list[list[float]]:
    """Aggregate OHLCV every N bars (works for 1m→5m or 5m→15m grouping)."""
    if bars_per_bucket <= 1 or not candles:
        return candles

    buckets: list[list] = []
    chunk: list = []
    for c in candles:
        chunk.append(c)
        if len(chunk) >= bars_per_bucket:
            buckets.append(chunk)
            chunk = []
    if chunk and len(chunk) >= max(2, bars_per_bucket // 2):
        buckets.append(chunk)

    out: list[list[float]] = []
    for bucket in buckets:
        opens, highs, lows, closes, vols = [], [], [], [], []
        for c in bucket:
            if isinstance(c, list) and len(c) >= 5:
                opens.append(float(c[1]))
                highs.append(float(c[2]))
                lows.append(float(c[3]))
                closes.append(float(c[4]))
                vols.append(float(c[5]) if len(c) > 5 else 0)
            elif isinstance(c, dict):
                opens.append(float(c.get("open", 0) or 0))
                highs.append(float(c.get("high", 0) or 0))
                lows.append(float(c.get("low", 0) or 0))
                closes.append(float(c.get("close", 0) or 0))
                vols.append(float(c.get("volume", 0) or 0))
        if not closes:
            continue
        out.append([0, opens[0], max(highs), min(lows), closes[-1], sum(vols)])
    return out


def resample_candles(candles_1m: list, period: int) -> list[list[float]]:
    """Aggregate 1m OHLCV into higher timeframe bars."""
    if period <= 1 or not candles_1m:
        return candles_1m
    return resample_ohlc_bars(candles_1m, period)


def analyze_timeframe(candles: list, price: float, label: str) -> TimeframeChartRead:
    """Direction + momentum read for one timeframe."""
    opens, _, _, closes = _candle_rows(candles)
    if not closes or price <= 0:
        return TimeframeChartRead(label=label, price=round(price, 2))

    from app.engines.spot_direction import _patch_live_close

    closes = _patch_live_close(closes, price)

    lookback = min(5, len(closes) - 1) if len(closes) > 1 else 1
    mom = _pct_change(closes, lookback)
    mom3 = _pct_change(closes, min(3, len(closes) - 1)) if len(closes) > 3 else mom

    ema_fast = _ema(closes, min(8, len(closes)))
    ema_slow = _ema(closes, min(21, len(closes)))
    if ema_fast > ema_slow * 1.0002:
        ema_bias = "BULLISH"
    elif ema_fast < ema_slow * 0.9998:
        ema_bias = "BEARISH"
    else:
        ema_bias = "NEUTRAL"

    green = red = 0
    for o, c in zip(opens[-4:], closes[-4:]):
        if c > o:
            green += 1
        elif c < o:
            red += 1

    bullish = bearish = 0
    if mom > 0.03:
        bullish += 2
    elif mom < -0.03:
        bearish += 2
    if ema_bias == "BULLISH":
        bullish += 2
    elif ema_bias == "BEARISH":
        bearish += 2
    if green >= red + 1:
        bullish += 1
    elif red >= green + 1:
        bearish += 1

    rsi_read = compute_rsi(closes)
    macd_read = compute_macd(closes)
    if rsi_read.bias == "OVERSOLD":
        bullish += 1
    elif rsi_read.bias == "OVERBOUGHT":
        bearish += 1
    if macd_read.bias == "BULLISH":
        bullish += 1
    elif macd_read.bias == "BEARISH":
        bearish += 1

    if bullish >= bearish + 2:
        direction = "BULLISH"
    elif bearish >= bullish + 2:
        direction = "BEARISH"
    elif mom > 0.01:
        direction = "BULLISH"
    elif mom < -0.01:
        direction = "BEARISH"
    else:
        direction = "NEUTRAL"

    strength = min(
        100.0,
        abs(mom) * 30 + abs(mom3) * 20 + abs(bullish - bearish) * 10
        + abs(rsi_read.value - 50) * 0.2,
    )

    return TimeframeChartRead(
        label=label,
        direction=direction,
        momentumPct=round(mom, 3),
        momentum3Pct=round(mom3, 3),
        trendStrength=round(strength, 1),
        emaBias=ema_bias,
        price=round(price, 2),
        barCount=len(closes),
        rsi=rsi_read.value,
        rsiBias=rsi_read.bias,
        macd=macd_read.line,
        macdSignal=macd_read.signal,
        macdHistogram=macd_read.histogram,
        macdBias=macd_read.bias,
    )


def _tf_dict(read: TimeframeChartRead) -> dict[str, Any]:
    return {
        "label": read.label,
        "direction": read.direction,
        "momentumPct": read.momentumPct,
        "momentum3Pct": read.momentum3Pct,
        "trendStrength": read.trendStrength,
        "emaBias": read.emaBias,
        "barCount": read.barCount,
        "rsi": read.rsi,
        "rsiBias": read.rsiBias,
        "macd": read.macd,
        "macdSignal": read.macdSignal,
        "macdHistogram": read.macdHistogram,
        "macdBias": read.macdBias,
        "alignedCall": read.direction in ("BULLISH", "NEUTRAL") and read.momentumPct >= -0.02,
        "alignedPut": read.direction in ("BEARISH", "NEUTRAL") and read.momentumPct <= 0.02,
    }


def mtf_summary(reads: dict[str, TimeframeChartRead], side: Side) -> dict[str, Any]:
    side_val = side.value
    aligned = sum(
        1 for r in reads.values()
        if (side_val == "CALL" and r.direction != "BEARISH" and r.momentumPct >= -0.03)
        or (side_val == "PUT" and r.direction != "BULLISH" and r.momentumPct <= 0.03)
    )
    oppose = sum(
        1 for r in reads.values()
        if (side_val == "CALL" and r.direction == "BEARISH" and r.trendStrength >= 20)
        or (side_val == "PUT" and r.direction == "BULLISH" and r.trendStrength >= 20)
    )
    return {
        "timeframes": {k: _tf_dict(v) for k, v in reads.items()},
        "alignedCount": aligned,
        "opposingCount": oppose,
        "total": len(reads),
        "consensus": _consensus_direction(reads),
    }


def _consensus_direction(reads: dict[str, TimeframeChartRead]) -> str:
    bull = sum(1 for r in reads.values() if r.direction == "BULLISH")
    bear = sum(1 for r in reads.values() if r.direction == "BEARISH")
    if bull >= bear + 2:
        return "BULLISH"
    if bear >= bull + 2:
        return "BEARISH"
    return "NEUTRAL"


async def fetch_mtf_charts(
    client: UpstoxClient,
    instrument_key: str,
    price: float,
    *,
    force_refresh: bool = True,
) -> dict[str, TimeframeChartRead]:
    """Fetch and analyze all scalp timeframes for index or option leg."""
    settings = get_settings()
    candles_1m = await client.get_historical_candles(
        instrument_key,
        interval="1minute",
        count=settings.execution_mtf_1m_bars,
        force_refresh=force_refresh,
    )

    reads: dict[str, TimeframeChartRead] = {}
    reads["1m"] = analyze_timeframe(candles_1m, price, "1m")

    async def _native_or_resample(frame: dict[str, Any]) -> tuple[str, list]:
        label = frame["label"]
        if settings.execution_mtf_use_v3_native:
            try:
                candles = await client.get_intraday_candles_v3(
                    instrument_key,
                    unit=frame["unit"],
                    interval=frame["interval"],
                    force_refresh=force_refresh,
                )
                if candles:
                    return label, candles
            except Exception as exc:
                logger.debug("V3 %s failed, resampling 1m: %s", label, exc)
        return label, resample_candles(candles_1m, frame["resample"])

    other_frames = [f for f in SCALP_TIMEFRAMES if f["label"] != "1m"]
    results = await asyncio.gather(*[_native_or_resample(f) for f in other_frames])
    for label, candles in results:
        reads[label] = analyze_timeframe(candles, price, label) if candles else TimeframeChartRead(
            label=label, price=round(price, 2),
        )
    return reads


def index_mtf_anchor_aligned(
    side: Side,
    index_mtf: Optional[dict[str, TimeframeChartRead]],
) -> bool:
    """True when live index 1m + 5m both align with CE/PE (spot rip vs lagging premium HTF)."""
    if not index_mtf:
        return False
    side_val = side.value

    def _aligned(r: TimeframeChartRead) -> bool:
        if side_val == "CALL":
            return r.direction != "BEARISH" and r.momentumPct >= -0.03
        return r.direction != "BULLISH" and r.momentumPct <= 0.03

    for label in ("1m", "5m"):
        tf = index_mtf.get(label)
        if tf is None or not _aligned(tf):
            return False
    return True


def premium_mtf_htf_opposes_side(
    side: Side,
    premium_mtf: Optional[dict[str, TimeframeChartRead]],
    *,
    settings: Any = None,
) -> bool:
    """True when ≥N of premium 1h/4h oppose entry side (option roll-off vs index rip)."""
    settings = settings or get_settings()
    if not premium_mtf:
        return False
    side_val = side.value
    min_strength = float(
        getattr(settings, "execution_premium_htf_oppose_min_trend_strength", 18.0) or 18.0
    )
    need = int(getattr(settings, "execution_premium_htf_oppose_min_count", 2) or 2)
    oppose = 0
    for label in ("1h", "4h"):
        pt = premium_mtf.get(label)
        if not pt:
            continue
        if side_val == "CALL" and pt.direction == "BEARISH" and float(pt.trendStrength or 0) >= min_strength:
            oppose += 1
        elif side_val == "PUT" and pt.direction == "BULLISH" and float(pt.trendStrength or 0) >= min_strength:
            oppose += 1
    return oppose >= max(1, need)


def _premium_htf_oppose_allows_entry(
    side: Side,
    premium_mtf: Optional[dict[str, TimeframeChartRead]],
    settings: Any,
    *,
    vertical_rip_bypass: bool = False,
    first_lift_bypass: bool = False,
    premium_led_bypass: bool = False,
    index_anchor_htf_bypass: bool = False,
) -> tuple[bool, str]:
    if not bool(getattr(settings, "execution_premium_htf_oppose_block_enabled", True)):
        return True, "ok"
    if (
        vertical_rip_bypass
        or first_lift_bypass
        or premium_led_bypass
        or index_anchor_htf_bypass
    ):
        return True, "ok"
    if premium_mtf_htf_opposes_side(side, premium_mtf, settings=settings):
        return False, "exec_mtf_premium_htf_opposes"
    return True, "ok"


def _index_turn_mtf_premium_shallow_ok(
    pt: Optional[TimeframeChartRead],
    settings: Any,
    *,
    premium_mtf: Optional[dict[str, TimeframeChartRead]] = None,
    timeframe: str = "",
) -> bool:
    """Last slide dip on 5m before bounce — same floor as index-turn 1m exec fade."""
    if pt is None:
        return True
    if (
        timeframe == "5m"
        and premium_mtf
        and str((premium_mtf.get("1m") or TimeframeChartRead(label="1m")).direction or "").upper()
        == "BULLISH"
    ):
        return True
    shallow = float(
        getattr(settings, "index_turn_exec_fade_waiver_shallow_mom3_pct", -0.35) or -0.35
    )
    if str(pt.direction or "").upper() == "BULLISH":
        return True
    return float(pt.momentumPct or 0) >= shallow


def _premium_mtf_fade_threshold(
    settings: Any,
    *,
    timeframe: str,
    nifty_expiry_1m_relief: bool = False,
) -> float:
    base = float(
        getattr(settings, "execution_chart_min_premium_momentum_pct", -0.15) or -0.15
    )
    if timeframe == "1m" and nifty_expiry_1m_relief:
        floor = float(
            getattr(settings, "nifty_expiry_day_mtf_1m_fade_floor_pct", -2.0) or -2.0
        )
        return min(base, floor)
    return base


def validate_mtf_scalp(
    side: Side,
    index_mtf: dict[str, TimeframeChartRead],
    premium_mtf: Optional[dict[str, TimeframeChartRead]] = None,
    *,
    trade_score: float = 0.0,
    premium_led_bypass: bool = False,
    vertical_rip_bypass: bool = False,
    first_lift_bypass: bool = False,
    pad_lane_bypass: bool = False,
    open_setup_fade_bypass: bool = False,
    index_anchor_htf_bypass: bool = False,
    nifty_expiry_1m_relief: bool = False,
    index_turn_fade_bypass: bool = False,
    scalp_mode: bool = False,
    when: Optional[datetime] = None,
    with_day_fade_bypass: bool = False,
) -> tuple[bool, str, dict[str, Any]]:
    """
    Pre-trade MTF gate for scalping:
    - 1m + 5m index must align with CE/PE
    - Min aligned count across all TFs
    - Higher TFs (15m/1h/4h) must not all oppose
    - Premium 1m/5m must not be fading
    """
    settings = get_settings()
    if not settings.execution_mtf_enabled or not index_mtf:
        return True, "ok", {}

    if (
        premium_led_bypass
        or vertical_rip_bypass
        or first_lift_bypass
        or pad_lane_bypass
        or open_setup_fade_bypass
        or index_turn_fade_bypass
    ):
        meta = {
            "index": mtf_summary(index_mtf, side),
            "passed": True,
            "premiumLedBypass": premium_led_bypass,
            "verticalRipBypass": vertical_rip_bypass,
            "firstLiftBypass": first_lift_bypass,
            "padLaneBypass": pad_lane_bypass,
            "openSetupFadeBypass": open_setup_fade_bypass,
            "indexTurnFadeBypass": index_turn_fade_bypass,
            # open-gap ELITE also arrives via premium_led_bypass from execution monitor
            "openGapEliteBypass": bool(premium_led_bypass or vertical_rip_bypass),
        }
        if premium_mtf:
            meta["premium"] = mtf_summary(premium_mtf, side)
        if (
            premium_mtf
            and settings.execution_chart_premium_check_enabled
            and not pad_lane_bypass
            and not first_lift_bypass
            and not open_setup_fade_bypass
        ):
            def _fade_bad_bypass(req: str, pt: Optional[TimeframeChartRead]) -> tuple[bool, str]:
                if not pt:
                    return False, ""
                if with_day_fade_bypass:
                    return False, ""
                thresh = _premium_mtf_fade_threshold(
                    settings,
                    timeframe=req,
                    nifty_expiry_1m_relief=nifty_expiry_1m_relief,
                )
                if pt.direction == "BEARISH" and pt.momentumPct < thresh:
                    if index_turn_fade_bypass and _index_turn_mtf_premium_shallow_ok(
                        pt,
                        settings,
                        premium_mtf=premium_mtf,
                        timeframe=req,
                    ):
                        return False, ""
                    return True, f"exec_mtf_premium_{req}_fading"
                return False, ""

            from app.engines.morning_exec_fade import (
                morning_fade_meta,
                premium_mtf_fade_block_reason,
            )

            block, fade_reason = premium_mtf_fade_block_reason(
                premium_mtf, fade_check=_fade_bad_bypass, when=when,
            )
            if block:
                meta["passed"] = False
                meta.update(morning_fade_meta(when))
                return False, fade_reason, meta
        if premium_mtf and settings.execution_chart_premium_check_enabled and not with_day_fade_bypass and (
            pad_lane_bypass or first_lift_bypass or open_setup_fade_bypass
        ):
            if open_setup_fade_bypass:
                shallow_floor = float(
                    getattr(settings, "open_caution_premium_fade_max_drawdown_pct", -2.8)
                    or -2.8
                )
            else:
                shallow_floor = float(
                    getattr(settings, "pad_lane_premium_fade_fill_max_drawdown_pct", -1.2)
                    or -1.2
                )
            for req in ("1m", "5m"):
                pt = premium_mtf.get(req)
                if (
                    pt
                    and pt.direction == "BEARISH"
                    and pt.momentumPct < settings.execution_chart_min_premium_momentum_pct
                    and pt.momentumPct < shallow_floor
                ):
                    meta["passed"] = False
                    return False, f"exec_mtf_premium_{req}_fading", meta
        htf_ok, htf_reason = _premium_htf_oppose_allows_entry(
            side,
            premium_mtf,
            settings,
            vertical_rip_bypass=vertical_rip_bypass,
            first_lift_bypass=first_lift_bypass,
            premium_led_bypass=premium_led_bypass or index_turn_fade_bypass,
            index_anchor_htf_bypass=index_anchor_htf_bypass,
        )
        if not htf_ok:
            meta["passed"] = False
            return False, htf_reason, meta
        return True, "ok", meta

    side_val = side.value
    meta: dict[str, Any] = {
        "index": mtf_summary(index_mtf, side),
        "passed": True,
    }
    if premium_mtf:
        meta["premium"] = mtf_summary(premium_mtf, side)

    def _anchor_opposes(r: TimeframeChartRead | None, label: str) -> tuple[bool, str]:
        if not r:
            return False, ""
        if side_val == "CALL" and r.direction == "BEARISH":
            return True, f"exec_mtf_{label}_opposes_call"
        if side_val == "PUT" and r.direction == "BULLISH":
            return True, f"exec_mtf_{label}_opposes_put"
        return False, ""

    # Live 5m anchor — never skippable by rank score on scalp entries
    anchor_tf = index_mtf.get("5m")
    blocked, reason = _anchor_opposes(anchor_tf, "5m")
    if blocked:
        meta["passed"] = False
        return False, reason, meta

    if trade_score >= settings.chart_override_min_score and not scalp_mode:
        return True, "ok", meta

    def _opposes(r: TimeframeChartRead) -> bool:
        if side_val == "CALL":
            return r.direction == "BEARISH" and r.trendStrength >= 18
        return r.direction == "BULLISH" and r.trendStrength >= 18

    def _aligned(r: TimeframeChartRead) -> bool:
        if side_val == "CALL":
            return r.direction != "BEARISH" and r.momentumPct >= -0.03
        return r.direction != "BULLISH" and r.momentumPct <= 0.03

    # Scalp anchors: 1m + 5m required
    for required in ("1m", "5m"):
        tf = index_mtf.get(required)
        if tf and not _aligned(tf):
            return False, f"exec_mtf_{required}_opposes_{side_val.lower()}", meta

    aligned_count = sum(1 for r in index_mtf.values() if _aligned(r))
    if aligned_count < settings.execution_mtf_min_align:
        meta["passed"] = False
        return False, f"exec_mtf_align_{aligned_count}_of_{len(index_mtf)}", meta

    htf_labels = ("15m", "1h", "4h")
    htf_oppose = sum(1 for lb in htf_labels if (t := index_mtf.get(lb)) and _opposes(t))
    if settings.execution_mtf_block_htf_conflict and htf_oppose >= 2:
        meta["passed"] = False
        return False, "exec_mtf_higher_tf_conflict", meta

    if premium_mtf and settings.execution_chart_premium_check_enabled:
        def _fade_bad(req: str, pt: Optional[TimeframeChartRead]) -> tuple[bool, str]:
            if not pt:
                return False, ""
            if with_day_fade_bypass:
                return False, ""
            thresh = _premium_mtf_fade_threshold(
                settings,
                timeframe=req,
                nifty_expiry_1m_relief=nifty_expiry_1m_relief,
            )
            if pt.direction == "BEARISH" and pt.momentumPct < thresh:
                if index_turn_fade_bypass and _index_turn_mtf_premium_shallow_ok(
                    pt,
                    settings,
                    premium_mtf=premium_mtf,
                    timeframe=req,
                ):
                    return False, ""
                return True, f"exec_mtf_premium_{req}_fading"
            return False, ""

        from app.engines.morning_exec_fade import morning_fade_meta, premium_mtf_fade_block_reason

        block, fade_reason = premium_mtf_fade_block_reason(
            premium_mtf, fade_check=_fade_bad, when=when,
        )
        if block:
            meta["passed"] = False
            meta.update(morning_fade_meta(when))
            return False, fade_reason, meta
    if nifty_expiry_1m_relief:
        meta["niftyExpiry1mFadeRelief"] = True
    htf_ok, htf_reason = _premium_htf_oppose_allows_entry(
        side,
        premium_mtf,
        settings,
        vertical_rip_bypass=False,
        first_lift_bypass=False,
        premium_led_bypass=False,
        index_anchor_htf_bypass=index_anchor_htf_bypass,
    )
    if not htf_ok:
        meta["passed"] = False
        return False, htf_reason, meta
    meta["passed"] = True
    return True, "ok", meta
