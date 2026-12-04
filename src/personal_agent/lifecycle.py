"""Background lifetime: stop the server once nothing needs it, and keep Windows awake while agents work.

Closing the app window leaves the server running so agents can finish. Once no window is connected,
no agent work (chat turn, task, review, UI build) is running, and no request has arrived for
`idle_shutdown_minutes`, the server stops itself; opening the app again starts a fresh one.

While agent work is running, the server also asks Windows not to go to sleep on its own (idle sleep).
Closing the lid or choosing Sleep still sleeps; that is a power setting, not something a program
should override.
"""

from __future__ import annotations

import asyncio
import ctypes
import logging
import os
import time
from collections.abc import Awaitable, Callable

CHECK_INTERVAL_S = 15

log = logging.getLogger(__name__)

# SetThreadExecutionState flags (winbase.h).
ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001


class KeepAwake:
    """Holds off idle sleep while `set(True)`; a no-op outside Windows.

    The request belongs to the calling thread, so always call from the same thread (the event loop's).
    """

    def __init__(self) -> None:
        self.active = False
        self._kernel32 = ctypes.windll.kernel32 if os.name == "nt" else None

    def set(self, active: bool) -> None:
        if active == self.active:
            return
        self.active = active
        if self._kernel32:
            flags = ES_CONTINUOUS | ES_SYSTEM_REQUIRED if active else ES_CONTINUOUS
            self._kernel32.SetThreadExecutionState(flags)


class IdleTracker:
    """Decides when the server has been unused long enough to stop. `now` is injectable for tests."""

    def __init__(self, timeout_s: float, now: Callable[[], float] = time.monotonic) -> None:
        self.timeout_s = timeout_s
        self._now = now
        self.last_used = now()

    def touch(self) -> None:
        """Something used the server (a request, a connected window, running work)."""
        self.last_used = self._now()

    def check(self, in_use: bool) -> bool:
        """Record the current state; True once the server has gone unused for the whole timeout."""
        if in_use:
            self.touch()
            return False
        return self.timeout_s > 0 and self._now() - self.last_used >= self.timeout_s


async def run(
    tracker: IdleTracker | None,
    keep_awake: KeepAwake | None,
    working: Callable[[], bool],
    connected: Callable[[], bool],
    stop: Callable[[], Awaitable[None]],
) -> None:
    """Every few seconds: hold off sleep while `working()`, and `stop()` once idle for the timeout."""
    try:
        while True:
            busy = working()
            if keep_awake:
                keep_awake.set(busy)
            if tracker and tracker.check(busy or connected()):
                log.info("Idle with no window open; stopping the server")
                if keep_awake:
                    keep_awake.set(False)
                await stop()
                return
            await asyncio.sleep(CHECK_INTERVAL_S)
    finally:
        if keep_awake:
            keep_awake.set(False)
