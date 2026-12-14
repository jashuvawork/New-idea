"""Analysis pages build off the event loop, shared briefly, one build at a time."""

from __future__ import annotations

import asyncio
import json
import threading
import time
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from app.services.offloop_report import OffLoopReport, reset_all_for_tests


def _run(coro):
    return asyncio.run(coro)


def test_build_runs_in_worker_thread_and_returns_json_bytes():
    rep = OffLoopReport("t")
    seen = {}

    def build(arg):
        seen["thread"] = threading.get_ident()
        seen["arg"] = arg
        return {"ok": True, "n": 3}

    async def prep():
        return "snap"

    async def main():
        seen["loop_thread"] = threading.get_ident()
        return await rep.get(build, prepare=prep)

    body = _run(main())
    assert json.loads(body) == {"ok": True, "n": 3}
    assert seen["thread"] != seen["loop_thread"] and seen["arg"] == "snap"


def test_loop_keeps_ticking_while_a_slow_report_builds():
    rep = OffLoopReport("t")

    def slow(_):
        time.sleep(0.4)  # CPU-heavy report stand-in
        return {"ok": 1}

    async def main():
        ticks = 0

        async def ticker():
            nonlocal ticks
            for _ in range(30):
                await asyncio.sleep(0.01)
                ticks += 1

        await asyncio.gather(rep.get(slow), ticker())
        return ticks

    assert _run(main()) >= 20  # would be ~0 progress for 0.4 s if built on the loop


def test_concurrent_callers_share_one_build_and_cache_until_ttl():
    rep = OffLoopReport("t", ttl_seconds=0.2)
    calls = []

    def build(_):
        calls.append(1)
        time.sleep(0.05)
        return {"v": len(calls)}

    async def main():
        a, b, c = await asyncio.gather(rep.get(build), rep.get(build), rep.get(build))
        assert a == b == c and len(calls) == 1
        assert await rep.get(build) == a and len(calls) == 1  # still fresh
        await asyncio.sleep(0.25)
        d = await rep.get(build)
        assert json.loads(d) == {"v": 2} and len(calls) == 2

    _run(main())


def test_race_with_live_loop_is_retried_once():
    rep = OffLoopReport("t")
    calls = []

    def build(_):
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("dictionary changed size during iteration")
        return {"ok": True}

    assert json.loads(_run(rep.get(build))) == {"ok": True} and len(calls) == 2


def test_failure_serves_last_good_report_then_raises_when_too_old():
    rep = OffLoopReport("t", ttl_seconds=0.0, stale_max_seconds=0.3)

    async def main():
        good = await rep.get(lambda _: {"ok": 1})

        def boom(_):
            raise ValueError("bad")

        assert await rep.get(boom) == good
        await asyncio.sleep(0.35)
        with pytest.raises(ValueError):
            await rep.get(boom)

    _run(main())


def test_failure_without_previous_report_raises():
    rep = OffLoopReport("t")

    def boom(_):
        raise ValueError("bad")

    with pytest.raises(ValueError):
        _run(rep.get(boom))


def test_encodes_pydantic_and_datetime_values():
    from datetime import datetime

    from app.models.schemas import AutoTraderState

    rep = OffLoopReport("t")
    body = _run(rep.get(lambda _: {"at": datetime(2026, 12, 15, 9, 45), "state": AutoTraderState()}))
    data = json.loads(body)
    assert data["at"].startswith("2026-12-15T09:45") and isinstance(data["state"], dict)


# ------------------------------------------------------------------ routes


@pytest.fixture()
def client():
    from fastapi.testclient import TestClient

    from app.main import app

    reset_all_for_tests()
    yield TestClient(app)
    reset_all_for_tests()


async def _fake_multi():
    return SimpleNamespace(snapshots={"NIFTY": "snap"})


@pytest.mark.parametrize(
    "url,target",
    [
        ("/api/signals/forward", "app.engines.forward_signals_engine.build_forward_signals"),
        ("/api/ai/missed-trades", "app.engines.missed_trade_explainer.build_missed_trade_report"),
        ("/api/ai/snapshot-analysis", "app.engines.snapshot_lag_analyzer.analyze_snapshot_lag"),
    ],
)
def test_analysis_routes_build_off_loop_and_share_result(client, url, target):
    threads = []

    def fake(snapshots, state):
        try:
            asyncio.get_running_loop()
            on_loop = True
        except RuntimeError:
            on_loop = False
        threads.append(on_loop)
        assert snapshots == {"NIFTY": "snap"}
        return {"page": url, "count": len(threads)}

    with patch("app.routers.market.get_multi_snapshot_fast", _fake_multi), patch(target, fake):
        r1 = client.get(url)
        r2 = client.get(url)
    assert r1.status_code == 200 and r1.headers["content-type"].startswith("application/json")
    assert r1.json() == r2.json() == {"page": url, "count": 1}  # second call served from cache
    assert threads == [False]  # built where no event loop runs (worker thread)


def test_forward_signals_failure_still_returns_500_detail(client):
    def boom(snapshots, state):
        raise ValueError("bad")

    with patch("app.routers.market.get_multi_snapshot_fast", _fake_multi), patch(
        "app.engines.forward_signals_engine.build_forward_signals", boom
    ):
        r = client.get("/api/signals/forward")
    assert r.status_code == 500 and r.json()["detail"] == "forward_signals_build_failed"
