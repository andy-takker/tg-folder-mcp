"""A broker inside the test process, connected to the Bot API stub."""

import asyncio
import contextlib
import secrets
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

from tg_folder.adapters import bot_api as api
from tg_folder.adapters.journal import Store
from tg_folder.domains.use_cases.ask_owner import Broker

from .bot_api import BotApiStub

A = "profile-a"
B = "profile-b"


class Bench:
    def __init__(self, state: Path, stub: BotApiStub) -> None:
        self.state = state
        self.stub = stub
        self.now = 1_800_000_000.0
        stub.clock = lambda: self.now
        self.slept: list[float] = []
        self.reports: list[str] = []
        self.broker: Broker

    async def _sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        await asyncio.sleep(0.005)

    @contextlib.asynccontextmanager
    async def run(self) -> AsyncIterator[Broker]:
        """Start a broker on the current state. Leaving the block is a clean stop."""
        store = Store(self.state)
        store._db.execute("PRAGMA busy_timeout = 1")
        binding = store.binding()
        assert binding is not None
        async with api.BotApi(self.stub.token, base_url=self.stub.url) as client:
            self.broker = Broker(
                client,
                store,
                binding,
                report=lambda event, **fields: self.reports.append(f"{event} {fields}"),
                clock=lambda: self.now,
                sleep=self._sleep,
            )
            with contextlib.suppress(api.ApiError):
                await self.broker.check()
            task = asyncio.create_task(self.broker.run())
            try:
                yield self.broker
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                await self.broker.close()
                store.close()

    async def ask(
        self,
        question: str = "Retry idempotent calls only?",
        options: list[str] | None = None,
        *,
        profile: str = A,
        op_id: str | None = None,
        label: str = "demo",
    ) -> dict[str, Any]:
        args: dict[str, Any] = {
            "op_id": op_id or secrets.token_hex(16),
            "label": label,
            "question": question,
        }
        if options is not None:
            args["options"] = options
        return await self.broker.handle("ask", args, profile)

    async def notify(self, text: str, *, op_id: str | None = None) -> dict[str, Any]:
        args = {"op_id": op_id or secrets.token_hex(16), "label": "demo", "text": text}
        return await self.broker.handle("notify", args, A)

    async def wait(
        self, asked: dict[str, Any], wait_s: float = 5, *, profile: str = A
    ) -> dict[str, Any]:
        return await self.broker.wait(profile, asked["request_id"], wait_s)

    async def reported(self, code: str) -> None:
        async with asyncio.timeout(5):
            while not any(code in line for line in self.reports):
                await asyncio.sleep(0.001)

    async def processed(self, update_id: int) -> None:
        await asyncio.to_thread(self.stub.wait_confirmed, update_id)
