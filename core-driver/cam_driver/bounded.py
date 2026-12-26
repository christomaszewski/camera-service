"""Calls that must not hold up a stop.

A disk or network mount that stops answering blocks its caller inside the kernel, and nothing can
cancel that. The only way to keep a deadline is to make the call on another thread and stop waiting
for it. The thread stays behind until the call returns; `overdue()` names the ones that have not, so
the process can leave without waiting for them (main.py).
"""
from __future__ import annotations

import logging
import threading
import time
from typing import Callable

log = logging.getLogger(__name__)

_overdue: list = []


class Call:
    """`fn()` on its own thread. wait() is the only thing that waits for it."""

    def __init__(self, fn: Callable, what: str):
        self.what = what
        self.result = None
        self.error = None
        self._fn = fn
        self._done = threading.Event()
        threading.Thread(target=self._run, name=what, daemon=True).start()

    def _run(self) -> None:
        try:
            self.result = self._fn()
        except Exception as e:   # noqa: BLE001 -- handed to whoever waits
            self.error = e
        finally:
            self._done.set()

    @property
    def running(self) -> bool:
        return not self._done.is_set()

    def wait(self, timeout_s: float) -> bool:
        """True once it returned; raises what it raised. False: still running, now listed as overdue."""
        if not self._done.wait(max(0.0, timeout_s)):
            if self not in _overdue:
                _overdue.append(self)
            return False
        if self.error is not None:
            raise self.error
        return True


def run(fn: Callable, timeout_s: float, what: str) -> bool:
    """fn(), given up on after timeout_s. False when it did not return in time."""
    started = time.monotonic()
    if Call(fn, what).wait(timeout_s):
        return True
    log.error("%s did not return within %.0fs; going on without it", what, time.monotonic() - started)
    return False


def overdue(until: float = 0.0) -> list:
    """What was given up on and still has not returned, waiting for it until time.monotonic() == until."""
    for c in _overdue:
        c._done.wait(max(0.0, until - time.monotonic()))
    return [c.what for c in _overdue if c.running]
