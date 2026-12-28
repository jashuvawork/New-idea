"""Entry validation and risk sizing (doc 2: directional_entry_validator; doc 8-9).

A signal confirmed on one tape batch is filled on the NEXT batch (as a real order would be),
at that price plus slippage, and only if it is still economically valid:

  signal_expired        older than signal_expiry_s
  chased                executable price above the signal's maximum entry price
  direction_invalidated the index now trends against the side
  premium_exhausted     executable price >= base low * (1 + exhausted_run_pct %)
  risk_budget           the budget / risk cap buys no lot

The engine has no authority over real money: it never places orders.

Lots = floor(min(budget / (entry x lot),  risk_budget / ((entry - stop) x lot + cost)))
(the risk term only when ``risk_budget_inr`` > 0; live sizing uses the 85 % budget).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

from app.engines.directional import direction as dr
from app.engines.directional.detector import DirectionalSignal
from app.engines.directional.params import DirectionalParams


@dataclass
class EntryCheck:
    ok: bool
    reason: Optional[str]
    fill: float
    stop: float
    lots: int


def stop_premium(p: DirectionalParams, symbol: str, fill: float) -> float:
    stop = fill * (1.0 - p.stop_pct / 100.0)
    if symbol == "SENSEX":
        stop = max(stop, fill - p.sensex_stop_cap_pts)
    return stop


def lots_for(p: DirectionalParams, fill: float, stop: float, lot: float, budget: float) -> int:
    if fill <= 0 or lot <= 0:
        return 0
    lots = budget // (fill * lot)
    if p.risk_budget_inr > 0:
        per_lot = max(fill - stop, 1e-6) * lot + p.cost_allowance_inr_per_lot
        lots = min(lots, p.risk_budget_inr // per_lot)
    return int(max(lots, 0))


def validate(
    sig: DirectionalSignal,
    t: float,
    market: float,
    state: str,
    p: DirectionalParams,
    lot: float,
    budget: float,
) -> EntryCheck:
    fill = market * (1.0 + p.entry_slip_pct / 100.0)
    stop = stop_premium(p, sig.symbol, fill)
    reason: Optional[str] = None
    if market <= 0:
        reason = "no_price"
    elif t > sig.expires_at:
        reason = "signal_expired"
    elif fill > sig.maximum_entry_price:
        reason = "chased"
    elif p.on("direction") and dr.is_against(state, sig.side):
        reason = "direction_invalidated"
    elif p.on("exhaustion") and fill >= sig.base_price * (1.0 + p.exhausted_run_pct / 100.0):
        reason = "premium_exhausted"
    lots = 0
    if reason is None:
        lots = lots_for(p, fill, stop, lot, budget)
        if lots < 1:
            reason = "risk_budget"
    return EntryCheck(reason is None, reason, fill, stop, lots)
