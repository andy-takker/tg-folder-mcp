"""The Telegram side as seen by the rest of the package.

Implementations: `telethon_source.TelethonSource` and the synthetic one in `tests/support`.
"""

import asyncio
import contextvars
import math
import time
from collections.abc import AsyncGenerator, Awaitable, Callable, Collection, Sequence
from dataclasses import dataclass
from typing import Protocol

from .errors import BudgetExceeded, FloodWait
from .model import ChatInfo, Folder, Peer, RawMedia, RawMessage

BLOCK = 512 * 1024


@dataclass(slots=True)
class Page:
    """Messages of one chat, newest first, as Telegram returned them.

    A short page proves nothing by itself: the server may drop rows. `ended` is set only when
    Telegram's answer proves that no older message (for `search`, no older match) exists.
    """

    messages: list[RawMessage]
    chat: ChatInfo | None = None
    ended: bool = False


class AccessIndex(Protocol):
    """Where a confirmed loss of access is recorded at once, whoever discovered it."""

    @property
    def revision(self) -> int:
        """Grows with every recorded loss. An answer requested under an older one is void."""
        ...

    def restrict(self, scope: Collection[Peer]) -> None:
        """The folder was just verified: every stored chat outside `scope` becomes unreadable."""
        ...

    def revoke(self, peer: Peer) -> None:
        """One chat of the scope is gone or protected."""
        ...

    def close_index(self, reason: str) -> None:
        """The account, session or folder is lost. `reason` is an error code."""
        ...


class Source(Protocol):
    gate: RpcGate

    async def account_id(self) -> int:
        """Connect if needed and return the numeric user ID confirmed by Telegram."""
        ...

    async def folder(self, folder_id: int) -> Folder | None: ...

    async def folders(self) -> list[Folder]:
        """All user-defined folders. Used only by interactive `init`."""
        ...

    async def chats(self, peers: Sequence[Peer]) -> dict[Peer, ChatInfo]:
        """Info for readable chats. A missing key means access is confirmed lost.

        For a private chat `noforwards` is not known here: only `Page.chat` and the messages
        themselves carry a value checked in the same request.
        """
        ...

    async def history(
        self, peer: Peer, *, limit: int, before_id: int = 0, until: int | None = None
    ) -> Page:
        """Newest messages with `id < before_id` (if set), up to about `until`.

        Dates are matched loosely here and in `search`: callers check the window themselves.
        """
        ...

    async def around(self, peer: Peer, message_id: int, *, older: int, newer: int) -> Page:
        """The message plus up to `older`/`newer` neighbours by ID."""
        ...

    async def search(
        self, peer: Peer, query: str, *, since: int, until: int, limit: int
    ) -> Page: ...

    async def get(self, peer: Peer, ids: Sequence[int]) -> dict[int, RawMessage | None]:
        """Exact messages. None is a confirmed deletion; an absent key is unknown.

        Raises PeerGone also when the answer proves that the whole chat is protected.
        """
        ...

    def download(self, media: RawMedia, variant: str, offset: int) -> AsyncGenerator[bytes]:
        """Yield consecutive blocks of `BLOCK` bytes from a `BLOCK`-aligned offset.

        Only the last block may be shorter. Raises FileReferenceExpired when the message must be
        fetched again.
        """
        ...

    async def close(self) -> None: ...


@dataclass(slots=True)
class Budget:
    """Limits of one tool call."""

    requests: int = 16
    spent: int = 0

    def spend(self, count: int = 1) -> None:
        if self.spent + count > self.requests:
            raise BudgetExceeded
        self.spent += count


current_budget: contextvars.ContextVar[Budget | None] = contextvars.ContextVar(
    "tg_folder_budget", default=None
)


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
