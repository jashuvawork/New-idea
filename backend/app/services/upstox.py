"""Upstox API client — real data only, no dummy prices."""

import asyncio
import logging
import time
from datetime import datetime, timedelta
from typing import Any, Optional
from urllib.parse import quote
from zoneinfo import ZoneInfo

import httpx

from app.config import get_settings
from app.services.instrument_registry import (
    UnderlyingKind,
    get_spec,
    index_keys_map,
    is_commodity,
    option_segments_map,
)
from app.services.redis_store import get_upstox_token

logger = logging.getLogger(__name__)

IST = ZoneInfo("Asia/Kolkata")

# Upstox instrument keys — equity indices + MCX commodity underlyings
INDEX_KEYS: dict[str, str] = index_keys_map()

# India VIX — market-wide volatility gauge for the day-type regime.
INDIA_VIX_KEY = "NSE_INDEX|India VIX"
_vix_fields_logged = False  # one-time raw-quote field log for diagnosing the ref source


def parse_india_vix_quote(quote: dict[str, Any]) -> Optional[dict[str, float]]:
    """Extract {value, ref} from a resolved India VIX quote.

    Upstox nests the prior session close in ohlc.close (top-level prev_close/close are
    usually absent on index quotes); net_change is the last fallback for the reference.
    Returns None when there is no last_price.
    """
    if not isinstance(quote, dict) or not quote:
        return None
    value = quote.get("last_price")
    if value is None:
        return None
    ohlc = quote.get("ohlc") or quote.get("OHLC") or {}
    ohlc_close = ohlc.get("close") if isinstance(ohlc, dict) else None
    # Prior session close, most-reliable first. On a live index quote Upstox's ohlc.close is
    # often today's running close (== ltp), which gives a useless FLAT trend — so derive the
    # true prior close from net_change (last_price - net_change) BEFORE trusting ohlc.close.
    ref = quote.get("prev_close") or quote.get("prevClose")
    if not ref:
        nc = quote.get("net_change")
        if nc is None:
            nc = quote.get("change")
        try:
            if nc is not None:
                ref = float(value) - float(nc)
        except (TypeError, ValueError):
            ref = None
    # ohlc.close only when it clearly differs from the live price (i.e. a real prior close).
    if not ref and ohlc_close is not None:
        try:
            if abs(float(ohlc_close) - float(value)) > 1e-6:
                ref = ohlc_close
        except (TypeError, ValueError):
            ref = None
    if not ref:
        ref = quote.get("close")
    try:
        return {"value": float(value), "ref": float(ref) if ref else 0.0}
    except (TypeError, ValueError):
        return None

OPTION_SEGMENTS: dict[str, str] = option_segments_map()

# Global throttle + response cache (shared across UpstoxClient instances)
_throttle_lock = asyncio.Lock()
_last_request_mono: float = 0.0
_rate_limit_until_mono: float = 0.0
_rate_limit_recovery_until_mono: float = 0.0
_response_cache: dict[str, tuple[float, Any]] = {}
_resolved_expiry: dict[str, str] = {}


def _cache_get(key: str, ttl: float) -> Any | None:
    entry = _response_cache.get(key)
    if not entry:
        return None
    cached_at, value = entry
    if time.monotonic() - cached_at > ttl:
        return None
    return value


def _cache_set(key: str, value: Any) -> None:
    _response_cache[key] = (time.monotonic(), value)


# --- #813 regression (lost in #870): Upstox candles are newest-first and the V2
# historical endpoint excludes today. Behind ``upstox_candles_chronological_enabled``.
_INTRADAY_UNIT_FOR_INTERVAL: dict[str, tuple[str, int]] = {
    "1minute": ("minutes", 1),
    "30minute": ("minutes", 30),
    "day": ("days", 1),
}


def _candle_ts(row: Any) -> Optional[datetime]:
    raw: Any = None
    if isinstance(row, (list, tuple)) and row:
        raw = row[0]
    elif isinstance(row, dict):
        raw = row.get("timestamp") or row.get("time") or row.get("ts")
    if isinstance(raw, datetime):
        return raw if raw.tzinfo else raw.replace(tzinfo=IST)
    if not isinstance(raw, str) or not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=IST)


def chronological_candles(*series: list[Any]) -> list[Any]:
    """Merge candle series oldest → newest, deduplicated by timestamp (later wins).

    Every chart consumer (``closes[-1]`` = live bar, ``_pct_change`` lookbacks) assumes
    oldest-first. Rows without a parseable timestamp keep their given order.
    """
    rows = [row for s in series for row in (s or [])]
    if not rows:
        return []
    stamped: dict[datetime, Any] = {}
    for row in rows:
        ts = _candle_ts(row)
        if ts is None:
            return rows
        stamped[ts] = row
    return [stamped[ts] for ts in sorted(stamped)]


def _chronological_enabled(settings: Any) -> bool:
    return bool(getattr(settings, "upstox_candles_chronological_enabled", False))


def rate_limit_recovery_active() -> bool:
    """True briefly after cooldown clears — use gentler REST pacing."""
    return time.monotonic() < _rate_limit_recovery_until_mono


async def _throttle(*, bypass_cooldown: bool = False) -> None:
    """Serialize requests and enforce minimum spacing to avoid UDAPI10005 429s."""
    global _last_request_mono, _rate_limit_until_mono
    settings = get_settings()
    now = time.monotonic()
    if not bypass_cooldown and now < _rate_limit_until_mono:
        wait = _rate_limit_until_mono - now
        raise UpstoxError(f"Upstox cooling down — retry in {wait:.0f}s")

    min_ms = settings.upstox_min_request_interval_ms
    if rate_limit_recovery_active():
        min_ms = max(min_ms, min_ms * 2)
    min_interval = max(0.05, min_ms / 1000.0)
    async with _throttle_lock:
        now = time.monotonic()
        if not bypass_cooldown and now < _rate_limit_until_mono:
            wait = _rate_limit_until_mono - now
            raise UpstoxError(f"Upstox cooling down — retry in {wait:.0f}s")
        wait = min_interval - (now - _last_request_mono)
        if wait > 0:
            await asyncio.sleep(wait)
        _last_request_mono = time.monotonic()


def _trip_rate_limit_cooldown() -> None:
    global _rate_limit_until_mono
    settings = get_settings()
    until = time.monotonic() + settings.upstox_rate_limit_cooldown_seconds
    if until > _rate_limit_until_mono:
        _rate_limit_until_mono = until
        logger.warning(
            "Upstox rate limit cooldown for %ds",
            settings.upstox_rate_limit_cooldown_seconds,
        )


def rate_limit_cooldown_remaining() -> float:
    """Seconds until Upstox REST calls are allowed again."""
    return max(0.0, _rate_limit_until_mono - time.monotonic())


def rate_limit_active() -> bool:
    return rate_limit_cooldown_remaining() > 0


def clear_rate_limit_cooldown() -> None:
    """Clear in-memory 429 backoff (e.g. after env/deploy fix)."""
    global _rate_limit_until_mono, _rate_limit_recovery_until_mono
    _rate_limit_until_mono = 0.0
    _rate_limit_recovery_until_mono = time.monotonic() + 90.0


def resolve_quote_payload(data: dict[str, Any], instrument_key: str) -> dict[str, Any]:
    """Resolve quote dict — Upstox keys may be NSE_EQ:SYMBOL while requests use NSE_EQ|ISIN."""
    if not isinstance(data, dict) or not instrument_key:
        return {}
    pipe_key = instrument_key.replace(":", "|")
    colon_key = instrument_key.replace("|", ":")
    for candidate in (instrument_key, pipe_key, colon_key):
        hit = data.get(candidate)
        if isinstance(hit, dict) and hit:
            return hit

    isin_tail = pipe_key.split("|")[-1]
    for v in data.values():
        if not isinstance(v, dict):
            continue
        token = str(v.get("instrument_token") or "").replace(":", "|")
        if token and (token == pipe_key or token.endswith(f"|{isin_tail}")):
            return v
    for k, v in data.items():
        if isinstance(v, dict) and isin_tail and isin_tail in k.replace(":", "|"):
            return v
    return {}


def normalize_quotes_map(data: dict[str, Any]) -> dict[str, Any]:
    """Index quotes under pipe/colon keys and instrument_token aliases."""
    if not isinstance(data, dict):
        return {}
    out: dict[str, Any] = {}
    for k, v in data.items():
        out[k] = v
        out[k.replace(":", "|")] = v
        out[k.replace("|", ":")] = v
        if isinstance(v, dict):
            token = v.get("instrument_token")
            if token:
                tok = str(token)
                out[tok] = v
                out[tok.replace(":", "|")] = v
                out[tok.replace("|", ":")] = v
            sym = v.get("symbol")
            if sym and ("|" in k or ":" in k):
                seg = k.split("|")[0].split(":")[0]
                if seg:
                    out[f"{seg}|{sym}"] = v
                    out[f"{seg}:{sym}"] = v
    return out


def normalize_option_leg(leg: dict[str, Any]) -> dict[str, Any]:
    """Flatten Upstox v2 nested call/put leg (market_data + option_greeks)."""
    if not isinstance(leg, dict):
        return {}
    if "market_data" not in leg and ("ltp" in leg or "last_price" in leg):
        # Already flat — still surface prior close/open/day extremes when present.
        out = dict(leg)
        ohlc = leg.get("ohlc") or leg.get("OHLC") or {}
        close = (
            leg.get("prev_close")
            or leg.get("prevClose")
            or leg.get("close")
            or ohlc.get("close")
        )
        open_px = leg.get("open") or leg.get("day_open") or ohlc.get("open")
        day_high = (
            leg.get("day_high")
            or leg.get("high")
            or ohlc.get("high")
        )
        day_low = (
            leg.get("day_low")
            or leg.get("low")
            or ohlc.get("low")
        )
        if close is not None:
            out["prev_close"] = close
            out["close"] = close
        if open_px is not None:
            out["open"] = open_px
        if day_high is not None:
            out["day_high"] = day_high
            out["high"] = day_high
        if day_low is not None:
            out["day_low"] = day_low
            out["low"] = day_low
        if isinstance(ohlc, dict) and ohlc:
            out["ohlc"] = {
                "open": open_px,
                "high": day_high,
                "low": day_low,
                "close": close,
            }
        return out

    md = leg.get("market_data") or {}
    greeks_src = leg.get("option_greeks") or leg.get("greeks") or {}
    ohlc = md.get("ohlc") or leg.get("ohlc") or leg.get("OHLC") or {}
    ltp = md.get("ltp") or leg.get("ltp") or leg.get("last_price")
    # Upstox market_data.close is typically previous session close for the leg.
    close = (
        md.get("close")
        or md.get("prev_close")
        or leg.get("prev_close")
        or leg.get("close")
        or ohlc.get("close")
    )
    open_px = md.get("open") or leg.get("open") or ohlc.get("open")
    # Day high/low from chain OHLC — critical for V-bottoms missed between LTP polls
    # (Aug12 SENSEX 77800 PE: trough ~120 / peak ~238 never seen on sparse LTP).
    day_high = md.get("high") or leg.get("day_high") or leg.get("high") or ohlc.get("high")
    day_low = md.get("low") or leg.get("day_low") or leg.get("low") or ohlc.get("low")
    return {
        "instrument_key": leg.get("instrument_key"),
        "ltp": ltp,
        "last_price": ltp,
        "volume": md.get("volume") if md.get("volume") is not None else leg.get("volume", 0),
        "oi": md.get("oi") if md.get("oi") is not None else leg.get("oi", 0),
        "bid_price": md.get("bid_price") or leg.get("bid_price"),
        "ask_price": md.get("ask_price") or leg.get("ask_price"),
        "close": close,
        "prev_close": close,
        "open": open_px,
        "day_high": day_high,
        "day_low": day_low,
        "high": day_high,
        "low": day_low,
        "ohlc": {
            "open": open_px,
            "high": day_high,
            "low": day_low,
            "close": close,
        },
        "implied_volatility": greeks_src.get("iv") or leg.get("implied_volatility"),
        "greeks": {
            "delta": greeks_src.get("delta"),
            "gamma": greeks_src.get("gamma"),
            "theta": greeks_src.get("theta"),
            "vega": greeks_src.get("vega"),
            "iv": greeks_src.get("iv"),
        },
    }


# Units per lot from the broker's contract list: symbol -> {expiry: lot}, nearest expiries first.
_contract_lots: dict[str, dict[str, int]] = {}


def _remember_contract_lots(symbol: str, lots: dict[str, int]) -> None:
    found = {e: lots[e] for e in sorted(lots)[:4] if lots[e] > 0}
    if found:
        _contract_lots[str(symbol or "").upper()] = found


def contract_lot_sizes() -> dict[str, dict[str, int]]:
    """Lot size per expiry as the broker lists it (information only; sizing uses LOT_SIZE_*)."""
    return {sym: dict(v) for sym, v in list(_contract_lots.items())}


def parse_contract_expiry_date(raw: Any) -> Optional[str]:
    """Normalize Upstox contract expiry to YYYY-MM-DD (IST calendar date)."""
    if raw is None:
        return None
    if isinstance(raw, (int, float)):
        try:
            ms = int(raw)
            if ms < 10_000_000_000:
                ms *= 1000
            return datetime.fromtimestamp(ms / 1000.0, tz=IST).date().isoformat()
        except (TypeError, ValueError, OSError):
            return None
    text = str(raw).strip()
    if not text:
        return None
    if len(text) >= 10 and text[4] == "-" and text[7] == "-":
        return text[:10]
    for fmt in ("%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%dT%H:%M:%S.%f%z", "%Y-%m-%d"):
        try:
            parsed = datetime.strptime(text.replace("Z", "+0000")[:26], fmt)
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=IST)
            return parsed.astimezone(IST).date().isoformat()
        except ValueError:
            continue
    if text.isdigit():
        return parse_contract_expiry_date(int(text))
    return None


def normalize_option_chain(chain: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Normalize each strike row for engines that expect flat call/put fields."""
    out: list[dict[str, Any]] = []
    for row in chain:
        if not isinstance(row, dict):
            continue
        normalized = dict(row)
        if row.get("call_options"):
            normalized["call_options"] = normalize_option_leg(row["call_options"])
        if row.get("put_options"):
            normalized["put_options"] = normalize_option_leg(row["put_options"])
        out.append(normalized)
    return out


class UpstoxError(Exception):
    pass


def _list_or_raise(data: Any, what: str, strict: bool) -> list[dict[str, Any]]:
    if isinstance(data, list):
        return data
    if data is None or not strict:
        return []
    raise UpstoxError(f"Upstox {what} response unreadable ({type(data).__name__})")


class UpstoxClient:
    BASE_URL = "https://api.upstox.com/v2"
    V3_BASE_URL = "https://api.upstox.com/v3"

    def __init__(self):
        self.settings = get_settings()

    async def underlying_instrument_key(self, symbol: str) -> str:
        """Index key for quotes/chains — rolling MCX FUT for commodities."""
        sym = str(symbol or "").upper()
        spec = get_spec(sym)
        if spec and spec.kind == UnderlyingKind.COMMODITY and spec.futures_asset_symbol:
            from app.services.upstox_instruments import commodity_futures_instrument_key

            resolved = await commodity_futures_instrument_key(
                spec.futures_asset_symbol,
                fallback=spec.instrument_key,
            )
            if resolved:
                return resolved
        key = INDEX_KEYS.get(sym)
        if not key:
            raise UpstoxError(f"Unknown symbol: {sym}")
        return key

    async def _headers(self) -> dict[str, str]:
        token = await get_upstox_token()
        if not token:
            raise UpstoxError("No Upstox token — operator must authenticate")
        return {
            "Authorization": f"Bearer {token}",
            "Accept": "application/json",
        }

    async def _get(
        self,
        path: str,
        params: Optional[dict] = None,
        *,
        bypass_cooldown: bool = False,
    ) -> Any:
        settings = get_settings()
        last_error: Optional[str] = None

        for attempt in range(settings.upstox_request_retries):
            await _throttle(bypass_cooldown=bypass_cooldown)
            async with httpx.AsyncClient(timeout=15.0) as client:
                resp = await client.get(
                    f"{self.BASE_URL}{path}",
                    headers=await self._headers(),
                    params=params or {},
                )
            if resp.status_code == 401:
                raise UpstoxError("Upstox token expired — re-authenticate")
            if resp.status_code == 429:
                last_error = resp.text[:200]
                _trip_rate_limit_cooldown()
                logger.warning("Upstox 429 on %s — entering cooldown (no retry hammer)", path)
                raise UpstoxError(f"Upstox rate limited: {last_error}")
            if resp.status_code >= 400:
                raise UpstoxError(f"Upstox API error {resp.status_code}: {resp.text[:200]}")
            data = resp.json()
            return data.get("data", data)

        raise UpstoxError(f"Upstox rate limited after retries: {last_error}")

    async def _get_v3(self, path: str, params: Optional[dict] = None) -> Any:
        """Upstox V3 API — multi-interval intraday/historical candles."""
        settings = get_settings()
        last_error: Optional[str] = None

        for attempt in range(settings.upstox_request_retries):
            await _throttle()
            async with httpx.AsyncClient(timeout=15.0) as client:
                resp = await client.get(
                    f"{self.V3_BASE_URL}{path}",
                    headers=await self._headers(),
                    params=params or {},
                )
            if resp.status_code == 401:
                raise UpstoxError("Upstox token expired — re-authenticate")
            if resp.status_code == 429:
                last_error = resp.text[:200]
                _trip_rate_limit_cooldown()
                logger.warning("Upstox V3 429 on %s — entering cooldown", path)
                raise UpstoxError(f"Upstox V3 rate limited: {last_error}")
            if resp.status_code >= 400:
                raise UpstoxError(f"Upstox V3 error {resp.status_code}: {resp.text[:200]}")
            data = resp.json()
            return data.get("data", data)

        raise UpstoxError(f"Upstox V3 rate limited after retries: {last_error}")

    def get_login_url(self) -> str:
        key = self.settings.upstox_api_key
        redirect = self.settings.upstox_redirect_uri
        encoded_redirect = quote(redirect, safe="")
        return (
            f"https://api.upstox.com/v2/login/authorization/dialog"
            f"?response_type=code&client_id={key}&redirect_uri={encoded_redirect}"
        )

    async def exchange_code(self, code: str) -> dict[str, str]:
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.post(
                f"{self.BASE_URL}/login/authorization/token",
                data={
                    "code": code,
                    "client_id": self.settings.upstox_api_key,
                    "client_secret": self.settings.upstox_api_secret,
                    "redirect_uri": self.settings.upstox_redirect_uri,
                    "grant_type": "authorization_code",
                },
                headers={"Accept": "application/json"},
            )
            if resp.status_code >= 400:
                raise UpstoxError(f"Token exchange failed: {resp.text[:200]}")
            data = resp.json()
            return {
                "access_token": data.get("access_token", ""),
                "refresh_token": data.get("refresh_token", ""),
            }

    async def get_full_quotes(self, instrument_keys: list[str]) -> dict[str, Any]:
        """Full market quotes for up to 500 instruments (batch)."""
        if not instrument_keys:
            return {}
        results: dict[str, Any] = {}
        chunk_size = max(1, min(500, int(getattr(self.settings, "upstox_quote_batch_size", 100) or 100)))
        for i in range(0, len(instrument_keys), chunk_size):
            chunk = instrument_keys[i : i + chunk_size]
            keys_param = ",".join(chunk)
            cache_key = f"quotes:{hash(keys_param)}"
            cached = _cache_get(cache_key, self.settings.upstox_ltp_cache_seconds)
            if cached is not None:
                results.update(cached)
                continue
            data = await self._get("/market-quote/quotes", params={"instrument_key": keys_param})
            if isinstance(data, dict) and data:
                normalized = normalize_quotes_map(data)
                _cache_set(cache_key, normalized)
                results.update(normalized)
            else:
                logger.warning("Empty Upstox quote batch (%d keys)", len(chunk))
        return results

    async def get_news(
        self,
        *,
        category: str = "instrument_keys",
        instrument_keys: Optional[list[str]] = None,
        page_number: int = 1,
        page_size: int = 100,
    ) -> dict[str, list[dict[str, Any]]]:
        """Fetch Upstox v2 news for instruments, positions, or holdings."""
        if category not in {"instrument_keys", "positions", "holdings"}:
            raise ValueError(f"Unsupported Upstox news category: {category}")
        params: dict[str, Any] = {
            "category": category,
            "page_number": max(1, min(100, int(page_number))),
            "page_size": max(1, min(100, int(page_size))),
        }
        if category == "instrument_keys":
            keys = list(dict.fromkeys(instrument_keys or []))[:30]
            if not keys:
                return {}
            params["instrument_keys"] = ",".join(keys)

        data = await self._get("/news", params=params)
        if not isinstance(data, dict):
            return {}
        return {
            str(key).replace(":", "|"): articles
            for key, articles in data.items()
            if isinstance(articles, list)
        }

    async def get_index_ltp(self, symbol: str) -> float:
        cache_key = f"ltp:{symbol}"
        cached = _cache_get(cache_key, self.settings.upstox_ltp_cache_seconds)
        if cached is not None:
            return float(cached)

        key = await self.underlying_instrument_key(symbol)
        data = await self._get("/market-quote/ltp", params={"instrument_key": key})
        if isinstance(data, dict):
            data = normalize_quotes_map(data)
        quote = resolve_quote_payload(data, key)
        ltp = quote.get("last_price")
        if ltp is None:
            quote = await self.get_index_quote(symbol)
            ltp = quote.get("last_price")
        if ltp is None:
            raise UpstoxError(f"No LTP for {symbol}")
        _cache_set(cache_key, ltp)
        return float(ltp)

    async def get_india_vix(self) -> Optional[dict[str, float]]:
        """Best-effort India VIX LTP + prior close for the day-type regime.

        Returns None on any failure so the snapshot never breaks — the VIX regime is
        inert without a value.
        """
        cache_key = "india_vix"
        cached = _cache_get(cache_key, self.settings.upstox_ltp_cache_seconds)
        if cached is not None:
            return cached
        try:
            data = await self._get(
                "/market-quote/quotes", params={"instrument_key": INDIA_VIX_KEY}
            )
            if isinstance(data, dict):
                data = normalize_quotes_map(data)
            quote = resolve_quote_payload(data, INDIA_VIX_KEY)
            if not quote:
                logger.warning(
                    "India VIX: no quote resolved for key=%s (raw keys=%s)",
                    INDIA_VIX_KEY,
                    list(data.keys())[:8] if isinstance(data, dict) else type(data).__name__,
                )
                return None
            out = parse_india_vix_quote(quote)
            if out is None:
                logger.warning(
                    "India VIX: quote has no last_price (fields=%s)",
                    list(quote.keys()) if isinstance(quote, dict) else quote,
                )
                return None
            global _vix_fields_logged
            if not _vix_fields_logged:
                _vix_fields_logged = True
                logger.info(
                    "India VIX quote fields: last_price=%s net_change=%s prev_close=%s ohlc=%s",
                    quote.get("last_price"), quote.get("net_change"),
                    quote.get("prev_close"), quote.get("ohlc"),
                )
            _cache_set(cache_key, out)
            logger.info("India VIX = %.2f (ref %.2f)", out["value"], out["ref"])
            return out
        except Exception as e:
            logger.warning("India VIX fetch failed (key=%s): %s", INDIA_VIX_KEY, e)
            return None

    async def get_index_quote(self, symbol: str, *, force_refresh: bool = False) -> dict[str, Any]:
        """Full index quote — prev close, OHLC, volume for premarket gap analysis."""
        cache_key = f"quote:{symbol}"
        if not force_refresh:
            cached = _cache_get(cache_key, self.settings.upstox_ltp_cache_seconds)
            if cached is not None:
                return cached

        key = await self.underlying_instrument_key(symbol)
        data = await self._get("/market-quote/quotes", params={"instrument_key": key})
        if isinstance(data, dict):
            data = normalize_quotes_map(data)
        quote = resolve_quote_payload(data, key)
        if not quote:
            raise UpstoxError(f"No quote for {symbol}")
        _cache_set(cache_key, quote)
        return quote

    async def get_option_expiries(self, symbol: str) -> list[str]:
        """Upcoming expiry dates for an index from /option/contract."""
        cache_key = f"expiries:{symbol}"
        cached = _cache_get(cache_key, self.settings.upstox_expiries_cache_seconds)
        if cached is not None:
            return cached

        key = await self.underlying_instrument_key(symbol)
        data = await self._get("/option/contract", params={"instrument_key": key})
        if not isinstance(data, list):
            data = []
        today = datetime.now(IST).date().isoformat()
        expiries: set[str] = set()
        lots: dict[str, int] = {}
        for contract in data:
            if not isinstance(contract, dict):
                continue
            parsed = parse_contract_expiry_date(
                contract.get("expiry") or contract.get("expiry_date")
            )
            if parsed and parsed >= today:
                expiries.add(parsed)
                try:
                    lots.setdefault(parsed, int(contract.get("lot_size") or contract.get("minimum_lot") or 0))
                except (TypeError, ValueError):
                    pass
        _remember_contract_lots(symbol, lots)
        if not expiries and is_commodity(symbol):
            spec = get_spec(symbol)
            if spec and spec.futures_asset_symbol:
                from app.services.upstox_instruments import commodity_option_expiries

                try:
                    for exp in await commodity_option_expiries(spec.futures_asset_symbol):
                        expiries.add(exp)
                except Exception as e:
                    logger.debug("Instrument-master expiries failed for %s: %s", symbol, e)
        out = sorted(expiries)
        _cache_set(cache_key, out)
        return out

    async def get_lot_size(self, symbol: str) -> int:
        """Units per lot for an index — from Upstox option contract metadata."""
        sym = symbol.upper()
        cache_key = f"lot_size:{sym}"
        cached = _cache_get(cache_key, self.settings.upstox_expiries_cache_seconds)
        if cached is not None:
            return int(cached)

        key = await self.underlying_instrument_key(sym)

        data = await self._get("/option/contract", params={"instrument_key": key})
        if not isinstance(data, list) or not data:
            raise UpstoxError(f"No option contracts for {sym}")

        for contract in data:
            if not isinstance(contract, dict):
                continue
            raw = contract.get("lot_size") or contract.get("minimum_lot")
            if raw is None:
                continue
            lot = int(raw)
            if lot > 0:
                _cache_set(cache_key, lot)
                logger.info("Upstox lot_size %s = %d", sym, lot)
                return lot

        raise UpstoxError(f"No lot_size in Upstox contracts for {sym}")

    async def get_option_chain(self, symbol: str, expiry: str) -> list[dict[str, Any]]:
        """Fetch option chain for symbol and expiry date (YYYY-MM-DD)."""
        cache_key = f"chain:{symbol}:{expiry}"
        cached = _cache_get(cache_key, self.settings.upstox_chain_cache_seconds)
        if cached is not None:
            return cached

        key = await self.underlying_instrument_key(symbol)
        data = await self._get(
            "/option/chain",
            params={"instrument_key": key, "expiry_date": expiry},
        )
        chain = normalize_option_chain(data) if isinstance(data, list) else []
        _cache_set(cache_key, chain)
        return chain

    async def get_option_chain_resolved(self, symbol: str) -> tuple[list[dict[str, Any]], str]:
        """Fetch option chain with minimal expiry probes and short TTL cache."""
        settings = self.settings
        resolved_key = f"chain_resolved:{symbol}"
        cached = _cache_get(resolved_key, settings.upstox_chain_cache_seconds)
        if cached is not None:
            return cached

        sym = str(symbol or "").upper()
        listed = await self.get_option_expiries(sym)
        candidates: list[str] = []
        sticky = _resolved_expiry.get(sym)
        if sticky:
            candidates.append(sticky)
        for exp in listed:
            if exp not in candidates:
                candidates.append(exp)
        guess = get_nearest_expiry(sym)
        if guess not in candidates:
            candidates.append(guess)

        max_probes = max(2, int(settings.upstox_max_expiry_probes))
        if is_commodity(sym):
            max_probes = max(max_probes, 6)

        seen: set[str] = set()
        best_chain: list[dict[str, Any]] = []
        best_expiry = candidates[0] if candidates else guess

        for expiry in candidates:
            if expiry in seen:
                continue
            seen.add(expiry)
            chain = await self.get_option_chain(sym, expiry)
            if not chain:
                if len(seen) >= max_probes:
                    break
                continue
            if not best_chain or len(chain) > len(best_chain):
                best_chain = chain
                best_expiry = expiry
            if len(chain) >= 40:
                break
            if len(seen) >= max_probes:
                break

        result = (best_chain, best_expiry)
        if best_chain:
            _resolved_expiry[symbol] = best_expiry
            _cache_set(resolved_key, result)
        return result

    async def get_candles(
        self, symbol: str, interval: str = "1minute", count: int = 60, *, force_refresh: bool = False,
    ) -> list[dict[str, Any]]:
        key = await self.underlying_instrument_key(symbol)
        return await self.get_historical_candles(
            key, interval=interval, count=count, force_refresh=force_refresh,
        )

    async def get_historical_candles(
        self,
        instrument_key: str,
        interval: str = "1minute",
        count: int = 60,
        *,
        force_refresh: bool = False,
    ) -> list[dict[str, Any]]:
        """OHLCV candles for any Upstox instrument (index or option leg)."""
        cache_key = f"candles:{instrument_key}:{interval}:{count}"
        if not force_refresh:
            cached = _cache_get(cache_key, self.settings.upstox_candles_cache_seconds)
            if cached is not None:
                return cached

        encoded_key = quote(instrument_key, safe="")
        to_date = datetime.now(IST).strftime("%Y-%m-%d")
        from_date = (datetime.now(IST) - timedelta(days=2)).strftime("%Y-%m-%d")
        data = await self._get(
            f"/historical-candle/{encoded_key}/{interval}/{to_date}/{from_date}",
        )
        candles = data.get("candles", []) if isinstance(data, dict) else data
        if _chronological_enabled(self.settings):
            history = candles if isinstance(candles, list) else []
            today: list[Any] = []
            intraday_unit = _INTRADAY_UNIT_FOR_INTERVAL.get(interval)
            if intraday_unit is not None:
                try:
                    # Rate-limit safe: one cached intraday call per instrument per
                    # ``upstox_candles_intraday_merge_cache_seconds`` even on forced
                    # refreshes (the forming bar is patched with live LTP downstream).
                    today = await self._intraday_for_merge(
                        instrument_key, intraday_unit[0], intraday_unit[1],
                    )
                except Exception as exc:
                    if isinstance(exc, UpstoxError) and "rate limited" in str(exc).lower():
                        raise
                    logger.warning("Intraday candles failed for %s: %s", instrument_key, exc)
            merged = chronological_candles(history, today)
            result = merged[-count:] if merged else []
        else:
            result = candles[-count:] if candles else []
        if result and not force_refresh:
            _cache_set(cache_key, result)
        return result

    async def _intraday_for_merge(
        self, instrument_key: str, unit: str, interval: int,
    ) -> list[Any]:
        ttl = float(
            getattr(self.settings, "upstox_candles_intraday_merge_cache_seconds", 20) or 20
        )
        cache_key = f"v3intraday-merge:{instrument_key}:{unit}:{interval}"
        cached = _cache_get(cache_key, ttl)
        if cached is not None:
            return cached
        result = await self.get_intraday_candles_v3(
            instrument_key, unit=unit, interval=interval, force_refresh=True,
        )
        if result:
            _cache_set(cache_key, result)
        return result

    async def get_intraday_candles_v3(
        self,
        instrument_key: str,
        *,
        unit: str = "minutes",
        interval: int = 1,
        force_refresh: bool = False,
    ) -> list[dict[str, Any]]:
        """V3 intraday OHLCV — supports minutes 1-300, hours 1-5."""
        cache_key = f"v3intraday:{instrument_key}:{unit}:{interval}"
        if not force_refresh:
            cached = _cache_get(cache_key, self.settings.upstox_candles_cache_seconds)
            if cached is not None:
                return cached

        encoded_key = quote(instrument_key, safe="")
        data = await self._get_v3(
            f"/historical-candle/intraday/{encoded_key}/{unit}/{interval}",
        )
        candles = data.get("candles", []) if isinstance(data, dict) else data
        result = candles if isinstance(candles, list) else []
        if _chronological_enabled(self.settings):
            result = chronological_candles(result)
        if result and not force_refresh:
            _cache_set(cache_key, result)
        return result

    async def get_historical_candles_v3(
        self,
        instrument_key: str,
        *,
        unit: str = "minutes",
        interval: int = 1,
        to_date: str,
        from_date: Optional[str] = None,
        force_refresh: bool = False,
    ) -> list[Any]:
        """V3 historical OHLCV with Upstox retrieval-limit validation."""
        allowed_units = {
            "minutes": range(1, 301),
            "hours": range(1, 6),
            "days": (1,),
            "weeks": (1,),
            "months": (1,),
        }
        if unit not in allowed_units or interval not in allowed_units[unit]:
            raise ValueError(f"Unsupported V3 candle interval: {unit}/{interval}")
        try:
            end = datetime.strptime(to_date, "%Y-%m-%d").date()
            start = datetime.strptime(from_date, "%Y-%m-%d").date() if from_date else None
        except ValueError as exc:
            raise ValueError("Historical candle dates must use YYYY-MM-DD") from exc
        if start and start > end:
            raise ValueError("from_date cannot be after to_date")
        if start and unit == "minutes" and interval <= 15 and (end - start).days > 31:
            raise ValueError("Upstox V3 minute candles support at most one month per request")

        cache_key = (
            f"v3history:{instrument_key}:{unit}:{interval}:"
            f"{to_date}:{from_date or ''}"
        )
        if not force_refresh:
            cached = _cache_get(cache_key, self.settings.upstox_candles_cache_seconds)
            if cached is not None:
                return cached

        encoded_key = quote(instrument_key, safe="")
        path = f"/historical-candle/{encoded_key}/{unit}/{interval}/{to_date}"
        if from_date:
            path += f"/{from_date}"
        data = await self._get_v3(path)
        candles = data.get("candles", []) if isinstance(data, dict) else data
        result = candles if isinstance(candles, list) else []
        if result and not force_refresh:
            _cache_set(cache_key, result)
        return result

    async def get_funds(self, *, force: bool = False) -> dict[str, Any]:
        cache_key = "funds"
        if not force:
            cached = _cache_get(cache_key, self.settings.upstox_funds_cache_seconds)
            if cached is not None:
                return cached
        data = await self._get("/user/get-funds-and-margin")
        _cache_set(cache_key, data)
        return data

    async def get_positions(
        self, *, bypass_cooldown: bool = False, strict: bool = False,
    ) -> list[dict[str, Any]]:
        """Open positions. ``bypass_cooldown`` is for exits only (a stop must not wait 45 s).

        ``strict`` (exits): an unreadable body raises instead of looking like a flat book.
        """
        data = await self._get(
            "/portfolio/short-term-positions", bypass_cooldown=bypass_cooldown,
        )
        return _list_or_raise(data, "positions", strict)

    async def get_order_book(
        self, *, bypass_cooldown: bool = False, strict: bool = False,
    ) -> list[dict[str, Any]]:
        """Today's orders. ``bypass_cooldown`` is for exits only (a stop must not wait 45 s).

        ``strict`` (exits): an unreadable body raises instead of looking like no orders.
        """
        data = await self._get("/order/retrieve-all", bypass_cooldown=bypass_cooldown)
        return _list_or_raise(data, "order book", strict)

    async def cancel_order(self, order_id: str) -> dict[str, Any]:
        """Cancel one open order (used for an unfilled live entry)."""
        if not self.settings.enable_live_trading:
            raise UpstoxError("Live trading disabled — ENABLE_LIVE_TRADING=false")
        await _throttle(bypass_cooldown=True)
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.delete(
                f"{self.BASE_URL}/order/cancel",
                headers=await self._headers(),
                params={"order_id": str(order_id)},
            )
            if resp.status_code == 429:
                _trip_rate_limit_cooldown()
                raise UpstoxError("Upstox rate limited — cancel not sent")
            if resp.status_code >= 400:
                raise UpstoxError(f"Cancel failed: {resp.status_code}: {resp.text[:300]}")
            body = resp.json()
            return body.get("data", body) if isinstance(body, dict) else body

    async def place_order(self, order_payload: dict[str, Any]) -> dict[str, Any]:
        if not self.settings.enable_live_trading:
            raise UpstoxError("Live trading disabled — ENABLE_LIVE_TRADING=false")
        await _throttle(bypass_cooldown=True)
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.post(
                f"{self.BASE_URL}/order/place",
                headers=await self._headers(),
                json=order_payload,
            )
            if resp.status_code == 429:
                _trip_rate_limit_cooldown()
                raise UpstoxError("Upstox rate limited — order not placed, retry next tick")
            if resp.status_code >= 400:
                raise UpstoxError(f"Order failed: {resp.status_code}: {resp.text[:300]}")
            body = resp.json()
            return body.get("data", body) if isinstance(body, dict) else body


def _nearest_monthly_expiry_candidate(now: datetime) -> str:
    """Rough MCX monthly probe — resolved via /option/contract when chain loads."""
    from calendar import monthrange

    year, month = now.year, now.month
    for _ in range(4):
        last_dom = monthrange(year, month)[1]
        day = min(19, last_dom)
        cand = datetime(year, month, day, tzinfo=IST).date()
        if cand >= now.date():
            return cand.strftime("%Y-%m-%d")
        month += 1
        if month > 12:
            month = 1
            year += 1
    return (now + timedelta(days=14)).strftime("%Y-%m-%d")


def get_nearest_expiry(symbol: str) -> str:
    """Nearest listed expiry — weekly indices; monthly MCX commodity options."""
    sym = str(symbol or "").upper()
    spec = get_spec(sym)
    now = datetime.now(IST)
    if spec is not None and not spec.weekly_expiry:
        return _nearest_monthly_expiry_candidate(now)
    # Mon=0 … Tue=1 (NIFTY/BANKNIFTY), Thu=3 (SENSEX)
    target_dow = 3 if sym == "SENSEX" else 1
    days_ahead = (target_dow - now.weekday()) % 7
    if days_ahead == 0 and now.hour >= 15:
        days_ahead = 7
    expiry = now + timedelta(days=days_ahead)
    return expiry.strftime("%Y-%m-%d")


def _regular_session_end_minute() -> int:
    """IST minute-of-day when the live session ends (broker last print, 15:45)."""
    from app.config import get_settings

    settings = get_settings()
    return int(settings.power_hour_end_hour) * 60 + int(settings.power_hour_end_minute)


def _commodity_session_window_minutes() -> tuple[int, int]:
    from app.config import get_settings

    settings = get_settings()
    start = int(settings.commodity_session_start_hour) * 60 + int(
        settings.commodity_session_start_minute
    )
    end = int(settings.commodity_session_end_hour) * 60 + int(
        settings.commodity_session_end_minute
    )
    return start, end


def _commodity_market_phase() -> str:
    now = datetime.now(IST)
    if now.weekday() >= 5:
        return "CLOSED"
    start, end = _commodity_session_window_minutes()
    t = now.hour * 60 + now.minute
    if t < start:
        return "CLOSED"
    if t < end:
        return "LIVE_MARKET"
    return "CLOSED"


def get_market_phase() -> str:
    now = datetime.now(IST)
    if now.weekday() >= 5:
        return "CLOSED"
    t = now.hour * 60 + now.minute
    if t < 9 * 60:
        return "CLOSED"
    if t < 9 * 60 + 15:
        return "PREMARKET"
    if t < _regular_session_end_minute():
        return "LIVE_MARKET"
    if t < 16 * 60:
        return "POST_MARKET"
    return "CLOSED"


def get_market_phase_for_symbol(symbol: str) -> str:
    """Equity index calendar, or MCX commodity session when configured."""
    from app.services.instrument_registry import is_commodity

    if is_commodity(symbol):
        return _commodity_market_phase()
    return get_market_phase()


def effective_market_phase_for_session() -> str:
    """WS / background loops: LIVE when equity or any configured MCX symbol is open."""
    phase = get_market_phase()
    if phase in ("LIVE_MARKET", "PREMARKET", "POST_MARKET"):
        return phase
    from app.config import get_settings
    from app.services.instrument_registry import is_commodity

    settings = get_settings()
    for sym in settings.symbols or []:
        if is_commodity(sym) and get_market_phase_for_symbol(sym) == "LIVE_MARKET":
            return "LIVE_MARKET"
    return phase
