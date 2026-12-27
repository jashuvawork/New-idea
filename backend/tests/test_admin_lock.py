"""Control password on the server's change requests (owner, Dec 27).

Off while ADMIN_API_KEY is empty (deploying changes nothing). With a password set: every
POST/PUT/PATCH/DELETE under /api/ needs X-Admin-Key; reads, the stream and /health do not.
"""

from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.responses import StreamingResponse
from fastapi.testclient import TestClient

from app.admin_lock import (
    LOCK_DETAIL,
    AdminKeyMiddleware,
    admin_key_ok,
    admin_key_required,
    admin_lock_summary,
)
from app.config import get_settings

PASSWORD = "Nq-test_password42"


@pytest.fixture
def key(monkeypatch):
    s = get_settings()

    def set_key(value):
        monkeypatch.setattr(s, "admin_api_key", value, raising=False)

    set_key("")
    return set_key


def _mini_app():
    app = FastAPI()
    app.add_middleware(AdminKeyMiddleware)

    @app.get("/api/thing")
    def read_thing():
        return {"ok": "read"}

    @app.post("/api/thing")
    def write_thing():
        return {"ok": "write"}

    @app.put("/api/thing")
    def put_thing():
        return {"ok": "put"}

    @app.delete("/api/thing")
    def delete_thing():
        return {"ok": "delete"}

    @app.post("/not-api")
    def outside():
        return {"ok": "outside"}

    @app.get("/health")
    def health():
        return {"status": "ok"}

    @app.get("/api/market/stream")
    def stream():
        return StreamingResponse(iter([b"data: 1\n\n", b"data: 2\n\n"]), media_type="text/event-stream")

    return app


def test_lock_off_without_password(key):
    c = TestClient(_mini_app())
    assert c.post("/api/thing").status_code == 200
    assert c.delete("/api/thing").status_code == 200
    assert admin_lock_summary()["enabled"] is False


@pytest.mark.parametrize("method", ["post", "put", "delete"])
def test_change_requests_need_the_password(key, method):
    key(PASSWORD)
    c = TestClient(_mini_app())
    r = getattr(c, method)("/api/thing")
    assert r.status_code == 401
    assert r.json() == {"detail": LOCK_DETAIL}
    r = getattr(c, method)("/api/thing", headers={"X-Admin-Key": "wrong-password"})
    assert r.status_code == 401
    r = getattr(c, method)("/api/thing", headers={"X-Admin-Key": PASSWORD})
    assert r.status_code == 200


def test_header_name_is_case_insensitive_and_value_trimmed(key):
    key(PASSWORD)
    c = TestClient(_mini_app())
    assert c.post("/api/thing", headers={"x-admin-key": f" {PASSWORD} "}).status_code == 200


def test_reads_stream_and_health_never_locked(key):
    key(PASSWORD)
    c = TestClient(_mini_app())
    assert c.get("/api/thing").json() == {"ok": "read"}
    assert c.get("/health").json() == {"status": "ok"}
    r = c.get("/api/market/stream")
    assert r.status_code == 200 and "data: 2" in r.text
    assert c.post("/not-api").status_code == 200
    assert c.options("/api/thing").status_code != 401


def test_summary_never_shows_the_password(key):
    key(PASSWORD)
    s = admin_lock_summary()
    assert s["enabled"] is True
    assert PASSWORD not in str(s)


def test_rules():
    assert admin_key_required("POST", "/api/auto-trader/capital")
    assert admin_key_required("delete", "/api/x")
    assert not admin_key_required("GET", "/api/auto-trader/capital")
    assert not admin_key_required("POST", "/health")


def test_key_compare(key):
    assert admin_key_ok("") is True  # lock off
    key(PASSWORD)
    assert admin_key_ok(PASSWORD) is True
    assert admin_key_ok(PASSWORD + "x") is False
    assert admin_key_ok("") is False


def test_real_app_locks_control_routes(key):
    """The production app: stop/resume and capital are locked; status reads are not."""
    from app.main import create_app

    key(PASSWORD)
    c = TestClient(create_app())  # no lifespan: no market loop starts
    assert c.post("/api/execution/resume").status_code == 401
    assert c.post("/api/auto-trader/purge-logs").status_code == 401
    assert c.post("/api/auto-trader/capital", json={"allocatedInr": 1}).status_code == 401
    assert c.post("/api/execution/resume", headers={"X-Admin-Key": PASSWORD}).status_code == 200
    assert c.get("/api/execution/status").status_code == 200
    assert c.get("/health").status_code == 200
