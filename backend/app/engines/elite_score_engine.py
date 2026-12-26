"""Unified EliteScore pipeline — setup type, stage, score, and entry gate.

Setup types (priority FTV > V > EXPLOSIVE) are distinct from the legacy
velocity tier labels ELITE/EXPLODING.  EliteScore blends causal rank, FTV
quality, momentum, structure, and near-base window into a 0–100 score.

Live entry rule (hybrid model):
  - Setup ∈ {FTV, V, EXPLOSIVE}
  - EliteScore ≥ min (default 90)
  - Stage ≥ ARMED
  - Near-base ≤ max local move (default 20%; CALL default 10%)
  - Timing ∈ {GOOD, OK}
  - Optional legacy: CALL on MOMENTUM RALLY when elite_call_block_momentum_rally_enabled
    (off by default — Sep 9–17; waivers: PE-parity, at-base, call_rally, helper building rip)
  - Optional legacy: PUT on BULLISH DAY when elite_put_block_bullish_day_enabled
    (off by default; waivers: at-base, put_slide, helper building rip)
  - Rounded score=100 blocked when local > perfect_score_max_local (default 15%)
  - Weekly cap enforced separately via elite_trade_budget
  - MOMENTUM RALLY + dayType WORST blocked when elite_trade_block_worst_day_type_enabled
    (CHOP + RALLY + WORST still allowed — EOD: +₹214k on that bucket)
"""

from __future__ import annotations

from typing import Any, Mapping, Optional

from app.engines.top_moment_gate import classify_top_moment_type

STAGE_RANK = {"BASE": 0, "ARMED": 1, "TRIGGERED": 2, "EXPANDING": 3}
SETUP_PRIORITY = {"FTV": 0, "V": 1, "EXPLOSIVE": 2, "OTHER": 9}
VALID_SETUPS = frozenset({"FTV", "V", "EXPLOSIVE"})
GOOD_TIMING = frozenset({"GOOD", "OK"})


def _number(value: Any) -> float:
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def _v_rip_moment_evidence(
    evidence: Mapping[str, Any],
    *,
    readiness_reason: str = "",
) -> bool:
    """True when causal evidence shows a V-bottom / session-low rip (not mid-rip coil)."""
    if bool(evidence.get("midRipCoil")):
        return False
    if bool(evidence.get("vRipReady")):
        return True
    rr = str(
        readiness_reason
        or evidence.get("firstLiftReadinessReason")
        or evidence.get("ictBaseReadinessReason")
        or ""
    )
    if rr.startswith("v_rip_session_low"):
        return True
    moment = str(evidence.get("momentType") or "")
    if moment.startswith("v_rip_session_low") or moment == "V":
        return True
    blob = str(evidence.get("reason") or "").lower()
    if "v_rip_session_low" in blob or "fastverticalburst" in blob.replace("_", ""):
        return True
    return False


def _mega_vertical_peak_move(evidence: Mapping[str, Any]) -> float:
    return max(
        _number(evidence.get("peakMovePct")),
        _number(evidence.get("dailyMovePct")),
    )


def elite_mega_vertical_bypass(
    evidence: Mapping[str, Any],
    assessment: Mapping[str, Any],
    *,
    settings: Any = None,
    readiness_reason: str = "",
) -> tuple[bool, str]:
    """Waive elite_v_rip_only / shallow-lift / local cap for expiry mega verticals near base.

    Sep15 NIFTY 23400 PE ₹24→₹100: ELITE v_rip_session_low at 20–27% off base was blocked
    by elite_v_rip_only (EXPLOSIVE setup) and the 20% local-base cap.
    """
    from app.config import get_settings

    settings = settings or get_settings()
    if not bool(getattr(settings, "elite_mega_vertical_bypass_enabled", True)):
        return False, ""

    fast_burst = bool(evidence.get("expiryFastVerticalBurst")) or (
        "fastverticalburst" in str(evidence.get("reason") or "").lower().replace("_", "")
    )
    v_rip = _v_rip_moment_evidence(evidence, readiness_reason=readiness_reason)
    if not fast_burst and not v_rip:
        return False, ""

    tier_u = str(evidence.get("tier") or "").upper()
    if tier_u not in ("ELITE", "EXPLODING", "BUILDING") and not fast_burst:
        return False, ""

    local = _number(assessment.get("localBasePct") or evidence.get("localBaseMovePct"))
    max_local = float(
        getattr(settings, "elite_mega_vertical_bypass_max_local_pct", 27.0) or 27.0
    )
    if local > max_local + 1e-6:
        return False, ""

    peak = _mega_vertical_peak_move(evidence)
    min_peak = float(
        getattr(settings, "elite_mega_vertical_bypass_min_peak_move_pct", 35.0) or 35.0
    )
    min_run = float(
        getattr(settings, "elite_mega_vertical_bypass_min_run_pct", 28.0) or 28.0
    )
    if peak < min(min_peak, min_run) - 1e-6:
        return False, ""

    tag = "expiry_fast_vertical_burst" if fast_burst else "v_rip_mega_vertical"
    return True, tag


def infer_setup_type(
    evidence: Mapping[str, Any],
    moment: Optional[str] = None,
) -> str:
    """Return FTV | V | EXPLOSIVE | OTHER from causal evidence."""
    if _v_rip_moment_evidence(evidence):
        return "V"
    if bool(evidence.get("vRipReady")) and not bool(evidence.get("midRipCoil")):
        return "V"
    if bool(evidence.get("flatThenVertical")):
        return "FTV"
    if moment is None:
        moment = classify_top_moment_type(evidence)
    if moment == "V":
        return "V"
    if moment == "FTV":
        return "FTV"
    tier = str(evidence.get("tier") or "").upper()
    if tier in ("ELITE", "EXPLODING") or moment in ("ELITE", "EXPLODING"):
        return "EXPLOSIVE"
    if bool(evidence.get("buildingRipReady")) or bool(evidence.get("displacement")):
        return "EXPLOSIVE"
    return "OTHER"


def infer_stage(evidence: Mapping[str, Any]) -> str:
    """Return BASE | ARMED | TRIGGERED | EXPANDING."""
    tier = str(evidence.get("tier") or "").upper()
    v3 = _number(evidence.get("velocity3s"))
    if tier in ("ELITE", "EXPLODING") or v3 >= 3.0:
        return "EXPANDING"
    if (
        bool(evidence.get("firstLift"))
        or bool(evidence.get("activeBreakout"))
        or bool(evidence.get("displacement"))
    ):
        return "TRIGGERED"
    if bool(evidence.get("armedBaseLaunch")) or bool(evidence.get("eliteBaseReady")):
        return "ARMED"
    if bool(evidence.get("baseArmed")):
        return "BASE"
    return "BASE"


def elite_score_band(score: float) -> str:
    if score >= 95:
        return "ELITE A+"
    if score >= 90:
        return "ELITE"
    if score >= 80:
        return "WATCH"
    return "NO TRADE"


def compute_elite_score(
    evidence: Mapping[str, Any],
    ranking: Mapping[str, Any],
    *,
    setup: Optional[str] = None,
) -> tuple[float, str, dict[str, float]]:
    """Unified 0–100 EliteScore from causal rank + FTV quality + flow."""
    if setup is None:
        setup = infer_setup_type(evidence)

    parts: dict[str, float] = {}
    rank_score = _number(ranking.get("rankScore"))
    fv_q = _number(evidence.get("flatVerticalQuality"))
    exp_score = _number(evidence.get("explosionScore"))
    local = _number(evidence.get("localBaseMovePct"))
    grade = str(ranking.get("grade") or "C").upper()

    parts["causalRank"] = round(min(40.0, rank_score * 0.4), 1)
    parts["ftvQuality"] = round(min(25.0, fv_q * 0.25), 1)
    parts["momentum"] = round(min(15.0, exp_score * 0.15), 1)
    parts["setupType"] = {"FTV": 12.0, "V": 9.0, "EXPLOSIVE": 6.0}.get(setup, 0.0)

    struct = 0.0
    if evidence.get("armedBaseLaunch") or evidence.get("eliteBaseReady"):
        struct += 5.0
    if evidence.get("baseArmed"):
        struct += 3.0
    if evidence.get("volumeAwaken") or evidence.get("indexHelpersConfirm"):
        struct += 4.0
    parts["structureFlow"] = min(10.0, struct)

    parts["gradeLift"] = {"S": 8.0, "A": 5.0, "B": 0.0, "C": -5.0}.get(grade, -8.0)

    if 5.0 <= local <= 20.0:
        parts["nearBase"] = 5.0
    elif local <= 25.0:
        parts["nearBase"] = 2.0
    elif local > 40.0:
        parts["nearBase"] = -12.0
    elif local > 30.0:
        parts["nearBase"] = -6.0
    else:
        parts["nearBase"] = 0.0

    total = max(0.0, min(100.0, sum(parts.values())))
    return round(total, 1), elite_score_band(total), parts


def build_elite_assessment(
    evidence: Mapping[str, Any],
    ranking: Mapping[str, Any],
    *,
    moment: Optional[str] = None,
) -> dict[str, Any]:
    """Full EliteScore assessment for observability and gating."""
    if moment is None:
        moment = classify_top_moment_type(evidence)
    setup = infer_setup_type(evidence, moment=moment)
    stage = infer_stage(evidence)
    score, band, parts = compute_elite_score(evidence, ranking, setup=setup)
    timing = str(evidence.get("timingAssessment") or "").upper()
    local = _number(evidence.get("localBaseMovePct"))

    return {
        "setup": setup,
        "stage": stage,
        "stageRank": STAGE_RANK.get(stage, 0),
        "setupPriority": SETUP_PRIORITY.get(setup, 9),
        "momentType": moment,
        "eliteScore": score,
        "eliteBand": band,
        "scoreParts": parts,
        "localBasePct": round(local, 2),
        "timing": timing,
        "grade": str(ranking.get("grade") or "").upper(),
    }


def _timing_ok(evidence: Mapping[str, Any]) -> bool:
    timing = str(evidence.get("timingAssessment") or "").upper()
    timing_action = str(evidence.get("timingAction") or "").lower()
    if timing_action in {"block", "reject"}:
        return False
    if timing in {
        "FAILED_LAUNCH",
        "FADED",
        "FADING",
        "EXHAUSTED",
        "NEGATIVE",
        "REJECT",
        "BLOCKED",
        "CHASE",
        "LATE",
    }:
        return False
    return timing in GOOD_TIMING


def top_trades_only_blocks_entry(
    evidence: Mapping[str, Any],
    ranking: Mapping[str, Any],
    assessment: Mapping[str, Any],
    *,
    day_mode: str = "",
    side: str = "",
    state: Any = None,
    snap: Any = None,
    readiness_reason: str = "",
    settings: Any = None,
) -> tuple[bool, str]:
    """Block second-tier explosions — only mustTake or near-base ELITE top bar."""
    from app.config import get_settings
    from app.engines.best_trade_policy import (
        best_trade_near_base_assessment,
        call_at_base_best_trade_fingerprint,
    )
    from app.engines.pe_win_ce_mirror import (
        ce_best_trade_building_tier_ok,
        ce_best_trade_near_base_ok,
        ce_best_trade_top_trades_waiver,
    )
    from app.engines.put_slide_ce_mirror import (
        pe_best_trade_building_tier_ok,
        pe_best_trade_top_trades_waiver,
    )
    from app.engines.best_trade_policy import put_at_base_best_trade_fingerprint

    settings = settings or get_settings()
    if not bool(getattr(settings, "top_trades_only_strict_enabled", True)):
        return False, ""

    if assessment.get("mustTake"):
        return False, ""

    dm = str(day_mode or assessment.get("dayMode") or "").strip().upper()
    side_u = str(side or assessment.get("side") or evidence.get("side") or "").upper()
    if state is not None and snap is not None and side_u:
        from app.engines.aligned_side_guard import session_side_alignment_blocks

        align_blocked, align_reason = session_side_alignment_blocks(
            side_u,
            snap,
            day_mode=dm,
            must_take=bool(assessment.get("mustTake")),
            alert=evidence,
            state=state,
            readiness_reason=readiness_reason,
            settings=settings,
        )
        if align_blocked:
            return True, align_reason or "session_side_not_aligned"
    if bool(getattr(settings, "top_trades_only_block_chop_unless_must_take", True)):
        if dm in _CHOP_DAY_MODES:
            from app.engines.best_trade_policy import (
                symmetric_best_trade_capture_active,
                symmetric_chop_counter_trend_blocks_entry,
            )

            if symmetric_best_trade_capture_active(settings):
                ct_blocked, ct_reason = symmetric_chop_counter_trend_blocks_entry(
                    evidence,
                    assessment,
                    day_mode=dm,
                    side=side_u,
                    snap=snap,
                    state=state,
                    settings=settings,
                )
                if ct_blocked:
                    return True, ct_reason

            if not symmetric_best_trade_capture_active(settings):
                chop_waived = False
                if bool(getattr(settings, "top_trades_only_near_base_waives_chop", True)):
                    if (
                        str(evidence.get("tier") or "").upper() == "ELITE"
                        and best_trade_near_base_assessment(assessment, settings=settings)
                    ):
                        chop_waived = True
                if not chop_waived and side_u == "CALL" and state is not None and snap is not None:
                    sym = str(
                        evidence.get("symbol") or getattr(snap, "symbol", "") or ""
                    ).upper()
                    if bool(getattr(settings, "top_trades_only_ce_at_base_waives_chop", True)):
                        chop_waived = call_at_base_best_trade_fingerprint(
                            evidence,
                            ranking,
                            assessment,
                            state=state,
                            snap=snap,
                            symbol=sym,
                            readiness_reason=readiness_reason,
                            settings=settings,
                        )
                    if not chop_waived:
                        chop_waived = ce_best_trade_top_trades_waiver(
                            evidence,
                            ranking,
                            assessment,
                            day_mode=dm,
                            side=side_u,
                            state=state,
                            snap=snap,
                            readiness_reason=readiness_reason,
                            settings=settings,
                        )
                if not chop_waived and side_u == "PUT" and state is not None and snap is not None:
                    sym = str(
                        evidence.get("symbol") or getattr(snap, "symbol", "") or ""
                    ).upper()
                    if bool(getattr(settings, "top_trades_only_pe_at_base_waives_chop", True)):
                        chop_waived = put_at_base_best_trade_fingerprint(
                            evidence,
                            ranking,
                            assessment,
                            state=state,
                            snap=snap,
                            symbol=sym,
                            readiness_reason=readiness_reason,
                            settings=settings,
                        )
                    if not chop_waived:
                        chop_waived = pe_best_trade_top_trades_waiver(
                            evidence,
                            ranking,
                            assessment,
                            day_mode=dm,
                            side=side_u,
                            state=state,
                            snap=snap,
                            readiness_reason=readiness_reason,
                            settings=settings,
                        )
                if not chop_waived:
                    return True, "top_trades_chop_day_not_must_take"

    if bool(getattr(settings, "top_trades_only_require_elite_tier", True)):
        tier = str(evidence.get("tier") or "").upper()
        if tier != "ELITE":
            from app.engines.live_entry_score import live_entry_moment_waives_exploding_tier

            moment_tier_ok = live_entry_moment_waives_exploding_tier(
                evidence, settings=settings,
            )
            side_for_tier = str(side or assessment.get("side") or "").upper()
            building_ok = ce_best_trade_building_tier_ok(
                evidence,
                ranking,
                assessment,
                day_mode=dm,
                side=side_for_tier,
                state=state,
                snap=snap,
                readiness_reason=readiness_reason,
                settings=settings,
            )
            if not building_ok and side_for_tier == "PUT":
                building_ok = pe_best_trade_building_tier_ok(
                    evidence,
                    ranking,
                    assessment,
                    day_mode=dm,
                    side=side_for_tier,
                    state=state,
                    snap=snap,
                    readiness_reason=readiness_reason,
                    settings=settings,
                )
            if not building_ok and not moment_tier_ok:
                return True, "top_trades_requires_elite_tier"

    if bool(getattr(settings, "top_trades_only_require_near_base_or_must_take", True)):
        from app.engines.best_trade_policy import (
            symmetric_best_trade_capture_active,
            symmetric_near_base_best_ok,
        )

        near_base_ok = symmetric_near_base_best_ok(
            assessment, evidence, settings=settings,
        )
        side_u = str(side or assessment.get("side") or "").upper()
        if (
            not near_base_ok
            and not symmetric_best_trade_capture_active(settings)
            and side_u == "CALL"
            and ce_best_trade_top_trades_waiver(
                evidence,
                ranking,
                assessment,
                day_mode=dm,
                side=side_u,
                state=state,
                snap=snap,
                readiness_reason=readiness_reason,
                settings=settings,
            )
        ):
            near_base_ok = ce_best_trade_near_base_ok(
                assessment, ranking, settings=settings,
            )
        if (
            not near_base_ok
            and not symmetric_best_trade_capture_active(settings)
            and side_u == "PUT"
            and pe_best_trade_top_trades_waiver(
                evidence,
                ranking,
                assessment,
                day_mode=dm,
                side=side_u,
                state=state,
                snap=snap,
                readiness_reason=readiness_reason,
                settings=settings,
            )
        ):
            near_base_ok = symmetric_near_base_best_ok(
                assessment, evidence, settings=settings,
            )
        if not near_base_ok:
            return True, "top_trades_not_near_base_best"
        grade = str(ranking.get("grade") or assessment.get("grade") or "").upper()
        if grade not in ("S", "A"):
            return True, "top_trades_requires_grade_a_or_s"

    return False, ""


def elite_must_take(
    evidence: Mapping[str, Any],
    ranking: Mapping[str, Any],
    assessment: Mapping[str, Any],
    *,
    settings: Any = None,
) -> bool:
    """Grade-S FTV at elite flat-vertical quality near base — bypass weekly cap."""
    from app.config import get_settings

    settings = settings or get_settings()
    if not bool(getattr(settings, "elite_trade_must_take_enabled", True)):
        return False
    min_grade = str(getattr(settings, "elite_trade_must_take_min_grade", "S") or "S").upper()
    if str(ranking.get("grade") or "").upper() != min_grade:
        return False
    if str(assessment.get("setup") or "") != "FTV":
        return False
    fvq = _number(evidence.get("flatVerticalQuality"))
    min_fvq = float(getattr(settings, "elite_trade_must_take_min_fvq", 85.0) or 85.0)
    if fvq < min_fvq:
        return False
    local = _number(evidence.get("localBaseMovePct"))
    max_local = float(
        getattr(settings, "elite_trade_must_take_max_local_base_pct", 15.0) or 15.0
    )
    return local <= max_local + 1e-6


def resolve_elite_session_day_type(
    state: Any = None,
    snapshots: Any = None,
    *,
    day_mode: str = "",
    confidence_tier: str = "",
) -> tuple[str, str]:
    """Resolve (dayMode, dayType) for Elite gate — mirrors live chop/adaptive stack."""
    dm = str(day_mode or "").strip().upper()
    if not dm and snapshots:
        from app.engines.chop_day_guards import resolve_session_day_mode

        dm = str(resolve_session_day_mode(snapshots) or "").upper()
    if not dm and state is not None:
        ds = getattr(state, "dailyStrategy", None) or {}
        if isinstance(ds, dict):
            dm = str(ds.get("dayMode") or "").upper()

    tier = str(confidence_tier or "").upper()
    if not tier and state is not None:
        ds = getattr(state, "dailyStrategy", None) or {}
        if isinstance(ds, dict):
            tier = str(ds.get("confidenceTier") or "").upper()
    if not tier:
        try:
            from app.engines.daily_18pct_strategy import get_session_limits

            limits = get_session_limits()
            tier = str(getattr(limits, "confidenceTier", "") or "MEDIUM").upper()
        except Exception:
            tier = "MEDIUM"

    from app.engines.day_adaptive_engine import classify_day_type

    snaps = snapshots if isinstance(snapshots, dict) else {}
    day_type = classify_day_type(dm, tier, snaps, state=state)
    return dm, str(day_type or "NORMAL").upper()


_MOMENTUM_RALLY_DAY_MODE = "MOMENTUM RALLY"
_BULLISH_DAY_MODE = "BULLISH DAY"
_CHOP_DAY_MODES = frozenset({
    "CHOP DAY",
    "CHOP (PRE-10)",
    "EXPIRY WORST",
    "EXPIRY DAY",
    "CHOP + RALLY",
})
_TREND_DAY_MODES = frozenset({
    _MOMENTUM_RALLY_DAY_MODE,
    _BULLISH_DAY_MODE,
    "BEARISH DAY",
})


def _resolve_side(evidence: Mapping[str, Any], side: str = "") -> str:
    raw = side or evidence.get("side") or ""
    return str(raw).strip().upper()


def elite_side_local_base_cap(
    side: str,
    *,
    settings: Any = None,
    evidence: Mapping[str, Any] | None = None,
    ranking: Mapping[str, Any] | None = None,
    day_mode: str = "",
    assessment: Mapping[str, Any] | None = None,
    state: Any = None,
    snap: Any = None,
) -> float:
    """Return max local-base % for side (CALL tighter than PUT by default)."""
    from app.config import get_settings
    from app.engines.best_trade_policy import (
        call_at_base_best_trade_fingerprint,
        call_momentum_rally_pe_parity_fingerprint,
    )

    settings = settings or get_settings()
    from app.engines.best_trade_policy import symmetric_best_trade_capture_active

    general = float(getattr(settings, "elite_trade_max_local_base_pct", 20.0) or 20.0)
    side_u = str(side or "").upper()
    if evidence is not None:
        try:
            from app.engines.building_ftv_gates import helper_building_rip_top_moment_ok

            if helper_building_rip_top_moment_ok(
                evidence,
                ranking if isinstance(ranking, Mapping) else {},
            ):
                rip_cap = float(
                    getattr(settings, "building_rip_ftv_helper_max_local_pct", 72.0) or 72.0
                )
                return max(general, rip_cap)
        except Exception:
            pass
        try:
            from app.engines.near_base_session_capture import session_capture_local_base_cap_pct

            capture_cap = session_capture_local_base_cap_pct(
                side_u,
                settings=settings,
                evidence=evidence,
                ranking=ranking if isinstance(ranking, Mapping) else None,
                assessment=assessment if isinstance(assessment, Mapping) else None,
                state=state,
                snap=snap,
            )
            if capture_cap is not None:
                return capture_cap
        except Exception:
            pass
    dm = str(day_mode or "").strip().upper()
    base_best_match = False
    mirror_match = False
    if state is not None and snap is not None and evidence is not None:
        symbol = str(evidence.get("symbol") or getattr(snap, "symbol", "") or "").upper()
        if side_u == "CALL":
            try:
                base_best_match = call_at_base_best_trade_fingerprint(
                    evidence,
                    ranking,
                    assessment,
                    state=state,
                    snap=snap,
                    symbol=symbol,
                    settings=settings,
                )
            except Exception:
                base_best_match = False
            if not base_best_match:
                try:
                    from app.engines.pe_win_ce_mirror import call_rally_entry_unlock_fingerprint

                    mirror_match = call_rally_entry_unlock_fingerprint(
                        evidence,
                        ranking,
                        assessment,
                        state=state,
                        snap=snap,
                        symbol=symbol,
                        settings=settings,
                    )
                except Exception:
                    mirror_match = False
        elif side_u == "PUT":
            from app.engines.best_trade_policy import put_at_base_best_trade_fingerprint

            try:
                base_best_match = put_at_base_best_trade_fingerprint(
                    evidence,
                    ranking,
                    assessment,
                    state=state,
                    snap=snap,
                    symbol=symbol,
                    settings=settings,
                )
            except Exception:
                base_best_match = False
            if not base_best_match:
                try:
                    from app.engines.put_slide_ce_mirror import put_slide_entry_unlock_fingerprint

                    mirror_match = put_slide_entry_unlock_fingerprint(
                        evidence,
                        ranking,
                        assessment,
                        state=state,
                        snap=snap,
                        symbol=symbol,
                        settings=settings,
                    )
                except Exception:
                    mirror_match = False
    if base_best_match:
        near_base_cap = float(
            getattr(settings, "best_trade_near_base_max_local_pct", 20.0) or 20.0
        )
        return min(general, near_base_cap)
    parity_match = (
        side_u == "CALL"
        and evidence is not None
        and (
            call_momentum_rally_pe_parity_fingerprint(
                evidence,
                ranking,
                assessment,
                settings=settings,
            )
            or mirror_match
        )
    )
    put_slide_match = side_u == "PUT" and evidence is not None and mirror_match
    all_day_cap = bool(
        getattr(settings, "elite_call_pe_parity_local_cap_all_day_modes_enabled", True)
    )
    if parity_match and (
        all_day_cap or dm == _MOMENTUM_RALLY_DAY_MODE or mirror_match
    ):
        parity_cap = float(
            getattr(
                settings,
                "elite_call_momentum_rally_pe_parity_local_cap_pct",
                15.0,
            )
            or 15.0
        )
        if mirror_match:
            mirror_cap = float(
                getattr(settings, "pe_win_ce_mirror_local_cap_pct", 15.0) or 15.0
            )
            parity_cap = max(parity_cap, mirror_cap)
        return min(general, parity_cap)
    if put_slide_match and all_day_cap:
        mirror_cap = float(
            getattr(settings, "pe_win_ce_mirror_local_cap_pct", 15.0) or 15.0
        )
        return min(general, mirror_cap)
    if side_u == "CALL":
        call_cap = float(getattr(settings, "elite_call_max_local_base_pct", 0.0) or 0.0)
        if call_cap > 0:
            return min(general, call_cap)
    elif side_u == "PUT":
        put_cap = float(getattr(settings, "elite_put_max_local_base_pct", 0.0) or 0.0)
        if put_cap > 0:
            return min(general, put_cap)
    return general


def elite_side_day_mode_blocked(
    side: str,
    day_mode: str,
    *,
    settings: Any = None,
    evidence: Mapping[str, Any] | None = None,
    ranking: Mapping[str, Any] | None = None,
    assessment: Mapping[str, Any] | None = None,
    state: Any = None,
    snap: Any = None,
) -> tuple[bool, str]:
    """Side-specific day-mode blocks (CE/PE symmetric config, EOD-tuned defaults)."""
    from app.config import get_settings
    from app.engines.best_trade_policy import (
        call_momentum_rally_pe_parity_fingerprint,
        symmetric_best_trade_capture_active,
    )

    settings = settings or get_settings()
    if symmetric_best_trade_capture_active(settings):
        return False, ""
    side_u = str(side or "").upper()
    dm = str(day_mode or "").strip().upper()

    if (
        side_u == "CALL"
        and bool(getattr(settings, "elite_call_block_momentum_rally_enabled", False))
        and dm == _MOMENTUM_RALLY_DAY_MODE
    ):
        if evidence is not None:
            from app.engines.building_ftv_gates import helper_building_rip_top_moment_ok

            if helper_building_rip_top_moment_ok(
                evidence,
                ranking if isinstance(ranking, Mapping) else {},
            ):
                return False, ""
            if call_momentum_rally_pe_parity_fingerprint(
                evidence,
                ranking,
                assessment,
                settings=settings,
            ):
                return False, ""
        if state is not None and snap is not None and evidence is not None:
            from app.engines.best_trade_policy import call_at_base_best_trade_fingerprint
            from app.engines.pe_win_ce_mirror import call_rally_entry_unlock_fingerprint

            symbol = str(evidence.get("symbol") or getattr(snap, "symbol", "") or "").upper()
            if call_at_base_best_trade_fingerprint(
                evidence,
                ranking,
                assessment,
                state=state,
                snap=snap,
                symbol=symbol,
                settings=settings,
            ) or call_rally_entry_unlock_fingerprint(
                evidence,
                ranking,
                assessment,
                state=state,
                snap=snap,
                symbol=symbol,
                settings=settings,
            ):
                return False, ""
        return True, "elite_call_momentum_rally_blocked"

    if (
        side_u == "PUT"
        and bool(getattr(settings, "elite_put_block_bullish_day_enabled", False))
        and dm == _BULLISH_DAY_MODE
    ):
        if evidence is not None:
            from app.engines.building_ftv_gates import helper_building_rip_top_moment_ok

            if helper_building_rip_top_moment_ok(
                evidence,
                ranking if isinstance(ranking, Mapping) else {},
            ):
                return False, ""
        if state is not None and snap is not None and evidence is not None:
            from app.engines.best_trade_policy import put_at_base_best_trade_fingerprint
            from app.engines.put_slide_ce_mirror import put_slide_entry_unlock_fingerprint

            symbol = str(evidence.get("symbol") or getattr(snap, "symbol", "") or "").upper()
            if put_at_base_best_trade_fingerprint(
                evidence,
                ranking,
                assessment,
                state=state,
                snap=snap,
                symbol=symbol,
                settings=settings,
            ) or put_slide_entry_unlock_fingerprint(
                evidence,
                ranking,
                assessment,
                state=state,
                snap=snap,
                symbol=symbol,
                settings=settings,
            ):
                return False, ""
        return True, "elite_put_bullish_day_blocked"

    return False, ""


def elite_perfect_score_blocked(
    score: float,
    local_base_pct: float,
    *,
    settings: Any = None,
    call_capture_waive: bool = False,
) -> tuple[bool, str]:
    """Block rounded score=100 chase entries unless still near base."""
    from app.config import get_settings

    settings = settings or get_settings()
    if call_capture_waive:
        near_cap = float(
            getattr(settings, "best_trade_near_base_max_local_pct", 20.0) or 20.0
        )
        if local_base_pct <= near_cap + 1e-6:
            return False, ""
    if not bool(getattr(settings, "elite_trade_block_perfect_score_enabled", True)):
        return False, ""
    threshold = float(
        getattr(settings, "elite_trade_perfect_score_threshold", 99.95) or 99.95
    )
    max_local = float(
        getattr(settings, "elite_trade_perfect_score_max_local_pct", 15.0) or 15.0
    )
    if score >= threshold - 1e-6 and local_base_pct > max_local + 1e-6:
        return True, "elite_perfect_score_chase_blocked"
    return False, ""


def _lift_confirmed(evidence: Mapping[str, Any]) -> bool:
    return bool(
        evidence.get("firstLift")
        or evidence.get("activeBreakout")
        or evidence.get("displacement")
    )


_NEAR_STRIKE_FVQ_BYPASS_MOMENTS = frozenset(
    {"armed_base_launch", "v_rip_session_low", "first_lift_local_base"}
)


def _near_strike_fvq_bypass_eligible(
    evidence: Mapping[str, Any],
    assessment: Mapping[str, Any],
    ranking: Mapping[str, Any] | None,
    *,
    settings: Any,
    readiness_reason: str = "",
) -> bool:
    """Cautious FVQ chase relief: grade-S near-strike V/FTV launch with confirmed lift."""
    if not bool(getattr(settings, "elite_fvq_near_strike_bypass_enabled", True)):
        return False

    grade = str((ranking or {}).get("grade") or evidence.get("causalGrade") or "").upper()
    if not grade and isinstance(evidence, dict):
        from app.engines.rally_capture import infer_alert_causal_grade

        grade = infer_alert_causal_grade(evidence, ranking=ranking)
    min_grade = str(
        getattr(settings, "elite_fvq_near_strike_bypass_min_grade", "S") or "S"
    ).upper()
    from app.engines.rally_capture import _grade_meets_min

    if not _grade_meets_min(grade, min_grade):
        return False

    tier = str(evidence.get("tier") or "").upper()
    if tier not in ("ELITE", "EXPLODING"):
        return False

    setup = str(assessment.get("setup") or infer_setup_type(evidence))
    if setup not in ("V", "FTV"):
        return False

    if not _lift_confirmed(evidence):
        return False

    rr = str(
        readiness_reason
        or evidence.get("firstLiftReadinessReason")
        or evidence.get("ictBaseReadinessReason")
        or ""
    )
    moment = str(evidence.get("momentType") or "")
    has_launch_signal = (
        bool(evidence.get("armedBaseLaunch"))
        or moment in _NEAR_STRIKE_FVQ_BYPASS_MOMENTS
        or rr.startswith("v_rip_session_low")
    )
    if not has_launch_signal:
        return False

    moneyness = str(evidence.get("moneyness") or "").upper()
    if moneyness == "ITM":
        return False

    steps = _number(evidence.get("strikeStepsFromAtm"))
    max_steps = int(
        getattr(settings, "elite_fvq_near_strike_bypass_max_steps", 2) or 2
    )
    if steps <= 0 or steps > max_steps + 1e-6:
        return False

    local = _number(assessment.get("localBasePct"))
    max_local = float(
        getattr(settings, "elite_fvq_near_strike_bypass_max_local_pct", 15.0) or 15.0
    )
    if local > max_local + 1e-6:
        return False

    return True


def _effective_fvq_ceiling(
    evidence: Mapping[str, Any],
    assessment: Mapping[str, Any],
    *,
    settings: Any = None,
    side: str = "",
    ranking: Mapping[str, Any] | None = None,
    readiness_reason: str = "",
) -> float:
    """Default FVQ ceiling with calibrated PUT V-RIP near-base lift path."""
    from app.config import get_settings

    settings = settings or get_settings()
    ceiling = float(getattr(settings, "elite_trade_block_fvq_above", 0.0) or 0.0)
    if ceiling <= 0:
        return 0.0
    side_u = str(side or evidence.get("side") or "").upper()
    setup = str(assessment.get("setup") or infer_setup_type(evidence))
    local = _number(assessment.get("localBasePct"))
    lift_max = float(
        getattr(settings, "elite_fvq_put_v_rip_lift_max_local_pct", 15.0) or 15.0
    )
    lift_ceiling = float(
        getattr(settings, "elite_fvq_put_v_rip_lift_ceiling", 85.0) or 85.0
    )
    if (
        side_u == "PUT"
        and setup == "V"
        and _lift_confirmed(evidence)
        and local <= lift_max + 1e-6
        and lift_ceiling > ceiling + 1e-6
    ):
        ceiling = lift_ceiling

    bypass_ceiling = float(
        getattr(settings, "elite_fvq_near_strike_bypass_ceiling", 0.0) or 0.0
    )
    if (
        bypass_ceiling > 0
        and _near_strike_fvq_bypass_eligible(
            evidence,
            assessment,
            ranking,
            settings=settings,
            readiness_reason=readiness_reason,
        )
        and bypass_ceiling > ceiling + 1e-6
    ):
        return bypass_ceiling
    return ceiling


def elite_fvq_chase_blocked(
    evidence: Mapping[str, Any],
    *,
    settings: Any = None,
    must_take: bool = False,
    readiness_reason: str = "",
    assessment: Mapping[str, Any] | None = None,
    side: str = "",
    ranking: Mapping[str, Any] | None = None,
) -> tuple[bool, str]:
    """Block entries with flatVerticalQuality above ceiling (EOD: 80+ chase loses)."""
    from app.config import get_settings
    from app.engines.building_ftv_gates import ARMED_BASE_GRADE_A_READY_REASONS

    settings = settings or get_settings()
    if must_take:
        return False, ""
    from app.engines.live_entry_score import live_entry_best_trade_capture_active

    if (
        bool(getattr(settings, "live_entry_best_trade_capture_waives_fvq_chase", True))
        and live_entry_best_trade_capture_active(
            evidence, settings=settings, require_explicit_live=True,
        )
    ):
        return False, ""
    rr = str(
        readiness_reason
        or evidence.get("firstLiftReadinessReason")
        or evidence.get("ictBaseReadinessReason")
        or ""
    )
    if rr in ARMED_BASE_GRADE_A_READY_REASONS:
        return False, ""
    assess = assessment or build_elite_assessment(evidence, ranking or {})
    ceiling = _effective_fvq_ceiling(
        evidence,
        assess,
        settings=settings,
        side=side,
        ranking=ranking,
        readiness_reason=readiness_reason,
    )
    if ceiling <= 0:
        return False, ""
    fvq = _number(evidence.get("flatVerticalQuality"))
    if fvq > ceiling + 1e-6:
        return True, "elite_fvq_chase_above_ceiling"
    return False, ""


def elite_call_chop_shallow_blocked(
    side: str,
    day_mode: str,
    local_base_pct: float,
    *,
    settings: Any = None,
    mirror_waived: bool = False,
    rally_unlock_armed: bool = False,
) -> tuple[bool, str]:
    """Block CALL entries on chop days while still very near base."""
    from app.config import get_settings
    from app.engines.best_trade_policy import symmetric_best_trade_capture_active

    settings = settings or get_settings()
    if symmetric_best_trade_capture_active(settings):
        return False, ""
    if (
        mirror_waived
        and bool(getattr(settings, "pe_win_ce_mirror_waive_chop_shallow", True))
    ) or (
        rally_unlock_armed
        and bool(getattr(settings, "call_rally_unlock_waive_chop_shallow", True))
    ):
        return False, ""
    if not bool(getattr(settings, "elite_call_chop_shallow_block_enabled", True)):
        return False, ""
    if str(side or "").upper() != "CALL":
        return False, ""
    dm = str(day_mode or "").strip().upper()
    if dm not in _CHOP_DAY_MODES and "CHOP" not in dm:
        return False, ""
    max_local = float(
        getattr(settings, "elite_call_chop_shallow_max_local_pct", 10.0) or 10.0
    )
    if local_base_pct <= max_local + 1e-6:
        return True, "elite_call_chop_shallow_blocked"
    return False, ""


def elite_v_rip_shallow_lift_blocked(
    evidence: Mapping[str, Any],
    assessment: Mapping[str, Any],
    *,
    settings: Any = None,
    readiness_reason: str = "",
) -> tuple[bool, str]:
    """V-RIP near base must show firstLift — tier breakout alone is not enough."""
    from app.config import get_settings
    from app.engines.building_ftv_gates import ARMED_BASE_GRADE_A_READY_REASONS

    settings = settings or get_settings()
    if not bool(getattr(settings, "elite_v_rip_shallow_require_first_lift_enabled", True)):
        return False, ""
    if str(assessment.get("setup") or "") != "V":
        return False, ""
    if bool(evidence.get("armedBaseLaunch")):
        return False, ""
    rr = str(
        readiness_reason
        or evidence.get("firstLiftReadinessReason")
        or ""
    )
    if rr in ARMED_BASE_GRADE_A_READY_REASONS:
        return False, ""
    max_local = float(
        getattr(settings, "elite_trade_shallow_lift_max_local_pct", 10.0) or 10.0
    )
    local = _number(assessment.get("localBasePct"))
    if local > max_local + 1e-6:
        return False, ""
    if bool(evidence.get("firstLift") or evidence.get("ictFirstLift")):
        return False, ""
    return True, "elite_v_rip_shallow_first_lift_blocked"


def elite_shallow_lift_blocked(
    evidence: Mapping[str, Any],
    assessment: Mapping[str, Any],
    *,
    settings: Any = None,
) -> tuple[bool, str]:
    """Block very shallow local-base entries until stage confirms lift (not first tick)."""
    from app.config import get_settings

    settings = settings or get_settings()
    if not bool(getattr(settings, "elite_trade_shallow_lift_block_enabled", True)):
        return False, ""
    max_local = float(
        getattr(settings, "elite_trade_shallow_lift_max_local_pct", 10.0) or 10.0
    )
    local = _number(assessment.get("localBasePct"))
    if local > max_local + 1e-6:
        return False, ""
    if _lift_confirmed(evidence):
        return False, ""
    return True, "elite_shallow_first_lift_blocked"


def elite_milestone_depth_blocked(
    evidence: Mapping[str, Any],
    *,
    settings: Any = None,
) -> tuple[bool, str]:
    """Require minimum radar milestone depth when count is present on evidence."""
    from app.config import get_settings

    settings = settings or get_settings()
    min_depth = int(getattr(settings, "elite_trade_min_milestone_depth", 0) or 0)
    if min_depth <= 0:
        return False, ""
    if "milestoneCount" not in evidence:
        return False, ""
    count = int(evidence.get("milestoneCount") or 0)
    if count < min_depth:
        return True, "elite_milestone_depth_below_min"
    return False, ""


def elite_win_rate_gate_summary(*, settings: Any = None) -> dict[str, Any]:
    """Observability for deployment HUD — win-rate gate knobs."""
    from app.config import get_settings

    settings = settings or get_settings()
    return {
        "maxLocalBasePct": float(
            getattr(settings, "elite_trade_max_local_base_pct", 20.0) or 20.0
        ),
        "callMaxLocalBasePct": float(
            getattr(settings, "elite_call_max_local_base_pct", 10.0) or 10.0
        ),
        "putMaxLocalBasePct": float(
            getattr(settings, "elite_put_max_local_base_pct", 0.0) or 0.0
        ),
        "callBlockMomentumRally": bool(
            getattr(settings, "elite_call_block_momentum_rally_enabled", False)
        ),
        "callMomentumRallyPeParityBypass": bool(
            getattr(settings, "elite_call_momentum_rally_pe_parity_bypass_enabled", True)
        ),
        "callMomentumRallyPeParityLocalCapPct": float(
            getattr(
                settings,
                "elite_call_momentum_rally_pe_parity_local_cap_pct",
                15.0,
            )
            or 15.0
        ),
        "callPeParityBypassBearishBreadth": bool(
            getattr(settings, "elite_call_pe_parity_bypass_bearish_breadth_enabled", True)
        ),
        "callPeParityBypassDirectionalLock": bool(
            getattr(settings, "elite_call_pe_parity_bypass_directional_lock_enabled", True)
        ),
        "callPeParityLocalCapAllDayModes": bool(
            getattr(settings, "elite_call_pe_parity_local_cap_all_day_modes_enabled", True)
        ),
        "peWinCeMirrorEnabled": bool(
            getattr(settings, "pe_win_ce_mirror_enabled", True)
        ),
        "peWinCeMirrorMinScore": float(
            getattr(settings, "pe_win_ce_mirror_min_elite_score", 85.0) or 85.0
        ),
        "putBlockBullishDay": bool(
            getattr(settings, "elite_put_block_bullish_day_enabled", False)
        ),
        "blockPerfectScore": bool(
            getattr(settings, "elite_trade_block_perfect_score_enabled", True)
        ),
        "perfectScoreMaxLocalPct": float(
            getattr(settings, "elite_trade_perfect_score_max_local_pct", 15.0) or 15.0
        ),
        "vRipOnly": bool(getattr(settings, "elite_trade_v_rip_only_enabled", True)),
        "blockFvqAbove": float(getattr(settings, "elite_trade_block_fvq_above", 80.0) or 80.0),
        "shallowLiftBlock": bool(
            getattr(settings, "elite_trade_shallow_lift_block_enabled", True)
        ),
        "shallowLiftMaxLocalPct": float(
            getattr(settings, "elite_trade_shallow_lift_max_local_pct", 10.0) or 10.0
        ),
        "minMilestoneDepth": int(getattr(settings, "elite_trade_min_milestone_depth", 0) or 0),
        "callChopShallowBlock": bool(
            getattr(settings, "elite_call_chop_shallow_block_enabled", True)
        ),
        "vRipShallowRequireFirstLift": bool(
            getattr(settings, "elite_v_rip_shallow_require_first_lift_enabled", True)
        ),
        "fvqPutVRipLiftCeiling": float(
            getattr(settings, "elite_fvq_put_v_rip_lift_ceiling", 85.0) or 85.0
        ),
        "trendDayBonusSlot": bool(
            getattr(settings, "elite_trend_day_bonus_slot_enabled", True)
        ),
    }


def elite_trend_day_bonus_allowed(
    assessment: Mapping[str, Any],
    *,
    settings: Any = None,
) -> bool:
    """True when this entry qualifies for the extra trend-day weekly slot."""
    from app.config import get_settings

    settings = settings or get_settings()
    if not bool(getattr(settings, "elite_trend_day_bonus_slot_enabled", True)):
        return False
    min_score = float(
        getattr(settings, "elite_trend_day_bonus_min_score", 98.0) or 98.0
    )
    if float(assessment.get("eliteScore") or 0) < min_score - 1e-6:
        return False
    modes_raw = str(
        getattr(settings, "elite_trend_day_bonus_day_modes", "") or ""
    )
    allowed = {
        m.strip().upper()
        for m in modes_raw.split(",")
        if m.strip()
    } or _TREND_DAY_MODES
    dm = str(assessment.get("dayMode") or "").strip().upper()
    return dm in allowed


def elite_worst_day_type_blocked(
    day_type: str,
    *,
    day_mode: str = "",
    settings: Any = None,
) -> tuple[bool, str]:
    """True when MOMENTUM RALLY + WORST dayType should block Elite entry.

    CHOP + RALLY sessions can still classify as WORST dayType but remain tradable
    (Sep EOD: that bucket was +₹214k vs MOMENTUM RALLY/WORST −₹1.45M).
    """
    from app.config import get_settings

    settings = settings or get_settings()
    if not bool(getattr(settings, "elite_trade_block_worst_day_type_enabled", True)):
        return False, ""
    if str(day_type or "").upper() != "WORST":
        return False, ""
    dm = str(day_mode or "").strip().upper()
    if dm == _MOMENTUM_RALLY_DAY_MODE:
        return True, "elite_momentum_rally_worst_blocked"
    return False, ""


def _chase_gate_shadow_bypass(reason: str, evidence: Mapping[str, Any], side: str) -> bool:
    """True only inside a chase-shadow run that asked to skip this gate. Live: always False."""
    from app.engines.shadow_context import chase_bypass

    sym = str(evidence.get("symbol") or "").upper()
    return chase_bypass(reason, f"{sym}:{str(side or '').upper()}")


def _with_day_chase_waive(reason: str, evidence: Mapping[str, Any], side: str, snap: Any) -> bool:
    """Index positioned for the trade and barely off its open: this chase block steps aside."""
    from app.engines.with_day_waivers import with_day_chase_waiver

    sym = str(evidence.get("symbol") or getattr(snap, "symbol", "") or "").upper()
    ok, _meta = with_day_chase_waiver(sym, side, snap, reason=reason)
    return ok or _dip_recovery_chase_waive(reason, evidence, side, snap)


def _dip_recovery_chase_waive(
    reason: str, evidence: Mapping[str, Any], side: str, snap: Any = None,
) -> bool:
    """Same contract was cancelled for a dipping premium; it is now 8–25 % off that low."""
    try:
        from app.engines.dip_recovery_waiver import dip_recovery_chase_waiver

        sym = str(evidence.get("symbol") or getattr(snap, "symbol", "") or "").upper()
        ok, _meta = dip_recovery_chase_waiver(
            sym, side, evidence.get("strike"),
            reason=reason, premium=evidence.get("premium"),
        )
        return bool(ok)
    except Exception:  # pragma: no cover - a waiver must never break the entry rule
        return False


def _note_live_chase_block(reason: str, evidence: Mapping[str, Any], side: str) -> None:
    """Arm the chase shadow when a live (non-shadow) chase gate blocks a top-tier pick."""
    try:
        from app.engines.chase_shadow import note_live_chase_block

        note_live_chase_block(
            reason,
            str(evidence.get("symbol") or ""),
            side,
            str(evidence.get("tier") or ""),
        )
    except Exception:  # pragma: no cover - shadow must never break trading
        pass


def elite_entry_allowed(
    evidence: Mapping[str, Any],
    ranking: Mapping[str, Any],
    *,
    settings: Any = None,
    readiness_reason: str = "",
    day_mode: str = "",
    day_type: str = "",
    state: Any = None,
    snapshots: Any = None,
    confidence_tier: str = "",
    side: str = "",
) -> tuple[bool, str, dict[str, Any]]:
    """True when candidate passes the unified EliteScore entry rule."""
    from app.config import get_settings

    settings = settings or get_settings()

    resolved_mode, resolved_type = resolve_elite_session_day_type(
        state,
        snapshots,
        day_mode=day_mode or str(evidence.get("dayMode") or ""),
        confidence_tier=confidence_tier,
    )
    if day_type:
        resolved_type = str(day_type).upper()

    blocked, block_reason = elite_worst_day_type_blocked(
        resolved_type,
        day_mode=resolved_mode,
        settings=settings,
    )
    if blocked:
        assessment = build_elite_assessment(evidence, ranking)
        assessment = {
            **assessment,
            "dayMode": resolved_mode,
            "dayType": resolved_type,
        }
        return False, block_reason, assessment

    resolved_side = _resolve_side(
        evidence,
        side or str(ranking.get("side") or ""),
    )
    pre_assessment = build_elite_assessment(evidence, ranking)
    mirror_snap = None
    if isinstance(snapshots, dict):
        mirror_snap = snapshots.get(str(evidence.get("symbol") or "").upper())
        if mirror_snap is None:
            for _sym, _snap in snapshots.items():
                if str(_sym).upper() == str(evidence.get("symbol") or "").upper():
                    mirror_snap = _snap
                    break
    side_blocked, side_block_reason = elite_side_day_mode_blocked(
        resolved_side,
        resolved_mode,
        settings=settings,
        evidence=evidence,
        ranking=ranking,
        assessment=pre_assessment,
        state=state,
        snap=mirror_snap,
    )
    if side_blocked:
        assessment = build_elite_assessment(evidence, ranking)
        assessment = {
            **assessment,
            "dayMode": resolved_mode,
            "dayType": resolved_type,
            "side": resolved_side,
        }
        return False, side_block_reason, assessment

    from app.engines.building_ftv_gates import (
        building_armed_base_grade_a_top_moment_ok,
        building_coil_pad_grade_a_top_moment_ok,
        helper_building_rip_top_moment_ok,
    )

    if (
        helper_building_rip_top_moment_ok(
            evidence, ranking, readiness_reason=readiness_reason,
        )
        or building_armed_base_grade_a_top_moment_ok(
            evidence, ranking, readiness_reason=readiness_reason,
        )
        or building_coil_pad_grade_a_top_moment_ok(
            evidence, ranking, readiness_reason=readiness_reason,
        )
    ):
        assessment = build_elite_assessment(evidence, ranking)
        assessment = {
            **assessment,
            "mustTake": elite_must_take(evidence, ranking, assessment, settings=settings),
            "legacyBypass": "building_ftv_gate",
            "dayMode": resolved_mode,
            "dayType": resolved_type,
            "side": resolved_side,
        }
        blocked, block_reason = top_trades_only_blocks_entry(
            evidence,
            ranking,
            assessment,
            day_mode=resolved_mode,
            side=resolved_side,
            state=state,
            snap=mirror_snap,
            readiness_reason=readiness_reason,
            settings=settings,
        )
        if blocked:
            return False, block_reason, assessment
        return True, "ok", assessment

    assessment = build_elite_assessment(evidence, ranking)
    assessment = {**assessment, "dayMode": resolved_mode, "dayType": resolved_type}

    mega_ok, mega_tag = elite_mega_vertical_bypass(
        evidence,
        assessment,
        settings=settings,
        readiness_reason=readiness_reason,
    )
    if mega_ok:
        assessment = {**assessment, "megaVerticalBypass": mega_tag}

    from app.engines.building_ftv_gates import helper_building_rip_top_moment_ok

    building_rip_helper_ok = helper_building_rip_top_moment_ok(
        evidence, ranking, readiness_reason=readiness_reason,
    )
    if building_rip_helper_ok:
        assessment = {**assessment, "buildingRipHelperTopMoment": True}

    min_score = float(getattr(settings, "elite_trade_min_score", 90.0) or 90.0)
    from app.engines.live_entry_score import live_entry_moment_active

    if live_entry_moment_active(evidence, settings=settings):
        moment_floor = float(
            getattr(settings, "live_entry_moment_elite_score_floor", 84.0) or 84.0
        )
        min_score = min(min_score, moment_floor)
    from app.engines.live_entry_score import (
        live_entry_best_trade_capture_active,
        live_entry_scores_from_evidence,
    )

    best_capture = live_entry_best_trade_capture_active(
        evidence, settings=settings, require_explicit_live=True,
    )
    if best_capture:
        capture_floor = float(
            getattr(settings, "live_entry_best_trade_capture_elite_score_floor", 78.0)
            or 78.0
        )
        min_score = min(min_score, capture_floor)
    if mirror_snap is not None:
        from app.engines.index_slide_capture_lane import index_slide_capture_elite_floor
        from datetime import datetime
        from zoneinfo import ZoneInfo

        _ist = ZoneInfo("Asia/Kolkata")
        slide_floor = index_slide_capture_elite_floor(
            evidence,
            snap=mirror_snap,
            when=datetime.now(_ist),
            settings=settings,
        )
        if slide_floor is not None:
            min_score = min(min_score, slide_floor)
            assessment = {**assessment, "indexSlideCaptureEliteFloor": slide_floor}
    mirror_active = False
    rally_unlock_armed = False
    rally_fingerprint_active = False
    index_rally_flip_ok = False
    chop_rally_capture_armed = False
    flip_capture_waive = False
    symbol_u = str(evidence.get("symbol") or "").upper()
    if state is not None and mirror_snap is not None and symbol_u == "NIFTY":
        from app.engines.nifty_expiry_flip_capture import nifty_expiry_flip_capture_armed

        _flip_armed, _flip_reason, _flip_meta = nifty_expiry_flip_capture_armed(
            symbol_u,
            resolved_side,
            mirror_snap,
            state=state,
            alert=evidence if isinstance(evidence, Mapping) else None,
        )
        flip_capture_waive = _flip_armed
    if resolved_side == "CALL" and state is not None and mirror_snap is not None:
        from app.engines.best_trade_policy import call_at_base_best_trade_fingerprint
        from app.engines.pe_win_ce_mirror import (
            call_ce_base_context_armed,
            call_rally_entry_unlock_fingerprint,
            legacy_chop_rally_call_capture_armed,
        )

        symbol = symbol_u or str(
            evidence.get("symbol") or getattr(mirror_snap, "symbol", "") or ""
        ).upper()
        rally_unlock_armed = call_ce_base_context_armed(
            state,
            mirror_snap,
            symbol,
            evidence,
            readiness_reason=readiness_reason,
            settings=settings,
        )[0]
        mirror_active = call_at_base_best_trade_fingerprint(
            evidence,
            ranking,
            assessment,
            state=state,
            snap=mirror_snap,
            symbol=symbol,
            readiness_reason=readiness_reason,
            settings=settings,
        )
        rally_fingerprint_active = call_rally_entry_unlock_fingerprint(
            evidence,
            ranking,
            assessment,
            state=state,
            snap=mirror_snap,
            symbol=symbol,
            readiness_reason=readiness_reason,
            settings=settings,
        )
        from app.engines.index_rally_side_flip import index_rally_side_flip_bypass

        flip_ok, _, _ = index_rally_side_flip_bypass(symbol, "CALL", mirror_snap)
        index_rally_flip_ok = flip_ok
        chop_rally_capture_armed = legacy_chop_rally_call_capture_armed(
            evidence,
            ranking,
            assessment,
            day_mode=resolved_mode,
            state=state,
            snap=mirror_snap,
            symbol=symbol,
            readiness_reason=readiness_reason,
            settings=settings,
        )
        if (
            mirror_active
            or rally_fingerprint_active
            or rally_unlock_armed
            or index_rally_flip_ok
            or chop_rally_capture_armed
        ):
            relaxed = float(
                getattr(settings, "best_trade_near_base_min_elite_score", 90.0) or 90.0
            )
            if rally_fingerprint_active or index_rally_flip_ok or chop_rally_capture_armed:
                relaxed = min(
                    relaxed,
                    float(getattr(settings, "pe_win_ce_mirror_min_elite_score", 85.0) or 85.0),
                )
            min_score = min(min_score, relaxed)
    from app.engines.sep917_legacy_profile import legacy_call_capture_elite_waives_active

    call_capture_waive = bool(
        resolved_side == "CALL"
        and (
            flip_capture_waive
            or (
                legacy_call_capture_elite_waives_active(settings)
                and (
                    mirror_active
                    or rally_fingerprint_active
                    or rally_unlock_armed
                    or index_rally_flip_ok
                    or chop_rally_capture_armed
                )
            )
        )
    )
    if call_capture_waive:
        capture_floor = float(
            getattr(settings, "live_entry_best_trade_capture_elite_score_floor", 78.0)
            or 78.0
        )
        min_score = min(
            min_score,
            float(getattr(settings, "pe_win_ce_mirror_min_elite_score", 85.0) or 85.0),
            capture_floor,
        )
    if resolved_side == "CALL" and mirror_snap is not None:
        from app.engines.best_trade_policy import call_atm_itm_base_capture_from_evidence

        strike = float(
            evidence.get("strike")
            or assessment.get("strike")
            or 0
        )
        if call_atm_itm_base_capture_from_evidence(
            evidence,
            mirror_snap,
            side="CALL",
            strike=strike,
            readiness_reason=readiness_reason,
            settings=settings,
        ):
            atm_floor = float(
                getattr(settings, "call_atm_itm_base_elite_score_floor", 76.0) or 76.0
            )
            min_score = min(min_score, atm_floor)
    if building_rip_helper_ok:
        rip_floor = float(
            getattr(settings, "building_rip_helper_min_elite_score", 84.0) or 84.0
        )
        min_score = min(min_score, rip_floor)
        from app.engines.live_entry_score import live_entry_scores_from_evidence

        live, _radar = live_entry_scores_from_evidence(evidence)
        score_blend = max(
            float(assessment.get("eliteScore") or 0),
            live,
            float(evidence.get("radarExplosionScore") or evidence.get("explosionScore") or 0),
        )
        assessment = {**assessment, "eliteScore": score_blend}
    flip_sess_floor, flip_sess_meta = (None, {})
    from app.engines.index_flip_session_low_capture import index_flip_session_low_elite_floor

    flip_sess_floor, flip_sess_meta = index_flip_session_low_elite_floor(
        evidence,
        mirror_snap,
        resolved_side,
        settings=settings,
        readiness_reason=readiness_reason,
    )
    if flip_sess_floor is not None:
        min_score = min(min_score, flip_sess_floor)
        assessment = {
            **assessment,
            "indexFlipSessionLowCapture": flip_sess_meta,
            "indexFlipSessionLowEliteFloor": flip_sess_floor,
        }
        assessment["eliteScore"] = max(
            float(assessment.get("eliteScore") or 0),
            flip_sess_floor,
        )
    max_local = elite_side_local_base_cap(
        resolved_side,
        settings=settings,
        evidence=evidence,
        ranking=ranking,
        day_mode=resolved_mode,
        assessment=assessment,
        state=state,
        snap=mirror_snap,
    )
    if mega_ok and bool(
        getattr(settings, "elite_mega_vertical_bypass_extend_local_cap", True)
    ):
        mega_cap = float(
            getattr(settings, "elite_mega_vertical_bypass_max_local_pct", 27.0) or 27.0
        )
        max_local = max(max_local, mega_cap)
    min_stage = str(getattr(settings, "elite_trade_min_stage", "ARMED") or "ARMED").upper()
    min_stage_rank = STAGE_RANK.get(min_stage, STAGE_RANK["ARMED"])

    setup = str(assessment.get("setup") or "")
    if setup not in VALID_SETUPS:
        return False, "elite_setup_not_ftv_v_or_explosive", assessment

    from app.engines.best_trade_policy import elite_base_setup_allowed

    fresh_base_reentry = False
    adjacent_continuation = False
    if state is not None and bool(
        getattr(settings, "same_strike_post_win_fresh_base_reentry_enabled", True)
    ):
        from app.engines.session_mode_feedback import (
            same_strike_post_win_fresh_base_reentry,
        )

        try:
            strike_v = float(evidence.get("strike") or 0)
        except (TypeError, ValueError):
            strike_v = 0.0
        try:
            prem_v = float(evidence.get("premium") or 0)
        except (TypeError, ValueError):
            prem_v = 0.0
        try:
            v3 = float(evidence.get("velocity3s") or evidence.get("velocity_3s") or 0)
        except (TypeError, ValueError):
            v3 = 0.0
        alert_d = dict(evidence) if isinstance(evidence, Mapping) else None
        fresh_base_reentry, _fresh_meta = same_strike_post_win_fresh_base_reentry(
            state,
            symbol=str(evidence.get("symbol") or ""),
            side=resolved_side,
            strike=strike_v,
            premium=prem_v,
            velocity_3s=v3,
            alert=alert_d,
        )
        if fresh_base_reentry:
            assessment = {
                **assessment,
                "sameStrikePostWinFreshBase": True,
                "sameStrikePostWinFreshBaseMeta": dict(_fresh_meta),
            }
    if state is not None and not fresh_base_reentry and bool(
        getattr(settings, "adjacent_strike_post_peak_keep_continuation_enabled", True)
    ):
        from app.engines.session_mode_feedback import (
            adjacent_strike_post_peak_keep_continuation,
        )

        try:
            strike_v = float(evidence.get("strike") or 0)
        except (TypeError, ValueError):
            strike_v = 0.0
        try:
            prem_v = float(evidence.get("premium") or 0)
        except (TypeError, ValueError):
            prem_v = 0.0
        try:
            v3 = float(evidence.get("velocity3s") or evidence.get("velocity_3s") or 0)
        except (TypeError, ValueError):
            v3 = 0.0
        alert_d = dict(evidence) if isinstance(evidence, Mapping) else None
        adjacent_continuation, _adj_meta = adjacent_strike_post_peak_keep_continuation(
            state,
            symbol=str(evidence.get("symbol") or ""),
            side=resolved_side,
            strike=strike_v,
            premium=prem_v,
            velocity_3s=v3,
            alert=alert_d,
        )
        if adjacent_continuation:
            assessment = {
                **assessment,
                "adjacentStrikePeakKeepContinuation": True,
                **_adj_meta,
            }

    flip_chase_waive = False
    if flip_capture_waive:
        _flip_local = _number(assessment.get("localBasePct"))
        _flip_chase_cap = float(
            getattr(settings, "nifty_expiry_flip_capture_max_chase_local_base_pct", 48.0)
            or 48.0
        )
        flip_chase_waive = 0 < _flip_local <= _flip_chase_cap + 1e-6
    from app.engines.index_continuation_rally_near_miss import (
        index_continuation_rally_elite_chase_waive_active,
    )

    index_cont_elite_chase = index_continuation_rally_elite_chase_waive_active(
        dict(evidence) if isinstance(evidence, Mapping) else evidence,
        day_mode=resolved_mode,
        settings=settings,
        snap=mirror_snap,
    )
    if index_cont_elite_chase:
        assessment = {**assessment, "indexContinuationRallyEliteChaseWaive": True}
    steady_climb_waive = False
    _steady_meta: dict[str, Any] = {}
    if mirror_snap is not None:
        from app.engines.call_steady_climb import evaluate_call_steady_climb

        try:
            steady_climb_waive, _steady_meta = evaluate_call_steady_climb(
                str(evidence.get("symbol") or getattr(mirror_snap, "symbol", "") or ""),
                _number(ranking.get("contractStrike") or evidence.get("strike")),
                resolved_side,
                _number(ranking.get("contractPremium") or evidence.get("premium")),
                mirror_snap,
                settings=settings,
            )
        except Exception:
            steady_climb_waive, _steady_meta = False, {}
        if steady_climb_waive:
            assessment = {**assessment, "callSteadyClimbWaiver": _steady_meta}

    def _note_steady_waived(reason: str) -> None:
        # Only count the waiver when it was the thing that let the entry through.
        if not steady_climb_waive or (
            fresh_base_reentry or adjacent_continuation or flip_chase_waive or index_cont_elite_chase
        ):
            return
        from app.engines.call_steady_climb import mark_chase_waived

        mark_chase_waived(
            str(evidence.get("symbol") or getattr(mirror_snap, "symbol", "") or ""),
            _number(ranking.get("contractStrike") or evidence.get("strike")),
            resolved_side,
            _steady_meta,
            reason,
        )
    continuation_waive = (
        fresh_base_reentry
        or adjacent_continuation
        or flip_chase_waive
        or index_cont_elite_chase
        or steady_climb_waive
    )
    from app.engines.chase_fresh_base import fresh_base_chase_waiver

    fresh_chase_waive, fresh_chase_meta = fresh_base_chase_waiver(
        evidence, side=resolved_side, snap=mirror_snap, settings=settings,
    )
    if fresh_chase_meta.get("freshBasePadPct") is not None or fresh_chase_waive:
        assessment = {**assessment, "freshBaseChase": fresh_chase_meta}
    from app.engines.session_mode_feedback import post_win_fresh_base_pad_in_capture_band

    if not elite_base_setup_allowed(
        setup,
        mega_ok=mega_ok or building_rip_helper_ok,
        settings=settings,
    ):
        if continuation_waive or fresh_chase_waive:
            if not fresh_chase_waive:
                _note_steady_waived("elite_explosive_chase_local")
        elif bool(getattr(settings, "elite_trade_v_rip_only_enabled", False)):
            assessment = {**assessment, "side": resolved_side}
            return False, "elite_v_rip_only", assessment
        else:
            local = _number(assessment.get("localBasePct"))
            explosive_reason = f"elite_explosive_chase_local_{local:.0f}pct"
            if not _with_day_chase_waive(explosive_reason, evidence, resolved_side, mirror_snap):
                assessment = {**assessment, "side": resolved_side}
                return False, explosive_reason, assessment

    milestone_blocked, milestone_reason = elite_milestone_depth_blocked(
        evidence, settings=settings,
    )
    if milestone_blocked:
        assessment = {**assessment, "side": resolved_side}
        return False, milestone_reason, assessment

    score = float(assessment.get("eliteScore") or 0)
    if best_capture:
        live, _radar = live_entry_scores_from_evidence(evidence)
        blend = float(
            getattr(settings, "live_entry_best_trade_capture_elite_live_blend", 0.92)
            or 0.92
        )
        score = max(score, live * blend)
    if score < min_score - 1e-6:
        if adjacent_continuation:
            floor = float(
                getattr(settings, "adjacent_strike_post_peak_keep_elite_score_floor", 45.0)
                or 45.0
            )
            expl = _number(evidence.get("explosionScore"))
            if expl + 1e-9 >= floor:
                score = max(score, min_score)
            else:
                return False, f"elite_score_below_{min_score:g}", assessment
        elif fresh_base_reentry:
            fb_meta = assessment.get("sameStrikePostWinFreshBaseMeta") or {}
            pad_ok = post_win_fresh_base_pad_in_capture_band(
                fb_meta,
                settings=settings,
                midday_armed_coil=bool(fb_meta.get("middayArmedCoilNoVelocity")),
            )
            floor = float(
                getattr(settings, "post_win_fresh_base_elite_explosion_score_floor", 42.0)
                or 42.0
            )
            expl = _number(evidence.get("explosionScore"))
            if pad_ok and expl + 1e-9 >= floor:
                score = max(score, min_score)
            else:
                return False, f"elite_score_below_{min_score:g}", assessment
        else:
            return False, f"elite_score_below_{min_score:g}", assessment

    must_take = elite_must_take(evidence, ranking, assessment, settings=settings)

    fvq_blocked, fvq_reason = elite_fvq_chase_blocked(
        evidence,
        settings=settings,
        must_take=must_take,
        readiness_reason=readiness_reason,
        assessment=assessment,
        side=resolved_side,
        ranking=ranking,
    )
    if fvq_blocked and not continuation_waive and not flip_capture_waive and not fresh_chase_waive:
        if _chase_gate_shadow_bypass(fvq_reason, evidence, resolved_side):
            fvq_blocked = False
        elif _with_day_chase_waive(fvq_reason, evidence, resolved_side, mirror_snap):
            fvq_blocked = False
    if fvq_blocked and not continuation_waive and not flip_capture_waive and not fresh_chase_waive:
        assessment = {**assessment, "side": resolved_side, "mustTake": must_take}
        _note_live_chase_block(fvq_reason, evidence, resolved_side)
        return False, fvq_reason, assessment
    if fvq_blocked and not flip_capture_waive and not fresh_chase_waive:
        _note_steady_waived(fvq_reason)

    chop_call_blocked, chop_call_reason = elite_call_chop_shallow_blocked(
        resolved_side,
        resolved_mode,
        _number(assessment.get("localBasePct")),
        settings=settings,
        mirror_waived=mirror_active,
        rally_unlock_armed=rally_unlock_armed,
    )
    if chop_call_blocked:
        assessment = {**assessment, "side": resolved_side, "mustTake": must_take}
        return False, chop_call_reason, assessment

    v_rip_shallow_blocked, v_rip_shallow_reason = elite_v_rip_shallow_lift_blocked(
        evidence, assessment, settings=settings, readiness_reason=readiness_reason,
    )
    if (
        v_rip_shallow_blocked
        and mega_ok
        and bool(getattr(settings, "elite_mega_vertical_bypass_waive_shallow_first_lift", True))
        and (
            bool(evidence.get("expiryFastVerticalBurst"))
            or _v_rip_moment_evidence(evidence, readiness_reason=readiness_reason)
        )
    ):
        v_rip_shallow_blocked = False
        v_rip_shallow_reason = ""
    if (
        v_rip_shallow_blocked
        and best_capture
        and bool(
            getattr(settings, "live_entry_best_trade_capture_waives_v_rip_shallow", True)
        )
    ):
        v_rip_shallow_blocked = False
        v_rip_shallow_reason = ""
    if (
        v_rip_shallow_blocked
        and building_rip_helper_ok
        and bool(getattr(settings, "building_rip_helper_waives_v_rip_shallow", True))
    ):
        v_rip_shallow_blocked = False
        v_rip_shallow_reason = ""
    if v_rip_shallow_blocked and flip_capture_waive:
        v_rip_shallow_blocked = False
        v_rip_shallow_reason = ""
    if (
        v_rip_shallow_blocked
        and not adjacent_continuation
        and not (
            fresh_base_reentry
            and bool(
                getattr(settings, "post_win_fresh_base_waive_v_rip_shallow_enabled", True)
            )
            and post_win_fresh_base_pad_in_capture_band(
                assessment.get("sameStrikePostWinFreshBaseMeta") or {},
                settings=settings,
                midday_armed_coil=bool(
                    (assessment.get("sameStrikePostWinFreshBaseMeta") or {}).get(
                        "middayArmedCoilNoVelocity"
                    )
                ),
            )
        )
    ):
        assessment = {**assessment, "side": resolved_side, "mustTake": must_take}
        return False, v_rip_shallow_reason, assessment

    perfect_blocked, perfect_reason = elite_perfect_score_blocked(
        score,
        _number(assessment.get("localBasePct")),
        settings=settings,
        call_capture_waive=call_capture_waive,
    )
    if perfect_blocked and not continuation_waive:
        if _chase_gate_shadow_bypass(perfect_reason, evidence, resolved_side):
            perfect_blocked = False
        elif _dip_recovery_chase_waive(perfect_reason, evidence, resolved_side, mirror_snap):
            perfect_blocked = False
        elif fresh_chase_waive:
            # This check measures from the morning base; the fresh-base rule already
            # measured this rise from its fresh base (8–40 %) — one rule decides (Dec 26).
            perfect_blocked = False
            assessment = {**assessment, "freshBaseOwnsRise": perfect_reason}
    if perfect_blocked and not continuation_waive:
        assessment = {**assessment, "side": resolved_side, "mustTake": must_take}
        _note_live_chase_block(perfect_reason, evidence, resolved_side)
        return False, perfect_reason, assessment
    if perfect_blocked:
        _note_steady_waived(perfect_reason)

    if int(assessment.get("stageRank") or 0) < min_stage_rank:
        return False, f"elite_stage_below_{min_stage.lower()}", assessment

    shallow_blocked, shallow_reason = elite_shallow_lift_blocked(
        evidence, assessment, settings=settings,
    )
    if shallow_blocked and not adjacent_continuation and not (
        fresh_base_reentry
        and bool(getattr(settings, "post_win_fresh_base_waive_v_rip_shallow_enabled", True))
        and post_win_fresh_base_pad_in_capture_band(
            assessment.get("sameStrikePostWinFreshBaseMeta") or {},
            settings=settings,
            midday_armed_coil=bool(
                (assessment.get("sameStrikePostWinFreshBaseMeta") or {}).get(
                    "middayArmedCoilNoVelocity"
                )
            ),
        )
    ):
        assessment = {**assessment, "side": resolved_side, "mustTake": must_take}
        return False, shallow_reason, assessment

    local = _number(assessment.get("localBasePct"))
    if fresh_chase_waive:
        # Pad from the fresh rally base, not the morning/session base.
        local = min(local, _number(fresh_chase_meta.get("freshBasePadPct")))
    if local > max_local + 1e-6 and continuation_waive:
        _note_steady_waived("elite_chase_past_local_base_window")
    if local > max_local + 1e-6 and fresh_chase_waive and not continuation_waive:
        # The fresh-base rule's own 40 % cap already held for this pad; a 15–20 % cap here
        # would sit inside its 8–40 % band and veto what it allowed (Dec 26).
        assessment = {**assessment, "freshBaseOwnsRise": "elite_chase_past_local_base_window"}
    if local > max_local + 1e-6 and not continuation_waive and not fresh_chase_waive:
        from app.engines.best_trade_policy import symmetric_best_trade_capture_active

        general_cap = float(
            getattr(settings, "elite_trade_max_local_base_pct", 20.0) or 20.0
        )
        local_reason = "elite_chase_past_local_base_window"
        if not symmetric_best_trade_capture_active(settings):
            if resolved_side == "CALL" and max_local < general_cap:
                local_reason = "elite_call_chase_past_local_base_window"
            elif resolved_side == "PUT" and max_local < general_cap:
                local_reason = "elite_put_chase_past_local_base_window"
        if not (
            _chase_gate_shadow_bypass(local_reason, evidence, resolved_side)
            or _with_day_chase_waive(local_reason, evidence, resolved_side, mirror_snap)
        ):
            assessment = {
                **assessment, "side": resolved_side, "localBaseCapPct": round(max_local, 2),
            }
            _note_live_chase_block(local_reason, evidence, resolved_side)
            return False, local_reason, assessment

    if not _timing_ok(evidence):
        if not (
            best_capture
            and bool(
                getattr(settings, "live_entry_best_trade_capture_waives_elite_timing", True)
            )
        ) and not building_rip_helper_ok and not call_capture_waive:
            return False, "elite_timing_not_good_or_ok", assessment

    assessment = {
        **assessment,
        "mustTake": must_take,
        "dayMode": resolved_mode,
        "dayType": resolved_type,
        "side": resolved_side,
        "localBaseCapPct": round(max_local, 2),
        "trendDayBonusEligible": elite_trend_day_bonus_allowed(
            {**assessment, "dayMode": resolved_mode},
            settings=settings,
        ),
    }
    blocked, block_reason = top_trades_only_blocks_entry(
        evidence,
        ranking,
        assessment,
        day_mode=resolved_mode,
        side=resolved_side,
        state=state,
        snap=mirror_snap,
        readiness_reason=readiness_reason,
        settings=settings,
    )
    if blocked:
        return False, block_reason, assessment
    return True, "ok", assessment
