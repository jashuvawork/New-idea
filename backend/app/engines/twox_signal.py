"""2x signal — live premium-launch detector and outcome tracker. NEVER places orders.

Every strike on the premium tape is watched for a *launch*: the premium touches
``launch_pct`` % above its own lowest price of the last ``low_window_minutes``
minutes. Each launch is labelled by the shape that came before it, using only
data seen before the trigger:

* ``breakout``  — the launch pushes the premium above its own day high (the 2x signal)
* ``dip``       — higher low in an uptrend: the low is >15 % above the day low and a
                  high >=25 % above the low was made in the hour before
* ``v``         — sharp fall (>=30 % in 20 min) into the low, then the launch within 5 min
* ``flat_vertical`` — flat 30 min before the low (range <=15 %), launch within 3 min
* ``fast``      — launch within 2 minutes of the low
* ``day_low``   — launch straight off the day low
* ``other``

``breakout`` is the original ``2X`` entry (``with_day`` below is the second). On a look-ahead-free replay of the 37 sessions
Nov 2 - Dec 24 2026 (buy = first tape price at/after the trigger, no knowledge of the
minute close, re-entry after a stop allowed, one position at a time, Rs 2,000 risk per
trade, daily loss stop Rs 4,250) it was the only shape that made money:
+Rs 30,133 with fills within 2 % of the trigger (63 trades, 56 % wins, positive in all
three periods), +Rs 10,002 when fills are 5 % late, and a loss when 8 % late. Every
other shape lost money once fills were honest.

This module itself, run over the recorded 10-second premium tape of the same 37 days
(contracts the budget cannot buy one lot of are skipped): 221 on-time 2X signals averaged
+19.4 % each (32 % reached 1.5x, 9.5 % reached 2x); 71 late ones averaged -3.3 %. The
one-at-a-time 2X book made +Rs 23,427 (33 trades, 19 wins, PF 2.04, all three periods
positive, 6 of 8 weeks up, worst day -Rs 2,353): CALL +Rs 20,090, PUT +Rs 3,337. Dip
(-1.9 %), V (-2.1 %), day-low (-3.7 %), fast (-8.4 %) and flat-to-vertical (-3.7 %)
launches all averaged a loss per signal. Both sides are tracked and reported separately
before any trading decision.

The exit plan followed for every signal (paper only):

* stop ``stop_pct`` % under the fill (25 %: half of all winners dip 13-14 % first and an
  18 % stop cut a third of the trades that later ran +50 %);
* from +15 % keep 40 % of the gain;
* from +50 % the owner's ratchet: lock +30 % at +50 %, rising to +90 % at 2x, then the
  peak minus 10 % of the buy price;
* flat at ``flat_hm``.

Launches are scanned from ``start_hm`` (09:15; a launch needs ``low_window_minutes`` of prices,
so the first come about 09:30). A breakout / with-day launch before ``early_until_hm`` (10:00)
goes to its own ``early`` books (``earlyKinds`` keeps its kinds), so the morning is covered without
displacing the 10:00+ books: on the 37 days, mixing them in cut the breakout +50 % book from
+Rs 52.8k to +Rs 26.8k.

Paper books (on-time 2X signals only): one per entry type (``breakout``; ``with_day`` = the
index already >= ``with_day_min_index_pct`` % our way since the 09:15 open) and exit plan
(trail / sell at +50 % / sell at 2x / half at +75 % / hold to 2x, then 12 % under the highest
price / hold to 2x, then a stop that climbs in steps), one trade at a time, each with its own daily loss stop (25 % of the capital book). Skip rules (``skip_rules``, mirrored for CALL / PUT), found on the
losing book trades of the same 37 days, so in-sample and paper only: no book trade while the
index moved against the signal over the last ``index_move_window_s`` (``index_against_5m``),
nor on a strike more than ``max_otm_pct`` % out of the money (``far_otm``). The breakout books
in ``breakout_expensive_plans`` (trail, sell at 2x) also skip an option costing
``breakout_max_premium_pct`` % of the index or more (``expensive``, ``typeSkips`` keyed
"entry type:plan"): to double it needs a bigger index move than a normal day gives. When the index
price is unknown a rule cannot judge and does not skip. Skipped signals are still followed to 15:15
so the rules can be judged forward (``summary.skippedByRules``). Size: like the live book, as
many lots as the per-trade capital (85 % of the day's capital book) buys, so it grows with the
capital set each morning; ``risk_per_trade_inr`` > 0 adds a risk cap (0 = none).

Open-window paper setups (``open_setups``, CALL / PUT mirrored), each with its own books:

* ``gap_fade``    — at 09:15:30, if the index opened >= ``open_gap_min_pct`` % away from the
                    previous close, buy the ATM option against the gap (gap up: PUT; gap down: CALL);
* ``range_break`` — 09:20-10:00, the first live index price above the 09:15-09:20 high (CALL) or
                    below its low (PUT) buys the option ``open_break_otm_steps`` strike out of the money.

Buy = first tape price of that strike at/after the decision (+0.5 %, within ``open_fill_wait_s``),
same 25 % stop, exits and 85 % sizing as the 2X books. One of each per index per day. If the
tracker first sees an index after 09:16 (restart) that index gets no open setups that day; an
unknown or implausible previous close (gap over 5 %) means no gap fade. Tape replay of
Nov 2 - Dec 24, one trade at a time, sell at 2x, after charges: gap fade +Rs 48.3k (25 trades),
range break +Rs 73.2k (36 trades), both positive in all three periods; most days a small loss,
the 2x hits carry it. Found among ~30 tested variants on the same days: in-sample, paper only.

The tracker also records how far the index must move for the premium to double, using
the system's own per-strike delta/gamma (``peak_prediction.resolve_strike_greeks``), and
how late the observed price was versus the trigger level (``fillGapPct``): fills more
than ``max_fill_gap_pct`` % late are marked ``late`` because the replay shows they lose.

Telemetry ``telemetry/{date}.twox_signal.jsonl``; API ``/api/ai/twox-signal`` (live) and
``/api/ai/twox-signal/{date}``; HUD ``/api/deployment/status`` -> ``flags.twoXSignal``.
State is in memory: after a restart each strike needs ``low_window_minutes`` of tape
before it can signal again.
"""

from __future__ import annotations

import logging
import math
import os
import pickle
import threading
import time
from collections import deque
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Iterable, Mapping, Optional
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)

IST = ZoneInfo("Asia/Kolkata")
EVENT = "TWOX_SIGNAL"
SHAPES = ("breakout", "dip", "v", "flat_vertical", "fast", "day_low", "other")
ENTRY_TYPES = ("breakout", "with_day", "gap_fade", "range_break", "early")
# "best" = one trade at a time across NIFTY + SENSEX: the 10:00+ on-time 2X signal (breakout or
# with-day, no skip rule) inside its index's premium band, nearest the money when several fire.
BEST_BOOK = "best"
# "best_paused" = the same best-pick rules for the side live trading has paused (entry_sides_csv),
# paper only, with its own slot and daily stop, so it never blocks or stops the live-side best book.
# Owner Dec 28: "Anyway it's paper, so take puts also." 38 days with PUTs paused live: 12 PUT
# trades, 4 won, +Rs 4,084 (half at +75 %); no CALL best trade displaced.
BEST_PAUSED_BOOK = "best_paused"
# Predict books (paper), one per side, each one trade at a time across NIFTY + SENSEX, measuring
# what comes next. A 10:00+ on-time launch inside its index's premium band is judged:
#   CALL ("predict_ce"): graded 2X -> bought at once. Otherwise it waits predict_wait_s and is bought
#     only if the option is then >= predict_follow_pct % above its launch fill AND the option led the
#     index (index moved < predict_ce_lead_max_index15_pct % up in the 15 min before the launch) AND
#     the index joined during the check (>= predict_ce_join_min_index_pct % up).
#   PUT ("predict_pe"): 2X launches bought at once (owner Dec 28: paper takes PUTs; 38 days, half
#     at +75 %: -Rs 21,365 on 24 trades vs -Rs 30,421 on 12 without them). A launch at most
#     predict_pe_max_otm_pct % out of the money is watched from predict_wait_s to predict_pe_patience_s
#     after it, and judged at the first price >= predict_follow_pct % up: bought only if the index has
#     moved < predict_pe_max_join_index_pct % down since the launch (the put premium leads). A put whose
#     index is already sliding fast is the end of the slide (#59 study: PUT bought into a fast slide
#     loses), so this mirror is deliberately different.
#     Why PUT waits and CALL does not: puts climb slower. This tracker over 39 days to Dec 29
#     (Rs 10,625 a trade, half at +75 %, before charges, in-sample): one check at 60 s and 0.3 % OTM
#     -Rs 13,900 (24 trades, 6 won); 0.5 % OTM and up to 10 min +Rs 14,923 (44 trades, 17 won; Nov
#     +14,372, Dec +551). Positive for every limit from 5 to 30 min, but only in this exit plan (sell
#     at +50 % or 2x: still a loss), and without its two best days it loses, so paper only.
#     CALL with the same patience made less than half as much, so CALL keeps the single 60 s check.
#   Loss rules at the moment of the buy, 2X and follow-through alike (owner Dec 30; 40 days to
#   Dec 30, Rs 10,625 a trade, half at +75 %, after charges and slippage, in-sample):
#     * no buy from predict_last_buy_hm: too little time left to double (after 14:30: CALL 0 of 3
#       won, PUT 1 of 3, both sides lost money);
#     * no PUT after the index rose > predict_pe_max_index_rise60_pct % in the last hour. PUT only:
#       the CALL mirror (index fell in the last hour) costs CALL ~Rs 24k, because good CALLs start
#       off a low. 45-90 min and 0.1-0.15 % all beat no rule for PUT.
#     * no CALL already >= predict_ce_max_rise60_pct % above its lowest price of the last hour: it has
#       doubled before we buy (owner Dec 31). Half at +75 %: +Rs 1,09,648 -> +Rs 1,24,837 (44 -> 38
#       trades, still 26 won), better in Nov and in Dec and in every exit plan; limits of 80-120 % were
#       all at least as good as no rule. CALL only: big PUT days keep running, the same limit takes
#       about two thirds of the PUT book's profit away.
#     First two rules, this tracker: CALL +Rs 1,04,904 -> +Rs 1,08,836 (47 -> 44 trades), PUT +Rs 19,706
#     -> +Rs 32,361 (47 -> 39 trades; losing trades cost Rs 58,308, was Rs 78,318). Better in Nov and
#     in Dec, and in the +50 % and 2x exit plans too.
#     Tested and left out, each cost CALL more than it saved: a tighter stop, stop to entry after
#     +20..50 %, out when flat after 5-30 min, a pause after a loss, 1-2 losses a day.
PREDICT_BOOKS = {"CALL": "predict_ce", "PUT": "predict_pe"}
# Launch-time "no" judgements (kept on the prediction scorecard as NO calls).
PREDICT_RULE_SKIPS = ("index_already_ran", "far_from_money", "put_2x_not_bought")
# Index-turn books (paper), one per side, CALL and PUT mirrored (owner Dec 31: "the moment is already
# gone by the time you see it"): buy on the index turning, before the option has jumped (_turn_step).
#   Bought a median 42 % above the option's last-hour low (PUT predict book: 63 %). This tracker, 40 days
#   to Dec 30, Rs 10,625 a trade, after charges and slippage, step exit s50 / half at +75 %, in-sample:
#   PUT +Rs 66,560 / +Rs 51,969 (40 trades), CALL +Rs 37,312 / +Rs 13,911 (55 trades).
#   NOT proven: most of it is gone at a turn of 0.17 % or 0.23 % (PUT +Rs 20,210 / +Rs 7,621, CALL
#   +Rs 31,773 / +Rs 8,808 with s50), so 0.2 % may be luck. Own books: they change no other book.
TURN_BOOKS = {"CALL": "turn_ce", "PUT": "turn_pe"}
# Near-base CALL books (paper only, owner Jan 2 2027: "Fix all and make it paper").
# near_base_call buys the FIRST launch alert of a CALL (any shape, not only the later 2X grade);
# sweet_spot_2x buys the same filter on the 2X grade, for comparison. Each book: CALL only, one trade
# at a time, at most near_base_max_trades_day buys a day. They never share slots with other books.
NEAR_BASE_BOOK = "near_base_call"
SWEET_SPOT_BOOK = "sweet_spot_2x"
NEAR_BASE_BOOKS = (NEAR_BASE_BOOK, SWEET_SPOT_BOOK)
NEAR_BASE_PLANS = ("h75", "s50", "100", "trail")     # primary first: h75 (half at +75 %, rest to 2x)
BOOKS = (
    *ENTRY_TYPES, BEST_BOOK, BEST_PAUSED_BOOK, *PREDICT_BOOKS.values(), *TURN_BOOKS.values(),
    *NEAR_BASE_BOOKS,
)
# Few-trades account (paper, owner Dec 31: "one trade at a time ... maximum 1 to 2 trades a day ... it
# should check the highest lowest from 9:20"). With max_trades_day > 0 only these four books buy, as one
# account: one trade at a time and at most max_trades_day buys a day over CALL and PUT, NIFTY and SENSEX
# together (the slot is held by the last exit plan, the step plan), with one shared daily stop per plan.
# Every other book only records its signals; they are still followed to 15:15, so nothing is unmeasured.
# Day-end check: the index must be in the last part of its own range since day_range_from_hm (09:20) our
# way: a CALL within the top, a PUT within the bottom (day_range_min_place_pct = 80: the last 20 %).
# It applies to both index-turn books and to the PUT predict book. The CALL predict book is exempt for
# a measured reason: its buys made money from every part of the range, and the same check on it cuts
# the account's profit by about 30 % (less in Nov and in Dec).
#   40 days to Dec 30, this tracker, Rs 10,625 a trade, step exit, after charges and slippage, in-sample:
#   these four books each on their own: 168 buys, 102 lost, +Rs 2,96,958, money lost Rs 2,13,422;
#   as this account: 51 buys, 25 lost, +Rs 1,59,020, money lost Rs 49,735 (CALL 29 / 11 lost +Rs 1,12,176,
#   PUT 22 / 14 lost +Rs 46,844: PUT lost Rs 6k in Nov and rests on two days, so it is not proven).
#   1 buy a day: 34 / 17 lost, +Rs 1,16,003. Without the day-end check: 63 / 38 lost, +Rs 1,23,001.
#   Tested and left out: ~70 signs (Algo V2 Alpha engulfing + RSI, classic and smart Ichimoku, candle
#   patterns, volume, open interest, order-book depth, footprint) as one score, as votes and as every
#   pair / triple picked in one month and checked in the other: none beat this rule. A stop measured
#   from the price paid instead of the launch price: 29 lost, +Rs 1,35,359.
ACCOUNT_BOOKS = (*PREDICT_BOOKS.values(), *TURN_BOOKS.values())
DAY_END_EXEMPT = (PREDICT_BOOKS["CALL"],)
DAY_RANGE_SLACK_S = 300.0                         # first index price later than this: range unknown
# Paper entries that are not launches: they count in the books only, not in the launch statistics.
PAPER_ENTRY_KINDS = ("follow_through", "index_turn")
# Prediction scorecard: every predict-book judgement (UP = 2X at launch or follow-through, NO = no
# follow-through) is followed from its check price: did the option reach +20 % before -10 %,
# +50 % before -25 %, 2x before -25 % (by 15:15)? Measures whether the prediction comes true.
PREDICT_LEVELS = (("20", 0.20, 0.10), ("50", 0.50, 0.25), ("100", 1.00, 0.25))
OPEN_TYPES = ("gap_fade", "range_break")
STRIKE_STEP = {"NIFTY": 50.0, "SENSEX": 100.0}
HOUR_S = 3600.0
OPEN_SOD = 9 * 3600 + 15 * 60                     # 09:15:00 IST, seconds of the day


@dataclass(frozen=True)
class TwoXParams:
    launch_pct: float = 15.0
    low_window_minutes: float = 15.0
    min_premium: float = 8.0
    start_hm: str = "09:15"                 # launches need low_window_minutes of prices: first ~09:30
    end_hm: str = "15:00"
    early_until_hm: str = "10:00"           # 2X launches before this go to their own "early" books
    flat_hm: str = "15:15"
    stop_pct: float = 25.0
    sensex_stop_cap_pts: float = 55.0
    trail_arm_pct: float = 15.0
    trail_keep: float = 0.40
    ratchet_from_pct: float = 50.0
    entry_slip_pct: float = 0.5
    max_fill_gap_pct: float = 5.0
    risk_per_trade_inr: float = 0.0          # 0 = no risk cap: lots from the 85 % budget, like live
    budget_inr: float = 14450.0
    with_day_min_index_pct: float = 0.8
    targets_pct: tuple[int, ...] = (50, 100)
    daily_stop_inr: float = 4250.0          # each paper book stops for the day at this loss
    skip_rules: bool = True                 # books skip index-against-5m and far-OTM signals
    max_otm_pct: float = 2.0
    index_move_window_s: float = 300.0
    breakout_max_premium_pct: float = 0.30  # breakout books skip options costing >= this % of the index
    breakout_expensive_plans: tuple[str, ...] = ("trail", "100")   # ... in these exit plans (not +50 %)
    open_setups: bool = True                # paper: gap fade at 09:15:30 + 09:15-09:20 range break
    open_gap_min_pct: float = 0.2
    open_fade_after_s: float = 30.0         # gap fade decided at 09:15:30
    open_range_end_hm: str = "09:20"
    open_break_end_hm: str = "10:00"
    open_break_otm_steps: int = 1
    open_fill_wait_s: float = 30.0
    # Best book (paper): premium band per index (37 days, owner Dec 28: NIFTY Rs 30-80, SENSEX
    # Rs 100-300) and the sides it may buy (from entry_sides_csv, the live side setting).
    best_bands: tuple[tuple[str, float, float], ...] = (("NIFTY", 30.0, 80.0), ("SENSEX", 100.0, 300.0))
    best_sides: tuple[str, ...] = ("CALL", "PUT")
    # Data gap: no launch on the first price after data_gap_s with no fresh data — the strike missing
    # from the feed, or the index's whole chain frozen (no price change on any of its >=
    # freeze_min_strikes strikes). The strike must dip and launch again.
    data_gap_s: float = 60.0
    freeze_min_strikes: int = 10
    # Predict book (paper, owner Dec 28 "measure what comes next"). 37 days, one trade at a time:
    # every follow-through level from 6 % to 12 % at 60 s made money in both November and December;
    # waiting 180 s was worse. 0 % = only 2X launches (bought at once). Same bands / sides as best.
    predict_follow_pct: float = 8.0
    predict_wait_s: float = 60.0
    predict_end_hm: str = "14:45"
    # Per-side predict rules (37 days, one trade at a time per side; see PREDICT_BOOKS). 0 = rule off.
    predict_ce_buy_2x: bool = True
    predict_ce_lead_max_index15_pct: float = 0.05
    predict_ce_join_min_index_pct: float = 0.02
    predict_pe_buy_2x: bool = True
    # Paper best-pick book for the side live trading has paused (see BEST_PAUSED_BOOK).
    best_paused_book: bool = True
    predict_pe_max_otm_pct: float = 0.5
    predict_pe_patience_s: float = 600.0     # PUT follow-through may come this late; 0 = one check only
    predict_pe_max_join_index_pct: float = 0.03
    predict_last_buy_hm: str = "14:30"            # no predict buy from here on (CALL and PUT); "" = off
    predict_pe_max_index_rise60_pct: float = 0.1  # no PUT after a bigger index rise in the last hour; 0 = off
    predict_ce_max_rise60_pct: float = 100.0      # no CALL already this far above its last-hour low; 0 = off
    # Index-turn books: buy once the index has turned this % from its last-hour high (PUT) / low (CALL),
    # the option nearest the money inside its band, < turn_max_otm_pct % out of the money. 0 = off.
    turn_index_pct: float = 0.2
    turn_max_otm_pct: float = 0.5
    # Few-trades account (see ACCOUNT_BOOKS). 0 trades = off: every book buys on its own.
    max_trades_day: int = 0
    day_range_from_hm: str = "09:20"
    day_range_min_place_pct: float = 0.0     # 0 = no day-end check
    # Split exit plan "h<split_target_pct>": sell half at +split_target_pct %, then the rest at
    # +split_runner_pct % with its stop moved to the entry price (25 % stop before the first half).
    # Owner choice Dec 28: half at +75 %. 37 days (CALL predict, one at a time): +Rs 1,36,365,
    # 59 % of trades won, vs +Rs 82,838 / 77 % for half at +20 %. 0 = plan off.
    split_target_pct: int = 75
    split_runner_pct: int = 100
    # Exit plan "p<peak_trail_pct>" (owner Dec 30: "capture the maximum points", in % of the price):
    # nothing is sold on the way up. From +peak_be_pct % the stop is the entry price; once the option
    # has doubled (+peak_arm_pct %) everything is sold peak_trail_pct % under its highest price, or at
    # once when it falls peak_crash_pct % within peak_crash_window_s. CALL and PUT alike.
    # This tracker over 40 days, Rs 10,625 a trade, after charges and slippage, in-sample:
    #   CALL +Rs 1,23,502 (44 trades, 24 won) vs +Rs 1,09,507 for half at +75 % (26 won); better on 7
    #   days, worse on 6; Nov +16.7k, Dec -2.7k; without its two best days Rs 5,135 behind.
    #   PUT +Rs 35,514 (38, 13 won) vs +Rs 33,016 (39, 17 won); without two best days Rs 8,360 behind.
    # So not proven: it runs next to the other plans to be measured, it replaces none of them. Wider
    # trails (15 / 20 / 25 %) made CALL less. 0 = plan off.
    peak_trail_pct: int = 12
    peak_arm_pct: float = 100.0
    peak_be_pct: float = 75.0
    peak_crash_pct: float = 7.0              # 0 = no crash rule
    peak_crash_window_s: float = 15.0
    # Exit plan "s<step_size_pct>" (owner Dec 31: "started at 20 it will reach 40 ... 60 ... 80; if it
    # falls back after 70, sell it at 60"): nothing is sold on the way up and there is no top. From
    # +step_first_pct % (2x) the stop climbs in steps of step_size_pct % of the buy price; a step counts
    # once the price has been step_margin_pct % above it, so a touch does not sell at once. Bought at 20:
    # 42 locks 40, 52 locks 50, 62 locks 60. Before that the stop is the entry price from +peak_be_pct %.
    # CALL and PUT alike. Same 40 days, in-sample, after charges and slippage:
    #   CALL predict book +Rs 1,53,705 (35 trades, 22 won) vs +Rs 1,41,835 p12, +Rs 1,24,837 h75.
    #   PUT predict book +Rs 24,530 (37, 11 won) vs +Rs 35,514 p12, +Rs 33,111 h75: worse there.
    # So it runs next to the other plans to be measured and replaces none of them. 0 = plan off.
    step_size_pct: int = 50
    step_first_pct: float = 100.0
    step_margin_pct: float = 10.0
    # Near-base CALL books (paper only). Filter, all must hold at the launch:
    # CALL; index up since the 09:15 open (> near_base_min_index_open_pct) and up over the last
    # 5 min (> near_base_min_index_5m_pct); strike near_base_min_otm_pct..near_base_max_otm_pct %
    # out of the money; premium inside the index's best band; near_base_start_hm..near_base_end_hm;
    # one lot inside near_base_budget_inr at the current lot size; on-time fill (not late).
    near_base_enabled: bool = True
    sweet_spot_2x_enabled: bool = True
    near_base_budget_inr: float = 8500.0
    near_base_min_otm_pct: float = 0.2
    near_base_max_otm_pct: float = 1.0
    near_base_start_hm: str = "10:00"
    near_base_end_hm: str = "13:00"
    near_base_min_index_open_pct: float = 0.0
    near_base_min_index_5m_pct: float = 0.0
    near_base_max_trades_day: int = 2
    # Predict / index-turn books: off by default (out of sample, 29 Dec-1 Jan: 62 "UP" calls, 0
    # doubled). Code kept; set the flag to measure them again.
    # Defaults True so direct TwoXParams() keeps the old books; settings default False (runtime off).
    predict_books_enabled: bool = True
    turn_books_enabled: bool = True
    # Tick feed: overlay fresh WebSocket LTPs (tick_store) on the 10 s tape batch, and feed the
    # tracker from those ticks between batches. The tape stays the fallback.
    tick_feed_enabled: bool = True
    tick_max_age_s: float = 5.0
    tick_feed_interval_s: float = 1.0
    # Extra per-signal data logged on every launch (no new REST calls).
    extra_log_enabled: bool = True

    @property
    def target_keys(self) -> tuple[str, ...]:
        split = (f"h{self.split_target_pct}",) if self.split_target_pct > 0 else ()
        peak = (f"p{self.peak_trail_pct}",) if self.peak_trail_pct > 0 else ()
        step = (f"s{self.step_size_pct}",) if self.step_size_pct > 0 else ()
        return (*(str(t) for t in self.targets_pct), *split, *peak, *step)

    @property
    def exit_plans(self) -> tuple[str, ...]:
        return ("trail", *self.target_keys)


def _num(v: Any) -> float:
    try:
        x = float(v)
    except (TypeError, ValueError):
        return 0.0
    return x if math.isfinite(x) else 0.0


def _ist(now: datetime) -> datetime:
    return now.astimezone(IST) if now.tzinfo else now.replace(tzinfo=IST)


def _hm(now: datetime) -> str:
    return _ist(now).strftime("%H:%M")


def _sod(now: datetime) -> float:
    """IST seconds of the day."""
    t = _ist(now)
    return t.hour * 3600 + t.minute * 60 + t.second + t.microsecond / 1e6


def _hm_sod(hm: str) -> float:
    h, m = hm.split(":")[:2]
    return int(h) * 3600 + int(m) * 60


def _settings() -> Any:
    from app.config import get_settings

    return get_settings()


def params_from_settings(settings: Any = None) -> TwoXParams:
    s = settings or _settings()
    d = TwoXParams()
    return TwoXParams(
        launch_pct=float(getattr(s, "twox_signal_launch_pct", d.launch_pct)),
        low_window_minutes=float(getattr(s, "twox_signal_low_window_minutes", d.low_window_minutes)),
        min_premium=float(getattr(s, "twox_signal_min_premium", d.min_premium)),
        start_hm=str(getattr(s, "twox_signal_start_hm", d.start_hm)),
        end_hm=str(getattr(s, "twox_signal_end_hm", d.end_hm)),
        early_until_hm=str(getattr(s, "twox_signal_early_until_hm", d.early_until_hm)),
        stop_pct=float(getattr(s, "twox_signal_stop_pct", d.stop_pct)),
        max_fill_gap_pct=float(getattr(s, "twox_signal_max_fill_gap_pct", d.max_fill_gap_pct)),
        risk_per_trade_inr=float(getattr(s, "twox_signal_risk_per_trade_inr", d.risk_per_trade_inr)),
        with_day_min_index_pct=float(
            getattr(s, "twox_signal_with_day_min_index_pct", d.with_day_min_index_pct)
        ),
        daily_stop_inr=_daily_stop_from_settings(s, d.daily_stop_inr),
        skip_rules=bool(getattr(s, "twox_signal_skip_rules", d.skip_rules)),
        max_otm_pct=float(getattr(s, "twox_signal_max_otm_pct", d.max_otm_pct)),
        breakout_max_premium_pct=float(
            getattr(s, "twox_signal_breakout_max_premium_pct", d.breakout_max_premium_pct)
        ),
        open_setups=bool(getattr(s, "twox_signal_open_setups", d.open_setups)),
        open_gap_min_pct=float(getattr(s, "twox_signal_open_gap_min_pct", d.open_gap_min_pct)),
        best_bands=parse_bands(getattr(s, "twox_signal_best_bands_csv", None), d.best_bands),
        best_sides=_best_sides_from_settings(s, d.best_sides),
        data_gap_s=float(getattr(s, "twox_signal_data_gap_s", d.data_gap_s)),
        predict_follow_pct=float(getattr(s, "twox_signal_predict_follow_pct", d.predict_follow_pct)),
        predict_wait_s=float(getattr(s, "twox_signal_predict_wait_s", d.predict_wait_s)),
        predict_end_hm=str(getattr(s, "twox_signal_predict_end_hm", d.predict_end_hm)),
        predict_ce_lead_max_index15_pct=float(
            getattr(s, "twox_signal_predict_ce_lead_max_index15_pct", d.predict_ce_lead_max_index15_pct)
        ),
        predict_ce_join_min_index_pct=float(
            getattr(s, "twox_signal_predict_ce_join_min_index_pct", d.predict_ce_join_min_index_pct)
        ),
        predict_pe_max_otm_pct=float(getattr(s, "twox_signal_predict_pe_max_otm_pct", d.predict_pe_max_otm_pct)),
        predict_pe_patience_s=float(getattr(s, "twox_signal_predict_pe_patience_s", d.predict_pe_patience_s)),
        predict_pe_max_join_index_pct=float(
            getattr(s, "twox_signal_predict_pe_max_join_index_pct", d.predict_pe_max_join_index_pct)
        ),
        predict_last_buy_hm=str(getattr(s, "twox_signal_predict_last_buy_hm", d.predict_last_buy_hm) or ""),
        predict_pe_max_index_rise60_pct=float(
            getattr(s, "twox_signal_predict_pe_max_index_rise60_pct", d.predict_pe_max_index_rise60_pct)
        ),
        predict_ce_max_rise60_pct=float(
            getattr(s, "twox_signal_predict_ce_max_rise60_pct", d.predict_ce_max_rise60_pct)
        ),
        turn_index_pct=float(getattr(s, "twox_signal_turn_index_pct", d.turn_index_pct)),
        turn_max_otm_pct=float(getattr(s, "twox_signal_turn_max_otm_pct", d.turn_max_otm_pct)),
        max_trades_day=int(getattr(s, "twox_signal_max_trades_day", d.max_trades_day)),
        day_range_from_hm=str(getattr(s, "twox_signal_day_range_from_hm", d.day_range_from_hm)),
        day_range_min_place_pct=float(
            getattr(s, "twox_signal_day_range_min_place_pct", d.day_range_min_place_pct)
        ),
        split_target_pct=int(getattr(s, "twox_signal_split_target_pct", d.split_target_pct)),
        peak_trail_pct=int(getattr(s, "twox_signal_peak_trail_pct", d.peak_trail_pct)),
        peak_crash_pct=float(getattr(s, "twox_signal_peak_crash_pct", d.peak_crash_pct)),
        step_size_pct=int(getattr(s, "twox_signal_step_size_pct", d.step_size_pct)),
        step_margin_pct=float(getattr(s, "twox_signal_step_margin_pct", d.step_margin_pct)),
        predict_pe_buy_2x=bool(getattr(s, "twox_signal_predict_pe_buy_2x", d.predict_pe_buy_2x)),
        best_paused_book=bool(getattr(s, "twox_signal_best_paused_book", d.best_paused_book)),
        near_base_enabled=bool(getattr(s, "twox_signal_near_base_enabled", d.near_base_enabled)),
        sweet_spot_2x_enabled=bool(getattr(s, "twox_signal_sweet_spot_2x_enabled", d.sweet_spot_2x_enabled)),
        near_base_budget_inr=float(getattr(s, "twox_signal_near_base_budget_inr", d.near_base_budget_inr)),
        near_base_min_otm_pct=float(getattr(s, "twox_signal_near_base_min_otm_pct", d.near_base_min_otm_pct)),
        near_base_max_otm_pct=float(getattr(s, "twox_signal_near_base_max_otm_pct", d.near_base_max_otm_pct)),
        near_base_start_hm=str(getattr(s, "twox_signal_near_base_start_hm", d.near_base_start_hm)),
        near_base_end_hm=str(getattr(s, "twox_signal_near_base_end_hm", d.near_base_end_hm)),
        near_base_min_index_open_pct=float(
            getattr(s, "twox_signal_near_base_min_index_open_pct", d.near_base_min_index_open_pct)
        ),
        near_base_min_index_5m_pct=float(
            getattr(s, "twox_signal_near_base_min_index_5m_pct", d.near_base_min_index_5m_pct)
        ),
        near_base_max_trades_day=int(
            getattr(s, "twox_signal_near_base_max_trades_day", d.near_base_max_trades_day)
        ),
        predict_books_enabled=bool(getattr(s, "twox_signal_predict_books_enabled", False)),
        turn_books_enabled=bool(getattr(s, "twox_signal_turn_books_enabled", False)),
        tick_feed_enabled=bool(getattr(s, "twox_signal_tick_feed_enabled", d.tick_feed_enabled)),
        tick_max_age_s=float(getattr(s, "twox_signal_tick_max_age_s", d.tick_max_age_s)),
        tick_feed_interval_s=float(getattr(s, "twox_signal_tick_feed_interval_s", d.tick_feed_interval_s)),
        extra_log_enabled=bool(getattr(s, "twox_signal_extra_log_enabled", d.extra_log_enabled)),
    )


def parse_bands(csv: Any, default: tuple[tuple[str, float, float], ...]) -> tuple[tuple[str, float, float], ...]:
    """ "NIFTY:30-80,SENSEX:100-300" -> (("NIFTY", 30, 80), ("SENSEX", 100, 300)); bad text -> default."""
    if not isinstance(csv, str) or not csv.strip():
        return default
    out = []
    try:
        for part in csv.split(","):
            if not part.strip():
                continue
            sym, rng = part.split(":", 1)
            lo, hi = (float(x) for x in rng.split("-", 1))
            if lo < 0 or hi <= lo:
                return default
            out.append((sym.strip().upper(), lo, hi))
    except (TypeError, ValueError):
        return default
    return tuple(out) or default


def _best_sides_from_settings(s: Any, default: tuple[str, ...]) -> tuple[str, ...]:
    try:
        from app.engines.entry_side_pause import allowed_entry_sides

        return tuple(allowed_entry_sides(s)) or default
    except Exception:
        return default


def in_best_band(p: TwoXParams, symbol: str, premium: float) -> bool:
    """Premium inside the index's best-book band (lo inclusive, hi exclusive). No band: no."""
    for sym, lo, hi in p.best_bands:
        if sym == symbol:
            return lo <= premium < hi
    return False


def _daily_stop_from_settings(s: Any, default: float) -> float:
    """Same daily loss stop the live book uses (25 % of the capital book), else the default."""
    try:
        from app.engines.capital_allocator import resolve_daily_loss_stop_inr

        val = float(resolve_daily_loss_stop_inr(settings=s) or 0.0)
    except Exception:
        val = 0.0
    return val if val > 0 else default


def enabled(settings: Any = None) -> bool:
    s = settings or _settings()
    return bool(getattr(s, "twox_signal_enabled", True))


def owner_ratchet_lock(gain: float) -> Optional[float]:
    """Locked gain (fraction of buy) for a peak gain: 150 -> 130, 200 -> 190, then peak - 10."""
    if gain < 0.5:
        return None
    if gain <= 1.0:
        return 0.30 + 1.2 * (gain - 0.5)
    return gain - 0.10


def exit_floor(p: TwoXParams, buy: float, peak: float) -> Optional[float]:
    """Profit floor (premium) for the paper exit plan, or None before +trail_arm_pct %."""
    if buy <= 0:
        return None
    gain = peak / buy - 1.0
    floor: Optional[float] = None
    if gain >= p.trail_arm_pct / 100.0:
        floor = buy * (1.0 + p.trail_keep * gain)
    if gain >= p.ratchet_from_pct / 100.0:
        lock = owner_ratchet_lock(gain)
        if lock is not None:
            floor = max(floor or 0.0, buy * (1.0 + lock))
    return floor


def stop_premium(p: TwoXParams, symbol: str, buy: float) -> float:
    stop = buy * (1.0 - p.stop_pct / 100.0)
    if symbol == "SENSEX":
        stop = max(stop, buy - p.sensex_stop_cap_pts)
    return stop


def index_points_to_double(premium: float, delta: float, gamma: float) -> Optional[float]:
    """Index points for the premium to double: |delta|*x + 0.5*gamma*x^2 = premium."""
    d = abs(_num(delta))
    g = max(_num(gamma), 0.0)
    prem = _num(premium)
    if prem <= 0 or (d <= 0 and g <= 0):
        return None
    if g <= 1e-9:
        return prem / d
    return (-d + math.sqrt(d * d + 2.0 * g * prem)) / g


def classify_shape(
    *,
    base: float,
    base_age_min: float,
    day_low: float,
    day_high_before: float,
    level: float,
    fell_pct: float,
    pre_range_pct: Optional[float],
    high_hour_before: float,
) -> str:
    """Shape of the launch from data before the trigger (see module docstring)."""
    if day_high_before > 0 and level > day_high_before:
        return "breakout"
    if base > day_low * 1.15 and high_hour_before >= base * 1.25:
        return "dip"
    if fell_pct >= 30.0 and base_age_min <= 5.0:
        return "v"
    if pre_range_pct is not None and pre_range_pct <= 15.0 and base_age_min <= 3.0:
        return "flat_vertical"
    if base_age_min <= 2.0:
        return "fast"
    if base <= day_low * 1.0001:
        return "day_low"
    return "other"



def _range_breakout(hist: Any, ts: float, window_s: float, spot: float) -> Optional[bool]:
    """True when the index is above its highest price of the previous window (not this tick)."""
    if not hist or spot <= 0:
        return None
    prior = [v for t, v in hist if ts - window_s <= t < ts - 0.5]
    if len(prior) < 3:
        return None
    return bool(spot > max(prior))


def _depth_snapshot(key: str, ts: float) -> Optional[dict[str, Any]]:
    """Latest depth sample already kept by the depth shadow, if any. Never fetches."""
    try:
        from app.engines import base_depth_shadow as bd

        dq = bd._depth.get(key)
        if not dq:
            return None
        t, c = dq[-1]
        if ts - t > 120:
            return None
        return c
    except Exception:
        return None


def _lot_and_budget(symbol: str, p: TwoXParams) -> tuple[float, float]:
    """Units per lot and per-trade budget from the live capital book (defaults if unavailable)."""
    lot = 20.0 if symbol == "SENSEX" else 65.0
    budget = p.budget_inr
    try:
        from app.engines.capital_allocator import get_capital_snapshot, lot_multiplier

        lot = float(lot_multiplier(symbol) or lot)
        budget = float(get_capital_snapshot().perTradeCapitalInr or budget)
    except Exception:
        pass
    return lot, budget


def lots_for(p: TwoXParams, fill: float, stop: float, lot: float, budget: float) -> int:
    """Lots the per-trade budget buys (live sizing); capped by ``risk_per_trade_inr`` when > 0."""
    if fill <= 0 or lot <= 0:
        return 0
    lots = budget // (fill * lot)
    if p.risk_per_trade_inr > 0:
        lots = min(lots, p.risk_per_trade_inr // (max(fill - stop, 1e-6) * lot))
    return int(lots)


class _Strike:
    __slots__ = (
        "hist", "mins", "day_high", "day_low", "first_ts", "prev", "armed_below", "early_armed",
    )

    def __init__(self) -> None:
        self.hist: deque[tuple[float, float]] = deque()   # (epoch s, premium), ~90 min kept
        self.mins: deque[tuple[float, float]] = deque()   # rolling-low window, rising prices
        self.day_high = 0.0
        self.day_low = 0.0
        self.first_ts = 0.0
        self.prev = 0.0
        self.armed_below = True
        self.early_armed = True    # own arming before early_until_hm, so 10:00+ launches are unchanged


class TwoXTracker:
    """Detect launches on the tape, label them, follow each to its paper outcome."""

    def __init__(self, params: Optional[TwoXParams] = None) -> None:
        self.p = params or TwoXParams()
        self._day: Optional[str] = None
        self._reset()

    def _reset(self) -> None:
        self._strikes: dict[str, _Strike] = {}
        self._open: dict[str, dict[str, Any]] = {}
        self._follow_rows: dict[int, dict[str, Any]] = {}       # 2X rows followed to 15:15
        # One paper book per (entry type, exit plan): one trade at a time, own daily loss stop.
        self._books: dict[tuple[str, str], dict[str, float]] = {
            (et, plan): {"busy": 0.0, "dayPnl": 0.0} for et in BOOKS for plan in self.p.exit_plans
        }
        self.data_gaps = 0                                      # launches refused: first price after a gap
        self._chain_moved: dict[str, float] = {}                # symbol -> last batch with a price change
        self.signals: list[dict[str, Any]] = []
        self.closed: list[dict[str, Any]] = []
        self.followups: list[dict[str, Any]] = []
        self._live_spot: dict[str, tuple[float, float]] = {}    # symbol -> (epoch s, index price)
        self._spot_hist: dict[str, deque] = {}                  # symbol -> live (epoch s, price), ~1 h
        self._sess: dict[str, dict[str, Any]] = {}              # open setups: per-index 09:15 state
        self._pending: list[dict[str, Any]] = []                # open-setup buys waiting for a price
        self._predict_wait: list[dict[str, Any]] = []           # launches waiting for their follow-through check
        self._pred_track: list[dict[str, Any]] = []             # open prediction scorecard rows
        self.predictions: list[dict[str, Any]] = []              # resolved prediction scorecard rows
        self.predict_counts: dict[str, int] = {
            "confirmed": 0, "noFollowThrough": 0, "dataGap": 0, "noPrice": 0, "notPicked": 0,
            "indexNotJoined": 0, "indexAlreadySliding": 0, "noIndex": 0,
            "tooLateToDouble": 0, "indexRoseLastHour": 0, "alreadyDoubled": 0,
            "notAtDayEnd": 0, "dayRangeUnknown": 0, "maxTradesDay": 0,
        }
        self._turn_armed: dict[str, bool] = {}                   # "symbol:side" -> may signal a turn
        self._day_range: dict[str, list[float]] = {}             # symbol -> [first second, low, high]
        self._day_buys = 0                                       # few-trades account: buys today
        # Near-base CALL books: buys today, the open trade (row + plans still running), skips.
        self._nb_buys: dict[str, int] = {b: 0 for b in NEAR_BASE_BOOKS}
        self._nb_open: dict[str, Optional[dict[str, Any]]] = {b: None for b in NEAR_BASE_BOOKS}
        self._nb_skips: dict[str, dict[str, int]] = {b: {} for b in NEAR_BASE_BOOKS}
        self._nb_late: dict[str, int] = {b: 0 for b in NEAR_BASE_BOOKS}
        self._feat_prev: dict[str, dict[str, float]] = {}         # key -> last seen oi / iv
        self.price_sources: dict[str, int] = {"tick": 0, "tape": 0}
        self.late_by_source: dict[str, int] = {"tick": 0, "tape": 0}

    def _roll(self, now: datetime) -> None:
        day = now.strftime("%Y-%m-%d")
        if day != self._day:
            self._day = day
            self._reset()

    # ----------------------------------------------------------------- tape
    def observe(
        self,
        now: datetime,
        contracts: Iterable[Mapping[str, Any]],
        greeks_for: Any = None,
        index_open_for: Any = None,
        prev_close_for: Any = None,
    ) -> list[dict[str, Any]]:
        now = _ist(now)
        self._roll(now)
        ts = now.timestamp()
        hm = _hm(now)
        out: list[dict[str, Any]] = []
        prices: dict[str, float] = {}
        meta: dict[str, Mapping[str, Any]] = {}
        for c in contracts or []:
            key = str(c.get("key") or "")
            px = _num(c.get("premium"))
            if not key or px <= 0:
                continue
            prices[key] = px
            meta[key] = c
            src = "tick" if c.get("priceSource") == "tick" else "tape"
            self.price_sources[src] = self.price_sources.get(src, 0) + 1
            # Index price from live chain rows only. Archived-strike fallback rows keep the index
            # price from when the strike was archived (can be hours old), so it is never used.
            if not c.get("archivedTickFallback"):
                spot = _num(c.get("spot"))
                if spot > 0:
                    self._live_spot[key.split(":")[0]] = (ts, spot)
        range_from = _hm_sod(self.p.day_range_from_hm)
        for sym, (seen_ts, spot) in self._live_spot.items():
            if seen_ts != ts:
                continue
            if _sod(now) >= range_from:
                rng = self._day_range.setdefault(sym, [_sod(now), spot, spot])
                rng[1], rng[2] = min(rng[1], spot), max(rng[2], spot)
            hist = self._spot_hist.setdefault(sym, deque())
            if hist and hist[-1][0] == ts:
                hist[-1] = (ts, spot)
            else:
                hist.append((ts, spot))
            while hist and ts - hist[0][0] > max(2 * self.p.index_move_window_s, HOUR_S) + 120.0:
                hist.popleft()
        # 1) follow open signals first (a strike can re-signal only after its last one closes)
        for key in list(self._open):
            row = self._open[key]
            px = prices.get(row["key"])
            closed = self._follow(row, px, now, hm)
            if closed is not None:
                out.append(closed)
                del self._open[key]
        # 1b) follow every 2X signal to 15:15 for the target exits (+50 %, 2x) and peak after signal
        for rid in list(self._follow_rows):
            done = self._follow_targets(self._follow_rows[rid], prices.get(self._follow_rows[rid]["key"]), now, hm)
            if done is not None:
                out.append(done)
                del self._follow_rows[rid]
        # 1b2) prediction scorecard: did each UP / NO call come true?
        out += self._follow_predictions(prices, now, hm)
        # 1c) open-window paper setups (gap fade at 09:15:30, 09:15-09:20 range break to 10:00)
        if self.p.open_setups:
            out += self._open_setups(now, ts, prices, prev_close_for)
        # 2) update every strike and look for fresh launches. Contracts the budget cannot buy
        #    even one lot of (deep ITM, often stale prices) are tracked but never signal.
        sizing: dict[str, tuple[float, float]] = {}
        opens: dict[str, float] = {}
        new_rows: list[dict[str, Any]] = []
        frozen = self._chain_resumed(prices, ts)
        for key, px in prices.items():
            st = self._strikes.get(key)
            if st is None:
                st = self._strikes[key] = _Strike()
                st.first_ts = ts
                c = meta[key]
                st.day_low = _num(c.get("sessionLow")) or px
                st.day_high = _num(c.get("sessionPeak"))
            row = None
            # Data gap (CALL / PUT alike): the strike missing from the feed for data_gap_s, or its
            # index's chain just resumed after a freeze. This first new price only updates the
            # strike; it can never launch.
            gap_s = self.p.data_gap_s
            stale = gap_s > 0 and (
                key.split(":", 1)[0] in frozen or (bool(st.hist) and ts - st.hist[-1][0] > gap_s)
            )
            # Before early_until_hm a strike's followed row lives under "early:<key>", so a morning
            # signal never stops the same strike from launching for the 10:00+ books.
            okey = f"early:{key}" if hm < self.p.early_until_hm else key
            if okey not in self._open and self.p.start_hm <= hm <= self.p.end_hm:
                sym = key.split(":", 1)[0]
                if sym not in sizing:
                    sizing[sym] = _lot_and_budget(sym, self.p)
                lot, budget = sizing[sym]
                if px * lot <= budget:
                    row = self._check_launch(
                        key, st, px, ts, now, meta[key], greeks_for, lot, budget, index_open_for, opens,
                        stale=stale,
                    )
            st.hist.append((ts, px))
            while st.hist and ts - st.hist[0][0] > 95 * 60:
                st.hist.popleft()
            while st.mins and st.mins[-1][1] >= px:
                st.mins.pop()
            st.mins.append((ts, px))
            st.day_high = max(st.day_high, px)
            st.day_low = min(st.day_low, px) if st.day_low > 0 else px
            st.prev = px
            if row is not None:
                if row.get("late"):
                    src = row.get("priceSource") or "tape"
                    self.late_by_source[src] = self.late_by_source.get(src, 0) + 1
                if self.p.extra_log_enabled:
                    try:
                        row["extra"] = self._extra_features(key, meta[key], ts, now)
                    except Exception:  # logging must never stop detection
                        row["extra"] = None
                self._open[okey] = row
                self.signals.append(row)
                if row["grade"] == "2X":
                    self._follow_rows[id(row)] = row
                new_rows.append(row)
        self._pick_best(new_rows, ts)
        entries: list[dict[str, Any]] = []
        if self.p.predict_books_enabled:
            entries += self._predict_step(new_rows, prices, frozen, now, ts)
        if self.p.turn_books_enabled:
            entries += self._turn_step(prices, meta, frozen, now, ts)
        self._near_base_follow(now)
        self._near_base_step(new_rows, meta, now, ts)
        out += [self._public(r, "signal") for r in new_rows]
        out += [self._public(r, "signal") for r in entries]
        return out

    def _chain_resumed(self, prices: Mapping[str, float], ts: float) -> set[str]:
        """Indices whose chain moved again after data_gap_s with no price change on any of its
        strikes (frozen feed). Needs freeze_min_strikes strikes in the batch to judge a chain."""
        gap_s = self.p.data_gap_s
        moved: dict[str, bool] = {}
        count: dict[str, int] = {}
        for key, px in prices.items():
            sym = key.split(":", 1)[0]
            count[sym] = count.get(sym, 0) + 1
            st = self._strikes.get(key)
            if st is None or st.prev != px:
                moved[sym] = True
        out: set[str] = set()
        for sym, n in count.items():
            if not moved.get(sym):
                continue
            last = self._chain_moved.get(sym)
            if gap_s > 0 and last is not None and ts - last > gap_s and n >= self.p.freeze_min_strikes:
                out.add(sym)
            self._chain_moved[sym] = ts
        return out

    def _pick_best(self, rows: list[dict[str, Any]], ts: float) -> None:
        """Best book: one trade at a time across both indices. Of the eligible signals in this
        batch, the one nearest the money (CALL / PUT alike) goes to every free exit plan. The
        side paused on live gets the same pick in its own paper book (best_paused)."""
        self._pick_into(rows, ts, BEST_BOOK, "_best", "bestSkip")
        self._pick_into(rows, ts, BEST_PAUSED_BOOK, "_bestPaused", "bestPausedSkip")

    def _pick_into(
        self, rows: list[dict[str, Any]], ts: float, book: str, flag: str, skip_key: str
    ) -> None:
        cands = [r for r in rows if r.get(flag)]
        if not cands:
            return
        if self.p.max_trades_day > 0:              # the few-trades account does all the buying
            for r in cands:
                r[skip_key] = "few_trades"
            return
        cands.sort(key=lambda r: (abs(_num(r.get("otmPct"))) if r.get("otmPct") is not None else 99.0, r["key"]))
        p = self.p
        plans: list[str] = []
        stopped = False
        for plan in p.exit_plans:
            b = self._books[(book, plan)]
            if p.daily_stop_inr > 0 and b["dayPnl"] <= -p.daily_stop_inr:
                stopped = True
                continue
            if ts >= b["busy"]:
                b["busy"] = float("inf")
                plans.append(plan)
        pick = cands[0]
        if plans:
            pick["books"][book] = plans
            for r in cands[1:]:
                r[skip_key] = "not_best_pick"
        else:
            for r in cands:
                r[skip_key] = "daily_stop" if stopped else "book_busy"

    def _predict_step(
        self,
        new_rows: list[dict[str, Any]],
        prices: Mapping[str, float],
        frozen: set[str],
        now: datetime,
        ts: float,
    ) -> list[dict[str, Any]]:
        """Predict book (CALL / PUT alike): 2X launches now; other launches only on follow-through.

        A waiting launch is checked on the first batch >= predict_wait_s after it: bought at that
        price (+ entry slip) if it is >= predict_follow_pct % above its launch fill, else dropped.
        A PUT launch is not dropped yet: it is looked at on every batch until predict_pe_patience_s
        after the launch, and judged at the first price that far up (see PREDICT_BOOKS); it is dropped
        early only when it trades at its stop.
        Not judged on the first price after a frozen chain (data gap). One trade at a time across
        both indices, nearest the money first; the launch's stop is kept."""
        p = self.p
        cands: list[tuple[float, str, dict[str, Any], Optional[float]]] = []
        keep: list[dict[str, Any]] = []
        for w in self._predict_wait:
            row = w["row"]
            if ts < w["due"]:
                keep.append(w)
                continue
            px = prices.get(row["key"])
            if px is None:
                if ts - max(w["due"], w.get("seen", 0.0)) < max(p.predict_wait_s / 2.0, 30.0):
                    keep.append(w)
                else:
                    self.predict_counts["noPrice"] += 1
                continue
            if row["key"].split(":", 1)[0] in frozen:
                self.predict_counts["dataGap"] += 1
                continue
            if px >= row["fillPremium"] * (1.0 + p.predict_follow_pct / 100.0):
                why = self._predict_index_check(row, ts) or self._predict_loss_rule(row, now, ts, px)
                if why is None:
                    self.predict_counts["confirmed"] += 1
                    cands.append((_otm_rank(row), row["key"], row, px))
                    self._track_prediction(row, "up", "follow_through", px, now)
                else:
                    self.predict_counts[why] += 1
                    self._track_prediction(row, "no", why, px, now)
            elif ts < w.get("until", 0.0) and px > _num(row.get("stopPremium")):
                w["seen"] = ts                                 # PUT: slower climb, keep watching
                keep.append(w)
            else:
                self.predict_counts["noFollowThrough"] += 1
                self._track_prediction(row, "no", "no_follow_through", px, now)
        self._predict_wait = keep
        for r in new_rows:
            kind = r.get("_predict")
            if kind == "now":
                why = self._predict_loss_rule(r, now, ts, _num(r.get("observedPremium")))
                if why is None:
                    cands.append((_otm_rank(r), r["key"], r, None))
                    self._track_prediction(r, "up", "2x_launch", _num(r.get("observedPremium")), now)
                else:
                    r["predictSkip"] = why
                    self.predict_counts[why] += 1
                    self._track_prediction(r, "no", why, _num(r.get("observedPremium")), now)
            elif kind == "wait":
                patience = p.predict_pe_patience_s if r.get("side") == "PUT" else 0.0
                self._predict_wait.append({"row": r, "due": ts + p.predict_wait_s, "until": ts + patience})
            elif r.get("predictSkip") in PREDICT_RULE_SKIPS:
                self._track_prediction(r, "no", r["predictSkip"], _num(r.get("observedPremium")), now)
        entries: list[dict[str, Any]] = []
        for side, book in PREDICT_BOOKS.items():
            mine = sorted((c for c in cands if c[2].get("side") == side), key=lambda c: (c[0], c[1]))
            if mine:
                entries += self._predict_pick(book, mine, now, ts)
        return entries

    def _predict_pick(
        self,
        book: str,
        cands: list[tuple[float, str, dict[str, Any], Optional[float]]],
        now: datetime,
        ts: float,
    ) -> list[dict[str, Any]]:
        """One side's predict / turn book: the first candidate (nearest the money) takes the free
        plans. As one account (max_trades_day > 0) the four books share the slot, the daily stop and
        the number of buys a day, and only the trades that pass the day-end check are looked at."""
        p = self.p
        cands = [c for c in cands if self._day_end_ok(book, c[2], ts, launch=c[3] is None)]
        if not cands:
            return []
        account = p.max_trades_day > 0
        plans: list[str] = []
        stopped = False
        for plan in p.exit_plans:
            slots = [self._books[(b, plan)] for b in (ACCOUNT_BOOKS if account else (book,))]
            if p.daily_stop_inr > 0 and sum(b["dayPnl"] for b in slots) <= -p.daily_stop_inr:
                stopped = True
                continue
            if all(ts >= b["busy"] for b in slots):
                plans.append(plan)
        full = account and self._day_buys >= p.max_trades_day
        if full or (account and p.exit_plans[-1] not in plans):
            plans = []                                         # day's trades done, or one still open
        entries: list[dict[str, Any]] = []
        picked = False
        for _rank, _key, row, px in cands:
            if plans and not picked:
                got: Optional[dict[str, Any]] = row
                if px is None:
                    row["books"][book] = list(plans)
                else:
                    got = self._predict_entry(row, px, now, list(plans), book)
                    if got is not None:
                        entries.append(got)
                if got is not None:
                    picked = True
                    self._day_buys += 1
                    place = self._day_place(str(got["symbol"]), str(got["side"]), ts)
                    got["dayPlacePct"] = round(place, 1) if place is not None else None
                    for plan in plans:
                        self._books[(book, plan)]["busy"] = float("inf")
                    continue
            if full:
                reason = "max_trades_day"
                self.predict_counts["maxTradesDay"] += 1
            else:
                reason = "not_best_pick" if picked else ("daily_stop" if stopped else "book_busy")
            if px is None:
                row["predictSkip"] = reason
            else:
                self.predict_counts["notPicked"] += 1
        return entries

    def _day_place(self, sym: str, side: str, ts: float) -> Optional[float]:
        """Where the index is in its own range since day_range_from_hm, our way, in %: 100 = at the
        highest price (CALL) / the lowest (PUT). None = unknown: no fresh index price, no range yet,
        or the tracker first saw the index too late to know the range (restart without memory)."""
        rng, spot = self._day_range.get(sym), self._index_spot(sym, ts)
        if rng is None or spot <= 0 or rng[2] <= rng[1]:
            return None
        if rng[0] > _hm_sod(self.p.day_range_from_hm) + DAY_RANGE_SLACK_S:
            return None
        done = spot - rng[1] if side == "CALL" else rng[2] - spot
        return round(done / (rng[2] - rng[1]) * 100.0, 6)

    def _day_end_ok(self, book: str, row: dict[str, Any], ts: float, *, launch: bool) -> bool:
        """Day-end check at the moment of the buy (CALL / PUT mirrored; see ACCOUNT_BOOKS)."""
        need = self.p.day_range_min_place_pct
        if need <= 0 or book in DAY_END_EXEMPT:
            return True
        place = self._day_place(str(row["symbol"]), str(row["side"]), ts)
        if place is not None and place >= need:
            return True
        why = "dayRangeUnknown" if place is None else "notAtDayEnd"
        self.predict_counts[why] += 1
        if launch:
            row["predictSkip"] = why
        return False

    def _predict_loss_rule(
        self, row: Mapping[str, Any], now: datetime, ts: float, px: float = 0.0
    ) -> Optional[str]:
        """Loss rules at the moment of the buy (see PREDICT_BOOKS). None = may buy. In the first
        hour of the day there is no price an hour ago, so the PUT rule cannot block. ``px`` = the
        option's price now, for the CALL "already doubled" rule (0 = not judged)."""
        p = self.p
        if p.predict_last_buy_hm and _hm(now) >= p.predict_last_buy_hm:
            return "tooLateToDouble"
        if row.get("side") == "PUT" and p.predict_pe_max_index_rise60_pct > 0:
            sym = str(row.get("symbol") or row["key"].split(":", 1)[0])
            now_px, ago = self._index_spot(sym, ts), self._index_spot_ago(sym, ts, HOUR_S)
            if now_px > 0 and ago > 0 and round((now_px / ago - 1.0) * 100.0, 6) > p.predict_pe_max_index_rise60_pct:
                return "indexRoseLastHour"
        if row.get("side") == "CALL" and p.predict_ce_max_rise60_pct > 0 and px > 0:
            st = self._strikes.get(row["key"])
            low = min((v for t, v in st.hist if ts - t <= HOUR_S), default=0.0) if st else 0.0
            if low > 0 and round((px / low - 1.0) * 100.0, 6) >= p.predict_ce_max_rise60_pct:
                return "alreadyDoubled"
        return None

    def _turn_step(
        self, prices: Mapping[str, float], meta: Mapping[str, Mapping[str, Any]], frozen: set[str],
        now: datetime, ts: float,
    ) -> list[dict[str, Any]]:
        """Index-turn books (paper, CALL / PUT mirrored): buy early, on the index and not on a jump of
        the option. The first time the index is turn_index_pct % under its highest price of the last
        hour (PUT) / over its lowest (CALL), buy the option nearest the money that is inside its index
        band and < turn_max_otm_pct % out of the money. The index must come back to a third of that
        move before it can signal again. Same hours, last-buy time and PUT "index rose for an hour"
        rule as the predict books; one trade at a time per side with its own daily stop."""
        p = self.p
        if p.turn_index_pct <= 0:
            return []
        hm = _hm(now)
        open_ts = ts - (now.hour * 3600 + now.minute * 60 + now.second + now.microsecond / 1e6 - OPEN_SOD)
        cands: dict[str, list[tuple[float, str, dict[str, Any], Optional[float]]]] = {}
        for sym, (seen_ts, spot) in self._live_spot.items():
            if seen_ts != ts or ts < open_ts or sym in frozen:
                continue
            hour = [v for t, v in self._spot_hist.get(sym, ()) if ts - t <= HOUR_S and t >= open_ts]
            for side in TURN_BOOKS:
                sgn = 1.0 if side == "CALL" else -1.0
                turned = round((spot / (min(hour) if side == "CALL" else max(hour)) - 1.0) * 100.0 * sgn, 6)
                k = f"{sym}:{side}"
                if turned <= p.turn_index_pct / 3.0:
                    self._turn_armed[k] = True
                    continue
                if turned < p.turn_index_pct or not self._turn_armed.get(k, True):
                    continue
                self._turn_armed[k] = False          # one signal per turn, bought or not
                if not p.early_until_hm <= hm <= p.predict_end_hm:
                    continue
                row = self._turn_row(sym, side, spot, turned, prices, meta, now)
                if row is not None and self._predict_loss_rule(row, now, ts) is None:
                    cands.setdefault(side, []).append((_otm_rank(row), row["key"], row, None))
        out: list[dict[str, Any]] = []
        for side, mine in cands.items():
            self._predict_pick(TURN_BOOKS[side], sorted(mine, key=lambda c: (c[0], c[1])), now, ts)
            for _rank, _key, row, _px in mine:
                if not row["books"]:
                    continue                          # the book was busy or stopped for the day
                self.signals.append(row)
                self._open[f"{TURN_BOOKS[side]}:{row['key']}:{row['signalAt']}"] = row
                self._follow_rows[id(row)] = row
                out.append(row)
        return out

    def _turn_row(
        self, sym: str, side: str, spot: float, turned: float, prices: Mapping[str, float],
        meta: Mapping[str, Mapping[str, Any]], now: datetime,
    ) -> Optional[dict[str, Any]]:
        """The option an index turn buys (nearest the money, from this batch's live prices), or None."""
        p = self.p
        sgn = 1.0 if side == "CALL" else -1.0
        lot, budget = _lot_and_budget(sym, p)
        best: Optional[tuple[float, str, float, float, float, int, float]] = None
        for key, px in prices.items():
            if not key.startswith(f"{sym}:{side}:") or meta[key].get("archivedTickFallback"):
                continue
            strike = _num(key.split(":")[2])
            fill = px * (1.0 + p.entry_slip_pct / 100.0)
            if strike <= 0 or not in_best_band(p, sym, fill):
                continue
            otm = (strike - spot) / spot * 100.0 * sgn
            if otm >= p.turn_max_otm_pct:
                continue
            stop = stop_premium(p, sym, fill)
            lots = lots_for(p, fill, stop, lot, budget)
            if lots >= 1 and (best is None or (abs(otm), key) < best[:2]):
                best = (abs(otm), key, px, fill, stop, lots, otm)
        if best is None:
            return None
        _rank, key, px, fill, stop, lots, otm = best
        return {
            "event": EVENT,
            "entryKind": "index_turn",
            "key": key,
            "symbol": sym,
            "side": side,
            "strike": _num(key.split(":")[2]),
            "shape": "turn",
            "grade": "2X",
            "signalAt": now.isoformat(),
            "observedPremium": round(px, 2),
            "fillPremium": round(fill, 2),
            "fillGapPct": 0.0,
            "late": False,
            "solo": False,
            "books": {},
            "skipReasons": [],
            "predictSkip": None,
            "stopPremium": round(stop, 2),
            "entryTypes": [],
            "indexTurnPct": round(turned, 3),
            "indexSpot": round(spot, 2),
            "otmPct": round(otm, 2),
            "lotUnits": int(lot),
            "lots": lots,
            "budgetInr": round(budget, 2),
            "riskInr": round(max(fill - stop, 0.0) * lot * lots, 2),
            "peak": fill,
            "last": px,
            "_tgt": {k: {"done": False} for k in p.target_keys},
            "_peakAll": fill,
            "_lastAll": px,
        }

    def _predict_index_check(self, row: Mapping[str, Any], ts: float) -> Optional[str]:
        """Index move (our way) from the launch to the follow-through check. None = passes.
        CALL: the index must join (>= predict_ce_join_min_index_pct). PUT: the index must not
        already be sliding (< predict_pe_max_join_index_pct): the put premium leads."""
        p = self.p
        side = row.get("side")
        need = p.predict_ce_join_min_index_pct if side == "CALL" else p.predict_pe_max_join_index_pct
        if need <= 0:
            return None
        s0 = _num(row.get("indexSpot"))
        s1 = self._index_spot(str(row.get("symbol") or row["key"].split(":", 1)[0]), ts)
        if s0 <= 0 or s1 <= 0:
            return "noIndex"
        move = round((s1 / s0 - 1.0) * 100.0 * (1.0 if side == "CALL" else -1.0), 6)   # % (no float edge)
        if side == "CALL":
            return None if move >= need else "indexNotJoined"
        return None if move < need else "indexAlreadySliding"

    def _track_prediction(
        self, row: Mapping[str, Any], call: str, basis: str, px: float, now: datetime
    ) -> None:
        if px <= 0:
            return
        fill = _num(row.get("fillPremium"))
        self._pred_track.append({
            "event": EVENT,
            "status": "prediction",
            "key": row["key"],
            "symbol": row.get("symbol"),
            "side": row.get("side"),
            "call": call,
            "basis": basis,
            "launchAt": row.get("signalAt"),
            "checkAt": now.isoformat(),
            "checkPremium": round(px, 2),
            "followPct": round((px / fill - 1.0) * 100.0, 2) if fill > 0 else None,
            "outcome": {k: None for k, _up, _dn in PREDICT_LEVELS},
            "_peak": px,
            "_low": px,
        })

    def _follow_predictions(
        self, prices: Mapping[str, float], now: datetime, hm: str
    ) -> list[dict[str, Any]]:
        """Resolve scorecard rows: each level is "up" (reached first), "down" (fell first) or, at
        15:15, "none". A row is published once every level is decided or at 15:15."""
        flat = hm >= self.p.flat_hm
        done: list[dict[str, Any]] = []
        keep: list[dict[str, Any]] = []
        for t in self._pred_track:
            px = prices.get(t["key"])
            if px is not None and now.isoformat() > t["checkAt"]:
                p0 = t["checkPremium"]
                t["_peak"] = max(t["_peak"], px)
                t["_low"] = min(t["_low"], px)
                for k, up, dn in PREDICT_LEVELS:
                    if t["outcome"][k] is None:
                        if px >= p0 * (1.0 + up):
                            t["outcome"][k] = "up"
                        elif px <= p0 * (1.0 - dn):
                            t["outcome"][k] = "down"
            if flat or all(v is not None for v in t["outcome"].values()):
                for k in t["outcome"]:
                    if t["outcome"][k] is None:
                        t["outcome"][k] = "none"
                row = {k: v for k, v in t.items() if not k.startswith("_")}
                row["maxGainPct"] = round((t["_peak"] / t["checkPremium"] - 1.0) * 100.0, 2)
                row["maxDropPct"] = round((t["_low"] / t["checkPremium"] - 1.0) * 100.0, 2)
                row["resolvedAt"] = now.isoformat()
                self.predictions.append(row)
                done.append(row)
            else:
                keep.append(t)
        self._pred_track = keep
        return done

    def _predict_entry(
        self, launch: Mapping[str, Any], px: float, now: datetime, plans: list[str], book: str
    ) -> Optional[dict[str, Any]]:
        """Paper buy after a follow-through: a new 2X row at the confirm price, the launch's stop."""
        p = self.p
        fill = px * (1.0 + p.entry_slip_pct / 100.0)
        stop = _num(launch.get("stopPremium"))
        lot = _num(launch.get("lotUnits"))
        budget = _num(launch.get("budgetInr"))
        lots = lots_for(p, fill, stop, lot, budget)
        if lots < 1 or fill <= stop:
            return None
        row: dict[str, Any] = {k: v for k, v in launch.items() if not k.startswith("_") and k not in ("peak", "last")}
        row.update({
            "grade": "2X",
            "entryKind": "follow_through",
            "signalAt": now.isoformat(),
            "launchAt": launch["signalAt"],
            "launchFill": launch["fillPremium"],
            "followPct": round((px / launch["fillPremium"] - 1.0) * 100.0, 2),
            "observedPremium": round(px, 2),
            "fillPremium": round(fill, 2),
            "fillGapPct": 0.0,
            "late": False,
            "solo": False,
            "books": {book: plans},
            "typeSkips": {},
            "bestSkip": None,
            "bestPausedSkip": None,
            "predictSkip": None,
            "lots": lots,
            "riskInr": round(max(fill - stop, 0.0) * lot * lots, 2),
            "peak": fill,
            "last": px,
            "_tgt": {k: {"done": False} for k in p.target_keys},
            "_peakAll": fill,
            "_lastAll": px,
        })
        self.signals.append(row)
        self._open[f"{book}:{row['key']}"] = row
        self._follow_rows[id(row)] = row
        return row

    def _check_launch(
        self,
        key: str,
        st: _Strike,
        px: float,
        ts: float,
        now: datetime,
        c: Mapping[str, Any],
        greeks_for: Any,
        lot: float,
        budget: float,
        index_open_for: Any = None,
        opens: Optional[dict[str, float]] = None,
        stale: bool = False,
    ) -> Optional[dict[str, Any]]:
        p = self.p
        if ts - st.first_ts < p.low_window_minutes * 60.0 or not st.hist:
            return None
        lo_ts = ts - p.low_window_minutes * 60.0
        while st.mins and st.mins[0][0] < lo_ts:
            st.mins.popleft()
        if not st.mins:
            return None
        base_ts, base = st.mins[0]
        if base < p.min_premium:
            return None
        trig = base * (1.0 + p.launch_pct / 100.0)
        early_win = _hm(now) < p.early_until_hm
        if px < trig:
            if early_win:
                st.early_armed = True
            else:
                st.armed_below = True
            return None
        if not (st.early_armed if early_win else st.armed_below) or st.prev >= trig:
            return None          # not a fresh touch: already above the launch level
        if early_win:
            st.early_armed = False
        else:
            st.armed_below = False
        if stale:
            self.data_gaps += 1   # first price after a data gap: disarmed, must dip and launch again
            return None
        day_high_before = st.day_high
        level = max(trig, day_high_before) if px > day_high_before > 0 else trig
        base_age = (ts - base_ts) / 60.0
        before_base = [x for x in st.hist if base_ts - 20 * 60 <= x[0] <= base_ts]
        fell = (max(x[1] for x in before_base) / base - 1.0) * 100.0 if before_base else 0.0
        pre = [x[1] for x in st.hist if base_ts - 30 * 60 <= x[0] <= base_ts]
        pre_rng = (max(pre) / min(pre) - 1.0) * 100.0 if len(pre) >= 5 and min(pre) > 0 else None
        hour = [x[1] for x in st.hist if base_ts - 60 * 60 <= x[0] < base_ts]
        shape = classify_shape(
            base=base,
            base_age_min=base_age,
            day_low=st.day_low or base,
            day_high_before=day_high_before,
            level=px,
            fell_pct=fell,
            pre_range_pct=pre_rng,
            high_hour_before=max(hour) if hour else base,
        )
        sym, side, strike = (key.split(":") + ["", "", ""])[:3]
        fill = px * (1.0 + p.entry_slip_pct / 100.0)
        gap = (px / level - 1.0) * 100.0 if level > 0 else 0.0
        stop = stop_premium(p, sym, fill)
        greeks = {}
        if callable(greeks_for):
            try:
                greeks = greeks_for(sym, side, _num(strike)) or {}
            except Exception:
                greeks = {}
        pts2x = index_points_to_double(fill, greeks.get("delta", 0.0), greeks.get("gamma", 0.0))
        spot = self._index_spot(sym, ts)
        late = gap > p.max_fill_gap_pct
        lots = lots_for(p, fill, stop, lot, budget)
        sgn = 1.0 if side == "CALL" else -1.0
        # Index move since the 09:15 open in this signal's direction (CALL: up, PUT: down).
        from_open = None
        index_open = self._index_open(sym, index_open_for, opens)
        if index_open > 0 and spot > 0:
            from_open = (spot / index_open - 1.0) * 100.0 * sgn
        # Skip-rule inputs, both in this signal's direction: the index move over the last
        # 5 minutes (CALL: up is +, PUT: down is +) and how far the strike is out of the money.
        move5 = otm = None
        ago = self._index_spot_ago(sym, ts, p.index_move_window_s)
        if spot > 0 and ago > 0:
            move5 = (spot / ago - 1.0) * 100.0 * sgn
        if spot > 0 and _num(strike) > 0:
            otm = (_num(strike) - spot) / spot * 100.0 * sgn
        skip: list[str] = []
        if p.skip_rules:
            if move5 is not None and move5 < 0:
                skip.append("index_against_5m")
            if otm is not None and otm > p.max_otm_pct:
                skip.append("far_otm")
        entry_types = []
        if shape == "breakout":
            entry_types.append("breakout")
        if from_open is not None and from_open >= p.with_day_min_index_pct and shape != "fast":
            entry_types.append("with_day")
        # Before early_until_hm (10:00) a breakout / with-day launch goes to its own "early" books,
        # so the morning is covered without displacing the 10:00+ books. Its kinds stay on the row.
        kinds = list(entry_types)
        early = bool(kinds) and early_win
        if early:
            entry_types = ["early"]
        # Breakout books that need a big move (breakout_expensive_plans: trail, sell at 2x), CALL and
        # PUT the same: an option costing >= breakout_max_premium_pct % of the index needs a bigger
        # index move than a normal day gives to double (37 days: 4 % of those breakouts doubled, 45 %
        # of the cheaper ones; the +50 % book still profits from them). Keyed "entry type:plan".
        # Unknown index price: no judgement, no skip.
        prem_pct = fill / spot * 100.0 if spot > 0 else None
        type_skip: dict[str, list[str]] = {}
        if (
            p.skip_rules
            and "breakout" in kinds
            and p.breakout_max_premium_pct > 0
            and prem_pct is not None
            and prem_pct >= p.breakout_max_premium_pct
        ):
            # Early books: only a breakout-only launch is judged expensive (with-day has no such rule).
            book = "breakout" if not early else ("early" if "with_day" not in kinds else "")
            for plan in p.breakout_expensive_plans if book else ():
                type_skip[f"{book}:{plan}"] = ["expensive"]
        # 2X = an entry type the book can actually buy (>= 1 lot inside the risk and budget limits).
        grade = "2X" if entry_types and lots >= 1 else "WATCH"
        # Paper books: on-time 2X signals only. Each (entry type, exit plan) book holds one trade
        # at a time and takes no new trade once its realised loss today reaches the daily stop.
        books: dict[str, list[str]] = {}
        if grade == "2X" and not late and not skip and p.max_trades_day <= 0:
            for et in entry_types:
                for plan in p.exit_plans:
                    if type_skip.get(f"{et}:{plan}"):
                        continue
                    b = self._books[(et, plan)]
                    under_stop = p.daily_stop_inr <= 0 or b["dayPnl"] > -p.daily_stop_inr
                    if ts >= b["busy"] and under_stop:
                        b["busy"] = float("inf")
                        books.setdefault(et, []).append(plan)
        # solo = the original breakout book with the trail exit (unchanged meaning).
        solo = "trail" in books.get("breakout", [])
        # Best book candidate (picked in _pick_best after the whole batch is seen): 10:00+ on-time
        # 2X breakout / with-day signal, no skip rule, side allowed, premium inside its index band.
        best_skip = None
        if grade == "2X" and not late and entry_types and not early:
            if skip:
                best_skip = "skip_rules"
            elif side not in p.best_sides:
                best_skip = "side_paused"
            elif not in_best_band(p, sym, fill):
                best_skip = "premium_band"
        # Paused-side paper best book: the same pick rules, for the side live trading has paused.
        best_paused = bool(
            best_skip == "side_paused" and p.best_paused_book and in_best_band(p, sym, fill)
        )
        # Predict book candidate (one book per side, paper, see PREDICT_BOOKS): an on-time launch from
        # early_until_hm (10:00) to predict_end_hm, premium inside its index band, >= 1 lot.
        predict = predict_skip = None
        index15 = None
        ago15 = self._index_spot_ago(sym, ts, 900.0)
        if spot > 0 and ago15 > 0:
            index15 = round((spot / ago15 - 1.0) * 100.0 * sgn, 6)
        if (
            not late and not early_win and _hm(now) <= p.predict_end_hm and lots >= 1
            and in_best_band(p, sym, fill)
        ):
            buy_now = p.predict_ce_buy_2x if side == "CALL" else p.predict_pe_buy_2x
            if grade == "2X" and buy_now:
                predict = "now"
            elif grade == "2X":
                predict_skip = "put_2x_not_bought"
            elif p.predict_follow_pct <= 0 or p.predict_wait_s <= 0:
                pass
            elif side == "CALL" and p.predict_ce_lead_max_index15_pct > 0 and (
                index15 is not None and index15 >= p.predict_ce_lead_max_index15_pct
            ):
                predict_skip = "index_already_ran"
            elif side == "PUT" and p.predict_pe_max_otm_pct > 0 and (
                otm is None or otm >= p.predict_pe_max_otm_pct
            ):
                predict_skip = "far_from_money"
            else:
                predict = "wait"
        targets: dict[str, dict[str, Any]] = {}
        if grade == "2X":
            targets = {k: {"done": False} for k in p.target_keys}
        return {
            "event": EVENT,
            "key": key,
            "symbol": sym,
            "side": side,
            "strike": _num(strike),
            "shape": shape,
            "grade": grade,
            "signalAt": now.isoformat(),
            "basePremium": round(base, 2),
            "baseAgeMin": round(base_age, 1),
            "launchLevel": round(level, 2),
            "observedPremium": round(px, 2),
            "fillPremium": round(fill, 2),
            "fillGapPct": round(gap, 2),
            "late": late,
            "solo": solo,
            "books": books,
            "skipReasons": skip,
            "typeSkips": type_skip,
            "bestSkip": best_skip,
            "_best": grade == "2X" and not late and bool(entry_types) and not early and best_skip is None,
            "_bestPaused": best_paused,
            "bestPausedSkip": None,
            "_predict": predict,
            "predictSkip": predict_skip,
            "indexMove15mPct": round(index15, 3) if index15 is not None else None,
            "premiumPctOfIndex": round(prem_pct, 3) if prem_pct is not None else None,
            "indexMove5mPct": round(move5, 3) if move5 is not None else None,
            "otmPct": round(otm, 2) if otm is not None else None,
            "stopPremium": round(stop, 2),
            "dayHighBefore": round(day_high_before, 2),
            "dayLow": round(st.day_low, 2),
            "fellPct": round(fell, 1),
            "entryTypes": entry_types,
            "earlyKinds": kinds if early else [],
            "indexFromOpenPct": round(from_open, 3) if from_open is not None else None,
            "ranFromLowPct": round((px / st.day_low - 1.0) * 100.0, 1) if st.day_low > 0 else None,
            "indexSpot": round(spot, 2),
            "delta": round(_num(greeks.get("delta")), 4) if greeks else None,
            "gamma": round(_num(greeks.get("gamma")), 6) if greeks else None,
            "greeksSource": greeks.get("source") if greeks else None,
            "indexPtsTo2x": round(pts2x, 1) if pts2x is not None else None,
            "indexPctTo2x": round(pts2x / spot * 100.0, 3) if pts2x is not None and spot > 0 else None,
            "lotUnits": int(lot),
            "lots": lots,
            "budgetInr": round(budget, 2),
            "riskInr": round(max(fill - stop, 0.0) * lot * lots, 2),
            "peak": fill,
            "last": px,
            "_tgt": targets,
            "_peakAll": fill,
            "_lastAll": px,
            "priceSource": "tick" if c.get("priceSource") == "tick" else "tape",
        }


    # ------------------------------------------------ near-base CALL books (paper)
    def _near_base_plans(self) -> tuple[str, ...]:
        have = set(self.p.exit_plans)
        return tuple(pl for pl in NEAR_BASE_PLANS if pl in have)

    def _plan_done(self, row: Mapping[str, Any], plan: str) -> bool:
        if plan == "trail":
            return bool(row.get("_trailDone"))
        t = (row.get("_tgt") or {}).get(plan)
        return bool(t and t.get("done"))

    def _near_base_follow(self, now: datetime) -> None:
        """Free a near-base book once every exit plan of its open trade has finished."""
        for book in NEAR_BASE_BOOKS:
            op = self._nb_open.get(book)
            if not op:
                continue
            row = op["row"]
            if all(self._plan_done(row, pl) for pl in op["plans"]):
                self._nb_open[book] = None

    def _near_base_reason(
        self, row: Mapping[str, Any], book: str, lots_budget: int
    ) -> Optional[str]:
        """None when the launch passes the near-base filter, else the first failing check."""
        p = self.p
        if row.get("side") != "CALL":
            return "not_call"
        if row.get("entryKind") in PAPER_ENTRY_KINDS:
            return "not_launch"
        if book == SWEET_SPOT_BOOK and row.get("grade") != "2X":
            return "not_2x"
        hm = str(row.get("signalAt") or "")[11:16]
        if not (p.near_base_start_hm <= hm <= p.near_base_end_hm):
            return "time"
        if row.get("late"):
            return "late"
        otm = row.get("otmPct")
        if otm is None or not (p.near_base_min_otm_pct <= float(otm) <= p.near_base_max_otm_pct):
            return "otm"
        if not in_best_band(p, str(row.get("symbol")), _num(row.get("fillPremium"))):
            return "premium_band"
        fo = row.get("indexFromOpenPct")
        if fo is None or float(fo) <= p.near_base_min_index_open_pct:
            return "index_not_up_from_open"
        m5 = row.get("indexMove5mPct")
        if m5 is None or float(m5) <= p.near_base_min_index_5m_pct:
            return "index_5m_not_up"
        if lots_budget < 1:
            return "budget"
        return None

    def _near_base_lots(self, row: Mapping[str, Any]) -> tuple[int, int]:
        sym = str(row.get("symbol") or "")
        lot = float(row.get("lotUnits") or 0)
        try:
            from app.engines.capital_allocator import lot_multiplier

            lot = float(lot_multiplier(sym) or lot)
        except Exception:
            pass
        fill = _num(row.get("fillPremium"))
        if lot <= 0 or fill <= 0:
            return 0, int(lot)
        return int(self.p.near_base_budget_inr // (fill * lot)), int(lot)

    def _nb_skip(self, book: str, reason: str) -> None:
        d = self._nb_skips.setdefault(book, {})
        d[reason] = d.get(reason, 0) + 1

    def _near_base_step(
        self,
        new_rows: list[dict[str, Any]],
        meta: Mapping[str, Mapping[str, Any]],
        now: datetime,
        ts: float,
    ) -> None:
        p = self.p
        enabled_books = []
        if p.near_base_enabled:
            enabled_books.append(NEAR_BASE_BOOK)
        if p.sweet_spot_2x_enabled:
            enabled_books.append(SWEET_SPOT_BOOK)
        if not enabled_books or not new_rows:
            return
        plans = self._near_base_plans()
        for book in enabled_books:
            cands: list[dict[str, Any]] = []
            for row in new_rows:
                lots, lot = self._near_base_lots(row)
                why = self._near_base_reason(row, book, lots)
                if why == "late" and row.get("side") == "CALL":
                    probe = dict(row)
                    probe["late"] = False
                    if self._near_base_reason(probe, book, lots) is None:
                        self._nb_late[book] = self._nb_late.get(book, 0) + 1
                if why is not None:
                    if row.get("side") == "CALL":
                        self._nb_skip(book, why)
                    continue
                cands.append(row)
            if not cands:
                continue
            cands.sort(key=lambda r: (_otm_rank(r), r["key"]))
            pick = cands[0]
            if self._nb_open.get(book):
                for r in cands:
                    r.setdefault("nearBaseSkip", {})[book] = "book_busy"
                    self._nb_skip(book, "book_busy")
                continue
            if self._nb_buys.get(book, 0) >= p.near_base_max_trades_day:
                for r in cands:
                    r.setdefault("nearBaseSkip", {})[book] = "max_trades_day"
                    self._nb_skip(book, "max_trades_day")
                continue
            lots, lot = self._near_base_lots(pick)
            pick.setdefault("nearBase", {})[book] = {
                "lots": lots, "lotUnits": lot, "budgetInr": p.near_base_budget_inr,
                "primaryPlan": plans[0] if plans else None,
            }
            pick["books"][book] = list(plans)
            if not pick.get("_tgt"):
                pick["_tgt"] = {k: {"done": False} for k in p.target_keys}
            self._follow_rows[id(pick)] = pick
            self._nb_buys[book] = self._nb_buys.get(book, 0) + 1
            self._nb_open[book] = {"row": pick, "plans": list(plans)}
            for r in cands[1:]:
                r.setdefault("nearBaseSkip", {})[book] = "not_best_pick"
                self._nb_skip(book, "not_best_pick")

    def _extra_features(
        self, key: str, c: Mapping[str, Any], ts: float, now: datetime
    ) -> dict[str, Any]:
        """Per-signal research fields already in memory. Missing -> null. No REST calls."""
        sym = key.split(":", 1)[0]
        oi = c.get("oi")
        iv = c.get("iv")
        prev = self._feat_prev.get(key) or {}
        oi_chg = None
        if oi is not None and prev.get("oi") is not None:
            oi_chg = float(oi) - float(prev["oi"])
        iv_chg = None
        if iv is not None and prev.get("iv") is not None:
            iv_chg = float(iv) - float(prev["iv"])
        saved = dict(prev)
        if oi is not None:
            saved["oi"] = float(oi)
        if iv is not None:
            saved["iv"] = float(iv)
        self._feat_prev[key] = saved
        bid = _num(c.get("bid"))
        ask = _num(c.get("ask"))
        spread = None
        if bid > 0 and ask > 0 and ask >= bid:
            spread = round((ask - bid) / ((ask + bid) / 2.0) * 100.0, 3)
        depth = _depth_snapshot(key, ts)
        spot = self._index_spot(sym, ts)
        brk15 = _range_breakout(self._spot_hist.get(sym), ts, 15 * 60, spot)
        brk30 = _range_breakout(self._spot_hist.get(sym), ts, 30 * 60, spot)
        return {
            "iv": round(float(iv), 3) if iv is not None else None,
            "ivChange": round(iv_chg, 3) if iv_chg is not None else None,
            "oi": int(oi) if oi is not None else None,
            "oiChange": int(oi_chg) if oi_chg is not None else None,
            "volume": c.get("volume"),
            "bid": bid or None,
            "ask": ask or None,
            "spreadPct": spread,
            "bidQty5": depth.get("bidQty5") if depth else None,
            "askQty5": depth.get("askQty5") if depth else None,
            "depthImbalance5": depth.get("depthImbalance5") if depth else None,
            "futuresBasis": None,
            "indexBreakout15m": brk15,
            "indexBreakout30m": brk30,
            "priceSource": "tick" if c.get("priceSource") == "tick" else "tape",
        }

    # ------------------------------------------------------- open setups
    def _open_setups(
        self, now: datetime, ts: float, prices: Mapping[str, float], prev_close_for: Any
    ) -> list[dict[str, Any]]:
        p = self.p
        sod = _sod(now)
        range_end = _hm_sod(p.open_range_end_hm)
        break_end = _hm_sod(p.open_break_end_hm)
        out: list[dict[str, Any]] = []
        if sod < OPEN_SOD:
            return out
        if sod <= break_end:
            for sym, (seen_ts, spot) in self._live_spot.items():
                if seen_ts != ts or sym not in STRIKE_STEP:
                    continue                                   # only a fresh live index price
                s = self._sess.get(sym)
                if s is None:
                    # first live price of the day; after a restart past 09:16 the open is unknown
                    s = self._sess[sym] = {
                        "open": spot, "hi": spot, "lo": spot, "fade": False, "brk": False,
                        "ok": sod <= OPEN_SOD + 60.0, "gapPct": None, "prevClose": None,
                    }
                if not s["ok"]:
                    continue
                if sod <= range_end:
                    s["hi"] = max(s["hi"], spot)
                    s["lo"] = min(s["lo"], spot)
                if not s["fade"] and sod >= OPEN_SOD + p.open_fade_after_s:
                    s["fade"] = True
                    pc = self._prev_close(sym, prev_close_for)
                    gap = (s["open"] / pc - 1.0) * 100.0 if pc > 0 else None
                    if gap is not None and abs(gap) > 5.0:
                        gap = None                             # implausible previous close
                    s["prevClose"], s["gapPct"] = (pc or None), (round(gap, 3) if gap is not None else None)
                    if gap is not None and abs(gap) >= p.open_gap_min_pct:
                        self._queue_open("gap_fade", sym, "PUT" if gap > 0 else "CALL", spot, 0, ts, now, {
                            "gapPct": round(gap, 3), "prevClose": round(pc, 2), "indexOpen": round(s["open"], 2),
                        })
                if not s["brk"] and range_end < sod:
                    side = "CALL" if spot > s["hi"] else ("PUT" if spot < s["lo"] else None)
                    if side is not None:
                        s["brk"] = True
                        self._queue_open("range_break", sym, side, spot, p.open_break_otm_steps, ts, now, {
                            "rangeHigh": round(s["hi"], 2), "rangeLow": round(s["lo"], 2),
                            "indexOpen": round(s["open"], 2),
                        })
        # buys: first tape price of the strike at/after the decision, else dropped after the wait
        for o in list(self._pending):
            if ts - o["ts"] > p.open_fill_wait_s:
                self._pending.remove(o)                        # no price in time: no trade
                continue
            px = prices.get(o["key"])
            if px is None or px <= 0:
                continue
            self._pending.remove(o)
            row = self._open_entry(o, px, now, ts)
            out.append(self._public(row, "signal"))
        return out

    def _prev_close(self, sym: str, prev_close_for: Any) -> float:
        if not callable(prev_close_for):
            return 0.0
        try:
            return _num(prev_close_for(sym))
        except Exception:
            return 0.0

    def _queue_open(
        self, et: str, sym: str, side: str, spot: float, otm_steps: int, ts: float, now: datetime,
        extra: dict[str, Any],
    ) -> None:
        step = STRIKE_STEP[sym]
        strike = round(spot / step) * step + (1 if side == "CALL" else -1) * otm_steps * step
        self._pending.append({
            "et": et, "sym": sym, "side": side, "strike": strike, "spot": spot, "ts": ts,
            "decidedAt": now.isoformat(), "key": f"{sym}:{side}:{int(strike)}", "extra": extra,
        })

    def _open_entry(self, o: Mapping[str, Any], px: float, now: datetime, ts: float) -> dict[str, Any]:
        p = self.p
        sym, side, et = o["sym"], o["side"], o["et"]
        lot, budget = _lot_and_budget(sym, p)
        fill = px * (1.0 + p.entry_slip_pct / 100.0)
        stop = stop_premium(p, sym, fill)
        lots = lots_for(p, fill, stop, lot, budget)
        grade = "2X" if lots >= 1 else "WATCH"
        books: dict[str, list[str]] = {}
        if grade == "2X" and p.max_trades_day <= 0:       # else the few-trades account does the buying
            for plan in p.exit_plans:
                b = self._books[(et, plan)]
                under_stop = p.daily_stop_inr <= 0 or b["dayPnl"] > -p.daily_stop_inr
                if ts >= b["busy"] and under_stop:
                    b["busy"] = float("inf")
                    books.setdefault(et, []).append(plan)
        row: dict[str, Any] = {
            "event": EVENT,
            "key": o["key"],
            "symbol": sym,
            "side": side,
            "strike": o["strike"],
            "shape": "open",
            "grade": grade,
            "signalAt": now.isoformat(),
            "decidedAt": o["decidedAt"],
            "observedPremium": round(px, 2),
            "fillPremium": round(fill, 2),
            "fillGapPct": 0.0,
            "late": False,
            "solo": False,
            "books": books,
            "skipReasons": [],
            "stopPremium": round(stop, 2),
            "entryTypes": [et],
            "indexSpot": round(o["spot"], 2),
            "lotUnits": int(lot),
            "lots": lots,
            "budgetInr": round(budget, 2),
            "riskInr": round(max(fill - stop, 0.0) * lot * lots, 2),
            **o["extra"],
            "peak": fill,
            "last": px,
            "_tgt": {k: {"done": False} for k in p.target_keys} if grade == "2X" else {},
            "_peakAll": fill,
            "_lastAll": px,
        }
        self.signals.append(row)
        if grade == "2X":
            self._open[f"open:{et}:{o['key']}"] = row
            self._follow_rows[id(row)] = row
        return row

    def _release(self, row: Mapping[str, Any], plan: str, now: datetime, pnl: float) -> None:
        """A paper trade closed under this exit plan: free its books and book the result."""
        for et, plans in (row.get("books") or {}).items():
            if plan in plans:
                b = self._books[(et, plan)]
                b["busy"] = now.timestamp()
                b["dayPnl"] += pnl

    def _index_spot(self, sym: str, ts: float, max_age_s: float = 60.0) -> float:
        """Latest live index price for the symbol (0 when none in the last minute)."""
        seen = self._live_spot.get(sym)
        if seen is None or ts - seen[0] > max_age_s:
            return 0.0
        return seen[1]

    def _index_spot_ago(self, sym: str, ts: float, secs: float, slack_s: float = 60.0) -> float:
        """Live index price ``secs`` before ``ts`` (latest at or before; 0 if none within ``slack_s``)."""
        target = ts - secs
        best = 0.0
        for t, v in self._spot_hist.get(sym, ()):
            if t > target:
                break
            if target - t <= slack_s:
                best = v
        return best

    @staticmethod
    def _index_open(sym: str, index_open_for: Any, opens: Optional[dict[str, float]]) -> float:
        if opens is not None and sym in opens:
            return opens[sym]
        val = 0.0
        if callable(index_open_for):
            try:
                val = _num(index_open_for(sym))
            except Exception:
                val = 0.0
        if opens is not None:
            opens[sym] = val
        return val

    def _follow_targets(
        self, row: dict[str, Any], px: Optional[float], now: datetime, hm: str
    ) -> Optional[dict[str, Any]]:
        """Target exits (+50 %, 2x; same 25 % stop) and the peak after the signal, until 15:15."""
        flat = hm >= self.p.flat_hm
        if px is None:
            if not flat:
                return None
            px = _num(row.get("_lastAll")) or row["fillPremium"]
        row["_lastAll"] = px
        row["_peakAll"] = max(row["_peakAll"], px)
        fill = row["fillPremium"]
        units = int(row.get("lotUnits") or 0)
        lots = int(row.get("lots") or 0)
        for k, t in row["_tgt"].items():
            if t["done"]:
                continue
            if k.startswith("h"):
                self._follow_split(row, k, t, px, now, flat)
                continue
            if k.startswith("p"):
                self._follow_peak(row, k, t, px, now, flat)
                continue
            if k.startswith("s"):
                self._follow_steps(row, k, t, px, now, flat)
                continue
            target = fill * (1.0 + int(k) / 100.0)
            if px <= row["stopPremium"]:
                reason, res = "stop", px / fill - 1.0
            elif px >= target:
                reason, res = "target", int(k) / 100.0
            elif flat:
                reason, res = "flat_15_15", px / fill - 1.0
            else:
                continue
            pnl = round(res * fill * units * lots, 2)
            t.update({
                "done": True, "reason": reason, "at": now.isoformat(),
                "resultPct": round(res * 100.0, 2),
                "pnlSizedInr": pnl,
            })
            self._release(row, k, now, pnl)
        if not flat:
            return None
        peak_x = row["_peakAll"] / fill if fill > 0 else 0.0
        out = self._public(row, "followup")
        out.update({
            "peakAfterSignal": round(peak_x, 3),
            "reached1_5x": peak_x >= 1.5,
            "reached2x": peak_x >= 2.0,
            "targets": _public_targets(row),
        })
        self.followups.append(out)
        return out

    def _follow_split(
        self, row: dict[str, Any], k: str, t: dict[str, Any], px: float, now: datetime, flat: bool
    ) -> None:
        """Split plan h<N>: half sold at +N %, the rest at +split_runner_pct % with its stop moved
        to the entry price; before the first half the launch's stop applies to all of it."""
        fill = row["fillPremium"]
        first = int(k[1:]) / 100.0
        runner = self.p.split_runner_pct / 100.0
        reason = None
        if not t.get("half"):
            if px <= row["stopPremium"]:
                reason, res = "stop", px / fill - 1.0
            elif px >= fill * (1.0 + first):
                t["half"] = True
                t["halfAt"] = now.isoformat()
                return
            elif flat:
                reason, res = "flat_15_15", px / fill - 1.0
        else:
            if px >= fill * (1.0 + runner):
                reason, res = "target", 0.5 * first + 0.5 * runner
            elif px <= fill:
                reason, res = "breakeven_stop", 0.5 * first + 0.5 * (px / fill - 1.0)
            elif flat:
                reason, res = "flat_15_15", 0.5 * first + 0.5 * (px / fill - 1.0)
        if reason is None:
            return
        units = int(row.get("lotUnits") or 0)
        lots = int(row.get("lots") or 0)
        pnl = round(res * fill * units * lots, 2)
        t.update({
            "done": True, "reason": reason, "at": now.isoformat(),
            "resultPct": round(res * 100.0, 2),
            "pnlSizedInr": pnl,
        })
        self._release(row, k, now, pnl)

    def _follow_peak(
        self, row: dict[str, Any], k: str, t: dict[str, Any], px: float, now: datetime, flat: bool
    ) -> None:
        """Plan p<N>: hold everything; the stop moves to the entry price from +peak_be_pct %, and once
        the option has doubled sell all N % under its highest price, or at once on a crash (it lost
        peak_crash_pct % within peak_crash_window_s). Prices are % of the option's own price."""
        p = self.p
        fill = row["fillPremium"]
        ts = now.timestamp()
        peak = _num(t.get("peak")) or fill                       # highest price before this one
        be = peak >= fill * (1.0 + p.peak_be_pct / 100.0)
        # 2 s of slack: tape batches come about every 10 s, not exactly
        recent = [x for x in t.get("_recent") or [] if ts - x[0] <= p.peak_crash_window_s + 2.0]
        t["_recent"] = [*recent, (ts, px)]
        t["peak"] = peak = max(peak, px)
        doubled = peak >= fill * (1.0 + p.peak_arm_pct / 100.0)
        if doubled:
            t["doubled"] = True
        reason = None
        if px <= row["stopPremium"]:
            reason = "stop"
        elif be and px <= fill:
            reason = "breakeven_stop"
        elif flat:
            reason = "flat_15_15"
        elif doubled and px <= peak * (1.0 - int(k[1:]) / 100.0):
            reason = "peak_trail"
        elif (
            doubled and p.peak_crash_pct > 0 and recent
            and px <= max(x[1] for x in recent) * (1.0 - p.peak_crash_pct / 100.0)
        ):
            reason = "crash"
        if reason is None:
            return
        res = px / fill - 1.0
        pnl = round(res * fill * int(row.get("lotUnits") or 0) * int(row.get("lots") or 0), 2)
        t.pop("_recent", None)
        t.update({
            "done": True, "reason": reason, "at": now.isoformat(),
            "resultPct": round(res * 100.0, 2),
            "pnlSizedInr": pnl,
        })
        self._release(row, k, now, pnl)

    def _follow_steps(
        self, row: dict[str, Any], k: str, t: dict[str, Any], px: float, now: datetime, flat: bool
    ) -> None:
        """Plan s<N>: hold everything and let the stop climb in steps. The first step is
        +step_first_pct % (2x), then every N % of the buy price more, with no top. A step counts once
        the price has been step_margin_pct % above it; from then on everything is sold when the price
        falls back to that step. Before the first step: the launch's stop, moved to the entry price
        from +peak_be_pct %."""
        p = self.p
        fill = row["fillPremium"]
        size = int(k[1:])

        def lock_at(peak: float) -> Optional[float]:
            gain = (peak / fill - 1.0) * 100.0 + 1e-6
            if gain >= p.step_first_pct + p.step_margin_pct:
                return p.step_first_pct + math.floor((gain - p.step_margin_pct - p.step_first_pct) / size) * size
            return 0.0 if gain >= p.peak_be_pct else None

        before = _num(t.get("peak")) or fill                     # highest price before this one
        lock = lock_at(before)
        t["peak"] = peak = max(before, px)
        if peak >= 2.0 * fill:
            t["doubled"] = True
        reason = None
        if px <= row["stopPremium"]:
            reason = "stop"
        elif lock is not None and px <= fill * (1.0 + lock / 100.0):
            reason = "step_stop" if lock > 0 else "breakeven_stop"
        elif flat:
            reason = "flat_15_15"
        t["lockedPct"] = lock if reason else lock_at(peak)
        if reason is None:
            return
        res = px / fill - 1.0
        pnl = round(res * fill * int(row.get("lotUnits") or 0) * int(row.get("lots") or 0), 2)
        t.update({
            "done": True, "reason": reason, "at": now.isoformat(),
            "resultPct": round(res * 100.0, 2),
            "pnlSizedInr": pnl,
        })
        self._release(row, k, now, pnl)

    def _follow(self, row: dict[str, Any], px: Optional[float], now: datetime, hm: str) -> Optional[dict[str, Any]]:
        flat = hm >= self.p.flat_hm
        if px is None:
            if not flat:
                return None
            px = _num(row.get("last")) or row["fillPremium"]
        row["last"] = px
        fill = row["fillPremium"]
        floor = exit_floor(self.p, fill, row["peak"])
        reason = None
        exit_px = px
        if floor is not None and floor > row["stopPremium"] and px <= floor:
            reason, exit_px = "profit_lock", px
        elif px <= row["stopPremium"]:
            reason = "stop"
        elif flat:
            reason = "flat_15_15"
        row["peak"] = max(row["peak"], px)
        if reason is None:
            return None
        peak_x = row["peak"] / fill if fill > 0 else 0.0
        res = exit_px / fill - 1.0 if fill > 0 else 0.0
        units = int(row.get("lotUnits") or 0)
        lots = int(row.get("lots") or 0)
        row["_trailDone"] = True
        self._release(row, "trail", now, round(res * fill * units * lots, 2))
        out = self._public(row, "closed")
        out.update({
            "exit": {"reason": reason, "at": now.isoformat(), "premium": round(exit_px, 2)},
            "peakPremium": round(row["peak"], 2),
            "peakMultiple": round(peak_x, 3),
            "hit1_5x": peak_x >= 1.5,
            "hit2x": peak_x >= 2.0,
            "hit3x": peak_x >= 3.0,
            "resultPct": round(res * 100.0, 2),
            "pnlOneLotInr": round(res * fill * units, 2),
            "pnlSizedInr": round(res * fill * units * lots, 2),
        })
        self.closed.append(out)
        return out

    @staticmethod
    def _public(row: Mapping[str, Any], status: str) -> dict[str, Any]:
        out = {k: v for k, v in row.items() if k not in ("peak", "last") and not k.startswith("_")}
        out["status"] = status
        return out

    def status(self) -> dict[str, Any]:
        return {
            "date": self._day,
            "strikesWatched": len(self._strikes),
            "signals": len(self.signals),
            "byShape": _count(self.signals, "shape"),
            "open": [
                {
                    "key": r["key"], "shape": r["shape"], "grade": r["grade"], "fill": r["fillPremium"],
                    "stop": r["stopPremium"], "last": r.get("last"),
                    "peakMultiple": round(r["peak"] / r["fillPremium"], 3) if r["fillPremium"] else None,
                    "solo": r.get("solo"), "late": r.get("late"), "signalAt": r["signalAt"],
                }
                for r in self._open.values()
            ],
            "byEntryType": {
                et: sum(1 for r in self.signals if et in (r.get("entryTypes") or []) and r["grade"] == "2X")
                for et in ENTRY_TYPES
            },
            "summary": summarize([*self.signals_public(), *self.closed, *self.followups, *self.predictions]),
            "dataGapsRefused": self.data_gaps,
            "predictWaiting": len(self._predict_wait),
            "predict": dict(self.predict_counts),
            "predictionsOpen": len(self._pred_track),
            "account": {
                "maxTradesDay": self.p.max_trades_day,
                "buysToday": self._day_buys,
                "dayRange": {sym: {"low": v[1], "high": v[2]} for sym, v in self._day_range.items()},
            },
            "bestBands": {sym: [lo, hi] for sym, lo, hi in self.p.best_bands},
            "bestSides": list(self.p.best_sides),
            "nearBase": {
                "ordersPlaced": False,
                "paperOnly": True,
                "enabled": {"near_base_call": self.p.near_base_enabled, "sweet_spot_2x": self.p.sweet_spot_2x_enabled},
                "buysToday": dict(self._nb_buys),
                "open": {b: (None if not op else op["row"].get("key")) for b, op in self._nb_open.items()},
                "skips": {b: dict(v) for b, v in self._nb_skips.items()},
                "lateFills": dict(self._nb_late),
                "priceSources": dict(self.price_sources),
                "lateBySource": dict(self.late_by_source),
                "predictBooksEnabled": self.p.predict_books_enabled,
                "turnBooksEnabled": self.p.turn_books_enabled,
            },
            "openSetups": {
                sym: {k: s[k] for k in ("open", "hi", "lo", "gapPct", "prevClose", "fade", "brk", "ok")}
                for sym, s in self._sess.items()
            },
        }

    def signals_public(self) -> list[dict[str, Any]]:
        return [self._public(r, "signal") for r in self.signals]


def _public_targets(row: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    """Exit-plan states without their private (underscore) working fields."""
    return {k: {a: b for a, b in v.items() if not a.startswith("_")} for k, v in row["_tgt"].items()}


def _plan_order(k: str) -> tuple[int, int]:
    """50, 100, then the split plan h<N>, the peak plan p<N>, the step plan s<N>."""
    return ({"h": 1, "p": 2, "s": 3}.get(k[:1], 0), int(k.lstrip("hps")))


def _otm_rank(row: Mapping[str, Any]) -> float:
    return abs(_num(row.get("otmPct"))) if row.get("otmPct") is not None else 99.0


def _count(rows: Iterable[Mapping[str, Any]], field: str) -> dict[str, int]:
    out: dict[str, int] = {}
    for r in rows:
        k = str(r.get(field) or "")
        out[k] = out.get(k, 0) + 1
    return out


def _book(closed: list[Mapping[str, Any]]) -> dict[str, Any]:
    pnl = [_num(r.get("pnlSizedInr")) for r in closed]
    return {
        "closed": len(closed),
        "wins": sum(1 for v in pnl if v > 0),
        "hit1_5x": sum(1 for r in closed if r.get("hit1_5x")),
        "hit2x": sum(1 for r in closed if r.get("hit2x")),
        "hit3x": sum(1 for r in closed if r.get("hit3x")),
        "pnlSizedInr": round(sum(pnl), 2),
        "avgResultPct": round(sum(_num(r.get("resultPct")) for r in closed) / len(closed), 2) if closed else 0.0,
    }


def _target_book(rows: list[Mapping[str, Any]], k: str) -> dict[str, Any]:
    res = [(r.get("targets") or {}).get(k) or {} for r in rows]
    res = [t for t in res if t.get("done")]
    pnl = [_num(t.get("pnlSizedInr")) for t in res]
    return {
        "closed": len(res),
        "wins": sum(1 for v in pnl if v > 0),
        "hitTarget": sum(1 for t in res if t.get("reason") == "target" or t.get("doubled")),
        "hitFirstHalf": sum(1 for t in res if t.get("half")),
        "pnlSizedInr": round(sum(pnl), 2),
        "avgResultPct": round(sum(_num(t.get("resultPct")) for t in res) / len(res), 2) if res else 0.0,
    }


def summarize(events: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    """Signals by shape, and the paper outcome of each shape / side / the one-at-a-time 2X book."""
    every = [e for e in events if e.get("event") == EVENT]
    # Follow-through and index-turn buys are paper entries, not launches: books only.
    rows = [r for r in every if r.get("entryKind") not in PAPER_ENTRY_KINDS]
    sig = [r for r in rows if r.get("status") == "signal"]
    closed = [r for r in rows if r.get("status") == "closed"]
    by_shape = {}
    for shape in SHAPES:
        c = [r for r in closed if r.get("shape") == shape]
        if c or any(r.get("shape") == shape for r in sig):
            by_shape[shape] = {"signals": sum(1 for r in sig if r.get("shape") == shape), **_book(c)}
    twox = [r for r in closed if r.get("grade") == "2X"]
    solo = [r for r in twox if r.get("solo")]
    fol = [r for r in rows if r.get("status") == "followup" and r.get("grade") == "2X"]
    keys = set(TwoXParams().target_keys) | {k for r in fol for k in (r.get("targets") or {})}
    keys = sorted(keys, key=_plan_order)

    def took(r: Mapping[str, Any], et: str, plan: str) -> bool:
        return plan in ((r.get("books") or {}).get(et) or [])

    # One paper book per entry type and exit plan, each one trade at a time with its own daily stop.
    twox_all = [r for r in every if r.get("status") == "closed" and r.get("grade") == "2X"]
    fol_all = [r for r in every if r.get("status") == "followup" and r.get("grade") == "2X"]
    books = {
        et: {
            "trail": _book([r for r in twox_all if took(r, et, "trail")]),
            **{k: _target_book([r for r in fol_all if took(r, et, k)], k) for k in keys},
        }
        for et in BOOKS
    }
    # The four predict / turn books as one account (what the few-trades account made today).
    def in_account(r: Mapping[str, Any], plan: str) -> bool:
        return any(took(r, et, plan) for et in ACCOUNT_BOOKS)

    account = {
        "trail": _book([r for r in twox_all if in_account(r, "trail")]),
        **{k: _target_book([r for r in fol_all if in_account(r, k)], k) for k in keys},
    }
    by_entry = {}
    for et in ENTRY_TYPES:
        f = [r for r in fol if et in (r.get("entryTypes") or [])]
        by_entry[et] = {
            "signals": sum(1 for r in sig if r.get("grade") == "2X" and et in (r.get("entryTypes") or [])),
            "followed": len(f),
            "reached1_5x": sum(1 for r in f if r.get("reached1_5x")),
            "reached2x": sum(1 for r in f if r.get("reached2x")),
        }
    # On-time 2X signals the skip rules kept out of (some of) an entry type's books, still followed
    # to 15:15. Reasons: the signal-wide ones plus that entry type's per-book ones (typeSkips,
    # keyed "entry type:plan").
    def skip_for(r: Mapping[str, Any], et: str) -> list[str]:
        out = list(r.get("skipReasons") or [])
        for k, v in (r.get("typeSkips") or {}).items():
            if str(k).split(":")[0] == et:
                out += [x for x in v or [] if x not in out]
        return out

    skipped = {}
    for et in ENTRY_TYPES:
        f = [r for r in fol if et in (r.get("entryTypes") or []) and not r.get("late") and skip_for(r, et)]
        skipped[et] = {
            "signals": sum(
                1 for r in sig
                if r.get("grade") == "2X" and not r.get("late") and skip_for(r, et)
                and et in (r.get("entryTypes") or [])
            ),
            "followed": len(f),
            "reached1_5x": sum(1 for r in f if r.get("reached1_5x")),
            "reached2x": sum(1 for r in f if r.get("reached2x")),
            "byReason": _count([{"r": x} for r in f for x in skip_for(r, et)], "r"),
        }
    return {
        "signals": len(sig),
        "twoXSignals": sum(1 for r in sig if r.get("grade") == "2X"),
        "lateFills": sum(1 for r in sig if r.get("late")),
        "byShape": by_shape,
        "twoX": {
            "oneAtATime": _book(solo),
            "oneAtATimeCall": _book([r for r in solo if r.get("side") == "CALL"]),
            "oneAtATimePut": _book([r for r in solo if r.get("side") == "PUT"]),
            # every 2X signal followed on its own (overlapping, not a tradeable total)
            "everySignal": _book(twox),
            "followed": len(fol),
            "reached1_5xAfterSignal": sum(1 for r in fol if r.get("reached1_5x")),
            "reached2xAfterSignal": sum(1 for r in fol if r.get("reached2x")),
        },
        "books": books,
        "account": account,
        # every 2X signal followed on its own under each target exit (overlapping, not a total)
        "targetsEverySignal": {k: _target_book(fol, k) for k in keys},
        "byEntryType": by_entry,
        "skippedByRules": skipped,
        # Why on-time 2X signals stayed out of the best book (premium_band, side_paused, skip_rules,
        # book_busy, daily_stop, not_best_pick).
        "bestSkipped": _count([r for r in sig if r.get("bestSkip")], "bestSkip"),
        # Paused-side best book (paper): why its candidates stayed out (book_busy, daily_stop,
        # not_best_pick).
        "bestPausedSkipped": _count([r for r in sig if r.get("bestPausedSkip")], "bestPausedSkip"),
        # Predict book: follow-through buys today, and why on-time 2X launches stayed out of it.
        "predictEntries": sum(
            1 for r in every if r.get("entryKind") == "follow_through" and r.get("status") == "signal"
        ),
        "turnEntries": sum(
            1 for r in every if r.get("entryKind") == "index_turn" and r.get("status") == "signal"
        ),
        "predictSkipped": _count([r for r in sig if r.get("predictSkip")], "predictSkip"),
        "predictScore": predict_score(every),
        "nearBase": summarize_near_base(every),
    }


def summarize_near_base(events: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    """Daily paper result of the near-base CALL book and the sweet-spot 2X book, per exit plan.
    P&L is scaled to the near-base lots stored on the buy (Rs 8,500 budget)."""
    every = [e for e in events if e.get("event") == EVENT]
    out: dict[str, Any] = {"ordersPlaced": False, "paperOnly": True, "books": {}}
    for book in NEAR_BASE_BOOKS:
        buys = [
            r for r in every
            if r.get("status") == "signal" and book in (r.get("books") or {})
        ]
        closed = {
            (r.get("key"), r.get("signalAt")): r
            for r in every if r.get("status") == "closed" and book in (r.get("books") or {})
        }
        fol = {
            (r.get("key"), r.get("signalAt")): r
            for r in every if r.get("status") == "followup" and book in (r.get("books") or {})
        }
        plans: dict[str, Any] = {}
        for plan in NEAR_BASE_PLANS:
            rows = []
            for b in buys:
                if plan not in ((b.get("books") or {}).get(book) or []):
                    continue
                ident = (b.get("key"), b.get("signalAt"))
                nb = ((b.get("nearBase") or {}).get(book) or {})
                lots = int(nb.get("lots") or b.get("lots") or 0)
                units = int(nb.get("lotUnits") or b.get("lotUnits") or 0)
                fill = _num(b.get("fillPremium"))
                if plan == "trail":
                    c = closed.get(ident)
                    if not c:
                        continue
                    res = _num(c.get("resultPct"))
                    peak = _num(c.get("peakMultiple"))
                else:
                    f = fol.get(ident)
                    t = ((f or {}).get("targets") or {}).get(plan) or {}
                    if not t.get("done"):
                        continue
                    res = _num(t.get("resultPct"))
                    peak = _num((f or {}).get("peakAfterSignal"))
                pnl = res / 100.0 * fill * units * lots
                rows.append({"res": res, "pnl": pnl, "peak": peak})
            n = len(rows)
            plans[plan] = {
                "closed": n,
                "wins": sum(1 for x in rows if x["pnl"] > 0),
                "hit50": sum(1 for x in rows if x["peak"] >= 1.5),
                "hit2x": sum(1 for x in rows if x["peak"] >= 2.0),
                "pnlInr": round(sum(x["pnl"] for x in rows), 2),
                "avgResultPct": round(sum(x["res"] for x in rows) / n, 2) if n else 0.0,
            }
        out["books"][book] = {
            "buys": len(buys),
            "primaryPlan": "h75",
            "plans": plans,
            "trades": [
                {
                    "key": b.get("key"), "signalAt": b.get("signalAt"),
                    "fill": b.get("fillPremium"), "grade": b.get("grade"),
                    "shape": b.get("shape"), "otmPct": b.get("otmPct"),
                    "priceSource": b.get("priceSource"),
                    "lots": ((b.get("nearBase") or {}).get(book) or {}).get("lots"),
                }
                for b in buys
            ],
        }
    return out


def predict_score(events: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    """Prediction scorecard per side and call (UP / NO): how often the option then reached +20 %
    (before -10 %), +50 % and 2x (before -25 %). UP should beat NO by a clear margin."""
    rows = [e for e in events if e.get("event") == EVENT and e.get("status") == "prediction"]
    out: dict[str, Any] = {}
    for side in ("CALL", "PUT"):
        per: dict[str, Any] = {}
        for call in ("up", "no"):
            x = [r for r in rows if r.get("side") == side and r.get("call") == call]
            n = len(x)
            cell: dict[str, Any] = {"n": n}
            for k, _up, _dn in PREDICT_LEVELS:
                hit = sum(1 for r in x if (r.get("outcome") or {}).get(k) == "up")
                cell[f"hit{k}"] = hit
                cell[f"hit{k}Pct"] = round(hit / n * 100.0, 1) if n else None
            cell["avgMaxGainPct"] = round(sum(_num(r.get("maxGainPct")) for r in x) / n, 1) if n else None
            per[call] = cell
        if per["up"]["n"] or per["no"]["n"]:
            out[side] = per
    return out


# ------------------------------------------------------------------ module API
_tracker: Optional[TwoXTracker] = None
# NIFTY and SENSEX snapshots are recorded from parallel worker threads; one lock keeps the
# tracker fed one batch at a time, in tape order, exactly like the replay reads it.
_obs_lock = threading.Lock()
_restore_tried = False
_restore_info: dict[str, Any] = {}
_ckpt_last = 0.0
_seen_index: dict[str, dict[str, float]] = {"open": {}, "prev": {}}
_sig_cache: Optional[str] = None
CHECKPOINT_VERSION = 3
RESTORE_TAIL_MAX_BYTES = 16 * 1024 * 1024   # ~15 min of tape; a checkpoint is at most a minute old


def _instance() -> TwoXTracker:
    global _tracker
    if _tracker is None:
        _tracker = TwoXTracker(params_from_settings())
    return _tracker


def _checkpoint_every_s(settings: Any = None) -> float:
    s = settings or _settings()
    try:
        return max(0.0, float(getattr(s, "twox_signal_checkpoint_seconds", 60) or 0))
    except (TypeError, ValueError):
        return 0.0


def _state_signature() -> str:
    """Changes whenever the tracker's fields, books or counters change, so a checkpoint written by
    older code is never loaded into newer code (that day then starts fresh, as before)."""
    global _sig_cache
    if _sig_cache is None:
        t = TwoXTracker(params_from_settings())
        names = sorted(k for k in t.__dict__ if k != "p")
        # The books (entry type x exit plan) and counters are part of the memory: a new exit plan or
        # counter must not meet a checkpoint that has no slot for it.
        _sig_cache = (
            f"v{CHECKPOINT_VERSION}:" + ",".join(names) + "|" + ",".join(_Strike.__slots__)
            + "|" + ",".join(f"{a}:{b}" for a, b in t._books) + "|" + ",".join(t.predict_counts)
        )
    return _sig_cache


def _checkpoint_path(day: str):
    from app.services.radar_learning import _telemetry_dir

    return _telemetry_dir() / f"{day}.twox_state.pkl"


def _save_checkpoint(tr: TwoXTracker, now: datetime) -> None:
    """Every ``twox_signal_checkpoint_seconds``: write the tracker's memory (open launches, paper
    positions, books, daily stops, price windows) so a restart resumes instead of forgetting."""
    global _ckpt_last
    every = _checkpoint_every_s()
    ts = now.timestamp()
    if every <= 0 or not tr._day or 0 <= ts - _ckpt_last < every:
        return
    _ckpt_last = ts
    try:
        path = _checkpoint_path(tr._day)
        blob = pickle.dumps(
            {
                "sig": _state_signature(), "day": tr._day, "ts": ts,
                "index": {k: dict(v) for k, v in _seen_index.items()},
                "state": {k: v for k, v in tr.__dict__.items() if k != "p"},
            },
            protocol=pickle.HIGHEST_PROTOCOL,
        )
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_bytes(blob)
        os.replace(tmp, path)
        for old in path.parent.glob("*.twox_state.pkl"):
            if old != path:
                old.unlink(missing_ok=True)
    except Exception as exc:  # research must never disturb the live loop
        logger.debug("2x checkpoint skipped: %s", exc)


def _restore(now: datetime) -> Optional[TwoXTracker]:
    """After a restart: load today's checkpoint (written by this app into its own telemetry
    folder), then replay the premium tape written since it, so the tracker continues as if the
    process never stopped. Rows from that catch-up were already logged before the restart and
    are not logged again. Anything unexpected starts the day fresh, as before."""
    day = _ist(now).strftime("%Y-%m-%d")
    info: dict[str, Any] = {"at": now.isoformat(), "day": day}
    _restore_info.clear()
    _restore_info.update(info)
    try:
        path = _checkpoint_path(day)
        if not path.exists():
            _restore_info["result"] = "no_checkpoint"
            return None
        blob = pickle.loads(path.read_bytes())
        if not isinstance(blob, dict) or blob.get("day") != day:
            _restore_info["result"] = "other_day"
            return None
        if blob.get("sig") != _state_signature():
            _restore_info["result"] = "code_changed"
            return None
        tr = TwoXTracker(params_from_settings())
        tr.__dict__.update(blob["state"])
        tr._follow_rows = {id(r): r for r in tr._follow_rows.values()}
        since = float(blob.get("ts") or 0.0)
        for kind in ("open", "prev"):
            _seen_index[kind].update((blob.get("index") or {}).get(kind) or {})
        from app.services.radar_learning import _read_jsonl_tail, premium_tape_path

        tail = _read_jsonl_tail(premium_tape_path(day), max_bytes=RESTORE_TAIL_MAX_BYTES)
        fed, first = 0, None
        stop = now.timestamp()
        for batch in tail:
            try:
                bt = _ist(datetime.fromisoformat(str(batch.get("ts"))))
            except (TypeError, ValueError):
                continue
            bts = bt.timestamp()
            if bts <= since or bts >= stop:
                continue
            first = first if first is not None else bts
            tr.observe(
                bt, batch.get("contracts") or [], None,
                lambda sym: _seen_index["open"].get(sym, 0.0),
                lambda sym: _seen_index["prev"].get(sym, 0.0),
            )
            fed += 1
        _restore_info.update({
            "result": "restored",
            "checkpointAt": datetime.fromtimestamp(since, IST).isoformat(),
            "checkpointAgeS": round(stop - since, 1),
            "tailBatches": fed,
            # the tape tail did not reach back to the checkpoint: some batches were not replayed
            "tailGap": bool(fed and first is not None and first - since > 120),
            "openLaunches": len(tr._open),
        })
        return tr
    except Exception as exc:
        _restore_info["result"] = f"failed: {type(exc).__name__}"
        logger.warning("2x tracker restore failed, starting fresh: %s", exc)
        return None


def restore_status() -> dict[str, Any]:
    return dict(_restore_info)


def reset_for_tests(*, allow_restore: bool = False) -> None:
    global _tracker, _restore_tried, _ckpt_last
    _tracker = None
    _restore_tried = not allow_restore
    _ckpt_last = 0.0
    _restore_info.clear()
    _seen_index["open"].clear()
    _seen_index["prev"].clear()


def _greeks_lookup(snapshots: Optional[Mapping[str, Any]]):
    if not snapshots:
        return None

    def lookup(symbol: str, side: str, strike: float) -> dict[str, Any]:
        from app.engines.peak_prediction import resolve_strike_greeks

        return resolve_strike_greeks(symbol, side, strike, snapshots.get(symbol))

    return lookup


def _index_open_lookup(snapshots: Optional[Mapping[str, Any]]):
    def lookup(symbol: str) -> float:
        from app.engines.index_tick_helpers import resolve_index_session

        snap = snapshots.get(symbol) if snapshots else None
        return _num(resolve_index_session(symbol, snap).get("open"))

    return lookup


def _prev_close_lookup(snapshots: Optional[Mapping[str, Any]]):
    """Previous session close from the snapshot's pre-open gap analysis (0 when unknown)."""
    def lookup(symbol: str) -> float:
        snap = snapshots.get(symbol) if snapshots else None
        pm = snap.get("premarket") if isinstance(snap, Mapping) else getattr(snap, "premarket", None)
        val = pm.get("prevClose") if isinstance(pm, Mapping) else getattr(pm, "prevClose", 0)
        return _num(val)

    return lookup


def observe_tape_batch(
    now: datetime,
    contracts: Iterable[Mapping[str, Any]],
    snapshots: Optional[Mapping[str, Any]] = None,
) -> list[dict[str, Any]]:
    """Feed one premium-tape batch. Returns signal / closed rows. Never orders, never raises."""
    try:
        from app.engines.shadow_context import quiet

        if quiet() or not enabled():
            return []
        global _tracker, _restore_tried
        with _obs_lock:
            if _tracker is None and not _restore_tried:
                _restore_tried = True
                _tracker = _restore(_ist(now))
            tr = _instance()
            if tr._day != _ist(now).strftime("%Y-%m-%d"):
                tr.p = params_from_settings()      # new session: today's settings and daily stop
            open_for, prev_for = _index_open_lookup(snapshots), _prev_close_lookup(snapshots)

            def _open(sym: str) -> float:
                val = open_for(sym)
                if val > 0:
                    _seen_index["open"][sym] = val
                return val

            def _prev(sym: str) -> float:
                val = prev_for(sym)
                if val > 0:
                    _seen_index["prev"][sym] = val
                return val

            contracts = _prepare_contracts(contracts, snapshots, tr.p)
            _remember_tape(now, contracts, snapshots)
            rows = tr.observe(now, contracts, _greeks_lookup(snapshots), _open, _prev)
            _save_checkpoint(tr, _ist(now))
            _ensure_tick_feeder(tr.p)
            return rows
    except Exception as exc:  # pragma: no cover - must never disturb the live loop
        logger.debug("2x signal skipped: %s", exc)
        return []


def live_view(limit: int = 40) -> dict[str, Any]:
    """Today's 2X signals and the latest launches of every shape (newest first), with outcomes.
    Waits briefly for the batch being fed so it never reads the tracker half-updated."""
    got = _obs_lock.acquire(timeout=0.5)
    try:
        return _live_view(limit)
    finally:
        if got:
            _obs_lock.release()


def _live_view(limit: int) -> dict[str, Any]:
    t = _tracker
    if t is None:
        return {
            "date": None, "twoXRows": [], "bookRows": [], "breakoutRows": [], "withDayRows": [],
            "openRows": [], "recentRows": [], "status": None,
        }
    # entryKind too: an index turn may buy the strike that launches in the same second
    def sig_id(r: Mapping[str, Any]) -> tuple[Any, ...]:
        return (r["key"], r["signalAt"], r.get("entryKind"))

    closed_by_sig = {sig_id(r): r for r in t.closed}

    def view(r: Mapping[str, Any]) -> dict[str, Any]:
        done = closed_by_sig.get(sig_id(r))
        if done is not None:
            live = dict(done)
        else:
            live = TwoXTracker._public(r, "open")
            live["last"] = r.get("last")
            live["peakMultiple"] = round(r["peak"] / r["fillPremium"], 3) if r["fillPremium"] else None
        if r.get("_tgt"):
            live["targets"] = _public_targets(r)
            live["peakAfterSignal"] = round(r["_peakAll"] / r["fillPremium"], 3) if r["fillPremium"] else None
        return live

    newest = list(reversed(t.signals))

    def latest(keep) -> list[dict[str, Any]]:
        return [view(r) for r in [r for r in newest if keep(r)][:limit]]

    def is_type(et: str):
        return lambda r: r.get("grade") == "2X" and et in (r.get("entryTypes") or [])

    # Separate lists, each trimmed on its own, so a burst of one type never hides another.
    return {
        "date": t._day,
        "twoXRows": latest(lambda r: r.get("grade") == "2X"),
        "bookRows": latest(lambda r: bool(r.get("books"))),       # what the paper books took
        "breakoutRows": latest(is_type("breakout")),
        "withDayRows": latest(is_type("with_day")),
        "openRows": latest(lambda r: r.get("shape") == "open" or "early" in (r.get("entryTypes") or [])),
        "recentRows": latest(lambda r: True),
        "status": t.status(),
    }


def status_summary(settings: Any = None) -> dict[str, Any]:
    s = settings or _settings()
    p = params_from_settings(s)
    out: dict[str, Any] = {
        "enabled": enabled(s),
        "ordersPlaced": False,
        "rule": {
            "launchPct": p.launch_pct,
            "lowWindowMinutes": p.low_window_minutes,
            "window": f"{p.start_hm}-{p.end_hm}",
            "twoXShape": "breakout (launch through the premium's own day high)",
            "entryTypes": f"breakout; with the day (index >= {p.with_day_min_index_pct:g}% our way since the open)",
            "early": (
                f"breakout / with-day launches before {p.early_until_hm} (from about 09:30, after "
                f"{p.low_window_minutes:g} min of prices) go to their own Early books"
            ),
            "books": (
                "one paper book per entry type and exit (trail / sell at +50 % / sell at 2x), "
                f"one trade at a time, each stops for the day at -Rs {p.daily_stop_inr:,.0f}"
            ),
            "dailyStopInr": p.daily_stop_inr,
            "best": (
                "Best pick book: one trade at a time across NIFTY + SENSEX; a "
                f"{p.early_until_hm}+ on-time 2X breakout / with-day signal with no skip, side "
                f"{'/'.join(p.best_sides) or 'none'}, premium "
                + ", ".join(f"{sym} Rs {lo:g}-{hi:g}" for sym, lo, hi in p.best_bands)
                + "; nearest the money when several fire together"
            ),
            "bestPaused": (
                "Paused-side best book (paper): the same best-pick rules for the side live trading "
                "has paused, with its own slot and daily stop, so it never blocks the live-side book"
                if p.best_paused_book else "off"
            ),
            "predictScore": (
                "every predict judgement (UP = 2X at launch or follow-through, NO = no follow-through) "
                "is followed from its check price: +20 % before -10 %, +50 % and 2x before -25 %, by "
                f"{p.flat_hm}"
            ),
            "predict": (
                "Predict books, one per side (CE, PE), each one trade at a time across NIFTY + SENSEX, "
                f"premium inside the best bands, {p.early_until_hm}-{p.predict_end_hm} on-time launches; "
                "nearest the money first; follow-through buys at the check price, launch stop kept. "
                f"CE: 2X {'bought at once' if p.predict_ce_buy_2x else 'not bought'}; any other launch "
                f"only if the index moved < {p.predict_ce_lead_max_index15_pct:g}% up in the 15 min "
                f"before it (the option led), {p.predict_wait_s:g}s later the option is >= "
                f"{p.predict_follow_pct:g}% up and the index rose >= {p.predict_ce_join_min_index_pct:g}% "
                f"in that time. PE: 2X {'bought at once' if p.predict_pe_buy_2x else 'not bought'}; a "
                f"launch < {p.predict_pe_max_otm_pct:g}% out of the money only if, {p.predict_wait_s:g}s"
                f"{f'-{p.predict_pe_patience_s:g}s' if p.predict_pe_patience_s > p.predict_wait_s else ''} "
                f"later, the option is >= {p.predict_follow_pct:g}% up while the index fell < "
                f"{p.predict_pe_max_join_index_pct:g}% (the put premium leads; a fast slide is its end)"
                + (f". No buy from {p.predict_last_buy_hm}" if p.predict_last_buy_hm else "")
                + (f"; no PE after the index rose > {p.predict_pe_max_index_rise60_pct:g}% in the last hour"
                   if p.predict_pe_max_index_rise60_pct > 0 else "")
                + (f"; no CE already >= {p.predict_ce_max_rise60_pct:g}% above its lowest price of the last hour"
                   if p.predict_ce_max_rise60_pct > 0 else "")
                if p.predict_follow_pct > 0 else
                "Predict books: 2X launches only (follow-through check off)"
            ),
            "splitExit": (
                f"plan h{p.split_target_pct}: sell half at +{p.split_target_pct}%, the rest at "
                f"+{p.split_runner_pct}% with its stop moved to the entry price"
                if p.split_target_pct > 0 else "off"
            ),
            "peakExit": (
                f"plan p{p.peak_trail_pct}: hold everything; stop at the entry price from "
                f"+{p.peak_be_pct:g}%; once doubled (+{p.peak_arm_pct:g}%) sell all {p.peak_trail_pct}% "
                "under the highest price"
                + (f", or at once on a {p.peak_crash_pct:g}% fall within {p.peak_crash_window_s:g}s"
                   if p.peak_crash_pct > 0 else "")
                if p.peak_trail_pct > 0 else "off"
            ),
            "stepExit": (
                f"plan s{p.step_size_pct}: hold everything; the stop climbs in steps: +{p.step_first_pct:g}% "
                f"(2x), then every +{p.step_size_pct}% more, no top; a step counts once the price has been "
                f"{p.step_margin_pct:g}% above it, then sell all when the price falls back to it; stop at "
                f"the entry price from +{p.peak_be_pct:g}%"
                if p.step_size_pct > 0 else "off"
            ),
            "indexTurn": (
                f"Index-turn books, one per side: from {p.early_until_hm}, when the index is "
                f"{p.turn_index_pct:g}% under its highest price of the last hour buy a PUT, {p.turn_index_pct:g}% "
                f"over its lowest buy a CALL: nearest the money, inside the best bands, < {p.turn_max_otm_pct:g}% "
                "out of the money; no wait for the option to jump; one signal per turn"
                + (f"; no buy from {p.predict_last_buy_hm}" if p.predict_last_buy_hm else "")
                if p.turn_index_pct > 0 else "off"
            ),
            "account": (
                f"Few trades: at most {p.max_trades_day} buys a day and one at a time, over CALL and PUT, "
                "NIFTY and SENSEX together; only the predict and index-turn books buy, every other book "
                "only records its signals"
                if p.max_trades_day > 0 else "off: every book buys on its own"
            ),
            "dayEnd": (
                f"index turns (CE and PE) and PE predict buys need the index in the last "
                f"{100.0 - p.day_range_min_place_pct:g}% of its own range since {p.day_range_from_hm}: near "
                "the day's high for a CE, near the day's low for a PE; CE predict buys are not checked"
                if p.day_range_min_place_pct > 0 else "off"
            ),
            "dataGap": (
                f"no launch on the first price after {p.data_gap_s:g}s without fresh data (strike missing "
                f"from the feed, or its index's chain of >= {p.freeze_min_strikes} strikes frozen)"
                if p.data_gap_s > 0 else "off"
            ),
            "openSetups": (
                f"gap fade at 09:15:30 (index opened >= {p.open_gap_min_pct:g}% from the previous close: "
                "buy the ATM option against the gap); range break 09:20-10:00 (first move past the "
                f"09:15-09:20 high / low: buy {p.open_break_otm_steps} strike OTM that way)"
                if p.open_setups else "off"
            ),
            "skipRules": (
                f"books skip a signal when the index moved against it over the last "
                f"{p.index_move_window_s / 60:g} min, or the strike is more than {p.max_otm_pct:g}% "
                "out of the money; the breakout trail and 2x books also skip options costing "
                f">= {p.breakout_max_premium_pct:g}% of the index (CALL and PUT mirrored)"
                if p.skip_rules else "off"
            ),
            "sizing": (
                "live sizing: as many lots as the per-trade capital (85 % of the day's capital) buys"
                + (f", capped at Rs {p.risk_per_trade_inr:,.0f} risk" if p.risk_per_trade_inr > 0 else "")
            ),
            "stopPct": p.stop_pct,
            "exit": f"keep {int(p.trail_keep * 100)}% of the gain from +{p.trail_arm_pct:g}%, "
                    f"owner ratchet from +{p.ratchet_from_pct:g}%, flat {p.flat_hm}",
            "maxFillGapPct": p.max_fill_gap_pct,
        },
    }
    out["restart"] = {
        "checkpointEverySeconds": _checkpoint_every_s(s),
        "text": (
            f"memory saved every {_checkpoint_every_s(s):g} s; after a restart the tracker loads it and "
            "replays the tape since, so open launches and paper trades carry on"
            if _checkpoint_every_s(s) > 0 else "off: a restart starts the tracker fresh"
        ),
        "lastRestore": restore_status() or None,
    }
    if _tracker is not None:
        got = _obs_lock.acquire(timeout=0.5)
        try:
            st = _tracker.status()
        finally:
            if got:
                _obs_lock.release()
        out["today"] = {k: st[k] for k in ("date", "strikesWatched", "signals", "byShape")}
        out["today"]["open"] = len(st["open"])
        out["today"]["twoX"] = st["summary"]["twoX"]
        out["today"]["books"] = st["summary"]["books"]
        out["today"]["byEntryType"] = st["byEntryType"]
        out["today"]["skippedByRules"] = st["summary"]["skippedByRules"]
        out["today"]["nearBase"] = st["summary"].get("nearBase")
        out["today"]["nearBaseLive"] = st.get("nearBase")
    return out


# ---------------------------------------------------------------- tick feed (paper)
# The 10 s premium tape stays the fallback. When the WebSocket LTP cache (tick_store) has a fresh
# price, that price is used instead, both on each tape batch and between batches. No REST calls.
_tape_contracts: list[dict[str, Any]] = []
_tape_snapshots: Optional[Mapping[str, Any]] = None
_tape_at: float = 0.0
_tick_thread_started = False
_tick_dirty = False


def _snapshot_leg_fields(snapshots: Optional[Mapping[str, Any]]) -> dict[str, dict[str, Any]]:
    """key -> iv / bid / ask from the snapshot heatmap already in memory."""
    out: dict[str, dict[str, Any]] = {}
    if not snapshots:
        return out
    for symbol, snap in snapshots.items():
        for row in getattr(snap, "heatmap", None) or []:
            strike = _num(getattr(row, "strike", None))
            if strike <= 0:
                continue
            for side, iv_n, bid_n, ask_n in (
                ("CALL", "callIv", "callBid", "callAsk"),
                ("PUT", "putIv", "putBid", "putAsk"),
            ):
                key = f"{str(symbol).upper()}:{side}:{strike:g}"
                # contract keys use the strike as stored; also index the raw float form
                fields = {
                    "iv": getattr(row, iv_n, None),
                    "bid": getattr(row, bid_n, None),
                    "ask": getattr(row, ask_n, None),
                }
                out[key] = fields
                out[f"{str(symbol).upper()}:{side}:{strike}"] = fields
    return out


def _prepare_contracts(
    contracts: Iterable[Mapping[str, Any]],
    snapshots: Optional[Mapping[str, Any]],
    p: TwoXParams,
) -> list[dict[str, Any]]:
    """Copy tape contracts, attach IV / bid / ask from the snapshot, overlay fresh WS LTPs."""
    legs = _snapshot_leg_fields(snapshots) if p.extra_log_enabled else {}
    ticks = None
    if p.tick_feed_enabled:
        try:
            from app.services import tick_store

            ticks = tick_store
        except Exception:
            ticks = None
    spots: dict[str, float] = {}
    out: list[dict[str, Any]] = []
    for c in contracts or []:
        d = dict(c)
        key = str(d.get("key") or "")
        leg = legs.get(key)
        if leg:
            for f in ("iv", "bid", "ask"):
                if d.get(f) is None and leg.get(f) is not None:
                    d[f] = leg.get(f)
        d.setdefault("priceSource", "tape")
        if ticks is not None:
            ik = d.get("instrumentKey")
            if ik:
                try:
                    ltp = ticks.get_ltp(str(ik), max_age_seconds=p.tick_max_age_s)
                except Exception:
                    ltp = None
                if ltp and ltp > 0:
                    d["premium"] = float(ltp)
                    d["priceSource"] = "tick"
            sym = key.split(":", 1)[0]
            if sym and not d.get("archivedTickFallback"):
                if sym not in spots:
                    try:
                        spots[sym] = float(ticks.get_index_spot(sym, max_age_seconds=p.tick_max_age_s) or 0.0)
                    except Exception:
                        spots[sym] = 0.0
                if spots[sym] > 0:
                    d["spot"] = spots[sym]
        out.append(d)
    return out


def _remember_tape(now: datetime, contracts: list[dict[str, Any]], snapshots: Optional[Mapping[str, Any]]) -> None:
    global _tape_contracts, _tape_snapshots, _tape_at
    _tape_contracts = [dict(c) for c in contracts]
    _tape_snapshots = snapshots
    _tape_at = _ist(now).timestamp()


def _ensure_tick_feeder(p: TwoXParams) -> None:
    global _tick_thread_started, _tick_dirty
    if _tick_thread_started or not p.tick_feed_enabled:
        return
    try:
        from app.services.tick_store import on_tick

        def _mark(key: str, ltp: float) -> None:
            global _tick_dirty
            _tick_dirty = True

        on_tick(_mark)
        t = threading.Thread(target=_tick_loop, name="twox-tick-feed", daemon=True)
        t.start()
        _tick_thread_started = True
    except Exception as exc:  # pragma: no cover
        logger.debug("2x tick feed not started: %s", exc)


def _tick_loop() -> None:
    global _tick_dirty
    while True:
        try:
            p = params_from_settings()
            time.sleep(max(0.2, float(p.tick_feed_interval_s or 1.0)))
            if not _tick_dirty or not p.tick_feed_enabled or not enabled():
                continue
            _tick_dirty = False
            feed_ticks(datetime.now(IST))
        except Exception as exc:  # pragma: no cover
            logger.debug("2x tick feed skipped: %s", exc)


def feed_ticks(now: datetime) -> list[dict[str, Any]]:
    """Feed the tracker the latest WebSocket prices between tape batches. Paper only. Never raises."""
    try:
        from app.engines.shadow_context import quiet

        if quiet() or not enabled():
            return []
        p = params_from_settings()
        if not p.tick_feed_enabled or not _tape_contracts:
            return []
        now = _ist(now)
        # Do not run ahead of a tape batch that has not arrived for a long time (feed down).
        if _tape_at and now.timestamp() - _tape_at > 120:
            return []
        contracts = _prepare_contracts(_tape_contracts, _tape_snapshots, p)
        if not any(c.get("priceSource") == "tick" for c in contracts):
            return []
        with _obs_lock:
            tr = _instance()
            if tr._day != now.strftime("%Y-%m-%d"):
                return []
            open_for = _index_open_lookup(_tape_snapshots)
            prev_for = _prev_close_lookup(_tape_snapshots)

            def _open(sym: str) -> float:
                val = open_for(sym)
                return val if val > 0 else _seen_index["open"].get(sym, 0.0)

            def _prev(sym: str) -> float:
                val = prev_for(sym)
                return val if val > 0 else _seen_index["prev"].get(sym, 0.0)

            rows = tr.observe(now, contracts, _greeks_lookup(_tape_snapshots), _open, _prev)
        if rows:
            try:
                from app.services.radar_learning import record_twox_signal

                record_twox_signal(now.strftime("%Y-%m-%d"), rows, now)
            except Exception as exc:
                logger.debug("2x tick rows not recorded: %s", exc)
        return rows
    except Exception as exc:  # pragma: no cover
        logger.debug("2x tick feed skipped: %s", exc)
        return []
