"""Shadow-run context — lets a research scan re-run live selector code without touching live state.

Inside ``shadow_run(...)``:

* ``quiet()`` is True — funnel gate rows, selector-drop rows and steady-climb chase grants are
  not written, so the live funnel and the live waiver memory are exactly what they would have
  been without the shadow scan;
* ``chase_bypass(reason)`` returns True for the chase gates named by the run and records the
  bypass, so the scan can tell which pick only exists because a chase gate was skipped;
* ``side_pause_ignored()`` is True when the run asked for it — the selector then also ranks a
  side paused by ``entry_sides_csv``. Only the selector's own drop reads this; the pause checks
  before an order do not.

Outside a shadow run all are False and nothing changes. Context variables are per task/thread,
so a shadow scan never leaks into a concurrent live evaluation.
"""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from typing import Iterable, Iterator, Optional

_quiet: ContextVar[bool] = ContextVar("nq_shadow_quiet", default=False)
_bypass: ContextVar[Optional[frozenset[str]]] = ContextVar("nq_shadow_chase_bypass", default=None)
_bypassed: ContextVar[Optional[list[tuple[str, str]]]] = ContextVar("nq_shadow_bypassed", default=None)
_ignore_side_pause: ContextVar[bool] = ContextVar("nq_shadow_ignore_side_pause", default=False)


def quiet() -> bool:
    return bool(_quiet.get())


def side_pause_ignored() -> bool:
    return quiet() and bool(_ignore_side_pause.get())


def chase_bypass(reason: str, key: str = "") -> bool:
    """True when a shadow run asked to skip this chase gate (and records it)."""
    allowed = _bypass.get()
    if not allowed or reason not in allowed:
        return False
    sink = _bypassed.get()
    if sink is not None:
        sink.append((str(key or ""), reason))
    return True


@contextmanager
def shadow_run(
    chase_bypass_reasons: Iterable[str] = (), *, ignore_side_pause: bool = False,
) -> Iterator[list[tuple[str, str]]]:
    """Quiet shadow scope; yields the list of (key, reason) chase bypasses taken inside it."""
    sink: list[tuple[str, str]] = []
    t_quiet = _quiet.set(True)
    t_bypass = _bypass.set(frozenset(chase_bypass_reasons) or None)
    t_sink = _bypassed.set(sink)
    t_pause = _ignore_side_pause.set(ignore_side_pause)
    try:
        yield sink
    finally:
        _ignore_side_pause.reset(t_pause)
        _bypassed.reset(t_sink)
        _bypass.reset(t_bypass)
        _quiet.reset(t_quiet)
