"""Capital allocation from Upstox funds + static daily profit target/trail."""

import logging
import re
import time
from dataclasses import dataclass
from datetime import datetime
from functools import lru_cache
from typing import Any, Optional, Sequence
from zoneinfo import ZoneInfo

from app.config import get_settings
from app.models.schemas import AutoTraderState, StrategyType
from app.services.instrument_registry import fallback_lot_size, known_symbol

logger = logging.getLogger(__name__)
IST = ZoneInfo("Asia/Kolkata")

# Fallback — overridden by config LOT_SIZE_* (authoritative when USE_UPSTOX_LOT_SIZES=false)
FALLBACK_LOT_SIZES: dict[str, int] = {
    "NIFTY": 65,
    "BANKNIFTY": 30,
    "SENSEX": 20,
    "CRUDEOIL": 100,
    "NATURALGAS": 1250,
    "GOLDM": 100,
}

_lot_sizes: dict[str, int] = {}
_lot_sizes_source: str = "config"
_lot_sizes_fetched_at: Optional[str] = None
_lot_sizes_last_mono: float = 0.0


def _lot_from_settings(settings: Any, attr: str, sym: str) -> int:
    default = FALLBACK_LOT_SIZES.get(sym.upper(), 65)
    raw = getattr(settings, attr, default)
    try:
        lot = int(raw)
    except (TypeError, ValueError):
        return default
    return lot if lot > 0 else default


_LOT_CHANGE = re.compile(r"^\s*([A-Za-z]+)\s*:\s*(\d+)\s*>\s*(\d+)\s*:\s*(\d{4}-\d{2}-\d{2})\s*$")


@lru_cache(maxsize=16)
def _parse_lot_changes(csv: str) -> tuple[tuple[str, int, int, str], ...]:
    """(symbol, old lot, new lot, first day) from "SENSEX:20>25:2027-01-01,...". Bad entries are ignored."""
    out = []
    for part in csv.split(","):
        m = _LOT_CHANGE.match(part)
        if m and int(m[2]) > 0 and int(m[3]) > 0:
            out.append((m[1].upper(), int(m[2]), int(m[3]), m[4]))
        elif part.strip():
            logger.error("Lot size change ignored, cannot read %r", part)
    return tuple(sorted(out, key=lambda c: c[3]))


def _today_ist() -> str:
    return datetime.now(IST).strftime("%Y-%m-%d")


def lot_size_on(symbol: str, lot: int, day: Optional[str] = None) -> int:
    """``lot`` after the exchange's dated lot size changes (lot_size_changes_csv), as of ``day``
    (YYYY-MM-DD, default today IST): the new lot from the change's first day, the old one before it."""
    csv = getattr(get_settings(), "lot_size_changes_csv", "")
    if not isinstance(csv, str) or not csv:
        return lot
    sym = str(symbol or "").upper()
    for name, old, new, start in _parse_lot_changes(csv):
        if name == sym and lot in (old, new):
            lot = new if (day or _today_ist()) >= start else old
    return lot


def _configured_lot_sizes() -> dict[str, int]:
    """LOT_SIZE_* settings with the dated exchange changes applied."""
    return {sym: lot_size_on(sym, lot) for sym, lot in _settings_lot_sizes().items()}


def _settings_lot_sizes() -> dict[str, int]:
    settings = get_settings()
    base = {
        "NIFTY": _lot_from_settings(settings, "lot_size_nifty", "NIFTY"),
        "BANKNIFTY": _lot_from_settings(settings, "lot_size_banknifty", "BANKNIFTY"),
        "SENSEX": _lot_from_settings(settings, "lot_size_sensex", "SENSEX"),
        "CRUDEOIL": _lot_from_settings(settings, "lot_size_crudeoil", "CRUDEOIL"),
        "NATURALGAS": _lot_from_settings(settings, "lot_size_naturalgas", "NATURALGAS"),
        "GOLDM": _lot_from_settings(settings, "lot_size_goldm", "GOLDM"),
    }
    symbols = getattr(settings, "symbols", None) or []
    for sym in symbols:
        sym_u = str(sym or "").strip().upper()
        if sym_u and sym_u not in base and known_symbol(sym_u):
            base[sym_u] = fallback_lot_size(sym_u)
    return base


def _seed_lot_sizes_from_config() -> None:
    global _lot_sizes_source
    configured = _configured_lot_sizes()
    for sym, lot in configured.items():
        _lot_sizes[sym] = lot
    _lot_sizes_source = "config"


@dataclass
class CapitalSnapshot:
    availableMarginInr: float = 200_000.0
    usedMarginInr: float = 0.0
    totalEquityInr: float = 200_000.0
    source: str = "fallback"
    perTradeRiskInr: float = 12_000.0
    perTradeCapitalInr: float = 180_000.0
    maxExposureInr: float = 180_000.0
    minLots: int = 25
    targetLots: int = 60
    maxLots: int = 100
    fetchedAt: Optional[str] = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "availableMarginInr": round(self.availableMarginInr, 2),
            "usedMarginInr": round(self.usedMarginInr, 2),
            "totalEquityInr": round(self.totalEquityInr, 2),
            "source": self.source,
            "perTradeRiskInr": round(self.perTradeRiskInr, 2),
            "perTradeCapitalInr": round(self.perTradeCapitalInr, 2),
            "maxExposureInr": round(self.maxExposureInr, 2),
            "minLots": self.minLots,
            "targetLots": self.targetLots,
            "maxLots": self.maxLots,
            "fetchedAt": self.fetchedAt,
        }


@dataclass(frozen=True)
class RankedAllocation:
    rank: int
    budgetInr: float
    remainingBeforeInr: float
    cashReserveInr: float
    capitalBaseInr: float
    committedInr: float
    weight: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "rank": self.rank,
            "budgetInr": round(self.budgetInr, 2),
            "remainingBeforeInr": round(self.remainingBeforeInr, 2),
            "cashReserveInr": round(self.cashReserveInr, 2),
            "capitalBaseInr": round(self.capitalBaseInr, 2),
            "committedInr": round(self.committedInr, 2),
            "weight": round(self.weight, 4),
        }


@dataclass
class ProfitStage:
    stage: int
    pct: float
    thresholdInr: float
    reached: bool
    label: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "stage": self.stage,
            "pct": self.pct,
            "thresholdInr": round(self.thresholdInr, 2),
            "reached": self.reached,
            "label": self.label,
        }


@dataclass
class DailyProfitGate:
    targetInr: float = 22_000.0
    trailInr: float = 5_000.0
    capitalBaseInr: float = 200_000.0
    sessionPnlInr: float = 0.0
    bestPnlInr: float = 0.0
    trailFloorInr: float = 0.0
    lockedFloorInr: float = 0.0
    currentStage: int = 0
    minTargetHit: bool = False
    targetHit: bool = False
    trailLocked: bool = False
    newEntriesAllowed: bool = True
    status: str = "ACTIVE"
    message: str = ""
    dailyLossStopExpiryTopOnly: bool = False
    stages: Optional[list[ProfitStage]] = None

    def to_dict(self) -> dict[str, Any]:
        progress = min(100.0, (self.sessionPnlInr / self.targetInr * 100) if self.targetInr else 0)
        return {
            "targetInr": self.targetInr,
            "minTargetInr": self.targetInr,
            "trailInr": self.trailInr,
            "capitalBaseInr": self.capitalBaseInr,
            "sessionPnlInr": round(self.sessionPnlInr, 2),
            "bestPnlInr": round(self.bestPnlInr, 2),
            "trailFloorInr": round(self.trailFloorInr, 2),
            "lockedFloorInr": round(self.lockedFloorInr, 2),
            "currentStage": self.currentStage,
            "minTargetHit": self.minTargetHit,
            "targetHit": self.minTargetHit,
            "trailLocked": self.trailLocked,
            "newEntriesAllowed": self.newEntriesAllowed,
            "status": self.status,
            "message": self.message,
            "dailyLossStopExpiryTopOnly": self.dailyLossStopExpiryTopOnly,
            "progressPct": round(progress, 1),
            "stages": [s.to_dict() for s in (self.stages or [])],
            "stageLockMode": True,
        }


_capital: Optional[CapitalSnapshot] = None
_manual_capital_limit_inr: Optional[float] = None
_session_date: str = ""
_best_pnl: float = 0.0
_highest_stage: int = 0


def reset_session_profit_gate() -> None:
    """Clear staged profit lock memory — used on session reset / purge."""
    global _session_date, _best_pnl, _highest_stage
    _session_date = ""
    _best_pnl = 0.0
    _highest_stage = 0


def reset_capital_for_tests() -> None:
    global _capital, _manual_capital_limit_inr
    _capital = None
    _manual_capital_limit_inr = None


def lot_multiplier(symbol: str) -> int:
    """Units per lot — from config (default) or Upstox when enabled."""
    settings = get_settings()
    sym = symbol.upper()
    configured = _configured_lot_sizes()

    if not settings.use_upstox_lot_sizes:
        return configured.get(sym, settings.lot_size_nifty)

    if sym in _lot_sizes:
        return _lot_sizes[sym]
    return configured.get(sym, settings.lot_size_nifty)


def get_lot_sizes() -> dict[str, int]:
    """Current lot sizes for all configured symbols."""
    settings = get_settings()
    _seed_lot_sizes_from_config()
    if settings.use_upstox_lot_sizes:
        return {sym: lot_multiplier(sym) for sym in settings.symbols}
    return _configured_lot_sizes()


def get_lot_sizes_meta() -> dict[str, Any]:
    from app.services.upstox import contract_lot_sizes

    lots = get_lot_sizes()
    contracts = contract_lot_sizes()
    return {
        "lotSizes": lots,
        "lotSizesSource": _lot_sizes_source,
        "lotSizesFetchedAt": _lot_sizes_fetched_at,
        # What the broker's own contract list says, per expiry, and where the bot disagrees with it for
        # the expiry it trades now (an order with a wrong lot is rejected by the exchange).
        "contractLotSizes": contracts,
        "lotSizeMismatch": lot_size_mismatches(lots, contracts),
    }


def lot_size_mismatches(lots: dict[str, int], contracts: dict[str, dict[str, int]]) -> list[str]:
    today = _today_ist()
    out = []
    for sym, by_expiry in contracts.items():
        nearest = min((e for e in by_expiry if e >= today), default=None)
        if nearest and sym in lots and by_expiry[nearest] != lots[sym]:
            out.append(f"{sym} {nearest}: contract lot {by_expiry[nearest]}, bot uses {lots[sym]}")
    return out


def set_lot_size(symbol: str, lot_size: int) -> None:
    """Update cached lot size (e.g. from a resolved option contract)."""
    sym = symbol.upper()
    lot = int(lot_size)
    if lot <= 0:
        return
    if _lot_sizes.get(sym) != lot:
        logger.info("Lot size updated %s: %s → %d", sym, _lot_sizes.get(sym), lot)
    _lot_sizes[sym] = lot


async def refresh_lot_sizes(client, force: bool = False) -> dict[str, int]:
    """Pull lot_size from Upstox when USE_UPSTOX_LOT_SIZES=true; else use config."""
    global _lot_sizes_source, _lot_sizes_fetched_at, _lot_sizes_last_mono
    settings = get_settings()
    _seed_lot_sizes_from_config()

    if not settings.use_upstox_lot_sizes:
        return get_lot_sizes()

    ttl = settings.upstox_expiries_cache_seconds
    if not force and _lot_sizes and (time.monotonic() - _lot_sizes_last_mono) < ttl:
        return get_lot_sizes()

    updated = 0
    for sym in settings.symbols:
        try:
            lot = await client.get_lot_size(sym)
            set_lot_size(sym, lot)
            updated += 1
        except Exception as e:
            logger.warning("Upstox lot_size fetch failed for %s: %s", sym, e)

    if updated:
        _lot_sizes_source = "upstox"
        _lot_sizes_fetched_at = datetime.now(IST).isoformat()
        _lot_sizes_last_mono = time.monotonic()
        logger.info("Lot sizes from Upstox: %s", get_lot_sizes())
    return get_lot_sizes()


def _effective_capital_inr(available: float) -> float:
    """Cap sizing book at configured max (e.g. ₹2L) for realistic live deployment."""
    settings = get_settings()
    cap = settings.max_sizing_capital_inr or settings.fallback_capital_inr
    if _manual_capital_limit_inr is not None:
        cap = min(cap, _manual_capital_limit_inr) if cap > 0 else _manual_capital_limit_inr
    if cap > 0:
        return min(available, cap)
    return available


def ranked_allocation_weights() -> list[float]:
    """Effective book shares for the configured sequential allocation model."""
    settings = get_settings()
    max_positions = max(
        1,
        int(getattr(settings, "ftv_allocation_max_positions", 3) or 3),
    )
    remaining_pct = max(
        0.0,
        min(
            1.0,
            float(getattr(settings, "ftv_allocation_remaining_pct", 0) or 0),
        ),
    )
    if remaining_pct > 0:
        return [
            remaining_pct * ((1.0 - remaining_pct) ** index)
            for index in range(max_positions)
        ]

    raw = str(
        getattr(settings, "ftv_allocation_weights_csv", "0.60,0.25,0.10")
        or "0.60,0.25,0.10"
    )
    weights: list[float] = []
    for item in raw.split(","):
        try:
            value = float(item.strip())
        except ValueError:
            continue
        if value > 0:
            weights.append(value)
    weights = weights[:max_positions] or [1.0]
    reserve_pct = max(
        0.0,
        min(
            0.50,
            float(getattr(settings, "ftv_allocation_cash_reserve_pct", 0.05) or 0),
        ),
    )
    deployable_pct = 1.0 - reserve_pct
    total = sum(weights)
    if total > deployable_pct and total > 0:
        weights = [weight * deployable_pct / total for weight in weights]
    return weights


def trade_exposure_inr(trade: Any) -> float:
    """Cash committed to a long option; a losing mark never frees entry capital."""
    entry_premium = float(getattr(trade, "entryPremium", 0) or 0)
    current_premium = float(getattr(trade, "currentPremium", 0) or 0)
    premium = max(entry_premium, current_premium)
    lots = max(0, int(getattr(trade, "lots", 0) or 0))
    symbol = str(getattr(trade, "symbol", "") or "")
    return max(0.0, premium * lots * lot_multiplier(symbol))


def open_exposure_inr(state: AutoTraderState) -> float:
    return sum(trade_exposure_inr(trade) for trade in state.openPaperTrades)


def _allocation_reserve_inr(capital_base: float) -> float:
    settings = get_settings()
    reserve_pct = max(
        0.0,
        min(
            0.50,
            float(getattr(settings, "ftv_allocation_cash_reserve_pct", 0.05) or 0),
        ),
    )
    return capital_base * reserve_pct


def _book_remaining_inr(
    state: AutoTraderState,
    cap: CapitalSnapshot,
) -> float:
    """Free cash in the sizing book for the next ranked FTV leg."""
    capital_base = _allocation_capital_base(cap)
    cash_reserve = _allocation_reserve_inr(capital_base)
    committed = open_exposure_inr(state)
    strategy_remaining = max(0.0, capital_base - cash_reserve - committed)
    if should_use_live_broker_capital():
        broker_remaining = max(0.0, float(cap.availableMarginInr or 0))
        if str(cap.source or "").lower() in ("fallback", "manual"):
            broker_remaining = max(0.0, broker_remaining - committed)
        return min(strategy_remaining, broker_remaining)
    # Paper / book sizing — never cap by broker leftover margin.
    return strategy_remaining


def ensure_paper_sizing_capital() -> CapitalSnapshot:
    """Initialize or refresh the paper trading book (default ₹2L)."""
    settings = get_settings()
    if should_use_live_broker_capital():
        return get_capital_snapshot()
    global _capital
    target = float(
        _manual_capital_limit_inr
        if _manual_capital_limit_inr is not None
        else getattr(settings, "fallback_capital_inr", 200_000) or 200_000
    )
    if (
        _capital is not None
        and str(_capital.source or "").lower() in ("fallback", "manual")
        and abs(float(_capital.availableMarginInr or 0) - target) < 1.0
    ):
        return _capital
    _capital = _build_fallback_capital_snapshot()
    logger.info(
        "Paper sizing capital set to ₹%.0f (source=%s)",
        _capital.availableMarginInr,
        _capital.source,
    )
    return _capital


def _allocation_capital_base(cap: CapitalSnapshot) -> float:
    total = float(cap.totalEquityInr or 0)
    if total <= 0:
        total = float(cap.availableMarginInr or 0) + float(cap.usedMarginInr or 0)
    if total <= 0:
        total = float(cap.availableMarginInr or 0)
    return max(0.0, _effective_capital_inr(total))


def ranked_allocation_for_state(
    state: AutoTraderState,
    rank: int,
) -> RankedAllocation:
    """Budget the next ranked FTV leg from the currently remaining book."""
    cap = get_capital_snapshot()
    settings = get_settings()
    weights = ranked_allocation_weights()
    rank = max(1, int(rank))
    capital_base = _allocation_capital_base(cap)
    cash_reserve = _allocation_reserve_inr(capital_base)
    committed = open_exposure_inr(state)
    remaining = _book_remaining_inr(state, cap)

    index = rank - 1
    remaining_pct = max(
        0.0,
        min(
            1.0,
            float(getattr(settings, "ftv_allocation_remaining_pct", 0) or 0),
        ),
    )
    if index >= len(weights):
        budget = 0.0
        weight = 0.0
    elif remaining_pct > 0:
        # Each approved ranked entry gets the configured share of capital that is
        # still free at that moment. This cannot overspend the original book.
        budget = remaining * remaining_pct
        weight = remaining_pct
    else:
        future_reserved = capital_base * sum(weights[index + 1 :])
        budget = max(0.0, remaining - future_reserved)
        # Unused cash from a better-ranked sleeve rolls forward, but a slot never
        # borrows the capital explicitly reserved for lower-ranked opportunities.
        budget = min(remaining, budget)
        weight = weights[index]

    return RankedAllocation(
        rank=rank,
        budgetInr=budget,
        remainingBeforeInr=remaining,
        cashReserveInr=cash_reserve,
        capitalBaseInr=capital_base,
        committedInr=committed,
        weight=weight,
    )


def next_ranked_allocation_rank(state: AutoTraderState) -> int | None:
    """Return the first vacant sleeve; never infer rank from open-position count."""
    settings = get_settings()
    max_positions = max(
        1,
        int(getattr(settings, "ftv_allocation_max_positions", 3) or 3),
    )
    occupied: set[int] = set()
    unranked = 0
    for trade in state.openPaperTrades:
        if getattr(trade, "strategyType", None) != StrategyType.EXPLOSIVE:
            continue
        ctx = getattr(trade, "entryContext", None) or {}
        try:
            rank = int(ctx.get("allocationRank") or 0)
        except (TypeError, ValueError):
            rank = 0
        if 1 <= rank <= max_positions:
            occupied.add(rank)
        else:
            unranked += 1
    # Legacy/restored explosive positions without allocation metadata consume the
    # lowest free sleeves so they cannot be ignored by a new ranked entry.
    for rank in range(1, max_positions + 1):
        if unranked <= 0:
            break
        if rank not in occupied:
            occupied.add(rank)
            unranked -= 1
    return next(
        (rank for rank in range(1, max_positions + 1) if rank not in occupied),
        None,
    )


def cap_lots_to_allocation(
    lots: int,
    symbol: str,
    premium: float,
    allocation: RankedAllocation | None,
    *,
    use_full_remaining: bool = False,
) -> int:
    """Apply the final cash sleeve after all strategy force-max sizing paths."""
    if allocation is None:
        return max(0, int(lots))
    unit_cost = float(premium or 0) * lot_multiplier(symbol)
    if unit_cost <= 0:
        return 0

    settings = get_settings()
    budget = float(allocation.budgetInr or 0)
    remaining = float(allocation.remainingBeforeInr or 0)
    if (
        use_full_remaining
        and allocation.rank == 1
        and bool(
            getattr(settings, "ftv_allocation_full_remaining_on_full_sleeve_enabled", True)
        )
    ):
        budget = max(budget, remaining)
    if (
        allocation.rank == 1
        and bool(getattr(settings, "ftv_allocation_rank_one_min_one_lot_enabled", True))
        and budget < unit_cost <= remaining
    ):
        budget = remaining
    # Never above the per-trade cap (PER_TRADE_CAPITAL_PCT; the risk engine allows +2%).
    # A lot over it was sized here, then rejected as per_trade_capital_exceeded, burning
    # the cycle's only attempt (owner Dec 23: 85% per trade; ranked sleeve is still 90%).
    per_trade_inr = float(getattr(get_capital_snapshot(), "perTradeCapitalInr", 0) or 0)
    if per_trade_inr > 0:
        budget = min(budget, per_trade_inr * 1.02)

    if budget <= 0:
        return 0
    affordable = int(budget / unit_cost)
    return max(0, min(int(lots), affordable))


def effective_ranked_allocation(
    allocation: RankedAllocation,
    *,
    use_full_remaining: bool = False,
) -> RankedAllocation:
    """Bump rank-1 budget to full remaining when pad-lane / FTV sleeve authorizes."""
    if allocation.rank != 1 or not use_full_remaining:
        return allocation
    settings = get_settings()
    if not bool(
        getattr(settings, "ftv_allocation_full_remaining_on_full_sleeve_enabled", True)
    ):
        return allocation
    remaining = float(allocation.remainingBeforeInr or 0)
    if remaining <= allocation.budgetInr + 1e-6:
        return allocation
    return RankedAllocation(
        rank=allocation.rank,
        budgetInr=remaining,
        remainingBeforeInr=allocation.remainingBeforeInr,
        cashReserveInr=allocation.cashReserveInr,
        capitalBaseInr=allocation.capitalBaseInr,
        committedInr=allocation.committedInr,
        weight=allocation.weight,
    )


def one_lot_unit_cost_inr(symbol: str, premium: float) -> float:
    return max(0.0, float(premium or 0) * lot_multiplier(symbol))


def capital_book_summary(
    state: AutoTraderState,
    *,
    planned: Sequence[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """One reconciled view for execution state and the Upstox manager UI."""
    cap = get_capital_snapshot()
    settings = get_settings()
    capital_base = _allocation_capital_base(cap)
    committed = open_exposure_inr(state)
    reserve = _allocation_reserve_inr(capital_base)
    remaining = _book_remaining_inr(state, cap)
    active = []
    for trade in state.openPaperTrades:
        ctx = getattr(trade, "entryContext", None) or {}
        active.append(
            {
                "tradeId": getattr(trade, "id", ""),
                "symbol": getattr(trade, "symbol", ""),
                "side": getattr(getattr(trade, "side", ""), "value", getattr(trade, "side", "")),
                "strike": float(getattr(trade, "strike", 0) or 0),
                "lots": int(getattr(trade, "lots", 0) or 0),
                "rank": ctx.get("allocationRank"),
                "budgetInr": ctx.get("allocationBudgetInr"),
                "committedInr": round(trade_exposure_inr(trade), 2),
            }
        )
    return {
        "enabled": bool(getattr(settings, "ftv_ranked_allocation_enabled", True)),
        "capitalBaseInr": round(capital_base, 2),
        "committedInr": round(committed, 2),
        "cashReserveInr": round(reserve, 2),
        "remainingInr": round(remaining, 2),
        "remainingAllocationPct": round(
            max(
                0.0,
                min(
                    1.0,
                    float(
                        getattr(settings, "ftv_allocation_remaining_pct", 0) or 0
                    ),
                ),
            ),
            4,
        ),
        "nextTradeBudgetInr": round(
            remaining
            * max(
                0.0,
                min(
                    1.0,
                    float(
                        getattr(settings, "ftv_allocation_remaining_pct", 0) or 0
                    ),
                ),
            ),
            2,
        ),
        "utilizationPct": round((committed / capital_base * 100) if capital_base else 0, 1),
        "weights": ranked_allocation_weights(),
        "maxPositions": max(
            1,
            int(getattr(settings, "ftv_allocation_max_positions", 3) or 3),
        ),
        "maxSameSide": max(
            1,
            int(getattr(settings, "ftv_allocation_max_same_side", 2) or 2),
        ),
        "activeAllocations": active,
        "plannedAllocations": list(planned or []),
    }


def max_lots_for_capital(symbol: str, premium: float) -> int:
    """Max lots affordably within the configured per-trade capital budget."""
    cap = get_capital_snapshot()
    settings = get_settings()
    mult = lot_multiplier(symbol)
    if premium <= 0 or mult <= 0:
        return 1
    budget = cap.perTradeCapitalInr
    if budget <= 0:
        budget = _effective_capital_inr(cap.availableMarginInr) * settings.per_trade_capital_pct
    return max(1, int(budget / (premium * mult)))


def max_lots_for_capital_pct(symbol: str, premium: float, capital_pct: float) -> int:
    """Affordable lots for an explicit share of currently available capital."""
    cap = get_capital_snapshot()
    mult = lot_multiplier(symbol)
    if premium <= 0 or mult <= 0:
        return 1
    pct = max(0.0, min(1.0, float(capital_pct or 0.0)))
    # Owner (Dec 22): no sleeve sizes past the per-trade budget (PER_TRADE_CAPITAL_PCT).
    # The risk engine rejects any entry over it, so a 90% sleeve under an 85% budget
    # would turn a good pick into a per_trade_capital_exceeded reject instead of fewer lots.
    per_trade_pct = float(getattr(get_settings(), "per_trade_capital_pct", 0) or 0)
    if per_trade_pct > 0:
        pct = min(pct, per_trade_pct)
    budget = _effective_capital_inr(cap.availableMarginInr) * pct
    return max(1, int(budget / (premium * mult)))


def executed_entry_always_max_lots_enabled(settings=None) -> bool:
    s = settings or get_settings()
    return bool(getattr(s, "executed_entry_always_max_lots", True))


def entry_mode_eligible_for_executed_max_lots(mode: str) -> bool:
    return str(mode or "").lower() in ("explosion", "scalp")


def force_executed_entry_max_lots(
    lots: int,
    symbol: str,
    premium: float,
    *,
    mode: str = "",
    settings=None,
) -> int:
    """Capital max lots for any gated explosion/scalp entry (best-trade-only policy)."""
    s = settings or get_settings()
    if not executed_entry_always_max_lots_enabled(s):
        return int(lots)
    if not entry_mode_eligible_for_executed_max_lots(mode):
        return int(lots)
    return max(int(lots), max_lots_for_capital(symbol, premium))


def apply_explosion_always_max_lots(
    lots: int,
    symbol: str,
    premium: float,
    *,
    mode: str = "",
) -> int:
    """Floor explosion entries at capital max lots when enabled."""
    settings = get_settings()
    if executed_entry_always_max_lots_enabled(settings):
        return force_executed_entry_max_lots(
            lots, symbol, premium, mode=mode or "explosion", settings=settings,
        )
    if str(mode or "").lower() != "explosion":
        return int(lots)
    if not bool(getattr(settings, "explosion_always_force_max_lots", True)):
        return int(lots)
    return max(int(lots), max_lots_for_capital(symbol, premium))


def cap_lots_for_base_retest(
    lots: int,
    symbol: str,
    entry_premium: float,
    base_premium: float,
) -> int:
    """Cap lots so a normal retest to the LOCAL BASE can't exceed a % of capital.

    A near-base entry (entry a few % above its base) will usually retest the base before it
    runs. With full-capital sizing on a cheap option that ordinary dip can be huge in rupees —
    the +185% Aug31 24150 CE would have been stopped at −₹21k on the retest at ₹2L capital
    before the rally. This sizes the position so (entry − base) × units stays within
    size_to_base_retest_max_pct_of_capital, so the base retest cannot trip the per-trade / daily
    stop and shake the winner out. Only ever REDUCES lots (protective); no-op if disabled or the
    base is unknown.
    """
    settings = get_settings()
    if executed_entry_always_max_lots_enabled(settings):
        return int(lots)
    if not bool(getattr(settings, "size_to_base_retest_enabled", True)):
        return int(lots)
    mult = lot_multiplier(symbol)
    if float(entry_premium or 0) <= float(base_premium or 0):
        return int(lots)  # not a near-base long above its base — rule doesn't apply
    # Size for a modest break BELOW the base, not just a touch of it — winners often wick a few
    # % under the base before running (Aug31 24150 CE broke ~1pt under its base, then +185%).
    buffer = float(
        getattr(settings, "size_to_base_retest_break_buffer_pct", 0.15) or 0.15
    )
    stop_floor = float(base_premium or 0) * (1.0 - max(0.0, buffer))
    risk_pts = float(entry_premium or 0) - stop_floor
    if mult <= 0 or risk_pts <= 0 or base_premium <= 0:
        return int(lots)
    cap = get_capital_snapshot()
    capital = _effective_capital_inr(cap.availableMarginInr or 0) or float(
        getattr(settings, "fallback_capital_inr", 200_000.0) or 200_000.0
    )
    pct = float(
        getattr(settings, "size_to_base_retest_max_pct_of_capital", 0.10) or 0.10
    )
    max_retest_loss = capital * max(0.0, pct)
    if max_retest_loss <= 0:
        return int(lots)
    max_lots = int(max_retest_loss / (risk_pts * mult))
    return max(1, min(int(lots), max_lots))


def clamp_lots(lots: int, symbol: str = "", premium: float = 0.0) -> int:
    """Clamp to min lots and capital-derived max (optional hard ceiling)."""
    settings = get_settings()
    min_l = max(1, settings.min_lots_per_trade or settings.simple_min_lots or 1)
    if symbol and premium > 0:
        cap_max = max_lots_for_capital(symbol, premium)
    elif settings.max_lots_per_trade > 0:
        cap_max = settings.max_lots_per_trade
    else:
        cap_max = lots
    hard = settings.max_lots_per_trade
    if hard > 0:
        cap_max = min(cap_max, hard)
    return max(min_l, min(lots, cap_max))


def _lot_tiers(capital_inr: float) -> tuple[int, int, int]:
    """Lot bands for UI — derived from capital, not fixed 100-lot ceiling."""
    settings = get_settings()
    min_l = max(1, settings.simple_min_lots or 1)
    ref_premium = 45.0
    ref_mult = lot_multiplier("NIFTY")
    budget = capital_inr * settings.per_trade_capital_pct
    cap_max = max(1, int(budget / (ref_premium * ref_mult))) if ref_mult else 50
    tgt = max(min_l, int(cap_max * 0.75))
    return min_l, tgt, cap_max


def _parse_upstox_funds(data: dict[str, Any]) -> tuple[float, float, float]:
    equity = data.get("equity") or data
    available = float(
        equity.get("available_margin")
        or equity.get("available_margin_cash")
        or equity.get("available")
        or 0
    )
    used = float(equity.get("used_margin") or equity.get("utilised_margin") or 0)
    total = float(
        equity.get("net")
        or equity.get("total_margin")
        or (available + used)
        or 0
    )
    return available, used, total


async def refresh_capital_from_upstox(
    client,
    *,
    force: bool = False,
) -> CapitalSnapshot:
    """Pull live margin from Upstox and derive static risk/lot tiers."""
    if not should_use_live_broker_capital():
        return ensure_paper_sizing_capital()
    settings = get_settings()
    now = datetime.now(IST).isoformat()
    min_l, tgt_l, max_l = _lot_tiers(settings.fallback_capital_inr)

    await refresh_lot_sizes(client)

    try:
        funds = (
            await client.get_funds(force=True)
            if force
            else await client.get_funds()
        )
        available, used, total = _parse_upstox_funds(funds if isinstance(funds, dict) else {})
        if available <= 0 and total > 0:
            available = total - used
        if available <= 0:
            raise ValueError("zero margin from Upstox")
        available = _effective_capital_inr(available)
        total = _effective_capital_inr(total) if total > 0 else available
        source = "upstox"
    except Exception as e:
        if force:
            raise
        logger.warning("Upstox capital fetch failed, using fallback: %s", e)
        available = settings.fallback_capital_inr
        available = _effective_capital_inr(available)
        used = 0.0
        total = available
        source = "fallback"

    min_l, tgt_l, max_l = _lot_tiers(available)
    per_trade_capital = available * settings.per_trade_capital_pct
    per_trade = per_trade_capital
    max_exposure = per_trade_capital

    snap = CapitalSnapshot(
        availableMarginInr=available,
        usedMarginInr=used,
        totalEquityInr=total or available,
        source=source,
        perTradeRiskInr=per_trade,
        perTradeCapitalInr=per_trade_capital,
        maxExposureInr=max_exposure,
        minLots=min_l,
        targetLots=tgt_l,
        maxLots=max_l,
        fetchedAt=now,
    )
    global _capital
    _capital = snap
    return snap


def should_use_live_broker_capital() -> bool:
    """Only size from Upstox margin when live trading is enabled.

    Paper mode always uses fallback_capital_inr (default ₹2L) or a manual book cap —
    never the broker's leftover live margin (which caused ftv_allocation_below_one_lot
    at ~₹573 while the paper book was ₹2L).
    """
    settings = get_settings()
    return bool(
        getattr(settings, "use_upstox_capital_for_sizing", False)
        and getattr(settings, "enable_live_trading", False)
    )


def _build_fallback_capital_snapshot() -> CapitalSnapshot:
    settings = get_settings()
    base = (
        float(_manual_capital_limit_inr)
        if _manual_capital_limit_inr is not None
        else float(settings.fallback_capital_inr)
    )
    effective = _effective_capital_inr(base)
    min_l, tgt_l, max_l = _lot_tiers(effective)
    budget = effective * settings.per_trade_capital_pct
    return CapitalSnapshot(
        availableMarginInr=effective,
        totalEquityInr=effective,
        source="manual" if _manual_capital_limit_inr is not None else "fallback",
        perTradeRiskInr=budget,
        perTradeCapitalInr=budget,
        maxExposureInr=budget,
        minLots=min_l,
        targetLots=tgt_l,
        maxLots=max_l,
    )


def get_capital_snapshot() -> CapitalSnapshot:
    global _capital
    if not should_use_live_broker_capital():
        if _capital is None or str(_capital.source or "").lower() == "upstox":
            _capital = _build_fallback_capital_snapshot()
        return _capital
    if _capital is not None:
        return _capital
    return _build_fallback_capital_snapshot()


def _capital_tier_entries_enabled(settings: Any) -> bool:
    """Only explicit ``True`` arms tiering (MagicMock attrs are otherwise truthy)."""
    return getattr(settings, "capital_tier_entry_symbols_enabled", False) is True


def expiry_index_priority_suppressed(settings: Any | None = None) -> bool:
    """
    When the capital book is at/below ``capital_tier_nifty_min_inr``, do not apply
    cross-index / open-lane expiry priority (NIFTY-first on Tue, etc.) — only the
    tier-allowed symbols (default SENSEX) trade with legacy per-index lanes.
    """
    settings = settings or get_settings()
    if not _capital_tier_entries_enabled(settings):
        return False
    threshold = float(getattr(settings, "capital_tier_nifty_min_inr", 200_000) or 200_000)
    return entry_capital_book_inr(settings) <= threshold


def entry_capital_book_inr(settings: Any | None = None) -> float:
    """Capital book used for tiered index entry policy (sizing snapshot, not open MTM)."""
    settings = settings or get_settings()
    snap = get_capital_snapshot()
    book = float(snap.availableMarginInr or snap.totalEquityInr or 0)
    if book > 0:
        return book
    return float(
        getattr(settings, "max_sizing_capital_inr", 0)
        or getattr(settings, "fallback_capital_inr", 0)
        or 0
    )


def sensex_has_in_band_explosion_alert(snap: Any, settings: Any | None = None) -> bool:
    """True when at least one SENSEX explosion alert passes premium_in_band."""
    settings = settings or get_settings()
    if snap is None or not getattr(snap, "dataAvailable", False):
        return False
    from app.engines.premium_filter import premium_in_band

    for alert in getattr(snap, "explosionAlerts", None) or []:
        if not isinstance(alert, dict):
            continue
        prem = float(alert.get("lastPremium") or alert.get("premium") or 0)
        if prem <= 0:
            continue
        peak = float(alert.get("peakMovePct") or alert.get("dailyMovePct") or 0)
        if premium_in_band(prem, mode="explosion", peak_move_pct=peak, snap=snap):
            return True
    return False


def effective_entry_symbols_with_snapshots(
    settings: Any | None = None,
    snapshots: dict[str, Any] | None = None,
) -> frozenset[str]:
    """Tier symbols plus NIFTY when SENSEX-only book has no in-band explosion alerts."""
    base = effective_entry_symbols(settings)
    if not snapshots or not _capital_tier_entries_enabled(settings):
        return base
    if not getattr(settings, "capital_tier_nifty_oob_fallback_enabled", False) is True:
        return base
    if "NIFTY" in base or "SENSEX" not in base:
        return base
    sensex = snapshots.get("SENSEX") or snapshots.get("sensex")
    if sensex_has_in_band_explosion_alert(sensex, settings):
        return base
    expanded = set(base) | {"NIFTY"}
    return frozenset(expanded)


def effective_entry_symbols(settings: Any | None = None) -> frozenset[str]:
    """Symbols eligible for new entries — may be a subset of `settings.symbols` when book is small."""
    settings = settings or get_settings()
    configured = {
        str(s or "").strip().upper()
        for s in (getattr(settings, "symbols", None) or [])
        if str(s or "").strip()
    }
    if not _capital_tier_entries_enabled(settings):
        # Empty set = no symbol filter (tests/mocks without `symbols`).
        return frozenset(configured)
    if not configured:
        configured = {"SENSEX"}
    threshold = float(getattr(settings, "capital_tier_nifty_min_inr", 200_000) or 200_000)
    if entry_capital_book_inr(settings) > threshold:
        return frozenset(configured)
    low_csv = str(
        getattr(settings, "capital_tier_symbols_below_inr_csv", "SENSEX") or "SENSEX"
    )
    low = {s.strip().upper() for s in low_csv.split(",") if s.strip()}
    allowed = configured & low
    return frozenset(allowed if allowed else low)


def entry_symbol_allowed(
    symbol: str,
    settings: Any | None = None,
    snapshots: dict[str, Any] | None = None,
) -> tuple[bool, str]:
    sym = str(symbol or "").strip().upper()
    allowed = (
        effective_entry_symbols_with_snapshots(settings, snapshots)
        if snapshots
        else effective_entry_symbols(settings)
    )
    if not allowed or sym in allowed:
        return True, "ok"
    return False, "below_capital_tier_symbol_blocked"


def capital_tier_entry_summary(settings: Any | None = None) -> dict[str, Any]:
    settings = settings or get_settings()
    book = round(entry_capital_book_inr(settings), 2)
    threshold = float(getattr(settings, "capital_tier_nifty_min_inr", 200_000) or 200_000)
    symbols = sorted(effective_entry_symbols(settings))
    return {
        "enabled": _capital_tier_entries_enabled(settings),
        "capitalBookInr": book,
        "unlockAboveInr": threshold,
        "niftyUnlocked": book > threshold,
        "niftyOobFallbackEnabled": bool(
            getattr(settings, "capital_tier_nifty_oob_fallback_enabled", False) is True
        ),
        "expiryIndexPrioritySuppressed": expiry_index_priority_suppressed(settings),
        "entrySymbols": symbols,
        "configuredSymbols": list(getattr(settings, "symbols", None) or []),
        "belowInrSymbolsCsv": str(
            getattr(settings, "capital_tier_symbols_below_inr_csv", "SENSEX") or "SENSEX"
        ),
    }


def set_manual_capital_limit(amount: float) -> CapitalSnapshot:
    """Set the operator sizing ceiling used by every capital calculation."""
    value = float(amount)
    if value <= 0:
        raise ValueError("Capital allocation must be positive")
    global _capital, _manual_capital_limit_inr
    _manual_capital_limit_inr = value
    effective = _effective_capital_inr(value)
    settings = get_settings()
    min_l, tgt_l, max_l = _lot_tiers(effective)
    budget = effective * settings.per_trade_capital_pct
    _capital = CapitalSnapshot(
        availableMarginInr=effective,
        totalEquityInr=effective,
        source="manual",
        perTradeRiskInr=budget,
        perTradeCapitalInr=budget,
        maxExposureInr=budget,
        minLots=min_l,
        targetLots=tgt_l,
        maxLots=max_l,
        fetchedAt=datetime.now(IST).isoformat(),
    )
    return _capital


def compute_realized_session_pnl(state: AutoTraderState) -> float:
    """Booked session PnL — closed legs only (no open MTM)."""
    from app.engines.session_trade_integrity import real_session_closed_trades

    today = datetime.now(IST).strftime("%Y-%m-%d")
    return sum(
        t.pnlInr
        for t in real_session_closed_trades(state)
        if (t.sessionDate or today) == today
    )


def compute_session_pnl(state: AutoTraderState) -> float:
    """Realtime session PnL = closed today + open unrealized."""
    from app.engines.session_trade_integrity import (
        is_phantom_session_trade,
        real_session_closed_trades,
    )

    today = datetime.now(IST).strftime("%Y-%m-%d")
    closed = sum(
        t.pnlInr
        for t in real_session_closed_trades(state)
        if (t.sessionDate or today) == today
    )
    open_pnl = sum(
        t.pnlInr for t in state.openPaperTrades if not is_phantom_session_trade(t)
    )
    return closed + open_pnl


def _capital_base_for_stages() -> float:
    settings = get_settings()
    return settings.max_sizing_capital_inr or settings.fallback_capital_inr


def resolve_daily_loss_stop_inr(
    capital_base: float | None = None,
    settings: Any | None = None,
) -> float:
    """Session loss ceiling for new entries — pct of capital book when pct > 0."""
    settings = settings or get_settings()
    pct = float(getattr(settings, "daily_loss_stop_capital_pct", 0) or 0)
    if pct > 0:
        if capital_base is not None:
            base = float(capital_base)
        else:
            base = float(
                getattr(settings, "max_sizing_capital_inr", 0)
                or getattr(settings, "fallback_capital_inr", 0)
                or _capital_base_for_stages()
            )
        return max(0.0, round(base * pct, 2))
    return float(getattr(settings, "daily_loss_stop_inr", 0) or 0)


def _resolve_daily_target_inr(capital_base: float) -> float:
    from app.engines.daily_18pct_strategy import resolve_daily_target_inr
    return resolve_daily_target_inr(capital_base)


def _stage_pcts_from_settings(settings) -> list[float]:
    raw = getattr(settings, "daily_profit_stage_pcts", None)
    if callable(raw):
        return raw()
    if isinstance(raw, list):
        return raw
    csv = getattr(settings, "daily_profit_stage_pcts_csv", "0.55,0.88,1.12")
    return [float(x.strip()) for x in str(csv).split(",") if x.strip()]


def _stage_thresholds(capital_base: float, daily_target: float, settings) -> list[float]:
    """Profit lock thresholds — multiples of daily 18% target or legacy capital %."""
    if settings.daily_profit_stage_from_target and daily_target > 0:
        mults = settings.daily_profit_stage_target_mults()
        return [daily_target * m for m in mults[:3]]
    pcts = _stage_pcts_from_settings(settings) or [0.55, 0.88, 1.12]
    return [capital_base * p for p in pcts[:3]]


def _build_profit_stages(
    capital_base: float,
    best_pnl: float,
    thresholds: list[float],
    *,
    from_target: bool = False,
) -> list[ProfitStage]:
    if from_target:
        labels = ["50% of daily target", "100% of daily target (18%)", "150% of daily target"]
    else:
        labels = ["55% lock", "88% lock", "112% lock"]
    stages: list[ProfitStage] = []
    for i, threshold in enumerate(thresholds[:3]):
        pct = (threshold / capital_base) if capital_base > 0 and not from_target else 0.0
        stages.append(
            ProfitStage(
                stage=i + 1,
                pct=pct,
                thresholdInr=threshold,
                reached=best_pnl >= threshold,
                label=labels[i] if i < len(labels) else f"Stage {i + 1}",
            )
        )
    if len(thresholds) >= 3 and best_pnl > thresholds[2]:
        stages.append(
            ProfitStage(
                stage=4,
                pct=0.0,
                thresholdInr=best_pnl,
                reached=True,
                label="Peak lock (max day)",
            )
        )
    return stages


def _compute_stage_lock(
    session_pnl: float,
    best_pnl: float,
    highest_stage: int,
    thresholds: list[float],
) -> tuple[int, float, int]:
    """
    Returns (highest_stage, locked_floor_inr, current_stage_display).
    Stage 1–3: floor = threshold when that stage is reached.
    Stage 4: floor trails session peak once above final threshold.
    """
    if len(thresholds) < 3:
        thresholds = thresholds + [0.0] * (3 - len(thresholds))

    if best_pnl >= thresholds[0]:
        highest_stage = max(highest_stage, 1)
    if best_pnl >= thresholds[1]:
        highest_stage = max(highest_stage, 2)
    if best_pnl >= thresholds[2]:
        highest_stage = max(highest_stage, 3)

    if highest_stage >= 3 and best_pnl > thresholds[2]:
        return highest_stage, best_pnl, 4

    if highest_stage >= 3:
        return highest_stage, thresholds[2], 3
    if highest_stage >= 2:
        return highest_stage, thresholds[1], 2
    if highest_stage >= 1:
        return highest_stage, thresholds[0], 1
    return highest_stage, 0.0, 0



def restore_daily_profit_peak(
    closed_trades: list,
    open_trades: list | None = None,
    *,
    now: datetime | None = None,
) -> dict:
    """Rebuild the day's booked-profit peak + stage after a mid-session restart.

    ``update_daily_profit_gate`` keeps the peak (``_best_pnl``) and the highest stage only
    in memory; a restart re-anchored the lock on the CURRENT booked PnL (₹50k peak given
    back to ₹30k -> lock floor recomputed from ₹30k). Replays today's closes in order with
    the same rules the live gate applies each cycle (peak = max booked PnL; the "flat and
    gave back >1/3" re-anchor; stage ratchet). Merge-only: never lowers a live peak.
    """
    global _best_pnl, _session_date, _highest_stage
    settings = get_settings()
    current = now or datetime.now(IST)
    if current.tzinfo is None:
        current = current.replace(tzinfo=IST)
    today = current.astimezone(IST).strftime("%Y-%m-%d")

    def _ts(value):
        if value is None:
            return None
        return value.replace(tzinfo=IST) if value.tzinfo is None else value.astimezone(IST)

    closes = sorted(
        (t for t in closed_trades if _ts(getattr(t, "closedAt", None)) is not None),
        key=lambda t: _ts(t.closedAt),
    )
    every = [*closes, *(open_trades or [])]
    capital_base = _capital_base_for_stages()
    thresholds = _stage_thresholds(
        capital_base, _resolve_daily_target_inr(capital_base), settings
    )
    stage_locks = bool(settings.daily_profit_stage_locks_enabled)
    realized = 0.0
    best = 0.0
    stage = 0
    for trade in closes:
        at = _ts(trade.closedAt)
        realized += float(trade.pnlInr or 0)
        best = max(best, realized)
        still_open = any(
            other is not trade
            and _ts(getattr(other, "openedAt", None)) is not None
            and _ts(other.openedAt) <= at
            and (_ts(getattr(other, "closedAt", None)) is None or _ts(other.closedAt) > at)
            for other in every
        )
        if not still_open and realized > 0 and best > realized * 1.5:
            best = realized
            stage = 0
        if stage_locks:
            stage, _, _ = _compute_stage_lock(realized, best, stage, thresholds)

    if _session_date != today:
        _session_date = today
        _best_pnl = 0.0
        _highest_stage = 0
    _best_pnl = max(_best_pnl, best)
    _highest_stage = max(_highest_stage, stage)
    return {
        "bookedPnlInr": round(realized, 2),
        "bestPnlInr": round(_best_pnl, 2),
        "highestStage": _highest_stage,
    }

def update_daily_profit_gate(
    state: AutoTraderState,
    snapshots: dict | None = None,
) -> DailyProfitGate:
    """
    Staged profit locks on sizing capital (₹2L default):
      Min ₹22K milestone (no stop) · Lock 1: 55% · Lock 2: 88% · Lock 3: 112% · Lock 4: peak of day
    New entries pause if session PnL falls below the highest stage floor reached.
    """
    global _best_pnl, _session_date, _highest_stage
    settings = get_settings()
    today = datetime.now(IST).strftime("%Y-%m-%d")

    if _session_date != today:
        _session_date = today
        _best_pnl = 0.0
        _highest_stage = 0

    capital_base = _capital_base_for_stages()
    session_pnl = compute_session_pnl(state)
    realized_pnl = compute_realized_session_pnl(state)
    _best_pnl = max(_best_pnl, realized_pnl)
    if (
        not state.openPaperTrades
        and realized_pnl > 0
        and _best_pnl > realized_pnl * 1.5
    ):
        # Peak lock must not anchor on open MTM that was given back at exit (Oct 22 73200).
        _best_pnl = realized_pnl
        _highest_stage = 0
    min_target = _resolve_daily_target_inr(capital_base)
    min_hit = _best_pnl >= min_target

    from_target = getattr(settings, "daily_profit_stage_from_target", False)
    thresholds = _stage_thresholds(capital_base, min_target, settings)
    stages = _build_profit_stages(
        capital_base, _best_pnl, thresholds, from_target=from_target,
    )

    if settings.daily_profit_stage_locks_enabled:
        _highest_stage, locked_floor, current_stage = _compute_stage_lock(
            session_pnl, _best_pnl, _highest_stage, thresholds,
        )
    else:
        # Legacy single trail
        locked_floor = max(0.0, _best_pnl - settings.daily_profit_trail_inr)
        current_stage = 0
        if _best_pnl >= settings.daily_profit_trail_inr and session_pnl <= locked_floor:
            pass  # handled below

    gate = DailyProfitGate(
        targetInr=min_target,
        trailInr=settings.daily_profit_trail_inr,
        capitalBaseInr=capital_base,
        sessionPnlInr=session_pnl,
        bestPnlInr=_best_pnl,
        trailFloorInr=locked_floor,
        lockedFloorInr=locked_floor,
        currentStage=current_stage,
        minTargetHit=min_hit,
        targetHit=min_hit,
        stages=stages,
    )

    loss_stop = resolve_daily_loss_stop_inr(capital_base)
    if loss_stop > 0 and session_pnl <= -abs(loss_stop):
        if snapshots:
            from app.engines.bad_day_routing import expiry_daily_loss_stop_bypass_active

            if expiry_daily_loss_stop_bypass_active(state, snapshots):
                gate.newEntriesAllowed = True
                gate.dailyLossStopExpiryTopOnly = True
                gate.status = "DAILY_LOSS_STOP_EXPIRY_TOP_BYPASS"
                gate.message = (
                    f"Daily loss stop bypass: session ₹{session_pnl:,.0f} ≤ −₹{loss_stop:,.0f} "
                    "— same-day expiry top trades only."
                )
                return gate
        gate.newEntriesAllowed = False
        gate.status = "DAILY_LOSS_STOP"
        gate.message = (
            f"Daily loss stop: session ₹{session_pnl:,.0f} ≤ −₹{loss_stop:,.0f} "
            "— new entries paused."
        )
        return gate

    if settings.daily_profit_stage_locks_enabled:
        block_min_stage = max(1, int(settings.daily_profit_stage_block_entries_min_stage))
        below_floor = locked_floor > 0 and session_pnl < locked_floor
        should_block = below_floor and current_stage >= block_min_stage
        if should_block:
            gate.trailLocked = True
            gate.newEntriesAllowed = False
            gate.status = "STAGE_LOCK"
            if current_stage >= 4:
                gate.message = (
                    f"Peak lock: session ₹{session_pnl:,.0f} below day high floor "
                    f"₹{locked_floor:,.0f} — entries paused."
                )
            else:
                pct_label = ""
                if 0 < current_stage <= len(thresholds):
                    pct_label = f"₹{thresholds[current_stage - 1]:,.0f} floor"
                gate.message = (
                    f"Stage {current_stage} lock ({pct_label}): "
                    f"session ₹{session_pnl:,.0f} < floor ₹{locked_floor:,.0f} — protecting profits."
                )
        elif below_floor and current_stage > 0:
            gate.trailLocked = False
            gate.newEntriesAllowed = True
            gate.status = "STAGE_CAUTION"
            gate.message = (
                f"Stage {current_stage} caution: session ₹{session_pnl:,.0f} dipped below "
                f"₹{locked_floor:,.0f} floor — still building toward ₹{min_target:,.0f} (18%)"
            )
        else:
            gate.newEntriesAllowed = True
            gate.status = "ACTIVE"
            if current_stage >= 4:
                gate.message = (
                    f"Peak mode · floor ₹{locked_floor:,.0f} · min ₹{min_target:,.0f} ✓ · "
                    f"no upside cap"
                )
            elif current_stage >= 1:
                next_idx = current_stage
                if current_stage < 3:
                    nxt = thresholds[current_stage] if current_stage < len(thresholds) else thresholds[-1]
                    gate.message = (
                        f"Stage {current_stage} active · floor ₹{locked_floor:,.0f} · "
                        f"next lock ₹{nxt:,.0f} · target ₹{min_target:,.0f} (18%)"
                        + (" ✓" if min_hit else f" · {session_pnl / min_target * 100:.0f}%")
                    )
                else:
                    gate.message = (
                        f"Stage 3 · floor ₹{locked_floor:,.0f} · "
                        f"above → peak lock · target ₹{min_target:,.0f}" + (" ✓" if min_hit else "")
                    )
            else:
                gate.message = (
                    f"Daily target ₹{min_target:,.0f} (18% of ₹{capital_base:,.0f})"
                    + (f" · {session_pnl / min_target * 100:.0f}%" if min_target else "")
                    + (" ✓" if min_hit else "")
                    + f" · 1st lock at ₹{thresholds[0]:,.0f}"
                )
    else:
        # Legacy fallback
        if session_pnl >= min_target:
            gate.minTargetHit = True
            gate.targetHit = True
        trail_floor = max(0.0, _best_pnl - settings.daily_profit_trail_inr)
        gate.trailFloorInr = trail_floor
        gate.lockedFloorInr = trail_floor
        if _best_pnl >= settings.daily_profit_trail_inr and session_pnl <= trail_floor:
            gate.trailLocked = True
            gate.newEntriesAllowed = False
            gate.status = "TRAIL_LOCK"
            gate.message = f"Trail lock: fell ₹{settings.daily_profit_trail_inr:,.0f} from peak ₹{_best_pnl:,.0f}"
        else:
            gate.newEntriesAllowed = True
            gate.status = "ACTIVE"
            gate.message = f"Peak ₹{_best_pnl:,.0f} · trail floor ₹{trail_floor:,.0f}"

    return gate


def compute_lots(
    symbol: str,
    premium: float,
    stop_points: float,
    tqs: float = 70.0,
    strategy_type: StrategyType = StrategyType.SCALP,
    confidence: float = 70.0,
    tier: Optional[str] = None,
) -> int:
    """
    Max lots on 85% of sizing capital: floor(budget / (premium × lot_multiplier)).
    Optional hard caps apply only when max_lots_per_trade / strategy caps are > 0.
    """
    settings = get_settings()

    if premium <= 0:
        return 1

    if settings.aggressive_lot_sizing:
        lots = max_lots_for_capital(symbol, premium)
    else:
        cap = get_capital_snapshot()
        mult = lot_multiplier(symbol)
        trade_budget = cap.perTradeCapitalInr
        if trade_budget <= 0:
            trade_budget = _effective_capital_inr(cap.availableMarginInr) * settings.per_trade_capital_pct
        margin_per_lot = premium * mult
        if margin_per_lot <= 0:
            return 1
        lots = int(trade_budget / margin_per_lot)
        risk_per_lot = stop_points * mult
        lots_by_risk = int(cap.perTradeRiskInr / risk_per_lot) if risk_per_lot > 0 else lots
        lots = min(lots, lots_by_risk, max_lots_for_capital(symbol, premium))
        lots = clamp_lots(max(settings.simple_min_lots, lots), symbol, premium)

    if settings.max_lots_per_trade > 0:
        lots = min(lots, settings.max_lots_per_trade)
    if strategy_type == StrategyType.SCALP and settings.scalp_max_lots > 0:
        lots = min(lots, settings.scalp_max_lots)
    elif strategy_type == StrategyType.EXPLOSIVE and settings.explosion_max_lots > 0:
        lots = min(lots, settings.explosion_max_lots)

    min_l = max(1, settings.min_lots_per_trade or settings.simple_min_lots or 1)
    return max(min_l, lots)


def tune_exit_plan_for_position(
    plan_dict: dict[str, Any],
    lots: int,
    premium: float,
    symbol: str,
    trade_budget_inr: float | None = None,
    preserve_lots_over_sl_budget: bool = False,
) -> dict[str, Any]:
    """Tune TP/SL for position — INR risk caps on 85% trade capital.

    Never crush a calculated/natural SL to a toy stop when lots are oversized.
    Instead shrink lots so stop × units fits the SL INR budget (Aug11 63-lot
    NIFTY kept 9pt SL while claiming SL ≤₹15k with ~₹37k real risk).
    """
    settings = get_settings()
    cap = get_capital_snapshot()
    mult = lot_multiplier(symbol)
    trade_budget = float(trade_budget_inr or 0)
    if trade_budget <= 0:
        trade_budget = cap.perTradeCapitalInr or (
            cap.availableMarginInr * settings.per_trade_capital_pct
        )
    lots = max(1, int(lots or 1))
    units = lots * mult
    if units <= 0 or premium <= 0:
        return plan_dict

    position_inr = premium * units
    reasoning = list(plan_dict.get("reasoning") or [])

    if plan_dict.get("targetPct"):
        return plan_dict

    plan_stop = float(plan_dict.get("stopPoints", settings.scalp_stop_points))
    plan_target = float(plan_dict.get("targetPoints", 6.0))
    plan_micro = float(plan_dict.get("microTargetPoints", 2.5))
    natural_stop = float(plan_dict.get("naturalStopPoints") or 0)

    max_sl_inr = trade_budget * settings.position_sl_cap_pct
    sl_pts_cap = max_sl_inr / units if units > 0 else 0.0
    target_inr = trade_budget * settings.position_tp_target_pct
    tp_pts_floor = target_inr / units if units > 0 else 0.0

    # Oversized lots (Jul29 32× SENSEX) crushed a ₹279 ITM natural ~28pt SL to 6pt.
    # Prefer the pre-chart naturalStopPoints when present (Jul30 chart→8pt crush).
    preserve = float(getattr(settings, "position_sl_preserve_natural_frac", 0.45) or 0.0)
    reference_stop = natural_stop if natural_stop > 0 else plan_stop
    if natural_stop > 0:
        preserve = max(
            preserve,
            float(getattr(settings, "explosion_sl_preserve_natural_frac", 0.85) or 0.85),
        )
    natural_floor = max(
        settings.scalp_stop_min_points,
        reference_stop * max(0.0, min(1.0, preserve)),
    )
    stop = max(natural_floor, min(max(plan_stop, natural_floor), sl_pts_cap))
    # If budget cap is below the calculated natural floor, keep the natural SL
    # and shrink lots so ₹ risk actually fits (don't lie about SL ≤ budget).
    if natural_stop > 0 and sl_pts_cap + 1e-9 < natural_floor:
        stop = natural_floor
        reasoning.append(
            f"Keep calculated SL {natural_floor:.1f}pt over budget cap {sl_pts_cap:.1f}pt "
            f"(natural {natural_stop:.1f}pt)"
        )
    elif sl_pts_cap + 1e-9 < natural_floor:
        stop = natural_floor
        reasoning.append(
            f"Size-tune SL floor {natural_floor:.1f}pt (preserve {preserve:.0%} of natural "
            f"{reference_stop:.1f}pt; budget cap was {sl_pts_cap:.1f}pt)"
        )

    # Honor the comment above: when preserving SL over the pt-cap, reduce size.
    # The one exception is an explicitly approved rank-1 first-lift. Its lot count
    # has already been bounded by the cash sleeve and hard lot ceiling; preserving
    # it here lets a genuine top local-base moment use the full allocated capital
    # without disguising the resulting INR stop risk.
    sl_risk_budget_override = False
    if stop > 0 and mult > 0 and max_sl_inr > 0:
        risk_at_size = stop * units
        if risk_at_size > max_sl_inr + 1e-6:
            if preserve_lots_over_sl_budget:
                sl_risk_budget_override = True
                reasoning.append(
                    f"Rank-1 first-lift full-budget override: keep {lots} lots with "
                    f"{stop:.1f}pt calculated SL (₹{risk_at_size:,.0f} risk vs "
                    f"₹{max_sl_inr:,.0f} standard budget)"
                )
            else:
                lots_fit = max(1, int(max_sl_inr / (stop * mult)))
                if lots_fit < lots:
                    reasoning.append(
                        f"Shrink lots {lots}→{lots_fit} so {stop:.1f}pt SL fits "
                        f"₹{max_sl_inr:,.0f} risk budget (was ₹{risk_at_size:,.0f})"
                    )
                    lots = lots_fit
                    units = lots * mult
                    position_inr = premium * units
                    sl_pts_cap = max_sl_inr / units if units > 0 else sl_pts_cap
                    tp_pts_floor = target_inr / units if units > 0 else tp_pts_floor

    target = max(plan_target, tp_pts_floor, settings.scalp_stop_points * 2)
    # Guard inverted R:R — a budget-capped stop can exceed the target floor.
    min_rr = float(getattr(settings, "position_min_risk_reward", 1.2) or 1.2)
    target = max(target, round(stop * min_rr, 2))
    micro = min(plan_micro, max(1.5, stop * 0.65))
    trail_arm = max(float(plan_dict.get("trailArmPoints", 3.0)), target * 0.35)
    trail_step = float(plan_dict.get("trailStepPoints", settings.scalp_trail_step_points))

    actual_sl_inr = stop * units
    if actual_sl_inr <= max_sl_inr + 1e-6:
        sl_msg = f"SL ≤₹{max_sl_inr:,.0f} ({stop:.1f}pt · ₹{actual_sl_inr:,.0f})"
    else:
        # Even 1 lot can exceed a tiny budget — never claim a false ceiling.
        sl_msg = (
            f"SL risk ₹{actual_sl_inr:,.0f} > budget ₹{max_sl_inr:,.0f} "
            f"({stop:.1f}pt · {lots} lot min)"
        )
    reasoning.append(
        f"Size tune: {lots} lots × {mult} units · ₹{position_inr:,.0f} notional · {sl_msg}"
    )
    reasoning.append(f"TP target ~₹{target_inr:,.0f} ({target:.1f}pt) on {settings.per_trade_capital_pct:.0%} capital")

    return {
        **plan_dict,
        "stopPoints": round(stop, 2),
        "targetPoints": round(target, 2),
        "microTargetPoints": round(micro, 2),
        "trailArmPoints": round(trail_arm, 2),
        # Refresh entry trail baseline after size raise so live retunes don't
        # compound from a pre-size 1.5pt chart arm (Jul29 24100 CE scratch).
        "entryTrailArmPoints": round(trail_arm, 2),
        "entryTargetPoints": round(target, 2),
        "entryStopPoints": round(stop, 2),
        "naturalStopPoints": round(natural_stop, 2) if natural_stop > 0 else plan_dict.get("naturalStopPoints"),
        "trailStepPoints": round(trail_step, 2),
        "lots": lots,
        "lotMultiplier": mult,
        "positionInr": round(position_inr, 2),
        "tradeBudgetInr": round(trade_budget, 2),
        "maxSlBudgetInr": round(max_sl_inr, 2),
        "actualSlRiskInr": round(actual_sl_inr, 2),
        "slRiskBudgetOverride": sl_risk_budget_override,
        "reasoning": reasoning,
    }
