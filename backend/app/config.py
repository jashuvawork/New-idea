"""NexusQuant configuration — all settings from environment."""

import os
from functools import lru_cache
from typing import Any, Literal

from pydantic import AliasChoices, Field, computed_field
from pydantic_settings import BaseSettings, SettingsConfigDict

# Cadence presets — explicit env vars (e.g. ENTRY_SCAN_INTERVAL_MS) override preset values.
LATENCY_PRESETS: dict[str, dict[str, Any]] = {
    "low": {
        "market_poll_interval_ms": 300,
        "market_poll_interval_ws_ms": 75,
        "entry_scan_interval_ms": 1000,
        "expiry_entry_scan_interval_ms": 500,
        "explosion_open_scan_interval_ms": 750,
        "tick_wake_debounce_ms": 15,
        "snapshot_cache_interval_ms": 150,
        "ws_snapshot_cache_interval_ms": 600,
        "sse_heartbeat_seconds": 0.5,
        "tick_snapshot_interval_ms": 75,
    },
    "aggressive": {
        "market_poll_interval_ms": 250,
        "market_poll_interval_ws_ms": 50,
        "entry_scan_interval_ms": 500,
        "expiry_entry_scan_interval_ms": 350,
        "explosion_open_scan_interval_ms": 400,
        "tick_wake_debounce_ms": 10,
        "snapshot_cache_interval_ms": 100,
        "ws_snapshot_cache_interval_ms": 400,
        "sse_heartbeat_seconds": 0.5,
        "tick_snapshot_interval_ms": 50,
    },
}


class Settings(BaseSettings):
    # Under pytest, conftest sets NEXUSQUANT_TESTING so suite matches CI (no local .env drift).
    model_config = SettingsConfigDict(
        env_file=None if os.environ.get("NEXUSQUANT_TESTING") else ".env",
        extra="ignore",
    )

    # App
    app_name: str = "NexusQuant"
    environment: str = "development"
    commit_sha: str = "dev"

    # Upstox
    upstox_api_key: str = ""
    upstox_api_secret: str = ""
    upstox_redirect_uri: str = "http://localhost:8000/api/upstox/callback"

    # Redis
    redis_url: str = "redis://localhost:6379/0"

    # Postgres (optional)
    postgres_url: str = ""

    # News intelligence. "auto" combines Upstox's instrument/position News API
    # with Finnhub global cues when configured; either source can operate alone.
    news_provider: Literal["auto", "upstox", "finnhub", "none"] = "auto"
    finnhub_api_key: str = ""
    news_intraday_max_age_minutes: int = 360
    news_next_session_max_age_hours: int = 36
    news_upstox_positions_enabled: bool = True

    # Safety
    # POST /api/execution/scalp-order sends a live BUY straight to the broker: no entry
    # gates, no stop budget / exposure checks, and the position is not registered for
    # strategy exits. Off unless the owner explicitly turns it on.
    manual_scalp_orders_enabled: bool = False
    enable_live_trading: bool = False
    paper_trading: bool = True
    # When true, live uses the same entry slippage lot-sizing and gate flags as paper.
    live_match_paper_book: bool = True
    auto_trading_enabled: bool = True
    shadow_trade_all_signals: bool = True
    # Live: skip INR force-stops / scratch exits — let open trades hit structural SL.
    live_hold_to_structural_sl: bool = False
    # Force-flat open legs (live + paper) at live_session_close_* (default 15:15 IST),
    # ahead of the broker's intraday square-off (Nov 20: a 15:23 live fill was only
    # reconciled flat the next trading day).
    # power_hour_end (15:45) is broker last-print / market phase only — not hold time.
    live_session_close_force_exit_enabled: bool = True
    live_session_close_force_exit_hour: int = 15
    live_session_close_force_exit_minute: int = 15
    # Session-close backstop: at/after the close above, a leg with no fresh quote (no snapshot,
    # no premium, rejected mark) is still flattened — MARKET sell live, booked at a ≤15 s real
    # tick or the last good mark — instead of being skipped until data returns. And if any leg
    # is still OPEN this many seconds after the close, the always-on background loop runs the
    # exit pass itself (the tick-fast / scan cycles stop when the data cache is not ready).
    session_close_backstop_enabled: bool = True
    session_close_backstop_grace_seconds: float = 30.0
    session_close_backstop_retry_seconds: float = 10.0
    # Planned stop = hard price stop (#1041). Once P&L reaches the trade's own exitPlan
    # stopPoints (from 10s after entry), exit — no 300s/600s min-hold, no adaptive deferral.
    # Real trades Nov25–Dec02: +₹20.5k. 0–1 DTE owned by near_expiry_price_stop (#1004). CE = PE.
    planned_stop_price_exit_enabled: bool = True
    planned_stop_price_exit_symbols_csv: str = "*"
    planned_stop_price_exit_breach_ratio: float = 1.0
    planned_stop_price_exit_min_hold_seconds: float = 10.0
    # Exit loop health (Nov26 25850 CE: stop crossed 13:53, hand-closed 14:16). When no
    # premium resolves from the 1s tick / heatmap, fall back to the contract's own tick
    # up to this age so stops keep being checked; log + HUD when un-evaluated this long.
    open_trade_exit_fallback_ltp_max_age_seconds: float = 15.0
    open_trade_exit_eval_gap_alert_seconds: float = 30.0
    # A market SELL still not filled (open / not found) after this long is cancelled and the
    # exit is re-evaluated; the resend first checks what Upstox still holds, so it can never
    # oversell. Nov 26 25850 CE: exit order unconfirmed 23 min until a manual close; Dec 02
    # 25550 PE: unconfirmed until the 23:25 reconcile.
    live_exit_pending_resend_seconds: float = 30.0
    # Open-trade MTM: reject WS/REST spike glitches vs entry, heatmap, and tick median.
    open_trade_ltp_sanity_enabled: bool = True
    open_trade_ltp_max_dev_from_entry_mult: float = 2.75
    open_trade_ltp_max_step_ratio: float = 1.32
    open_trade_ltp_ws_over_rest_ratio: float = 1.18
    open_trade_ltp_median_confirm_ratio: float = 0.92
    open_trade_ltp_median_confirm_max_ratio: float = 1.12
    open_trade_ltp_recent_window_seconds: float = 12.0
    # Live chop guards — hard blocks at order wire + early-fail exits on worst/chop days.
    chop_live_guards_enabled: bool = True
    chop_live_block_immature_local_base: bool = True
    chop_live_block_premium_5m_fade: bool = True
    chop_live_premium_5m_fade_min_mom_pct: float = -0.12
    chop_live_second_leg_block_enabled: bool = True
    chop_live_second_leg_cooldown_seconds: int = 900
    chop_live_early_fail_exit_enabled: bool = False
    chop_live_early_fail_min_hold_seconds: int = 30
    chop_live_early_fail_max_hold_seconds: int = 180
    chop_live_early_fail_max_best_points: float = 0.5
    chop_live_early_fail_min_loss_points: float = 3.0
    chop_live_early_fail_max_velocity_3s: float = 0.0
    # Chop-day second-tier (mustTake=false) — cut near structural SL, not elite 600s hold.
    chop_second_tier_sl_exit_enabled: bool = True
    chop_second_tier_stop_breach_ratio: float = 0.85
    chop_second_tier_min_hold_before_loss_seconds: int = 120
    live_broker_reconciliation_enabled: bool = True
    # Dec 08: a MARKET buy read as "fill incomplete" on the first order-book check
    # filled a moment later and sat untracked (no stop, no 15:15 close). Keep checking
    # for live_entry_fill_wait_seconds; if still unfilled, cancel at the broker and
    # adopt whatever filled (full or partial) so the trade is always managed.
    live_entry_fill_wait_seconds: float = 4.0
    live_entry_fill_poll_seconds: float = 0.5
    live_entry_cancel_unfilled_enabled: bool = True
    # Entry tracked before its fill was confirmed: exits stay blocked until the broker
    # reports the bought quantity; the cancel is re-sent this often meanwhile.
    live_entry_pending_cancel_retry_seconds: float = 15.0
    # A live BUY whose status stays unresolved (open / not found / unreadable) this long is
    # checked against Upstox positions: if Upstox holds the option, the trade adopts that
    # quantity and price so stops run again. Before this, exits stayed blocked forever.
    live_entry_unresolved_adopt_seconds: float = 20.0
    # Ignored. October 1 paper kept session lift on. Live does too.
    chop_live_disable_session_lift: bool = False
    # Ignored. October 1 paper never applied this blanket (it required live).
    # Immature base, faded rip, and extended chase still run on both books.
    chop_live_hard_block_worst_day: bool = False
    # Block faded-vertical-rip and extended session chase at live order wire.
    chop_live_block_faded_rip: bool = True
    chop_live_block_extended_chase: bool = True
    chop_live_extended_chase_min_session_move_pct: float = 28.0
    chop_live_min_trusted_local_base_pct: float = 15.0
    # Sep08: armed-base launch on chop day below base window — hard block at entry wire.
    chop_live_block_armed_base_launch: bool = True
    chop_live_armed_base_max_local_pad_pct: float = 20.0
    # ELITE displacement/volume rip with rising v3 — do not hold immature_local on chop days
    # (Nov 16 SENSEX 82200 CE: radar 09:15, fill 09:50 after chop_live_immature_* stack).
    chop_live_elite_vertical_immature_waiver_enabled: bool = True
    chop_live_elite_vertical_immature_min_explosion_score: float = 72.0
    chop_live_elite_vertical_immature_min_velocity_3s: float = 0.8
    # Sep08: second 23650 PE after morning loss — one explosion attempt per strike after loss.
    session_same_strike_loss_reentry_enabled: bool = True
    session_same_strike_loss_reentry_min_loss_inr: float = 500.0
    # 0 = block for rest of session; >0 allows retry after cooldown seconds.
    session_same_strike_loss_reentry_cooldown_seconds: int = 0
    # Sep08: 23650 PE loss → 23800 PE hop — block nearby strikes after same-side loss (CE/PE symmetric).
    session_near_strike_loss_reentry_enabled: bool = True
    session_near_strike_loss_reentry_min_loss_inr: float = 500.0
    session_near_strike_loss_reentry_max_steps: int = 3
    explosion_instrument_loss_cooldown_enabled: bool = True
    explosion_instrument_loss_cooldown_seconds: int = 14_400
    # Chopish regime union (chop_regime OR midday_chop) — disable to require both paths separately.
    chopish_midday_union_enabled: bool = True
    chopish_regime_detection_enabled: bool = True
    chopish_regime_mom5_max_pct: float = 0.25
    chopish_regime_strength_max: float = 45.0
    # Armed-base shallow launch block thresholds (chop_live + fake_trap); tune pad/move to stop over-blocking.
    armed_base_shallow_min_session_move_pct: float = 28.0
    # Block deep ITM pick when ATM/near-ATM on radar scores higher (Sep08 23650 vs 23800).
    explosion_deep_itm_block_atm_radar_advantage_enabled: bool = True
    explosion_deep_itm_block_atm_min_score_advantage: float = 20.0
    explosion_deep_itm_block_max_itm_steps_when_atm_on_radar: int = 1
    # Trap-stamped chop+elite exits: modest MFE then bleed (Sep08 +1.45pt → adaptive SL).
    chop_live_trap_early_fail_max_best_points: float = 2.0
    chop_live_trap_early_fail_max_hold_seconds: int = 600
    # Ignored. October 1 paper never applied the grade-S live bar.
    live_best_trades_only_enabled: bool = False
    live_best_trades_min_grade: str = "S"
    live_best_trades_min_explosion_score: float = 200.0
    live_best_trades_tiers_csv: str = "ELITE,EXPLODING"
    live_best_trades_require_first_lift: bool = True
    live_best_trades_min_local_base_pct: float = 15.0
    live_best_trades_require_chart_aligned: bool = True
    live_max_open_positions: int = 1
    live_max_same_side_positions: int = 1
    live_pause_after_session_losses: int = 1
    # Ignored. October 1 paper kept the top-signal session lift.
    live_disable_session_lift: bool = False
    # Deprecated — no code path (paper book exits only). Kept for env/template stale-key scrub.
    live_early_fail_exit_enabled: bool = False
    live_early_fail_min_hold_seconds: int = 45
    live_early_fail_max_hold_seconds: int = 240
    live_early_fail_max_best_points: float = 1.0
    live_early_fail_min_loss_points: float = 2.5
    live_early_fail_max_velocity_3s: float = 0.5
    # Legacy flag — milestone is advisory-only and never blocks live arming.
    live_milestone_required: bool = False

    # Latency profile — normal uses field defaults; low/aggressive apply cadence presets
    latency_mode: Literal["normal", "low", "aggressive"] = "low"

    # Data cadence — sub-second when WebSocket active; ms intervals override *_seconds
    market_poll_seconds: int = 1
    snapshot_cache_seconds: int = 1
    market_poll_interval_ms: int = 300
    market_poll_interval_ws_ms: int = 75
    tick_snapshot_interval_ms: int = 75
    ws_snapshot_cache_interval_ms: int = 2000  # full REST snapshot TTL when WS feed is active
    snapshot_cache_interval_ms: int = 150
    tick_wake_debounce_ms: int = 15
    tick_fast_exit_enabled: bool = True
    trade_mark_persist_seconds: float = 2.0
    # First-touch IST timestamps when sanitized LTP crosses N× entry (N = 2, 3, …) on an open leg.
    # Stored on the trade as entryContext.entryLtpMultipleCaptures for closed-trade / HUD review.
    trade_entry_multiple_capture_enabled: bool = True
    trade_entry_multiple_capture_max_n: int = 20
    # After each close, track contract LTP for N seconds and flag early exits vs peak.
    post_exit_ltp_monitor_enabled: bool = True
    post_exit_ltp_monitor_seconds: int = 5400
    post_exit_ltp_monitor_early_min_points: float = 5.0
    post_exit_ltp_monitor_early_min_missed_n: int = 1
    entry_scan_interval_ms: int = 1000
    expiry_entry_scan_interval_ms: int = 500
    # Runner velocity compares consecutive snapshots only while the feed is fresh.
    runner_velocity_history_max_age_seconds: float = 15.0
    # Cap full REST rebuild so background monitor never stalls UI for minutes.
    full_rest_rebuild_timeout_seconds: float = 25.0
    full_rest_min_seconds: float = 45.0
    full_rest_backoff_slow_ms: float = 15000.0
    full_rest_backoff_seconds: float = 75.0
    # The scheduled background REST chain refresh really rebuilds (bypasses the WS-fresh
    # cache TTL). False = old behaviour: REST only refreshed by the entry scan once the
    # chain is ws_chain_refresh_max_age_seconds (120s) old.
    full_rest_background_force_enabled: bool = True
    expiry_atm_tier_velocity_mult: float = 0.85
    aligned_explosion_rip_bypass_enabled: bool = True
    aligned_explosion_rip_min_score: float = 45.0
    aligned_explosion_rip_min_velocity_3s: float = 2.0
    aligned_explosion_rip_min_velocity_9s: float = 3.0
    aligned_explosion_rip_interval_seconds: int = 30
    directional_lock_aligned_rip_bypass_enabled: bool = True
    tick_overlay_max_age_seconds: float = 1.0
    # When WS is live, REST heatmap/OI still must refresh — stale chain = zero radar (Sep24).
    ws_chain_refresh_max_age_seconds: float = 120.0
    news_cache_seconds: int = 300  # dashboard + engine refresh cadence (5 min)
    background_market_monitor_enabled: bool = True

    # Event-loop hang recovery — Aug6: TCP:8000 open but /health never answered.
    # Heartbeat task + daemon thread exits the process so Docker restarts it.
    event_loop_watchdog_enabled: bool = True
    event_loop_watchdog_stale_seconds: float = 20.0
    event_loop_watchdog_check_seconds: float = 2.0
    event_loop_watchdog_beat_interval_seconds: float = 1.0
    event_loop_watchdog_grace_seconds: float = 45.0

    # Cursor Composer 2.5 — session market monitor + trading advisory
    composer_monitor_enabled: bool = True
    composer_monitor_use_ai: bool = True
    composer_monitor_interval_seconds: int = 180
    composer_on_new_trade: bool = True

    # Interval AI market analysis — stored reports for missed-move post-mortems
    ai_analysis_monitor_enabled: bool = True
    ai_analysis_monitor_interval_seconds: int = 120
    ai_analysis_monitor_use_ai: bool = True

    # EOD next-day playbook — generated after 15:20 IST
    eod_playbook_enabled: bool = True
    eod_playbook_start_hour: int = 15
    eod_playbook_start_minute: int = 20
    eod_playbook_use_ai: bool = True
    # EOD learning is DISABLED by default. It distilled radar OUTCOMES (mfe/mae) into a
    # knowledge profile, but that pipeline did NOT re-run the live entry gate stack, so its
    # numbers/recommendations did not reflect real live behaviour. Applying an unvalidated
    # learning loop to live risk is off until it can be validated against the actual gates.
    # The code remains, dormant, behind these flags. Trading runs purely on the deterministic
    # detector + gates.
    eod_learning_enabled: bool = False
    eod_learning_real_leg_min_mfe_pct: float = 50.0
    eod_learning_cleanup_enabled: bool = False
    eod_learning_raw_retention_days: int = 7
    # Do NOT apply any learned value to live entries/exits/sizing.
    eod_learning_apply_enabled: bool = False
    eod_learning_apply_min_samples: int = 5
    # Entry-side loop: tighten the ELITE/EXPLODING near-base entry ceiling toward the learned
    # per-moment value (tighten-only), but never below this floor so genuine near-base first
    # lifts still qualify. Biases entries nearer the local base without over-blocking.
    eod_learning_near_base_floor_pct: float = 25.0
    cursor_api_key: str = ""
    cursor_api_base_url: str = "https://api.cursor.com"
    cursor_chat_completions_path: str = "/v1/chat/completions"
    cursor_http_auth: str = "bearer"  # bearer | basic
    cursor_composer_model: str = "composer-2.5"
    cursor_composer_use_standard_tier: bool = True
    cursor_composer_runtime: str = "cloud"  # cloud | local — cloud for Docker/EC2
    cursor_composer_workspace: str = "/app"
    composer_temperature: float = 0.2
    composer_max_tokens: int = 1200

    # Upstox WebSocket real-time feed + SSE push to UI
    upstox_ws_enabled: bool = True
    upstox_ws_mode: str = "ltpc"  # ltpc | full | full_d30 | option_greeks
    upstox_ws_reconnect_seconds: int = 5
    upstox_ws_resubscribe_seconds: int = 60
    # Reconnect when no WS bytes (audit: 90s stale hid fast rips; 20s default).
    upstox_ws_stale_seconds: int = 20
    # Drop option keys outside ATM±band when ATM recentres (keeps feed on live pad book).
    upstox_ws_prune_outside_band_enabled: bool = True
    # Minimum ATM ± strike count for radar scan + WS subscribe (NIFTY 50pt → 500pt floor).
    explosion_scan_strike_half_width_min: int = 10
    tick_snapshot_seconds: int = 1  # legacy; tick_snapshot_interval_ms preferred
    market_poll_seconds_ws: int = 1  # legacy; market_poll_interval_ws_ms preferred
    sse_enabled: bool = True
    sse_heartbeat_seconds: float = 0.5

    # Upstox rate limiting / caching
    # 160ms ≈ 6 req/s — well under Upstox's 25 req/s ceiling; cuts the full-rebuild
    # throttle floor vs the old 250ms. A 429 auto-doubles the interval (recovery), so
    # this stays self-protecting.
    upstox_min_request_interval_ms: int = 160
    # Market-quote batch size — endpoint accepts up to 500 keys. 100 lets NIFTY(52)/
    # SENSEX(30) constituents fetch in ONE call each instead of 3+2 (fewer throttled calls).
    upstox_quote_batch_size: int = 100
    upstox_request_retries: int = 2
    upstox_rate_limit_cooldown_seconds: int = 45
    upstox_chain_cache_seconds: int = 20
    upstox_ltp_cache_seconds: int = 2
    upstox_expiries_cache_seconds: int = 600
    upstox_funds_cache_seconds: int = 90
    upstox_candles_cache_seconds: int = 120
    # #813 fix lost in #870: sort Upstox candles oldest-first and merge today's V3
    # intraday bars into V2 history. Without it every premium/index 1m read compares
    # live LTP with bars from up to two sessions ago. ON by default since Dec 09: with it
    # off, exec premium fade read -60% on PUTs (compared to Dec 7 09:15 bars) and
    # blocked every PUT and most CALL entries after 10:00.
    upstox_candles_chronological_enabled: bool = True
    upstox_candles_intraday_merge_cache_seconds: int = 20
    upstox_max_expiry_probes: int = 2
    capital_refresh_seconds: int = 90
    fetch_constituents_in_snapshot: bool = True
    fetch_constituents_interval_seconds: int = 45
    constituent_stock_breadth_override_enabled: bool = True
    index_pin_put_block_enabled: bool = True
    index_pin_min_stock_breadth_pct: float = 58.0
    index_momentum_enabled: bool = True
    open_caution_moment_min_rank: float = 48.0

    # Trading mode
    paper_simple_profit_mode: bool = True
    paper_dual_strategy_enabled: bool = False
    explosion_capture_mode: bool = True  # PRIMARY — capture daily premium explosions
    # Explosion-only book — skip quick/swing. Jul29 scalps bled while explosive
    # ELITE was the edge; stop guarded scalps under explosion-only.
    explosion_only_trading_enabled: bool = True
    # Jul29: stop scalp entries entirely (guarded scalp sleeve was net negative).
    explosion_only_allow_guarded_scalp: bool = False
    # Master switch — when false, no scalp-mode / SCALP strategy entries at all.
    scalp_entries_enabled: bool = False
    # Explosion entries: only ELITE + EXPLODING (no soft BUILDING / premium-capture).
    explosion_elite_exploding_only: bool = True
    # Master hard policy. Strict causal S and final-policy-authorized rank-1
    # TOP_FTV_A are the only full-sleeve paths.
    # Legacy profile: off — elite near-base path (#604/#633); was top Sep29 funnel blocker.
    ftv_elite_top_only_enabled: bool = False
    top_moments_only_enabled: bool = False
    top_moments_min_grade: str = "A"  # A or S; set S for strictest book
    # MOMENTUM RALLY day mode may loosen min grade (Sep2 afternoon EXPLODING grade-B pads).
    top_moments_momentum_rally_grade_b_enabled: bool = True
    top_moments_momentum_rally_min_grade: str = "B"
    # ELITE/EXPLODING causal top moments at local-base pad may enter at grade B.
    top_moments_exploding_elite_grade_b_enabled: bool = True
    # Day-type min grade map (BEARISH/BULLISH/MOMENTUM RALLY → B; CHOP/EXPIRY → A).
    top_moments_day_type_grade_policy_enabled: bool = True
    # Fast-moving day types may admit grade-C ELITE/EXPLODING with strong v3 + causal shape.
    top_moments_fast_day_grade_c_enabled: bool = True
    top_moments_fast_day_grade_c_modes_csv: str = (
        "MOMENTUM RALLY,CHOP + RALLY,BULLISH DAY,BEARISH DAY"
    )
    top_moments_fast_day_min_velocity_3s: float = 2.0
    top_moments_fast_day_min_rank_score: float = 48.0
    # Reserve capital-max lots for grade-A+ FTV / V / ELITE / EXPLODING only.
    top_moments_max_lots_only_enabled: bool = True
    # Unified EliteScore pipeline — FTV/V/EXPLOSIVE setups ranked by EliteScore.
    # Replaces the legacy top-moment grade maze when enabled (hybrid 8/week cap).
    elite_trade_engine_enabled: bool = True
    elite_trade_min_score: float = 90.0
    # EOD (12d): 20% cap beats 25% on win rate (+54% vs 47%) and total P&L (+₹410k vs +₹375k).
    elite_trade_max_local_base_pct: float = 20.0
    # Dec 1: measure the elite chase gates' pad from a fresh ICT base during a strong
    # rally (see app/engines/chase_fresh_base.py).
    # Dec 26 (owner: "it says chased, chased, but it is still on the base"): ON for CALL.
    # Dec 2–24 elite chase blocks: 387 of 414 CALL blocks counted the pad from the morning
    # base (70 %+ "chased"); the ones still 0–15 % off a fresh 30-min low won (PF 1.77, n 56).
    # Limits measured, not guessed (standard exit, one position at a time, 25 % day stop):
    #   too early  < 8 % lift: CALL blocks the rule rejects for this won PF 0.93 → keep 8 %.
    #   too far    > 40 %: cap 25 → 40 lifts the tape PF (Dec 1.35 → 1.81); 55/70 add nothing.
    #   base age   ≤ 60 min: the rule's own logged fields PF 1.40 (30 min) → 1.62 (60 min).
    # At 60 min / 8–40 %: CALL tape Nov PF 2.54 (1.77 w/o 2 best days), Dec PF 2.25 (1.53);
    # logged-field replay Dec 44 trades PF 1.62 (1.25). PUT at the same limits: tape Nov 0.95,
    # Dec 0.87 — so PUT stays off (sides CSV); both sides share these limits.
    chase_fresh_base_enabled: bool = True
    chase_fresh_base_sides_csv: str = "CALL"
    chase_fresh_base_max_age_minutes: float = 60.0
    chase_fresh_base_min_lift_pct: float = 8.0
    chase_fresh_base_max_pad_pct: float = 40.0
    chase_fresh_base_min_session_excess_pct: float = 10.0
    chase_fresh_base_require_index_agree: bool = True
    # One rule decides the distance (owner, Dec 26): when the fresh-base rule accepts a rise
    # (8–40 % off a fresh base), the later distance checks whose caps sit below its 8 % floor
    # — the 7 %/₹20 near-base wait and the 8 % promoted-pad cap — step aside for that contract
    # for this many seconds. The 13 of 42 replayed CALL picks the near-base wait would still
    # have stopped were the best of them (PF 2.62).
    chase_fresh_base_owns_rise_enabled: bool = True
    chase_fresh_base_owns_rise_reasons_csv: str = (
        "local_base_pullback_wait,tier_promotion_pad_chase_blocked"
    )
    chase_fresh_base_owner_ttl_seconds: float = 90.0
    # Rejection logging: attach exemption flags / pad context to ORDER_REJECTED and
    # selector chase GATED rows; +15/+30 min follow-ups built post-hoc from the
    # premium tape at finalize (no broker calls).
    rejection_context_logging_enabled: bool = True
    rejection_followup_enabled: bool = True
    elite_trade_min_stage: str = "ARMED"  # BASE | ARMED | TRIGGERED | EXPANDING
    elite_trade_weekly_cap: int = 8
    elite_trade_must_take_enabled: bool = True
    elite_trade_must_take_min_grade: str = "S"
    elite_trade_must_take_min_fvq: float = 85.0
    elite_trade_must_take_max_local_base_pct: float = 15.0
    # Strict top-trades-only — Sep 9–17 profile: off (HUD/waivers only; #618 strict was post-Sep17).
    top_trades_only_strict_enabled: bool = False
    top_trades_only_require_elite_tier: bool = True
    top_trades_only_block_chop_unless_must_take: bool = True
    top_trades_only_require_near_base_or_must_take: bool = True
    # Sep 9–17 near-base ELITE FTV/V waives chop/expiry-worst block (both CE + PE).
    top_trades_only_near_base_waives_chop: bool = False
    top_trades_only_ce_at_base_waives_chop: bool = False
    # CHOP + RALLY only: waive top-trades chop block for rally-unlocked CE (not plain CHOP DAY).
    top_trades_only_chop_rally_ce_unlock_enabled: bool = False
    top_trades_only_chop_rally_allow_building_tier: bool = True
    # CHOP + RALLY only: BUILDING CE in capture window when LTP scoreboard ready + local≤15%.
    top_trades_only_chop_rally_ce_capture_window_enabled: bool = True
    # General CE best-trade unlock — rally/at-base/mid-rip BUILDING beyond CHOP+RALLY only.
    top_trades_only_ce_best_trade_unlock_enabled: bool = True
    top_trades_only_ce_allow_building_tier: bool = True
    top_trades_only_ce_building_capture_enabled: bool = True
    # PE mirror — slide-unlock / at-base waives top-trades chop (symmetric to CE rally unlock).
    top_trades_only_pe_at_base_waives_chop: bool = False
    top_trades_only_pe_best_trade_unlock_enabled: bool = True
    top_trades_only_chop_rally_pe_unlock_enabled: bool = False
    top_trades_only_pe_allow_building_tier: bool = True
    # Session side alignment (#623) — off by default; Sep 9–17 day-mode machinery only.
    session_side_alignment_enabled: bool = True
    # Legacy alias — kept for deploy configs; session_side_alignment_enabled takes precedence.
    chop_day_require_side_alignment_enabled: bool = False
    # Symmetric Sep 9–17 near-base window for CE (0 = same 20% band as PE).
    elite_call_max_local_base_pct: float = 0.0
    elite_put_max_local_base_pct: float = 0.0
    # Sep 9–17: CE competes with PE on MOMENTUM RALLY (symmetric capture + rally unlock).
    # Legacy optional block — enable only with EOD evidence; waivers mirror PUT slide paths.
    elite_call_block_momentum_rally_enabled: bool = False
    # Narrow waiver: allow CALL on MOMENTUM RALLY only when CE matches morning PE winner bar.
    elite_call_momentum_rally_pe_parity_bypass_enabled: bool = True
    elite_call_momentum_rally_pe_parity_min_elite_score: float = 88.0
    elite_call_momentum_rally_pe_parity_min_grade: str = "A"
    elite_call_momentum_rally_pe_parity_max_local_pct: float = 15.0
    elite_call_momentum_rally_pe_parity_local_cap_pct: float = 15.0
    elite_call_momentum_rally_pe_parity_min_velocity3s: float = 1.2
    # Same PE-winner fingerprint — allow ELITE CE alongside PE (not momentum-rally only).
    elite_call_pe_parity_bypass_bearish_breadth_enabled: bool = True
    elite_call_pe_parity_bypass_directional_lock_enabled: bool = True
    elite_call_pe_parity_local_cap_all_day_modes_enabled: bool = True
    # After trail-proved PUT win: mirror CE on index rally off session low (Sep 9–17 CE miss fix).
    pe_win_ce_mirror_enabled: bool = True
    pe_win_ce_mirror_min_put_win_inr: float = 1000.0
    pe_win_ce_mirror_min_elite_score: float = 85.0
    pe_win_ce_mirror_min_grade: str = "A"
    pe_win_ce_mirror_max_local_pct: float = 15.0
    pe_win_ce_mirror_min_velocity_3s: float = 1.0
    pe_win_ce_mirror_building_rip_grace_seconds: int = 300
    pe_win_ce_mirror_waive_chop_shallow: bool = False
    pe_win_ce_mirror_waive_premium_fade: bool = True
    pe_win_ce_mirror_premium_fade_max_drawdown_pct: float = -1.0
    pe_win_ce_mirror_rally_pts_fraction: float = 0.5
    pe_win_ce_mirror_require_index_rally: bool = True
    pe_win_ce_mirror_near_miss_enabled: bool = True
    pe_win_ce_mirror_local_cap_pct: float = 15.0
    # After trail PUT win: do not fill a chase PUT (esp. other index) while CE mirror window is open.
    pe_win_ce_mirror_block_put_chase_enabled: bool = True
    pe_win_ce_mirror_block_put_chase_seconds: int = 900
    # Index rally CE unlock without PUT win first (Sep 11-style missed CE rally leg).
    call_rally_unlock_enabled: bool = True
    call_rally_unlock_waive_expiry_otm: bool = False
    # CE ATM/ITM at structural base + lift — all session days (rank + gates; not OTM chase).
    call_atm_itm_base_capture_enabled: bool = True
    call_atm_itm_base_rank_bonus: float = 44.0
    call_atm_itm_base_put_rank_penalty: float = 36.0
    call_atm_itm_base_elite_score_floor: float = 76.0
    call_atm_itm_base_waive_chop_deep_itm: bool = True
    # PUT slide / CE-win PE mirror — symmetric Sep 9–17 SENSEX 73900 PE OTM capture.
    put_slide_unlock_enabled: bool = True
    put_slide_unlock_waive_expiry_otm: bool = False
    put_slide_unlock_near_miss_enabled: bool = True
    put_slide_unlock_waive_mtf_premium_fade: bool = True
    ce_win_pe_mirror_enabled: bool = True
    ce_win_pe_mirror_require_index_slide: bool = True
    ce_win_pe_mirror_near_miss_enabled: bool = True
    ce_win_pe_mirror_waive_premium_fade: bool = True
    ce_win_pe_mirror_min_call_win_inr: float = 1000.0
    ce_win_pe_mirror_slide_pts_fraction: float = 0.5
    ce_win_pe_mirror_block_call_chase_enabled: bool = True
    ce_win_pe_mirror_block_call_chase_seconds: int = 900
    put_premium_local_base_unlock_enabled: bool = True
    put_premium_local_base_max_local_pct: float = 18.0
    put_premium_local_base_require_index_peak: bool = True
    put_premium_local_base_min_off_high_pct: float = 2.0
    put_at_base_best_trade_enabled: bool = True
    put_at_base_best_trade_min_grade: str = "A"
    call_rally_unlock_waive_mtf_premium_fade: bool = True
    call_rally_unlock_near_miss_enabled: bool = True
    call_rally_unlock_waive_chop_shallow: bool = False
    # After trail-proved same-side win: allow next leg when index rally/slide unlock is armed (normal trend days).
    session_win_side_continuation_enabled: bool = True
    # CE at base — same near-base max-lots bar as PE best trades (score ≥90, local ≤20%).
    call_at_base_best_trade_enabled: bool = True
    call_at_base_best_trade_min_grade: str = "A"
    # Premium local-base CE V-lift when index rally pts lag (Sep 15 23350 / Sep 17 23250 charts).
    call_premium_local_base_unlock_enabled: bool = True
    call_premium_local_base_max_local_pct: float = 18.0
    call_premium_local_base_min_off_low_pct: float = 2.0
    call_premium_local_base_require_index_trough: bool = True
    # CE at-base entries: structural SL + extended hold (no chop/live/failed-launch scratch).
    call_at_base_best_trade_exit_hold_enabled: bool = True
    call_at_base_best_trade_min_hold_before_loss_seconds: int = 600
    # PE mirror disabled by default — EOD did not show a symmetric PUT day-mode drag bucket.
    elite_put_block_bullish_day_enabled: bool = False
    # Block rounded score=100 when local base is past the tight near-base band (chase entries).
    elite_trade_block_perfect_score_enabled: bool = True
    elite_trade_perfect_score_threshold: float = 99.95
    elite_trade_perfect_score_max_local_pct: float = 15.0
    # Sep 9–17 legacy full stack — ATM/ITM ₹18–350, no cheap OTM (see sep917_legacy_profile.py).
    sep917_legacy_profile_enabled: bool = True
    # Under legacy + symmetric capture: do not PAUSE entries for pre-loss chop alone (Sep 9–15 book).
    sep917_legacy_skip_preloss_worst_day_pause: bool = True
    # Sep 9–17 profile: symmetric CE/PE best-trade rank; Sep21+ blockers stay off.
    symmetric_best_trade_capture_enabled: bool = True
    # ELITE/EXPLODING at structural base — shallow exec premium retest (CE+PE, Sep23 74800 miss).
    symmetric_near_base_premium_fade_fill_enabled: bool = True
    symmetric_near_base_premium_fade_max_drawdown_pct: float = -1.2
    symmetric_structural_near_miss_waive_enabled: bool = True
    symmetric_chop_counter_trend_guard_enabled: bool = False
    chop_post_win_afternoon_block_enabled: bool = True
    chop_post_win_afternoon_min_win_inr: float = 2000.0
    # Plain chop (not CHOP+RALLY / momentum): hard afternoon stand-down after cutoff.
    plain_chop_afternoon_standdown_enabled: bool = True
    plain_chop_afternoon_standdown_after_minute: int = 13 * 60 + 30
    plain_chop_day_modes_csv: str = "CHOP DAY,CHOP (PRE-10)"
    # Sideways-index afternoon stand-down (CE+PE alike): from 13:00, no new entries while
    # every live index sits within ±0.5% of its open AND its 5m path efficiency
    # (|price − open| / distance travelled) is under 0.15. The breadth/regime chop read
    # stamped the sideways days of Nov 25–Dec 14 TREND_EXPANSION, so the plain-chop
    # stand-down never fired. Nov 2–Dec 18 live book, 13:00+ entries: it would have
    # blocked 5 losers (−₹12.0k per lot: Nov 9, Nov 25, Nov 26, Dec 8, Dec 14) and 2
    # winners (+₹2.6k per lot: Nov 2, Nov 13); every trend-day afternoon winner passes.
    # Index tape 13:00–14:45: a ≥0.35% move within 60 min followed 27% of flagged
    # moments vs 43% of the rest. Same trade set for efficiency 0.11–0.20, move 0.4–0.7%.
    sideways_afternoon_standdown_enabled: bool = True
    sideways_afternoon_standdown_after_minute: int = 13 * 60
    sideways_afternoon_max_efficiency: float = 0.15
    sideways_afternoon_max_move_pct: float = 0.5
    # Step-aside (like the flat-day rule): the pause judges the day since 09:15, so it kept
    # blocking after the index had turned. An index's side is free again once that index moved
    # this % the trade's way (CALL up, PUT down) over the last release_seconds; 0 = never.
    # 42 sessions (Nov 2 2026 - Jan 1 2027), affordable ELITE / EXPLODING picks under 50% off
    # the 09:20 low inside the pause, after charges:
    #   CALL index not moving: 377 picks, avg -Rs 46; index up >= 0.05%: 107 picks, avg +Rs 199.
    #   PUT  index not moving: 662 picks, avg -Rs 193; index down >= 0.05%: 152 picks, avg
    #   -Rs 290 (7 of 20 days up) - letting PUTs go loses more, so the PUT side stays off.
    sideways_afternoon_release_call_move_pct: float = 0.05
    sideways_afternoon_release_put_move_pct: float = 0.0
    sideways_afternoon_release_seconds: float = 900.0  # needs < _LTP_1S_KEEP_SECONDS - 60
    chop_rally_day_modes_csv: str = "CHOP + RALLY,MOMENTUM RALLY"
    # Midday chop window + post-win + different strike: block explosion ladder; waive fresh sudden lift / #866 / adjacent peak-keep.
    chop_midday_post_win_different_strike_block_enabled: bool = True
    chop_midday_post_win_min_win_inr: float = 2000.0
    chop_midday_post_win_fresh_lift_max_base_rel_pct: float = 10.0
    chop_midday_post_win_fresh_sudden_lift_min_velocity_3s: float = 0.65
    # All session after a win: block different-strike explosion ladder (Oct30 23150/23050); same waivers as midday guard.
    session_post_win_different_strike_block_enabled: bool = True
    session_post_win_different_strike_min_win_inr: float = 2000.0
    # Scale "a win" to the sizing book: > 0 replaces the fixed INR floor (2% of Rs 20k = Rs 400).
    # Dec 15: SENSEX 84500 PE +Rs 614 at 1 lot never reached Rs 2,000, so 46 s later the
    # 84200 PE ladder went through (-Rs 804). CE/PE symmetric.
    session_post_win_different_strike_min_win_capital_pct: float = 0.02
    # Block only within this many minutes of the winning exit (0 = rest of session, legacy).
    # Tape Nov 02-Dec 11 (257 rule-passing picks): 10 min = +Rs 2.4k, 1 day better / 0 worse;
    # whole session = +Rs 2.7k, 3 better / 2 worse.
    session_post_win_different_strike_window_minutes: float = 10.0
    # Same strike re-entry after win only when premium is not far above the winning entry (Oct30 22950 @ ~168 vs ~94).
    same_strike_post_win_premium_blowout_block_enabled: bool = True
    same_strike_post_win_max_premium_above_win_entry_pct: float = 28.0
    same_strike_post_win_premium_blowout_min_velocity_3s: float = 2.5
    # Session repeat discipline (#676 book): one open leg per index+side; fresh-base same-strike; 22% pad.
    # 21-day radar replay: this bundle (without extra ladder blocks) ~+₹97k; #890 ladder alone ~−₹209k.
    session_repeat_discipline_enabled: bool = True
    session_repeat_discipline_day_modes_csv: str = (
        "CHOP + RALLY,CHOP DAY,CHOP (PRE-10),MOMENTUM RALLY,MIXED DAY,NORMAL,"
        "BULLISH DAY,LEAN BULLISH,BEARISH DAY,LEAN BEARISH,EXPIRY DAY"
    )
    session_repeat_discipline_exclude_day_modes_csv: str = "EXPIRY WORST,NO_DATA"
    session_repeat_discipline_max_open_legs_per_symbol_side: int = 1
    session_repeat_discipline_block_same_strike_after_loss: bool = True
    session_repeat_discipline_same_strike_post_win_requires_fresh_base: bool = True
    session_repeat_discipline_same_strike_post_win_max_premium_above_win_entry_pct: float = 22.0
    # Legacy env aliases (still read as fallbacks; #891 on main)
    chop_rally_session_discipline_enabled: bool = True
    chop_rally_max_open_legs_per_symbol_side: int = 1
    chop_rally_block_same_strike_after_loss: bool = True
    chop_rally_same_strike_post_win_requires_fresh_base: bool = True
    chop_rally_same_strike_post_win_max_premium_above_win_entry_pct: float = 22.0
    # Sep-9 best trades: allow FTV + V near-base; block generic EXPLOSIVE mid-rip chase.
    elite_trade_v_rip_only_enabled: bool = False
    elite_trade_block_explosive_chase_enabled: bool = True
    elite_trade_block_explosive_chase_min_local_pct: float = 22.0
    # Near-base COLD_BASE entries at max lots when EliteScore ≥90 (₹50→₹100 runners).
    best_trade_near_base_max_lots_enabled: bool = True
    best_trade_near_base_min_elite_score: float = 90.0
    best_trade_near_base_max_local_pct: float = 20.0
    # Sep 9 intent — post-Sep17 hard gate (#653–#654); Sep 9–17 profile: enforcement off (HUD/lanes remain).
    sep09_intent_enforcement_enabled: bool = False
    sep09_intent_one_rip_per_side_enabled: bool = True
    sep09_intent_max_minutes_after_armed_base: float = 12.0
    sep09_intent_max_minutes_after_detect_fallback: float = 15.0
    sep09_intent_min_pullback_from_peak_pct: float = 8.0
    sep09_intent_max_spike_run_pct: float = 18.0
    sep09_intent_max_local_base_pct: float = 20.0
    sep09_intent_blocks_must_take_bypass: bool = True
    sep09_intent_rank_one_strict_enabled: bool = True
    sep09_intent_rank_one_requires_entry_window: bool = True
    sep09_intent_blocks_rank_one_full_budget: bool = True
    sep09_intent_opposite_flip_waive_enabled: bool = True
    # 9:15–9:45 first open premium rip per side (Sep28 22850 PE ₹18→80) — not afternoon chase.
    sep09_intent_open_premium_first_rip_waive_enabled: bool = True
    sep09_intent_open_premium_max_minutes_after_armed: float = 25.0
    sep09_intent_open_premium_max_local_base_pct: float = 28.0
    sep917_open_premium_first_rip_waive_enabled: bool = True
    expiry_open_block_waive_open_premium_first_rip: bool = True
    # Sep 9 two-lane per side: open first rip (waived) + one afternoon structural second leg (CE/PE).
    sep09_intent_two_lane_per_side_enabled: bool = True
    sep09_intent_afternoon_structural_rip_enabled: bool = True
    sep09_intent_afternoon_structural_min_hour: int = 12
    sep09_intent_afternoon_structural_min_minute: int = 0
    sep09_intent_afternoon_structural_max_local_base_pct: float = 20.0
    sep09_intent_afternoon_structural_min_minutes_since_prior_close: float = 20.0
    sep09_intent_afternoon_structural_requires_different_strike: bool = True
    sep917_afternoon_structural_lane_enabled: bool = True
    # Sep 9–17 live checklist — HUD only; hard gate (#655) off for Sep 9–17 production profile.
    sep917_live_checklist_enforcement_enabled: bool = False
    # Persist radar archive + premium tape on WS overlay (9:15+), not only on entry scan.
    radar_record_on_ws_overlay_enabled: bool = True
    # Off. Oct 19 deep ITM selections (23050+ PE, SENSEX calls) died here
    # after the selector had already chosen them. Cheap near-base preference
    # stays a rank signal, not an order refuse.
    best_trade_block_chop_deep_chase_enabled: bool = False
    best_trade_deep_chase_min_premium_inr: float = 120.0
    best_trade_deep_chase_max_local_pct: float = 18.0
    best_trade_cheap_entry_max_premium_inr: float = 85.0
    # SENSEX/BANKNIFTY near-base LTPs ≈ 3× NIFTY — scale cheap/deep/pad bands (not post-win guards).
    symbol_premium_scale_nifty: float = 1.0
    symbol_premium_scale_sensex: float = 3.0
    symbol_premium_scale_banknifty: float = 3.0
    symbol_premium_scale_crudeoil: float = 0.45
    symbol_premium_scale_naturalgas: float = 0.35
    symbol_premium_scale_goldm: float = 0.55
    # Near-base entry helpers (take trades) — on; distinct from Sep21 blockers.
    chop_rally_structure_bypass_enabled: bool = True
    chop_rally_structure_bypass_symbols_csv: str = "NIFTY,SENSEX,BANKNIFTY"
    chop_rally_structure_bypass_max_local_pct: float = 22.0
    chop_rally_structure_bypass_min_score: float = 55.0
    chop_rally_structure_bypass_min_flat_quality: float = 65.0
    # Cold first_lift v3 at scaled near-base (high absolute LTP, flat pre-vertical).
    large_ltp_base_cold_velocity_waiver_enabled: bool = True
    large_ltp_base_cold_velocity_max_local_pct: float = 22.0
    large_ltp_base_cold_velocity_min_flat_quality: float = 65.0
    # Fresh local-base windows through expiry week (#631).
    expiry_cycle_local_base_enabled: bool = True
    expiry_cycle_near_expiry_max_days: int = 2
    expiry_cycle_post_expiry_min_days: int = 4
    post_expiry_local_base_window_seconds: int = 900
    near_expiry_local_base_window_seconds: int = 1200
    mid_cycle_local_base_window_seconds: int = 1800
    post_expiry_near_base_max_pad_pct: float = 18.0
    near_expiry_near_base_max_pad_pct: float = 25.0
    post_expiry_local_base_entry_min_move_pct: float = 8.0
    post_expiry_local_base_chase_max_move_pct: float = 32.0
    near_expiry_local_base_entry_min_move_pct: float = 12.0
    near_expiry_local_base_chase_max_move_pct: float = 48.0
    post_expiry_first_lift_cold_v3_waiver_enabled: bool = True
    # Cheap OTM rank priority — off in Sep 9–17 legacy (ATM/ITM ₹18–350 only).
    best_trade_cheap_base_rank_priority_enabled: bool = False
    best_trade_cheap_base_min_premium_inr: float = 18.0
    best_trade_cheap_base_max_premium_inr: float = 80.0
    best_trade_cheap_base_max_local_pct: float = 22.0
    best_trade_cheap_base_max_off_extreme_pct: float = 35.0
    best_trade_cheap_base_rank_bonus: float = 45.0
    best_trade_cheap_base_ftv_v_bonus: float = 12.0
    best_trade_deep_itm_min_premium_inr: float = 120.0
    best_trade_deep_itm_rank_penalty: float = 60.0
    # Expiry: block cheap OTM — NIFTY ₹18–80; SENSEX/BANKNIFTY all OTM (ATM ~₹300–500).
    best_trade_block_expiry_cheap_otm_enabled: bool = True
    best_trade_expiry_cheap_otm_min_premium_inr: float = 18.0
    best_trade_expiry_cheap_otm_max_premium_inr: float = 80.0
    best_trade_expiry_itm_atm_only_symbols_csv: str = "SENSEX,BANKNIFTY"
    # NIFTY expiry ↔ SENSEX expiry book (paper replay first — enable on EC2 paper before live).
    nifty_expiry_sensex_parity_enabled: bool = False
    nifty_expiry_itm_atm_only_enabled: bool = True
    # NIFTY expiry LTPs sit near strike (often <₹200) — not SENSEX-scale premiums; cap is headroom only.
    nifty_expiry_max_option_premium_inr: float = 250.0
    nifty_expiry_min_option_premium_inr: float = 10.0
    expiry_nifty_itm_scan_range: float = 1200.0
    nifty_expiry_stop_abs_max_points: float = 12.0
    # Allow Sep15-style mid-rip ELITE entries (deep ITM while expanding to top LTP).
    best_trade_mid_rip_entry_enabled: bool = True
    best_trade_mid_rip_min_elite_score: float = 88.0
    best_trade_base_first_enabled: bool = True
    best_trade_base_first_legacy_profile_only: bool = True
    best_trade_base_first_rank_bonus: float = 14.0
    best_trade_off_base_rank_penalty: float = 12.0
    best_trade_new_base_moment_enabled: bool = True
    # Sep 9–17 book: EOD replay entries were 10–14.5% off session base (28/28 ≤15%).
    best_trade_sep917_base_shape_align_enabled: bool = True
    best_trade_sep917_near_base_max_local_pct: float = 15.0
    best_trade_disable_mid_rip_when_base_first: bool = True
    best_trade_controlled_chase_enabled: bool = True
    best_trade_controlled_chase_max_local_pct: float = 32.0
    best_trade_controlled_chase_min_elite_score: float = 90.0
    best_trade_controlled_chase_rank_bonus: float = 8.0
    best_trade_controlled_mid_rip_enabled: bool = True
    premium_vertical_chase_allow_controlled_waiver: bool = True
    # Minimum hold before adaptive SL on executed entries — Sep15 23500 PE exited @77s.
    executed_entry_min_hold_before_loss_seconds: int = 300
    executed_entry_elite_min_hold_before_loss_seconds: int = 600
    mid_rip_never_green_grace_seconds: float = 600.0
    # Sep15 NIFTY 23400 PE: ELITE v_rip_session_low at 20–27% off base blocked elite_v_rip_only + local cap.
    elite_mega_vertical_bypass_enabled: bool = True
    elite_mega_vertical_bypass_max_local_pct: float = 27.0
    elite_mega_vertical_bypass_min_peak_move_pct: float = 35.0
    elite_mega_vertical_bypass_min_run_pct: float = 28.0
    elite_mega_vertical_bypass_waive_v_rip_only: bool = True
    elite_mega_vertical_bypass_waive_shallow_first_lift: bool = True
    elite_mega_vertical_bypass_extend_local_cap: bool = True
    # Block flatVerticalQuality chase above ceiling (EOD: FVQ 80–89 → 33% win).
    elite_trade_block_fvq_above: float = 80.0
    # Block very shallow local-base entries until TRIGGERED+ confirms lift (not first tick).
    # OFF (Dec 03): waiting for lift confirmation near the base is what misses the moment.
    # Radar tape Nov 02–Dec 02, one position per index, planned stop + trail exits: entries
    # these two shallow first-lift gates blocked averaged +3.6 %/trade (8/13 days profitable,
    # Nov 02–20) and +2.6 % (5/7 days, Nov 23–Dec 02). Re-enable by env if it misbehaves.
    elite_trade_shallow_lift_block_enabled: bool = False
    elite_trade_shallow_lift_max_local_pct: float = 10.0
    elite_trade_shallow_lift_min_stage: str = "TRIGGERED"
    # Require ≥2 radar milestones when milestoneCount is present on evidence.
    elite_trade_min_milestone_depth: int = 2
    # Block Elite on MOMENTUM RALLY + WORST dayType only (keep CHOP+RALLY/WORST).
    elite_trade_block_worst_day_type_enabled: bool = True
    # Block CALL on chop day modes when still very near base (Sep03 EOD loser).
    # Off with symmetric CE/PE — PE never had this; CE uses same near-base explosive path.
    elite_call_chop_shallow_block_enabled: bool = True
    elite_call_chop_shallow_max_local_pct: float = 10.0
    # V-RIP shallow entries must show firstLift, not tier-inferred breakout alone.
    # OFF (Dec 03) together with elite_trade_shallow_lift_block_enabled — same evidence.
    elite_v_rip_shallow_require_first_lift_enabled: bool = False
    # PUT V-RIP with confirmed lift near base: calibrated FVQ ceiling (not full exempt).
    elite_fvq_put_v_rip_lift_ceiling: float = 85.0
    elite_fvq_put_v_rip_lift_max_local_pct: float = 15.0
    # Sep07 23750 PE: grade-S near-strike armed launch blocked at FVQ 86 — cautious bypass.
    elite_fvq_near_strike_bypass_enabled: bool = True
    elite_fvq_near_strike_bypass_ceiling: float = 92.0
    elite_fvq_near_strike_bypass_max_steps: int = 2
    elite_fvq_near_strike_bypass_max_local_pct: float = 15.0
    elite_fvq_near_strike_bypass_min_grade: str = "S"
    # Trend-day bonus slot: one extra weekly entry when score ≥ threshold on rally days.
    elite_trend_day_bonus_slot_enabled: bool = True
    elite_trend_day_bonus_min_score: float = 98.0
    elite_trend_day_bonus_day_modes: str = "MOMENTUM RALLY,BULLISH DAY"
    # Pre-entry: shrink lots to fit per_trade_risk instead of hard reject (elite only).
    elite_preentry_risk_cap_reduce_enabled: bool = True
    elite_preentry_risk_cap_min_lots: int = 1
    # Chop-day elite runners: tighter time-stop vs default 1800s hold.
    explosion_chop_elite_max_hold_seconds: int = 900
    # Relax (don't skip) failed_launch thresholds on elite runner entries.
    elite_failed_launch_relax_enabled: bool = True
    elite_failed_launch_relax_min_score: float = 90.0
    elite_failed_launch_relax_min_grade: str = "A"
    elite_failed_launch_relax_require_good_timing: bool = False
    elite_failed_launch_relax_max_local_base_pct: float = 20.0
    elite_failed_launch_relaxed_max_hold_seconds: int = 300
    elite_failed_launch_relaxed_max_best_points: float = 5.0
    elite_failed_launch_relaxed_min_loss_points: float = 3.0
    elite_failed_launch_relaxed_max_velocity_3s: float = -1.0
    elite_failed_launch_relax_min_velocity_3s: float = 0.0
    # Auto-stamp maxProfitCapture + vBaseFtvRunner on elite near-base V/FTV entries.
    elite_runner_exit_bundle_enabled: bool = True
    elite_runner_exit_max_local_base_pct: float = 15.0
    elite_runner_exit_min_score: float = 90.0
    elite_runner_exit_min_grade: str = "A"
    # Skip timestamp exits that cut bundle-stamped runners before the move develops.
    elite_runner_skip_failed_launch_enabled: bool = True
    elite_runner_skip_barely_green_enabled: bool = True
    elite_runner_skip_time_stop_enabled: bool = True
    elite_runner_skip_time_stop_min_hold_seconds: int = 600
    elite_runner_skip_time_stop_max_best_points: float = 3.0
    elite_runner_stage_trail_min_hold_seconds: float = 240.0
    # Parabolic trail after +100% MFE on V-base runners (looser giveback / extension).
    ftv_vbase_parabolic_trail_enabled: bool = True
    ftv_vbase_parabolic_giveback_ratio: float = 0.40
    ftv_vbase_parabolic_extend_hot_stages: float = 5.0
    # One-week validation: lower local-base floors so detection, grading, and entry
    # can fire at 2–15% pad. Use /api/ai/local-base-audit/{date} to score each day.
    local_base_audit_week_enabled: bool = False
    # S_STRICT = top ELITE/EXPLODING at local base only — mid armed prints must
    # not auto-grade S from the +12 armed-launch boost alone (Aug18 mid EXPLODING).
    ftv_s_strict_min_explosion_score: float = 85.0
    ftv_s_strict_min_quality: float = 70.0
    ftv_s_strict_min_velocity_3s: float = 2.5
    ftv_s_strict_min_velocity_9s: float = 1.75
    ftv_s_strict_require_cvd_buying: bool = True
    ftv_s_strict_min_local_base_move_pct: float = 5.0
    ftv_s_strict_max_local_base_move_pct: float = 25.0
    # Winner-like ELITE/EXPLODING at local base (historical book winners) — ordinary
    # sleeve. Clears past winners that miss CVD-acceleration TOP_FTV_A / full S, while
    # still rejecting Aug18 mid EXPLODING (~71 / quality B).
    winner_local_base_enabled: bool = True
    winner_local_base_min_explosion_score: float = 75.0
    winner_local_base_min_quality: float = 70.0
    winner_local_base_min_tqs: float = 50.0
    winner_local_base_min_velocity_3s: float = 2.2
    winner_local_base_min_velocity_9s: float = 1.5
    winner_local_base_min_local_base_move_pct: float = 5.0
    winner_local_base_max_local_base_move_pct: float = 25.0
    winner_local_base_max_capital_pct: float = 0.35
    # Early FTV in the 5–25% pad with heat counts as a fresh causal trigger for
    # WINNER / TOP_FTV_A even when armed (≤15%) has expired and first-lift (≥15%)
    # has not flipped yet — closes the radar-sees-it / auth-says-chase lag.
    # Floors stay ≥75/70 so Aug18 mid EXPLODING (~71/B) stays blocked.
    winner_local_base_early_ftv_fresh_enabled: bool = True
    # On WORST / EXPIRY WORST days, WINNER sleeve also needs real option CVD buying
    # (volume-surge alone is too soft for chop).
    winner_local_base_require_cvd_on_worst: bool = True
    # Prefer winner-shaped local-base prints in selector rank so they clear rank-1
    # while still inside the 5–25% catch window (before 100%+ FTV leaves the pad).
    winner_local_base_rank_bonus: float = 28.0
    # Final ftv_authorization_policy mirrors ICT #334 floors on EXPIRY WORST so
    # afternoon mid-EXPLODING cannot clear WINNER / S_STRICT outside midday trap.
    ftv_policy_expiry_worst_block_enabled: bool = True
    ftv_policy_expiry_worst_min_tier: str = "ELITE"
    ftv_policy_expiry_worst_min_quality: float = 85.0
    ftv_policy_expiry_worst_min_score: float = 90.0
    ftv_policy_expiry_worst_min_velocity_3s: float = 3.0
    # Separate rank-1 authorization for winner-like ELITE/EXPLODING current-data FTV A.
    # Historical profiles are not treated as proof because old rows lack v9/CVD.
    top_ftv_a_enabled: bool = True
    top_ftv_a_min_explosion_score: float = 90.0
    top_ftv_a_min_quality: float = 70.0
    top_ftv_a_min_tqs: float = 50.0
    top_ftv_a_min_velocity_3s: float = 2.5
    top_ftv_a_min_velocity_9s: float = 1.75
    top_ftv_a_normal_max_move_pct: float = 25.0
    top_ftv_a_max_capital_pct: float = 0.90
    # Extension from 25–40% requires exceptional acceleration and stronger quality.
    top_ftv_a_exceptional_min_explosion_score: float = 95.0
    top_ftv_a_exceptional_min_quality: float = 85.0
    top_ftv_a_exceptional_min_tqs: float = 55.0
    top_ftv_a_exceptional_min_velocity_3s: float = 5.0
    top_ftv_a_exceptional_min_velocity_9s: float = 2.5
    top_ftv_a_exceptional_max_move_pct: float = 40.0
    # When index spot helpers confirm the lift, waive CVD-acceleration for TOP_FTV_A
    # (accel often prints after the first take window — Aug19 shape).
    top_ftv_a_index_helpers_waive_cvd_accel: bool = True
    # Inside the early local-base pad (8–25%), soften TOP_FTV_A velocity and CVD
    # when v-rip / volume awakening already proved causal heat (Aug24 misses).
    top_ftv_a_pad_velocity_min_move_pct: float = 8.0
    top_ftv_a_pad_velocity_max_move_pct: float = 25.0
    top_ftv_a_pad_waive_cvd_when_volume_awake: bool = True
    # WINNER sleeve → max lots when index helpers confirm (else stays 35%).
    winner_local_base_index_helpers_max_lots: bool = True
    # Exception: BUILDING only as "elite build" — chart-aligned ICT flat→vertical
    # with ELITE-grade score + hot velocity. Aug7 cold BUILDING (score 56, v3 1.7)
    # must wait for ELITE print or upgrade into these bars.
    explosion_building_aligned_ict_enabled: bool = True
    explosion_building_elite_min_score: float = 62.0
    explosion_building_elite_min_velocity_3s: float = 2.5
    # Sustained heat — Aug10 BUILDING CE spiked v3 then died (v9≈0). Require hot v9.
    explosion_building_elite_min_velocity_9s: float = 2.5
    explosion_building_elite_min_ict_score: float = 35.0
    # WORST / BREAKOUT_ONLY BUILDING ICT block — off for Sep 9–17 production profile.
    worst_day_block_building_ict: bool = False
    # Non-must-take ELITE/EXPLODING: prefer early local-base pad (must-take may go to 65%).
    elite_local_base_max_move_pct: float = 40.0
    # GainzAlgo-style Smart Ichimoku — HMA cloud + logistic break-P confirm on
    # ICT flat→vertical ELITE/EXPLODING (and elite-BUILDING). Filters shallow fakes.
    smart_ichimoku_use_hma: bool = True
    smart_ichimoku_tenkan_period: int = 9
    smart_ichimoku_kijun_period: int = 26
    smart_ichimoku_senkou_b_period: int = 52
    smart_ichimoku_displacement: int = 26
    smart_ichimoku_break_min_probability: float = 0.60
    smart_ichimoku_continuation_min_probability: float = 0.55
    smart_ichimoku_flat_vertical_confirm_enabled: bool = True
    # Index candlestick patterns (engulfing, marubozu, pin bar, stars, soldiers/crows)
    # confirm FTV/V premium structure when the 5m spot chart label lags the turn.
    ftv_candlestick_confirm_enabled: bool = True
    ftv_candlestick_min_pattern_strength: float = 68.0
    ftv_candlestick_require_ftv_structure: bool = True
    ftv_candlestick_min_flat_vertical_quality: float = 50.0
    ftv_candlestick_chart_bypass_enabled: bool = True
    ftv_candlestick_chart_bypass_min_score: float = 25.0
    ftv_candlestick_max_adverse_mom5_pct: float = 0.08
    ftv_candlestick_rank_bonus_enabled: bool = True
    ftv_candlestick_rank_bonus_max: float = 10.0
    smart_ichimoku_weight_rsi: float = 0.85
    smart_ichimoku_weight_stoch: float = 0.65
    smart_ichimoku_weight_zscore: float = 0.90
    smart_ichimoku_weight_depth: float = 1.10
    # Explosion entries only when index chart agrees with option side (CALL↔BULLISH,
    # PUT↔BEARISH). No counter-trend FOMO; flat→vertical is taken only when aligned.
    explosion_require_chart_align_enabled: bool = True
    # Selector parity: let a CONFIRMED local base off which the side is breaking survive
    # the selection-time chart-align drop, the same way check_explosion_entry already
    # honors local_base_ichimoku_chart_bypass. Without this, a genuine base rip whose 5m
    # spot chart hasn't flipped yet (e.g. SENSEX PE at a tight base) is silently dropped
    # in _explosion_candidates before the downstream local-base bypass can admit it. The
    # bypass still requires a confirmed base AND non-adverse live momentum, so this can
    # never admit counter-trend chop.
    explosion_selector_local_base_chart_bypass_enabled: bool = True
    # Never block ELITE explosions — skip extended-chase / live-confirm /
    # composer stand-down. Fake-trap + late-fade still apply (real PF killers).
    # Premium band still applies (no ₹3 OTM). Timing COLD/LATE/CHASE still
    # refuses the bypass when elite_bypass_requires_hot.
    explosion_elite_never_block_enabled: bool = True
    # Top ELITE/EXPLODING ATM/ITM inside near-base window → never block (Aug5 24500).
    explosion_top_must_take_enabled: bool = True
    explosion_top_must_take_tiers_csv: str = "ELITE,EXPLODING"
    explosion_top_must_take_min_score: float = 55.0
    explosion_top_must_take_require_atm_itm: bool = True
    explosion_top_must_take_require_chart_align: bool = True
    # Soft: index tick helpers confirm side even when 5m chart label lags.
    explosion_top_must_take_allow_index_helpers: bool = True
    # Must-take may skip window/live/timing/composer only after anti-chase + coil confirm.
    explosion_top_must_take_require_expansion_confirm_enabled: bool = True
    # Soft bypass fake-trap block for must-take ELITE/EXPLODING (still evaluates).
    top_must_take_bypasses_fake_trap: bool = True
    top_must_take_fake_trap_requires_index: bool = False
    # Per-trade timing quality (GOOD/OK/COLD/LATE/CHASE) — blocks cold ELITE fills.
    entry_timing_assessment_enabled: bool = True
    entry_timing_cold_max_velocity_3s: float = 1.5
    entry_timing_ok_min_velocity_3s: float = 1.5
    entry_timing_good_min_velocity_3s: float = 2.0
    entry_timing_late_min_peak_pct: float = 55.0
    entry_timing_late_max_live_velocity_3s: float = 1.0
    # Dec 29: LATE judged the move from the session low to the day's peak with no order —
    # a 09:50 peak of 250 before a crash to 25 read "+974 %, late" at 26 (25200 CE). When
    # the peak came before the current low, the "already ran" rules (entry_timing LATE /
    # session chase, ict_late_fade_chase) judge the run off the low instead. Unknown order
    # (e.g. right after a restart, before the tape restore) keeps the old read.
    late_peak_since_low_enabled: bool = True
    entry_timing_cold_block_on_chop: bool = True
    entry_timing_cold_lot_cap: int = 3
    entry_timing_elite_bypass_requires_hot: bool = True
    # A structured pause may be watched/taken small only while premium velocity remains
    # positive. Negative velocity is a failed launch, not a max-size local-base entry.
    entry_timing_structured_cold_base_allow: bool = True
    entry_timing_structured_cold_min_velocity_3s: float = 0.5
    entry_timing_structured_cold_lot_cap: int = 3
    entry_timing_structured_cold_max_lots: bool = False
    entry_timing_structured_cold_building_min_velocity_3s: float = 1.5
    entry_timing_structured_cold_require_heat: bool = True
    entry_timing_structured_cold_require_aligned: bool = True
    # Ordinary entries use at most 35% capital. The configured 90% sleeve is reserved
    # for a proven armed-base launch with positive v3/v9, CVD buying and acceleration.
    ordinary_entry_max_capital_pct: float = 0.35
    full_sleeve_requires_armed_launch: bool = True
    full_sleeve_requires_cvd: bool = True
    full_sleeve_requires_cvd_acceleration: bool = True
    # Promote high-confidence radar explosions the missed-trade monitor flags as bullish/base-window.
    # Does NOT trade premium_out_of_band cheap OTM chases (Jul20 24550 @ ₹3 — correctly blocked).
    missed_explosion_promote_enabled: bool = True
    missed_explosion_promote_min_score: float = 70.0
    missed_explosion_promote_min_move_pct: float = 28.0
    missed_explosion_promote_max_move_pct: float = 65.0
    missed_explosion_promote_rank_bonus: float = 22.0

    # Paper should mirror live execution (broker flow + slippage) before going live
    paper_live_parity_enabled: bool = True
    paper_simulate_broker_orders: bool = True  # resolve instrument + paper order ids in parity mode
    # Local paper lab: mirror EC2 tick stream via public prod snapshots (no second Upstox OAuth).
    paper_lab_prod_api_base: str = ""
    paper_lab_use_prod_snapshots: bool = False
    lab_session_tag: str = ""
    lab_experiment_notes: str = ""
    # Paper lab: base → max-rip experiment (never on live).
    paper_lab_base_rip_enabled: bool = False
    paper_lab_base_rip_max_local_base_pct: float = 18.0
    paper_lab_base_rip_min_velocity_3s: float = 1.5
    paper_lab_base_rip_min_explosion_score: float = 55.0
    paper_lab_base_rip_max_session_move_pct: float = 28.0
    paper_lab_base_rip_rank_bonus: float = 22.0
    paper_lab_base_rip_ladder_keep_ratio: float = 0.85
    paper_lab_base_rip_hot_defer_velocity_3s: float = 1.6
    # Cloud VM: local Upstox ticks (sync token from prod — no second OAuth redirect on VM).
    vm_upstox_local_enabled: bool = False
    paper_lab_vm_token_sync_key: str = ""
    # Control password (owner, Dec 27): POST/PUT/PATCH/DELETE under /api/ need header
    # X-Admin-Key equal to this. Empty = lock off. Set it only on the server (GitHub secret
    # ADMIN_API_KEY → deploy writes it to /opt/nexusquant/env); never commit it.
    admin_api_key: str = ""
    # EC2 only: allow GET /api/paper-lab/vm-upstox-session when key matches.
    paper_lab_vm_token_sync_export_enabled: bool = False

    # Paper slippage — realistic fills for milestone / PnL (ignored on live broker fills)
    paper_slippage_enabled: bool = True
    paper_slippage_entry_points: float = 1.0
    paper_slippage_exit_points: float = 0.75
    paper_slippage_explosion_mult: float = 1.5
    paper_slippage_swing_mult: float = 0.85
    paper_brokerage_round_trip_inr: float = 40.0
    # Realistic Indian options charges (F&O buy) — replaces flat brokerage so paper P&L
    # matches live net, esp. once positions size up. Turnover-based: brokerage + STT +
    # exchange txn + SEBI + stamp + GST. Rates ~Zerodha 2024-25 (configurable).
    realistic_charges_enabled: bool = True
    charge_brokerage_per_order_inr: float = 20.0     # ₹20/order cap
    charge_brokerage_pct: float = 0.0003             # or 0.03% of turnover, whichever lower
    charge_stt_pct_sell: float = 0.000625            # 0.0625% on SELL premium
    charge_exchange_txn_pct: float = 0.00035         # ~0.035% of premium turnover (both sides)
    charge_sebi_pct: float = 0.000001                # ₹10 per crore
    charge_stamp_pct_buy: float = 0.00003            # 0.003% on BUY premium
    charge_gst_pct: float = 0.18                     # 18% on brokerage+exchange+SEBI

    # Explosion capture — Jun 25 +₹66K profile: micro locks, trails, 12pt standard target
    explosion_min_velocity_3s: float = 2.0
    explosion_min_velocity_9s: float = 3.0
    explosion_early_velocity_3s: float = 3.0
    explosion_early_volume_surge: float = 1.5
    explosion_scan_range: int = 800
    explosion_sensex_scan_range: int = 1500
    explosion_worst_day_scan_range: int = 500
    explosion_sensex_worst_day_scan_range: int = 500
    explosion_atm_proximity_bonus_max: float = 8.0
    explosion_otm_depth_penalty_per_step: float = 3.0
    explosion_peak_chase_guard_enabled: bool = True
    explosion_peak_chase_min_premium_mom_pct: float = 15.0
    explosion_peak_chase_max_otm_steps: int = 3
    explosion_peak_chase_min_session_move_pct: float = 40.0
    # Extended-session chase hard block — PF killer (Jul17 24250 CE entered +91%).
    # Hard ceiling aligned to early/must-take window max (10–65%) — book: 70–100% WR=0.
    explosion_extended_chase_block_enabled: bool = True
    explosion_extended_chase_min_move_pct: float = 65.0
    # Soft zone: shrink size approaching the hard ceiling.
    explosion_extended_soft_min_move_pct: float = 55.0
    # Don't chase the EXHAUSTION of a completed move (symmetric CE/PE). If the contract's
    # premium already ran >= min_run in the recent window AND we'd enter within near_top_frac
    # of that window's peak, the leg is spent — block (today's live PUT 23950: bought near the
    # low at 10:47 as the down-move exhausted, V-reversed, stopped). Near-base entries are
    # exempt by construction (current sits at the window low, not its peak), so this never
    # blocks a genuine base entry — only the late/mid-rip chase.
    explosion_post_peak_chase_guard_enabled: bool = True
    explosion_post_peak_chase_lookback_seconds: float = 900.0
    explosion_post_peak_chase_min_run_pct: float = 0.25
    explosion_post_peak_chase_near_top_frac: float = 0.12
    # Sep 24 post-spike dump (#639) — off for Sep 9–17 production profile.
    premium_post_spike_dump_guard_enabled: bool = False
    premium_post_spike_dump_min_drawdown_pct: float = 12.0
    premium_post_spike_dump_min_spike_run_pct: float = 35.0
    premium_post_spike_dump_near_low_frac: float = 0.18
    premium_post_spike_dump_min_velocity_3s: float = -0.15
    premium_post_spike_dump_min_velocity_9s: float = -0.25
    premium_post_spike_dump_chart_bars: int = 24
    premium_post_spike_dump_min_big_red_bars: int = 2
    premium_post_spike_dump_big_body_mult: float = 1.25
    live_execution_trade_score_enabled: bool = True
    live_execution_trade_score_dump_penalty: float = 45.0
    live_execution_trade_score_mom_factor: float = 8.0
    premium_dump_opposite_side_rank_enabled: bool = True
    premium_dump_opposite_side_rank_bonus: float = 12.0
    premium_dump_opposite_side_breadth_bonus: float = 6.0
    live_entry_score_stamp_on_alerts: bool = True
    live_entry_score_replace_candidate_score: bool = True
    live_entry_score_gate_enabled: bool = True
    live_entry_score_min_elite: float = 46.0
    live_entry_score_min_exploding: float = 42.0
    live_entry_score_min_default: float = 38.0
    live_entry_score_negative_v3_penalty_per_point: float = 2.0
    live_entry_score_negative_v3_deadband: float = 0.55
    live_entry_score_high_radar_soft_penalty_min: float = 94.0
    live_entry_score_high_radar_penalty_scale: float = 0.45
    live_entry_score_dump_cap: float = 42.0
    live_entry_score_chase_max_range_position: float = 0.58
    live_entry_score_chase_max_velocity_3s: float = 0.0
    live_entry_score_chase_range_penalty_scale: float = 90.0
    # Sep28: hot v3 near top of session range after extended rip — still a chase.
    live_entry_score_chase_hot_v3_extended_spike_enabled: bool = True
    live_entry_score_chase_hot_v3_min_spike_run_pct: float = 18.0
    live_entry_score_chase_hot_v3_min_range_position: float = 0.72
    live_entry_score_chase_hot_v3_penalty_scale: float = 120.0
    premium_vertical_chase_block_enabled: bool = True
    premium_vertical_chase_legacy_profile_only: bool = True
    premium_vertical_chase_max_drawdown_from_high_pct: float = 8.0
    premium_vertical_chase_min_momentum5_pct: float = 35.0
    premium_vertical_chase_min_session_range_position: float = 0.78
    # Armed-base explosion: wait for pullback when fill chases too far above ICT base (CE/PE).
    local_base_pullback_entry_enabled: bool = True
    local_base_pullback_max_chase_inr: float = 20.0
    local_base_pullback_max_chase_pct: float = 7.0
    local_base_pullback_min_drawdown_from_high_pct: float = 3.0
    local_base_pullback_tiers_csv: str = "ELITE,EXPLODING"
    # Nov 3 23550 CE — near_base_v bypass at ₹180/session-top after open rip.
    premium_extended_session_chase_block_enabled: bool = True
    premium_extended_session_afternoon_only: bool = True
    premium_extended_session_min_range_position: float = 0.82
    premium_extended_session_max_premium_inr: float = 145.0
    premium_extended_session_open_end_ist: str = "09:45"
    # Nov 5 SENSEX 79000 CE — index rip + fresh pad; allow near-base fill through PM session-top veto.
    premium_extended_session_index_lift_waiver_enabled: bool = True
    premium_extended_session_index_lift_max_local_pad_pct: float = 22.0
    execution_premium_htf_oppose_block_enabled: bool = True
    execution_premium_htf_oppose_min_trend_strength: float = 18.0
    execution_premium_htf_oppose_min_count: int = 2
    execution_premium_htf_oppose_index_anchor_bypass_enabled: bool = True
    pe_win_ce_mirror_block_fade_waiver_extended_session: bool = True
    live_entry_moment_waiver_enabled: bool = True
    live_entry_moment_min_live: float = 86.0
    live_entry_moment_min_radar: float = 92.0
    live_entry_moment_waives_exploding_tier: bool = True
    live_entry_moment_elite_score_floor: float = 84.0
    live_entry_best_trade_capture_enabled: bool = True
    live_entry_best_trade_capture_min_live: float = 88.0
    live_entry_best_trade_capture_min_radar: float = 95.0
    live_entry_best_trade_capture_max_capital_pct: float = 0.85
    live_entry_best_trade_capture_elite_score_floor: float = 78.0
    live_entry_best_trade_capture_elite_live_blend: float = 0.92
    live_entry_best_trade_capture_waives_elite_timing: bool = True
    live_entry_best_trade_capture_waives_fvq_chase: bool = True
    live_entry_best_trade_capture_waives_v_rip_shallow: bool = True
    live_entry_best_trade_capture_waives_near_miss: bool = True
    # Coil-top guard: BUILDING/WATCH must enter at the local-base floor of a consolidation,
    # not at the ceiling. Uses position within the recent premium window (current-low)/(high-low).
    # Sep 4 NIFTY 23900 CE: base ~135, coil top ~150, entry ~147 — off-low ~9% but position ~80%.
    explosion_coil_top_guard_enabled: bool = True
    explosion_coil_top_lookback_seconds: float = 900.0
    explosion_coil_top_min_run_pct: float = 0.06
    explosion_coil_top_max_run_pct: float = 0.28
    explosion_coil_top_max_position_frac: float = 0.50
    explosion_coil_top_tiers_csv: str = "WATCH,BUILDING"
    explosion_coil_top_breakout_min_velocity_3s: float = 2.0
    # Day-adaptive entry floors (coil-top, cold-base probe, BUILDING min velocity).
    entry_day_adaptive_enabled: bool = True
    entry_day_worst_coil_top_max_position_frac: float = 0.35
    entry_day_worst_coil_top_min_run_pct: float = 0.05
    entry_day_worst_coil_top_max_run_pct: float = 0.22
    entry_day_worst_building_cold_min_velocity_3s: float = 2.0
    entry_day_worst_cold_base_lot_cap: int = 2
    entry_day_worst_block_building_watch_cold_base: bool = True
    entry_day_worst_probe_max_capital_pct: float = 0.25
    entry_day_worst_consolidation_max_pad_pct: float = 22.0
    entry_day_worst_top_score_risk_bypass_min_score: float = 0.0
    entry_day_chop_coil_top_max_position_frac: float = 0.40
    entry_day_chop_coil_top_min_run_pct: float = 0.06
    entry_day_chop_coil_top_max_run_pct: float = 0.25
    entry_day_chop_building_cold_min_velocity_3s: float = 1.5
    entry_day_chop_cold_base_lot_cap: int = 3
    entry_day_chop_block_building_watch_cold_base: bool = True
    entry_day_chop_probe_max_capital_pct: float = 0.40
    entry_day_chop_consolidation_max_pad_pct: float = 26.0
    entry_day_chop_rally_coil_top_max_position_frac: float = 0.40
    entry_day_chop_rally_building_cold_min_velocity_3s: float = 1.5
    entry_day_normal_coil_top_max_position_frac: float = 0.50
    entry_day_normal_coil_top_min_run_pct: float = 0.06
    entry_day_normal_coil_top_max_run_pct: float = 0.28
    entry_day_normal_building_cold_min_velocity_3s: float = 1.2
    entry_day_normal_cold_base_lot_cap: int = 3
    entry_day_normal_probe_max_capital_pct: float = 0.40
    entry_day_normal_consolidation_max_pad_pct: float = 24.0
    entry_day_good_coil_top_max_position_frac: float = 0.50
    entry_day_good_coil_top_min_run_pct: float = 0.06
    entry_day_good_coil_top_max_run_pct: float = 0.30
    entry_day_good_building_cold_min_velocity_3s: float = 1.0
    entry_day_good_cold_base_lot_cap: int = 3
    entry_day_good_probe_max_capital_pct: float = 0.40
    entry_day_chop_rally_consolidation_max_pad_pct: float = 30.0
    entry_day_good_consolidation_max_pad_pct: float = 28.0
    probe_entry_max_capital_pct: float = 0.40
    # Session-level post-peak: a slow-grind rip (PE 15->100 over hours) shows only a small run
    # in the short window, so buying near the top slips through. Also reject entries within
    # near_top_frac of the SESSION peak after a big session run (Sep 1 live PUT 24050: entry
    # 94.8 vs ~100 session peak, +500% -> never green -> -19k). Near-base entries sit near the
    # session LOW, so this only blocks the exhausted-top chase.
    explosion_post_peak_chase_session_enabled: bool = True
    # Sep07 23700 PE: local pad ~10% but premium +56% above session trough — the 900s
    # post-peak window missed the hour-old rip. Block when far above session low without
    # confirmed lift; grade-S near-strike armed launch gets a higher cap (23750 path).
    explosion_session_trough_late_chase_enabled: bool = True
    explosion_session_trough_late_chase_min_lift_pct: float = 0.50
    # Owner (Dec 22): on a gap open the 09:15–09:16 auction prints are not the session's
    # real trough — PUTs read 250–300% "above the low" all day after a 09:16 print. The
    # trough late-chase check measures from the low seen after 09:15 + this many minutes
    # (CE and PE alike). 0 = old behaviour (low includes the opening prints / day OHLC).
    explosion_session_trough_ignore_open_minutes: float = 5.0
    explosion_session_trough_late_chase_grade_s_max_lift_pct: float = 0.60
    explosion_session_trough_late_chase_grade_s_max_steps: int = 2
    # first_lift stamp only waives trough chase when still near the session low.
    explosion_session_trough_first_lift_max_waive_lift_pct: float = 0.40
    # Sep07 23900 PE: block deep ITM fallback when near-strike OTM armed on same side.
    explosion_deep_itm_substitute_block_enabled: bool = True
    explosion_deep_itm_substitute_min_itm_steps: int = 1
    explosion_deep_itm_substitute_near_strike_max_steps: int = 2
    # Sep23 SENSEX 75100 CE: block deep OTM when ATM/near OTM (74800) is at structural base.
    explosion_far_otm_near_base_substitute_enabled: bool = True
    explosion_far_otm_near_base_substitute_max_near_steps: int = 2
    explosion_far_otm_near_base_substitute_min_far_steps: int = 3
    # Sep07 23750 PE: waive first_lift_structure lag for grade-S near-strike armed pad.
    near_strike_armed_near_miss_waive_enabled: bool = True
    near_strike_armed_near_miss_min_grade: str = "S"
    near_strike_armed_near_miss_max_steps: int = 2
    near_strike_armed_near_miss_max_local_pct: float = 15.0
    # High explosion score at armed local pad — waive quality/structure near-miss lag.
    armed_base_pad_near_miss_waive_enabled: bool = True
    armed_base_pad_near_miss_min_explosion_score: float = 80.0
    armed_base_pad_near_miss_max_local_pct: float = 15.0
    near_strike_armed_near_miss_min_quality: float = 40.0
    near_strike_armed_near_miss_min_score: float = 45.0
    armed_base_pad_near_miss_min_quality: float = 40.0
    armed_base_pad_near_miss_min_score: float = 45.0
    # Base-relative chase bypass — a fresh flat→vertical break off a consolidation base
    # (SENSEX 76300 PE: 30-100 range then 100-144 break) reads as high day-move but the
    # move FROM THE BASE is still early. Allow it when volume is rising + base move in window.
    ict_base_relative_chase_bypass_enabled: bool = True
    ict_base_relative_chase_max_move_pct: float = 65.0
    ict_base_relative_chase_abs_move_cap_pct: float = 160.0
    # Jul23 SENSEX 76400 PE: day-move +471% after an earlier run-up/dump, but the NEW leg
    # launched from the 14:35 local V-bottom (~42). Chase/entry must use that local base.
    # Tradeable local window aligned to early band 15–65% (Aug4 78700 PE entered ~54%).
    explosion_chase_use_local_base: bool = True
    explosion_local_base_chase_max_move_pct: float = 65.0
    # Local-base floor for structured ICT / immature — Aug7 BUILDING 24550 PE entered
    # at 13% off base and failed; require clearer break before sizing in (was 10).
    explosion_local_base_entry_min_move_pct: float = 15.0
    # Adaptive local-base entry window by tier/volume: ELITE + strong volume widens the
    # ceiling slightly inside the hard 65% cap; EXPLODING keeps the structured floor.
    local_base_adaptive_window_enabled: bool = True
    local_base_elite_chase_max_move_pct: float = 65.0
    local_base_exploding_entry_min_move_pct: float = 15.0
    local_base_wide_window_min_vol_surge: float = 3.0
    # Ignore micro baseRel (<8%) for immature/chase — Jul24 PUTs showed ~1–2%
    # "local base" noise while day-move was already mature (~28%).
    explosion_local_base_trust_min_move_pct: float = 8.0
    ict_local_base_lookback_polls: int = 16
    ict_local_base_min_dump_pct: float = 25.0
    # Swing base must be a real dump → low → bounce, in that order (was: any high/low pair,
    # so a steady fall 130→100 read as a base at 100). Kill switch for the old behaviour.
    ict_local_base_require_dump_then_bounce: bool = True
    ict_local_base_min_bounce_pct: float = 0.5
    # Medium-horizon local base: measure entry/chase from the recent ~30-min swing low
    # (the real "local base"), not the far full-session low. Aug5 24500 PE: 72 was ~9%
    # off the ~66 local base but read ~80% off the ~40 session low → wrongly a chase.
    # Preferred over off-session-low whenever local-base history exists.
    explosion_local_base_recent_window_enabled: bool = True
    explosion_extended_soft_lot_cap: int = 6
    explosion_hard_lot_cap: int = 10
    # Early capture window — HARD entry gate for unstructured ELITE/EXPLODING.
    # Book (lots≤20): mid-band winners; <22% and 70–100% lose. Ceiling 55→65 so
    # Aug4-style local-base rips (~54%) stay inside the pad (still hard-cut at 65+).
    # Structured ICT flat→vertical / swing V-base uses ict_structured_early_* (10–65).
    explosion_early_window_min_move_pct: float = 28.0
    explosion_early_window_max_move_pct: float = 65.0
    explosion_entry_window_hard_enabled: bool = True
    # Structured near-base path: ICT + heat may enter 15–65% off local base.
    # Aug4 SENSEX 78700 PE entered ~54% off local base (+₹18k) — old 45% ceiling
    # treated that as chase. Floor 10→15 so Aug7-style 13% BUILDING noise is skipped.
    ict_structured_early_entry_enabled: bool = True
    ict_structured_early_min_move_pct: float = 15.0
    ict_structured_early_max_move_pct: float = 65.0
    # Measure flat→vertical from the lowest premium in the flat window (true local base),
    # not the average — so the first lift appears at ~15% off the trough, not mid-chase.
    ict_flat_base_use_lowest: bool = True
    # Arm FTV / radar as soon as pad is in the structured entry band with heat.
    ict_first_lift_appear_enabled: bool = True
    # Radar appear floor — separate from the 15% structured ENTRY floor so first_lift
    # stamps at ~8% off the local base (CE + PE) while entry gates still wait for 15%.
    ict_first_lift_appear_min_move_pct: float = 8.0
    # Promote BUILDING/EXPLODING when ICT near-base structure fires before velocity tiers.
    near_base_ict_tier_promotion_enabled: bool = True
    near_base_tier_promotion_min_quality: float = 65.0
    ict_first_lift_min_velocity_3s: float = 1.2
    # Early momentum-ignition at the LOCAL BASE — catch the FTV as it ignites (1-10% off the
    # confirmed base) instead of waiting for the ~15% structured first-lift floor, which is why
    # entries land late (Aug31 24150 CE only caught at ~18% off base). Fires only for a top-tier
    # ELITE/EXPLODING contract at a confirmed base with a genuine ignition: v3 >= floor AND
    # accelerating (v3 >= v9) AND volume/CVD confirmation AND ATM/ITM. OPT-IN (default off) — it
    # admits earlier entries on the live path. ENABLED — the sole purpose is to catch these
    # ignitions at the base; the size/loss backstops (per-trade INR cap, daily stop, base-retest
    # sizing, fake-trap size caps) still bound each trade, they just don't block the entry.
    early_momentum_ignition_enabled: bool = True
    early_momentum_ignition_min_move_pct: float = 1.0
    early_momentum_ignition_max_move_pct: float = 10.0
    early_momentum_ignition_min_velocity_3s: float = 1.0
    early_momentum_ignition_min_vol_surge: float = 2.0
    # Catch FAST FTVs at the base: a 20->60 rip grades BUILDING at 1-10% off base and only
    # prints ELITE after it has already run 25%+ (a chase). Allow the ignition lane on BUILDING
    # too — but only on a STRONG, volume-backed accelerating ignition off a TIGHT base (the
    # signature a real fast FTV has at the base and a chop dud does not). This substitutes for
    # the quality/score floor, which lags at the base (score/quality rise WITH the move). Chase
    # guards (post-peak, timing, extended-chase) are untouched — this only opens the base window.
    early_momentum_ignition_allow_building: bool = True
    early_momentum_ignition_strong_velocity_3s: float = 2.5
    early_momentum_ignition_strong_vol_surge: float = 2.5
    early_momentum_ignition_tight_base_range_pct: float = 5.0
    # Flat-base coil breakout PREDICTOR — flag the setup while it's still flat (before the
    # tier/grade upgrades, which lag). Composes armed-base tightness + index squeeze/VWAP +
    # option CVD accumulation + side-regime into {coiling, readinessScore, predictedSide}.
    # Stamped on every alert (coilBreakoutPrediction) for radar visibility; a ripe coil whose
    # predicted side matches gets a soft rank nudge so the ignition lane can take it at the
    # first real move. Selection-only; never gates the live trigger/exit.
    coil_breakout_prediction_enabled: bool = True
    coil_prediction_influences_ranking: bool = True
    coil_prediction_max_range_pct: float = 5.0
    # GainzAlgo V2 Alpha-style decisive breakout candle — a strong-bodied engulfing bar with
    # RSI agreeing after a pullback (a genuine turn off the base, not chop). Non-repainting,
    # fires right as the coil breaks (earlier than the 45s smoothed drift on a grind-then-pop).
    # Used as a coil-predictor direction vote; additive selection signal, never a hard gate.
    decisive_candle_enabled: bool = True
    decisive_candle_body_ratio_min: float = 0.6
    decisive_candle_rsi_ceiling: float = 80.0
    decisive_candle_pullback_lookback: int = 5
    # GainzAlgo V2 Alpha on the OPTION premium (not just the index). An index-level candle
    # barely registers a huge option rip (₹15->100 is a small % on the index), so run the same
    # decisive-breakout detector on the contract's own premium tape (bucketed into OHLC bars).
    # A decisive BULLISH bar on the premium = the option broke decisively off its base. Added
    # as a coil-predictor direction vote (additive; the coil-armed lane still needs readiness +
    # quality + CVD), so it strengthens base-catch without loosening any gate.
    option_decisive_breakout_enabled: bool = True
    option_decisive_breakout_lookback_seconds: float = 900.0
    option_decisive_breakout_bucket_seconds: float = 30.0
    coil_prediction_min_direction_votes: int = 2
    coil_prediction_min_readiness_for_rank: float = 60.0
    coil_prediction_rank_bonus: float = 10.0
    # Coil-armed LOW-SCORE base entry — take a top FTV/V/ELITE/EXPLODING at the local base
    # while its score/grade is still LOW (they lag the move), when the coil predictor is
    # strongly ripe + directional + near-base. Bounded by a hard noise floor (never trades
    # junk). ENABLED — this is the lane that takes CE/PE AT the flat base before the score/thrust
    # catches up. Size/loss backstops still apply (they cap size, not entry).
    coil_armed_low_score_entry_enabled: bool = True
    coil_armed_low_score_min_readiness: float = 72.0
    coil_armed_low_score_min_direction_votes: int = 3
    coil_armed_low_score_max_base_move_pct: float = 12.0
    coil_armed_low_score_min_score: float = 40.0
    coil_armed_low_score_min_vol_surge: float = 1.5
    # Near-base loss filter (data-calibrated on 11 days). The base zone is where DUDS cluster:
    # near-base signals are ~50-59% duds unfiltered. FTV quality is the proven separator
    # (Q>=70: 42% win vs Q<50: 6%), and near-base winners carried score ~100 / Q ~70 while
    # duds were score ~76 / Q <50. So the near-base lanes (coil-armed, early-ignition) require
    # EITHER strong FTV quality OR a strong score — blocking the low-Q + low-score dud bucket
    # while keeping the genuine base winners. Applies only near the base (where duds live).
    near_base_lane_min_quality: float = 70.0
    near_base_lane_strong_score: float = 90.0
    # Let a strongly-ripe coil-armed top setup LIFT a chop/worst-day session halt (to
    # elite-only mode) so the early lanes can fire on a chop day instead of the session block
    # vetoing the near-base winner. Session-level — ENABLED so a chop/worst-day halt never
    # blocks a genuinely ripe near-base setup; the HIGH readiness floor keeps ordinary chop
    # coils from re-opening the session.
    coil_armed_session_lift_enabled: bool = True
    coil_armed_session_lift_min_readiness: float = 75.0
    coil_armed_session_lift_max_base_move_pct: float = 12.0
    index_confirmed_local_base_enabled: bool = True
    index_confirmed_local_base_max_off_low_pct: float = 22.0
    index_confirmed_local_base_min_explosion_score_floor: float = 5.0
    index_confirmed_local_base_waives_near_miss: bool = True
    index_confirmed_local_base_waives_timing: bool = True
    index_confirmed_local_base_premium_fade: bool = True
    # Armed first-lift at pad + agreeing breadth — index mom5 turn may lag mom15 (Sep01).
    index_confirmed_local_base_armed_pad_bypass: bool = True
    # Index continuation leg live — waive explosion_near_miss for ATM/ITM (premium band below).
    index_continuation_rally_near_miss_enabled: bool = True
    index_continuation_rally_min_premium_inr: float = 18.0
    index_continuation_rally_max_premium_inr: float = 600.0
    index_continuation_rally_min_explosion_score: float = 5.0
    # Near-miss waiver: ATM+ITM only (CE/PE), never OTM — matches expiry ATM/ITM book.
    index_continuation_rally_allow_otm: bool = False
    index_continuation_rally_elite_chase_waive_enabled: bool = True
    index_continuation_rally_elite_chase_atm_only: bool = True
    index_continuation_chart_structure_waive_enabled: bool = True
    index_continuation_chart_structure_until_hour: int = 12
    index_continuation_chart_structure_until_minute: int = 0
    # CHOP+RALLY / momentum window: one-tick negative live v3 at volume ignition while index mom5 turns.
    index_continuation_momentum_ignition_enabled: bool = True
    index_continuation_momentum_ignition_min_mom5_pct: float = 0.02
    index_continuation_momentum_ignition_requires_rally_window: bool = True
    # Deep session trough — mom5 still negative but recovering vs mom15 (Sep01 morning CALLs).
    index_trough_deep_recovery_enabled: bool = True
    index_trough_deep_recovery_max_mom15_pct: float = -0.20
    # FTV authorization sleeve for index-confirmed pad captures (grade B flat-velocity lag).
    index_confirmed_ftv_auth_enabled: bool = True
    index_confirmed_ftv_min_explosion_score: float = 35.0
    index_confirmed_ftv_min_quality: float = 55.0
    index_confirmed_ftv_min_local_base_move_pct: float = 4.0
    index_confirmed_ftv_max_local_base_move_pct: float = 25.0
    index_confirmed_ftv_max_capital_pct: float = 0.90
    # Index-confirmed pad capture — deep ITM at trough/peak and shallow OTM reversal (Sep01).
    index_confirmed_moneyness_bypass_enabled: bool = True
    index_confirmed_max_itm_steps: int = 12
    index_confirmed_max_otm_steps: int = 2
    # OTM reversal entry — the #1 cause of explosion_near_miss on today's CALL winners was
    # armed_base_requires_atm_itm_otm: they were 2-3 strikes OTM (spot below the strike on the
    # 'bearish' day) and the 1-step shallow allowance rejected them, then spot rallied UP
    # through them (24150 CE +105%). This lifts the OTM depth to otm_reversal_max_steps ONLY
    # when the index is CONFIRMED reversing toward that side (side-regime / drift / breakout) —
    # so it catches the reversal-rally winner, not an OTM lottery ticket. ENABLED — gated on a
    # confirmed index reversal, so it only opens depth for the real reversal-rally moment.
    otm_reversal_entry_enabled: bool = True
    otm_reversal_max_steps: int = 2
    # Size so a normal retest to the local base cannot exceed this % of capital — otherwise a
    # full-capital near-base entry on a cheap option gets shaken out on the ordinary base retest
    # before the move runs (Aug31 24150 CE: −₹21k on the retest at ₹2L before +185%). Protective
    # (only reduces lots); on by default. Matters most as capital scales up.
    size_to_base_retest_enabled: bool = True
    size_to_base_retest_max_pct_of_capital: float = 0.10
    size_to_base_retest_break_buffer_pct: float = 0.15
    # EOD "would-have-traded" replay near-base entry window (fraction off the local base).
    # Winners across the 11-day replay cluster ≤~13% off base; losers that never ignite cluster
    # later (~17%+). Tightening the ceiling to 15% keeps the near-base winners while dropping the
    # late/chase-ier cold entries that fade — the dominant EOD loss bucket.
    eod_near_base_min_off_pct: float = 0.10
    eod_near_base_max_off_pct: float = 0.15
    # EOD replay entry realism — approximate the live confirmation the simple near-base+drift
    # rule lacks, so the report stops taking entries live would reject.
    #  - post-peak guard (ON): reject buying near the top of a run that already happened in the
    #    recent window — drops late second-leg chases (e.g. 24050 CE at 125 after the 133 peak).
    #    Validated across 11 days: net +50.4k -> +61.1k, fewer losers, winners preserved.
    #  - ignition gate (OFF): "premium actively lifting" is too coarse on the sampled tape — it
    #    also rejects genuine winners that enter on a slow/flat base lift (11-day net collapsed
    #    to -32k, winners 20 -> 9). The live early-ignition lane uses velocity accel + volume +
    #    CVD, which the tape lacks, so this proxy can't reproduce it. Kept opt-in, default off.
    eod_replay_post_peak_enabled: bool = True
    eod_replay_post_peak_lookback_s: float = 900.0
    eod_replay_post_peak_min_run_pct: float = 0.25
    eod_replay_post_peak_near_top_frac: float = 0.12
    eod_replay_ignition_enabled: bool = False
    eod_replay_ignition_window_s: float = 45.0
    eod_replay_ignition_min_rise_pct: float = 0.012
    # Per-trade INR loss cap for the replay. The EOD loss is ~99% cold near-base entries that
    # never ignite (peak ~3%); at ₹2L full-lot a single cold entry can lose 40k+. Capping does
    # two things (11-day validated): bounds the blowup AND frees the one-position slot fast so
    # the day's later winners get taken instead of being blocked by a slow bleeder — net
    # +59k->+148k, worst single -44k->-19k, winners 18->23. 0 = off. Mirrors a live per-trade
    # backstop; the same slot-bleed cost applies live, so this is also a live tuning signal.
    eod_replay_per_trade_max_loss_inr: float = 15_000.0
    # EOD replay concurrency: how many positions may run at once, splitting capital into that
    # many slots (each position sized to capital/slots). 1 = one full-capital position at a time
    # (rides one runner to max TP but skips concurrent winners). The 11-day replay shows 2 slots
    # captures ~2x the winners for ~+40% net vs 1; 3+ slots decays as per-slot size shrinks and
    # losers scale up. Mirrors the live risk engine's ftv_allocation_max_positions concurrency,
    # but ties it to capital slots so per-trade size stays honest. Default 1 = today's behaviour.
    eod_report_max_concurrent: int = 1
    eod_report_same_side_cap: int = 2
    # Causal pre-breakout base: repeated past samples arm a contract-local denominator.
    # It is sticky upward across REST/WS observations and may only ratchet to a proven low.
    ict_armed_base_enabled: bool = True
    ict_armed_base_lookback_seconds: float = 900.0
    ict_armed_base_exclude_recent_seconds: float = 3.0
    ict_armed_base_min_samples: int = 6
    ict_armed_base_min_span_seconds: float = 15.0
    ict_armed_base_max_range_pct: float = 5.0
    ict_armed_base_horizon_seconds: float = 1800.0
    ict_armed_base_min_ratchet_pct: float = 2.0
    # Reject mid-rip pause coils as a "new base" after a real trough expansion
    # (Aug19 SENSEX 76900 PE: re-armed ~162 after ~90 trough, pad looked 2.6%
    # "early" while session was already ~42% off the true base).
    ict_armed_base_block_mid_rip_coil_enabled: bool = True
    ict_armed_base_mid_rip_min_above_session_low_pct: float = 25.0
    ict_armed_base_mid_rip_min_off_low_pct: float = 30.0
    ict_armed_base_mid_rip_min_peak_pullback_pct: float = 35.0
    # V-bottom: when day-OHLC / session low is known and live premium is still
    # near that trough, arm it as the launch pad even if sparse LTP never formed
    # a tight poll coil (Aug19 76900 PE V-base ~125 → 220).
    ict_armed_base_session_low_arm_enabled: bool = True
    ict_armed_base_session_low_arm_max_move_pct: float = 12.0
    # Honest armed base (CE+PE alike). Bugs found Dec 19: the session-low fallback armed a
    # single print with invented proof (6 samples / 15 s / 0% range), and the base slid down
    # with every new low, so a falling premium always read "just off the base" (Nov 25
    # SENSEX 83600 PE bought below its 15-min low as "ignition at base", −₹18.4k). Live
    # book Nov 2–Dec 18: entries <5% above the 15-min low won 3/10 (−₹8.1k per lot) and
    # 9/10 broke the low within 10 min. With this on:
    #  - a session low arms only after it has held N seconds with no new low, or once the
    #    premium has already bounced X% off it (V-bottoms still arm after the proof);
    #  - armed proof reports the real samples / span / range near the low;
    #  - a new low more than break_pct under the armed base drops the base; a replacement
    #    must earn its own proof (old samples before the break no longer count).
    ict_armed_base_honest_enabled: bool = True
    ict_armed_base_session_low_hold_seconds: float = 60.0
    ict_armed_base_session_low_proven_bounce_pct: float = 5.0
    # The session low only arms as a base when the tape actually shows support near it
    # (>= N prints within 2% of the low, after any base break / trade close). A low that
    # is older than the tape window, or only known from broker day-low / restored state,
    # has zero supporting prints and must not arm on its own.
    ict_armed_base_session_low_min_samples: int = 1
    ict_armed_base_break_pct: float = 2.0
    # Conservative pre-first-lift launch. Absolute chain volume (or explicit CVD/
    # orderflow proof) replaces the lagging 2x REST surge requirement.
    ict_armed_base_launch_min_move_pct: float = 5.0
    # Overlap first-lift floor (15%) so 12–15% early FTV is not a dead auth zone.
    ict_armed_base_launch_max_move_pct: float = 15.0
    # Top-only at local base — mid EXPLODING armed spikes stay watch-only.
    # Floors stay above Aug18 mid losers but admit prior ELITE/EXPLODING winners.
    ict_armed_base_launch_min_velocity_3s: float = 2.0
    ict_armed_base_launch_min_velocity_9s: float = 1.5
    ict_armed_base_launch_min_absolute_volume: float = 25000.0
    ict_armed_base_launch_min_quality: float = 65.0
    # Detector emits one-decimal scores; keep the 64.5 armed-launch boundary executable.
    ict_armed_base_launch_min_score: float = 64.5
    ict_armed_base_launch_min_tqs: float = 50.0
    ict_armed_base_launch_rank_bonus: float = 16.0
    # Pre-lift pad: volume awakening + first lift can show flat/negative v3 before
    # the vertical leg — chart/defensive gates must not demand spike velocity yet.
    ict_armed_base_launch_cold_velocity_3s: float = -0.5
    # first_lift_local_base at the 2–25% pad may show cold v3 pre-vertical (Aug26 SENSEX PUT 77800).
    ict_first_lift_local_base_cold_velocity_3s: float = -1.5
    # Narrow pre-launch authorization: a stable ATM/ITM base may become executable
    # before +5%, but only with the same live velocity/orderflow quality as a launch.
    ict_elite_base_ready_enabled: bool = True
    ict_elite_base_ready_min_move_pct: float = 2.0
    ict_elite_base_ready_max_move_pct: float = 5.0
    ict_elite_base_ready_min_velocity_3s: float = 1.5
    ict_elite_base_ready_min_velocity_9s: float = 1.5
    ict_elite_base_ready_min_quality: float = 55.0
    ict_elite_base_ready_min_score: float = 45.0
    # Continuous V-rip sleeve off the session/day trough. Sparse polls often skip
    # the narrow 2–5% elite window (125→140); keep auth open through 2–25% so we
    # do not fail to capture genuine V rips while mid-rip coils stay blocked.
    ict_v_rip_ready_enabled: bool = True
    ict_v_rip_min_move_pct: float = 2.0
    ict_v_rip_max_move_pct: float = 25.0
    ict_v_rip_min_velocity_3s: float = 1.2
    ict_v_rip_min_velocity_9s: float = 0.8
    ict_v_rip_cold_velocity_3s: float = -1.5
    ict_v_rip_min_quality: float = 45.0
    ict_v_rip_min_score: float = 12.0
    ict_v_rip_base_near_session_low_pct: float = 2.0
    # Slow grind anywhere in the 2–25% V-rip pad may show volume awakening before
    # v3 clears the default 1.2% bar — align pad floor with ict_v_rip_min_move_pct.
    ict_v_rip_pad_min_move_pct: float = 2.0
    ict_v_rip_volume_awake_min_velocity_3s: float = 0.85
    # BUILDING bullish-rip sleeve: when radar is stuck BUILDING but premium is
    # actively ripping (positive live velocity + volume), take mid-rip toward max.
    # Cold/negative-v3 BUILDING stays blocked. Does not require session-trough arm.
    building_rip_bullish_enabled: bool = True
    building_rip_helper_capture_enabled: bool = True
    building_rip_helper_confirmed_min_bonus: float = 35.0
    building_rip_helper_confirmed_min_explosion_score: float = 85.0
    building_rip_pullback_min_retained_v3: float = 1.0
    building_rip_ftv_helper_cap_local_pct: float = 28.0
    building_rip_ftv_helper_max_local_pct: float = 72.0
    building_rip_helper_premium_fade_fill_enabled: bool = True
    building_rip_helper_premium_fade_max_drawdown_pct: float = -1.5
    building_rip_helper_top_moment_enabled: bool = True
    building_rip_helper_min_elite_score: float = 84.0
    building_rip_helper_min_grade: str = "B"
    building_rip_helper_waives_v_rip_shallow: bool = True
    building_rip_min_velocity_3s: float = 1.5
    building_rip_min_velocity_9s: float = 0.8
    building_rip_min_volume_surge: float = 1.8
    building_rip_min_score: float = 28.0
    building_rip_min_move_pct: float = 2.0
    building_rip_max_move_pct: float = 55.0
    building_rip_fade_peak_gap_pct: float = 12.0
    building_rip_promote_to_exploding: bool = True
    building_rip_rank_bonus: float = 14.0
    # Local-base early lift: radar already sees the local base as BUILDING; a
    # measured little lift off that base + positive live velocity = take.
    building_rip_local_base_lift_enabled: bool = True
    building_rip_local_base_min_move_pct: float = 2.0
    building_rip_local_base_max_move_pct: float = 15.0
    building_rip_local_base_min_velocity_3s: float = 1.2
    # Align with aggressive_min_explosion_score so ready lifts clear selector floor.
    building_rip_local_base_min_score: float = 12.0
    # Precise BUILDING radar LTP monitor: every meaningful WS LTP print on a
    # BUILDING name re-scans explosions and may take — do not wait for the
    # slower full entry-scan cadence.
    building_ltp_monitor_enabled: bool = True
    building_ltp_monitor_min_ms: float = 75.0
    # With an open explosion, tick-fast exits own the hot path — skip heavy entry scans.
    open_position_skip_entry_scan_enabled: bool = True
    open_position_entry_scan_interval_ms: float = 5000.0
    building_ltp_min_change_pct: float = 0.15
    building_ltp_min_change_abs: float = 0.05
    # After scoring every watched BUILDING name on an LTP cycle, take only the
    # single best ready name (not the first that happened to print).
    building_ltp_best_pick_enabled: bool = True
    building_ltp_best_pick_rank_bonus: float = 48.0
    building_ltp_only_best_ready: bool = True
    # Aug19 sudden-lift helper board — monitor what actually helps BUILDING move.
    building_sudden_lift_monitor_enabled: bool = True
    building_sudden_lift_min_helpers: int = 3
    building_sudden_lift_min_pct: float = 0.4
    building_sudden_lift_min_velocity_3s: float = 1.2
    building_sudden_lift_min_peak_velocity_3s: float = 3.0
    building_sudden_lift_min_ftv_quality: float = 55.0
    building_sudden_lift_min_absolute_volume: float = 25_000.0
    building_lift_helper_point: float = 3.5
    building_lift_helping_bonus: float = 18.0
    building_sudden_ltp_lift_bonus: float = 8.0
    # Force an entry cycle when helpers flip on even without a large LTP tick.
    building_helper_flip_triggers_cycle: bool = True
    # FTV sleeve for confirmed BUILDING lifts: when helpers prove something is
    # helping (vol / CVD / chart / breadth), authorize without waiting for ELITE.
    building_rip_ftv_enabled: bool = True
    building_rip_ftv_min_explosion_score: float = 12.0
    building_rip_ftv_min_velocity_3s: float = 1.2
    building_rip_ftv_min_local_base_move_pct: float = 2.0
    building_rip_ftv_max_local_base_move_pct: float = 55.0
    # Max lots when helpers confirm the sudden BUILDING lift (same sleeve as TOP_FTV_A).
    building_rip_ftv_max_capital_pct: float = 0.90
    building_rip_ftv_force_max_lots: bool = True
    # Pre-lift slow-coil pad sleeve — authorize BUILDING/EXPLODING flat base before
    # velocity spikes (Aug24 24200 PE ₹18–23 coil → sudden lift).
    slow_grind_ftv_enabled: bool = True
    slow_grind_ftv_min_explosion_score: float = 12.0
    slow_grind_ftv_min_flat_quality: float = 40.0
    slow_grind_ftv_armed_trough_min_explosion_score: float = 5.0
    slow_grind_ftv_consolidation_base_min_explosion_score: float = 12.0
    slow_grind_ftv_consolidation_base_min_flat_quality: float = 35.0
    slow_grind_ftv_max_capital_pct: float = 0.90
    slow_grind_ftv_force_max_lots: bool = True
    # Fast-bullish pad sleeve — momentum turn + volume awakening as lift starts.
    fast_bullish_ftv_enabled: bool = True
    fast_bullish_ftv_min_explosion_score: float = 12.0
    fast_bullish_ftv_min_velocity_3s: float = 0.5
    fast_bullish_ftv_max_capital_pct: float = 0.90
    fast_bullish_ftv_force_max_lots: bool = True
    building_rip_bypasses_extended_chase: bool = True
    building_rip_bypasses_fake_trap: bool = True
    # Index tick helpers — NIFTY/SENSEX spot tape that drives strike lifts.
    index_tick_helpers_enabled: bool = True
    index_tick_wake_building_cycle: bool = True
    index_tick_align_abs_velocity_3s: float = 0.02
    index_tick_spike_abs_velocity_3s: float = 0.035
    index_tick_mom_shift_pct: float = 0.03
    index_tick_min_helpers_confirm: int = 2
    index_tick_confirm_bonus: float = 10.0
    top_explosion_force_max_allow_index_helpers: bool = True
    # History of index spike MOMENTS: a burst of same-direction spot spikes in a short
    # window is a much stronger "the index is thrusting" confirmation than a single blip,
    # and is exactly what precedes a BUILDING strike suddenly going flat->vertical.
    index_spike_history_enabled: bool = True
    index_spike_history_window_seconds: float = 45.0
    index_spike_history_max: int = 40
    index_spike_burst_min_count: int = 3
    index_spike_burst_rank_bonus: float = 4.0
    # Sustained index DRIFT: some FTVs are driven by a steady grind in the spot (not sharp
    # spikes), e.g. Aug19 SENSEX 76900 PE where the index bled ~-99pts/90s below the sharp
    # 3s spike bar. Track a longer index LTP buffer and confirm when the NET same-direction
    # spot move over a window clears a threshold. Net move cancels chop (mean-reversion), so
    # a modest 0.05% clears only genuine directional grinds. Calibrated on Aug19 replay:
    # a 45s net move of 0.05% fires ~6x/session (median chop 45s move ~0.003%).
    index_drift_enabled: bool = True
    index_drift_history_seconds: float = 120.0
    index_drift_window_seconds: float = 45.0
    index_drift_min_move_pct: float = 0.05
    index_drift_rank_bonus: float = 3.0
    # Sparse-feed fallback: a stable ATM/ITM base may launch on sustained 2-minute
    # premium progress even when 3s/9s velocity samples are unavailable.
    ict_armed_sustained_lift_min_move_pct: float = 8.0
    ict_armed_sustained_lift_max_move_pct: float = 25.0
    ict_armed_sustained_lift_lookback_seconds: float = 120.0
    ict_armed_sustained_lift_min_samples: int = 3
    ict_armed_sustained_lift_min_span_seconds: float = 15.0
    ict_armed_sustained_lift_min_progress_pct: float = 3.0
    ict_armed_sustained_lift_max_fade_pct: float = 2.5
    # Durable 5m-style premium base confirmation from the 30-minute tape. Repeated
    # support samples prevent a single bad tick from becoming a launch pad.
    ict_recent_base_window_seconds: int = 1800
    ict_recent_base_exclude_seconds: int = 45
    ict_recent_base_min_samples: int = 6
    ict_recent_base_support_band_pct: float = 8.0
    ict_recent_base_min_support_samples: int = 3
    ict_recent_base_min_support_span_seconds: float = 30.0
    ict_recent_base_max_age_seconds: float = 900.0
    explosion_first_lift_rank_bonus: float = 24.0
    explosion_first_lift_sweet_max_move_pct: float = 25.0
    # Actionable first lift: a strict subset of radar first-lifts may enter before
    # BUILDING upgrades when the base, volume, sustained premium lift and live index
    # turn all agree. This closes the WATCH/BUILDING dead zone without trading every low.
    first_lift_trade_enabled: bool = True
    # Structured local-base first lift — ELITE/EXPLODING winners in the 15–25% pad
    # (aligned with must-take min score 62; quality keeps mid B-grade out).
    first_lift_trade_min_score: float = 35.0
    first_lift_trade_min_quality: float = 55.0
    first_lift_trade_min_volume_surge: float = 2.0
    first_lift_trade_min_velocity_3s: float = 1.5
    first_lift_trade_min_velocity_9s: float = 1.0
    # Match the detector's causal first-lift band; >40% remains a chase.
    first_lift_trade_max_move_pct: float = 40.0
    # Helper-confirmed lane: "on the radar as BUILDING and suddenly something is helping to
    # go FTV." When enough INDEPENDENT confirmations agree (volume surge/awaken, displacement,
    # premium FVG, flat->vertical structure, chart-align, breadth-align) on a name at its
    # local base with positive live velocity, that IS the confirmed FTV — so it may enter on
    # a LOWER quality/score/velocity bar than a bare first lift, and (BUILDING) may override
    # the worst-day / BREAKOUT_ONLY block. Un-helped first lifts still hit the strict bar.
    first_lift_helper_confirm_enabled: bool = True
    first_lift_helper_confirm_min_helpers: int = 3
    first_lift_helper_strong_surge: float = 3.0
    first_lift_helper_confirm_min_quality: float = 45.0
    first_lift_helper_confirm_min_score: float = 12.0
    first_lift_helper_confirm_min_velocity_3s: float = 1.2
    first_lift_helper_confirm_min_velocity_9s: float = 0.6
    # Shallow v3 dip on confirmed first-lift/V-rip at local base — ICT pad is
    # proven; do not treat a micro pullback as FAILED_LAUNCH (Aug24 PUT 24450).
    first_lift_local_base_micro_pullback_enabled: bool = True
    first_lift_local_base_micro_pullback_min_velocity_3s: float = -1.2
    first_lift_local_base_micro_pullback_min_velocity_9s: float = -0.5
    building_rip_helper_override_worst_day: bool = True
    first_lift_trade_min_momentum_shift_pct: float = 0.03
    # ATM/ITM premium-led first lift: stronger option evidence may lead a lagging
    # bearish/bullish spot chart, symmetrically for CE/PE.
    first_lift_option_led_enabled: bool = True
    first_lift_option_led_min_quality: float = 65.0
    first_lift_option_led_min_velocity_3s: float = 1.5
    first_lift_option_led_min_velocity_9s: float = 1.5
    first_lift_option_led_rank_bonus: float = 12.0
    # A strict first lift has stronger early evidence than the generic COLD timing
    # classifier. Do not wait for lagging breadth/chart state after the measured
    # local pad, quality, sustained velocity, volume and live momentum turn pass.
    # Chase, fake-trap, expiry, risk and execution-price checks still apply.
    first_lift_bypasses_cold_timing_enabled: bool = True
    # Carry the same strict first-lift proof through the final live chart/MTF
    # monitor. Premium fading and all non-chart execution checks remain active.
    first_lift_bypasses_execution_chart_enabled: bool = True
    # ICT-confirmed first lift at local base when v3 snapshot is flat (0) — volumeAwaken
    # + flat→vertical structure already prove the pad; do not downgrade to B grade.
    first_lift_local_base_flat_velocity_enabled: bool = True
    # First-lift pad cold score — first-lift or V-rip at 2–25% lb with peak ≥25% but
    # composite score still warming (Aug25 NIFTY PUT 24250: score 26; PUT 24150: grade B).
    first_lift_pad_explosion_bypass_enabled: bool = True
    first_lift_pad_explosion_min_peak_pct: float = 25.0
    first_lift_pad_explosion_min_score: float = 8.0
    first_lift_pad_local_base_min_pct: float = 2.0
    first_lift_pad_local_base_max_pct: float = 25.0
    # Immature floor matches unstructured early-window min (was 22% — still let noise through).
    explosion_immature_block_enabled: bool = True
    explosion_immature_min_session_move_pct: float = 28.0
    # Live confirmation — sticky ELITE / displacement spikes without live heat+structure
    # (Jul23 NIFTY 23900 PE v3=0.26 watch, SENSEX 76200 PE midday displacement-only).
    explosion_live_confirm_enabled: bool = True
    explosion_live_confirm_min_velocity_3s: float = 1.5
    explosion_live_confirm_ict_min_velocity_3s: float = 1.5
    # Structured near-ATM CE/PE may use softer live/peak velocity (key name kept for compat).
    explosion_live_confirm_structured_ce_min_velocity_3s: float = 1.0
    structured_near_atm_max_otm_steps: int = 3
    explosion_live_confirm_require_structure: bool = True
    explosion_live_confirm_hot_velocity_3s: float = 8.0
    # Premium/afternoon captures are slow volume-backed grinds (low velocity by design,
    # e.g. NIFTY 24250 PE 1pm consolidation breakout). They are already validated by the
    # capture criteria (window+score+volume+consolidation+chart), so a genuine one with a
    # real volume surge is live-confirmed by that — don't re-block it on the velocity
    # floor. A structure-less displacement spike (low volume) still gets blocked.
    explosion_live_confirm_premium_capture_bypass: bool = True
    explosion_live_confirm_premium_min_vol_surge: float = 1.3
    # Peak-hold the explosion score for a short window so bursty velocity doesn't flicker
    # it below entry gates mid-rip (SENSEX 76500 PE Jul23: 27→71→36 in one sustained move).
    explosion_score_sticky_enabled: bool = True
    explosion_score_sticky_seconds: float = 45.0
    # CHOP/RANGE — stricter floor than immature (false EXPLODING is common).
    explosion_chop_min_session_move_pct: float = 28.0
    # Faded vertical rip — peak move huge but live velocity cooled (caution sizing)
    explosion_faded_rip_caution_enabled: bool = True
    explosion_faded_rip_min_peak_pct: float = 35.0
    # Catch cold fills like Aug4 v3=0.8 (was 0.5 — missed the caution band).
    explosion_faded_rip_max_live_velocity_3s: float = 1.0
    explosion_faded_rip_lot_cap: int = 6
    explosion_faded_rip_tighter_stop_mult: float = 0.85
    explosion_faded_rip_no_green_exit_enabled: bool = False
    explosion_faded_rip_no_green_seconds: int = 45
    explosion_faded_rip_min_green_points: float = 0.5
    faded_rip_no_green_hold_min_session_move_pct: float = 60.0
    # Peak-fade profit lock — Jul31 NIFTY 24500 CE: best +12.5pt then fade toward
    # losses while trailArm (~23pt) never armed. Book remaining green / breakeven
    # instead of waiting for hard SL.
    explosion_peak_fade_lock_enabled: bool = False
    explosion_peak_fade_min_best_points: float = 6.0
    explosion_peak_fade_giveback_ratio: float = 0.55
    explosion_peak_fade_min_giveback_points: float = 4.0
    explosion_peak_fade_min_remain_points: float = 0.4
    explosion_peak_fade_breakeven_lock: bool = True
    explosion_peak_fade_breakeven_buffer: float = 0.5
    # Small winners must not become meaningful losses when live premium rolls over.
    explosion_early_green_lock_enabled: bool = False
    explosion_early_green_lock_min_best_points: float = 3.5
    explosion_early_green_lock_buffer_points: float = 0.5
    explosion_early_green_lock_max_velocity_3s: float = 0.0
    # Near-base max-profit FTV: do NOT scratch a tiny +3–5pt early fade to BE
    # (Aug19 SENSEX 76900 PE: best +5 → early_green_breakeven in ~4m). Use the
    # near-base hold floor so these runners can extend like prior max winners.
    explosion_early_green_lock_near_base_max_profit_min_best_points: float = 55.0
    # ICT max-profit / flat→vertical runners: hold through early pullbacks.
    # Aug6 SENSEX 78700 CE: best +15 → soft-locked +6.5 (OVERCONFIDENCE tightened
    # giveback to 50%) then LTP ran to ~460. Require a real expansion peak first.
    explosion_peak_fade_max_profit_min_best: float = 28.0
    explosion_peak_fade_max_profit_giveback_ratio: float = 0.80
    # Still-bullish continuation can defer the soft giveback lock (healthy pullback).
    # Near-breakeven lock after a real peak ALWAYS fires — chart lag must not
    # turn winners into hard-SL losses.
    explosion_peak_fade_defer_when_bullish: bool = True
    explosion_peak_fade_bullish_min_remain_points: float = 3.0
    explosion_peak_fade_bullish_min_velocity_3s: float = 1.5
    # Peak capture — bank near the top once a real peak prints and premium rolls over.
    # Jul31 NIFTY 24500 CE: best ~+10–12pt, trailArm ~23 never armed, time-stop −0.6.
    # After best ≥8pt, a small giveback + dying live tape confirms the observed top.
    explosion_peak_capture_enabled: bool = False
    explosion_peak_capture_min_best_points: float = 8.0
    explosion_peak_capture_giveback_ratio: float = 0.12
    explosion_peak_capture_min_giveback_points: float = 1.0
    # Never wait through an unbounded percentage giveback on a large spike.
    explosion_peak_capture_max_giveback_points: float = 8.0
    explosion_peak_capture_min_remain_points: float = 1.0
    explosion_peak_capture_max_live_velocity_3s: float = 1.0
    explosion_peak_capture_max_premium_mom_pct: float = 0.15
    explosion_peak_capture_max_profit_min_best: float = 28.0
    explosion_peak_capture_max_profit_giveback_ratio: float = 0.35
    # Large confirmed-rollover peaks bank near the top instead of giving back a
    # third of a big rip. Ordinary trades tighten at +25pt (keep ~94%).
    explosion_peak_capture_big_peak_points: float = 25.0
    explosion_peak_capture_big_peak_giveback_ratio: float = 0.06
    # Max-profit FTV / local-base winners: do NOT clip at +25pt — those rips often
    # continue to 100%+ points. Only apply a soft near-top bank after a true
    # expansion peak (≥80pt), and keep more room than the ordinary 6% band.
    explosion_peak_capture_max_profit_big_peak_points: float = 80.0
    explosion_peak_capture_max_profit_big_peak_giveback_ratio: float = 0.28
    # Absolute giveback ceiling for max-profit AFTER the big-peak threshold only.
    # Mid-leg FTV (<80pt) uses ratio-only so an 8pt dip cannot bank before 100%+.
    # 0 = uncapped (ratio-only even after big peak). Default keeps a near-top bank
    # once the rip has fully expanded.
    explosion_peak_capture_max_profit_max_giveback_points: float = 24.0
    # Hold near-base top rips for the max move: an ELITE/EXPLODING entered very near the
    # local base (entry base-rel ≤ 20%) has the whole rip ahead, so don't soft-lock a
    # small early peak — require a bigger peak before peak-capture/peak-fade profit-lock.
    # Breakeven lock + armed-trail-into-loss still protect the downside. (Aug5 78400 PE:
    # entered 11% off base, peak-fade booked +₹149 instead of riding the base rip.)
    explosion_near_base_hold_enabled: bool = True
    explosion_near_base_hold_max_entry_rel_pct: float = 20.0
    # ICT flat→vertical / maxProfitCapture: hold further into the pad so mid-window
    # base entries (e.g. 25–40% off) still ride toward max TP instead of soft-locking.
    explosion_near_base_hold_ict_max_entry_rel_pct: float = 40.0
    # Align with max-profit fade floor — small +10–15pt peaks are still the base leg.
    # Local-base FTV aiming at 100%+ needs a higher soft-lock floor before banking.
    explosion_near_base_hold_min_best_points: float = 40.0
    explosion_near_base_hold_max_profit_min_best_points: float = 55.0
    # V / FTV from local base: expect ~100%+ premium expansion (e.g. 68→140).
    # Soft peak-capture must wait until that expansion prints, then trail for max TP.
    # Absolute point floors alone clip cheap ATM options too early (68→+28 is only ~41%).
    ftv_vbase_hundred_pct_hold_enabled: bool = True
    ftv_vbase_hundred_pct_min_move_pct: float = 100.0
    ftv_vbase_hundred_pct_max_entry_rel_pct: float = 25.0
    ftv_vbase_hundred_pct_min_best_points_floor: float = 40.0
    # After the 100% leg prints, allow a wider giveback so multi-bagger extensions
    # (68→220) are not banked on the first 28% dip off a mid peak.
    ftv_vbase_after_hundred_giveback_ratio: float = 0.25
    ftv_vbase_after_hundred_max_giveback_points: float = 36.0
    ftv_vbase_after_hundred_big_peak_points: float = 100.0

    # Peak prediction — index impulse × gamma + historical analogues + live ratchet.
    # NIFTY and SENSEX only; stamps predictedMaxLtp on entry for stage-ladder exits.
    peak_prediction_enabled: bool = True
    peak_prediction_gamma_weight: float = 0.35
    peak_prediction_analogue_weight: float = 0.40
    peak_prediction_structure_weight: float = 0.25
    peak_prediction_impulse_horizon_seconds: float = 90.0
    peak_prediction_nifty_max_impulse_pts: float = 120.0
    peak_prediction_sensex_max_impulse_pts: float = 180.0
    peak_prediction_min_move_pct: float = 15.0
    peak_prediction_max_move_pct: float = 250.0
    peak_prediction_sensex_max_move_pct: float = 300.0
    peak_prediction_analogue_min_samples: int = 3
    peak_prediction_live_ratchet_enabled: bool = True
    peak_prediction_ratchet_trigger_frac: float = 0.85
    peak_prediction_ratchet_hot_velocity_3s: float = 2.0
    peak_prediction_ratchet_hot_stretch: float = 1.12

    # Moment stage trail ladder — flat→vertical / FVG / mega-rip projections.
    # Project max TP from fib/base-extension/heat, split into stages (~50pt on
    # large moves), ratchet SL after each stage (250→225, 400→350) and hold
    # toward projectedMaxTp while above the stage floor.
    moment_stage_trail_enabled: bool = True
    moment_stage_count: int = 8
    moment_stage_min_size: float = 5.0
    moment_stage_max_size: float = 55.0
    # Max-profit legs stamped with a large projectedMaxTp (e.g. 700+) must not use 75%
    # peak-keep at +15–20pt while stage 1 (stageSize) is still building — Oct 21 live
    # NIFTY PUT 22700 exited at +10pt with projected 703. Cheap Oct12 runners (projected
    # ~258) still use modest peak-keep via unified ladder / ftv_runner_pct_trail.
    stage_runner_defer_pct_keep_min_projected_tp: float = 400.0
    # Unified 75% peak-keep waits until stage 1 completes when projected TP ≥ this (Nov5 ~1409).
    stage_runner_defer_unified_peak_keep_min_projected_tp: float = 1200.0
    # Nov6 NIFTY 24650 CE: pre-stage-1 — defer micro trail + max-hold giveback trail_sl.
    stage_runner_defer_pre_stage_trail_min_projected_tp: float = 500.0
    stage_runner_pre_stage_hot_defer_min_velocity_3s: float = 1.0
    stage_runner_defer_peak_keep_complete_frac: float = 1.0
    # Before stage 1 completes on mega projected legs, require longer after peak before fall-sell.
    stage_runner_pre_stage_fall_min_seconds_after_peak: float = 120.0
    # Below this best-pts, defer 75% keep on mega projected runners (Oct21 +21pt);
    # Sep2 +31pt at 11.7% still arms once best ≥ this.
    stage_runner_defer_pct_keep_min_best_points: float = 28.0
    # Mega projected runners (800+): arm unified 75% peak-keep at this gain % — Oct 21
    # SENSEX 73400 PE peaked +47.7pt (+14.0%) but missed the default 15% ladder arm.
    stage_runner_unified_ladder_arm_gain_pct: float = 14.0
    # After best ≥ min best, a pullback that holes through the 75% FTV line still books
    # remaining green (Oct 21 73400: +47pt → +10pt hole, not −₹9k giveback).
    stage_runner_mega_hole_exit_enabled: bool = True
    stage_runner_mega_hole_exit_min_best_points: float = 28.0
    stage_runner_mega_hole_exit_min_remain_points: float = 6.0
    # Shallow dips under the 75% line must not hole-take (Oct 29 SENSEX 73000 CE: +52pt
    # peak, +35pt exit, tape later 830+). Oct 21 73400 PE hole still qualifies (~78% GB).
    stage_runner_mega_hole_exit_min_giveback_frac: float = 0.45
    # Before stage-one (default 75pt best), require a deeper hole before hole-take
    # (Nov 16 82200 CE: +35pt best → +9pt on first pullback; chart to 650+).
    stage_runner_mega_hole_pre_stage_min_giveback_frac: float = 0.78
    # Once a mega peak matured, do not ride a 75% hole into red — scratch near BE.
    stage_runner_mega_red_giveback_enabled: bool = True
    stage_runner_mega_red_giveback_min_best_points: float = 28.0
    # After a mega peak, book a near-scratch when most of the move is gone (Sep2 +31→+1pt).
    stage_runner_mega_scratch_max_points: float = 2.0
    stage_runner_mega_scratch_min_giveback_frac: float = 0.70
    # TP rung ladder — single exit owner for mega projected stage-ladder legs.
    tp_rung_ladder_exit_enabled: bool = True
    tp_rung_ladder_min_projected_tp: float = 400.0
    tp_rung_ladder_min_best_to_arm_exits: float = 28.0
    tp_rung_ladder_min_rung_points: float = 4.0
    tp_rung_ladder_max_rungs: int = 24
    tp_rung_ladder_confirm_slip_points: float = 0.25
    tp_rung_ladder_floor_slip_points: float = 1.0
    tp_rung_ladder_floor_touch_points: float = 2.0
    tp_rung_ladder_approach_buffer_points: float = 4.0
    tp_rung_ladder_fade_min_giveback_points: float = 2.0
    tp_rung_ladder_min_hold_seconds: float = 45.0
    tp_rung_ladder_hot_defer_velocity_3s: float = 2.5
    tp_rung_ladder_red_min_best_points: float = 20.0
    # Mega stage-ladder legs (projectedMaxTp ≥ min) — patience before between-rung fade.
    tp_rung_ladder_mega_fade_min_giveback_points: float = 12.0
    tp_rung_ladder_mega_hot_defer_velocity_3s: float = 4.0
    tp_rung_ladder_mega_approach_buffer_points: float = 7.0
    tp_rung_ladder_mega_fall_min_seconds_after_peak: float = 75.0
    # Above this best, skip between-rung fade; use 75% ladder / rung floor / mega hole.
    tp_rung_ladder_mega_disable_between_fade_min_best_points: float = 55.0
    tp_rung_ladder_mega_ladder_first_min_best_points: float = 55.0
    # Hold near peak: skip between-rung / 75% fade while P&L hugs best and momentum is not cold.
    exit_near_best_hold_enabled: bool = True
    exit_near_best_hold_min_frac_of_best: float = 0.90
    exit_near_best_hold_max_giveback_points: float = 5.0
    exit_near_best_hold_min_velocity_3s: float = -1.0
    exit_near_best_hold_runner_min_velocity_3s: float = -2.5
    tp_rung_ladder_fade_min_giveback_frac_of_best: float = 0.10
    # FTV runner %-of-peak-gain trailing floor. V/FTV moments run in big % from the local
    # base (e.g. Rs68 -> Rs140 = +106%). The absolute stage ladder is tuned for mega point
    # moves and under-protects modest-but-real % moves (a +40% peak can give back to +4%).
    # This trails a consistent fraction BEHIND the peak GAIN (keep 72% => exit ~28% off the
    # top) and is max'd WITH the stage ladder — so mega runners still ride the stages while
    # every real % move locks in the best TP it reached. Arms only after a real move.
    ftv_runner_pct_trail_enabled: bool = True
    ftv_runner_pct_trail_arm_pct: float = 25.0
    # Also arm %-keep when best gain hits this many points on max-profit legs — ITM
    # premiums (Sep2 SENSEX PUT 76300 +31pt = +11.7%) never reach 25% arm otherwise.
    ftv_runner_pct_trail_arm_min_best_points: float = 20.0
    ftv_runner_pct_trail_keep_ratio: float = 0.75
    ftv_runner_pct_trail_min_best_points: float = 6.0
    # Unified profit ladder — one ratcheting floor. Under 2×, a ≥15% peak
    # keeps 75% of the gain. Once an integer multiple is crossed, that
    # multiple is locked and 75% of the points above it are kept
    # (₹35 → ₹380 crossed 10× at ₹350, exit ₹372.5). The 8% breakeven lock
    # is off so a +12% peak can still run (Oct 16 14:28 NIFTY 23150 CALL).
    # Legacy exit layers still run after it; whichever floor is higher books first.
    unified_profit_ladder_enabled: bool = True
    unified_profit_ladder_min_best_points: float = 4.0
    # Book a green fade only after the trade has had time to work, and only
    # after the high itself is a few minutes old. Oct 16 NIFTY 23150 CALL
    # peaked at 11:31 and was sold at 11:32.
    unified_profit_ladder_min_hold_seconds: float = 180.0
    unified_profit_ladder_min_seconds_after_peak: float = 180.0
    # Off: a peak of 8–15% no longer locks entry+2%. Once N× (2×) is crossed,
    # the same "multiple" layer locks that multiple and keeps 75% of the
    # points above it (₹35 → ₹380 exits at ₹372.5).
    unified_profit_ladder_breakeven_enabled: bool = False
    unified_profit_ladder_breakeven_arm_pct: float = 8.0
    unified_profit_ladder_breakeven_lock_pct: float = 2.0
    unified_profit_ladder_keep_arm_pct: float = 15.0
    unified_profit_ladder_keep_ratio: float = 0.75
    unified_profit_ladder_multiple_arm_ratio: float = 2.0
    unified_profit_ladder_multiple_min_giveback_points: float = 3.0
    unified_profit_ladder_multiple_min_giveback_pct_of_peak: float = 5.0
    unified_profit_ladder_fast_fade_velocity_3s: float = 2.0
    unified_profit_ladder_hot_defer_velocity_3s: float = 2.0
    # A flat or rising print more than this far under the 75% line is a hold.
    # A falling print at or under the line is a sale. Oct 21 SENSEX 73400 PE
    # peaked at 388 (+₹24,788) and the old hole-hold rode it to the −₹21,029 stop.
    unified_profit_ladder_floor_touch_points: float = 2.0
    # A fall through the 75% line does not wait out the full 3 minutes. 45s skips
    # the 12s dip that sold SENSEX 74200 before that put ran to ~855.
    unified_profit_ladder_fall_min_hold_seconds: float = 60.0
    unified_profit_ladder_fall_min_seconds_after_peak: float = 45.0
    # Runner profit guard — a tiered keep-of-peak floor with no after-peak wait
    # and no touch band. The 75% layers above still book first on a slow fade;
    # this catches the bleed through them (Oct 21 SENSEX 73400 PE: +47.7pt →
    # −40pt stop; 73300 PE replays to the stop on the same tape).
    # Floor = best × keep for the highest tier reached. Only a print that stays
    # under the floor for confirm_seconds sells — there is no instant sale.
    runner_profit_guard_enabled: bool = True
    # Cheap premiums: a +6% wiggle on ₹60 is noise, not a run to protect.
    runner_profit_guard_min_best_points: float = 4.0
    # One-print shakeouts right after a high recover (Oct 21 NIFTY 22700 PE).
    runner_profit_guard_confirm_seconds: float = 30.0
    runner_profit_guard_tier1_gain_pct: float = 5.0
    runner_profit_guard_tier1_keep_ratio: float = 0.20
    runner_profit_guard_tier2_gain_pct: float = 12.0
    runner_profit_guard_tier2_keep_ratio: float = 0.35
    runner_profit_guard_tier3_gain_pct: float = 25.0
    runner_profit_guard_tier3_keep_ratio: float = 0.55
    runner_profit_guard_tier4_gain_pct: float = 50.0
    runner_profit_guard_tier4_keep_ratio: float = 0.70
    # Defer guard for V-base / micro-pullback stage runners until TP rung owns exits (+28pt)
    # or the leg matures (Oct 29 NIFTY 22800 CE: +10pt peak scratched on retest v3≈0).
    runner_profit_guard_defer_vbase_runner_enabled: bool = True
    runner_profit_guard_defer_vbase_max_gain_pct: float = 12.0
    runner_profit_guard_defer_vbase_max_progress_frac: float = 0.08
    # Tier-2+ moment captures: runner guard stays OFF until TP rung arms (+28pt best).
    # Tier-1-only fades (Oct 21 73300 PE +6.8%) still use the guard (Nov 20 25600 CE → 180+).
    runner_profit_guard_defer_pre_rung_enabled: bool = True
    runner_profit_guard_defer_pre_rung_min_tier_gain_pct: float = 12.0
    # Hold green pre-stage pullbacks instead of stage_runner_hole_take (Nov 17 82600 CE).
    stage_runner_mega_hole_defer_green_pullback_enabled: bool = True
    stage_runner_mega_hole_defer_min_remain_frac_of_peak: float = 0.20
    stage_runner_mega_hole_defer_max_giveback_frac: float = 0.792
    # Moment capture TP anchor — hold through pullbacks until anchor pts (then rung/ladder own exits).
    moment_capture_tp_anchor_enabled: bool = True
    moment_capture_tp_anchor_entry_multiple: float = 2.0
    moment_capture_tp_anchor_2x_max_entry_premium_inr: float = 150.0
    moment_capture_tp_anchor_projected_frac: float = 0.35
    moment_capture_tp_anchor_stage_frac: float = 0.5
    moment_capture_tp_anchor_max_projected_cap_frac: float = 0.85
    # Narrow anchor marathon hold when entry hugged index session extreme (Nov20 25700 CE).
    moment_capture_tp_anchor_scope_near_index_extreme_enabled: bool = True
    moment_capture_tp_anchor_scope_min_best_pts: float = 28.0
    moment_capture_tp_anchor_scope_min_progress_pct: float = 20.0
    # Detect index hugging session high/low at entry (exit scoping only — no entry block).
    moment_capture_index_extreme_call_max_slide_pts_nifty: float = 22.0
    moment_capture_index_extreme_call_max_slide_pts_banknifty: float = 35.0
    moment_capture_index_extreme_call_max_slide_pts_sensex: float = 45.0
    moment_capture_index_extreme_call_max_slide_pts: float = 70.0
    moment_capture_index_extreme_call_min_rally_pts_nifty: float = 150.0
    moment_capture_index_extreme_call_min_rally_pts_banknifty: float = 200.0
    moment_capture_index_extreme_call_min_rally_pts_sensex: float = 250.0
    moment_capture_index_extreme_call_min_rally_pts: float = 300.0
    moment_capture_index_extreme_put_max_rally_pts_nifty: float = 22.0
    moment_capture_index_extreme_put_max_rally_pts_banknifty: float = 35.0
    moment_capture_index_extreme_put_max_rally_pts_sensex: float = 45.0
    moment_capture_index_extreme_put_max_rally_pts: float = 70.0
    moment_capture_index_extreme_put_min_slide_pts_nifty: float = 150.0
    moment_capture_index_extreme_put_min_slide_pts_banknifty: float = 200.0
    moment_capture_index_extreme_put_min_slide_pts_sensex: float = 250.0
    moment_capture_index_extreme_put_min_slide_pts: float = 300.0
    # Modest peak mode — chop-day ELITE/EXPLODING pops that are not mega FTV (Sep03 NIFTY).
    # Lowers %-keep arm threshold and caps stage projection so 75% peak-keep fires on +12–20pt
    # moves instead of holding for stage-1 (+45pt) mega-rip fantasy.
    modest_peak_mode_enabled: bool = True
    modest_peak_arm_gain_pct: float = 15.0
    modest_peak_arm_min_best_points: float = 12.0
    modest_peak_keep_ratio: float = 0.75
    modest_peak_max_projected_tp_points: float = 60.0
    modest_peak_max_projected_tp_frac_of_entry: float = 0.85
    modest_peak_max_stage_size: float = 30.0
    modest_peak_suppress_pre_stage_wide_floor: bool = True
    modest_peak_tighten_peak_fade_defer: bool = True
    modest_peak_skip_hot_velocity_3s: float = 4.0
    # After a real peak, a fast premium reversal below the 75% peak-keep floor books
    # profit even when %-keep never armed (Sep08 23800 PE +16pt @ ₹150 = 10.6% < 25% arm).
    peak_velocity_reversal_keep_enabled: bool = True
    peak_velocity_reversal_min_best_points: float = 8.0
    peak_velocity_reversal_keep_ratio: float = 0.75
    peak_velocity_reversal_min_velocity_3s: float = 2.0
    peak_velocity_reversal_min_giveback_points: float = 2.0
    peak_velocity_reversal_skip_hot_velocity_3s: float = 2.0
    # Slow afternoon bleeds: book at 75% floor without fast v3 (Sep08 23800 PE +16→+11 drift).
    peak_velocity_reversal_slow_bleed_enabled: bool = True
    peak_velocity_reversal_slow_bleed_min_giveback_points: float = 5.0
    # Elite V/FTV runners with stage ladder: defer velocity-based peak keep until
    # the leg has printed enough gain (Sep09 75100 PE +9pt @ ₹230 = 4% vs Sep08 +16 @ ₹150 = 10%).
    peak_velocity_reversal_defer_elite_runner_enabled: bool = True
    peak_velocity_reversal_defer_elite_runner_min_gain_pct: float = 8.0
    peak_velocity_reversal_defer_elite_runner_min_rank_score: float = 85.0
    peak_velocity_reversal_defer_elite_runner_max_progress_frac: float = 0.05
    # After a peak prints, require premium rollover (cold v3 + flat mom) before
    # peak-velocity keep fires — avoids booking on a velocity blip while heat remains.
    peak_velocity_reversal_require_rollover_confirm: bool = True
    peak_keep_block_adaptive_stop_defer: bool = True
    # Deep ITM max-profit: %-trail never arms — stamp modest peak at entry (CE/PE symmetric).
    modest_peak_deep_itm_auto_stamp_enabled: bool = True
    modest_peak_deep_itm_min_premium_inr: float = 100.0
    moment_stage_min_projected_tp: float = 40.0
    # Allow rare 50→650 LTP mega rips (+600pt); live extension ratchets toward this.
    moment_stage_max_projected_tp: float = 800.0
    moment_stage_max_tp_frac_of_premium: float = 12.0
    moment_stage_mega_max_tp_frac_of_premium: float = 16.0
    moment_stage_base_extension_mult: float = 3.0
    moment_stage_mega_extension_mult: float = 4.0
    # Early vertical: project absolute premium targets (base×mult / entry×mult)
    # so entry ~50 from base ~40 aims for ~210, not a tiny leg-extension TP.
    moment_stage_base_premium_mult: float = 5.5
    moment_stage_entry_premium_mult: float = 4.2
    # Mega / parabolic: 50×14 ≈ 700 premium target (room for 50→650 LTP).
    moment_stage_mega_base_premium_mult: float = 16.0
    moment_stage_mega_entry_premium_mult: float = 14.0
    moment_stage_parabolic_entry_premium_mult: float = 13.0
    moment_stage_parabolic_min_velocity_3s: float = 8.0
    moment_stage_parabolic_min_volume_surge: float = 2.5
    moment_stage_early_vertical_min_tp: float = 160.0
    moment_stage_early_base_frac: float = 0.40
    moment_stage_early_max_already_points: float = 30.0
    moment_stage_ict_target_floor_frac: float = 0.90
    moment_stage_heat_velocity_3s: float = 3.0
    moment_stage_heat_volume_surge: float = 1.8
    moment_stage_giveback_ratio: float = 0.50
    moment_stage_late_giveback_ratio: float = 1.0
    moment_stage_late_progress: float = 0.70
    moment_stage_min_remain_points: float = 1.0
    moment_stage_extend_trigger_frac: float = 0.92
    # Live extension headroom (stages beyond best). Hot mega rips use the larger one.
    moment_stage_extend_stages: float = 2.0
    moment_stage_extend_hot_stages: float = 4.0
    moment_stage_extend_hot_velocity_3s: float = 2.5
    # While live heat is still expanding, do not squeeze late-stage giveback.
    moment_stage_hot_hold_velocity_3s: float = 2.5
    # Max-profit OTM sibling legs (Aug28 24100 PE +33 vs stage 40): arm stage trail
    # when best reaches this fraction of stageSize so same-cycle legs exit together.
    moment_stage_near_complete_frac: float = 0.82
    # Share observed peak PnL across open legs from the same entry cycle (symbol+side).
    cycle_moment_peak_sync_enabled: bool = True
    cycle_moment_peak_sync_min_gain_pct: float = 50.0
    # Before the first stage completes, suppress the micro step trail (best−3.5pt)
    # so a normal dip cannot cut a still-projecting ICT rip (e.g. 392→500).
    explosion_trail_pre_stage_suppress_step: bool = True
    # While live velocity is still hot and below projected max, defer explosion_trail_sl.
    explosion_trail_hot_defer_enabled: bool = True

    # Fake explosion trap — Jul20 NIFTY 24300 CE: RANGE + midday_chop + ELITE vel spike,
    # session~30%, live premium mom≈0, OTM inside OR after small win → never-green −₹18k.
    # Market harvests FOMO; system must not treat post-extension spikes as ELITE full-size.
    fake_explosion_trap_enabled: bool = True
    # 09:15–post_open_setup: aligned open-book CE/PE may waive chop conflict (not afternoon FOMO blocks).
    fake_explosion_trap_open_book_conflict_bypass_enabled: bool = True
    fake_explosion_trap_open_book_max_local_base_pct: float = 22.0
    fake_explosion_trap_min_session_move_pct: float = 28.0
    # Chase / extension threshold for trap flags (defaults to early-window max 55%).
    # Must stay ABOVE base-window entries — 28% wrongly blocked Jul15 ATM ELITE winners.
    fake_explosion_trap_extended_move_pct: float = 55.0
    fake_explosion_trap_max_premium_mom_pct: float = 0.15
    fake_explosion_trap_block_on_conflict: bool = True
    fake_explosion_trap_min_conflict_flags: int = 3
    # Aug18: EXPIRY WORST + midday chop + EXPLODING only soft-capped; restore hard block.
    fake_explosion_trap_block_worst_midday_chop: bool = True
    # Sep08 NIFTY 23650 PE: chop+elite armed-base at 7.7% soft-cut to 6 lots → −₹2.7k.
    fake_explosion_trap_block_chop_elite_armed_base: bool = True
    fake_explosion_trap_chop_elite_lot_cap: int = 6
    fake_explosion_trap_otm_requires_or_breakout: bool = True
    fake_explosion_trap_post_win_lot_cap: int = 8
    fake_explosion_trap_post_win_max_pnl_inr: float = 3_000.0
    fake_explosion_trap_post_win_lookback: int = 1
    # Aug28: post-win 8-lot probe on v3=-0.38 micro-pullback → adaptive SL −₹3.5k.
    # Hard-block re-entry when live v3 is dead; midday chop needs hot re-acceleration.
    fake_explosion_trap_post_win_velocity_block_enabled: bool = True
    fake_explosion_trap_post_win_min_velocity_3s: float = 0.0
    fake_explosion_trap_post_win_midday_min_velocity_3s: float = 1.0
    # Aug28 12:55: armed-base prelaunch must not bypass post-win cold-velocity block.
    fake_explosion_trap_post_win_armed_base_bypass_enabled: bool = False
    # Sep03 NIFTY 23850 PE: post-small-win afternoon re-explosion after +₹1.6k trail
    # must hard-block — soft 8-lot cap was bypassed to 38 lots. Do not re-enter FOMO.
    # Scoped to expiry session afternoons (SENSEX expiry day; NIFTY chain was next week).
    fake_explosion_trap_post_win_afternoon_block_enabled: bool = True
    # After ORDER_REJECTED for post-win afternoon trap, block same index+side explosion retries.
    fake_explosion_trap_post_win_afternoon_latch_enabled: bool = True
    fake_explosion_trap_post_win_afternoon_latch_seconds: int = 300
    fake_explosion_trap_post_win_expiry_only: bool = True
    # Sep21 CHOP+RALLY: extend post-win afternoon hard-block beyond expiry-only sessions.
    fake_explosion_trap_chop_post_win_afternoon_enabled: bool = True
    # Post-win re-entry only when top-rank / full-sleeve OR hot re-acceleration — no 8-lot FOMO probes.
    fake_explosion_trap_post_win_require_top_confidence: bool = True
    fake_explosion_trap_post_win_hc_min_velocity_3s: float = 2.0
    # Sep17 SENSEX 74600 PE: after +₹11.6k trail win, re-entered at 13.7% pad / 25% session
    # rip with v3=2.37 → −₹19.8k adaptive SL. Large trail wins skipped post_small_win, so
    # hard-block extended pad/session chase after ANY session win unless v3 is very hot.
    fake_explosion_trap_post_win_extended_chase_block_enabled: bool = True
    fake_explosion_trap_post_win_max_base_rel_pct: float = 12.0
    fake_explosion_trap_post_win_session_move_pct: float = 22.0
    fake_explosion_trap_post_win_extended_min_velocity_3s: float = 3.0
    fake_explosion_trap_post_win_streak_block_enabled: bool = True
    fake_explosion_trap_post_win_streak_lookback: int = 2
    fake_explosion_trap_post_win_streak_max_base_rel_pct: float = 10.0
    # Post-win: enter only at fresh near-base pad — otherwise skip (Sep17 74600 @ 13.7%).
    fake_explosion_trap_post_win_fresh_near_base_enabled: bool = True
    fresh_near_local_base_max_pct: float = 10.0
    # Armed-base: take at launch (~5–12% pad) or skip — do not chase minutes later.
    armed_base_late_entry_block_enabled: bool = True
    armed_base_fresh_entry_max_seconds: float = 300.0
    armed_base_fresh_max_pad_pct: float = 12.0
    armed_base_late_entry_max_pad_pct: float = 10.0
    fake_explosion_trap_psychology_escalate: bool = True
    # Midday/chop ELITE without ICT structure → hard block (not soft lot-cap).
    fake_explosion_trap_midday_require_structure: bool = True
    # Size until first green — no full-size explosions before a proven green (Jul20 FOMO).
    size_until_first_green_enabled: bool = True
    size_until_first_green_lot_cap: int = 6
    # Modes capped until a green print in that mode (Jul20 never-green oversize: explosion + scalp).
    size_until_first_green_modes_csv: str = "explosion,scalp"
    # Unlock only on a closed winner (pnl>0). Fleeting best≥1pt on a red scalp
    # (Jul29 NIFTY 24100 best+1.5 then −₹72) must NOT unlock 32-lot SENSEX size.
    size_until_first_green_require_closed_win: bool = True
    # Scalp never-green grace — high-conf ITM dips (Jul29 77500 CE 279→273→286)
    # get a short wider floor before simple_stop_loss kills the rip.
    scalp_never_green_grace_enabled: bool = True
    scalp_never_green_grace_seconds: float = 150.0
    scalp_never_green_stop_mult: float = 2.5
    scalp_never_green_min_chart_confidence: float = 55.0
    scalp_never_green_min_premium_inr: float = 80.0
    # Size-tune must not crush premium-based SL below this fraction (oversized lots).
    position_sl_preserve_natural_frac: float = 0.45
    # High-conviction override — take MAX lots + hold longer when a genuine base rip is
    # very high confidence (ELITE, score≥90, chartConf≥85, matched side, 28-55% window).
    # Bypasses the first-green + defensive throttles; fake-trap chop cap still applies.
    high_conviction_sizing_enabled: bool = True
    high_conviction_min_score: float = 90.0
    # Cold ELITE must not force max lots (Aug4 24550 PUT v3=0.8 + HC → −₹22k).
    high_conviction_min_velocity_3s: float = 2.0
    # Rescaled chartConf cutover (was 85 on the old 20–95 clamp). Same raw gate after
    # linear map raw[40,200]→[40,100]: rescale(85)≈56.9.
    high_conviction_min_chart_confidence: float = 56.9
    # Wider trail so high-conviction runners hold the move instead of booking at ~38% of peak.
    high_conviction_trail_keep_ratio: float = 0.30
    high_conviction_defer_profit_lock: bool = True
    # Dec 21 NIFTY 25450 PE: peak-keep trail sold at -0.4 pt after the price fell back
    # through entry. Profit-protection exits (peak keep, ladders, TP rungs, trails,
    # givebacks, breakeven scratches) never sell under entry + this many points —
    # below that only the stop-loss family sells. CE and PE alike.
    profit_lock_hold_below_entry_enabled: bool = True
    profit_lock_hold_below_entry_min_pnl_points: float = 0.0
    # Never-green grace for ICT/HC ATM base rips (Jul23 76300 PE killed ~90s at best=0).
    # 150s gives the vertical a bit more room to print first green before adaptive SL.
    base_rip_never_green_grace_seconds: float = 150.0
    base_rip_never_green_stop_mult: float = 2.0
    # Composer bias: allow ICT flat→vertical explosions (not only ELITE).
    composer_ict_flat_vertical_bias_bypass: bool = True
    # Base-relative chase: ignore huge session % when base_rel is still early-window.
    ict_base_relative_ignore_abs_cap: bool = True
    # Elevated size tier — strong EXPLODING/ELITE base rip below full high-conviction.
    # 1.5x base size when score>=65 + chartConf>=58.8 + matched + 28-55% window.
    # (was chartConf>=90 on the old clamp; rescale(90)≈58.8)
    elevated_size_enabled: bool = True
    elevated_size_min_score: float = 65.0
    elevated_size_min_chart_confidence: float = 58.8
    elevated_size_lot_scale: float = 1.5
    # Confirmed flat→vertical base rips (qualified via base-relative move) are the genuine
    # runners — scale them harder (~2x) to actually double the capture vs a base-size entry.
    elevated_size_base_relative_lot_scale: float = 2.0
    # Top explosion (ELITE/EXPLODING) → always capital max lots on first take.
    # Jul29 77500 CE ELITE score 47.8 missed HC/elevated windows → 6-lot first-green
    # scratch of a +54pt rip; re-entry ELITE 100 finally max-sized and lost.
    top_explosion_force_max_lots_enabled: bool = True
    top_explosion_force_max_tiers_csv: str = "ELITE,EXPLODING"
    top_explosion_force_max_min_chart_confidence: float = 55.0
    top_explosion_force_max_require_aligned: bool = True
    top_explosion_force_max_bypasses_first_green: bool = True
    top_explosion_force_max_bypasses_fake_trap_lot_cap: bool = True
    # Every explosion entry uses full capital max lots — no 6-lot first-green / 3-lot
    # cold-timing / 35% ordinary-cap throttles (Aug25 EXPLODING 100 took 3 lots).
    explosion_always_force_max_lots: bool = True
    # Gated best-trade policy: any explosion/scalp that clears entry gates uses capital
    # max lots — skip timing/probe/retest/post-win soft caps (daily loss stop still applies).
    executed_entry_always_max_lots: bool = True
    # Best-trade exits: losses only via structural/adaptive SL — no chop/live/failed-launch scratch.
    executed_entry_sl_only_loss_exits: bool = True
    # Only block force-max on true CHOP/WORST days — not mere RANGE_BOUND (Jul29 #8).
    top_explosion_force_max_block_day_types_csv: str = "CHOP,WORST"
    # After booking profit on an explosive at symbol+side+strike, next entry on that
    # exact strike is lot-capped (Jul29 77500 CE +₹5.8k @6 → re-entry 29 lots −₹11k).
    # After a same-strike win, allow full capital lots on the next vertical
    # (multiple flat→vertical moments in one day). Set true only if you want
    # the old Jul29 protective soft-cap behavior.
    explosion_post_win_same_strike_lot_cap_enabled: bool = False
    explosion_post_win_same_strike_lot_cap: int = 6
    # One same-strike reentry after a win, only while that premium is rising off a
    # fresh post-close base inside the pad. Clears near-miss and elite chase stamps.
    # A fading print, the opposite side, a second leg, or a lift already past the
    # pad stays blocked. Oct 21 SENSEX 74200 PUT sold near 315 and ran to 1029.
    same_strike_post_win_fresh_base_reentry_enabled: bool = True
    post_win_new_local_base_max_pad_pct: float = 22.0
    post_win_fresh_base_min_local_pad_pct: float = 8.0
    # After an early same-strike win (midday chop base → second lift, Nov 6 24650 CE @13:00).
    post_win_fresh_base_midday_min_age_seconds: float = 1800.0
    post_win_fresh_base_midday_base_span_seconds: float = 90.0
    post_win_fresh_base_midday_min_reacceleration_pct: float = 6.0
    post_win_fresh_base_midday_base_cluster_tolerance_pct: float = 8.0
    post_win_fresh_base_midday_consolidation_min_span_seconds: float = 90.0
    # Midday coil at session base after a same-strike win: qualify on consolidation +
    # mid-session armed coil radar even before the lift prints positive v3 (Nov 16 SENSEX 82200).
    post_win_fresh_base_midday_armed_coil_waive_velocity: bool = True
    post_win_fresh_base_midday_armed_coil_max_pad_pct: float = 22.0
    post_win_fresh_base_waive_v_rip_shallow_enabled: bool = True
    post_win_fresh_base_elite_explosion_score_floor: float = 42.0
    # One adjacent ITM leg after a profitable peak-keep exit on the parent strike (Oct 29:
    # 22700 CE ladder exit → 22650 CE continuation toward 330+). CE: parent = strike + step;
    # PE: parent = strike - step. Clears elite chase/score blocks when tape is still running.
    adjacent_strike_post_peak_keep_continuation_enabled: bool = True
    adjacent_strike_post_peak_keep_lookback_seconds: float = 7200.0
    adjacent_strike_post_peak_keep_min_win_pnl_inr: float = 5000.0
    adjacent_strike_post_peak_keep_min_velocity_3s: float = 0.5
    adjacent_strike_post_peak_keep_elite_score_floor: float = 45.0
    adjacent_strike_post_peak_keep_min_explosion_score: float = 42.0
    adjacent_strike_post_peak_keep_tiers_csv: str = "BUILDING,EXPLODING,ELITE"
    # Session mode feedback — promote/demote modes from today's PF (closes learning loop).
    session_mode_feedback_enabled: bool = True
    session_mode_feedback_min_trades: int = 2
    # Composer advisory → hard gate (standDown / side bias).
    composer_hard_gate_enabled: bool = True
    composer_bias_gate_enabled: bool = True
    # A confirmed TOP explosion (ELITE/EXPLODING) off a local base overrides advisory
    # stand-asides on ANY day — composer stand-down, composer opposing-bias, and the
    # worst-day PAUSED halt (Jul24: composer STAND_ASIDE on a chop day buried 17/18
    # flat→vertical rips incl. NIFTY 24000 CE +61%). "Never miss the best base rips."
    # Bounded: top tier + score≥floor + confirmed local base in the early window (which
    # enforces the 15–40% base-relative window + adverse-momentum cap). Scalps, low
    # tiers/scores, late chases, and hard live-dumps still respect every gate.
    top_explosion_local_base_bypass_enabled: bool = True
    top_explosion_local_base_bypass_tiers_csv: str = "ELITE,EXPLODING"
    top_explosion_local_base_bypass_min_score: float = 62.0
    # Never force ICT max lots on chop/RANGE (good-day override was Jul49-lot hole).
    ict_force_max_lots_block_on_chop: bool = True
    # High-mover / all-in bypasses must not reopen late chases.
    high_mover_bypass_max_move_pct: float = 55.0
    extreme_all_in_bypass_max_move_pct: float = 55.0
    explosion_macd_alignment_required: bool = True
    # Sub-band deep-OTM scan bypass floor. With ATM+ITM-only scan this is inert;
    # keep aligned to min_option_premium so cheap OTM never re-enters radar.
    explosion_deep_otm_min_premium_inr: float = 18.0
    # Enter ATM/ITM by default, but retain premium tape for one liquid listed strike
    # beyond the ATM band so a contract that rotates ATM does not lose its real base.
    # Deep OTM and sub-band premiums remain excluded.
    explosion_scan_atm_itm_only: bool = True
    # One shallow-OTM strike each side — ATM rotation still on radar before ITM pad (audit C5).
    explosion_shallow_otm_history_steps: int = 1
    explosion_shallow_otm_history_min_volume: int = 25000
    explosion_shallow_otm_entry_enabled: bool = False
    explosion_shallow_otm_entry_steps: int = 0
    # Rank: prefer ATM / 1-step OTM rip leg over deep ITM (Sep07 23750 PE vs 23900 PE).
    near_strike_explosion_rank_enabled: bool = True
    near_strike_explosion_rank_bonus: float = 12.0
    deep_itm_explosion_rank_penalty: float = 15.0
    explosion_volume_awaken_min: int = 25000
    explosion_volume_awaken_min_velocity_3s: float = 1.0
    explosion_target_elite: float = 25.0
    explosion_target_standard: float = 12.0
    explosion_micro_target_points: float = 3.0
    explosion_trail_arm_points: float = 4.0
    explosion_trail_keep_ratio: float = 0.65
    explosion_trail_step_points: float = 3.5
    explosion_trail_tight_arm: float = 12.0
    explosion_trail_tight_points: float = 5.0
    explosion_initial_stop_points: float = 6.0
    # Soft ceiling for explosion SL (points). Absolute last-resort cap only —
    # prefer premium-relative ceiling so high-premium ELITE/EXPLODING keeps a
    # calculated stop instead of collapsing to a flat ~8–10pt hold (Jul30).
    explosion_stop_abs_max_points: float = 40.0
    # Explosion SL as a fraction of entry premium (before score/velocity widen).
    explosion_stop_pct_of_premium: float = 0.10
    # Premium-relative soft ceiling: min(abs_max, max(12, premium × this)).
    explosion_stop_max_pct_of_premium: float = 0.18
    # After chart merge / edge / size-tune, never crush SL below this fraction
    # of the natural (premium×structure×score) stop for explosion entries.
    explosion_chart_stop_min_natural_frac: float = 0.85
    explosion_sl_preserve_natural_frac: float = 0.85
    # Every trade: place SL at local support (premium base / index swing / pivot),
    # not a weighted blend toward the nearest tiny structure.
    exit_sl_use_local_support: bool = True
    # Extra room beyond the support level (fraction of entry premium).
    exit_sl_local_support_buffer_pct: float = 0.02
    # Ignore structure closer than this (noise pivots that map to ~4pt "toy" stops).
    exit_sl_local_support_min_premium_frac: float = 0.06
    exit_sl_local_support_min_points: float = 5.0
    # Chart confidence at/above this confirms local-support SL (high-conf runners
    # are expected to move up without retesting; do not tighten toward noise).
    exit_sl_chart_confirm_min_confidence: float = 70.0
    explosion_stop_min_hold_seconds: int = 120
    explosion_no_progress_enabled: bool = False
    explosion_no_progress_seconds: int = 150
    explosion_no_progress_aligned_seconds: int = 420
    explosion_no_progress_skip_when_aligned: bool = True
    # Jul29 77600 CE: explosion_time_profit @ +0.3pt / best +5.5 vs TP 37, then LTP→290.
    # Skip green time-exit on ELITE/EXPLODING while still below target; let trail/SL/TP work.
    explosion_skip_time_profit_enabled: bool = True
    explosion_skip_time_profit_tiers_csv: str = "ELITE,EXPLODING"
    explosion_skip_time_profit_until_target_frac: float = 0.85
    explosion_elite_max_hold_seconds: int = 1800
    # Structured thesis hold — Aug4 NIFTY 24550 PUT: best +8.5 then time-stopped
    # red at ~44min while LTP later ran 90–100. Once ICT/HC trades go green,
    # skip time-stop entirely (trail/SL/TP manage). Never-green losers (Aug3
    # best~0) keep the short elite clock.
    explosion_thesis_hold_enabled: bool = True
    explosion_thesis_hold_min_best_points: float = 2.0  # as soon as meaningfully green
    explosion_thesis_hold_max_seconds: int = 10800  # fallback cap if skip-time disabled
    explosion_thesis_hold_skip_time_exit: bool = True  # no time_stop once thesis is green
    explosion_reentry_cooldown_seconds: int = 180
    explosion_emergency_cooldown_seconds: int = 300
    # A just-captured FTV peak remains exhausted until this exact CE/PE contract
    # builds a fresh post-close base and accelerates again.
    explosion_post_peak_reentry_guard_enabled: bool = True
    explosion_post_peak_reentry_lookback_seconds: int = 1800
    explosion_post_peak_reentry_min_peak_points: float = 20.0
    explosion_post_peak_reentry_near_peak_pct: float = 15.0
    explosion_post_peak_reentry_base_samples: int = 3
    explosion_post_peak_reentry_base_span_seconds: float = 6.0
    explosion_post_peak_reentry_min_reacceleration_pct: float = 8.0
    explosion_post_peak_reentry_min_velocity_3s: float = 1.5
    # After a winning close on the same CE/PE strike, the next entry needs
    # live 3s velocity back at or above explosion_post_peak_reentry_min_velocity_3s.
    win_reentry_requires_velocity_enabled: bool = True
    # Block re-entry on a strike that already ripped to session peak and is still
    # trading near the top on weak velocity (Aug25 24250 PE ₹121 peak → ₹110 chase).
    # Near-peak / 8% first-lift chase (#652) — off for Sep 9–17 production profile.
    explosion_late_reentry_block_enabled: bool = False
    explosion_late_reentry_min_peak_points: float = 15.0
    explosion_late_reentry_near_peak_pct: float = 12.0
    explosion_late_reentry_pullback_ok_pct: float = 22.0
    explosion_late_reentry_min_velocity_3s: float = 1.2
    # Sep28 NIFTY 22850 PE: first-lift + hot v3 must not waive a shallow pullback
    # near session peak after the rip is already extended (2% off peak → −₹33k SL).
    explosion_late_reentry_first_lift_hot_v3_min_pullback_pct: float = 8.0
    # Sep16 SENSEX 74200 PE: initial armed-base rip blocked as "late reentry" while
    # session peak tracked the live vertical — not a post-trade chase.
    explosion_late_reentry_waive_first_strike_entry_enabled: bool = True
    # Do not waive session-peak late reentry on far OTM legs (75100-style chase).
    explosion_late_reentry_waive_max_otm_steps: int = 2
    # Sep09: index rally after PUT win unlocks CALL directionally, but CE near its own
    # session peak was still blocked as late chase — waive when index flip confirms.
    explosion_late_reentry_waive_opposite_side_flip_enabled: bool = True
    # Same flip: cap lots instead of hard-blocking weak v3 when index rally/slide confirms.
    explosion_whipsaw_flip_cap_instead_of_block_on_index_flip: bool = True
    # Index-confirmed opposite flip: size to this capital share (not fixed lot cap).
    explosion_whipsaw_flip_index_flip_capital_pct: float = 0.35
    explosion_breadth_alignment_enabled: bool = True
    # Hard block PUT on BULLISH / CALL on BEARISH — no ELITE or premium-led bypass
    breadth_hard_side_block_enabled: bool = True
    # When option-chain OI breadth lags a live rally/selloff, trust chart+MTF over OI
    chart_mtf_breadth_bypass_enabled: bool = True
    chart_mtf_breadth_bypass_min_explosion_score: float = 42.0
    chart_mtf_breadth_bypass_min_aligned: int = 3
    chart_mtf_breadth_bypass_min_rsi: float = 52.0
    explosion_single_side_per_symbol: bool = True
    explosion_dominant_side_min_score: float = 50.0
    explosion_exhaustion_v15_pct: float = 18.0
    explosion_exhaustion_consolidation_reset_enabled: bool = True
    explosion_exhaustion_reset_minutes: int = 12
    explosion_exhaustion_consolidation_v3_max: float = 1.2
    explosion_exhaustion_consolidation_v9_max: float = 2.0
    explosion_high_premium_threshold_inr: float = 90.0
    explosion_high_premium_lot_cap: int = 15

    # Sides the bot may open (CE / PE, one rule for both): "CALL,PUT" = both, "CALL" pauses PUT
    # entries. Dec 28 2026 owner: live CALLs only, PUTs paused (real trades Nov 02-Dec 24: PUT
    # 17 trades -Rs 46,349; CALL 40 trades +Rs 1,63,618). Exits are never touched. See
    # engines/entry_side_pause.py; /api/deployment/status flags.entrySides.
    entry_sides_csv: str = "CALL"

    # Directional lock — off by default (#676 pad book does not sticky-lock CE↔PE; flip uses index/breadth gates only).
    directional_side_lock_enabled: bool = False
    directional_sticky_per_symbol: bool = True
    directional_lock_use_chart: bool = True
    directional_lock_block_chart_counter: bool = True
    directional_switch_min_confirmations: int = 5
    directional_switch_min_velocity_pct: float = 2.5
    directional_switch_min_explosion_score: float = 55.0
    directional_switch_min_runner_score: float = 60.0
    directional_switch_min_trend_strength: float = 50.0
    # Index trend side-flip — after a sticky morning session, a sustained index move with
    # aligned RSI/MACD unlocks the opposite side (directional lock + breadth hard block).
    # CALL: rally off session low after PUT session (Sep2 SENSEX 76380→76513).
    # PUT:  slide off session high after CALL session (mirror).
    index_rally_side_flip_enabled: bool = True
    index_rally_side_flip_min_pts: float = 130.0
    index_rally_side_flip_min_pts_nifty: float = 45.0
    index_rally_side_flip_min_pts_banknifty: float = 80.0
    index_rally_side_flip_min_rsi: float = 50.0
    index_rally_side_flip_max_rsi: float = 50.0
    index_rally_side_flip_require_macd_bullish: bool = True
    index_rally_side_flip_require_macd_bearish: bool = True
    # NEUTRAL MACD + confirming mom5 may pass side-flip (Sep2 SENSEX +379pt rip, hist 0).
    index_rally_side_flip_neutral_macd_mom5_waiver_enabled: bool = True
    index_rally_side_flip_min_mom5_pct: float = 0.05
    index_rally_side_flip_require_put_session: bool = True
    index_rally_side_flip_require_call_session: bool = True
    index_rally_side_flip_symbols_csv: str = "SENSEX,NIFTY,BANKNIFTY"
    # Index V-turn hard blocks — lower threshold than side-flip unlock; stop PE into CE lift
    # (Nov09 SENSEX PUT 80700 filled 3s after CALL fade-reject at the session-low turn).
    index_lift_turn_block_put_enabled: bool = True
    index_lift_turn_block_call_enabled: bool = True
    index_lift_turn_block_put_min_pts: float = 70.0
    index_lift_turn_block_put_min_pts_nifty: float = 35.0
    index_lift_turn_block_put_min_pts_banknifty: float = 60.0
    index_lift_turn_block_call_min_pts: float = 70.0
    index_lift_turn_block_call_min_pts_nifty: float = 35.0
    index_lift_turn_block_call_min_pts_banknifty: float = 60.0
    index_lift_turn_min_mom5_pct: float = 0.02
    index_lift_turn_symbols_csv: str = "SENSEX,NIFTY,BANKNIFTY"
    # V-recovery waiver for the lift-turn blocks (CE + PE mirror). CALL: high first, low
    # later, spot back ≥ min_frac of the day range off the low → a 5m dip is not a slide.
    # PUT: low first, high later, spot back ≥ min_frac off the high. Dec 15 NIFTY flip.
    index_lift_turn_v_recovery_waiver_enabled: bool = True
    index_lift_turn_v_recovery_min_frac: float = 0.5
    # Restart survival for the index high/low timing those waivers need: saved to
    # {trade_store_dir}/index_session_extremes.json (atomic, every few seconds while a new
    # high/low prints) and restored on the first tick after a restart; plus a background
    # re-check from Upstox 1m index candles right after start and every N minutes, which
    # also covers highs/lows made while the process was down or the WebSocket dropped.
    index_session_extremes_persist_enabled: bool = True
    index_session_extremes_persist_interval_seconds: float = 2.0
    index_session_extremes_candle_sync_enabled: bool = True
    index_session_extremes_candle_sync_minutes: float = 10.0
    # Same "index already turned for this side" condition lifts two more direction filters
    # (each switchable): live 5m chart direction (pretrade + exec chart_live_bearish_no_calls /
    # chart_live_bullish_no_puts) and counter_trend_entry_allowed (counter_trend_blocked /
    # counter_trend_requires_elite). Nov 02–Dec 14 tape: 13 turned moments blocked by these
    # filters, 9 win / 4 lose, +Rs 50k (Dec 7 CE flip, Dec 8 PM PE; Nov 11 PE -Rs 5.9k).
    chart_live_v_recovery_bypass_enabled: bool = True
    counter_trend_v_recovery_bypass_enabled: bool = True
    # SHADOW ONLY (app/engines/index_turn_lift_shadow.py): every pick one of the V-recovery
    # waivers above let through (or would have, with its switch off) is followed on the
    # premium tape — telemetry/{date}.shadow_index_turn_lift.jsonl,
    # /api/ai/index-turn-lift-shadow/{date}. Counter-trend lifts are logged for these tiers.
    index_turn_lift_shadow_enabled: bool = True
    index_turn_lift_shadow_max_open: int = 4
    index_turn_lift_shadow_counter_trend_tiers_csv: str = "ELITE,EXPLODING"
    # SHADOW ONLY (app/engines/plus50_pick_shadow.py): selector picks with the index in the top
    # 15 % of its day range in the trade's direction (CE near day high, PE near day low), option
    # under Rs 100 and causal rank >= 90, 10:00-14:45, followed on the tape with their own exit
    # (+50 % target, -25 % stop, flat 15:15) — order-time checks are not applied. Never orders.
    # Logs every qualifying pick plus the realistic one-per-index book (solo rows). Nov 02-Dec 22
    # replay, 1 lot: all picks +Rs 21.4k (PF 1.9); one-at-a-time +Rs 10.3k (PF 1.6).
    # telemetry/{date}.shadow_plus50.jsonl, /api/ai/plus50-shadow/{date}, flags.plus50Shadow.
    plus50_shadow_enabled: bool = True
    plus50_shadow_min_index_pos: float = 0.85
    plus50_shadow_max_premium: float = 100.0
    plus50_shadow_min_causal_rank: float = 90.0
    plus50_shadow_start_hm: str = "10:00"
    plus50_shadow_end_hm: str = "14:45"
    plus50_shadow_target_pct: float = 50.0
    plus50_shadow_stop_pct: float = 25.0
    plus50_shadow_max_open_per_index: int = 4
    # PAPER ONLY (app/engines/first_pick_shadow.py), owner Dec 30: the first PUT the selector ranks
    # top each day, one trade, stop -25 %, followed with half at +75 % then 2x and with all at +50 %.
    # Puts are paused, so a quiet second selector run ranks them; it can never order. 39 days after
    # charges: +Rs 5.9k / +Rs 9.9k on 31 trades, all of it made Nov 02-20. CALL works the same way.
    first_pick_shadow_enabled: bool = True
    first_pick_shadow_sides_csv: str = "PUT"
    first_pick_shadow_start_hm: str = "10:00"
    first_pick_shadow_end_hm: str = "15:05"
    first_pick_shadow_scan_seconds: float = 10.0
    # 2x SIGNAL (app/engines/twox_signal.py) — detector + paper outcome tracker, NEVER orders.
    # Every strike: premium touches +15 % over its own 15-min low (a launch), labelled by the
    # shape before it (breakout / dip / v / flat_vertical / fast / day_low / other). Grade 2X =
    # breakout through the premium's own day high that the book can buy: the only shape that made
    # money on a look-ahead-free replay of the Nov 02-Dec 24 2026 tape (one-at-a-time +Rs 23.4k,
    # 33 trades, PF 2.04; fills over 5 % late lost). Paper exit: stop 25 %, keep 40 %
    # of the gain from +15 %, owner ratchet from +50 % (150->130, 200->190, then peak-10).
    # telemetry/{date}.twox_signal.jsonl, /api/ai/twox-signal, flags.twoXSignal.
    twox_signal_enabled: bool = True
    twox_signal_launch_pct: float = 15.0
    twox_signal_low_window_minutes: float = 15.0
    twox_signal_min_premium: float = 8.0
    # Launch scan from 09:15 (first launches ~09:30, after 15 min of prices). Launches before
    # twox_signal_early_until_hm go to their own paper "early" books (paper only).
    twox_signal_start_hm: str = "09:15"
    twox_signal_end_hm: str = "15:00"
    twox_signal_early_until_hm: str = "10:00"
    twox_signal_stop_pct: float = 25.0
    twox_signal_max_fill_gap_pct: float = 5.0
    # 0 = no risk cap: each paper trade buys as many lots as the per-trade capital (85 % of the
    # day's capital book) allows, like the live book. > 0 caps the risk per trade at this amount.
    twox_signal_risk_per_trade_inr: float = 0.0
    # Second 2X entry type (paper only, its own one-at-a-time books): the index is already >= this %
    # our way since the 09:15 open (CALL: up, PUT: down). 37-day tick replay after charges, trail
    # exit: +Rs 11.8k, 59 trades, but the Dec 08-24 period lost Rs 6.1k (breakout book: +Rs 22.8k).
    twox_signal_with_day_min_index_pct: float = 0.8
    # Paper books skip a 2X signal when the index moved against it over the last 5 min, or the
    # strike is more than twox_signal_max_otm_pct % out of the money (CALL / PUT mirrored).
    # Found on the losing book trades of the same 37 days (in-sample, paper only).
    twox_signal_skip_rules: bool = True
    twox_signal_max_otm_pct: float = 2.0
    # Paper breakout book also skips options costing >= this % of the index (NIFTY ~Rs 77, SENSEX
    # ~Rs 250 at today's levels): 37 days, 4 % of those breakouts doubled vs 45 % of cheaper ones.
    # CALL / PUT the same; 0 = off.
    twox_signal_breakout_max_premium_pct: float = 0.30
    # Open-window paper setups (own books, paper only): gap fade at 09:15:30 when the index opened
    # >= twox_signal_open_gap_min_pct % from the previous close (ATM option against the gap), and the
    # 09:15-09:20 range break until 10:00 (1 strike OTM). Tape replay Nov 2-Dec 24, one at a time,
    # sell at 2x, after charges: +Rs 48.3k and +Rs 73.2k, all three periods positive (in-sample).
    twox_signal_open_setups: bool = True
    twox_signal_open_gap_min_pct: float = 0.2
    # Best paper book: one trade at a time across NIFTY + SENSEX, premium band per index (owner Dec
    # 28 from the 37-day study: NIFTY Rs 30-80, SENSEX Rs 100-300), sides from entry_sides_csv.
    twox_signal_best_bands_csv: str = "NIFTY:30-80,SENSEX:100-300"
    # No launch on a strike's first price after this many seconds without a fresh price (frozen
    # feed / strike missing from the chain, e.g. Dec 28 10:10-10:24). 0 = off.
    twox_signal_data_gap_s: float = 60.0
    # Predict paper book (owner Dec 28: "measure what comes next"): a 10:00+ on-time launch in its
    # band is bought at once when 2X, else only if this many seconds later it is >= follow % above
    # its launch price. 37 days: 6-12 % at 60 s all profitable in Nov and Dec. 0 % = 2X only.
    twox_signal_predict_follow_pct: float = 8.0
    twox_signal_predict_wait_s: float = 60.0
    twox_signal_predict_end_hm: str = "14:45"
    # Per-side predict rules (paper books predict_ce / predict_pe; 37 days, both months). 0 = off.
    # CE follow-through only when the option led (index < this % up in the 15 min before launch) ...
    twox_signal_predict_ce_lead_max_index15_pct: float = 0.05
    # ... and the index joined during the 60 s check (>= this % up).
    # 0.02 since Dec 30: 39 days +Rs 1,14,102 / 47 trades vs +Rs 93,190 / 41 at 0.03 (in-sample).
    twox_signal_predict_ce_join_min_index_pct: float = 0.02
    # PE follow-through only near the money (< this % OTM) ...
    twox_signal_predict_pe_max_otm_pct: float = 0.5
    # ... at the first price >= follow % up between the wait and this many seconds after the launch
    # (puts climb slower than calls; 39 days -Rs 13.9k -> +Rs 14.9k, in-sample, paper only). 0 = one check only.
    twox_signal_predict_pe_patience_s: float = 600.0
    # ... and while the index fell < this % in the 60 s check (put premium leads; fast slide = end).
    twox_signal_predict_pe_max_join_index_pct: float = 0.03
    # Loss rules at the moment of the buy, 2X included (owner Dec 30; 40 days, paper only):
    # no predict buy from this time, CALL and PUT (too little time left to double). "" = off.
    twox_signal_predict_last_buy_hm: str = "14:30"
    # No PUT after the index rose more than this % in the last hour. 0 = off. PUT only: good CALLs
    # start off a low, so the CALL mirror costs Rs 24k over the same 40 days.
    twox_signal_predict_pe_max_index_rise60_pct: float = 0.1
    # No CALL that is already this % above its lowest price of the last hour (100 = it already doubled).
    # 0 = off. CALL only: PUTs that already doubled kept running (40 days), so the PUT mirror costs.
    twox_signal_predict_ce_max_rise60_pct: float = 100.0
    # Paper: PE predict book buys PUT 2X launches at once (owner Dec 28: paper takes PUTs too).
    twox_signal_predict_pe_buy_2x: bool = True
    # Paper: best-pick book for the side live trading has paused (own slot and daily stop).
    twox_signal_best_paused_book: bool = True
    # Paper exit plan h<N>: sell half at +N %, the rest at 2x with its stop moved to entry. 0 = off.
    twox_signal_split_target_pct: int = 75
    # Paper exit plan p<N> (owner Dec 30): hold everything; stop at entry from +75 %; once doubled, sell
    # all N % under the option's highest price, or at once on a crash (this % within 15 s). 0 = off.
    twox_signal_peak_trail_pct: int = 12
    twox_signal_peak_crash_pct: float = 7.0
    # Paper exit plan s<N> (owner Dec 31: 20 -> 40 -> 60 -> 80, sell when it falls back to the last step):
    # hold everything; from 2x the stop climbs every N % of the buy price, no top. A step counts once the
    # price has been margin % above it. 0 = plan off.
    twox_signal_step_size_pct: int = 50
    twox_signal_step_margin_pct: float = 10.0
    # Paper books turn_ce / turn_pe (owner Dec 31: "the moment is already gone by the time you see it"):
    # buy as soon as the index has turned this % from its last-hour high (PUT) / low (CALL), without
    # waiting for the option to jump. 0 = off.
    twox_signal_turn_index_pct: float = 0.2
    twox_signal_turn_max_otm_pct: float = 0.5
    # Few-trades paper account (owner Dec 31: "maximum 1 to 2 trades a day", "one trade at a time", "check
    # the highest lowest from 9:20"): at most this many buys a day over CALL and PUT together, one at a
    # time; only the predict and index-turn books buy, the others only record. 0 = every book on its own.
    twox_signal_max_trades_day: int = 2
    # Index turns (CE and PE) and PE predict buys need the index in the last part of its own range since
    # this time: 80 = the top 20 % for a CALL, the bottom 20 % for a PUT. 0 = off.
    # CE predict buys are not checked (they made money from every part of the range).
    # 40 days to Dec 30 through this tracker, Rs 10,625 a trade, step exit, after charges and slippage,
    # in-sample: 289 buys / 182 lost (all books) -> 51 / 25 lost; money lost Rs 3,52,923 -> Rs 49,735;
    # net +Rs 1,59,020 (Nov +61k, Dec +98k). 70-85 % all similar. PUT part not proven (Nov -Rs 6k).
    twox_signal_day_range_from_hm: str = "09:20"
    twox_signal_day_range_min_place_pct: float = 80.0
    # Save the 2x tracker's memory this often so a restart resumes it (0 = off).
    twox_signal_checkpoint_seconds: int = 60
    # Near-base CALL paper books (Jan 2 2027). Paper only: the 2x tracker never orders.
    twox_signal_near_base_enabled: bool = True
    twox_signal_sweet_spot_2x_enabled: bool = True
    twox_signal_near_base_budget_inr: float = 8500.0
    twox_signal_near_base_min_otm_pct: float = 0.2
    twox_signal_near_base_max_otm_pct: float = 1.0
    twox_signal_near_base_start_hm: str = "10:00"
    twox_signal_near_base_end_hm: str = "13:00"
    twox_signal_near_base_min_index_open_pct: float = 0.0
    twox_signal_near_base_min_index_5m_pct: float = 0.0
    twox_signal_near_base_max_trades_day: int = 2
    # Predict / index-turn paper books, off by default after failing out of sample.
    twox_signal_predict_books_enabled: bool = False
    twox_signal_turn_books_enabled: bool = False
    # Feed the 2x tracker from WebSocket LTPs already in tick_store; 10 s tape stays the fallback.
    twox_signal_tick_feed_enabled: bool = True
    twox_signal_tick_max_age_s: float = 5.0
    twox_signal_tick_feed_interval_s: float = 1.0
    twox_signal_extra_log_enabled: bool = True
    # SHADOW ONLY (app/engines/chase_shadow.py): after a live chase gate blocks a top pick,
    # re-run the selector quietly with only these chase gates skipped (every other gate
    # still applies), optionally run the live exec chart check, and follow the pick on the
    # tape — telemetry/{date}.shadow_chase.jsonl, /api/ai/chase-shadow/{date}. Nov 02–Dec 14:
    # 48 chase-only blocked top moments +Rs 1.24L (PF 4.55) but downstream gates unknown.
    chase_shadow_enabled: bool = True
    chase_shadow_bypass_reasons_csv: str = (
        "elite_chase_past_local_base_window,elite_call_chase_past_local_base_window,"
        "elite_put_chase_past_local_base_window,elite_fvq_chase_above_ceiling,"
        "elite_perfect_score_chase_blocked"
    )
    chase_shadow_tiers_csv: str = "ELITE,EXPLODING"
    chase_shadow_start_hm: str = "10:00"
    chase_shadow_end_hm: str = "15:00"
    chase_shadow_arm_seconds: float = 60.0
    chase_shadow_scan_interval_seconds: float = 30.0
    chase_shadow_dedupe_minutes: float = 15.0
    chase_shadow_max_open: int = 4
    chase_shadow_exec_check_enabled: bool = True
    chase_shadow_exec_timeout_seconds: float = 8.0
    # Index still stuck at its day extreme AGAINST the trade → no new entry (no option-rip
    # waiver). CALL: spot in the bottom N% of today's high–low range AND below today's open.
    # PUT mirror: top N% of the range AND above the open. The lift-turn block above only fires
    # while the index is still sliding; flat-at-the-low "V-rip" CALLs (Dec 10: six NIFTY CE
    # 10:55–12:25, all −13..−17%) passed it. Replay Nov 02–Dec 11 (28 sessions, selected picks
    # that pass the exec fade checks, one at a time, ₹22k): PF 0.98 → 1.25, −₹1.7k → +₹15.3k,
    # no week worse, no day worse; blocked picks 35 losers / 3 winners. From 10:00 only — the
    # 09:15–09:45 open book is untouched.
    # OFF since Dec 29 (owner: "if they are cutting the winners, what is the point of having a
    # rule"). Live funnel Dec 13–28 (after the replay above): 953 CALL blocks on 9 days; bought
    # anyway (−20 % stop / +50 % target / 60 min) they were break-even, PF 1.08 (PUT 246, PF 1.00),
    # and they included the starts of the biggest moves: Dec 28 NIFTY 25300/25250/25200 CE
    # +177/+151/+127 % at 10:09–10:11, Dec 17 SENSEX 83600 PE +207 %. A call near the day low is
    # what the owner wants once the dip is over; the falling-premium weak-index block and the
    # lift-confirm wait (buy only after +12 % off the low) still keep out a still-falling one.
    index_extreme_entry_block_enabled: bool = False
    index_extreme_entry_block_range_pct: float = 20.0
    index_extreme_entry_block_start_hm: str = "10:00"
    index_extreme_entry_block_end_hm: str = "15:30"
    # Trade with the day: post-open entries only when the index is near its day extreme IN the
    # trade's direction. CALL needs (spot − day low) / (day high − day low) ≥ min_position;
    # PUT mirror needs (day high − spot) / range ≥ min_position. Winners were bought with the
    # day's move (median 0.91); losers bought mid-range bounces (median 0.73; since Nov 25: 0.65).
    # Replay Nov 02–Dec 15 (591 selected picks, NIFTY+SENSEX, ₹18k, current exits): keep ≥0.70 →
    # −₹17.2k → +₹199k; better for CE and PE, NIFTY and SENSEX, Nov and Dec, AM and PM.
    # Real trades since 09:45: blocks 9 losers (−₹67.5k) / 1 winner (+₹19.0k). Runs before the
    # option-rip and V-recovery waivers. 09:45 start — the 09:15–09:45 open book is untouched.
    # LIVE OFF since Dec 17 (owner's call): on Dec 16 it blocked the PE pullback entries
    # 10:40–12:04 that the old rules let through. Runs as a shadow log instead (below).
    # The with-day waivers stay on.
    index_with_day_entry_gate_enabled: bool = False
    # Shadow while the gate is off: same check, never blocks. Would-block picks go to
    # telemetry/{date}.shadow_with_day_gate.jsonl (/api/ai/with-day-gate-shadow/{date}) and
    # real trades carry entryContext.pretrade.withDayShadow.
    index_with_day_entry_shadow_enabled: bool = True
    index_with_day_entry_min_position: float = 0.70
    index_with_day_entry_start_hm: str = "09:45"
    index_with_day_entry_end_hm: str = "15:45"
    # Flat-day stand-aside (owner, Dec 27: "stop trading on choppy days"). CE and PE alike:
    # no new entry while the index is still within ±index_flat_day_band_pct % of today's open
    # AND its 1-minute closes have crossed that open ≥ index_flat_day_min_open_crosses times —
    # a going-nowhere day. Real trades Nov 2–Dec 23: blocks 7 live trades, −₹33.8k, of which
    # ₹1.6k were wins (Nov 26 ×4, Dec 17, Dec 18, Dec 23); no paper trade. 37-day premium tape:
    # the top picks it blocks were break-even for CE (PF 0.99) and losing for PE (PF 0.53); CE
    # big-move days still catchable 4/6, PE 8/8. Runs before every waiver (pretrade + exec).
    # 09:45 start — the 09:15–09:45 open book is untouched. Fails open when the open or the
    # cross count is unknown (e.g. right after a restart, until the candle sync recounts).
    # Dec 31 (owner: "Keep the flat day rule but check it should not block when the day flip
    # starts"): ON, but it steps aside as soon as the index has moved ≥ flip_release_pct % in
    # the trade's direction over the last flip_release_seconds (CALL: up, PUT: down). That day
    # NIFTY sat near its open, turned at 12:32 and ran; the rule refused CALL picks until 12:59.
    # With the release it opens at 12:42 (25150 CE ~₹124, day low ₹112, later ₹246). Unknown move
    # (first 15 min after a restart, feed gap) = no release. 0 turns the release off.
    # 40-day replay, ₹8,500 a trade: CALL −₹6.8k rule alone → −₹2.2k with the release (no rule
    # −₹3.8k); CALL picks it still blocks PF 0.39. PUT about unchanged (−₹44.8k → −₹44.4k).
    # With the real-low limit applied too: CALL −₹17.9k → −₹14.4k (no rule −₹14.6k). Small edge:
    # 12- and 18-minute windows did not improve on the rule alone.
    index_flat_day_entry_block_enabled: bool = True
    index_flat_day_flip_release_pct: float = 0.05
    index_flat_day_flip_release_seconds: float = 900.0  # needs < _LTP_1S_KEEP_SECONDS − 60
    index_flat_day_band_pct: float = 0.15
    index_flat_day_min_open_crosses: int = 3
    index_flat_day_start_hm: str = "09:45"
    index_flat_day_end_hm: str = "15:30"
    # With-the-day waivers (CE + PE mirrored) — the other half of the gate above: when the index
    # agrees with the trade, two older blocks step aside (engines/with_day_waivers.py).
    # Chase: position ≥0.70 AND index moved only 0–0.30 % from today's open in the trade's
    # direction, 10:00–13:30. 31-session replay (chase check the only blocker): Nov +₹66k PF 2.65,
    # Dec +₹61k PF 2.92; once the index moved ≥0.30 % the same blocks were right (Dec −₹50k).
    # Premium fade (exec_premium_fading_* / exec_mtf_premium_*_fading): position ≥0.80, 10:00–15:05.
    # Order-stage fade rejects replayed one-at-a-time: Nov +₹50k, Nov25–Dec16 +₹45k, Dec +₹39k.
    with_day_waiver_symbols_csv: str = "NIFTY,SENSEX"
    with_day_chase_waiver_enabled: bool = True
    with_day_chase_waiver_min_position: float = 0.70
    with_day_chase_waiver_min_index_move_pct: float = 0.0
    with_day_chase_waiver_max_index_move_pct: float = 0.30
    with_day_chase_waiver_start_hm: str = "10:00"
    with_day_chase_waiver_end_hm: str = "13:30"
    # Elite-lane chase checks only since Dec 17 (owner's call, "Option A"). The explosion-lane
    # checks (explosion_post_peak_chase*, explosion_session_trough_late_chase,
    # explosion_extended_chase_local) exist to stop buying a premium that already peaked; waiving
    # them was a coin flip. 31-session replay (waiver as live, one trade at a time per index):
    #   elite checks       5 trades, 3 wins, +₹43.9k
    #   explosion checks   7 trades, 3 wins, +₹3.4k (all Dec 9–10 SENSEX/NIFTY PE)
    # Dec 17 live: NIFTY 25600 CE bought at 190.2 after a +57 % premium run (peak 208) — waived on
    # explosion_post_peak_chase_session. CE + PE alike: the list is side-neutral (elite_call_ and
    # elite_put_ variants both kept). Add the explosion_* prefixes back here to restore the old list.
    with_day_chase_waiver_reasons_csv: str = (
        "elite_explosive_chase_local,"
        "elite_chase_past_local_base_window,elite_call_chase_past_local_base_window,"
        "elite_put_chase_past_local_base_window,elite_fvq_chase_above_ceiling"
    )
    # Explosion-lane chase checks are ALSO waived, but only on trend / good days (owner's call,
    # Dec 17: "worst days elite only; trend and good days allow rank 1 explosive too — most of our
    # good-day trades were explosive"). All 53 real trades Nov 02–Dec 15 were strategy EXPLOSIVE
    # at allocation rank 1; the waiver does not change ranking, so only the #1 pick is ever bought.
    # Real trades by entryDayPolicy.dayType: ELITE 28 (17 wins, +₹95.0k), GOOD 10 (7 wins,
    # +₹31.2k), CHOP 6 (4 wins, +₹5.1k), WORST 9 (4 wins, −₹11.2k).
    # Day type = classify_day_type with live state (the journal's label; state only adds the
    # predicted-worst-expiry check, so it can only be stricter). The momentum-rally window is
    # 10:00–15:30, so in trading hours a session reads GOOD / ELITE unless it is WORST or CHOP.
    # WORST, CHOP and NORMAL keep the elite-only list; unknown day type → no explosion waiver.
    # Dec 17 NIFTY 25600 CE (dayType WORST) stays blocked. The 7 Dec 9–10 PE picks (+₹3.4k) can't
    # be split by day type — production did not save it for those sessions. Empty = elite only.
    with_day_chase_waiver_explosion_reasons_csv: str = (
        "explosion_post_peak_chase,explosion_session_trough_late_chase,"
        "explosion_extended_chase_local"
    )
    with_day_chase_waiver_explosion_day_types_csv: str = "GOOD,ELITE"
    # Chase waiver momentum check (Dec 17, owner's call — tightens the waiver, never loosens it):
    # the index must also NOT be moving against the trade over the last 5 minutes (CALL: index
    # now ≥ index 5 min ago; PUT mirror: index now ≤ 5 min ago). 31-session replay, chase the
    # only blocker, one trade at a time per index:
    #   waiver as before (position ≥0.70)   19 trades, 7 wins, +₹38.6k, Dec −₹1.4k (10 trades)
    #   + momentum ≥0 over 5 min            12 trades, 6 wins, +₹47.3k, Dec +₹3.4k (7 trades)
    # It drops 6 losers (−₹10.7k) and 2 winners (+₹6.3k) — a thin signal: most dropped picks had
    # the index only 0.00–0.05 % against. Dropping the 0.70 instead (+₹91k) was rejected: its
    # gain is all November and December is flat. Read from a 1-second index tick buffer; unknown
    # (< 5 min of ticks after a restart, stale feed) → no waiver.
    with_day_chase_waiver_momentum_enabled: bool = True
    with_day_chase_waiver_momentum_seconds: float = 300.0
    with_day_chase_waiver_min_index_momentum_pct: float = 0.0
    with_day_fade_waiver_enabled: bool = True
    with_day_fade_waiver_min_position: float = 0.80
    with_day_fade_waiver_start_hm: str = "10:00"
    with_day_fade_waiver_end_hm: str = "15:05"
    # Sides the premium-fade waiver applies to. CALL only since Dec 17 (owner's call) — a
    # deliberate CE/PE asymmetry. Same 31-session replay split by side (order-stage fade rejects
    # at position ≥0.80, one trade at a time per index):
    #   CALL  Nov02–24 +₹84.8k | Nov25–30 +₹7.6k | Dec +₹33.6k  (21 trades)
    #   PUT   Nov02–24 −₹10.3k | Nov25–30 −₹3.1k | Dec −₹6.9k   (27 trades, 6 winners)
    # No momentum filter rescued PUT (5m/15m index move, fresh low, premium mom5, time of day).
    # Live Dec 14–16 rejects run through this waiver: every waived pick was a PUT (−₹0.7k net).
    # Market reason: a PUT bought near the day's low with its premium already fading is paying
    # for a move that has largely happened; the premium bleeds (IV comes off the low, theta on
    # expiry week) faster than the index extends, so the fade check is right on PUTs.
    # The PUT path stays mirrored in code: "CALL,PUT" re-enables it. Empty = off for both.
    with_day_fade_waiver_sides_csv: str = "CALL"
    # Wide trailing exit for post-open EXPLOSIVE trades (CE + PE alike). Profit-taking exits
    # (profit ladder, TP rungs, runner guards, trail-SL, peak-keep, profit locks, edge exits)
    # are held back while the trade is in profit until its peak reaches entry × (1 + arm_pct);
    # then it exits once the LTP gives back giveback_pct from the peak. Stops / never-green /
    # failed-launch / session close / reconcile and any exit at or below entry are untouched.
    # Study Nov 02–Dec 15 (with-the-day kept picks, ₹18k): live-style exits keep ~7% of moves
    # that later run +50% (avg peak +123%); arm +30% / −25% keeps ~48%; −₹17k → +₹310k; real
    # trades (same entries) +₹23.5k → +₹66k. The 15:15 session close still flattens.
    # OFF (Dec 21, owner): back to the old exit book. Live since Dec 16 it held back the
    # profit exits on all 3 trades and each gave back nearly the whole peak — Dec 17 NIFTY
    # 25600 CE +20.55 -> -4.50, Dec 18 25800 CE +8.60 -> +1.15, Dec 21 25450 PE +10.0 ->
    # -0.40 (622 peak-keep exits held back; the 75% line was 43.45, sold 35.55). Only 2 of
    # 34 live trades ever reached +30%. Code, tests and the wide_trail shadow lane stay.
    wide_trail_exit_enabled: bool = False
    wide_trail_exit_arm_pct: float = 30.0
    wide_trail_exit_giveback_pct: float = 25.0
    wide_trail_exit_start_hm: str = "09:45"
    # Waive index lift-turn PE block when the PUT contract itself is ELITE/EXPLODING + hot v3.
    index_lift_turn_option_rip_waiver_enabled: bool = True
    index_lift_turn_option_rip_min_velocity_3s: float = 1.2
    index_lift_turn_option_rip_tiers_csv: str = "ELITE,EXPLODING"
    # Exec chart: 1m premium mom5 can lag a 5m V-turn; waive shallow fade when index turn
    # confirms side (PUT + slide off high, CALL + rally off low) for ELITE/EXPLODING.
    index_turn_exec_fade_waiver_enabled: bool = True
    index_turn_exec_fade_waiver_tiers_csv: str = "ELITE,EXPLODING"
    index_turn_exec_fade_waiver_shallow_mom3_pct: float = -0.35

    # Loss-triggered opposite flip — same-side losses + index rally/slide + RSI/MACD → elite opposite
    loss_triggered_side_flip_enabled: bool = True
    loss_triggered_side_flip_min_same_side_losses: int = 1
    loss_triggered_side_flip_elite_only: bool = True
    loss_triggered_side_flip_elite_tiers_csv: str = "ELITE,EXPLODING"
    loss_triggered_side_flip_min_elite_score: float = 90.0
    loss_triggered_side_flip_rank_bonus: float = 25.0
    loss_triggered_side_flip_one_shot: bool = True
    # Best-side selection — follow dominant CE/PE leg all session (incl. power-hour flip).
    best_side_selection_enabled: bool = True
    best_side_min_velocity_3s: float = 2.0
    best_side_min_velocity_ratio: float = 1.4
    best_side_min_explosion_score: float = 45.0
    best_side_power_hour_min_velocity_3s: float = 1.8
    best_side_power_hour_min_velocity_ratio: float = 1.3
    best_side_directional_lock_bypass_enabled: bool = True
    best_side_power_hour_bypass_enabled: bool = True
    best_side_rank_bonus: float = 25.0
    best_side_counter_rank_penalty: float = 18.0
    best_side_global_rank_bonus: float = 15.0
    best_side_fading_waive_bonus: float = 20.0
    # Session side-regime & flip detector — one confirmed CALL/PUT regime per symbol that
    # only flips after sustained confirmation (min_confirms consecutive confident votes over
    # min_seconds). A confident vote needs >= min_vote_confidence of {index chart+mom5,
    # dominant option leg, tape-confirmed index drift} agreeing. Ranking prefers the confirmed
    # side and helps (not fights) the in-progress flip target. Selection-only; never gates the
    # live trigger/exit. Observe-only if side_regime_influences_ranking=false.
    side_regime_enabled: bool = True
    side_regime_influences_ranking: bool = True
    side_regime_min_chart_mom5_pct: float = 0.05
    side_regime_min_vote_confidence: int = 2
    side_regime_flip_min_confirms: int = 3
    side_regime_flip_min_seconds: float = 20.0
    side_regime_rank_bonus: float = 15.0
    side_regime_counter_penalty: float = 15.0
    side_regime_flip_target_bonus: float = 6.0
    # EOD replay — apply live session gates (power hour, directional lock, best-side).
    eod_replay_live_session_gates_enabled: bool = True
    # Mirror live structural entry gates in replay (Sep08 fixes respect Settings knobs).
    eod_replay_structural_gates_enabled: bool = True
    # Optional full validate_candidate stack — heavier; default off.
    eod_replay_pretrade_enabled: bool = False
    # Full-tape replay tuning (NOT wired to live auto-trader). Profile A/B showed
    # entry caps + legacyBypass blocks drop winners without improving net P&L — keep
    # exit-side fixes in explosion_profit and use these only for explicit research.
    eod_replay_persist_weekly_elite_budget: bool = False
    eod_replay_require_elite_or_exploding_tier: bool = False
    eod_replay_pad_max_off_base_pct: float = 999.0
    eod_replay_min_elite_score_for_pad: float = 0.0
    eod_replay_block_legacy_bypass_below_min_score: bool = False
    eod_replay_daily_max_trades: int = 0
    eod_replay_pad_stage_trail_min_best_points: float = 8.0
    eod_replay_pad_stage_trail_min_peak_pct: float = 15.0

    # Symbol / instrument cooldown — stop same-strike churn after losses
    symbol_loss_cooldown_seconds: int = 180
    symbol_emergency_cooldown_seconds: int = 300
    symbol_streak_cooldown_seconds: int = 600
    reentry_score_penalty_per_loss: int = 5
    # Owner rule (Dec 22): the three symbol gates above (cooldown, breadth alignment after a
    # loss, score penalty) only apply once today's realized loss crosses the daily loss stop
    # (daily_loss_stop_capital_pct, 25 %). A smaller loss never blocks the next trade.
    # false = old behaviour (any loss arms them).
    symbol_loss_gates_require_daily_loss_stop: bool = True
    # Same owner rule for the session brakes #1125 left on any loss: same-side re-entry
    # cooldown / elevated bar and the longer after-loss entry gap (Dec 23: a −₹2,436 loss,
    # 12 % of the book, blocked every CALL pick 12:48–13:47). false = any loss arms them.
    session_loss_brakes_require_daily_loss_stop: bool = True
    instrument_loss_cooldown_seconds: int = 300
    instrument_micro_win_cooldown_seconds: int = 180
    instrument_win_cooldown_seconds: int = 90
    instrument_max_entries_per_day: int = 3
    # Exact-leg defer after execution-time premium fade; another leg may win next scan.
    preorder_rejection_suppression_seconds: int = 30
    # Block opposite side on same index after a premium-fade preorder reject (CE↔PE).
    preorder_reject_opposite_side_suppression_enabled: bool = True
    preorder_reject_opposite_side_suppression_seconds: int = 180
    # Each new reject restarts the 180 s, so the block chains (Dec 17: NIFTY CE locked 10:03–10:45
    # by 45 PE fade rejects). Chain release (Dec 17, owner's call): once the chain is ≥180 s old,
    # let the blocked side through when its index is with the day (position in direction ≥0.70).
    # Replay Nov 10–Dec 17, one trade at a time per index, ₹18k, production exit, index position
    # read 3 ways: CALL released 28–32 trades +₹60.5k..+₹66.8k (Dec +₹17.7k..+₹22.1k; +₹30k..+₹36k
    # without the top 2); PUT released −₹32k..−₹34k → CALL only (documented asymmetry; the PUT
    # path is mirrored — set "CALL,PUT" to enable). The first 180 s of every block is unchanged.
    preorder_reject_opposite_side_chain_release_enabled: bool = True
    preorder_reject_opposite_side_chain_release_sides_csv: str = "CALL"
    preorder_reject_opposite_side_chain_release_after_seconds: float = 180.0
    preorder_reject_opposite_side_chain_release_min_position: float = 0.70
    # Jul27 scalp churn: tiny win @6 lots → full size @24/25 → stop → repeat same CE.
    # Longer same-strike cooldowns + hard daily cap for scalp only.
    scalp_instrument_win_cooldown_seconds: int = 600
    scalp_instrument_loss_cooldown_seconds: int = 900
    scalp_max_entries_per_strike_per_day: int = 2
    block_duplicate_open_leg: bool = True
    counter_breadth_min_score: int = 70

    # Controlled trading — pre-trade backtest + fewer entries
    controlled_trading_enabled: bool = True
    controlled_max_trades_per_day: int = 10
    controlled_rally_trade_cap_bonus: int = 4
    min_seconds_between_entries: int = 240
    pretrade_min_rank_score: float = 52.0
    pretrade_min_symbol_trades_for_stats: int = 3
    pretrade_block_symbol_pf_below: float = 0.5
    pretrade_block_symbol_net_inr_below: float = -15_000.0
    pretrade_similar_side_lookback: int = 5
    pretrade_similar_side_min_trades: int = 3
    pretrade_block_similar_pf_below: float = 0.4
    index_selection_pf_bonus: float = 12.0

    # Last-N trades gate — check last 5 before any new entry
    last_n_trades_gate_enabled: bool = True
    last_n_trades_lookback: int = 5
    last_n_trades_min_count: int = 3
    last_n_pause_after_losses: int = 4
    last_n_elevate_after_losses: int = 3
    last_n_elevated_min_rank_score: float = 72.0
    last_n_block_pf_below: float = 0.35
    last_n_block_net_inr_below: float = -25_000.0
    last_n_momentum_rally_bypass_enabled: bool = True

    # Best trades only — fewer, higher-quality entries
    best_trades_only_enabled: bool = True
    best_trades_min_rank_score: float = 52.0
    best_trades_explosion_only_after_losses: int = 3

    # Whipsaw / churn — CE↔PE flip-flops in bearish sideways chop
    whipsaw_guards_enabled: bool = True
    post_exit_min_seconds: int = 120
    post_loss_exit_min_seconds: int = 300
    chop_session_entry_interval_seconds: int = 300
    opposite_side_cooldown_seconds: int = 420
    opposite_side_cooldown_after_loss_seconds: int = 0
    ce_pe_whipsaw_velocity_threshold: float = 1.2
    ce_pe_whipsaw_pause_seconds: int = 900
    flip_flop_lookback_trades: int = 6
    flip_flop_max_opposites: int = 2
    whipsaw_momentum_rally_bypass_enabled: bool = True
    whipsaw_dual_retrigger_cooldown_seconds: int = 300
    whipsaw_single_side_surge_bypass_enabled: bool = True
    whipsaw_dominant_velocity_min: float = 2.5
    whipsaw_dominant_velocity_ratio: float = 1.6
    bearish_sideways_halt_enabled: bool = True
    bearish_sideways_block_scalps: bool = True
    bearish_sideways_explosion_min_score: float = 78.0
    # Local-base CE may clear sideways at 75 (aligns with moneyness OTM bypass floor).
    bearish_sideways_local_base_min_score: float = 75.0

    # High-confidence hold — don't micro-exit then immediately re-enter same setup
    high_confidence_hold_enabled: bool = True
    high_confidence_min_score: float = 72.0
    high_confidence_max_hold_multiplier: float = 1.8
    high_confidence_micro_min_best_points: float = 6.0
    high_confidence_min_hold_before_micro_seconds: int = 180
    high_confidence_micro_giveback_points: float = 4.5
    high_confidence_trail_keep_ratio: float = 0.55
    high_confidence_reentry_cooldown_seconds: int = 600
    high_confidence_reentry_score_uplift: float = 5.0
    # Chart-confidence hold — ride to TP when MTF/chart conf is high
    chart_confidence_hold_enabled: bool = True
    # Was 62 on old clamp; rescale(62)≈48.2 on the 40–100 display scale.
    chart_confidence_hold_min_confidence: float = 48.2
    chart_confidence_hold_min_target_pct: float = 0.85
    chart_confidence_half_tp_lock_pct: float = 0.50
    chart_confidence_half_tp_giveback_ratio: float = 0.40
    chart_confidence_hold_defer_stop_seconds: int = 180
    chart_confidence_hold_max_seconds: int = 600
    chart_confidence_hold_stop_mult: float = 1.35
    # Elevated hold path (was hardcoded chartConf>=85); rescale(85)≈56.9.
    chart_confidence_elevated_threshold: float = 56.9
    # Defer to chart TP / block early profit-lock (was hardcoded >=95); rescale(95)≈60.6.
    chart_confidence_defer_tp_min: float = 60.6
    # Runner hold without breadth align (was all_day_min+16=78); rescale(78)≈54.2.
    chart_confidence_runner_hold_min: float = 54.2

    # Executable strikes are always ATM/ITM. A legacy OTM mode value is normalized
    # to ATM; shallow OTM may still be monitored for history but never ordered.
    moneyness_selection_enabled: bool = True
    trade_moneyness_mode: str = "AUTO"  # AUTO | ITM | ATM
    moneyness_atm_tolerance_points: float = 50.0
    # Real listed strike intervals — NIFTY is 50, SENSEX/BANKNIFTY are 100. The old
    # hardcoded 100 for NIFTY halved its OTM-depth counting (deep-OTM guards too loose).
    nifty_strike_step: float = 50.0
    sensex_strike_step: float = 100.0
    banknifty_strike_step: float = 100.0
    moneyness_max_otm_steps: int = 2
    # Owner's policy Dec 18: the expiry index on its own expiry day trades ATM / ITM only; on
    # every other day (and the other index on that day) entries may be up to N strikes OTM.
    # Dec 18 (NIFTY not expiry): the 10:00 NIFTY 25750 CE pick (2 strikes OTM, ELITE) was
    # refused 17 times 10:02–10:06 as moneyness_atm_itm_only and the rip was missed.
    # Symbols whose in-the-money strikes (2+ steps in) are never bought, CE and PE alike.
    # Nov 2 - Dec 18 (10:00-15:05): NIFTY ITM 2/8 won, -Rs 70.3k; NIFTY ATM 12/16, +Rs 1.07L.
    # SENSEX ITM went 3/4, so it is not listed. Empty string turns the block off.
    itm_entry_blocked_symbols: str = "NIFTY"
    otm_entry_non_expiry_enabled: bool = True
    otm_entry_non_expiry_max_steps: int = 2
    expiry_explosion_max_otm_steps: int = 4
    moneyness_max_itm_steps: int = 2
    # Expiry-day ITM CE+PE monitor — cover most liquid ITM strikes on both sides
    # (ATM±2 was too narrow; Jul28 24050 PE rip sat outside the watched ATM cluster).
    expiry_itm_monitor_enabled: bool = True
    expiry_max_itm_steps: int = 6
    expiry_itm_candidate_limit: int = 12
    expiry_itm_scan_range: int = 800
    expiry_sensex_itm_scan_range: int = 1200
    expiry_itm_both_sides: bool = True
    moneyness_explosion_prefer: str = "ATM"
    # Legacy compatibility fields; execution enforces ATM/ITM independently.
    moneyness_explosion_block_otm: bool = True
    moneyness_explosion_atm_itm_only: bool = True
    moneyness_scalp_chop_prefer: str = "ITM"
    moneyness_high_conf_prefer: str = "ITM"
    moneyness_rank_bonus: float = 12.0
    moneyness_mismatch_penalty: float = 15.0
    # Base-window (28–55%) structured rips must not get fake-trap soft lot-cap of 6.
    # Jul23 ATM/ITM keep; Jul31 NIFTY 24500 CE (2-step OTM + local base) was wrongly
    # cut to 6 lots — allow near-OTM ≤ moneyness_local_base_max_otm_steps too.
    fake_explosion_trap_skip_soft_cut_base_window: bool = True
    fake_explosion_trap_skip_soft_cut_near_otm: bool = True
    # Aug6: chop+elite_hot cut_size(6) was restored to 27 by baseWindowFullLots /
    # top_explosion soft-cap bypass. On chop/worst conflict stacks, honor the soft cap.
    fake_explosion_trap_honor_soft_cap_on_chop: bool = True
    # Sep03: post-small-win / FOMO soft cap must survive index FTV + post-tune max-lot restore.
    fake_explosion_trap_honor_post_win_cap: bool = True
    fake_explosion_trap_honor_fomo_cap: bool = True
    # Armed-base ICT thesis TTL — exit when launch window expires without trail-arm green.
    explosion_armed_base_expiry_exit_enabled: bool = True
    explosion_armed_base_expiry_grace_seconds: float = 30.0
    explosion_armed_base_expiry_max_best_points: float = 8.0
    # Barely-green losers: tick of green then bleed (between never-green and failed-launch).
    explosion_barely_green_stop_enabled: bool = False
    explosion_barely_green_max_best_points: float = 3.0
    explosion_barely_green_min_loss_points: float = 1.5
    explosion_barely_green_min_hold_seconds: int = 300
    # Index-confirmed FTV + structured local-base rip keeps capital max lots on chop/worst
    # days (Sep1 NIFTY 23950 CE: eliteFullLot authorized but chop+elite soft cap → 6).
    index_confirmed_ftv_bypasses_fake_trap_lot_cap: bool = True
    # High-conviction max lots win over fake-trap soft cap (hard block still applies).
    high_conviction_bypasses_fake_trap_lot_cap: bool = True
    # Structured base-window explosions take capital max lots (no first-green 6-lot throttle).
    base_window_full_lots_enabled: bool = True
    # DEFENSIVE/worst base rips: full capital lots (was 0.55 → under-sized Jul31 6-lot entry).
    ict_defensive_base_rip_full_lots: bool = True

    # Expiry-day playbook — fewer trades, morning focus, worst-day prediction
    expiry_day_guards_enabled: bool = True
    expiry_max_trades_per_day: int = 6
    expiry_worst_day_max_trades: int = 3
    expiry_morning_only: bool = True
    expiry_morning_end_hour: int = 13
    expiry_morning_end_minute: int = 30
    # Sep03 afternoon: small confirmation lift for ELITE/EXPLODING on any expiry session
    # (NIFTY 23850 PE was 80.5 / v3 2.6 on SENSEX expiry — fake rip vs morning ELITE 100).
    expiry_afternoon_explosion_confirm_enabled: bool = True
    expiry_afternoon_elite_min_explosion_score: float = 85.0
    expiry_afternoon_elite_min_velocity_3s: float = 2.5
    expiry_afternoon_exploding_min_explosion_score: float = 90.0
    expiry_afternoon_exploding_min_velocity_3s: float = 3.0
    # Sep03: SENSEX expiry afternoon — prefer deep ITM on expiring symbol over cross-index
    # NIFTY explosion (76600 PE close rip vs 23850 PE fake rip at 13:45).
    expiry_afternoon_deep_itm_routing_enabled: bool = True
    expiry_afternoon_deep_itm_min_steps: int = 2
    expiry_afternoon_deep_itm_rank_bonus: float = 50.0
    expiry_afternoon_cross_index_explosion_penalty: float = 45.0
    expiry_afternoon_cross_index_explosion_block_enabled: bool = True
    expiry_afternoon_cross_index_explosion_bypass_min_score: float = 95.0
    expiry_afternoon_cross_index_explosion_bypass_min_move_pct: float = 120.0
    # Sep03 power hour: SENSEX 76600 PE close vertical — PM ITM deep ITM on expiring
    # symbol bypasses top-only / evening block / severe session pause (not cross-index).
    expiry_power_hour_deep_itm_enabled: bool = True
    expiry_power_hour_deep_itm_rank_bonus: float = 35.0
    expiry_power_hour_deep_itm_bypass_top_only: bool = True
    expiry_power_hour_deep_itm_bypass_evening_block: bool = True
    expiry_severe_pause_deep_itm_lift_enabled: bool = True
    # Same-day expiry index: top trades on the expiring symbol bypass daily loss stop
    # (Sep03 SENSEX 76600 PE close vertical after session hit −₹20k daily stop).
    # Off: the daily loss stop is a hard stop on every day, expiry included.
    expiry_daily_loss_stop_bypass_enabled: bool = False
    expiry_daily_loss_stop_bypass_same_day_only: bool = True
    expiry_daily_loss_recovery_rank_bonus: float = 35.0
    # Clock stop after 15:00 is off. Oct 19 NIFTY 22850 CE ran ₹40 → ₹115 at
    # 15:20 inside this gate. Entries use the same rules through the 15:45 last
    # print. The hour/minute stay so the gate can be turned back on.
    expiry_evening_block_enabled: bool = False
    expiry_evening_block_hour: int = 15
    expiry_evening_block_minute: int = 0
    # Same clock, all sessions: top-only after 15:00 is off. 15:45 is still the
    # last print and the flatten time.
    power_hour_top_only_enabled: bool = False
    power_hour_start_hour: int = 15
    power_hour_start_minute: int = 0
    power_hour_end_hour: int = 15
    power_hour_end_minute: int = 45
    expiry_min_rank_score: float = 62.0
    expiry_cheap_premium_threshold_inr: float = 55.0
    expiry_cheap_premium_lot_cap: int = 55
    expiry_low_tqs_lot_cap_tqs: float = 40.0
    expiry_low_tqs_lot_cap: int = 15
    expiry_scalp_min_symbol_tqs: float = 38.0
    expiry_counter_breadth_elite_only: bool = True
    expiry_worst_day_min_rank_score: float = 72.0
    expiry_worst_day_score_threshold: float = 55.0
    expiry_worst_day_session_loss_inr: float = -12_000.0
    expiry_decline_session_loss_inr: float = -8_000.0
    expiry_worst_day_loss_count: int = 2
    expiry_worst_day_halt_entries: bool = True
    # On expiry worst + declining, still allow top ELITE explosions (not scalp/noise).
    # Session halt lifts only when an early-window elite top is on radar; late chase stays blocked.
    expiry_worst_day_elite_top_bypass_enabled: bool = True
    # Base-window matched rips: ELITE or EXPLODING, score ≥62, 28–55% move, premium in band.
    # Widened from ELITE/70 so matched PUT base rips (Jul21 EXPLODING score 50–65) can enter.
    expiry_worst_day_elite_top_min_score: float = 62.0
    expiry_worst_day_elite_top_min_move_pct: float = 28.0
    # Ceiling raised 55→70 (the chase ceiling): a fast matched rip (SENSEX 76500 PE
    # Jul23) blew past 55% before its explosion score confirmed ≥62, so the old
    # score-AND-move≤55 window never aligned. 70 still blocks >70% late chases.
    expiry_worst_day_elite_top_max_move_pct: float = 70.0
    expiry_worst_day_elite_top_tiers_csv: str = "ELITE,EXPLODING"
    expiry_worst_day_elite_top_composer_bypass: bool = True
    # daily_trade_cap_N>=3_expiry_worst must not skip ELITE / top EXPLODING —
    # lift the hard session cap and restrict to elite-top only (same gates).
    expiry_worst_day_elite_top_bypasses_trade_cap: bool = True
    # Grade-A FTV first-lift on NIFTY/SENSEX — lifts expiry worst-day declining halt and
    # lowers score/rank floors (Aug27 SENSEX 77300 PUT: EXPLODING grade A, score 33).
    grade_a_ftv_first_lift_enabled: bool = True
    grade_a_ftv_first_lift_symbols_csv: str = "NIFTY,SENSEX"
    grade_a_ftv_first_lift_min_explosion_score: float = 20.0
    grade_a_ftv_first_lift_min_quality: float = 55.0
    grade_a_ftv_first_lift_min_rank: float = 40.0
    grade_a_ftv_first_lift_min_base_move_pct: float = 8.0
    grade_a_ftv_first_lift_max_base_move_pct: float = 45.0
    # Aug17 afternoon CALL cluster: keep rank-1 BEARISH winners @ 28–31% baseRel;
    # max baseRel cap catches 50–64% chase; rank-2 afternoon NEUTRAL catches fee039db.
    grade_a_ftv_counter_breadth_block_enabled: bool = False
    grade_a_ftv_counter_breadth_min_base_rel_pct: float = 45.0
    # Also block when breadth is not side-aligned (NEUTRAL) above the same floor.
    grade_a_ftv_non_aligned_breadth_block_enabled: bool = False
    grade_a_ftv_afternoon_neutral_chase_block_enabled: bool = True
    grade_a_ftv_afternoon_neutral_start_hour: int = 12
    grade_a_ftv_afternoon_neutral_call_only: bool = True
    grade_a_ftv_afternoon_neutral_rank2_only: bool = True
    grade_a_ftv_afternoon_neutral_min_base_rel_pct: float = 20.0
    expiry_worst_day_grade_a_ftv_bypass_enabled: bool = True
    grade_a_ftv_chart_bypass_enabled: bool = True
    # Broader top FTV/V/ELITE/EXPLODING bypass on NIFTY/SENSEX expiry worst days —
    # lifts declining halt, trade cap, worst-day pause, score/rank/chart floors.
    top_ftv_v_expiry_bypass_enabled: bool = True
    top_ftv_v_expiry_bypass_symbols_csv: str = "NIFTY,SENSEX"
    top_ftv_v_expiry_bypass_min_explosion_score: float = 12.0
    top_ftv_v_expiry_bypass_min_rank: float = 0.0
    top_ftv_v_expiry_bypass_min_base_move_pct: float = 5.0
    top_ftv_v_expiry_bypass_max_base_move_pct: float = 55.0
    top_ftv_v_expiry_chart_bypass_enabled: bool = True
    # EXPIRY WORST structure at base — CE+PE (#625); session alignment (#623) stays off.
    expiry_worst_pe_structure_bypass_enabled: bool = True
    expiry_worst_pe_structure_bypass_min_score: float = 55.0
    expiry_worst_pe_structure_bypass_max_local_pct: float = 22.0
    expiry_worst_pe_structure_bypass_min_flat_quality: float = 65.0
    expiry_worst_ce_structure_bypass_enabled: bool = True
    expiry_worst_day_top_ftv_v_bypass_enabled: bool = True
    expiry_worst_day_top_ftv_v_bypasses_trade_cap: bool = True
    # Master switch for session-lift when top FTV/V / ELITE / explosive is on radar.
    top_signal_session_lift_enabled: bool = True
    last_n_top_signal_bypass_enabled: bool = True
    whipsaw_top_signal_bypass_enabled: bool = True
    controlled_cap_top_signal_bypass_enabled: bool = True
    expiry_dual_scalp_mode: bool = True
    expiry_dual_scalp_relax_whipsaw: bool = True
    expiry_dual_scalp_opposite_cooldown_seconds: int = 90
    expiry_explosion_open_block_minutes: int = 5

    # Expiry PM ITM quick scalps — day-of / next-day expiry, 14:00–15:30 IST
    expiry_pm_itm_quick_enabled: bool = True
    expiry_pm_itm_window_start_hour: int = 14
    expiry_pm_itm_window_start_minute: int = 0
    expiry_pm_itm_window_end_hour: int = 15
    expiry_pm_itm_window_end_minute: int = 30
    expiry_pm_itm_premium_max_inr: float = 280.0
    expiry_near_expiry_premium_max_inr: float = 300.0
    # Deep ITM on expiry — resting LTP can exceed ₹650 before the vertical prints.
    # Aug26 SENSEX 78200–78400 PUT (42–44% peaks) never reached radar when scan clipped at 500pt.
    expiry_itm_explosion_scan_max_premium_inr: float = 900.0
    expiry_pm_itm_min_velocity_pct: float = 0.35
    expiry_pm_itm_min_rank_score: float = 52.0
    expiry_pm_itm_chart_bypass_breadth: bool = True
    expiry_pm_itm_alternate_index_enabled: bool = True
    # PM ITM window normally restricts to quick ITM scalps on alternates; allow
    # ELITE/EXPLODING local-base explosion on the expiry symbol itself (Aug25
    # NIFTY CALL 24200 +138% MFE blocked by expiry_pm_itm_quick_only).
    expiry_pm_itm_local_base_explosion_bypass_enabled: bool = True
    expiry_pm_itm_local_base_min_explosion_score: float = 75.0
    expiry_pm_itm_local_base_min_move_pct: float = 2.0
    expiry_pm_itm_local_base_max_move_pct: float = 25.0
    # Legacy pre-expiry alternate routing — disabled in favor of near-expiry priority
    # when expiry_day_prefer_same_day_enabled (nearest expiry index wins).
    pre_expiry_cross_index_enabled: bool = True
    pre_expiry_symbol_rank_penalty: float = 12.0
    pre_expiry_alternate_min_rank: float = 55.0
    pre_expiry_expiry_symbol_explosion_min_rank: float = 45.0
    # Weekly: Tue NIFTY / Thu SENSEX. Priority = nearest expiry first, then flips.
    # Tue: NIFTY #1; Wed (SENSEX tomorrow): SENSEX #1; Thu: SENSEX #1; etc.
    expiry_day_prefer_same_day_enabled: bool = True
    expiry_day_symbol_rank_bonus: float = 22.0
    expiry_day_sort_priority_bonus: float = 45.0
    # #2 when peer expires within a few days (Tue NIFTY → Thu SENSEX = +2d).
    expiry_day_same_week_next_rank_bonus: float = 12.0
    expiry_day_same_week_next_sort_bonus: float = 15.0
    expiry_day_same_week_next_max_days: int = 3
    # Soften LTP floor slightly on same-day expiry so ~₹15–20 near-base rips clear.
    expiry_day_min_option_premium_inr: float = 15.0
    expiry_aligned_explosion_trade_bypass_enabled: bool = True
    expiry_aligned_explosion_chart_bypass_enabled: bool = True

    # Slow bounce — expensive ITM mean-reversion (RSI/MACD recovery, low velocity)
    quick_sideways_slow_bounce_enabled: bool = False
    quick_sideways_slow_bounce_premium_min_inr: float = 90.0
    quick_sideways_slow_bounce_min_velocity_pct: float = 0.1
    quick_sideways_slow_bounce_min_tqs: float = 28.0
    quick_sideways_slow_bounce_min_rank_score: float = 55.0
    quick_sideways_slow_bounce_rsi_min: float = 40.0
    quick_sideways_slow_bounce_rsi_max: float = 55.0
    quick_sideways_slow_bounce_macd_hist_min: float = -15.0

    # Morning slow-bounce — post-spike ITM consolidation (10:30–13:30 near-expiry)
    morning_slow_bounce_enabled: bool = True
    morning_slow_bounce_start_hour: int = 10
    morning_slow_bounce_start_minute: int = 30
    morning_slow_bounce_end_hour: int = 13
    morning_slow_bounce_end_minute: int = 30
    morning_slow_bounce_rsi_min: float = 45.0
    morning_slow_bounce_rsi_max: float = 60.0
    morning_slow_bounce_macd_hist_min: float = -20.0
    morning_slow_bounce_max_velocity_pct: float = 1.8

    # Psychology setup hold — FEAR/CAUTION entries held longer on expiry chop
    psychology_hold_enabled: bool = True
    psychology_hold_labels_csv: str = "FEAR,CAUTION"
    psychology_hold_min_score: float = 68.0
    psychology_hold_max_hold_multiplier: float = 1.5
    psychology_hold_micro_min_best_points: float = 5.5
    psychology_hold_min_hold_before_micro_seconds: int = 150
    psychology_hold_micro_giveback_points: float = 4.0
    psychology_hold_trail_keep_ratio: float = 0.52

    # Chart alignment — CE/PE must match index candle direction
    chart_alignment_enabled: bool = True
    chart_min_trend_strength: float = 25.0
    chart_min_momentum_pct: float = 0.04
    chart_override_min_score: float = 75
    # Live 5m direction hard block — not skippable by high rank score (fixes scalp mis-entries)
    chart_live_direction_hard_block: bool = True
    # Aug6 78800 PE: PUT into BULLISH index filled via expiryExplosionBypass / local-base
    # chart bypass. Hard direction conflict must not be waived by any bypass.
    chart_counter_trend_bypass_block_enabled: bool = True
    chart_alignment_rank_bonus: float = 10.0
    # Gap-down leaves spotChart/breadth BEARISH and blanket-blocks CEs (Jul24 NIFTY
    # 23700 CE EXPLODING 98 off a ~110 local base). Local premium base alone lifts
    # session-direction + sibling side/bias blocks; Ichimoku is optional.
    local_base_overrides_session_chart_enabled: bool = True
    local_base_ichimoku_chart_bypass_enabled: bool = True  # legacy alias, still honored
    local_base_chart_bypass_require_ichimoku: bool = False
    local_base_ichimoku_require_cloud: bool = False
    local_base_ichimoku_max_adverse_mom5_pct: float = 0.12
    # Bullish-for-CALL / bearish-for-PUT: require the LIVE 5-min index momentum to be
    # aligned with the option side before the local-base bypass fires. Uses live momentum
    # (not the stale day chart), so a genuine bounce (index turning up) still lets a CALL
    # rip through, but a CALL drifting while the index falls > tolerance is rejected.
    # Symmetric for PUT. Tighter than the 0.12 hard cap above.
    local_base_require_aligned_live_momentum: bool = True
    local_base_aligned_momentum_max_adverse_pct: float = 0.05
    # Counter-breadth TURN (symmetric CE/PE): a top-tier ELITE/EXPLODING base rip on the
    # side OPPOSITE current breadth/chart is the reversal itself — the market is moving to
    # the other side (Aug13 SENSEX 77900 CE ripped off its base while breadth/chart were
    # still bearish). When the live 5m index momentum is CONFIRMED turning toward the option
    # side (5m > 15m by a margin AND 5m no worse than 10m — monotonic-ish improvement) on a
    # high-volume top-tier rip, widen the adverse-momentum cap so the turn is caught. A
    # steadily dumping / non-improving index, a low score, or thin volume is still rejected,
    # preserving the #261 counter-trend-fade protection. CALL mirrors PUT exactly.
    local_base_turn_bypass_enabled: bool = True
    local_base_turn_min_score: float = 62.0
    local_base_turn_min_vol_surge: float = 2.0
    local_base_turn_min_mom_shift_pct: float = 0.05
    local_base_turn_max_adverse_mom5_pct: float = 0.12
    # Local-base reversal prediction (CE + PE). Promotes a CALL or PUT leg only after a
    # real premium base, live index momentum turn toward that side, premium acceleration
    # and volume agree — plus optional ICT confirms (FVG / OTE / Judas / CHoCH).
    # Never bypasses risk, fake-trap, chase or execution-chart safety.
    bullish_local_base_prediction_enabled: bool = True
    local_base_reversal_prediction_enabled: bool = True  # alias master switch
    bullish_local_base_prediction_min_score: float = 62.0
    bullish_local_base_prediction_min_vol_surge: float = 2.0
    bullish_local_base_prediction_min_velocity_3s: float = 1.5
    bullish_local_base_prediction_min_velocity_9s: float = 0.2
    bullish_local_base_prediction_min_move_pct: float = 8.0
    bullish_local_base_prediction_max_move_pct: float = 40.0
    bullish_local_base_prediction_min_confidence: float = 70.0
    bullish_local_base_prediction_rank_max: float = 18.0
    # Pad-capture lane — low-score FTV at local base with volume awake (Aug27 SENSEX
    # 77300 PUT: score 33, v3=0 at trough, +338% MFE missed).
    bullish_local_base_pad_min_explosion_score: float = 8.0
    bullish_local_base_pad_max_move_pct: float = 45.0
    bullish_local_base_pad_min_confidence: float = 55.0
    bullish_local_base_trough_velocity_eps: float = 0.05
    bullish_local_base_pad_session_bypass_enabled: bool = True
    bullish_local_base_pad_must_take_min_move_pct: float = 8.0
    local_base_turn_pad_min_score: float = 20.0
    # Local-base pad capture band — slow coil → fast vertical lift (not generic
    # cheap options). Aug24 24200 PE: ₹18–23 coil, lift through ₹50+.
    local_base_pad_capture_min_premium_inr: float = 18.0
    local_base_pad_capture_max_premium_inr: float = 220.0
    # Fast-moving local-base capture — enter in the pad band when momentum turn +
    # volume awakening prove the rip is starting.
    fast_bullish_local_base_capture_enabled: bool = True
    fast_bullish_local_base_max_premium_inr: float = 220.0
    fast_bullish_local_base_min_move_pct: float = 1.0
    fast_bullish_local_base_max_move_pct: float = 45.0
    fast_bullish_local_base_min_velocity_3s: float = 0.8
    fast_bullish_local_base_soft_min_score: float = 45.0
    fast_bullish_local_base_soft_min_confidence: float = 60.0
    # Slow-grind coil in the pad band — catch the flat base before volume/velocity spike.
    # Aug24 24200 PE: 18–23 LTP for ~45min, then sudden lift at 11:15.
    slow_grind_sudden_lift_enabled: bool = True
    slow_grind_sudden_lift_max_premium_inr: float = 220.0
    slow_grind_sudden_lift_min_move_pct: float = 2.0
    slow_grind_sudden_lift_max_move_pct: float = 30.0
    # When volume awakens before the velocity spike, extend the pad ceiling so the
    # handoff at ~25–30% base-rel (Aug24 24200 PE lift) does not fall through.
    slow_grind_sudden_lift_handoff_move_bonus_pct: float = 8.0
    slow_grind_sudden_lift_min_velocity_3s: float = -0.8
    slow_grind_sudden_lift_max_velocity_3s: float = 1.5
    slow_grind_sudden_lift_min_coil_samples: int = 6
    slow_grind_sudden_lift_min_flat_quality: float = 50.0
    slow_grind_sudden_lift_min_impending_signals: int = 2
    # Armed-base at session trough — catch WATCH-tier coils before flat-quality confirms
    # (Aug25 NIFTY 24150 CE ₹33 armed base before slow-grind structure matures).
    slow_grind_armed_trough_enabled: bool = True
    slow_grind_armed_trough_max_off_low_pct: float = 2.0
    slow_grind_armed_trough_min_move_pct: float = 0.0
    slow_grind_armed_trough_max_move_pct: float = 20.0
    slow_grind_armed_trough_min_impending_signals: int = 1
    slow_grind_armed_trough_min_explosion_score: float = 5.0
    # Index slow-V at session trough — fire before option premium coil arms (~10:30 vs ~11:06).
    slow_grind_armed_trough_index_trough_enabled: bool = True
    # Wider than armed-trough 2% — catch slow grind off session low while index V forms.
    slow_grind_armed_trough_index_trough_max_off_low_pct: float = 15.0
    # BEARISH 5m chart may still block CALLs at the index trough; waive when 5m turns.
    index_trough_chart_bypass_enabled: bool = True
    index_trough_chart_bypass_min_mom5_pct: float = 0.008
    index_trough_chart_bypass_min_mom_shift_pct: float = 0.02
    index_trough_chart_bypass_max_adverse_mom15_pct: float = -0.35
    # Sep 1 afternoon: composite 5m stayed BULLISH (mom15/mom30 lagging the morning rally)
    # while live 5m rolled over at the session high — PUTs blocked as chart_live_bullish_no_puts.
    # When breadth agrees with the rollover, trust negative mom5 over lagging mom15/mom30.
    chart_breadth_mom5_rollover_enabled: bool = True
    chart_breadth_bearish_mom5_rollover_pct: float = 0.008
    chart_breadth_bullish_mom5_rollover_pct: float = 0.008
    # Mid-day consolidation base — armed coil off session low before afternoon breakout
    # (Aug25 NIFTY 24250 PE ₹70–80 base 12:15–12:45 before 1pm rip).
    slow_grind_consolidation_base_enabled: bool = True
    slow_grind_consolidation_base_min_off_low_pct: float = 3.0
    slow_grind_consolidation_base_max_off_low_pct: float = 30.0
    slow_grind_consolidation_base_min_move_pct: float = 2.0
    slow_grind_consolidation_base_max_move_pct: float = 22.0
    slow_grind_consolidation_base_max_peak_move_pct: float = 24.0
    slow_grind_consolidation_base_min_coil_samples: int = 6
    slow_grind_consolidation_base_min_flat_quality: float = 35.0
    slow_grind_consolidation_base_min_impending_signals: int = 2
    slow_grind_consolidation_base_min_explosion_score: float = 24.0
    # ITM SENSEX/NIFTY afternoon bases often sit above the ₹220 pad lane (Aug25
    # SENSEX CALL 77100 @ ₹397 base missed L1 before 53% vertical).
    slow_grind_consolidation_base_max_premium_inr: float = 800.0
    # Squeeze release at pad — Bollinger-in-Keltner compression → fresh release.
    squeeze_release_capture_enabled: bool = True
    squeeze_release_max_premium_inr: float = 220.0
    squeeze_release_min_move_pct: float = 2.0
    squeeze_release_max_move_pct: float = 30.0
    squeeze_release_max_velocity_3s: float = 1.5
    squeeze_release_min_bars_on: int = 3
    squeeze_release_ftv_enabled: bool = True
    squeeze_release_ftv_min_explosion_score: float = 12.0
    squeeze_release_ftv_max_capital_pct: float = 0.90
    squeeze_release_ftv_force_max_lots: bool = True
    # Index-led option lag — index thrusting, option premium still flat in pad.
    index_led_option_lag_capture_enabled: bool = True
    index_led_option_lag_max_premium_inr: float = 220.0
    index_led_option_lag_min_move_pct: float = 2.0
    index_led_option_lag_max_move_pct: float = 25.0
    index_led_option_lag_max_option_velocity_3s: float = 1.2
    index_led_option_lag_min_index_velocity_3s: float = 0.02
    index_led_option_lag_ftv_enabled: bool = True
    index_led_option_lag_ftv_min_explosion_score: float = 12.0
    index_led_option_lag_ftv_max_capital_pct: float = 0.90
    index_led_option_lag_ftv_force_max_lots: bool = True
    # Stealth CVD coil — flat price, CVD buying+acceleration before volume spike.
    stealth_cvd_coil_capture_enabled: bool = True
    stealth_cvd_coil_max_premium_inr: float = 220.0
    stealth_cvd_coil_min_move_pct: float = 2.0
    stealth_cvd_coil_max_move_pct: float = 25.0
    stealth_cvd_coil_min_velocity_3s: float = -0.5
    stealth_cvd_coil_max_velocity_3s: float = 1.0
    stealth_cvd_coil_max_volume_surge: float = 1.8
    stealth_cvd_coil_ftv_enabled: bool = True
    stealth_cvd_coil_ftv_min_explosion_score: float = 12.0
    stealth_cvd_coil_ftv_max_capital_pct: float = 0.90
    stealth_cvd_coil_ftv_force_max_lots: bool = True
    # Micro-pullback retest on armed base before lift resumes.
    micro_pullback_retest_capture_enabled: bool = True
    micro_pullback_retest_max_premium_inr: float = 220.0
    micro_pullback_retest_min_move_pct: float = 5.0
    micro_pullback_retest_max_move_pct: float = 25.0
    micro_pullback_retest_min_velocity_3s: float = -1.2
    micro_pullback_retest_max_velocity_3s: float = 0.5
    micro_pullback_retest_min_velocity_9s: float = -0.5
    micro_pullback_retest_ftv_enabled: bool = True
    micro_pullback_retest_ftv_min_explosion_score: float = 12.0
    micro_pullback_retest_ftv_max_capital_pct: float = 0.90
    micro_pullback_retest_ftv_force_max_lots: bool = True
    # Premium FVG at local base before vertical extension.
    premium_fvg_pad_capture_enabled: bool = True
    premium_fvg_pad_max_premium_inr: float = 220.0
    premium_fvg_pad_min_move_pct: float = 2.0
    premium_fvg_pad_max_move_pct: float = 28.0
    premium_fvg_pad_max_velocity_3s: float = 2.0
    premium_fvg_pad_ftv_enabled: bool = True
    premium_fvg_pad_ftv_min_explosion_score: float = 12.0
    premium_fvg_pad_ftv_max_capital_pct: float = 0.90
    premium_fvg_pad_ftv_force_max_lots: bool = True
    # Double-dip V-base — session low → bounce → retest low → second lift.
    double_dip_vbase_capture_enabled: bool = True
    double_dip_vbase_max_premium_inr: float = 220.0
    double_dip_vbase_afternoon_max_premium_inr: float = 145.0
    double_dip_vbase_afternoon_start_ist: str = "12:00"
    double_dip_vbase_min_move_pct: float = 2.0
    double_dip_vbase_max_move_pct: float = 20.0
    double_dip_vbase_min_first_bounce_pct: float = 8.0
    double_dip_vbase_max_retest_off_low_pct: float = 12.0
    double_dip_vbase_min_retrace_ratio: float = 0.55
    double_dip_vbase_min_velocity_3s: float = -0.8
    double_dip_vbase_max_velocity_3s: float = 1.5
    double_dip_vbase_ftv_enabled: bool = True
    double_dip_vbase_ftv_min_explosion_score: float = 12.0
    double_dip_vbase_ftv_max_capital_pct: float = 0.90
    double_dip_vbase_ftv_force_max_lots: bool = True
    # Unified early-pad floors — WATCH/BUILDING/FTV/V trough sleeves share these so
    # entries fire before composite score warms to ELITE/EXPLODING (Aug26 77600 CE @12.8).
    early_pad_min_explosion_score: float = 12.0
    early_pad_min_quality: float = 45.0
    first_lift_early_pad_min_score: float = 8.0
    first_lift_early_pad_min_rank: float = 38.0
    early_catch_pad_min_rank: float = 35.0
    first_lift_early_pad_min_quality: float = 45.0
    # Early radar pad — take FTV/V/ELITE/EXPLODING at session trough (e.g. ₹33→48).
    early_radar_pad_capture_enabled: bool = True
    early_radar_pad_max_off_low_pct: float = 15.0
    early_radar_pad_max_local_move_pct: float = 20.0
    early_radar_pad_min_explosion_score: float = 5.0
    # EXPLODING/ELITE at local base before armed_base_launch stamp (Aug27 PUT 77300).
    early_radar_pad_exploding_prelaunch_min_score: float = 18.0
    early_radar_pad_ftv_enabled: bool = True
    early_radar_pad_ftv_min_explosion_score: float = 5.0
    early_radar_pad_ftv_max_capital_pct: float = 0.90
    early_radar_pad_ftv_force_max_lots: bool = True
    # Live pad entry requires expansion — armed base alone is watch-only (Sep2 gap-day chop).
    early_radar_pad_confirm_entry_enabled: bool = True
    early_radar_pad_confirm_min_velocity_3s: float = 0.5
    early_radar_pad_confirm_min_velocity_9s: float = 0.25
    early_radar_pad_confirm_min_volume_surge: float = 1.0
    early_radar_pad_confirm_trough_off_low_max_pct: float = 3.0
    # Post-open impulse done — index consolidating; pad lanes need fresh lift (Sep2 09:30).
    post_impulse_consolidation_guard_enabled: bool = True
    post_impulse_consolidation_min_index_momentum15_pct: float = 0.12
    post_impulse_consolidation_max_index_momentum5_pct: float = 0.04
    post_impulse_consolidation_max_index_momentum10_pct: float = 0.05
    post_impulse_consolidation_min_velocity_3s: float = 0.8
    post_impulse_consolidation_min_velocity_9s: float = 0.5
    # WATCH-tier local-base pad — enter at session trough with low scores before ELITE/EXPLODING.
    # Aug26 SENSEX 77600 CE: WATCH ~12.8 at ₹240 pad was DETECTED but not SELECTED until
    # score hit 100 and explosion_near_miss fired after the rip to ₹306.
    watch_local_base_pad_entry_enabled: bool = True
    watch_local_base_pad_max_off_low_pct: float = 18.0
    watch_local_base_pad_max_local_move_pct: float = 15.0
    watch_local_base_pad_max_explosion_score: float = 50.0
    watch_local_base_pad_min_velocity_3s: float = 0.05
    watch_local_base_pad_min_velocity_9s: float = 0.03
    # Cold-trough pad — WATCH/BUILDING at session low with v3=0 and armed/coil signals
    # (Aug28 NIFTY 24150 CE 15:03–15:05 at ₹104 pad before 3pm rip; v3=0 blocked watch pad).
    cold_trough_pad_entry_enabled: bool = True
    cold_trough_pad_max_off_low_pct: float = 5.0
    cold_trough_pad_max_local_move_pct: float = 8.0
    cold_trough_pad_max_explosion_score: float = 35.0
    # Session-trough pad — take at the true V-low when armed base re-armed mid-rip
    # (Sep03 NIFTY PUT 23900: armed base ₹70.4 vs trough ~₹50; coil pad chased @ ₹79).
    session_trough_pad_entry_enabled: bool = True
    session_trough_pad_stale_armed_gap_pct: float = 15.0
    session_trough_pad_max_off_low_pct: float = 12.0
    session_trough_pad_min_off_low_pct: float = 2.0
    session_trough_pad_max_explosion_score: float = 65.0
    building_coil_pad_max_off_low_when_stale_pct: float = 15.0
    # Anti-chase — block ELITE/EXPLODING tier promotion when baseRel > floor without pad stamp
    # (Aug28 NIFTY 24250 CE 10:17 ELITE @ 8.4% baseRel after micro-rip, not cold trough).
    tier_promotion_pad_chase_block_enabled: bool = True
    tier_promotion_pad_chase_min_base_rel_pct: float = 8.0
    # Best-only selector — one top-ranked explosion per radar cycle; rank-1 at selection.
    selector_best_only_enabled: bool = True
    # A best-only pick rejected only because one lot costs more than the sleeve
    # (ftv_capital_insufficient_for_one_lot / ftv_allocation_below_one_lot) does not use up
    # the cycle: the next-best pick is tried, all gates again, up to this many skips/cycle.
    # Dec 11: 103 of 136 rejects were unaffordable deep-ITM NIFTY CE (₹289–595 × 65 lot vs a
    # ₹14.4k sleeve) — every cycle spent its single attempt on the same unaffordable leg.
    selector_skip_unaffordable_max_per_cycle: int = 3
    # Grade-A BUILDING armed_base_option_led_ready on live selector — enter at local
    # base before ELITE/EXPLODING promote (Aug28 NIFTY PUT 24200/24100 ~1h late).
    # Archive week in-window false-start rate ~7.5% (3/40); win rate ~75%.
    building_armed_base_grade_a_live_enabled: bool = True
    building_armed_base_grade_a_min_grade: str = "B"
    building_armed_base_grade_a_max_base_rel_pct: float = 0.0
    building_armed_base_grade_a_use_local_base_window: bool = True
    building_armed_base_grade_a_ftv_enabled: bool = True
    building_armed_base_grade_a_ftv_max_capital_pct: float = 0.90
    building_armed_base_grade_a_ftv_force_max_lots: bool = True
    # WORST/BREAKOUT_ONLY days still take grade-B armed base at the local pad
    # (Aug28 NIFTY PUT 24100/24200 @ 10:45–11:00).
    building_armed_base_worst_day_waive_enabled: bool = True
    building_armed_base_worst_day_waive_min_base_rel_pct: float = 10.0
    building_armed_base_worst_day_waive_max_base_rel_pct: float = 25.0
    building_armed_base_worst_day_waive_min_volume_surge: float = 2.0
    # BUILDING coil pad at 10–25% local base — EOD hindsight entry window live
    # (Aug28 NIFTY PUT 24050 @ 11:12: BUILDING baseRel 20.7%, v3=0, +₹78k hindsight).
    building_coil_pad_entry_enabled: bool = True
    building_coil_pad_min_local_move_pct: float = 10.0
    building_coil_pad_max_local_move_pct: float = 25.0
    building_coil_pad_max_explosion_score: float = 65.0
    building_coil_pad_ftv_enabled: bool = True
    building_coil_pad_ftv_max_capital_pct: float = 0.90
    building_coil_pad_ftv_force_max_lots: bool = True
    building_coil_pad_max_otm_steps: int = 4
    building_coil_pad_min_grade: str = "B"
    building_coil_pad_floor_grade_enabled: bool = True
    # Require lift confirmation before coil-pad live entry (armed coil is watch-only).
    building_coil_pad_confirm_entry_enabled: bool = True
    building_coil_pad_confirm_min_velocity_3s: float = 0.5
    building_coil_pad_confirm_min_velocity_9s: float = 0.25
    building_coil_pad_confirm_min_volume_surge: float = 1.0
    building_coil_pad_confirm_allow_flat_vertical: bool = True
    # Quiet armed coil at pad — volume awake before v3 lifts (Aug28 PUT 24050 @ 11:12).
    building_coil_pad_confirm_armed_volume_ok: bool = True
    building_coil_pad_worst_day_waive_enabled: bool = True
    # WATCH/BUILDING armed base at 5–18% local pad before vertical lift (Aug28 10:30 PUTs).
    building_armed_prelaunch_pad_enabled: bool = True
    building_armed_prelaunch_min_base_rel_pct: float = 5.0
    building_armed_prelaunch_max_base_rel_pct: float = 18.0
    building_armed_prelaunch_min_explosion_score: float = 5.0
    building_armed_prelaunch_max_explosion_score: float = 55.0
    building_armed_prelaunch_min_volume_surge: float = 1.0
    building_armed_prelaunch_min_grade: str = "C"
    # Momentum-rally window: keep armed-base coils on radar before vertical lift.
    momentum_rally_armed_coil_radar_enabled: bool = True
    momentum_rally_armed_coil_min_premium: float = 18.0
    momentum_rally_armed_coil_max_premium: float = 45.0
    momentum_rally_armed_coil_min_samples: int = 4
    momentum_rally_armed_coil_min_score: float = 18.0
    # Mid-session flat armed coil on radar (SENSEX/NIFTY bands) after peak pullback — not
    # limited to momentum-rally window or ₹18–45 premium band (Nov16 82200 CE ~11:47).
    mid_session_armed_coil_radar_enabled: bool = True
    mid_session_armed_coil_min_samples: int = 6
    mid_session_armed_coil_min_score: float = 22.0
    mid_session_armed_coil_max_armed_range_pct: float = 8.0
    mid_session_armed_coil_min_peak_pullback_pct: float = 22.0
    mid_session_armed_coil_max_local_move_pct: float = 18.0
    eod_replay_early_pad_rank_penalty: float = 12.0
    eod_replay_counter_side_rank_penalty: float = 35.0
    # Coil-pad expansion: prefer near-strike (ATM / 1-step OTM) over deep ITM.
    expansion_strike_rank_bonus_enabled: bool = True
    expansion_strike_rank_bonus: float = 15.0
    expansion_strike_prefer_near_strike: bool = True
    # Pad-lane turnaround chart bypass — premium-led V-rip / slow-grind / FTV lifts off
    # session low while the 5m index chart is still counter-trend (Aug25 NIFTY 24150 CE
    # ₹20→90 V-reversal blocked by chart_live_bearish_no_calls). Wider adverse-momentum
    # cap than local_base_structure_active; still bounded so extended chases fail.
    pad_lane_chart_bypass_enabled: bool = True
    pad_lane_chart_bypass_min_velocity_3s: float = 0.5
    pad_lane_chart_bypass_volume_awaken_min_velocity_3s: float = 0.2
    pad_lane_chart_bypass_max_off_low_pct: float = 30.0
    pad_lane_chart_bypass_max_peak_move_pct: float = 38.0
    pad_lane_chart_bypass_max_adverse_index_mom5_pct: float = 0.25
    pad_lane_chart_bypass_min_premium_velocity_9s: float = -0.3
    # ELITE/EXPLODING flat→vertical off local base may bypass bearish chart even after
    # the v_rip_session_low stamp clears (Aug25 NIFTY 24200 CE chart_not_aligned at ELITE).
    pad_lane_elite_ftv_chart_bypass_enabled: bool = True
    pad_lane_elite_ftv_chart_bypass_min_score: float = 12.0
    pad_lane_elite_ftv_chart_bypass_max_peak_move_pct: float = 45.0
    # first_lift_local_base at the pad may bypass counter-trend chart when session peak
    # is high but LTP is still inside the 2–25% local-base window (Aug26 SENSEX PUT 77800).
    pad_lane_first_lift_local_base_chart_bypass_enabled: bool = True
    # Pad-lane FTV may waive cold-velocity / FAILED_LAUNCH timing blocks at execution.
    pad_lane_ftv_waives_timing_block_enabled: bool = True
    # Floor rank grade to A for stamped pad-lane FTV (fixes replay top_moment_grade_reject).
    pad_lane_grade_floor_enabled: bool = True
    # Pad-lane FTV may authorize on rank 2+ sleeves — the moment is contract-specific
    # (Aug25 CALL 24150 blocked by early_radar_pad_ftv_requires_allocation_rank_1).
    pad_lane_ftv_waives_allocation_rank_one: bool = True
    # Boost pad-lane local-base legs in selector so they win rank over stale leaders.
    pad_lane_selector_rank_bonus: float = 18.0
    # Pad-lane base retest may fill through shallow premium fade at execution.
    pad_lane_premium_fade_fill_enabled: bool = True
    pad_lane_premium_fade_fill_max_drawdown_pct: float = -1.2
    # Pad-lane local-base FTV on EXPIRY WORST may waive quality/score floors when
    # stamped readiness proves the lift (Aug25 24250 CE afternoon block).
    pad_lane_expiry_worst_waive_enabled: bool = True
    # Stamped pad-lane readiness (v_rip_session_low_ready, slow-grind pad, etc.) may
    # waive ICT first-lift quality / BUILDING→ELITE lag near-miss blockers so the
    # selector admits the leg at the local base before flatVerticalQuality warms.
    pad_lane_early_near_miss_waive_enabled: bool = True
    # Link stamped pad-lane / BUILDING FTV readiness directly to trade execution.
    # Aug26 SENSEX 77700 PE: EARLY at ~₹120 on radar but chart/timing/rank blocked
    # until the vertical reached ~₹200 — must-take path only covered ELITE/EXPLODING.
    ftv_direct_trade_enabled: bool = True
    ftv_direct_trade_max_off_low_pct: float = 35.0
    ftv_direct_trade_max_local_move_pct: float = 45.0
    ftv_direct_trade_max_peak_move_pct: float = 50.0
    ftv_direct_trade_min_off_low_pct: float = 2.0
    ftv_direct_trade_selector_rank_bonus: float = 55.0
    ftv_direct_trade_require_atm_itm: bool = True
    # ICT confirm stack for local-base reversals (additive quality, not hard gates).
    local_base_reversal_ict_bonus_max: float = 18.0
    local_base_reversal_kill_zone_bonus_enabled: bool = True
    local_base_reversal_require_ict_confirm: bool = False
    local_base_chart_bypass_min_score: float = 38.0
    # Radar-lag side-bias fallback (no ICT flags yet) — keep above entry floor so
    # bare ELITE+15% cannot lift counter-breadth locks.
    local_base_chart_bypass_radar_min_move_pct: float = 28.0
    # Also lifts explosion_call_vs_bearish_breadth, market_opposes_side,
    # directional_call_needs_confirmation_*, bad_day/worst_day alignment.
    local_base_overrides_bearish_breadth: bool = True
    spot_chart_timeframe_minutes: int = 5
    spot_chart_1m_bars: int = 300  # 1m history for 5m resample + RSI/MACD warmup
    # Historical time-to-FTV advisory. V3 index candles train a time-of-day
    # breakout prior; live premium/orderflow must still confirm every entry.
    ftv_probability_enabled: bool = True
    ftv_probability_history_days: int = 28
    ftv_probability_profile_cache_seconds: int = 1800
    ftv_probability_base_window_minutes: int = 5
    ftv_probability_time_bucket_minutes: int = 15
    ftv_probability_flat_max_range_pct: float = 0.22
    ftv_probability_vertical_move_pct: float = 0.18
    ftv_probability_min_training_samples: int = 100
    ftv_premium_calibration_enabled: bool = True
    ftv_premium_calibration_history_days: int = 30
    ftv_premium_calibration_sample_seconds: int = 60
    ftv_premium_vertical_move_pct: float = 20.0
    ftv_premium_min_training_samples: int = 200
    ftv_probability_drift_warn_pct_points: float = 8.0
    ftv_probability_drift_critical_pct_points: float = 15.0
    # Advisory soft alert when FTV live timing, local base, chart side, and
    # tradeable radar all align. Never wired to auto_trader entry.
    ftv_focus_alerts_enabled: bool = True
    ftv_focus_min_confidence: str = "MEDIUM"
    ftv_focus_min_peak_probability_pct: float = 28.0
    ftv_focus_cooldown_seconds: int = 300
    # Sep01: index base often expands before option coil arms — accept option local-base
    # when index range is still within this ceiling (advisory only).
    ftv_focus_option_local_base_enabled: bool = True
    ftv_focus_option_local_base_max_index_range_pct: float = 0.45
    # Mirror index-trough / session-peak chart bypass (#502) for focus alerts.
    ftv_focus_index_momentum_chart_bypass_enabled: bool = True
    # Include BUILDING/WATCH radar at local base before tradeable promotion.
    ftv_focus_allow_building_radar: bool = True
    ftv_focus_min_radar_score: float = 35.0
    ftv_focus_low_confidence_min_radar_score: float = 55.0
    # Bootstrap premium calibration from finalized radar archives when live tape purged.
    ftv_premium_calibration_use_archived_tape: bool = True
    # Operator-supplied verified events only. JSON array fields:
    # date, time, title, impact, symbols, sideBias, durationMinutes.
    ftv_scheduled_events_json: str = "[]"
    ftv_scheduled_event_lead_minutes: int = 30
    # Use true resampled-5m closes for the spot-chart RSI/MACD as soon as there are this
    # many 5m bars; only fall back to 1m when the session is genuinely too thin. The old
    # hardcoded 35 kept the "5m" chart on 1m data until ~12:10 IST every day, so the
    # morning spot RSI/MACD (which drive the direction vote + CE/PE alignment) diverged
    # from the true 5m / MTF panel (e.g. spot RSI 54 vs MTF 5m RSI 24). 20 bars is enough
    # for a meaningful RSI(14) and keeps the chart 5m-consistent through the morning.
    spot_chart_min_5m_indicator_bars: int = 20
    # A CONFIRMED live 5m reversal (EMA flip + both momenta agreeing + MACD not opposing)
    # is not a lone oversold flicker — keep the live direction instead of force-flipping it
    # back to a stale MTF consensus. Aug13 SENSEX: the index V-recovered (emaBias BULLISH,
    # mom5 +0.14 / mom15 +0.25) with ELITE volume-awakened CALLs, but the MTF was stuck
    # oversold-bearish (RSI 23–30) and reconcile forced the chart BEARISH → chart_live_bearish
    # _no_calls hard-blocked every CALL. A shallow bounce (no EMA flip / weak momentum) is
    # still force-flipped, preserving the dead-cat-bounce protection. Symmetric CE/PE.
    chart_reconcile_confirmed_reversal_keeps_live: bool = True
    chart_reconcile_confirmed_reversal_min_mom15_pct: float = 0.06
    # Ichimoku / micro-bounce chart flips must not override directional breadth
    # (Aug26: bearish breadth + bearish broker chart but spotChart showed BULLISH →
    # chart_live_bullish_no_puts blocked every PUT).
    chart_reconcile_respects_breadth_enabled: bool = True
    # Advanced indicators (squeeze / ADX / Supertrend / VWAP) computed on the index chart.
    # The squeeze (Bollinger-in-Keltner compression -> release) is the canonical flat-base
    # -> vertical-explosion signal: a fresh release with momentum toward the option side is
    # the explosion starting AT the base. Additive rank bonus only (never a gate/loosener).
    advanced_indicators_enabled: bool = True
    squeeze_rank_bonus_enabled: bool = True
    squeeze_rank_bonus: float = 10.0
    squeeze_fresh_window_bars: int = 3
    # Cumulative Volume Delta (trade authenticity) from WS ticks: net buying in the option
    # we're buying = real demand behind the rip. Additive rank bonus only (never a gate).
    cvd_confirm_enabled: bool = True
    cvd_window_seconds: float = 90.0
    cvd_min_recent_qty: float = 0.0
    cvd_rank_bonus: float = 5.0
    # Change in signed-volume rate across two short slices. Additive only: sparse
    # or stable flow receives no bonus and can never bypass an entry safeguard.
    cvd_acceleration_enabled: bool = True
    cvd_acceleration_slice_seconds: float = 15.0
    cvd_acceleration_min_samples_per_slice: int = 2
    cvd_acceleration_min_delta_qty_per_second: float = 0.25
    cvd_acceleration_rank_bonus: float = 4.0
    # Flat->vertical setup quality (0-100) — grade the coil (tightness/duration/launch/heat/
    # volume) and give a proportional rank bonus so the cleanest base rips jump the queue.
    flat_vertical_quality_rank_enabled: bool = True
    flat_vertical_quality_rank_max: float = 12.0
    # ADX regime + VWAP reclaim as additive selection-quality nudges (never a gate):
    # de-rank CHOP, boost a trend aligned with the side, and reward a fresh VWAP reclaim.
    adx_rank_enabled: bool = True
    adx_trend_rank_bonus: float = 6.0
    adx_chop_rank_penalty: float = 8.0
    vwap_reclaim_rank_bonus_enabled: bool = True
    vwap_reclaim_rank_bonus: float = 6.0
    # Squeeze-fired ELITE/EXPLODING at a confirmed local base may enter closer to the base
    # than the normal 15% floor — a Bollinger/Keltner release off the base is a confirmed
    # coil break, not noise. Catch it AT the base. Only lowers the floor when the squeeze
    # confirms; everything else keeps the 15% floor so chop stays blocked.
    explosion_squeeze_early_base_enabled: bool = True
    explosion_squeeze_early_base_min_move_pct: float = 8.0
    # India VIX regime (day-type context). Inert until a real India VIX value is wired in
    # (Upstox NSE_INDEX|India VIX); classification only, no hard gate by default.
    india_vix_enabled: bool = True
    india_vix_calm_max: float = 11.0
    india_vix_normal_max: float = 14.0
    india_vix_elevated_max: float = 20.0
    india_vix_rising_pct: float = 0.03
    india_vix_spike_pct: float = 0.10
    # VIX-regime day-type sizing. Default OFF (observe-only): the regime + would-be
    # multiplier are stamped on every trade for validation, but lots are unchanged until
    # this is flipped on after confirming the live VIX trend. Expansion = normal size;
    # calm/contraction (theta chop) and VIX spikes (event risk) shrink lots.
    vix_regime_sizing_enabled: bool = False
    vix_size_mult_expansion: float = 1.0
    vix_size_mult_size_down: float = 0.5
    vix_size_mult_stand_down: float = 0.6

    # Execution-time chart — fresh Upstox fetch right before order
    execution_chart_gate_enabled: bool = True
    execution_chart_force_upstox_refresh: bool = True
    execution_chart_premium_check_enabled: bool = True
    execution_chart_min_premium_momentum_pct: float = -0.15
    execution_chart_candle_count: int = 60
    # Confirmed near-base FTV first-lifts may fill THROUGH a shallow premium dip — that dip is
    # the base retest right before the vertical, not a collapse. Without this the execution
    # premium-fading gate blocked every confirmed FTV first-lift (they always ticked back a
    # hair at the base). Bounded: only ELITE/EXPLODING first-lifts, and only while the dip is
    # shallower than the floor below; a deeper collapse still blocks. This is what lets the
    # system take these AT the local base instead of chasing them after they lift.
    ftv_premium_fade_fill_enabled: bool = True
    ftv_premium_fade_fill_max_drawdown_pct: float = -0.6

    # Multi-timeframe pre-test (1m/5m/15m/1h/4h) before execution
    execution_mtf_enabled: bool = True
    execution_mtf_use_v3_native: bool = True
    execution_mtf_1m_bars: int = 300
    execution_mtf_min_align: int = 3
    execution_mtf_block_htf_conflict: bool = True
    recent_win_window_seconds: int = 900
    recent_win_rank_bonus: float = 0.0
    calibration_block_min_losses: int = 5

    # Open setup book: 09:15–09:45 IST (master off — no shadow loop, guards, lanes, or fade waivers).
    open_setup_book_enabled: bool = False
    open_setup_start_hour: int = 9
    open_setup_start_minute: int = 15
    open_caution_until_hour: int = 9
    open_caution_until_minute: int = 45
    # First order clock — 09:45 IST (audit: avoid pre-09:45 chop losers); open setup book still 09:15–09:45 for radar only.
    entry_earliest_hour: int = 9
    entry_earliest_minute: int = 45
    # Last order clock — no new auto-trader entries (CE or PE) at/after 15:05 IST on the
    # NSE/BSE index session, so every leg has time to work before the 15:15 force-flat.
    # Commodity evening sessions are not affected.
    entry_latest_enabled: bool = True
    entry_latest_hour: int = 15
    entry_latest_minute: int = 5
    # Macro side check 09:25–09:45. Idle before 09:25 and after 09:45.
    # The cash-candle hold covers 09:15–09:45. First order at 09:15 with open-setup guards.
    open_side_confirmation_enabled: bool = False
    open_side_confirmation_start_hour: int = 9
    open_side_confirmation_start_minute: int = 25
    open_side_confirmation_min_minutes: float = 1.0
    open_side_confirmation_min_index_move_pct: float = 0.10
    open_side_confirmation_min_range_position: float = 0.6
    # 09:15–09:45. A call must still be holding the cash high. A put must still
    # be holding the low. First-lift and premium-rip waivers do not skip this.
    index_candle_rollover_block_enabled: bool = True
    index_candle_rollover_steps: int = 3
    index_candle_rollover_min_giveback_pct: float = 0.04
    index_candle_snapshot_cache_ttl_seconds: float = 180.0
    open_caution_min_explosion_score: int = 45
    open_caution_score_bonus: int = 0
    open_caution_min_rank_score: float = 55.0
    # 09:15–09:45 index open lanes (idle after open_caution_until — normal CE/PE book).
    open_index_lane_enabled: bool = False
    open_sensex_call_lane_enabled: bool = True
    open_sensex_put_lane_enabled: bool = True
    open_nifty_put_lane_enabled: bool = False
    open_index_lane_require_first_lift: bool = True
    # EXPLODING/ELITE open rip may stamp before ictFirstLift — still allow index-lane quality.
    open_index_lane_open_rip_first_lift_waiver_enabled: bool = True
    open_index_lane_min_elite_score: float = 90.0
    open_index_lane_max_local_base_pct: float = 15.0
    open_index_lane_allowed_setups_csv: str = "FTV,V"
    # 09:15–09:45: cold 1m premium momentum often reads as “fade” on base lifts — allow shallow retest.
    open_caution_premium_fade_fill_enabled: bool = False
    open_caution_premium_fade_max_drawdown_pct: float = -2.8
    open_caution_premium_fade_max_local_base_pct: float = 28.0
    open_caution_premium_fade_min_rank_score: float = 90.0
    open_caution_premium_fade_allow_grade_s: bool = True
    # 09:45–10:30 (default): open-rip continuation — same shallow MTF fade floor as open caution.
    post_open_setup_until_hour: int = 10
    post_open_setup_until_minute: int = 30
    post_open_setup_premium_fade_fill_enabled: bool = False
    # NIFTY lane opens for index-aligned side during 09:15–09:45 (bullish CE / bearish PE).
    open_nifty_call_lane_on_aligned_open_enabled: bool = True
    open_nifty_put_lane_on_aligned_open_enabled: bool = True
    open_index_lane_align_to_session_enabled: bool = True
    # 09:15–09:45: nearest weekly expiry → CE lane; same-week next index → PE lane
    # (SENSEX CE + NIFTY PE when SENSEX is #1; NIFTY CE + SENSEX PE when NIFTY is #1).
    open_session_expiry_lane_enabled: bool = False
    open_session_primary_ce_lane_enabled: bool = True
    open_session_secondary_pe_lane_enabled: bool = True
    # Midday PUT slide breakdown timing (enter on roll-off high, not bounce).
    pe_slide_breakdown_timing_enabled: bool = True
    pe_slide_breakdown_day_modes_csv: str = "CHOP + RALLY,CHOP DAY,CHOP (PRE-10),MOMENTUM RALLY"
    pe_slide_breakdown_min_slide_fraction: float = 0.45
    pe_slide_breakdown_min_pullback_pct_from_high: float = 0.22
    pe_slide_breakdown_bounce_max_mom5_pct: float = 0.05
    pe_slide_breakdown_min_bearish_mom5_pct: float = 0.03
    pe_slide_breakdown_near_miss_waive_enabled: bool = True
    pe_slide_at_base_max_local_base_pct: float = 22.0
    pe_slide_at_base_waive_mtf_premium_fade: bool = True
    # Midday CALL rally lift timing (base capture or rally-ready; block cold chase).
    ce_rally_lift_timing_enabled: bool = True
    ce_rally_lift_day_modes_csv: str = "CHOP + RALLY,CHOP DAY,CHOP (PRE-10),MOMENTUM RALLY"
    ce_rally_lift_min_rally_fraction: float = 0.45
    ce_rally_lift_min_lift_pct_from_low: float = 0.22
    ce_rally_lift_dump_trap_max_mom5_pct: float = -0.05
    ce_rally_lift_min_bullish_mom5_pct: float = 0.03
    ce_rally_at_base_max_local_base_pct: float = 22.0
    ce_rally_chase_max_local_base_pct: float = 10.0
    ce_rally_lift_near_miss_waive_enabled: bool = True
    ce_rally_at_base_waive_mtf_premium_fade: bool = True
    # NIFTY weekly/monthly expiry: 1m premium MTF is noisy after 10:30 — use shallow
    # retest floor (like open/post-open book) for ELITE/EXPLODING CE near base only.
    nifty_expiry_day_mtf_1m_fade_relief_enabled: bool = True
    nifty_expiry_day_mtf_1m_fade_call_only: bool = True
    nifty_expiry_day_mtf_1m_fade_floor_pct: float = -2.0
    nifty_expiry_day_mtf_1m_fade_max_local_base_pct: float = 22.0
    # Armed index/loss flip on NIFTY expiry — waiver near-miss/chase/exec fade near base (CE/PE).
    nifty_expiry_flip_capture_waiver_enabled: bool = True
    nifty_expiry_flip_capture_max_local_base_pct: float = 28.0
    nifty_expiry_flip_capture_max_chase_local_base_pct: float = 48.0
    nifty_expiry_flip_capture_elite_tiers_csv: str = "ELITE,EXPLODING"
    nifty_expiry_flip_capture_waive_exec_premium_fade: bool = True
    nifty_expiry_flip_capture_premium_fade_floor_pct: float = -2.8
    # Afternoon expiry: no shallow-fade waivers on side opposing dominant index trend (CE/PE).
    nifty_expiry_afternoon_opposite_fade_suppress_enabled: bool = True
    nifty_expiry_afternoon_opposite_fade_min_hour_ist: int = 11
    nifty_expiry_afternoon_opposite_fade_min_minute_ist: int = 45
    # 1m MTF fade relief on NIFTY expiry PUT when index slide unlock is armed (mirror of CE #924).
    nifty_expiry_day_mtf_1m_fade_put_slide_enabled: bool = True
    # Cheap OTM ₹18–80: allow only near-ATM when flip capture armed (not deep cheap strikes).
    nifty_expiry_flip_cheap_otm_near_atm_bypass_enabled: bool = True
    nifty_expiry_flip_cheap_otm_max_otm_steps: int = 1
    ce_cold_timing_chase_block_enabled: bool = False
    ce_cold_timing_max_local_base_pct: float = 10.0
    # Combined open setup (selector + pretrade + selective fade bypass).
    open_setup_guards_enabled: bool = False
    # Open setup shadow (#993) is not in this book; kept False so the frozen open policy pin aligns.
    open_setup_shadow_record_enabled: bool = False
    open_setup_shadow_pretrade_enabled: bool = False
    # When True, block PUT on bullish open / CALL on bearish open (not all PUTs).
    open_caution_side_align_index_enabled: bool = True
    # Open dump + V off session extreme: stamped pad lift may trade before cash open reclaims.
    open_caution_structural_side_align_waiver_enabled: bool = True
    open_caution_structural_waiver_rally_frac: float = 0.5
    open_caution_structural_waiver_min_range_position: float = 0.30
    open_caution_structural_waiver_near_extreme_pct: float = 0.15
    morning_exec_fade_two_bar_enabled: bool = True
    morning_exec_fade_strict_until_hour: int = 10
    morning_exec_fade_strict_until_minute: int = 30
    open_index_lane_structural_elite_waiver_enabled: bool = True
    open_index_lane_waiver_min_elite_score: float = 78.0
    open_index_lane_waiver_min_grade: str = "A"
    open_caution_chart_structure_reclaim_waiver_enabled: bool = True
    open_caution_chart_reclaim_earliest_hour: int = 9
    open_caution_chart_reclaim_earliest_minute: int = 25
    open_caution_call_reclaim_min_range_position: float = 0.60
    open_caution_put_reclaim_max_range_position: float = 0.40
    # Open side-align (spot vs cash open) ends 09:30; other open guards run until 09:45 (#ABC-A).
    open_caution_side_align_until_hour: int = 9
    open_caution_side_align_until_minute: int = 30
    open_caution_index_rally_side_align_waiver_enabled: bool = True
    open_caution_index_rally_waiver_frac: float = 0.35
    open_caution_structural_waiver_allow_exploding_tier: bool = True
    open_caution_structural_waiver_exploding_rank_floor: float = 72.0
    # Open PUT only when index rolls off session high, not blind bearish-open gap (#ABC-B).
    open_caution_open_put_requires_slide_off_high_enabled: bool = True
    open_caution_open_put_slide_waiver_frac: float = 0.35
    # Afternoon index slide leg — SENSEX PUT capture without global elite-90 choke (#ABC-C).
    index_slide_capture_lane_enabled: bool = True
    index_slide_capture_lane_start_hour: int = 10
    index_slide_capture_lane_start_minute: int = 30
    index_slide_capture_lane_min_elite_score: float = 78.0
    index_slide_capture_lane_symbols_csv: str = "SENSEX"
    index_slide_capture_lane_min_slide_frac: float = 0.35
    index_slide_capture_lane_rank_bonus: float = 22.0
    index_slide_capture_lane_ce_rank_penalty: float = 12.0
    # HUD: per-index dominant RALLY/SLIDE leg + flip (always-on narrative).
    index_session_narrative_enabled: bool = True
    # Selector: prefer ``alignedBookPicks`` on clear RALLY/SLIDE leg (index-first #676).
    index_aligned_book_selector_enabled: bool = True
    index_aligned_book_picks_limit: int = 5
    index_aligned_book_near_base_max_pct: float = 28.0
    index_aligned_book_on_pick_bonus: float = 32.0
    index_aligned_book_top_pick_extra: float = 14.0
    index_aligned_book_near_base_extra: float = 10.0
    index_aligned_book_off_pick_penalty: float = 140.0
    index_aligned_book_chase_penalty: float = 25.0
    # Rank-only preference: do not stack a hard disqualify (direction-lock style).
    index_aligned_book_hard_require_enabled: bool = False
    index_aligned_book_disqualify_penalty: float = 120.0
    index_aligned_book_elite_score_gap_bypass: float = 55.0
    # Index leg may flip when both rally/slide arms are live — penalize wrong-side chase.
    index_imminent_flip_enabled: bool = True
    index_imminent_flip_thin_margin_pts: float = 25.0
    index_imminent_flip_mom5_threshold: float = 0.02
    index_imminent_flip_velocity_3s: float = 0.015
    index_imminent_flip_aligned_bonus: float = 6.0
    index_imminent_flip_imminent_aligned_bonus: float = 4.0
    index_imminent_flip_wrong_side_watch_penalty: float = 40.0
    index_imminent_flip_wrong_side_imminent_penalty: float = 75.0
    index_imminent_flip_wrong_side_contested_penalty: float = 55.0
    index_flip_participation_enabled: bool = True
    index_flip_participation_min_votes: int = 2
    index_flip_participation_min_confidence: float = 0.5
    index_flip_participation_imminent_confidence: float = 0.65
    index_flip_participation_pcr_high: float = 1.12
    index_flip_participation_pcr_low: float = 0.88
    index_flip_participation_book_score_gap: float = 15.0
    index_flip_participation_book_vel_gap: float = 0.04
    index_flip_participation_orderflow_delta_min: float = 25.0
    index_flip_participation_aligned_bonus: float = 5.0
    # Session-low V rip: participation-led flip lowers elite floor before 15% local-base proof.
    index_flip_session_low_capture_enabled: bool = True
    index_flip_session_low_min_off_low_pct: float = 4.0
    index_flip_session_low_max_off_low_pct: float = 22.0
    index_flip_session_low_min_velocity_3s: float = 1.2
    index_flip_session_low_min_velocity_9s: float = 2.0
    index_flip_session_low_min_volume_surge: float = 1.8
    index_flip_session_low_min_participation_confidence: float = 0.5
    index_flip_session_low_elite_score_floor: float = 82.0
    index_flip_session_low_elite_score_blend: float = 80.0
    index_flip_opposing_side_rank_penalty_enabled: bool = True
    index_flip_opposing_side_rank_penalty: float = 18.0
    explosion_tier_elite_score_floor: float = 58.0
    explosion_tier_exploding_score_floor: float = 50.0
    explosion_tier_building_score_floor: float = 42.0
    open_caution_block_puts_enabled: bool = False
    open_caution_non_lane_index_blocked: bool = True
    # Expiry lanes may CE only the nearest index; aligned CALL/PUT on the other index still trades.
    open_caution_aligned_side_lane_waiver_enabled: bool = True
    open_aligned_side_rank_bonus: float = 40.0
    open_counter_trend_side_rank_penalty: float = 45.0
    open_caution_itm_band_enabled: bool = True
    open_caution_sensex_call_max_itm_points: float = 800.0
    open_caution_sensex_put_max_itm_points: float = 800.0
    open_caution_nifty_put_max_itm_points: float = 400.0
    open_caution_default_max_itm_points: float = 800.0
    open_caution_deep_itm_rank_bonus_enabled: bool = True
    open_caution_deep_itm_rank_bonus: float = 20.0
    # Drop expiry OTM at selector (same rule as auto_trader) — avoids SELECTED→ORDER_REJECT spam.
    selector_expiry_otm_prefilter_enabled: bool = True
    # Expiry SENSEX/BANKNIFTY OTM block — waive for stamped open first-lift at the pad.
    best_trade_expiry_otm_open_first_lift_waive_enabled: bool = True
    # After EOD confirms open (09:15–09:45) + normal post-open (09:45–15:45), set session date YYYY-MM-DD IST.
    # HUD ``openSetupPolicy.readyForLiveSessionBooks`` requires this + frozen open defaults aligned.
    open_setup_policy_confirmed_session: str = ""
    primary_window_start_hour: int = 10
    primary_window_start_minute: int = 0

    # Chop-day guardrails (Jun 25 playbook for RANGE_BOUND / NEUTRAL days)
    chop_day_guards_enabled: bool = True
    # When False, skip loss-streak / large-loss session pauses — keep scanning entries all day.
    session_loss_pause_enabled: bool = False
    # Manual /api/execution/stop must not halt entries; only auto_trading_enabled controls the loop.
    execution_stop_endpoint_pauses_entries: bool = False
    neutral_breadth_min_score: float = 60.0
    neutral_breadth_explosion_min_score: float = 55.0
    sensex_rank_bonus: float = 10.0
    nifty_rank_penalty_chop: float = 5.0
    # Daily loss stop: pct of sizing capital (default 25% of sizing book, ₹20k → ₹5k).
    # Fixed INR used only when daily_loss_stop_capital_pct <= 0. Halts new entries,
    # not a loss target.
    daily_loss_stop_capital_pct: float = 0.25
    daily_loss_stop_inr: float = 0.0
    daily_max_trades_chop: int = 3
    daily_max_trades_pre10_chop: int = 3
    daily_max_trades_chop_rally: int = 10
    pre10_chop_min_rank_score: float = 60.0
    # Pause after 2 losses — Jul20 burned 6 before the old 3-loss pause helped.
    loss_streak_pause_count: int = 2
    loss_streak_pause_seconds: int = 1200
    session_large_loss_pause_inr: float = 8_000.0
    session_large_loss_pause_seconds: int = 900
    # Lift large-loss pause for ELITE/EXPLODING top moments — all sessions, day-type aware.
    session_large_loss_pause_bypass_enabled: bool = True
    session_large_loss_pause_bypass_block_modes_csv: str = "EXPIRY WORST"
    session_large_loss_pause_chop_min_score: float = 95.0
    session_large_loss_pause_chop_tiers_csv: str = "ELITE"
    # Jul23: loss_streak_pause blanked 13:57–14:18 while SENSEX 76400 PE went ELITE.
    loss_streak_elite_bypass_enabled: bool = True
    loss_streak_elite_bypass_min_score: float = 90.0
    loss_streak_elite_bypass_min_chart_confidence: float = 56.9
    loss_streak_elite_bypass_tiers_csv: str = "ELITE,EXPLODING"
    loss_streak_elite_bypass_min_move_pct: float = 28.0
    loss_streak_elite_bypass_max_move_pct: float = 55.0
    chop_lots_high: int = 40
    chop_lots_mid: int = 20
    chop_lots_min_rank: float = 48.0
    chop_lots_high_min_rank: float = 55.0
    momentum_bypass_velocity_pct: float = 2.5
    momentum_bypass_volume_surge: float = 1.4
    momentum_bypass_explosion_score: float = 48.0
    momentum_rally_start_hour: int = 10
    momentum_rally_start_minute: int = 0
    momentum_rally_end_hour: int = 15
    momentum_rally_end_minute: int = 30
    morning_premium_capture_enabled: bool = True
    morning_capture_start_hour: int = 9
    morning_capture_start_minute: int = 15
    morning_capture_end_hour: int = 11
    morning_capture_end_minute: int = 45
    morning_capture_min_rank_score: float = 48.0
    morning_capture_building_min_score: float = 38.0
    morning_capture_min_velocity_3s: float = 2.0
    morning_capture_min_velocity_9s: float = 2.8
    morning_capture_building_min_velocity_3s: float = 2.0
    morning_capture_min_vol_surge: float = 1.3
    morning_capture_skip_chart_on_extreme_velocity: bool = True
    morning_capture_extreme_velocity_3s: float = 3.0
    morning_capture_extreme_velocity_9s: float = 4.0
    premium_led_counter_breadth_enabled: bool = True
    premium_led_min_velocity_3s: float = 2.8
    premium_led_min_velocity_9s: float = 3.5
    premium_led_min_explosion_score: float = 42.0
    premium_led_counter_breadth_min_score: float = 90.0
    premium_led_elite_counter_min_score: float = 90.0
    premium_led_explosion_bypass_enabled: bool = True
    # Open premium explosion aligns with open setup (09:15–09:45). Mid-rip still gated by lanes + first lift.
    explosion_open_entry_enabled: bool = True
    explosion_entry_earliest_hour: int = 9
    explosion_entry_earliest_minute: int = 45
    # Open premium explosion — NIFTY PE 60→160 style gap rips at 9:15
    open_premium_explosion_enabled: bool = True
    open_premium_min_move_pct: float = 25.0
    open_premium_chart_bypass_move_pct: float = 20.0
    open_premium_bypass_min_score: float = 35.0
    open_premium_relax_velocity_3s: float = 1.8
    open_premium_relax_velocity_9s: float = 2.5
    explosion_open_scan_interval_ms: int = 600
    # 9:15 expiry open — NIFTY 22800 PE ₹10–15 → vertical (Sep 28 gap class)
    expiry_open_cheap_premium_min_inr: float = 10.0
    expiry_open_shallow_otm_trough_enabled: bool = False
    # Non-expiry 9:15–9:45 shallow OTM off session low (Sep29 open PUT slide class).
    open_premium_shallow_otm_all_sessions_enabled: bool = False
    near_base_session_capture_enabled: bool = False
    near_base_cheap_otm_ftv_waives_atm_itm: bool = False
    near_base_session_capture_max_local_pct: float = 28.0
    near_base_index_rally_ftv_waives_timing: bool = True
    expiry_open_premium_relax_move_pct: float = 15.0
    expiry_open_cheap_rip_min_peak_pct: float = 15.0

    # Afternoon premium capture — 11:45–13:45 consolidation breakouts (e.g. NIFTY 24250 PE 1pm rip)
    afternoon_premium_capture_enabled: bool = True
    afternoon_capture_min_rank_score: float = 46.0
    afternoon_capture_building_min_score: float = 35.0
    afternoon_capture_min_velocity_3s: float = 1.2
    afternoon_capture_min_velocity_9s: float = 1.8
    afternoon_capture_building_min_velocity_3s: float = 1.0
    afternoon_capture_min_vol_surge: float = 1.4
    afternoon_capture_consolidation_vol_surge: float = 1.5
    afternoon_capture_consolidation_velocity_9s: float = 1.2
    afternoon_capture_skip_chart_on_volume: bool = True
    afternoon_capture_chart_bypass_vol_surge: float = 1.5
    afternoon_capture_chart_bypass_velocity_9s: float = 1.2
    afternoon_capture_bearish_min_score: float = 42.0
    afternoon_capture_dominant_velocity_min: float = 1.6
    afternoon_capture_dominant_velocity_ratio: float = 1.4
    afternoon_capture_exit_target_points: float = 18.0
    afternoon_capture_exit_stop_points: float = 4.0
    afternoon_capture_exit_trail_arm_points: float = 6.0
    afternoon_capture_exit_max_hold_seconds: int = 480
    afternoon_capture_exit_trail_keep_ratio: float = 0.55
    # Book when peak profit halves (peak ₹121 → exit ~₹111 on a ₹100 entry).
    afternoon_capture_peak_halve_lock_enabled: bool = True
    afternoon_capture_peak_halve_min_best_points: float = 10.0
    afternoon_capture_peak_halve_giveback_ratio: float = 0.50
    afternoon_capture_peak_halve_min_remain_points: float = 1.0
    # Aug28 SENSEX 77300/77200 — halve-lock fired ~16s after entry on a +12pt spike
    # while projectedMaxTp was 800+. Stage-ladder runners need time to expand.
    afternoon_capture_peak_halve_min_hold_seconds: int = 120
    afternoon_capture_peak_halve_skip_stage_ladder_min_projected_tp: float = 80.0
    # Do not tighten afternoon trail arm onto stage-ladder trades (6pt arm clips rips).
    afternoon_capture_skip_exit_tighten_on_stage_ladder: bool = True
    # Stage-ladder / peak-keep exits need a minimum hold — avoid 15s scratch on noise.
    explosion_stage_trail_min_hold_seconds: float = 180.0

    # All-day explosive capture — 9:20–15:30 session rips (e.g. NIFTY 23850 PE 14:00 +1360%)
    all_day_explosion_capture_enabled: bool = True
    all_day_explosion_start_hour: int = 9
    all_day_explosion_start_minute: int = 20
    all_day_explosion_end_hour: int = 15
    all_day_explosion_end_minute: int = 30
    all_day_explosion_min_score: float = 38.0
    all_day_explosion_session_move_min_pct: float = 40.0
    all_day_explosion_extreme_move_min_pct: float = 80.0
    # ELITE +100% / 150%+ rips — ALL-IN bypass (AI report → trade).
    # NOTE: these move floors sit ABOVE the extended-chase ceiling
    # (extreme_all_in_bypass_max_move_pct = 55%), so the ALL-IN gate-skip in
    # is_extreme_explosion_all_in_bypass is intentionally inert — a +100% move is a
    # late chase, not an entry. Genuine early rips are captured by high-conviction
    # sizing + the expiry elite-top bypass. elite_move_min is still used by
    # adaptive_exits (mega-move exit behavior), so it is kept, not removed.
    extreme_explosion_all_in_enabled: bool = True
    extreme_explosion_elite_move_min_pct: float = 100.0
    extreme_explosion_all_in_move_min_pct: float = 150.0
    extreme_explosion_all_in_min_score: float = 35.0
    extreme_all_in_max_otm_steps: int = 3
    extreme_explosion_hold_min_best_points: float = 8.0
    expiry_evening_all_in_explosion_bypass: bool = True
    all_day_explosion_building_min_velocity_3s: float = 2.0
    all_day_explosion_min_velocity_9s: float = 2.5
    all_day_explosion_chart_bypass_move_pct: float = 50.0
    all_day_explosion_dominant_min_score: float = 40.0
    # Peak-move bypass — faded vertical rips (velocity cooled, session peak still huge)
    peak_move_explosion_bypass_enabled: bool = True
    peak_move_explosion_min_pct: float = 35.0
    peak_move_explosion_min_tier: str = "ELITE"
    peak_move_explosion_score_floor: float = 38.0
    peak_move_explosion_score_boost_per_pct: float = 0.12
    # Session-open baseline — use intraday low when first tick arrived mid-rip
    session_open_use_intraday_low: bool = True
    session_open_low_backfill_pct: float = 5.0
    # Ignore illiquid micro-ticks as open/low baseline (Jul30 fake +8873% from ~₹0.28).
    # Real V-bottoms print ≥ this; junk prints do not.
    session_move_min_baseline_premium: float = 5.0
    # Moves above this without a real local/off-low base are treated as untrustworthy
    # mega-rip artifacts (radar noise), not elite moments.
    session_move_max_credible_pct: float = 500.0
    # Open-gap ITM CE/PE — seed baseline from option prev-close so gap rips
    # (Jul29 SENSEX 77500 CE 90→270, NIFTY 24200 CE 75→150) register as ELITE,
    # not as a flat ~+8% from the first mid-spike LTP sample.
    open_gap_prev_close_baseline_enabled: bool = True
    open_gap_baseline_min_gap_pct: float = 15.0
    # Seed session low/peak from option-chain day OHLC — catches V-bottoms missed
    # between sparse LTP polls (Aug12 SENSEX 77800 PE ~120 trough / ~238 peak).
    session_day_ohlc_extremes_enabled: bool = True
    session_day_ohlc_max_dev_mult: float = 8.0
    # Dec 23 SENSEX 83000 CE: OTM strikes are skipped by the entry scan, so a strike that
    # ran while OTM joined with its session low at the join price (₹230, not the ₹114
    # day low) — a +127% chase read as a fresh +12% base and was bought at the day high
    # (−₹2,436). Remember skipped strikes' observed day low/high (CE and PE alike).
    # ON since Dec 31 (owner: "Turn it on" / "Don't switch it off") - do not switch this off
    # without the owner's explicit yes. It was off from Dec 23 night: a whole-chain replay of
    # 57 real trades had it newly blocking 19 (15 winners, net +Rs 121.2k, nearly all in Nov;
    # Dec 5 trades -Rs 6.4k). Dec 31 showed the cost of off: NIFTY 25350 CE ran 48 -> 118 in an
    # hour, joined the scan late and read as +6.7% off a 110 "low"; bought at 118.4 near the
    # top, planned stop, -Rs 1,589. With it on the trough chase check (>=50% off the
    # post-09:20 low) sees the real run. CE and PE alike.
    explosion_track_unscanned_day_extremes_enabled: bool = True
    # Only use snap.topExplosion's ICT base for the traded contract itself — never
    # another strike's base (Dec 23: 83000 CE @259 stamped base ₹564.8 from the top alert).
    top_alert_base_same_contract_only: bool = True
    # Mid-session restart: rebuild each contract's session open/low/peak from today's
    # premium tape. Without it a restart forgets the morning (Dec 9 13:53 restart:
    # SENSEX 84400 CE peak 735.65 -> 333, offLow 6.7% -> 0.2%, false session post-peak
    # chase block at 14:09). Only restores what the process already saw; never raises
    # a low/open or lowers a peak. Timeout bounds startup on oversized tapes.
    session_extremes_restore_on_startup_enabled: bool = True
    session_extremes_restore_timeout_seconds: float = 30.0
    # Late start: the tape (and so the restore above) only holds what the process saw.
    # Dec 29 the server came up at 12:16: every option's open/low/peak began at 12:17
    # (the chain carries no day OHLC), so NIFTY 25200 CE — ₹190 → ₹250 at 09:50 → ₹25 —
    # read "open +66%" and its bounce was rejected as a mid-rip coil. Once a day, when
    # today's tape starts after 09:15 + min gap, fetch 1m candles for the chain's legs
    # (nearest the money first, CE and PE alike) and merge the missed morning: only
    # minutes the strike sat inside the entry scan count (#1133 late-join kept), open =
    # first such minute, low/peak merge-only. Background task; never blocks the loop.
    session_gap_candle_backfill_enabled: bool = True
    session_gap_candle_backfill_min_gap_minutes: float = 5.0
    # One request at a time + pause: all Upstox REST shares one throttle and a 429 pauses
    # orders too. 40 legs/symbol = ±10 strikes CE+PE; ~90 calls ≈ 40 s in the background.
    session_gap_candle_backfill_max_contracts_per_symbol: int = 40
    session_gap_candle_backfill_pause_seconds: float = 0.25
    session_gap_candle_backfill_timeout_seconds: float = 120.0
    # Mid-session restart: replay today's persisted trades through the close/entry brake
    # recorders (symbol/strike/opposite-side/explosion-stop cooldowns, per-strike daily cap,
    # last-traded side, daily profit peak/stage) at their real timestamps. Without it a
    # restart silently loosened every brake. Re-arms only; never relaxes a brake.
    session_brakes_restore_on_startup_enabled: bool = True
    # Expiry trough first-tick scan — detect V-lift off chain day-low before velocity
    # history builds (Aug26 SENSEX 77800 PE: ₹95 trough, lift to ₹100+ at 10:00 but
    # radar waited until 10:55 ELITE @ ₹153 because open_move floor was 25%).
    expiry_trough_scan_enabled: bool = True
    expiry_trough_first_tick_min_off_low_pct: float = 3.0
    expiry_trough_first_tick_max_off_low_pct: float = 35.0
    expiry_trough_first_tick_min_score_boost: float = 10.0
    # WS path: detect vertical off local run window when first-tick trough disabled (hist >= 2).
    expiry_trough_recent_run_scan_enabled: bool = True
    # Expiry fast vertical burst — live mid-rip detect off recent window (Sep15 23350 PE).
    expiry_fast_vertical_burst_enabled: bool = True
    expiry_fast_vertical_burst_lookback_seconds: float = 180.0
    expiry_fast_vertical_burst_min_run_pct: float = 28.0
    expiry_fast_vertical_burst_min_off_extreme_pct: float = 3.0
    expiry_fast_vertical_burst_max_off_extreme_pct: float = 50.0
    expiry_fast_vertical_burst_max_hist_len: int = 12
    expiry_fast_vertical_burst_min_volume: float = 15000.0
    expiry_fast_vertical_burst_volume_bypass_run_pct: float = 45.0
    expiry_fast_vertical_burst_halt_bypass_enabled: bool = True
    expiry_put_slide_fast_vertical_bypass_enabled: bool = True
    expiry_call_rally_fast_vertical_bypass_enabled: bool = True
    # Breadth-aligned ELITE/EXPLODING open-gap: bypass stale 5m MTF oppose.
    open_gap_elite_mtf_bypass_enabled: bool = True
    open_gap_elite_mtf_min_move_pct: float = 40.0
    # Pre-10 chop: never block ELITE; allow EXPLODING open-gaps ≥ this move.
    open_gap_chop_elite_bypass_enabled: bool = False
    # Near-expiry (today/tomorrow): allow breadth-aligned ELITE/EXPLODING on the
    # expiry symbol itself — don't force alternate-index routing.
    open_gap_near_expiry_symbol_allow_enabled: bool = True
    # Velocity-at-peak scoring — retain spike velocity after fade
    velocity_peak_score_boost_enabled: bool = True
    velocity_peak_min_3s: float = 2.5
    velocity_peak_score_floor: float = 42.0
    velocity_peak_decay_seconds: int = 180
    velocity_peak_score_blend: float = 0.55
    # Vertical rip bypass — catch premium-led explosions vs stale chart/breadth/MTF
    vertical_rip_bypass_enabled: bool = True
    vertical_rip_bypass_min_peak_pct: float = 30.0
    vertical_rip_bypass_min_tier: str = "EXPLODING"
    vertical_rip_bypass_min_score: float = 38.0
    vertical_rip_bypass_min_peak_velocity_3s: float = 2.0
    vertical_rip_bypass_min_volume_surge: float = 3.0
    vertical_rip_hard_breadth_bypass_enabled: bool = True
    vertical_rip_mtf_bypass_enabled: bool = True
    # Volume-spike baseline — flat-then-vertical rips under-report peak move
    volume_spike_baseline_enabled: bool = True
    volume_spike_baseline_min_surge: float = 3.5
    spike_velocity_baseline_min_pct: float = 12.0
    # Cheap PE/CE bases (SENSEX ~12, NIFTY ~25–40) must be tradeable at first break.
    # Keep cheap-rip floor at the main band min so ≥₹18 always holds.
    explosion_cheap_rip_min_premium_inr: float = 18.0
    explosion_cheap_rip_min_peak_pct: float = 25.0
    # Open window only — sub-₹18 trough lifts still enter radar (symmetric CE/PE).
    explosion_open_cheap_rip_min_premium_inr: float = 18.0

    runner_trail_keep_ratio: float = 0.38
    runner_micro_giveback_points: float = 4.0
    runner_min_best_points: float = 5.0

    # Option premium (LTP) band for entries and scanners
    min_option_premium_inr: float = 18.0
    max_option_premium_inr: float = 350.0
    explosion_max_premium_inr: float = 350.0
    explosion_ict_max_premium_inr: float = 350.0
    # SENSEX ITM LTPs on expiry often ₹300–650 — keep NIFTY cap separate.
    sensex_min_option_premium_inr: float = 18.0
    sensex_max_option_premium_inr: float = 650.0

    # Jun 25 profile — hold winners longer for 2.5+ profit factor
    enhanced_micro_target_points: float = 4.0
    enhanced_velocity_threshold: float = 1.2
    enhanced_tqs_entry: int = 50
    runner_alignment_override_score: int = 82
    rapid_scalp_mode_enabled: bool = False
    quick_sideways_enabled: bool = False
    quick_sideways_min_rank_score: float = 58.0
    quick_sideways_min_velocity_pct: float = 0.5
    quick_sideways_chop_min_velocity_pct: float = 0.22
    quick_sideways_chop_pick_momentum_pct: float = 0.02
    quick_sideways_scan_watchlist: bool = True
    quick_sideways_strike_scan_radius: int = 250
    quick_sideways_allow_bearish_chop: bool = True
    quick_sideways_min_tqs: int = 35
    quick_sideways_target_points: float = 3.0
    quick_sideways_stop_points: float = 2.0
    quick_sideways_micro_target_points: float = 2.0
    quick_sideways_micro_giveback_points: float = 1.5
    quick_sideways_max_hold_seconds: int = 120
    quick_sideways_no_progress_seconds: int = 75
    quick_sideways_min_seconds_between_entries: int = 120
    quick_sideways_stop_adaptive_enabled: bool = True
    quick_sideways_stop_premium_lt_60: float = 2.0
    quick_sideways_stop_premium_60_90: float = 2.5
    quick_sideways_stop_premium_90_130: float = 3.0
    quick_sideways_stop_premium_gt_130: float = 3.5
    quick_sideways_min_stop_hold_seconds: int = 30
    quick_sideways_instrument_cooldown_seconds: int = 300
    quick_sideways_high_premium_threshold_inr: float = 90.0
    quick_sideways_high_premium_lot_cap: int = 10
    quick_sideways_preferred_premium_min: float = 30.0
    quick_sideways_preferred_premium_max: float = 80.0
    quick_sideways_high_premium_penalty_start: float = 90.0
    quick_sideways_chop_early_lock_points: float = 1.5
    quick_sideways_chop_early_giveback_points: float = 0.75
    sure_shot_mode_enabled: bool = False
    sure_shot_min_symbol_tqs: int = 40
    sure_shot_min_rank_score: float = 48.0
    sure_shot_scalp_min_score: int = 55
    # Jul17 logic: 0 = capital-derived max (14–20 lot ITM runners). First-green lot
    # cap (size_until_first_green) still guards never-green oversize.
    scalp_max_lots: int = 0
    scalp_target_points: float = 12.0  # unused — session targets in simple_profit
    # Jul17 logic: best-only OFF — Jul17 winners used enhanced TQS/velocity gates only.
    # (Jul27 clamps remain available via env if churn returns.)
    scalp_best_only_enabled: bool = False
    scalp_best_min_rank_score: float = 84.0
    scalp_best_min_chart_confidence: float = 68.0
    scalp_best_require_breadth_aligned: bool = True
    scalp_best_require_chart_aligned: bool = True
    scalp_best_atm_itm_only: bool = True
    scalp_best_min_velocity_pct: float = 1.0
    # Jul17: do not defer scalp when an explosion is also on radar — selector picks best.
    scalp_best_defer_to_explosion: bool = False
    scalp_local_base_enabled: bool = True
    scalp_local_base_min_rank_score: float = 80.0
    scalp_local_base_min_chart_confidence: float = 62.0
    scalp_local_base_min_velocity_pct: float = 0.8
    scalp_local_base_max_otm_steps: int = 3
    bullish_hold_enabled: bool = True
    bullish_hold_trail_keep_ratio: float = 0.48
    bullish_hold_max_hold_multiplier: float = 1.6
    scalp_micro_lock_min_best_points: float = 4.5
    scalp_min_hold_before_micro_lock_seconds: int = 90
    midday_chop_block_scalps: bool = True
    midday_chop_start_hour: int = 11
    midday_chop_start_minute: int = 30
    midday_chop_end_hour: int = 13
    midday_chop_end_minute: int = 30
    adaptive_target_enabled: bool = True
    tick_fusion_enabled: bool = True  # multi-timeframe momentum fusion

    # Capital / risk — ranked FTV allocation keeps cash reserved and fills the
    # strongest approved contracts first instead of spending the whole book on one leg.
    fallback_capital_inr: float = 200_000
    max_sizing_capital_inr: float = 200_000
    # Until capital book exceeds the threshold, only trade symbols in the below-INR CSV (₹35k → SENSEX only).
    capital_tier_entry_symbols_enabled: bool = False
    capital_tier_nifty_min_inr: float = 200_000
    capital_tier_symbols_below_inr_csv: str = "SENSEX"
    # Below ₹2L: default SENSEX-only — add NIFTY when no SENSEX explosion alert is in premium band.
    capital_tier_nifty_oob_fallback_enabled: bool = False
    per_trade_capital_pct: float = 0.85
    ftv_ranked_allocation_enabled: bool = True
    ftv_allocation_weights_csv: str = "0.60,0.25,0.10"
    ftv_allocation_remaining_pct: float = 0.90
    ftv_allocation_cash_reserve_pct: float = 0.0
    ftv_allocation_max_positions: int = 3
    ftv_allocation_max_same_side: int = 2
    ftv_allocation_require_ftv: bool = True
    # Rank-1 sleeve: when 90% budget cannot afford 1 lot but remaining margin can,
    # deploy full remaining for that entry (Aug26 ftv_allocation_below_one_lot @ ₹573).
    ftv_allocation_rank_one_min_one_lot_enabled: bool = True
    # Pad-lane / FTV-direct / full-sleeve rank-1 uses 100% of remaining, not 90%.
    ftv_allocation_full_remaining_on_full_sleeve_enabled: bool = True
    # Final-policy-authorized rank-1 ELITE/EXPLODING entries keep every
    # cash-affordable sleeve lot instead of being reduced by the standard SL budget.
    top_rank_first_lift_full_budget_lots_enabled: bool = True
    # Rank-1 / full-budget sleeves use wide structural SL + max lots — do not pre-reject
    # on max_risk_per_trade_inr (Sep 4 NIFTY CALL BUILDING score 265 @ per_trade_risk_exceeded).
    top_score_per_trade_risk_bypass_enabled: bool = True
    top_score_per_trade_risk_bypass_min_score: float = 80.0
    # BULLISH / MOMENTUM RALLY + ELITE/HIGH — lower first-lift and immature-base floors.
    bullish_day_floor_relief_enabled: bool = True
    bullish_day_extra_rank_relief: float = 6.0
    bullish_day_structured_min_move_pct: float = 8.0
    bullish_day_first_lift_min_score: float = 45.0
    bullish_day_first_lift_min_quality: float = 50.0
    bullish_day_immature_local_base_min_move_pct: float = 8.0
    bullish_day_structure_bypass_min_score: float = 55.0
    bullish_day_structure_bypass_min_base_move_pct: float = 2.0
    bullish_day_structure_bypass_tiers_csv: str = "ELITE,EXPLODING"
    aggressive_lot_sizing: bool = True
    aggressive_min_tqs: int = 50
    aggressive_min_explosion_score: int = 38
    explosion_confirmed_min_score: int = 45
    explosion_max_lots: int = 0  # 0 = capital-derived max on 85% per trade
    aggressive_min_swing_confidence: int = 65
    aggressive_max_open_scalps: int = 1
    max_lots_per_trade: int = 0  # 0 = no hard cap; size from 85% capital only
    min_lots_per_trade: int = 1
    max_risk_per_trade_inr: float = 4_000
    min_per_trade_risk_inr: float = 3_000
    per_trade_risk_pct: float = 0.95
    max_exposure_pct: float = 0.95
    position_sl_cap_pct: float = 0.08
    position_tp_target_pct: float = 0.12
    # Never let the position-tuned target land below the stop (budget-cap SL could exceed
    # the target floor → inverted R:R). Guarantee target >= stop x this ratio.
    position_min_risk_reward: float = 1.2
    emergency_stop_enabled: bool = False
    emergency_stop_inr: float = 20_000
    emergency_stop_scale_with_position: bool = False
    # Risk guardrails (Aug6 SENSEX 78800 PE: never-green ELITE, 27 lots, ran to −37pt =
    # −₹20k; Jul30 90-lot ELITE = −₹86k). Three bounded, always-on protections:
    # 1) Never-green cut — a trade that printed NO green and is down past a tight floor is
    #    directionally wrong; cut faster than the full adaptive stop.
    explosion_never_green_stop_enabled: bool = False
    explosion_never_green_min_green_points: float = 0.5
    explosion_never_green_stop_points: float = 4.0
    explosion_never_green_stop_pct: float = 8.0
    explosion_never_green_min_hold_seconds: int = 10
    # Never-green hard stop. The 600s elite hold still defers the plain adaptive
    # stop; this one is not deferred. Fires only when the leg never printed green
    # and the loss has reached the adaptive stop. #757 keeps the wait at 300s so a
    # dip that later goes green (Oct 1 SENSEX 71600 PE) is not cut at 5s.
    never_green_hard_stop_enabled: bool = True
    never_green_hard_stop_max_best_pct: float = 2.0
    never_green_hard_stop_min_hold_seconds: float = 300.0
    # 0–1 DTE: exit at planned stop without 300–900s elite/executed min-hold defer
    # (Nov25/26 SENSEX: 40pt plan became 52–115pt while clock waited).
    near_expiry_price_stop_enabled: bool = True
    near_expiry_price_stop_max_dte_days: int = 1
    near_expiry_price_stop_min_hold_seconds: float = 15.0
    near_expiry_price_stop_breach_ratio: float = 1.0
    # Scratch a launch that immediately loses both price and velocity confirmation.
    # Wait ≥1m before scratch; premium fading + no bullish tape (long CE/PE).
    explosion_failed_launch_exit_enabled: bool = False
    explosion_failed_launch_min_hold_seconds: int = 60
    explosion_failed_launch_max_hold_seconds: int = 180
    explosion_failed_launch_max_best_points: float = 4.0
    explosion_failed_launch_min_loss_points: float = 2.5
    explosion_failed_launch_max_velocity_3s: float = -0.5
    explosion_failed_launch_allow_with_sl_only: bool = True
    explosion_failed_launch_premium_direction_gate_enabled: bool = True
    explosion_failed_launch_min_premium_momentum_5_pct: float = 0.0
    # Same-chain cooldown after a failed launch / never-green chop spike.
    explosion_failed_launch_reentry_block_enabled: bool = True
    explosion_failed_launch_reentry_cooldown_seconds: int = 1800
    # Block ATM±N adjacent strikes (1 = exact + one step each side).
    explosion_failed_launch_reentry_strike_steps: int = 1
    # Exit reasons that arm the cooldown (never-green hard cut often lacks v3<0).
    # adaptive_stop_loss counts only when best ≤ explosion_failed_launch_max_best_points.
    explosion_failed_launch_reentry_exit_reasons_csv: str = (
        "explosion_failed_launch,explosion_never_green_stop,adaptive_stop_loss"
    )
    # Same symbol+side cooldown after a red close that had a material peak (trail giveback).
    peak_fade_same_side_reentry_enabled: bool = True
    peak_fade_same_side_reentry_min_peak_points: float = 30.0
    peak_fade_same_side_reentry_cooldown_seconds: int = 900
    # Session-wide same-side cooldown after any explosion loss (any symbol).
    # Sep 2: SENSEX PE loss → NIFTY PE 6m later (−₹15k). Aug 28 afternoon cross-index
    # PE (+89m) stays allowed. CE/PE symmetric.
    session_same_side_loss_reentry_enabled: bool = True
    session_same_side_loss_reentry_cooldown_seconds: int = 900
    # After hard cooldown, same-side entries still need grade S until this window ends.
    session_same_side_loss_reentry_elevated_bar_seconds: int = 3600
    session_same_side_loss_reentry_elevated_min_grade: str = "S"
    # Re-entry ML gate — Aug28 winners ~56% ML, 24050 losses ~41-43%.
    explosion_reentry_ml_win_prob_gate_enabled: bool = True
    explosion_reentry_ml_win_prob_min: float = 0.52
    explosion_reentry_ml_win_prob_same_strike_min: float = 0.55
    # 2) Legacy INR exit caps — disabled (0). Exits use structural/point SL only.
    explosion_per_trade_max_loss_inr: float = 0.0
    explosion_exceptional_per_trade_max_loss_inr: float = 0.0
    # Index-confirmed near-base FTV size-up: a genuine index thrust (drift/burst/index
    # helpers) at a near-base ELITE/EXPLODING lift is NOT a premium-only fake trap, so it
    # may keep its elevated (~2x) size even on a chop day (lifts the fake-trap chop cap).
    # Exits use structural/point SL — no per-trade INR clip.
    index_confirmed_ftv_size_up_enabled: bool = True
    index_confirmed_ftv_max_base_rel_pct: float = 20.0
    index_confirmed_ftv_per_trade_max_loss_inr: float = 0.0
    # ELITE full-lot + ride-to-max-TP: index-confirmed ELITE FTV deploys the full per-trade
    # capital budget (~₹1.8L = 90% of ₹2L) and holds to max TP. Do NOT shrink lots to a tiny
    # ₹10k/8pt risk envelope — that caps size at ~half capital and stop-outs the runner on a
    # normal base shakeout before the vertical. Structural SL is widened (% of premium); the
    # ₹20k/day stop remains the session backstop. Per-trade INR clip is off by default (0)
    # so a wide point SL can breathe without an early rupee kill.
    elite_full_lot_enabled: bool = True
    elite_full_lot_requires_index_confirm: bool = True
    elite_full_lot_use_full_capital: bool = True
    # 0 = disabled (prefer point SL + daily loss stop). Set >0 only for a hard INR clip.
    elite_full_lot_risk_inr: float = 0.0
    # Legacy risk-budget sizing only when elite_full_lot_use_full_capital=False.
    elite_full_lot_est_stop_points: float = 8.0
    # Proper room for V/FTV shakeouts — not a toy 8pt stop that clips then watches the rip.
    elite_full_lot_min_stop_points: float = 16.0
    elite_full_lot_min_stop_pct_of_premium: float = 0.18
    elite_full_lot_preserve_lots_over_sl_budget: bool = True
    elite_ride_max_tp_enabled: bool = True
    # 3) Whipsaw flip — after a same-session WIN on the opposite side, don't max-size the
    #    counter-flip (Aug6: CALLs won, then a max-size PUT flip lost). Cap flip size.
    # Off by default: do not cap/block opposite-side entries after a session win (flip sizing uses normal paths).
    explosion_whipsaw_flip_guard_enabled: bool = False
    explosion_whipsaw_flip_lookback_seconds: int = 3600
    explosion_whipsaw_flip_lot_cap: int = 8
    # After opposite-side win, weak tape flips are blocked (Aug6 PUT v3=0.54).
    # Hot flips (≥ breakout floor) still get the lot cap only.
    explosion_whipsaw_flip_require_velocity: bool = True
    explosion_whipsaw_flip_min_velocity_3s: float = 2.5
    explosion_whipsaw_flip_block_weak: bool = True
    scalp_stop_points: float = 3.0  # legacy fallback when premium unknown
    # Calculated scalp SL = max(min_points, premium * pct), capped at max_points.
    scalp_stop_pct_of_premium: float = 0.10
    scalp_stop_max_points: float = 15.0
    scalp_stop_min_points: float = 2.5
    scalp_stop_min_hold_seconds: int = 30
    scalp_trail_arm_points: float = 3.0
    scalp_trail_keep_ratio: float = 0.60
    scalp_trail_step_points: float = 2.0
    scalp_trail_tight_arm: float = 8.0
    scalp_trail_tight_points: float = 3.0
    # High-conf live trail: arm at least this fraction of entry TP (hold winners).
    high_conf_trail_arm_min_target_frac: float = 0.22
    # Defer scalp_trail_sl while best is still a scratch vs entry TP.
    scalp_trail_defer_until_target_frac: float = 0.20
    scalp_trail_defer_min_chart_confidence: float = 55.0
    scalp_micro_giveback_points: float = 3.0
    scalp_no_progress_seconds: int = 150
    scalp_no_progress_aligned_seconds: int = 420
    scalp_no_progress_skip_when_aligned: bool = True

    # Daily target — 18% of capital per session (confidence-gated full limits)
    daily_profit_target_from_capital: bool = True
    daily_profit_target_pct: float = 0.18
    daily_profit_target_inr: float = 44_000  # fallback when pct mode off
    daily_profit_trail_inr: float = 5_000  # legacy; unused when stage locks enabled
    daily_profit_stage_locks_enabled: bool = True
    daily_profit_stage_block_entries_min_stage: int = 2
    daily_profit_stage_pcts_csv: str = "0.55,0.88,1.12"  # env: DAILY_PROFIT_STAGE_PCTS
    daily_profit_stage_from_target: bool = True
    daily_profit_stage_target_mults_csv: str = "0.5,1.0,1.5"  # locks at 9%, 18%, 27% of cap

    # Daily 18% strategy — progressive playbook across all day types
    daily_18pct_strategy_enabled: bool = True
    daily_18pct_medium_confidence_min: float = 55.0
    daily_18pct_high_confidence_min: float = 72.0
    daily_18pct_elite_confidence_min: float = 85.0
    daily_18pct_unlock_full_limits_min_confidence: float = 78.0
    daily_18pct_chop_max_trades: int = 10
    daily_18pct_expiry_max_trades: int = 5
    daily_18pct_expiry_min_rank: float = 65.0
    daily_18pct_full_limit_max_trades: int = 12

    # Day-adaptive engine — trade well on worst, chop, normal, and good days
    day_adaptive_enabled: bool = True
    day_adaptive_worst_rank_cap: float = 68.0

    # Bad-day routing — fading expiry index, cross-index preference, high-confidence only
    bad_day_routing_enabled: bool = True
    bad_day_high_confidence_min_rank: float = 65.0
    bad_day_severe_min_rank: float = 78.0
    bad_day_severe_session_loss_inr: float = -25_000.0
    bad_day_session_loss_inr: float = -8_000.0
    bad_day_recent_loss_count: int = 2
    bad_day_min_symbol_tqs: float = 42.0
    bad_day_fading_expiry_min_rank: float = 65.0
    bad_day_fading_symbol_penalty: float = 18.0
    bad_day_alternate_index_bonus: float = 14.0
    bad_day_alternate_aligned_bonus: float = 8.0
    cross_index_elite_priority_enabled: bool = True
    cross_index_elite_min_session_move_pct: float = 40.0
    cross_index_elite_priority_bonus: float = 22.0
    expiry_fading_symbol_loss_inr: float = -5_000.0
    expiry_fading_session_loss_inr: float = -10_000.0
    expiry_fading_max_symbol_tqs: float = 42.0
    bad_day_cheap_premium_threshold_inr: float = 55.0
    bad_day_cheap_premium_lot_cap: int = 20

    # Worst-day pause — identify early, pause regular entries, breakout-only
    worst_day_pause_enabled: bool = True
    worst_day_pause_score_threshold: float = 45.0
    worst_day_early_chop_pause: bool = True
    # BREAKOUT_ONLY chop bar — off for Sep 9–17 production profile (worst-day pause may still apply).
    worst_day_breakout_only_enabled: bool = False
    worst_day_breakout_min_rank: float = 68.0
    worst_day_breakout_min_velocity_3s: float = 2.5
    # Intraday TREND-OVERRIDE: a morning "chop/worst day" verdict is stale once the index
    # genuinely breaks out. When spot is at/near a fresh session extreme WITH aligned 5m
    # momentum AND a confirmed index thrust (sustained drift or same-direction spike burst),
    # lift the worst-day BREAKOUT_ONLY/full-pause so a top ELITE/EXPLODING can trade the real
    # trend. Never lifts the SEVERE session-loss pause; still bounded by the daily loss stop.
    # Requires sustained thrust (not a single spike) + a real session range, so chop can't
    # trip it. (Aug20 SENSEX +0.82% breakout stood down all day under a stale chop verdict.)
    worst_day_intraday_trend_override_enabled: bool = True
    index_trend_override_near_extreme_pct: float = 0.05
    index_trend_override_min_mom5_pct: float = 0.10
    index_trend_override_min_range_pct: float = 0.15
    # Structured near-ATM CE/PE soft floor + peak-velocity carry (key name kept for compat).
    worst_day_structured_ce_min_velocity_3s: float = 1.5
    worst_day_breakout_peak_velocity_bypass_enabled: bool = True
    worst_day_breakout_min_symbol_tqs: float = 45.0
    worst_day_breakout_tiers_csv: str = "ELITE,EXPLODING"
    worst_day_breakout_require_chart_align: bool = True
    # Aug6: elite_never_block short-circuited worst-day before chart-align / cold-base
    # checks. Require both for the elite bypass on BREAKOUT_ONLY / PAUSED days.
    worst_day_elite_bypass_require_chart_align: bool = True
    worst_day_elite_bypass_block_cold_base: bool = True
    worst_day_full_pause_loss_inr: float = -20_000.0
    # Ignored. October 1 paper skipped this stop. Live skips it too.
    # The expiry halt, the 3-trade cap, and the ₹20,000 loss stop still apply.
    worst_day_blocks_live: bool = False
    worst_day_call_block_enabled: bool = True
    worst_day_call_block_symbols_csv: str = "SENSEX"
    worst_day_put_block_rally_enabled: bool = True
    worst_day_put_block_rally_symbols_csv: str = "SENSEX,NIFTY"
    # Block PUT when spot has rallied off session low (even if OI breadth still bearish).
    worst_day_put_block_rally_session_low_enabled: bool = True
    # CHOP+RALLY: block blind PUT when index rally unlock is armed for CE (symmetric book).
    worst_day_put_block_rally_chop_rally_ce_armed_enabled: bool = True
    # Per-entry: index rally → block PUT; index slide → block CALL (legacy symmetric book).
    index_trend_opposite_side_block_enabled: bool = True
    index_trend_opposite_side_legacy_profile_only: bool = True
    index_trend_opposite_side_symbols_csv: str = "SENSEX,NIFTY"
    index_trend_opposite_side_flip_margin_pts: float = 20.0
    index_session_dominant_trend_enabled: bool = True
    index_trend_rank_bonus_aligned: float = 8.0
    index_trend_rank_penalty_opposite: float = 6.0
    index_trend_rank_flip_bonus: float = 5.0
    # Extra selector boost when dominant leg + Sep917 near-base shape (Sep30 CE miss fix).
    index_trend_rank_sep917_base_bonus_aligned: float = 12.0
    worst_day_slow_bounce_min_rank: float = 55.0
  # Worst-day defensive ITM fade — alternate index, tight targets, 1 lot
    worst_day_itm_fade_enabled: bool = True
    worst_day_itm_fade_alternate_only: bool = True
    worst_day_itm_fade_min_rank: float = 52.0
    worst_day_itm_fade_max_itm_steps: int = 1
    worst_day_itm_fade_lot_cap: int = 1
    worst_day_itm_fade_min_premium_inr: float = 90.0
    worst_day_itm_fade_min_tqs: float = 28.0
    worst_day_itm_fade_min_velocity_pct: float = 0.08
    worst_day_itm_fade_max_velocity_pct: float = 1.5
    worst_day_itm_fade_target_points: float = 2.5
    worst_day_itm_fade_stop_points: float = 2.0
    worst_day_itm_fade_micro_target_points: float = 1.5
    worst_day_itm_fade_max_hold_seconds: int = 90
    worst_day_itm_fade_rank_bonus: float = 8.0
    # Worst-day quick scalps — alternate index chop fades only
    # Jul20 — block quick_sideways only; scalp + momentum explosions stay allowed.
    worst_day_quick_enabled: bool = False
    worst_day_quick_alternate_only: bool = True
    worst_day_quick_min_rank: float = 60.0
    worst_day_quick_max_velocity_pct: float = 1.2
    worst_day_quick_rank_bonus: float = 6.0
    # Hard-block quick_sideways on BREAKOUT_ONLY/PAUSED (not scalp/momentum).
    worst_day_block_quick_trades: bool = True
    # Allow scalp / slow_bounce on worst days when score clears breakout floor.
    worst_day_allow_scalp_momentum: bool = True
    worst_day_scalp_min_rank: float = 68.0
    # Elite momentum may flip side after an opposite-side loss (Jul20 24200 CE → 102).
    whipsaw_elite_momentum_flip_bypass_enabled: bool = True
    whipsaw_elite_momentum_flip_min_score: float = 85.0
    worst_day_dead_zone_enabled: bool = True
    worst_day_dead_zone_start_hour: int = 11
    worst_day_dead_zone_start_minute: int = 0
    worst_day_dead_zone_end_hour: int = 12
    worst_day_dead_zone_end_minute: int = 0
    # Allow ELITE/EXPLODING vertical rips through 11:00–12:00 dead zone
    worst_day_dead_zone_explosion_bypass_enabled: bool = True
    worst_day_dead_zone_bypass_min_tier: str = "EXPLODING"
    worst_day_dead_zone_bypass_min_peak_pct: float = 30.0
    worst_day_dead_zone_bypass_min_velocity_3s: float = 2.0
    worst_day_dead_zone_bypass_min_session_move_pct: float = 35.0
    # Narrow 11:00–12:00 bypass for ELITE/EXPLODING armed_base at 2–25% local pad + ≥25% peak
    worst_day_dead_zone_local_base_bypass_enabled: bool = True
    worst_day_dead_zone_local_base_bypass_min_tier: str = "EXPLODING"
    worst_day_dead_zone_local_base_min_peak_pct: float = 25.0
    worst_day_dead_zone_local_base_min_lb_pct: float = 2.0
    worst_day_dead_zone_local_base_max_lb_pct: float = 25.0
    day_adaptive_chop_rank_cap: float = 70.0
    day_adaptive_good_day_rank_relief: float = 3.0

    # Dual-mode weekly playbook — defensive worst days vs aggressive good-day capture
    dual_mode_enabled: bool = True
    defensive_daily_target_pct_min: float = 0.05
    defensive_daily_target_pct_max: float = 0.10
    aggressive_good_day_min_rank: float = 52.0
    aggressive_good_day_rank_relief: float = 10.0
    aggressive_good_day_min_tqs: float = 45.0
    aggressive_good_day_trade_cap_bonus: int = 8
    aggressive_good_day_lot_scale: float = 1.2
    aggressive_good_day_skip_best_trades_only: bool = True
    aggressive_good_day_skip_worst_day_policy: bool = True
    aggressive_good_day_bypass_last_n_pause: bool = True
    aggressive_good_day_bypass_bad_day_floor: bool = True
    aggressive_good_day_allow_building_tier: bool = True

    # ICT / FVG breakout monitor — flat-then-vertical premium rips (8→393 / 26→70 CE style)
    ict_breakout_monitor_enabled: bool = True
    ict_fvg_min_gap_pct: float = 12.0
    ict_flat_base_max_range_pct: float = 8.0
    ict_displacement_min_velocity_3s: float = 2.2
    # Full vertical confirmation (legacy mega-style). Early breakout uses ict_early_vertical_*.
    ict_vertical_min_session_move_pct: float = 80.0
    # Early flat→vertical: arm pattern near the base (was 28% — missed first lift).
    ict_early_vertical_min_session_move_pct: float = 12.0
    ict_early_vertical_min_velocity_3s: float = 2.0
    # Aligned with detector volAwaken boost (max(surge, 2.0)) — was 3.0 so ICT
    # never saw volume_awakening after WS/REST blended surges of ~2.0 (Jul23 gap).
    ict_volume_surge_awaken_min: float = 2.0
    ict_mega_rip_min_session_move_pct: float = 200.0
    ict_breakout_min_score: float = 28.0
    ict_fvg_score_bonus: float = 14.0
    ict_flat_vertical_score_bonus: float = 18.0
    ict_early_breakout_score_bonus: float = 16.0
    ict_mega_rip_score_bonus: float = 22.0
    ict_max_rank_bonus: float = 30.0
    ict_good_day_capture_enabled: bool = True
    # All-day ICT capture — NORMAL + AGGRESSIVE (not only good-day AGGRESSIVE).
    ict_all_day_capture_enabled: bool = True
    ict_all_day_capture_min_score: float = 30.0
    ict_all_day_lot_multiplier: float = 0.85
    ict_good_day_min_score: float = 35.0
    ict_good_day_rank_bonus: float = 18.0
    ict_mega_rip_rank_bonus: float = 25.0
    ict_breakout_no_progress_seconds: int = 360
    ict_mega_rip_no_progress_seconds: int = 600
    ict_breakout_trail_arm_multiplier: float = 1.5
    ict_mega_rip_trail_arm_multiplier: float = 2.2
    ict_good_day_force_max_lots: bool = True
    # Late fade-chase: skip new entries when peak already extended and live velocity cooling.
    # Was 120% — too late (24250-style +91% chases still passed).
    ict_late_chase_block_enabled: bool = True
    ict_late_chase_min_peak_pct: float = 75.0
    ict_late_chase_max_live_velocity_3s: float = 1.0
    # DEFENSIVE/worst days: still catch true flat→vertical base rips (12→392 PE style).
    # Aug10: BUILDING was admitted here and full-lotted into a dead spike — ELITE only.
    ict_defensive_base_rip_enabled: bool = True
    ict_defensive_base_rip_tiers_csv: str = "ELITE,EXPLODING"
    # Reduced size when full-lots tiers do not apply (never ≥0.99 — blocks force-max).
    ict_defensive_base_rip_lot_multiplier: float = 0.55
    ict_defensive_base_rip_max_move_pct: float = 55.0
    # Full lots only for top tiers on defensive rip (never BUILDING).
    ict_defensive_base_rip_full_lots_tiers_csv: str = "ELITE,EXPLODING"
    # Always: defensive/worst base rip only for top ELITE/EXPLODING at local base —
    # do not admit every EXPLODING FTV print (Aug18 mid-quality 71.5 / B).
    ict_defensive_base_rip_require_top_quality: bool = True
    ict_defensive_base_rip_min_score: float = 75.0
    ict_defensive_base_rip_min_quality: float = 70.0
    ict_defensive_base_rip_min_velocity_3s: float = 2.5
    # Aug18: EXPIRY WORST armed/defensive EXPLODING spikes failed — block unless
    # a true ELITE high-quality base rip clears the raised bar.
    ict_defensive_base_rip_block_expiry_worst: bool = True
    ict_defensive_base_rip_expiry_worst_min_tier: str = "ELITE"
    ict_defensive_base_rip_expiry_worst_min_quality: float = 85.0
    ict_defensive_base_rip_expiry_worst_min_score: float = 90.0
    ict_defensive_base_rip_expiry_worst_min_velocity_3s: float = 3.0
    # Max-profit trail — do not bank tiny TP on base→vertical ICT (25pt elite TP kills 12→392).
    ict_max_profit_skip_hard_target: bool = True
    ict_max_profit_target_points: float = 180.0
    ict_max_profit_trail_keep_ratio: float = 0.42
    ict_max_profit_max_hold_seconds: int = 1200

    def daily_profit_stage_pcts(self) -> list[float]:
        return [float(x.strip()) for x in self.daily_profit_stage_pcts_csv.split(",") if x.strip()]

    def daily_profit_stage_target_mults(self) -> list[float]:
        return [float(x.strip()) for x in self.daily_profit_stage_target_mults_csv.split(",") if x.strip()]

    use_upstox_capital_for_sizing: bool = False  # paper uses fallback_capital_inr unless live trading

    # Quantity per lot (units) — NSE/BSE contract sizes
    lot_size_nifty: int = 65
    lot_size_banknifty: int = 30
    lot_size_sensex: int = 20
    lot_size_crudeoil: int = 100
    lot_size_naturalgas: int = 1250
    lot_size_goldm: int = 100
    # Lot size changes announced by the exchange: "SYMBOL:OLD>NEW:first trading day", comma separated.
    # The nearest contract has OLD units before that day and NEW from it, so the switch needs no deploy
    # on the day itself. SENSEX: 20 up to the Dec 31 2026 expiry, 25 for January 2027 expiries on (BSE
    # notice 20260930-58). A LOT_SIZE_* value that is neither OLD nor NEW is left alone. "" = none.
    lot_size_changes_csv: str = "SENSEX:20>25:2027-01-01"
    use_upstox_lot_sizes: bool = False  # when false, env values above are authoritative

    simple_max_lots: int = 0  # unused when max_lots_per_trade=0; sizing is capital-derived
    simple_target_lots: int = 0
    simple_min_lots: int = 1

    adaptive_exits_enabled: bool = True
    ml_exit_tuning_enabled: bool = True

    # Chart-driven SL/TP/trailing — fib, pivots, Ichimoku, SMC for all trade types
    chart_exit_levels_enabled: bool = True
    chart_exit_refresh_seconds: int = 30
    chart_trail_tune_seconds: int = 5
    chart_exit_max_target_points: float = 80.0
    chart_exit_max_index_structure_pct: float = 0.04
    chart_confidence_trail_enabled: bool = True
    all_day_high_quality_enabled: bool = True
    # Display chartConf floor after rescale (was 62); rescale(62)≈48.2.
    all_day_min_chart_confidence: float = 48.2
    # Entry floor on chart confidence (CE and PE alike). Nov 02–Dec 18, 55 closed trades:
    # all 12 entries below 75 lost (−₹86.8k, live 10/10 −₹58.1k); lowest winner was 75.8;
    # 90+ won 18/20. Applies from 09:45 IST so the frozen open book is untouched.
    entry_min_chart_confidence_enabled: bool = True
    entry_min_chart_confidence: float = 75.0
    entry_min_chart_confidence_from_hm: str = "09:45"
    # Half size between the floor and 90 (CE = PE). Same 55 trades: 75–90 won 15/23 and lost
    # per lot in live; 90+ won 18/20. Every trade was going in at full budget regardless.
    # OFF (Dec 19, owner): with small capital, halving lots means a 1–2 lot trade cannot be
    # sized down usefully; keep the full budget on every trade as before. Floor at 75 stays.
    entry_half_size_chart_confidence_enabled: bool = False
    entry_half_size_chart_confidence_below: float = 90.0
    all_day_min_rank_score: float = 68.0
    # Was 58; rescale(58)≈46.8.
    quick_trail_promote_min_confidence: float = 46.8
    quick_trail_promote_min_best_points: float = 2.0
    # chartConf rescale — uncapped additive score → display [40, 100]
    chart_confidence_scale_raw_lo: float = 40.0
    chart_confidence_scale_raw_hi: float = 200.0
    chart_confidence_display_min: float = 40.0
    chart_confidence_display_max: float = 100.0

    # Edge engine — realtime statistical entry scoring + 2.5+ PF feedback loop
    edge_engine_enabled: bool = True
    edge_session_pf_target: float = 2.5
    edge_session_pf_tighten_below: float = 1.5
    edge_min_score_for_full_size: float = 72.0
    edge_min_score_for_entry: float = 52.0
    edge_lot_scale_min: float = 0.65
    edge_lot_scale_max: float = 1.25
    lot_size_multiplier: float = 1.40
    edge_velocity_exhaustion_ratio: float = 0.35
    edge_rsi_overbought_exit: float = 72.0
    edge_macd_fade_exit_enabled: bool = True

    symbols_csv: str = Field(default="NIFTY,SENSEX", validation_alias="SYMBOLS")
    # MCX commodity option underlyings (merged into `symbols` when set). Example: CRUDEOIL,NATURALGAS
    commodity_symbols_csv: str = Field(
        default="",
        validation_alias=AliasChoices("commodity_symbols_csv", "COMMODITY_SYMBOLS"),
    )
    # MCX commodity options session (IST). Equity indices use 09:15–15:45 via power_hour_end_*.
    commodity_session_start_hour: int = Field(
        default=9,
        validation_alias=AliasChoices(
            "commodity_session_start_hour",
            "COMMODITY_SESSION_START_HOUR",
        ),
    )
    commodity_session_start_minute: int = Field(
        default=0,
        validation_alias=AliasChoices(
            "commodity_session_start_minute",
            "COMMODITY_SESSION_START_MINUTE",
        ),
    )
    commodity_session_end_hour: int = Field(
        default=23,
        validation_alias=AliasChoices(
            "commodity_session_end_hour",
            "COMMODITY_SESSION_END_HOUR",
        ),
    )
    commodity_session_end_minute: int = Field(
        default=30,
        validation_alias=AliasChoices(
            "commodity_session_end_minute",
            "COMMODITY_SESSION_END_MINUTE",
        ),
    )
    # Paper book only: allow MCX entries when NSE/BSE cash is closed but commodities are live.
    commodity_paper_entries_enabled: bool = Field(
        default=False,
        validation_alias=AliasChoices(
            "commodity_paper_entries_enabled",
            "COMMODITY_PAPER_ENTRIES_ENABLED",
        ),
    )

    @computed_field
    @property
    def symbols(self) -> list[str]:
        merged: list[str] = []
        seen: set[str] = set()
        for raw in (self.symbols_csv, self.commodity_symbols_csv):
            for part in str(raw or "").split(","):
                sym = part.strip().upper()
                if not sym or sym in seen:
                    continue
                seen.add(sym)
                merged.append(sym)
        return merged

    # Persistence
    trade_store_dir: str = "/tmp/nexusquant/trades"
    trade_log_file: str = ""  # default: {trade_store_dir}/trades.log
    radar_archive_enabled: bool = True
    radar_archive_dir: str = ""  # default: {trade_store_dir}/radar_archives
    radar_archive_top_n_per_day: int = 100
    # Keep one trading week of daily archives for EOD replay / tradeability review.
    # Premium tapes are large; unbounded retention fills the disk and stalls the backend.
    # ~90 calendar days of daily ZIPs for research (#1041); disk guard drops oldest first.
    radar_archive_retention_days: int = 90
    radar_archive_min_free_disk_gb: float = 5.0
    radar_archive_min_keep_archives: int = 7  # never pruned by the disk guard (EOD replay window)
    # Lift-confirm entry (app/engines/lift_confirm_entry.py) — LIVE + paper (same book).
    # Once every other confirmation passes, do not buy a still-falling premium: arm the
    # key, track its lowest print, and buy only after it lifts min_lift_pct off that low
    # (all confirmations re-run at the lift). Dec 03 SENSEX 83500 PE entered mid-slide.
    # 47 real trades Nov 02–Dec 03: wait 12 % only when ≥10 % off the 5-min high → +₹62.5k
    # vs +₹24.3k enter-now, better in both halves (waiting on every trade: +₹41.9k).
    lift_confirm_entry_enabled: bool = True
    lift_confirm_entry_min_lift_pct: float = 12.0
    # Only wait when the premium is falling: ≥ this % below its 5-min high when all other
    # confirmations pass (0 = always wait). <120 s of history → enter now (old book).
    lift_confirm_entry_falling_off_high_pct: float = 10.0
    lift_confirm_entry_falling_lookback_seconds: float = 300.0
    lift_confirm_entry_min_history_seconds: float = 120.0
    lift_confirm_entry_max_wait_seconds: float = 1800.0
    lift_confirm_entry_retry_min_interval_seconds: float = 20.0
    # PUT higher-low re-arm (app/engines/put_higher_low_rearm.py) — LIVE + paper (same book).
    # A PUT cancelled pre-order for premium fading is remembered; it is re-run through the
    # full pre-order path once it lifts ≥10 % off its low, when that low is a higher low
    # (≥20 % above the session low) after a deep pullback (≥30 % below the 30-min high).
    # Dec 10 SENSEX 84500 PE: picked at ₹164 (the low), cancelled as fading, ran to ₹589.
    # 27-session replay of the module: PUT 17 trades, 10 wins, PF ≈1.6 with an 18 % stop +
    # trail (both halves > 1; tight 12–15 % stop ≈ breakeven); same code on CALL PF < 0.5 →
    # PUT only (documented CE/PE asymmetry). Max 2/day, 15 min apart, 10:00–14:45.
    # OFF since Dec 26 (owner: "any one thing should run, not both"). Its ≥10 % lift always
    # sits above the 7 %/₹20 near-base cap, so live (Dec 22–24) all 122 re-arm tries were
    # rejected (near-base cap 53, post-peak 18, shallow-chop 14, 5-min fade 14, MACD 10) and
    # it never traded. Letting it decide instead: the 5 tries blocked only by those checks
    # would have made 1 win, 4 stops (PF 0.17) — the older checks were right for puts. Its
    # failed fade tries also blocked calls on the same index for 3 min each (Dec 23 ≈11:00:
    # 40 ELITE SENSEX call picks; 82600 CE ₹263 → ₹678 by 14:26). Old checks decide for puts.
    put_higher_low_rearm_enabled: bool = False
    put_higher_low_rearm_sides_csv: str = "PUT"
    put_higher_low_rearm_reasons_csv: str = (
        "exec_mtf_premium_1m_fading,exec_mtf_premium_5m_fading,exec_premium_fading_at_execution"
    )
    put_higher_low_rearm_min_lift_pct: float = 10.0
    put_higher_low_rearm_min_session_lift_pct: float = 20.0
    put_higher_low_rearm_min_pullback_pct: float = 30.0
    put_higher_low_rearm_pullback_lookback_seconds: float = 1800.0
    put_higher_low_rearm_max_above_armed_pct: float = 30.0
    put_higher_low_rearm_max_drop_below_armed_pct: float = 30.0
    put_higher_low_rearm_watch_seconds: float = 1200.0
    put_higher_low_rearm_start_hm: str = "10:00"
    put_higher_low_rearm_end_hm: str = "14:45"
    put_higher_low_rearm_max_entries_per_day: int = 2
    put_higher_low_rearm_min_gap_minutes: float = 15.0
    put_higher_low_rearm_retry_min_interval_seconds: float = 20.0
    # Dip-recovery chase waiver (app/engines/dip_recovery_waiver.py) — LIVE + paper (same book).
    # Owner (Dec 25): "after the dip is over it should be picked again". A contract cancelled at
    # the order step for premium fading is remembered for 40 min; when the selector picks it again
    # 8–25 % above its post-cancel low, the ELITE chase checks below step aside (explosion-lane
    # chase checks, order-step checks, stops and sizing unchanged). Max 1 trade/day.
    # 37 sessions Nov 02–Dec 24, first re-pick per day, 20 % stop + keep 65 % after +20 %:
    # CALL 26 days, 16 wins, PF 2.06 (Nov 1.52 / Dec 11–24 3.97; w/o two best days 1.36).
    # PUT same rule PF 0.70 over 503 cases (first/day 1.08, 0.88 w/o two best) → CALL only
    # (documented CE/PE asymmetry; puts keep put_higher_low_rearm). "CALL,PUT" mirrors it.
    dip_recovery_waiver_enabled: bool = True
    dip_recovery_waiver_sides_csv: str = "CALL"
    dip_recovery_waiver_fade_reasons_csv: str = (
        "exec_mtf_premium_1m_fading,exec_mtf_premium_5m_fading,exec_premium_fading,"
        "exec_premium_chart_fading"
    )
    dip_recovery_waiver_reasons_csv: str = (
        "elite_fvq_chase_above_ceiling,elite_chase_past_local_base_window,"
        "elite_call_chase_past_local_base_window,elite_put_chase_past_local_base_window,"
        "elite_explosive_chase_local,elite_perfect_score_chase_blocked"
    )
    dip_recovery_waiver_window_minutes: float = 40.0
    dip_recovery_waiver_min_lift_pct: float = 8.0
    dip_recovery_waiver_max_lift_pct: float = 25.0
    dip_recovery_waiver_start_hm: str = "10:00"
    dip_recovery_waiver_dip_end_hm: str = "14:45"
    dip_recovery_waiver_end_hm: str = "15:05"
    dip_recovery_waiver_max_entries_per_day: int = 1
    # One rule decides the rise after a dip (dip_recovery_waiver.dip_recovery_owns_rise). While a
    # contract sits in the band above, these older checks — whose thresholds read that same rise
    # as a chase or as still fading — step aside for it: 7 %/₹20 near-base cap, 8 % promoted-pad
    # cap, post-peak chase, the 5-min premium fade still printing the dip, and lift-confirm's
    # second 12 % lift wait. Same sides, band, hours and 1-a-day cap as the waiver above.
    # It owns only that wait: the falling-premium weak-index block below keeps its say (Dec 29;
    # 29 dip-rule CALL buys Nov 02–Dec 24: the 5 that block would stop were PF 0.71, −3.7 %/trade,
    # the other 24 PF 2.17, +8.4 %/trade).
    dip_recovery_owns_rise_enabled: bool = True
    dip_recovery_owns_rise_reasons_csv: str = (
        "local_base_pullback_wait,tier_promotion_pad_chase_blocked,explosion_post_peak_chase,"
        "exec_mtf_premium_5m_fading,lift_confirm"
    )
    # Falling premium + weak index → no entry (lift_confirm_entry.falling_weak_index_blocked).
    # When the premium is ≥10 % below its 5-min high AND the index has moved < 0.5 % since the
    # open in the trade's direction, do not arm a lift wait — skip. CE = PE. Nov 25–26 SENSEX
    # 83600 PE / 84400 CE / 83900 CE (−₹39.5k) + Nov 12 SENSEX PE (−₹9.1k) match; every
    # falling-premium winner (Nov 05/06/23) had the index 0.8–2.0 % with it. Needs lift-confirm on.
    falling_weak_index_block_enabled: bool = True
    falling_weak_index_symbols_csv: str = "NIFTY,SENSEX"
    falling_weak_index_min_off_high_pct: float = 10.0
    falling_weak_index_min_index_day_move_pct: float = 0.5
    # Expiry day + 5m index trend against the trade (EMA9/21 and MACD both opposite):
    # enter only when the index reclaims EMA21 in the trade's direction or the premium
    # is at a new 5-min high. CE/PE mirror. Dec 08 NIFTY 25800 CE bounce-in-downtrend.
    expiry_counter_trend_breakout_enabled: bool = True
    expiry_counter_trend_breakout_lookback_seconds: float = 300.0
    expiry_counter_trend_breakout_min_history_seconds: float = 240.0
    expiry_counter_trend_breakout_tolerance_pct: float = 0.5
    # Steady-climb detector — SHADOW ONLY (app/engines/steady_climb_shadow.py). Watches the
    # archived premium tape for slow grinds the explosion detector misses; writes simulated
    # signals/exits to telemetry/{date}.shadow_steady_climb.jsonl (bundled into the daily ZIP).
    # Never places orders or touches trading state. Offline (Nov 02–Dec 02 tape) these
    # defaults were break-even on Nov 02–20 and −2.6%/trade on Nov 23–Dec 02: an experiment,
    # not a validated lane. Replay: backend/scripts/steady_climb_shadow_replay.py.
    # CALL steady-climb chase waiver (app/engines/call_steady_climb.py) — LIVE, CALL only.
    # A CALL premium grinding up for 20 min with the index rising is a trend, not a chase:
    # waive session-trough / local-base / FVQ / perfect-score / tier-pad chase guards (NOT
    # post-peak exhaustion). 27-session replay of the module: CALL 27 trades PF 1.3–1.95, both
    # halves positive; same code on PUT 30 trades PF 0.06–0.37 → CALL-only (documented CE/PE
    # asymmetry). Max 2 waived entries/day, 15 min apart, 10:00–14:45.
    call_steady_climb_chase_waiver_enabled: bool = True
    call_steady_climb_sides_csv: str = "CALL"
    call_steady_climb_window_seconds: float = 1200.0
    call_steady_climb_bar_seconds: float = 30.0
    call_steady_climb_min_rise_pct: float = 15.0
    call_steady_climb_min_up_bar_share: float = 0.55
    call_steady_climb_max_jump_share: float = 0.35
    call_steady_climb_max_off_recent_high_pct: float = 5.0
    call_steady_climb_min_session_lift_pct: float = 50.0
    call_steady_climb_min_index_mom15_pct: float = 0.05
    call_steady_climb_start_hm: str = "10:00"
    call_steady_climb_end_hm: str = "14:45"
    call_steady_climb_max_entries_per_day: int = 2
    call_steady_climb_min_gap_minutes: float = 15.0
    steady_climb_shadow_enabled: bool = True
    steady_climb_shadow_min_rise_pct: float = 16.0
    steady_climb_shadow_min_up_bar_share: float = 0.6
    steady_climb_shadow_min_index_move_pct: float = 0.0
    # Shadow window starts at the open: Dec 02's big moves (SENSEX PE +127%, NIFTY PE +56%)
    # ran 09:15–09:30, before the 10:00 order clock. Recording only — no orders.
    steady_climb_shadow_start_hm: str = "09:15"
    # Context-aware exit — SHADOW ONLY (app/engines/shadow_exit.py). Classifies each open trade
    # at entry from the option's own day (RANGE / LATE / FRESH) and records what one extra
    # context exit would have done next to the real exit (telemetry/{date}.shadow_exit.jsonl,
    # bundled into the daily ZIP). Reads trader state, never writes it; no orders.
    # Replay on 47 real trades (Nov 02–Dec 02): RANGE ≈ neutral (−2.6 pts), LATE harmful
    # (−27.6 pts) — evidence collection, not a validated exit. scripts/shadow_exit_replay.py.
    shadow_exit_enabled: bool = True
    # WIDE trail shadow (lane wide_trail in the same shadow_exit file): planned stop until
    # +20 %, then exit below entry + ⅓ of the best gain, 90-min limit, 15:15 flat. Follows
    # the option past the real exit. Replay: much better Nov 02–20 and Dec 03, worse
    # Nov 23–Dec 02 — evidence only, never orders.
    shadow_wide_exit_enabled: bool = True
    # Dip entry after a spike on a choppy index — SHADOW ONLY (app/engines/dip_entry_shadow.py).
    # For each real trade bought after a >=10 % premium jump in 5 min while the index 60-min
    # efficiency is < 0.10, records what waiting up to 10 min for a 5 % dip (same stop points,
    # same lots; skip if no dip) would have done next to buying at the signal
    # (telemetry/{date}.shadow_dip_entry.jsonl, bundled into the daily ZIP). Tape study Nov 02–
    # Dec 11: +Rs 5k on the book over 28 sessions — forward evidence only, never orders.
    dip_entry_shadow_enabled: bool = True
    # Shadow only: would 'index >= 0.3% against the trade and in the worst 50% of today's
    # range' (CE/PE mirrored) skip each real trade? Logs, never blocks entries.
    against_trend_shadow_enabled: bool = True
    # Shadow only: while the first-order clock (10:00) blocks entries, from this time the live
    # selector's pick is followed on the premium tape with the normal stop/trail proxy
    # (telemetry/{date}.shadow_early_window.jsonl). Evidence for/against trading before 10:00;
    # from 09:15 since Dec 16, tagged with the with-the-day position.
    early_window_shadow_enabled: bool = True
    early_window_shadow_start_hm: str = "09:15"
    # Follow only pre-clock picks that clear the with-the-day rule (index_with_day_entry_min_position);
    # the rest are logged as not_with_day rows. Shadow only — never orders.
    early_window_shadow_with_day_only: bool = True
    # Opening-drive lane — SHADOW ONLY (app/engines/opening_drive_shadow.py). At 09:25, if the
    # index is ≥ 0.25 % from its open, records a simulated ATM/1-ITM buy in that direction
    # (telemetry/{date}.shadow_opening_drive.jsonl, bundled into the daily ZIP). No orders;
    # live entries still start 10:00 and the open book stays frozen. Evidence so far is thin
    # (15 tape trades Nov 02–Dec 02; 5y follow-through weakening) — forward data only.
    opening_drive_shadow_enabled: bool = True
    opening_drive_shadow_decision_hm: str = "09:25"
    opening_drive_shadow_min_drive_pct: float = 0.25
    # Opening + day-continuation lane — SHADOW ONLY (app/engines/day_continuation_shadow.py). 09:45
    # direction memory per index (≥ 0.25 % from open), then at 12:00 / 13:30 follows the
    # strongest index ≥ 0.25 % from open with an ATM/slightly-ITM option, tagged
    # biasAgrees (candidate) vs not (control), 30- and 60-min exit variants, ₹ after costs.
    # Replay Nov 02–Dec 21 (34 sessions): 12:00 agreeing 19 trades +₹9.5k (30m), control
    # 6 trades −₹2.0k; 13:30 negative from Dec. Forward evidence only — never orders.
    day_continuation_shadow_enabled: bool = True
    day_continuation_shadow_bias_hm: str = "09:45"
    # HH:MM@min-move% list: 09:18 early momentum, 09:25 drive at 3 thresholds (opening),
    # 12:00 / 13:30 continuation. Exit variants 15/30/60 min (opening study: 15 min best).
    day_continuation_shadow_profiles: str = "09:18@0.20,09:25@0.20,09:25@0.25,09:25@0.30,12:00@0.25,13:30@0.25"
    day_continuation_shadow_hold_minutes: str = "15,30,60"
    # Order-book depth recorder — RESEARCH ONLY (app/services/depth_recorder.py). Samples
    # Upstox full quotes (top-5 depth, total buy/sell qty, volume, OI) for ATM ± N strikes,
    # CALL and PUT, every N seconds in live market → telemetry/{date}.depth_tape.jsonl
    # (in the daily ZIP). 24-day tape study: no price-only rule separates the 1-in-5 lifts
    # that run from the 4 that reverse; buy/sell pressure is the untested signal. One REST
    # call per interval; never orders, never trader state.
    # Base lifecycle shadow — SHADOW ONLY, never orders (app/engines/base_lifecycle_shadow.py).
    # Follows ATM ± N strike premiums (CE and PE) through POTENTIAL → FORMING → DEFENDED →
    # LAUNCH / FAILED, types each launch (CONTINUATION / V_REVERSAL / ACCUMULATION /
    # RANGE_BREAK) and logs 5- and 15-minute outcomes next to the live armed-base verdict,
    # so a redesigned base detector can be compared with the live one on identical data
    # before it ever decides an entry. → telemetry/{date}.shadow_base_lifecycle.jsonl.
    base_lifecycle_shadow_enabled: bool = True
    base_lifecycle_strikes_each_side: int = 2
    base_lifecycle_min_drop_pct: float = 8.0
    base_lifecycle_local_low_seconds: float = 180.0
    base_lifecycle_hold_seconds: float = 60.0
    base_lifecycle_break_pct: float = 2.0
    base_lifecycle_retest_bounce_pct: float = 3.0
    base_lifecycle_v_launch_pct: float = 8.0
    base_lifecycle_v_window_seconds: float = 120.0
    base_lifecycle_breakout_pct: float = 1.0
    base_lifecycle_accumulation_min_seconds: float = 300.0
    base_lifecycle_accumulation_max_range_pct: float = 6.0
    base_lifecycle_continuation_above_session_low_pct: float = 10.0
    base_lifecycle_max_age_minutes: float = 45.0
    base_lifecycle_outcome_minutes: float = 15.0
    base_lifecycle_win_pct: float = 10.0
    # A quote that arrives after a gap longer than this around the 5 / 15 min marks is
    # not "the price at the mark": results use the last quote before the mark and are
    # flagged stale (a 30-min-late quote used to count as the 5- and 15-min result).
    base_lifecycle_max_quote_gap_seconds: float = 30.0
    # VWAP wave read (LOG ONLY): per-contract volume-weighted average premium, bands,
    # share of the last 30 min above VWAP, crosses, and index-vs-session-average. Added to
    # funnel entryRead, taken-trade context and telemetry/{date}.shadow_vwap_wave.jsonl.
    # Never gates entries (Dec 20 study: no threshold survived leave-one-day-out).
    vwap_wave_shadow_enabled: bool = True
    vwap_wave_share_window_minutes: float = 30.0
    vwap_wave_cross_window_minutes: float = 60.0
    vwap_wave_log_minutes: float = 5.0
    vwap_wave_strikes_each_side: int = 2
    depth_recorder_enabled: bool = True
    depth_recorder_interval_seconds: float = 20.0
    depth_recorder_strikes_each_side: int = 2
    # Footprint recorder — RESEARCH ONLY (app/services/footprint_recorder.py). One-minute
    # footprint bars (OHLC, tick-rule buy/sell volume, delta, cumulative delta, volume at
    # each price split buy/sell) for ATM ± N strikes, CALL and PUT, built from the WS ticks
    # we already receive — no extra broker calls → telemetry/{date}.footprint.jsonl (in the
    # daily ZIP). Lets us test whether solid bases (sellers absorbed at the low, buyers
    # stepping in) separate real launches from fake ones. Never orders, never trader state.
    footprint_recorder_enabled: bool = True
    footprint_strikes_each_side: int = 3
    footprint_price_step: float = 0.5
    footprint_max_levels: int = 120
    footprint_flush_seconds: float = 15.0
    # Absorption reversal shadow — LOG ONLY (app/engines/absorption_shadow.py). On each
    # finished footprint bar: premium fell into a high-volume price zone, one minute of
    # heavy selling (volume >= 2x recent, sellers >= 60%) failed to push it lower (close in
    # the upper half of the bar). Logs a would-be BUY (CE and PE alike) with stop under the
    # low and target at the next high-volume zone, then follows it.
    # → telemetry/{date}.shadow_absorption.jsonl (in the daily ZIP). Never orders.
    absorption_shadow_enabled: bool = True
    absorption_shadow_min_history_bars: int = 15
    absorption_shadow_volume_lookback_bars: int = 20
    absorption_shadow_volume_mult: float = 2.0
    absorption_shadow_min_sell_share: float = 0.60
    absorption_shadow_close_off_low_frac: float = 0.50
    absorption_shadow_drop_lookback_bars: int = 15
    absorption_shadow_min_drop_into_pct: float = 8.0
    absorption_shadow_zone_width_pct: float = 2.0
    absorption_shadow_hvn_top_share: float = 0.20
    absorption_shadow_stop_buffer_pct: float = 2.0
    absorption_shadow_target_r: float = 1.6
    absorption_shadow_max_hold_minutes: float = 30.0
    absorption_shadow_cooldown_minutes: float = 10.0
    # Base-depth shadow — SHADOW ONLY, never orders (app/engines/base_depth_shadow.py). Logs every
    # ELITE / EXPLODING ATM/ITM pick within base_pct of its own 60-min low with the order-book
    # readings (book imbalance, buy/sell ratio change, OI change, volume surge) and follows it
    # for an hour (realMove = best ≥ +30 %). Dec 8–17 study: real bases had higher book
    # imbalance in every time slot and index/side, but base buying still lost on Dec 8–11 with
    # the depth filters — so collect ~20 sessions before any rule. CE and PE identical.
    # Telemetry: telemetry/{date}.shadow_base_depth.jsonl (daily ZIP);
    # /api/ai/base-depth-shadow/{date}; HUD flags.baseDepthShadow. Needs the depth recorder.
    base_depth_shadow_enabled: bool = True
    base_depth_shadow_start_hm: str = "09:45"
    base_depth_shadow_end_hm: str = "15:05"
    base_depth_shadow_session_end_hm: str = "15:25"
    base_depth_shadow_tiers_csv: str = "ELITE,EXPLODING"
    base_depth_shadow_base_pct: float = 10.0
    base_depth_shadow_low_lookback_minutes: int = 60
    base_depth_shadow_min_history_minutes: int = 15
    base_depth_shadow_otm_tolerance_csv: str = "NIFTY:50,SENSEX:100,BANKNIFTY:100"
    base_depth_shadow_dedupe_minutes: float = 5.0
    base_depth_shadow_depth_max_age_seconds: float = 60.0
    base_depth_shadow_followup_minutes: int = 60
    base_depth_shadow_real_move_pct: float = 30.0
    base_depth_shadow_max_open: int = 200
    # Study flags (thresholds learned on Dec 8–11 only; raw values are logged as well).
    base_depth_shadow_book_imbalance_min: float = 0.672
    base_depth_shadow_buy_sell_change_max: float = -0.085
    base_depth_shadow_mom3_max_pct: float = -3.6
    base_depth_shadow_oi5_min_pct: float = 5.6
    # Day context on each pick: indexRead = trend when |move from open| ≥ 55 % of the range so far
    # and the range ≥ 0.35 % (trend_with / trend_against the pick), else chop. Dec 8–17: base picks
    # real 47 % on expiry days vs 14 % otherwise — rates are reported per day type / expiry / read.
    base_depth_shadow_trend_net_share_min: float = 0.55
    base_depth_shadow_trend_range_min_pct: float = 0.35
    # Strong-index lane — SHADOW ONLY (app/engines/strong_index_shadow.py). CALL when the
    # index is in the top 20 % of its session range and ≥ +0.2 % on the day, after 11:30;
    # PUT mirror (bottom 20 %, ≤ −0.2 %). ATM/1-ITM, option 5-min move < +10 %. Records quick
    # (+20/−10/30m) and let-run exits → telemetry/{date}.shadow_strong_index.jsonl (daily
    # ZIP). 24-day study: CALL +₹49.9k PF 3.14 (≈ flat Nov 23+), PUT −₹26k. No orders.
    strong_index_shadow_enabled: bool = True
    strong_index_shadow_entry_from_hm: str = "11:30"
    strong_index_shadow_range_edge: float = 0.2
    strong_index_shadow_min_day_move_pct: float = 0.2
    strong_index_shadow_max_mom5_pct: float = 10.0
    # Open Setup V2 — SHADOW / REPLAY ONLY (app/engines/open_setup_v2.py). Opening classifier
    # (drive / ORB / V / inverted-V / flat-then-vertical / whipsaw), affordability + risk
    # filtered before ranking, revalidated with fallback to the next candidate, one exit
    # authority (stop → structure → profit protect → time). Records simulated events to
    # telemetry/{date}.shadow_open_setup_v2.jsonl; never orders, and independent of the
    # open-book master switch (observation is not authorization). Live open stays off.
    open_setup_v2_shadow_enabled: bool = True
    open_setup_v2_shadow_strategy: str = "adaptive"
    # When true, daily finalize ZIPs only bundle artifacts needed for EOD replay and
    # funnel/scorecard analysis (premium tape, funnel, scorecard). Skips alerts tape,
    # pipeline history, and per-day FTV calibration blobs.
    radar_analysis_only_storage: bool = True
    # Delete intraday telemetry JSONL after a successful daily finalize (data lives in ZIP).
    radar_purge_telemetry_after_finalize: bool = True
    # When true, refuse to purge session telemetry unless premium_tape.jsonl was bundled
    # into the daily ZIP (prevents losing the only replay tape on partial finalize).
    radar_purge_requires_bundled_premium_tape: bool = True
    radar_learning_enabled: bool = True
    # Throttle the all-strike premium tape to one sample / N seconds. It used to write EVERY
    # observation cycle (0), producing 1GB+/day tapes that (a) fill the disk and (b) make the
    # startup restore read a multi-hundred-MB file — on a watchdog restart that becomes a
    # slow/OOM restart loop. 10s granularity still replays FTV/V base lifts fine, and the LIVE
    # trigger never uses the tape. Set 0 only for short debug windows.
    radar_premium_tape_sample_seconds: int = 10
    # Per-append fsync on radar telemetry JSONL. Off: on a throttled EBS volume it stalled
    # the event loop past the 20s watchdog (Oct 13 midday restart loop).
    radar_telemetry_fsync_enabled: bool = False
    # Cap how much of the (append-only, time-ordered) premium tape the startup restore reads.
    # It only needs the last ~35 min, so tail-read at most this many bytes instead of parsing
    # the whole intraday file — bounds startup time/memory regardless of tape size.
    radar_restore_tail_max_bytes: int = 67_108_864  # 64 MiB
    # EOD trade-report replay: tail-cap the premium-tape parse. Pre-throttle tapes reach 1GB+
    # and a full parse + replay takes ~21s, blowing the report request timeout. 256 MiB keeps
    # the endpoint responsive on pathological historical tapes and is a no-op for the (now
    # 10s-sampled) tapes going forward. 0 disables the cap (full read).
    radar_report_tape_max_bytes: int = 268_435_456  # 256 MiB
    radar_alerts_tape_enabled: bool = False
    # Pipeline health JSONL — useful for ops debug, not required for EOD trade replay.
    radar_pipeline_history_enabled: bool = False
    radar_outcome_horizons_seconds_csv: str = "60,180,300,900,1800"
    radar_outcome_target_pct: float = 20.0
    radar_outcome_stop_pct: float = 10.0
    radar_hindsight_flat_window_seconds: int = 120
    radar_hindsight_flat_max_range_pct: float = 8.0
    radar_hindsight_vertical_min_move_pct: float = 40.0
    radar_hindsight_lookahead_seconds: int = 1800
    radar_funnel_dedupe_seconds: int = 60
    # Throttle for _explosion_candidates skip logs (once per key/reason).
    radar_funnel_candidate_skip_dedupe_seconds: int = 180
    radar_health_stale_seconds: int = 45
    # Daily finalize (radar ZIP, scorecard, funnel, rejection follow-ups, backup) and the EOD
    # learning step. The production server is stopped automatically at 16:00 IST (owner,
    # Dec 27), so finalize at 15:40: after the 15:05 last entry + 30-min follow-ups and the
    # 15:30 close, with ~20 min to spare (a finalize takes ~40 s). Finalize seals the day's
    # telemetry, so the 15:40–16:00 post-market rows can't start a second, partial tape.
    radar_archive_finalize_hour: int = 15
    radar_archive_finalize_minute: int = 40
    radar_backup_dir: str = ""
    radar_backup_s3_bucket: str = ""
    radar_backup_s3_prefix: str = "nexusquant/radar"
    radar_backup_retry_max: int = 3
    radar_backup_retry_base_seconds: float = 1.0
    radar_backup_verify_head: bool = True
    daily_token_once: bool = True

    # Swing trading (multi-day paper holds)
    swing_trading_enabled: bool = False
    swing_max_hold_days: int = 5
    swing_target_pct: float = 30.0
    swing_stop_pct: float = 12.0
    swing_trail_arm_pct: float = 20.0
    swing_trail_keep: float = 0.70
    swing_min_lots: int = 25
    swing_target_lots: int = 75
    swing_max_open: int = 2
    swing_max_loss_inr: float = 25_000


def _with_latency_presets(settings: Settings) -> Settings:
    """Apply cadence presets unless individual env vars are set explicitly."""
    if settings.latency_mode == "normal":
        return settings
    preset = LATENCY_PRESETS.get(settings.latency_mode)
    if not preset:
        return settings
    updates: dict[str, Any] = {}
    for key, value in preset.items():
        env_key = key.upper()
        if env_key not in os.environ:
            updates[key] = value
    if updates:
        return settings.model_copy(update=updates)
    return settings


# Audit-week floors — only applied when local_base_audit_week_enabled=true.
# Each value is the earliest (most aggressive) threshold we allow for validation.
AUDIT_WEEK_LOCAL_BASE_OVERRIDES: dict[str, float] = {
    "ftv_s_strict_min_local_base_move_pct": 2.0,
    "winner_local_base_min_local_base_move_pct": 2.0,
    "explosion_local_base_entry_min_move_pct": 8.0,
    "local_base_exploding_entry_min_move_pct": 8.0,
    "explosion_local_base_trust_min_move_pct": 5.0,
    "building_rip_local_base_min_move_pct": 1.5,
    "building_rip_ftv_min_local_base_move_pct": 1.5,
    "building_ltp_monitor_min_ms": 50.0,
    "ict_elite_base_ready_max_move_pct": 8.0,
    "winner_local_base_min_explosion_score": 70.0,
    "ftv_s_strict_min_explosion_score": 80.0,
    # Early local-base pad (e.g. 24→30) — soften velocity/TQS without opening chase.
    "ict_v_rip_min_velocity_3s": 0.8,
    "ict_v_rip_min_velocity_9s": 0.6,
    "ict_v_rip_volume_awake_min_velocity_3s": 0.75,
    "ict_v_rip_min_quality": 45.0,
    "ict_armed_base_launch_min_tqs": 45.0,
    "ict_armed_base_launch_min_score": 55.0,
    "first_lift_trade_min_velocity_3s": 1.0,
    "first_lift_trade_min_velocity_9s": 0.7,
    "first_lift_helper_confirm_min_velocity_3s": 0.9,
}


def audit_week_local_base_overrides() -> dict[str, float]:
    """Return the audit-week threshold map (for health / audit API exposure)."""
    return dict(AUDIT_WEEK_LOCAL_BASE_OVERRIDES)


def _with_audit_week_overrides(settings: Settings) -> Settings:
    """Lower local-base entry/detection floors for the validation week."""
    if not bool(getattr(settings, "local_base_audit_week_enabled", False)):
        return settings
    updates: dict[str, Any] = {}
    for key, audit_value in AUDIT_WEEK_LOCAL_BASE_OVERRIDES.items():
        current = getattr(settings, key, None)
        if current is None:
            continue
        try:
            current_f = float(current)
            audit_f = float(audit_value)
        except (TypeError, ValueError):
            continue
        if "max_" in key:
            updates[key] = max(current_f, audit_f)
        elif "min_" in key or key.endswith("_min_ms"):
            updates[key] = min(current_f, audit_f)
        else:
            updates[key] = audit_f
    if updates:
        return settings.model_copy(update=updates)
    return settings


_settings_override: Settings | None = None


def set_settings_override(settings: Settings | None) -> None:
    """Replay/tests: route get_settings() to a specific Settings instance."""
    global _settings_override
    _settings_override = settings


def reset_settings_for_tests() -> None:
    """Clear cached Settings and any replay override between tests."""
    global _settings_override
    _settings_override = None
    _cached_get_settings.cache_clear()


@lru_cache
def _cached_get_settings() -> Settings:
    return _with_audit_week_overrides(_with_latency_presets(Settings()))


def get_settings() -> Settings:
    if _settings_override is not None:
        return _settings_override
    return _cached_get_settings()
