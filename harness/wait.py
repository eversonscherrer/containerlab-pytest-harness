"""Wait for a condition instead of sleeping a fixed time."""
from __future__ import annotations

import time
from typing import Callable, TypeVar

T = TypeVar("T")


class Timeout(AssertionError):
    pass


def wait_until(check: Callable[[], T], timeout: float, step: float = 1.0, what: str = "condition") -> float:
    """Call `check` until it returns something truthy. Returns the seconds it took.

    Exceptions inside `check` count as "not yet" (a router that is still booting may not answer).
    """
    t0 = time.monotonic()
    last_err = None
    while True:
        try:
            if check():
                return time.monotonic() - t0
        except Exception as e:  # noqa: BLE001 - booting nodes fail in many ways
            last_err = e
        if time.monotonic() - t0 > timeout:
            extra = f" (last error: {last_err})" if last_err else ""
            raise Timeout(f"{what} not reached after {timeout:.0f}s{extra}")
        time.sleep(step)
