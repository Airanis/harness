"""Conversations before background work. A local model usually serves one generation at a time: a scheduled task or
an agent step running when someone asks something made them wait until it ended. Here a background request (its
provenance is in [chat] background, default scheduler and agent) waits, before each call to the model, until no
conversation is being answered and none was for `calm` seconds (the tool rounds of one answer follow each other
within seconds). A conversation never waits for background work that has not started yet.
"""
from __future__ import annotations

import asyncio
import time
from contextlib import asynccontextmanager


class Priority:
    def __init__(self, calm: float = 20.0, background: tuple[str, ...] = ("scheduler", "agent"), max_wait: float = 1800):
        self.calm, self.background, self.max_wait = calm, set(background), max_wait
        self.active = 0
        self.last = 0.0

    def is_background(self, provenance: str) -> bool:
        return provenance in self.background

    @asynccontextmanager
    async def interactive(self):
        self.active += 1
        try:
            yield
        finally:
            self.active -= 1
            self.last = time.monotonic()

    async def wait(self) -> None:
        """Until conversations are quiet (at most max_wait: background work is never starved for ever)."""
        start = time.monotonic()
        while time.monotonic() - start < self.max_wait:
            quiet = time.monotonic() - self.last
            if self.active == 0 and quiet >= self.calm:
                return
            await asyncio.sleep(max(1.0, min(5.0, self.calm - quiet)) if self.active == 0 else 2.0)
