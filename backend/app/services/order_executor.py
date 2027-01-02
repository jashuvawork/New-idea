"""Broker order execution for auto-trading."""

import asyncio
import logging
import time
from typing import Any, Awaitable, Callable, Optional

from app.engines.capital_allocator import lot_multiplier, set_lot_size
from app.models.schemas import PaperTrade, Side, SymbolSnapshot
from app.services.upstox import INDEX_KEYS, UpstoxClient, UpstoxError

logger = logging.getLogger(__name__)


def exit_order_tag(trade_id: str) -> str:
    """Stable broker tag used to reconcile an exit across process restarts."""
    return f"nqx_{str(trade_id)[:12]}"


_REJECTED_ORDER_STATUSES = {"rejected", "cancelled", "canceled"}
_COMPLETE_ORDER_STATUSES = {"complete", "completed", "filled"}


async def live_order_fill(client: UpstoxClient, order_id: str) -> dict[str, Any]:
    """Broker status and average price for one order id.

    Live exits are market sells. The snapshot that triggered the exit is not the
    fill. The booked exit is this average once the order is complete.
    """
    wanted = str(order_id or "")
    if not wanted:
        return {"status": "", "averagePrice": 0.0, "filledQuantity": 0.0, "statusMessage": ""}
    # Order status is on the stop path: skip the rate-limit cooldown like the SELL itself.
    for order in await _exit_broker_call(client, "get_order_book"):
        if not isinstance(order, dict):
            continue
        if str(order.get("order_id") or "") != wanted:
            continue
        status = str(order.get("status") or "").lower()
        try:
            average = float(order.get("average_price") or 0)
        except (TypeError, ValueError):
            average = 0.0
        try:
            filled = float(order.get("filled_quantity") or 0)
        except (TypeError, ValueError):
            filled = 0.0
        return {
            "status": status,
            "averagePrice": average if average > 0 else 0.0,
            "filledQuantity": filled,
            # Broker's own reason (e.g. funds / IP / RMS) — Dec 08: 412 rejects, no reason kept.
            "statusMessage": _status_message(order),
        }
    return {"status": "", "averagePrice": 0.0, "filledQuantity": 0.0, "statusMessage": ""}


async def exit_orders_blended_fill(
    client: UpstoxClient, order_ids: list[str],
) -> tuple[float, float]:
    """(total filled quantity, quantity-weighted average) across several SELL order ids.

    A stuck exit that was cancelled after a partial fill, then re-sent for the rest,
    sells one position in two orders. Booking the last order's average on the whole
    lot count misstates the realised P&L (65 @ 96 + 65 @ 102 is -₹130, not +₹260).
    """
    wanted = {str(o) for o in order_ids if o}
    total_qty = 0.0
    total_value = 0.0
    for order in await _exit_broker_call(client, "get_order_book"):
        if not isinstance(order, dict) or str(order.get("order_id") or "") not in wanted:
            continue
        qty = _num(order, "filled_quantity")
        avg = _num(order, "average_price")
        if qty > 0 and avg > 0:
            total_qty += qty
            total_value += qty * avg
    return total_qty, (total_value / total_qty if total_qty > 0 else 0.0)


def _status_message(order: dict[str, Any]) -> str:
    for key in ("status_message", "status_message_raw", "statusMessage"):
        raw = order.get(key)
        if raw:
            return str(raw).strip()[:300]
    return ""


def live_order_fill_complete(fill: dict[str, Any]) -> bool:
    status = str(fill.get("status") or "").lower()
    average = float(fill.get("averagePrice") or 0)
    return average > 0 and status in _COMPLETE_ORDER_STATUSES


def live_order_fill_rejected(fill: dict[str, Any]) -> bool:
    return str(fill.get("status") or "").lower() in _REJECTED_ORDER_STATUSES


def _fill_has_quantity(fill: dict[str, Any]) -> bool:
    return float(fill.get("filledQuantity") or 0) > 0 and float(fill.get("averagePrice") or 0) > 0


def _settled(outcome: str, fill: dict[str, Any], **extra: Any) -> dict[str, Any]:
    return {
        "outcome": outcome,
        "status": str(fill.get("status") or ""),
        "averagePrice": float(fill.get("averagePrice") or 0),
        "filledQuantity": float(fill.get("filledQuantity") or 0),
        "statusMessage": str(fill.get("statusMessage") or ""),
        **extra,
    }


def entry_settle_decision(outcome: str) -> tuple[bool, str]:
    """Open the strategy trade or not, from a settle_entry_fill outcome.

    Nov 23 behaviour (before #1006): a placed order is always tracked; the open-trade
    loop fills in the broker price once the order completes. The only cases with no
    trade are the ones where the broker holds nothing: rejected, or cancelled unfilled.
    """
    if outcome == "filled":
        return True, "filled"
    if outcome == "rejected":
        return False, "live_entry_broker_rejected"
    if outcome == "unfilled":
        return False, "live_entry_broker_unfilled_cancelled"
    # unknown: still open at the broker after the cancel — it may fill, so track it.
    return True, "fill_pending"


def pending_entry_resolution(fill: dict[str, Any]) -> str:
    """What the broker holds for an entry order tracked before its fill was confirmed.

    filled       — complete, or cancelled/rejected after a partial fill: sell only filledQuantity
    never_filled — cancelled/rejected with nothing bought: nothing to sell, drop the trade
    wait         — still open, or status unreadable: exits stay blocked (a sell now could
                   sell an option we do not hold, or more than was bought)
    """
    if live_order_fill_complete(fill):
        return "filled"
    if live_order_fill_rejected(fill):
        return "filled" if _fill_has_quantity(fill) else "never_filled"
    return "wait"


async def settle_entry_fill(
    client: UpstoxClient,
    order_id: str,
    *,
    wait_seconds: float = 4.0,
    poll_seconds: float = 0.5,
    cancel_unfilled: bool = True,
    sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> dict[str, Any]:
    """Resolve a live BUY to filled / rejected / unfilled — never leave it dangling.

    outcome:
      filled   — complete, or cancelled/rejected after a partial fill (filledQuantity > 0)
      rejected — broker rejected/cancelled with nothing filled
      unfilled — still open after the wait, cancel confirmed with nothing filled
      unknown  — still open after the wait and the cancel could not be confirmed
    """
    fill: dict[str, Any] = {"status": "", "averagePrice": 0.0, "filledQuantity": 0.0, "statusMessage": ""}
    deadline = clock() + max(0.0, float(wait_seconds))
    poll = max(0.05, float(poll_seconds))
    while True:
        try:
            fill = await live_order_fill(client, order_id)
        except UpstoxError as e:
            logger.warning("Entry fill check failed for order %s: %s", order_id, e)
        if live_order_fill_complete(fill):
            return _settled("filled", fill)
        if live_order_fill_rejected(fill):
            return _settled("filled" if _fill_has_quantity(fill) else "rejected", fill)
        if clock() >= deadline:
            break
        await sleep(poll)

    if not cancel_unfilled:
        return _settled("unknown", fill, cancelRequested=False)

    cancel_error: Optional[str] = None
    try:
        await client.cancel_order(order_id)
    except UpstoxError as e:
        cancel_error = str(e)
        logger.warning("Cancel of unfilled entry order %s failed: %s", order_id, e)

    for _ in range(6):
        await sleep(poll)
        try:
            fill = await live_order_fill(client, order_id)
        except UpstoxError as e:
            logger.warning("Post-cancel fill check failed for order %s: %s", order_id, e)
            continue
        if live_order_fill_complete(fill):
            return _settled("filled", fill, cancelRequested=True, cancelError=cancel_error)
        if live_order_fill_rejected(fill):
            outcome = "filled" if _fill_has_quantity(fill) else "unfilled"
            return _settled(outcome, fill, cancelRequested=True, cancelError=cancel_error)

    logger.error(
        "LIVE ENTRY order %s still open after cancel — check the broker for an untracked fill",
        order_id,
    )
    return _settled("unknown", fill, cancelRequested=True, cancelError=cancel_error)


def _num(row: dict[str, Any], key: str) -> float:
    try:
        return float(row.get(key) or 0)
    except (TypeError, ValueError):
        return 0.0


def broker_position_average_price(row: dict[str, Any]) -> float:
    """Buy average for a broker position row.

    Upstox intraday rows can carry average_price=0 / buy_quantity=0 and put the
    buy in day_buy_* (Dec 08 SENSEX 84700 CE: average_price 0, P&L still priced).
    """
    for key in ("average_price", "averagePrice", "buy_price", "day_buy_price"):
        v = _num(row, key)
        if v > 0:
            return v
    for value_key, qty_key in (("day_buy_value", "day_buy_quantity"), ("buy_value", "buy_quantity")):
        value, qty = _num(row, value_key), _num(row, qty_key)
        if value > 0 and qty > 0:
            return value / qty
    return 0.0


async def broker_buy_average_from_orders(client: UpstoxClient, instrument_key: str) -> float:
    """Quantity-weighted average of today's filled BUY orders for one instrument."""
    want = str(instrument_key or "").replace(":", "|")
    if not want:
        return 0.0
    total_qty = 0.0
    total_value = 0.0
    for order in await client.get_order_book():
        if not isinstance(order, dict):
            continue
        if str(order.get("transaction_type") or "").upper() != "BUY":
            continue
        key = str(order.get("instrument_token") or order.get("instrument_key") or "").replace(":", "|")
        if key != want:
            continue
        qty = _num(order, "filled_quantity")
        avg = _num(order, "average_price")
        if qty > 0 and avg > 0:
            total_qty += qty
            total_value += qty * avg
    return total_value / total_qty if total_qty > 0 else 0.0


async def _exit_broker_call(client: Any, method: str) -> list[dict[str, Any]]:
    """Order book / positions for an exit: skips the 429 cooldown and never raises non-Upstox errors.

    During the 45 s rate-limit cooldown a normal REST read fails, which used to hold every
    exit (stop-loss included) for up to 45 s even though the SELL itself may go through.
    """
    import inspect

    import httpx

    fn = getattr(client, method)
    try:
        params = inspect.signature(fn).parameters
        kwargs: dict[str, Any] = {}
        if "bypass_cooldown" in params:
            kwargs["bypass_cooldown"] = True
        if "strict" in params:
            kwargs["strict"] = True
        rows = await fn(**kwargs)
    except UpstoxError:
        raise
    except httpx.HTTPError as exc:
        raise UpstoxError(f"Upstox {method} failed during exit: {exc}") from exc
    if rows is None:
        return []
    if not isinstance(rows, list):
        # A dict/str here is an error body, not an empty book: never treat it as flat.
        raise UpstoxError(f"Upstox {method} response unreadable during exit")
    return rows


def trade_bought_live(trade: PaperTrade) -> bool:
    """True only when this trade's BUY went to the broker (real order id, not simulated)."""
    ctx = trade.entryContext or {}
    if ctx.get("brokerSimulated"):
        return False
    if not ctx.get("brokerOrderId"):
        return False
    mode = str(ctx.get("executionMode") or getattr(trade, "executionMode", "") or "").upper()
    return mode in ("", "LIVE")


# Strategy orders are intraday ("I"). Units held under another product (delivery /
# MTF) cannot be closed by an intraday SELL and must not count as sellable.
STRATEGY_ORDER_PRODUCT = "I"


def _norm_instrument_key(value: Any) -> str:
    return str(value or "").strip().replace(":", "|").upper()


def _strategy_position_rows(rows: Any, instrument_key: str) -> list[dict[str, Any]]:
    """Positions rows for one instrument under the strategy product, read strictly.

    An unreadable response must never look like a flat book: a flat answer closes the
    local trade while the real option can still be open at the broker.
    """
    if rows is None:
        return []
    if not isinstance(rows, list):
        raise UpstoxError(f"Upstox positions response unreadable ({type(rows).__name__})")
    want = _norm_instrument_key(instrument_key)
    out: list[dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, dict):
            raise UpstoxError("Upstox positions row unreadable")
        key = _norm_instrument_key(
            row.get("instrument_token") or row.get("instrument_key") or row.get("instrumentKey")
        )
        if not key or key != want:
            continue
        product = str(row.get("product") or "").strip().upper()
        if product and product != STRATEGY_ORDER_PRODUCT:
            continue
        raw_qty = row.get("quantity")
        try:
            float(raw_qty)
        except (TypeError, ValueError):
            raise UpstoxError(
                f"Upstox position quantity unreadable for {instrument_key}: {raw_qty!r}"
            ) from None
        out.append(row)
    return out


async def broker_long_quantity(client: Any, instrument_key: str) -> int:
    """Net long intraday quantity Upstox holds for one instrument (0 if flat or short).

    Raises UpstoxError when the response cannot be read (never reports 0 on garbage).
    """
    qty, _avg = await broker_long_position(client, instrument_key)
    return qty


async def broker_long_position(client: Any, instrument_key: str) -> tuple[int, float]:
    """(net long intraday quantity, broker average buy price) for one instrument.

    Raises UpstoxError when the response cannot be read (never reports 0 on garbage).
    """
    rows = _strategy_position_rows(
        await _exit_broker_call(client, "get_positions"), instrument_key,
    )
    qty = 0
    avg = 0.0
    for row in rows:
        qty += int(float(row.get("quantity")))
        for k in ("buy_price", "average_price", "day_buy_price"):
            try:
                v = float(row.get(k) or 0)
            except (TypeError, ValueError):
                v = 0.0
            if v > 0:
                avg = v
                break
    return max(0, qty), round(avg, 2)


async def find_existing_exit_order(
    client: UpstoxClient,
    trade: PaperTrade,
) -> Optional[str]:
    """Return an accepted matching SELL order, if one already exists."""
    tag = exit_order_tag(trade.id)
    instrument_key = str((trade.entryContext or {}).get("instrumentKey") or "")
    for order in await _exit_broker_call(client, "get_order_book"):
        if not isinstance(order, dict):
            continue
        status = str(order.get("status") or "").lower()
        if status in {"rejected", "cancelled", "canceled"}:
            continue
        if str(order.get("tag") or "") != tag:
            continue
        if str(order.get("transaction_type") or "").upper() != "SELL":
            continue
        order_instrument = str(
            order.get("instrument_token") or order.get("instrument_key") or ""
        )
        if instrument_key and order_instrument and order_instrument != instrument_key:
            continue
        order_id = order.get("order_id")
        if order_id:
            return str(order_id)
    return None


def _instrument_from_heatmap(snap: SymbolSnapshot, strike: float, side: Side) -> Optional[str]:
    for row in snap.heatmap:
        if abs(row.strike - strike) < 1:
            key = row.callInstrumentKey if side == Side.CALL else row.putInstrumentKey
            if key:
                return key
    return None


def _lot_from_contract(contract: dict[str, Any], symbol: str) -> int:
    raw = contract.get("lot_size") or contract.get("minimum_lot")
    lot = int(raw) if raw is not None else lot_multiplier(symbol)
    if lot > 0:
        set_lot_size(symbol, lot)
    return lot


async def resolve_instrument_key(
    client: UpstoxClient,
    snap: SymbolSnapshot,
    strike: float,
    side: Side,
) -> tuple[str, str, int]:
    """Resolve Upstox instrument key, expiry, and lot_size for an option leg."""
    expiry = snap.optionExpiry
    if not expiry:
        raise UpstoxError(f"No option expiry on snapshot for {snap.symbol}")

    from_heatmap = _instrument_from_heatmap(snap, strike, side)
    if from_heatmap:
        return from_heatmap, expiry, lot_multiplier(snap.symbol)

    return await _resolve_from_contracts(client, snap.symbol, strike, side, expiry)


async def _resolve_from_contracts(
    client: UpstoxClient,
    symbol: str,
    strike: float,
    side: Side,
    expiry: str,
) -> tuple[str, str, int]:
    index_key = await client.underlying_instrument_key(symbol)

    contracts = await client._get(
        "/option/contract",
        params={"instrument_key": index_key, "expiry_date": expiry},
    )
    if not isinstance(contracts, list):
        raise UpstoxError(f"No option contracts for {symbol} expiry {expiry}")

    inst_type = "CE" if side == Side.CALL else "PE"
    for contract in contracts:
        if not isinstance(contract, dict):
            continue
        c_strike = contract.get("strike_price", 0)
        if abs(float(c_strike) - strike) >= 1:
            continue
        if contract.get("instrument_type") != inst_type:
            continue
        instrument_key = contract.get("instrument_key")
        if instrument_key:
            lot = _lot_from_contract(contract, symbol)
            return instrument_key, expiry, lot

    raise UpstoxError(f"No {inst_type} contract for {symbol} {strike} exp {expiry}")


def _extract_order_id(result: dict[str, Any]) -> Optional[str]:
    if not isinstance(result, dict):
        return None
    if result.get("order_id"):
        return str(result["order_id"])
    data = result.get("data")
    if isinstance(data, dict) and data.get("order_id"):
        return str(data["order_id"])
    return None


async def place_entry_order(
    client: UpstoxClient,
    snap: SymbolSnapshot,
    strike: float,
    side: Side,
    lots: int,
    tag: str = "nq_auto_entry",
) -> dict[str, Any]:
    """Place intraday BUY for an option leg."""
    from app.engines.entry_side_pause import entry_side_paused

    # Last stop before the broker (auto and manual paths): a paused side never sends a BUY.
    paused, reason = entry_side_paused(side)
    if paused:
        raise UpstoxError(f"{reason}: new {getattr(side, 'value', side)} entries are paused (ENTRY_SIDES_CSV)")
    from app.engines.otm_call_block import otm_call_blocked

    otm, otm_reason = otm_call_blocked(getattr(snap, "symbol", ""), side, strike, snap)
    if otm:
        raise UpstoxError(f"{otm_reason}: out-of-the-money call entries are blocked")
    instrument_key, expiry, lot_size = await resolve_instrument_key(client, snap, strike, side)
    quantity = lots * lot_size
    if quantity <= 0:
        raise UpstoxError("Invalid order quantity")

    result = await client.place_order({
        "quantity": quantity,
        "product": "I",
        "validity": "DAY",
        "price": 0,
        "tag": tag,
        "instrument_token": instrument_key,
        "order_type": "MARKET",
        "transaction_type": "BUY",
        "disclosed_quantity": 0,
        "trigger_price": 0,
        "is_amo": False,
    })
    order_id = _extract_order_id(result)
    logger.info(
        "LIVE ENTRY %s %s %s ×%d lots (size %d) qty=%d order=%s",
        snap.symbol, side.value, strike, lots, lot_size, quantity, order_id,
    )
    return {
        "order_id": order_id,
        "instrument_key": instrument_key,
        "expiry": expiry,
        "quantity": quantity,
        "lot_size": lot_size,
        "raw": result,
    }


async def place_exit_order(
    client: UpstoxClient,
    trade: PaperTrade,
    tag: Optional[str] = None,
) -> dict[str, Any]:
    """Place intraday SELL to close an open option position."""
    ctx = trade.entryContext or {}
    instrument_key = ctx.get("instrumentKey")
    if not instrument_key:
        raise UpstoxError(f"Trade {trade.id} missing instrument key for exit")

    lot_size = int(ctx.get("lotSize") or lot_multiplier(trade.symbol))
    quantity = ctx.get("brokerQuantity") or (trade.lots * lot_size)
    if quantity <= 0:
        raise UpstoxError("Invalid exit quantity")

    stable_tag = tag or exit_order_tag(trade.id)
    result = await client.place_order({
        "quantity": quantity,
        "product": "I",
        "validity": "DAY",
        "price": 0,
        "tag": stable_tag,
        "instrument_token": instrument_key,
        "order_type": "MARKET",
        "transaction_type": "SELL",
        "disclosed_quantity": 0,
        "trigger_price": 0,
        "is_amo": False,
    })
    order_id = _extract_order_id(result)
    logger.info(
        "LIVE EXIT %s %s %s ×%d lots (size %d) qty=%d order=%s reason=%s",
        trade.symbol, trade.side.value, trade.strike, trade.lots, lot_size, quantity, order_id,
        trade.exitReason,
    )
    return {"order_id": order_id, "quantity": quantity, "raw": result}
