"""ITM / ATM / OTM strike selection for index options."""

from __future__ import annotations

from typing import Any, Optional

from app.config import get_settings
from app.engines.chop_day_guards import is_chop_session
from app.engines.premium_filter import premium_in_band
from app.engines.whipsaw_guards import is_bearish_sideways
from app.models.schemas import Side, SymbolSnapshot, SuggestedTrade, StrategyType

Moneyness = str  # "ITM" | "ATM" | "OTM"


def strike_step(symbol: str) -> float:
    """Listed strike interval — config overrides for indices, registry for commodities."""
    from app.services.instrument_registry import get_spec, strike_step as registry_strike_step

    settings = get_settings()
    sym = symbol.upper()
    spec = get_spec(sym)
    if spec is not None and spec.kind.value == "commodity":
        return registry_strike_step(sym)
    if sym == "SENSEX":
        return float(getattr(settings, "sensex_strike_step", 100.0) or 100.0)
    if sym == "BANKNIFTY":
        return float(getattr(settings, "banknifty_strike_step", 100.0) or 100.0)
    if sym == "NIFTY":
        return float(getattr(settings, "nifty_strike_step", 50.0) or 50.0)
    return registry_strike_step(sym)


def atm_strike(spot: float, symbol: str) -> float:
    step = strike_step(symbol)
    return round(spot / step) * step


def classify_moneyness(
    side: Side | str,
    strike: float,
    spot: float,
    *,
    symbol: str = "NIFTY",
    atm: Optional[float] = None,
) -> Moneyness:
    """CALL ITM below spot/ATM; PUT ITM above spot/ATM."""
    settings = get_settings()
    ref = atm if atm is not None else atm_strike(spot, symbol)
    tol = float(getattr(settings, "moneyness_atm_tolerance_points", 50.0) or 50.0)
    side_val = side.value if isinstance(side, Side) else str(side).upper()

    if abs(strike - ref) <= tol:
        return "ATM"

    if side_val == "CALL":
        return "ITM" if strike < ref - tol else "OTM"
    return "ITM" if strike > ref + tol else "OTM"


def otm_non_expiry_allows(snap: SymbolSnapshot, depth: int) -> tuple[bool, dict[str, Any]]:
    """OTM is executable except on the index's own expiry day (owner's policy, Dec 18).

    On its weekly expiry an index trades ATM / ITM only. Every other day — and the other
    index on that day — may buy up to ``otm_entry_non_expiry_max_steps`` strikes OTM.
    Unknown expiry → treated as expiry (ATM / ITM only). CE and PE alike.
    """
    settings = get_settings()
    if not bool(getattr(settings, "otm_entry_non_expiry_enabled", True)):
        return False, {}
    max_steps = max(0, int(getattr(settings, "otm_entry_non_expiry_max_steps", 2) or 0))
    expiry = str(getattr(snap, "optionExpiry", "") or "")[:10]
    if not expiry:
        return False, {"otmNonExpiry": "expiry_unknown"}
    from app.engines.expiry_day_guards import _today_str

    if expiry == _today_str():
        return False, {"otmNonExpiry": "expiry_day_atm_itm_only"}
    if depth > max_steps:
        return False, {"otmNonExpiry": f"too_deep_{depth}_max_{max_steps}"}
    return True, {"otmNonExpiry": True, "otmNonExpiryMaxSteps": max_steps}


def itm_entry_blocked_symbols() -> set[str]:
    """Indices whose ITM strikes are never bought (owner's policy, Dec 20) — CE and PE alike."""
    raw = str(getattr(get_settings(), "itm_entry_blocked_symbols", "") or "")
    return {x.strip().upper() for x in raw.split(",") if x.strip()}


def atm_itm_entry_allows(
    side: Side | str,
    strike: float,
    snap: SymbolSnapshot,
    *,
    alert: Optional[dict[str, Any]] = None,
) -> tuple[bool, str, dict[str, Any]]:
    """Hard execution policy: ATM / ITM, plus near OTM on a non-expiry day for that index."""
    spot = float(snap.spot or 0)
    if spot <= 0:
        return False, "moneyness_spot_required", {}
    symbol = snap.symbol.upper()
    atm = float(snap.atmStrike or atm_strike(spot, symbol))
    if atm <= 0:
        return False, "moneyness_atm_required", {}
    money = classify_moneyness(side, strike, spot, symbol=symbol, atm=atm)
    meta = {
        "moneyness": money,
        "atmStrike": atm,
        "strikeStepsFromAtm": _depth_steps(side, strike, spot, symbol, atm),
    }
    if money == "ITM" and symbol in itm_entry_blocked_symbols():
        meta["itmEntryBlockedSymbol"] = True
        return False, f"moneyness_itm_blocked_{symbol.lower()}", meta
    if money == "OTM":
        non_expiry_ok, non_expiry_meta = otm_non_expiry_allows(snap, meta["strikeStepsFromAtm"])
        meta.update(non_expiry_meta)
        if non_expiry_ok:
            return True, "ok", meta
        if isinstance(alert, dict) and bool(
            alert.get("buildingCoilPad") or alert.get("buildingCoilPadReady")
        ):
            from app.engines.early_radar_pad_capture import building_coil_pad_moneyness_ok

            if building_coil_pad_moneyness_ok(alert, snap):
                meta["buildingCoilPadExpansion"] = True
                return True, "ok", meta
        if isinstance(alert, dict):
            from app.engines.early_radar_pad_capture import otm_reversal_entry_allowed

            if otm_reversal_entry_allowed(alert, snap):
                meta["otmReversalEntry"] = True
                return True, "ok", meta
            from app.engines.index_confirmed_local_base import index_confirmed_moneyness_bypass

            depth = _depth_steps(side, strike, spot, symbol, atm)
            if index_confirmed_moneyness_bypass(
                side, snap, alert, money=money, depth=depth,
            ):
                meta["indexConfirmedMoneyness"] = True
                return True, "ok", meta
            settings = get_settings()
            if bool(getattr(settings, "explosion_shallow_otm_entry_enabled", True)):
                max_steps = int(
                    getattr(settings, "explosion_shallow_otm_entry_steps", 1) or 1
                )
                if depth <= max_steps:
                    tier = str(alert.get("tier") or "").upper()
                    runner = snap.explosiveRunner
                    side_val = side.value if isinstance(side, Side) else str(side).upper()
                    runner_side = (
                        runner.side.value
                        if runner and runner.side and isinstance(runner.side, Side)
                        else str(getattr(runner, "side", "") or "").upper()
                        if runner
                        else ""
                    )
                    step = strike_step(symbol)
                    runner_match = (
                        runner
                        and runner.strike
                        and runner_side == side_val
                        and abs(float(runner.strike) - float(strike)) <= step * 0.51
                    )
                    if runner_match or tier in ("ELITE", "EXPLODING"):
                        meta["shallowOtmNearStrikeEntry"] = True
                        return True, "ok", meta
        return False, "moneyness_atm_itm_only", meta
    return True, "ok", meta


def steps_from_atm(
    strike: float,
    spot: float,
    symbol: str,
    *,
    atm: Optional[float] = None,
) -> int:
    step = strike_step(symbol)
    ref = atm if atm is not None else atm_strike(spot, symbol)
    return int(round((strike - ref) / step))


def signed_steps_from_atm(
    side: Side | str,
    strike: float,
    spot: float,
    symbol: str,
    *,
    atm: Optional[float] = None,
) -> int:
    """
    OTM steps are positive depth; ITM steps are negative.
    CALL OTM = strike above ATM (+1, +2…); PUT OTM = strike below ATM.
    """
    raw = steps_from_atm(strike, spot, symbol, atm=atm)
    side_val = side.value if isinstance(side, Side) else str(side).upper()
    money = classify_moneyness(side_val, strike, spot, symbol=symbol, atm=atm)
    if money == "ATM":
        return 0
    if money == "OTM":
        return abs(raw) if side_val == "CALL" else -abs(raw) if raw < 0 else abs(raw)
    # ITM
    if side_val == "CALL":
        return -abs(raw) if raw < 0 else -abs(raw)
    return abs(raw) if raw > 0 else abs(raw)


def _depth_steps(side: Side | str, strike: float, spot: float, symbol: str, atm: float) -> int:
    """Absolute strike steps away from ATM (0 = ATM)."""
    return abs(steps_from_atm(strike, spot, symbol, atm=atm))


def resolve_preferred_moneyness(
    mode: str,
    snap: SymbolSnapshot,
    *,
    candidate_score: float = 0.0,
    side: Optional[Side | str] = None,
    snapshots: Optional[dict[str, SymbolSnapshot]] = None,
) -> Moneyness:
    """
    AUTO picks OTM for explosions, ITM for chop/bearish/high-confidence scalps,
    ATM otherwise.
    """
    settings = get_settings()
    mode_key = (settings.trade_moneyness_mode or "AUTO").upper()
    # Legacy OTM configuration is normalized to ATM; OTM is never executable.
    if mode_key == "OTM":
        return "ATM"
    if mode_key in ("ITM", "ATM"):
        return mode_key

    if mode == "explosion":
        preferred = settings.moneyness_explosion_prefer.upper()
        return "ATM" if preferred == "OTM" else preferred

    chop = is_chop_session(snapshots or {snap.symbol: snap})
    bearish_side = is_bearish_sideways(snap)
    if candidate_score >= settings.high_confidence_min_score:
        return settings.moneyness_high_conf_prefer.upper()
    if chop or bearish_side:
        return settings.moneyness_scalp_chop_prefer.upper()

    return "ATM"


def moneyness_allows(
    side: Side | str,
    strike: float,
    snap: SymbolSnapshot,
    *,
    mode: str = "scalp",
    candidate_score: float = 0.0,
    snapshots: Optional[dict[str, SymbolSnapshot]] = None,
    state: Any = None,
    candidate: Any = None,
) -> tuple[bool, str, dict[str, Any]]:
    settings = get_settings()
    alert_d = None
    if candidate is not None:
        raw = getattr(candidate, "alert", None)
        if isinstance(raw, dict):
            alert_d = raw
    hard_ok, hard_reason, hard_meta = atm_itm_entry_allows(
        side, strike, snap, alert=alert_d,
    )
    if not hard_ok:
        return False, hard_reason, hard_meta
    if not settings.moneyness_selection_enabled:
        return True, "ok", hard_meta

    spot = float(snap.spot or 0)
    symbol = snap.symbol.upper()
    atm = float(snap.atmStrike or atm_strike(spot, symbol))
    money = classify_moneyness(side, strike, spot, symbol=symbol, atm=atm)
    depth = _depth_steps(side, strike, spot, symbol, atm)
    preferred = resolve_preferred_moneyness(
        mode, snap, candidate_score=candidate_score, side=side, snapshots=snapshots,
    )

    meta = {
        "moneyness": money,
        "preferredMoneyness": preferred,
        "strikeStepsFromAtm": depth,
        "atmStrike": atm,
    }

    mode_key = (settings.trade_moneyness_mode or "AUTO").upper()
    if mode_key == "OTM":
        mode_key = "ATM"
    if mode_key in ("ITM", "ATM") and money != mode_key:
        return False, f"moneyness_mode_{mode_key.lower()}_required", meta

    if money == "ITM" and depth > settings.moneyness_max_itm_steps:
        from app.engines.expiry_day_guards import (
            expiry_itm_max_steps,
            expiry_itm_monitor_active,
            expiry_pm_itm_quick_active,
        )

        max_itm = int(settings.moneyness_max_itm_steps)
        if expiry_itm_monitor_active(snap):
            max_itm = max(max_itm, expiry_itm_max_steps())
            meta["expiryItmMonitor"] = True
            meta["expiryMaxItmSteps"] = max_itm
        pm_modes = ("quick_sideways", "slow_bounce")
        if depth > max_itm and not (
            mode in pm_modes and expiry_pm_itm_quick_active(snap, state, snapshots)
        ):
            from app.engines.index_confirmed_local_base import index_confirmed_moneyness_bypass

            if index_confirmed_moneyness_bypass(
                side, snap, alert_d, money="ITM", depth=depth,
            ):
                meta["indexConfirmedMoneyness"] = True
            else:
                return False, f"moneyness_itm_too_deep_{depth}", meta

    if settings.trade_moneyness_mode.upper() == "AUTO" and preferred != money:
        # Soft mismatch — rank penalty handles preference; hard-block only deep wrong-way OTM in chop
        if (
            preferred == "ITM"
            and money == "OTM"
            and (is_bearish_sideways(snap) or is_chop_session(snapshots or {symbol: snap}))
            and mode == "scalp"
        ):
            return False, f"moneyness_chop_requires_{preferred.lower()}", meta

    return True, "ok", meta


def moneyness_rank_adjustment(
    side: Side | str,
    strike: float,
    snap: SymbolSnapshot,
    *,
    mode: str = "scalp",
    candidate_score: float = 0.0,
    snapshots: Optional[dict[str, SymbolSnapshot]] = None,
) -> float:
    settings = get_settings()
    if not settings.moneyness_selection_enabled:
        return 0.0

    spot = float(snap.spot or 0)
    if spot <= 0:
        return 0.0

    atm = float(snap.atmStrike or atm_strike(spot, snap.symbol))
    money = classify_moneyness(side, strike, spot, symbol=snap.symbol, atm=atm)
    preferred = resolve_preferred_moneyness(
        mode, snap, candidate_score=candidate_score, side=side, snapshots=snapshots,
    )
    if preferred == "OTM":
        preferred = "ATM"
    bonus = settings.moneyness_rank_bonus
    penalty = settings.moneyness_mismatch_penalty

    if money == preferred:
        return bonus
    if money == "ATM" and preferred in ("ITM", "OTM"):
        return bonus * 0.35
    if preferred == "ITM" and money == "OTM":
        return -penalty
    if preferred == "OTM" and money == "ITM" and mode == "explosion":
        return -penalty * 0.5
    return -penalty * 0.35


def heatmap_moneyness_candidates(
    symbol: str,
    snap: SymbolSnapshot,
    *,
    snapshots: Optional[dict[str, SymbolSnapshot]] = None,
) -> list[dict[str, Any]]:
    """
    Build supplemental ITM/OTM scalp legs from the option heatmap when AUTO mode
    needs non-ATM strikes (e.g. ITM puts in bearish chop).

    On expiry, monitor most ITM CE and PE (both sides) so ATM-cluster fixation
    does not miss deep-ITM rips.
    """
    settings = get_settings()
    if not settings.moneyness_selection_enabled or not snap.heatmap:
        return []

    spot = float(snap.spot or 0)
    if spot <= 0:
        return []

    from app.engines.expiry_day_guards import (
        expiry_itm_max_steps,
        expiry_itm_monitor_active,
    )

    atm = float(snap.atmStrike or atm_strike(spot, symbol))
    expiry_itm = expiry_itm_monitor_active(snap)
    preferred = resolve_preferred_moneyness("scalp", snap, snapshots=snapshots)
    if expiry_itm:
        preferred = "ITM"
    if preferred == "ATM":
        return []

    out: list[dict[str, Any]] = []
    bias = (snap.breadth.bias or "NEUTRAL").upper()
    both_sides = expiry_itm and bool(getattr(settings, "expiry_itm_both_sides", True))
    max_depth = (
        expiry_itm_max_steps()
        if preferred == "ITM" and expiry_itm
        else (
            settings.moneyness_max_itm_steps
            if preferred == "ITM"
            else settings.moneyness_max_otm_steps
        )
    )
    limit = (
        int(getattr(settings, "expiry_itm_candidate_limit", 12) or 12)
        if expiry_itm
        else 4
    )

    for row in snap.heatmap:
        for side, ltp, ikey in (
            (Side.CALL, row.callLtp, row.callInstrumentKey),
            (Side.PUT, row.putLtp, row.putInstrumentKey),
        ):
            prem = float(ltp or 0)
            if expiry_itm:
                # ITM premiums run higher on expiry — use near-expiry ceiling.
                max_prem = float(
                    getattr(settings, "expiry_near_expiry_premium_max_inr", 300)
                    or getattr(settings, "expiry_pm_itm_premium_max_inr", 280)
                    or 280
                )
                min_prem = float(getattr(settings, "min_option_premium_inr", 25) or 25)
                if prem < min_prem or prem > max_prem:
                    continue
            elif not premium_in_band(ltp):
                continue
            money = classify_moneyness(side, row.strike, spot, symbol=symbol, atm=atm)
            if money != preferred:
                continue
            depth = _depth_steps(side, row.strike, spot, symbol, atm)
            if depth > max_depth or depth <= 0:
                continue

            # Side alignment with breadth for ITM defensive legs — skipped on
            # expiry so both CE and PE ITM stay monitored regardless of OI bias.
            if preferred == "ITM" and not both_sides:
                if side == Side.CALL and bias not in ("BULLISH", "NEUTRAL"):
                    continue
                if side == Side.PUT and bias not in ("BEARISH", "NEUTRAL"):
                    continue

            score = 52.0 + row.liquidityScore * 0.15
            if expiry_itm:
                # Prefer nearer ITM (still allow deep) so selection stays liquid.
                score += max(0.0, (max_depth - depth + 1) * 1.5)
            out.append({
                "symbol": symbol,
                "side": side,
                "strike": row.strike,
                "premium": prem,
                "moneyness": money,
                "liquidityScore": row.liquidityScore,
                "instrumentKey": ikey,
                "expiryItmMonitor": expiry_itm,
                "suggestion": SuggestedTrade(
                    id=f"mny-{symbol}-{side.value}-{int(row.strike)}",
                    symbol=symbol,
                    side=side,
                    strike=row.strike,
                    lastPremium=prem,
                    tqs=snap.tradeQualityScore,
                    strategyType=StrategyType.SCALP,
                    confidence=score,
                ),
                "score": score,
            })

    out.sort(key=lambda x: (x["liquidityScore"], x["score"]), reverse=True)
    return out[:limit]
