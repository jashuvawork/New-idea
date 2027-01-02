"""Base-state resets and updates are serialized by the detector lock."""

import sys
import threading
from collections import deque
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

import app.engines.explosion_detector as ed
from app.config import Settings
from app.models.schemas import Side

IST = ZoneInfo("Asia/Kolkata")
T0 = datetime(2026, 12, 28, 10, 0, tzinfo=IST)


@pytest.fixture(autouse=True)
def _clean():
    ed.reset_detector_state_for_tests()
    yield
    ed.reset_detector_state_for_tests()


def _stores():
    return (
        ed._local_base_hist,
        ed._armed_base_anchors,
        ed._armed_candidate_evidence,
        ed._armed_base_reset_after,
    )


def _seed(symbol="NIFTY", strike=25800, side=Side.CALL):
    key = ed._open_key(symbol, strike, side)
    with ed._local_base_lock:
        ed._local_base_hist[key] = deque([(T0, 100.0)])
        ed._armed_base_anchors[key] = ed.ArmedBaseAnchor(
            premium=100.0,
            armed_at=T0,
            expires_at=T0 + timedelta(seconds=1800),
            first_sample_at=T0,
            last_support_at=T0,
            sample_count=6,
            span_seconds=60.0,
            range_pct=0.0,
        )
        ed._armed_candidate_evidence[key] = {"armedAt": T0.isoformat(), "volume": 1.0}
        ed._armed_base_reset_after[key] = T0 - timedelta(seconds=1)
    return key


def _start(fn, errors):
    def run():
        try:
            fn()
        except BaseException as exc:
            errors.append(exc)

    th = threading.Thread(target=run, daemon=True)
    th.start()
    return th


def test_reset_only_clears_the_requested_symbol_in_all_base_stores():
    nifty = [_seed("NIFTY", side=side) for side in (Side.CALL, Side.PUT)]
    others = [_seed("SENSEX", 82000), _seed("NIFTY50")]

    for empty in ("", "   ", None):
        ed.reset_local_base_state_for_symbol(empty)
    assert all(key in store for store in _stores() for key in nifty + others)

    ed.reset_local_base_state_for_symbol(" nifty ")
    for store in _stores():
        assert all(key not in store for key in nifty)
        assert all(key in store for key in others)

    ed.reset_local_base_state_for_symbol("NIFTY")
    assert all(key in store for store in _stores() for key in others)


@pytest.mark.parametrize("side", [Side.CALL, Side.PUT])
def test_armed_evidence_and_consume_keep_existing_behavior(side):
    settings = Settings()
    key = ed._open_key("NIFTY", 25800, side)
    for i, premium in enumerate([140.0, 120.0, 100.0, 106.0]):
        ed._record_local_base(key, T0 + timedelta(seconds=10 * i), premium)
        ed._session_low[key] = min(ed._session_low.get(key, premium), premium)
        ed._session_peak[key] = 150.0
        armed = ed.armed_base_anchor("NIFTY", 25800, side, premium, settings=settings)
    assert armed["armed"] is True
    assert armed["basePremium"] == 100.0

    first = ed.align_armed_candidate_evidence("NIFTY", 25800, side, {"volume": 10})
    second = ed.align_armed_candidate_evidence("NIFTY", 25800, side, {"volume": 5})
    assert first["volume"] == second["volume"] == 10.0

    closed = T0 + timedelta(seconds=60)
    assert ed.consume_armed_base_anchor("NIFTY", 25800, side, closed_at=closed) == {
        "consumed": True,
        "key": key,
        "resetAfter": closed.isoformat(),
    }
    assert key in ed._local_base_hist
    assert key not in ed._armed_base_anchors
    assert key not in ed._armed_candidate_evidence
    assert ed.align_armed_candidate_evidence("NIFTY", 25800, side, {"volume": 20}) == {}

    earlier = T0 + timedelta(seconds=30)
    assert ed.consume_armed_base_anchor("NIFTY", 25800, side, closed_at=earlier) == {
        "consumed": False,
        "key": key,
        "resetAfter": closed.isoformat(),
    }


def test_session_roll_clears_all_base_stores():
    _seed("NIFTY")
    _seed("SENSEX", 82000)
    ed._roll_session(datetime.now(IST))
    assert all(len(store) == 2 for store in _stores())
    ed._roll_session(datetime.now(IST) + timedelta(days=1))
    assert all(not store for store in _stores())


def test_reset_during_evidence_update_does_not_leave_orphaned_evidence():
    key = _seed()
    entered = threading.Event()
    release = threading.Event()
    reset_started = threading.Event()
    errors = []

    class PausingEvidence(dict):
        def get(self, name, default=None):
            if not entered.is_set():
                entered.set()
                assert release.wait(5)
            return super().get(name, default)

    def reset():
        reset_started.set()
        ed.reset_local_base_state_for_symbol("NIFTY")

    updater = _start(
        lambda: ed.align_armed_candidate_evidence(
            "NIFTY", 25800, Side.CALL, PausingEvidence(volume=10)
        ),
        errors,
    )
    resetter = None
    try:
        assert entered.wait(5)
        resetter = _start(reset, errors)
        assert reset_started.wait(5)
        # A reset must wait until the in-flight update of the same state finishes.
        resetter.join(timeout=0.1)
        waited = resetter.is_alive()
    finally:
        release.set()
        updater.join(timeout=5)
        if resetter is not None:
            resetter.join(timeout=5)

    assert not updater.is_alive()
    assert resetter is not None and not resetter.is_alive()
    assert errors == []
    assert waited
    assert all(key not in store for store in _stores())


@pytest.mark.parametrize(
    "operation",
    [
        "reset",
        "record",
        "armed",
        "evidence",
        "consume",
        "session",
        "tests",
    ],
)
def test_base_state_operations_wait_for_the_shared_lock(operation):
    _seed()
    settings = Settings()
    calls = {
        "reset": lambda: ed.reset_local_base_state_for_symbol("NIFTY"),
        "record": lambda: ed._record_local_base(
            ed._open_key("NIFTY", 25800, Side.CALL), T0 + timedelta(seconds=10), 101.0
        ),
        "armed": lambda: ed.armed_base_anchor(
            "NIFTY", 25800, Side.CALL, 100.0, settings=settings
        ),
        "evidence": lambda: ed.align_armed_candidate_evidence(
            "NIFTY", 25800, Side.CALL, {"volume": 2}
        ),
        "consume": lambda: ed.consume_armed_base_anchor(
            "NIFTY", 25800, Side.CALL, closed_at=T0 + timedelta(seconds=20)
        ),
        "session": lambda: ed._roll_session(datetime.now(IST) + timedelta(days=1)),
        "tests": ed.reset_detector_state_for_tests,
    }
    errors = []
    started = threading.Event()

    def run():
        started.set()
        calls[operation]()

    with ed._local_base_lock:
        th = _start(run, errors)
        assert started.wait(5)
        th.join(timeout=0.05)
        waited = th.is_alive()
    th.join(timeout=5)
    assert not th.is_alive()
    assert errors == []
    assert waited


def test_reset_and_updates_are_reentrant():
    errors = []
    settings = Settings()

    def run():
        with ed._local_base_lock:
            key = _seed()
            ed._record_local_base(key, T0 + timedelta(seconds=10), 101.0)
            ed.armed_base_anchor("NIFTY", 25800, Side.CALL, 101.0, settings=settings)
            ed.align_armed_candidate_evidence("NIFTY", 25800, Side.CALL, {"volume": 3})
            ed.consume_armed_base_anchor(
                "NIFTY", 25800, Side.CALL, closed_at=T0 + timedelta(seconds=20)
            )
            ed.reset_local_base_state_for_symbol("NIFTY")
            ed._roll_session(datetime.now(IST) + timedelta(days=1))

    th = _start(run, errors)
    th.join(timeout=5)
    assert not th.is_alive(), "nested detector lock deadlocked"
    assert errors == []
    assert all(not store for store in _stores())


def test_concurrent_resets_and_updates_keep_base_state_consistent():
    settings = Settings()
    other = _seed("SENSEX", 82000)
    other_before = [dict(store)[other] for store in _stores()]
    errors = []
    barrier = threading.Barrier(6)
    stop = threading.Event()
    iterations = 250

    def writer(worker):
        barrier.wait(timeout=5)
        for i in range(iterations):
            strike = 25000 + worker * 1000 + (i % 60)
            side = Side.CALL if i % 2 else Side.PUT
            key = ed._open_key("NIFTY", strike, side)
            for j, premium in enumerate((140.0, 120.0, 100.0, 106.0)):
                ed._record_local_base(
                    key, T0 + timedelta(seconds=(i * 4 + j) * 10), premium
                )
            ed._session_low.setdefault(key, 100.0)
            armed = ed.armed_base_anchor("NIFTY", strike, side, 106.0, settings=settings)
            assert isinstance(armed, dict)
            evidence = ed.align_armed_candidate_evidence(
                "NIFTY", strike, side, {"volume": i + 1}
            )
            if evidence:
                assert evidence["armedAt"]
            if i % 7 == 0:
                ed.consume_armed_base_anchor(
                    "NIFTY",
                    strike,
                    side,
                    closed_at=T0 + timedelta(seconds=i),
                )

    def resetter(worker):
        barrier.wait(timeout=5)
        while not stop.is_set():
            ed.reset_local_base_state_for_symbol("NIFTY")
            stop.wait(0.0002)

    def observer():
        barrier.wait(timeout=5)
        while not stop.is_set():
            with ed._local_base_lock:
                for key, evidence in ed._armed_candidate_evidence.items():
                    anchor = ed._armed_base_anchors.get(key)
                    assert anchor is not None, f"orphaned evidence for {key}"
                    assert evidence["armedAt"] == anchor.armed_at.isoformat()
            ed._local_base_rows(other)
            stop.wait(0.0002)

    previous_interval = sys.getswitchinterval()
    sys.setswitchinterval(0.0001)
    writers = []
    background = []
    try:
        background = [
            _start(lambda: resetter(0), errors),
            _start(lambda: resetter(1), errors),
            _start(observer, errors),
        ]
        writers = [
            _start(lambda w=w: writer(w), errors)
            for w in range(3)
        ]
        for th in writers:
            th.join(timeout=20)
    finally:
        stop.set()
        for th in background:
            th.join(timeout=5)
        sys.setswitchinterval(previous_interval)

    assert all(not th.is_alive() for th in writers + background)
    assert errors == []

    ed.reset_local_base_state_for_symbol("NIFTY")
    for store, before in zip(_stores(), other_before):
        assert list(store) == [other]
        assert store[other] is before
