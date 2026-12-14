"""Heavy dashboard reports built off the event loop, shared for a few seconds.

Dec 8–14 loop-watchdog stalls: ~10 of 50 were the analysis pages (``/api/signals/forward``,
``/api/ai/missed-trades``, ``/api/ai/snapshot-analysis``) recomputing every gate for every radar
alert ON the event loop — 5–7 s with no ticks, exits or entries while a panel polled. Each
page now:

* builds its report in a worker thread (like ``_refresh_explosion_alerts_cpu`` in the market
  router) and encodes the JSON there too — a large response encoded on the loop stalled it
  for 5 s on Dec 14 13:39 while a trade was open;
* serves the same bytes to every caller for ``ttl_seconds`` (two panels poll missed-trades);
* runs at most one build at a time (single flight — callers wait for the running one);
* retries a build once when it trips over the live loop changing a list/dict mid-read, and
  falls back to the last good report (up to ``stale_max_seconds`` old) if it still fails.

Reports only read trader state; nothing here writes it.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, Awaitable, Callable, Optional

import orjson
from fastapi.encoders import jsonable_encoder

logger = logging.getLogger(__name__)


class OffLoopReport:
    def __init__(self, name: str, *, ttl_seconds: float = 15.0, stale_max_seconds: float = 120.0) -> None:
        self.name = name
        self.ttl_seconds = ttl_seconds
        self.stale_max_seconds = stale_max_seconds
        self._body: Optional[bytes] = None
        self._at = 0.0
        self._lock: Optional[asyncio.Lock] = None
        self._lock_loop: Optional[asyncio.AbstractEventLoop] = None
        self.builds = 0

    def _get_lock(self) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        if self._lock is None or self._lock_loop is not loop:
            self._lock = asyncio.Lock()
            self._lock_loop = loop
        return self._lock

    def _fresh(self) -> bool:
        return self._body is not None and time.monotonic() - self._at < self.ttl_seconds

    def _build_bytes(self, build: Callable[[Any], Any], arg: Any) -> bytes:
        try:
            value = build(arg)
        except RuntimeError as exc:  # e.g. "dictionary changed size during iteration"
            logger.debug("%s build raced the live loop, retrying once: %s", self.name, exc)
            value = build(arg)
        return orjson.dumps(jsonable_encoder(value))

    async def get(
        self,
        build: Callable[[Any], Any],
        prepare: Optional[Callable[[], Awaitable[Any]]] = None,
    ) -> bytes:
        """JSON bytes of the report: cached if fresh, else built once in a worker thread."""
        if self._fresh():
            return self._body  # type: ignore[return-value]
        async with self._get_lock():
            if self._fresh():
                return self._body  # type: ignore[return-value]
            try:
                arg = await prepare() if prepare is not None else None
                body = await asyncio.to_thread(self._build_bytes, build, arg)
            except Exception:
                if self._body is not None and time.monotonic() - self._at < self.stale_max_seconds:
                    logger.warning("%s build failed — serving last good report", self.name, exc_info=True)
                    return self._body
                raise
            self._body = body
            self._at = time.monotonic()
            self.builds += 1
            return body

    def reset(self) -> None:
        self._body = None
        self._at = 0.0
        self.builds = 0


FORWARD_SIGNALS = OffLoopReport("forward_signals")
MISSED_TRADES = OffLoopReport("missed_trades")
SNAPSHOT_ANALYSIS = OffLoopReport("snapshot_analysis")


def reset_all_for_tests() -> None:
    for r in (FORWARD_SIGNALS, MISSED_TRADES, SNAPSHOT_ANALYSIS):
        r.reset()
