"""What the four read tools need from a data source. `live` and `index` implement it."""

from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, field
from typing import Literal, Protocol

from tg_folder.domains.entities.telegram import ChatInfo, Gap, Message, Peer, PeerSlice
from tg_folder.domains.services.policy import Scope
from tg_folder.domains.services.text_query import Query


@dataclass(slots=True)
class ContextSlice:
    info: ChatInfo
    anchor: Message
    older: list[Message]  # nearest first
    newer: list[Message]  # nearest first
    as_of: int | None
    gaps: list[Gap] = field(default_factory=list)


class IView(Protocol):
    """A verified folder state for one tool call.

    Peers passed in are always members of `scope`. Results contain only admitted messages, already
    checked against the requested chat, window and query. Every requested peer gets a slice; a chat
    that could not be read gets an empty slice with a Gap. Gap reasons: `history_gap`, `stale`,
    `limit`, `rate_limited`, `timeout`, `budget`, `chat_unavailable`, `network`.

    A slice whose chat has more matching messages than it returns carries a `limit` Gap. Its
    `since` is the date of the newest omitted message plus one second, so that a second call with
    `until = since` loses nothing.
    """

    scope: Scope
    checked_at: int  # unix time of the last successful folder check
    # Start of the history this backend can hold, or None when unlimited.
    history_start: int | None

    async def titles(self, peers: tuple[Peer, ...]) -> dict[Peer, ChatInfo]:
        """Readable chats only. A missing key means the chat is unavailable."""
        ...

    async def recent(
        self, peers: tuple[Peer, ...], since: int, until: int, limit: int
    ) -> list[PeerSlice]:
        """Up to `limit` newest messages of each chat with `since <= date < until`."""
        ...

    async def search(
        self, peers: tuple[Peer, ...], query: Query, since: int, until: int, limit: int
    ) -> list[PeerSlice]:
        """Up to `limit` matches of each chat: `query.exact` ones first, then the newest.

        The order is applied to a bounded number of the newest candidates.
        """
        ...

    async def context(self, peer: Peer, message_id: int, before: int, after: int) -> ContextSlice:
        """Raises ToolError("not_available") without an anchor. Neighbours share its topic."""
        ...

    async def confirm(self) -> None:
        """Called right before output. Re-verifies the folder when the check is over 15 s old."""
        ...


class IBackend(Protocol):
    mode: Literal["live", "indexed"]
    engine: Literal["telegram", "fts5"]
    synthetic: bool

    def view(self) -> AbstractAsyncContextManager[IView]:
        """Verify access and open a view. Raises ToolError when the scope is not proven."""
        ...

    async def close(self) -> None: ...
