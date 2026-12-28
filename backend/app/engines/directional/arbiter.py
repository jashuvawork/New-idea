"""Direction arbitration (doc 2: direction_arbiter; doc 7).

Per index and batch, the best CE candidate and the best PE candidate (each already passed its
own detector) are resolved against the current direction state:

  both strong and within ``conflict_margin`` points  -> wait (conflicting)
  one clearly higher                                  -> that side
  only one                                            -> that side
  none                                                -> wait; "prepare <side>" when the index
                                                         is developing that side's way
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

from app.engines.directional import direction as dr
from app.engines.directional.detector import DirectionalSignal
from app.engines.directional.params import DirectionalParams


@dataclass
class Decision:
    action: str                       # "CALL" | "PUT" | "wait"
    reason: str
    signal: Optional[DirectionalSignal] = None


def _best(cands: list[DirectionalSignal]) -> Optional[DirectionalSignal]:
    if not cands:
        return None
    # Highest confidence; on a tie the strike nearest the money (owner: best pick, nearest ATM).
    return sorted(cands, key=lambda c: (-round(c.confidence, 6), abs(c.otm_steps), c.key))[0]


def resolve(
    state: str,
    ce: list[DirectionalSignal],
    pe: list[DirectionalSignal],
    p: DirectionalParams,
) -> Decision:
    c, q = _best(ce), _best(pe)
    if c is None and q is None:
        for side in ("CALL", "PUT"):
            if dr.is_with(state, side):
                return Decision("wait", f"prepare_{'ce' if side == 'CALL' else 'pe'}")
        return Decision("wait", "no_candidate")
    if c is not None and q is not None:
        if abs(c.confidence - q.confidence) < p.conflict_margin:
            return Decision("wait", "conflicting", None)
        win = c if c.confidence > q.confidence else q
        return Decision(win.side, "higher_score", win)
    win = c or q
    return Decision(win.side, "only_side", win)
