"""Funnel rejection context: exemption flags and pad/base values (no I/O)."""

from __future__ import annotations

from typing import Any, Optional


_EXEMPTION_EXTRA_KEYS = (
    "niftyExpiry1mFadeRelief",
    "counterDayFadeWaiverSuppress",
    "fallingPremiumExecFillGuard",
)


def exec_reject_exemption_fields(chart_meta: Optional[dict]) -> dict[str, Any]:
    """Which falling-premium exemptions were active/inactive at an exec-chart reject."""
    if not isinstance(chart_meta, dict):
        return {}
    active: list[str] = []
    inactive: list[str] = []
    for key, value in chart_meta.items():
        if not (key.endswith("Bypass") or key in _EXEMPTION_EXTRA_KEYS):
            continue
        if isinstance(value, bool):
            (active if value else inactive).append(key)
        elif key in _EXEMPTION_EXTRA_KEYS and value:
            active.append(key)
    out: dict[str, Any] = {
        "exemptionsActive": sorted(active),
        "exemptionsInactive": sorted(inactive),
    }
    prem = chart_meta.get("premiumChart") or {}
    if isinstance(prem, dict) and prem.get("lastPremium") is not None:
        out["execLastPremium"] = prem.get("lastPremium")
    return out


_REJECT_CONTEXT_KEYS = (
    "premium",
    "tier",
    "momentType",
    "localBaseMovePct",
    "ictBaseRelativeMovePct",
    "ictBasePremium",
    "ictBaseArmedAt",
    "dailyMovePct",
    "offLowMovePct",
    "velocity3s",
    "velocity9s",
    "explosionScore",
)


def reject_context_fields(alert: Optional[dict]) -> dict[str, Any]:
    """Compact pad/base context for a funnel rejection row (no broker calls)."""
    if not isinstance(alert, dict):
        return {}
    ctx = {k: alert.get(k) for k in _REJECT_CONTEXT_KEYS if alert.get(k) is not None}
    return {"rejectContext": ctx} if ctx else {}


def compact_gate_meta(meta: Any, *, max_keys: int = 30) -> dict[str, Any]:
    """Scalar top-level values of a pre-order / order-time gate's meta (for funnel rows)."""
    if not isinstance(meta, dict):
        return {}
    out: dict[str, Any] = {}
    for key, value in meta.items():
        if len(out) >= max_keys:
            break
        if isinstance(value, bool) or isinstance(value, (int, float)):
            out[key] = value
        elif isinstance(value, str) and len(value) <= 80:
            out[key] = value
    return out
