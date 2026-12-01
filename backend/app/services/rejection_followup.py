"""Post-hoc +15 / +30 minute premium follow-ups for every funnel rejection.

Built once per session at finalize from data already on disk (funnel events + the
WS-fed premium tape).  It makes **no broker / Upstox calls**, so it is safe for
low-rate-limit API users.  Output rows go to ``rejection_followups.jsonl`` inside the
daily radar archive, where replays and the funnel RCA can read them.
"""

from __future__ import annotations

import bisect
import json
from collections import defaultdict
from datetime import datetime, timedelta
from typing import Any, Iterable, Mapping

REJECTION_EVENTS = ("ORDER_REJECTED", "ENTRY_ABORTED")
REJECTION_STAGES = ("SELECTOR_GATE", "GATE_BLOCK", "preorder")
DEFAULT_HORIZONS_MIN = (15, 30)
DEDUPE_SECONDS = 300


def _ts(raw: Any) -> datetime | None:
    try:
        return datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None


def iter_jsonl(path: Any) -> Iterable[dict[str, Any]]:
    """Stream a JSONL file without loading it whole (premium tape is ~100s of MB)."""
    with open(path, "r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                yield json.loads(line)
            except ValueError:
                continue


def is_rejection_row(row: Mapping[str, Any]) -> bool:
    event = str(row.get("event") or "").upper()
    if event in REJECTION_EVENTS:
        return True
    return event == "GATED" and str(row.get("stage") or "") in REJECTION_STAGES


def _dedupe(rows: Iterable[Mapping[str, Any]], seconds: int) -> list[dict[str, Any]]:
    last: dict[tuple[str, str], datetime] = {}
    out: list[dict[str, Any]] = []
    for row in rows:
        if not is_rejection_row(row):
            continue
        key = str(row.get("key") or "")
        if not key or key == "SESSION":
            continue
        t = _ts(row.get("ts"))
        if t is None:
            continue
        sig = (key, str(row.get("reason") or ""))
        prev = last.get(sig)
        if prev is not None and (t - prev).total_seconds() < seconds:
            continue
        last[sig] = t
        out.append({**dict(row), "_t": t})
    return out


def _series_from_tape(
    tape: Iterable[Mapping[str, Any]], keys: set[str],
) -> dict[str, tuple[list[datetime], list[float]]]:
    acc: dict[str, list[tuple[datetime, float]]] = defaultdict(list)
    for batch in tape:
        t = _ts(batch.get("ts"))
        if t is None:
            continue
        for c in batch.get("contracts") or []:
            k = c.get("key")
            if k not in keys:
                continue
            try:
                p = float(c.get("premium") or c.get("ltp") or 0)
            except (TypeError, ValueError):
                continue
            if p > 0:
                acc[k].append((t, p))
    out = {}
    for k, pts in acc.items():
        pts.sort(key=lambda x: x[0])
        out[k] = ([p[0] for p in pts], [p[1] for p in pts])
    return out


def _at(series: tuple[list[datetime], list[float]], t: datetime, tol_s: float = 90.0) -> float | None:
    times, vals = series
    if not times:
        return None
    i = bisect.bisect_left(times, t)
    best = None
    for j in (i - 1, i):
        if 0 <= j < len(times):
            gap = abs((times[j] - t).total_seconds())
            if gap <= tol_s and (best is None or gap < best[0]):
                best = (gap, vals[j])
    return best[1] if best else None


def _pct(a: float | None, b: float | None) -> float | None:
    if not a or b is None:
        return None
    return round((b / a - 1.0) * 100.0, 2)


def build_rejection_followups(
    funnel_rows: Iterable[Mapping[str, Any]],
    tape: Iterable[Mapping[str, Any]],
    *,
    horizons_min: tuple[int, ...] = DEFAULT_HORIZONS_MIN,
    dedupe_seconds: int = DEDUPE_SECONDS,
    winner_move_pct: float = 20.0,
) -> list[dict[str, Any]]:
    rows = _dedupe(funnel_rows, dedupe_seconds)
    keys = {str(r.get("key")) for r in rows}
    series = _series_from_tape(tape, keys) if keys else {}
    out: list[dict[str, Any]] = []
    for r in rows:
        t = r.pop("_t")
        s = series.get(str(r.get("key")))
        rec: dict[str, Any] = {
            k: r.get(k)
            for k in ("ts", "key", "event", "stage", "reason", "symbol", "side", "strike")
        }
        for k, v in r.items():
            if k not in rec and k not in ("message",) and v is not None:
                rec[k] = v
        if s is None:
            rec["followupStatus"] = "no_tape"
            out.append(rec)
            continue
        p0 = _at(s, t)
        rec["premiumAtReject"] = p0
        # Tape-truth premium momentum at the reject (chronological, today only) — lets
        # replays compare the exec gate's broker-candle read with what really happened.
        for back in (3, 5):
            rec[f"tapeMom{back}mPct"] = _pct(_at(s, t - timedelta(minutes=back)), p0)
        times, vals = s
        horizon_max = max(horizons_min) if horizons_min else 30
        lo = bisect.bisect_left(times, t)
        hi = bisect.bisect_right(times, t + timedelta(minutes=horizon_max))
        window = vals[lo:hi]
        for h in horizons_min:
            ph = _at(s, t + timedelta(minutes=h))
            rec[f"premium{h}m"] = ph
            rec[f"move{h}mPct"] = _pct(p0, ph)
        if window:
            rec[f"max{horizon_max}m"] = max(window)
            rec[f"min{horizon_max}m"] = min(window)
            rec[f"maxMove{horizon_max}mPct"] = _pct(p0, max(window))
            rec[f"minMove{horizon_max}mPct"] = _pct(p0, min(window))
        mx = rec.get(f"maxMove{horizon_max}mPct")
        mn = rec.get(f"minMove{horizon_max}mPct")
        if p0 is None or mx is None:
            rec["followupStatus"] = "partial"
        else:
            rec["followupStatus"] = "ok"
            if mx >= winner_move_pct and (mn is None or mn > -10.0):
                rec["hindsight"] = "blocked_runner"
            elif mn is not None and mn <= -10.0 and mx < 10.0:
                rec["hindsight"] = "block_saved_loss"
            else:
                rec["hindsight"] = "mixed"
        out.append(rec)
    return out


def followups_jsonl(rows: list[dict[str, Any]]) -> str:
    return "".join(json.dumps(r, default=str, separators=(",", ":")) + "\n" for r in rows)
