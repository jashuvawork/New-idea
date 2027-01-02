"""Block new out-of-the-money NIFTY and SENSEX CALL entries. Exits are unaffected."""
from __future__ import annotations

import math
from typing import Any


def get_settings():
    # Resolve the current config module, which tests or reloads may replace.
    from app.config import get_settings as current_settings

    return current_settings()


REASON = "otm_call_blocked"


def _val(v: Any) -> str:
    return str(getattr(v, "value", v) or "").upper()


def otm_call_blocked(symbol: Any, side: Any, strike: Any, snap: Any, settings: Any = None) -> tuple[bool, str]:
    s = settings if settings is not None else get_settings()
    if getattr(s, "otm_call_block_enabled", True) is not True:
        return False, ""
    sym = _val(symbol or getattr(snap, "symbol", ""))
    if sym not in ("NIFTY", "SENSEX") or _val(side) not in ("CALL", "CE"):
        return False, ""
    if snap is None:
        return False, ""
    try:
        spot = float(getattr(snap, "spot", 0) or 0)
        k = float(strike or 0)
        if not math.isfinite(spot) or not math.isfinite(k) or spot <= 0 or k <= 0:
            return False, ""
        from app.engines.moneyness import classify_moneyness
        from app.models.schemas import Side

        atm = float(getattr(snap, "atmStrike", 0) or 0)
        money = classify_moneyness(Side.CALL, k, spot, symbol=sym, atm=atm if atm > 0 else None)
        return (True, REASON) if money == "OTM" else (False, "")
    except (TypeError, ValueError):
        return False, ""
