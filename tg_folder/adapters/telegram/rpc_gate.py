"""One gate for every request of a Telegram session."""

import asyncio
import math
import time
from collections.abc import Awaitable, Callable

from tg_folder.domains.entities.errors import FloodWait
from tg_folder.domains.interfaces.source import current_budget


class RpcGate:
    """Concurrency, the per-call budget and one flood pause for the whole session."""

    def __init__(
        self, *, concurrency: int = 2, monotonic: Callable[[], float] = time.monotonic
    ) -> None:
        self._slots = asyncio.Semaphore(concurrency)
        self._monotonic = monotonic
        self._paused_until = 0.0
        self.requests = 0  # application-level requests since start, for measurements

    def check_pause(self) -> None:
        left = self._paused_until - self._monotonic()
        if left > 0:
            raise FloodWait(math.ceil(left))

    def pause(self, seconds: int) -> None:
        self._paused_until = max(self._paused_until, self._monotonic() + seconds)

    async def call[T](self, request: Callable[[], Awaitable[T]], *, cost: int = 1) -> T:
        """Run one RPC, or `cost` of them sent together. None is sent during a flood pause."""
        budget = current_budget.get()
        self.check_pause()
        if budget is not None:
            budget.spend(cost)
        async with self._slots:
            self.check_pause()
            self.requests += cost
            try:
                return await request()
            except FloodWait as exc:
                self.pause(exc.seconds)
                raise
