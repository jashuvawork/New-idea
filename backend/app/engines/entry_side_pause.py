"""Which option side the bot may open (CALL / PUT), one setting for both sides.

``entry_sides_csv`` lists the sides allowed to open a new trade: ``"CALL,PUT"`` is both,
``"CALL"`` pauses PUT entries, ``"PUT"`` pauses CALL entries (the same rule either way).
Empty or unreadable means both sides. Exits and open trades are never touched.

Dec 28 2026 (owner): live trades CALLs only, PUTs paused. Real trades Nov 02 - Dec 24:
PUT 17 trades, 5 won, -Rs 46,349; CALL 40 trades, 28 won, +Rs 1,63,618. That morning the
bot sent four NIFTY 25050 PE buys at the end of a 131-point slide (10:06-10:08) that only an
Upstox static-IP reject stopped; the PE then fell 29 -> 14. A 37-day pick study found no index
check that separates such a PE from the better ones, so the side is paused instead.
Paused picks are still detected and their radar outcomes kept, so the side can be judged
before it is switched back on (set ``entry_sides_csv`` to "CALL,PUT").
"""

from __future__ import annotations

from typing import Any, Optional

SIDES = ("CALL", "PUT")


def _side_value(side: Any) -> str:
    return str(getattr(side, "value", side) or "").strip().upper()


def allowed_entry_sides(settings: Optional[Any] = None) -> tuple[str, ...]:
    """Sides that may open a trade, in CALL, PUT order (both when unset or unreadable)."""
    if settings is None:
        from app.config import get_settings

        settings = get_settings()
    raw = getattr(settings, "entry_sides_csv", "CALL,PUT")
    if not isinstance(raw, str):
        return SIDES
    wanted = {s.strip().upper() for s in raw.split(",") if s.strip()}
    picked = tuple(s for s in SIDES if s in wanted)
    return picked or SIDES


def entry_side_paused(side: Any, settings: Optional[Any] = None) -> tuple[bool, str]:
    """(True, "entry_side_paused_put") when ``side`` may not open a trade; CALL the same."""
    side_v = _side_value(side)
    if side_v not in SIDES:
        return False, ""
    if side_v in allowed_entry_sides(settings):
        return False, ""
    return True, f"entry_side_paused_{side_v.lower()}"


def entry_sides_summary(settings: Optional[Any] = None) -> dict[str, Any]:
    allowed = allowed_entry_sides(settings)
    return {
        "allowed": list(allowed),
        "paused": [s for s in SIDES if s not in allowed],
        "rule": "new trades open only on the allowed sides; exits and open trades are never touched",
    }
