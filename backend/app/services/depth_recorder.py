"""Order-book depth recorder — RESEARCH ONLY, never orders.

The recorded premium tape has prices only. On 24 sessions (Nov 02–Dec 07) no price-based
rule separated the ~1-in-5 option lifts that keep running from the 4 that reverse
(lift → +40% only 19–22% of the time, in every bucket tested). Buy/sell pressure is the
missing signal, so this module samples Upstox full quotes (top-5 depth, total buy/sell
quantity, traded volume, OI) for the ATM ± N strikes of each symbol, both sides, every
``depth_recorder_interval_seconds`` during live market, into
``telemetry/{date}.depth_tape.jsonl`` (bundled into the daily radar ZIP).

One REST call per interval (≤ 500 keys per call). It never touches trader state, and every
failure is swallowed — research data must not disturb the live loop. Same for CALL and PUT.
"""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime
from typing import Any, Iterable, Mapping, Optional
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)
IST = ZoneInfo("Asia/Kolkata")

# symbol -> {contract key -> instrument key}; refreshed from every premium-tape sample.
_watch: dict[str, dict[str, str]] = {}


def note_contracts(contracts: Iterable[Mapping[str, Any]], *, strikes_each_side: int = 2) -> None:
    """Keep the ATM ± N strike instrument keys (CALL and PUT) from the latest tape sample."""
    by_symbol: dict[str, list[Mapping[str, Any]]] = {}
    for c in contracts or ():
        sym = str(c.get("symbol") or "").upper()
        if sym and c.get("instrumentKey"):
            by_symbol.setdefault(sym, []).append(c)
    for sym, rows in by_symbol.items():
        strikes = sorted({float(r.get("strike") or 0) for r in rows if r.get("strike")})
        if len(strikes) < 2:
            continue
        step = min(b - a for a, b in zip(strikes, strikes[1:]) if b > a) if len(strikes) > 1 else 0
        atm = float(rows[0].get("atmStrike") or 0)
        if step <= 0 or atm <= 0:
            continue
        lo, hi = atm - strikes_each_side * step, atm + strikes_each_side * step
        picked = {
            str(r["key"]): str(r["instrumentKey"])
            for r in rows
            if lo - 1e-6 <= float(r.get("strike") or 0) <= hi + 1e-6
            and str(r.get("side") or "").upper() in ("CALL", "PUT")
        }
        if picked:
            _watch[sym] = picked


def watched_keys() -> dict[str, str]:
    """Instrument key -> contract key for every watched contract."""
    out: dict[str, str] = {}
    for rows in _watch.values():
        for key, ikey in rows.items():
            out[ikey] = key
    return out


def _num(v: Any) -> float:
    try:
        return float(v or 0)
    except (TypeError, ValueError):
        return 0.0


def compact_quote(contract_key: str, quote: Mapping[str, Any]) -> dict[str, Any]:
    """Small, stable row from one Upstox full-quote payload."""
    depth = quote.get("depth") or {}
    buy = [lvl for lvl in (depth.get("buy") or []) if _num(lvl.get("price")) > 0]
    sell = [lvl for lvl in (depth.get("sell") or []) if _num(lvl.get("price")) > 0]
    bid = _num(buy[0].get("price")) if buy else 0.0
    ask = _num(sell[0].get("price")) if sell else 0.0
    bid5 = sum(_num(lvl.get("quantity")) for lvl in buy[:5])
    ask5 = sum(_num(lvl.get("quantity")) for lvl in sell[:5])
    tbq = _num(quote.get("total_buy_quantity"))
    tsq = _num(quote.get("total_sell_quantity"))
    sym, side, strike = (contract_key.split(":") + ["", "", ""])[:3]
    return {
        "key": contract_key,
        "symbol": sym,
        "side": side,
        "strike": _num(strike),
        "ltp": _num(quote.get("last_price")),
        "bid": bid,
        "ask": ask,
        "spreadPct": round((ask - bid) / ((ask + bid) / 2) * 100, 3) if bid > 0 and ask > 0 else None,
        "bidQty1": _num(buy[0].get("quantity")) if buy else 0.0,
        "askQty1": _num(sell[0].get("quantity")) if sell else 0.0,
        "bidQty5": bid5,
        "askQty5": ask5,
        "depthImbalance5": round((bid5 - ask5) / (bid5 + ask5), 4) if bid5 + ask5 > 0 else None,
        "totalBuyQty": tbq,
        "totalSellQty": tsq,
        "bookImbalance": round((tbq - tsq) / (tbq + tsq), 4) if tbq + tsq > 0 else None,
        "volume": _num(quote.get("volume")),
        "oi": _num(quote.get("oi")),
        "avgPrice": _num(quote.get("average_price")),
    }


def build_depth_row(now: datetime, quotes: Mapping[str, Any], keys: Mapping[str, str]) -> Optional[dict]:
    rows = []
    for ikey, ckey in keys.items():
        q = quotes.get(ikey) or quotes.get(ikey.replace("|", ":"))
        if isinstance(q, Mapping):
            rows.append(compact_quote(ckey, q))
    if not rows:
        return None
    return {"ts": now.isoformat(), "contracts": rows}


async def sample_once(client: Any, settings: Any, *, now: Optional[datetime] = None) -> int:
    """One depth sample → telemetry. Returns rows written (0 on any failure)."""
    from app.services.radar_learning import _append_jsonl, depth_tape_path

    keys = watched_keys()
    if not keys:
        return 0
    current = now or datetime.now(IST)
    quotes = await client.get_full_quotes(list(keys))
    row = build_depth_row(current, quotes or {}, keys)
    if not row:
        return 0
    _append_jsonl(depth_tape_path(current.strftime("%Y-%m-%d")), row)
    try:
        from app.engines.base_depth_shadow import observe_depth_row

        observe_depth_row(current, row)
    except Exception as exc:  # research only
        logger.debug("base-depth shadow depth hook skipped: %s", exc)
    return len(row["contracts"])


async def depth_recorder_loop() -> None:
    """Background task: sample depth during live market. Never raises."""
    from app.config import get_settings
    from app.services.upstox import UpstoxClient, get_market_phase

    client: Optional[Any] = None
    while True:
        settings = get_settings()
        interval = max(5.0, float(getattr(settings, "depth_recorder_interval_seconds", 20) or 20))
        try:
            if bool(getattr(settings, "depth_recorder_enabled", False)) and get_market_phase() == "LIVE_MARKET":
                client = client or UpstoxClient()
                await sample_once(client, settings)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # research data must never disturb the live loop
            logger.debug("depth recorder sample skipped: %s", exc)
        await asyncio.sleep(interval)


def read_depth_rows(lines: Iterable[str]) -> list[dict]:
    out = []
    for line in lines:
        try:
            out.append(json.loads(line))
        except (TypeError, ValueError):
            continue
    return out
