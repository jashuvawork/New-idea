"""Control password for the server's change requests (owner, Dec 27).

Every POST / PUT / PATCH / DELETE under ``/api/`` (capital, reset, purge logs, flatten,
stop / resume, refresh jobs) needs the header ``X-Admin-Key`` equal to ``ADMIN_API_KEY``.
Reads (GET), the live stream and ``/health`` are never locked.

Off while ``ADMIN_API_KEY`` is empty, so deploying this changes nothing until the owner
sets a password. Pure ASGI (not BaseHTTPMiddleware) so the SSE stream is not wrapped.
"""

from __future__ import annotations

import hmac
from typing import Any

from starlette.responses import JSONResponse

from app.config import get_settings

LOCK_DETAIL = "admin_password_required"
HEADER = b"x-admin-key"
_WRITE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})


def configured_admin_key(settings: Any = None) -> str:
    settings = settings or get_settings()
    return str(getattr(settings, "admin_api_key", "") or "").strip()


def admin_key_required(method: str, path: str) -> bool:
    """True for change requests to the API (whether or not a password is set)."""
    return str(method or "").upper() in _WRITE_METHODS and str(path or "").startswith("/api/")


def admin_key_ok(given: str, settings: Any = None) -> bool:
    key = configured_admin_key(settings)
    if not key:
        return True
    return hmac.compare_digest(str(given or "").strip().encode("utf-8"), key.encode("utf-8"))


def admin_lock_summary(settings: Any = None) -> dict[str, Any]:
    """Status page: whether the lock is on (never the password)."""
    return {
        "enabled": bool(configured_admin_key(settings)),
        "header": "X-Admin-Key",
        "locks": "POST/PUT/PATCH/DELETE under /api/",
    }


class AdminKeyMiddleware:
    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: dict, receive: Any, send: Any) -> None:
        if scope.get("type") == "http" and admin_key_required(
            scope.get("method", ""), scope.get("path", "")
        ):
            given = ""
            for name, value in scope.get("headers") or []:
                if name == HEADER:
                    given = value.decode("latin-1")
                    break
            if not admin_key_ok(given):
                response = JSONResponse({"detail": LOCK_DETAIL}, status_code=401)
                await response(scope, receive, send)
                return
        await self.app(scope, receive, send)
