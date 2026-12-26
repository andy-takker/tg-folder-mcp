"""What the collector needs from the index."""

from collections.abc import Collection, Iterable, Mapping
from typing import Protocol

from tg_folder.domains.entities.index import Applied, HistoryGap
from tg_folder.domains.entities.telegram import ChatInfo, Peer, RawMessage
from tg_folder.domains.interfaces.source import IAccessIndex, Page


class IIndexWriter(IAccessIndex, Protocol):
    folder: frozenset[Peer] | None  # as last verified through `restrict`
    deleted: int

    def deny(self, peers: Collection[Peer]) -> None: ...

    def apply_scope(self, peers: Collection[Peer], checked_at: int) -> None: ...

    def apply_chats(self, infos: Mapping[Peer, ChatInfo], checked_at: int) -> None: ...

    def open_chats(self) -> list[Peer]: ...

    def unfinished_chats(self) -> list[Peer]: ...

    def next_gap(self, peer: Peer) -> HistoryGap | None: ...

    def store_page(
        self, chat: ChatInfo, page: Page, asked_at: int, gap: HistoryGap | None = None
    ) -> Applied: ...

    def store_exact(
        self, chat: ChatInfo, answer: Mapping[int, RawMessage | None], asked_at: int
    ) -> Applied: ...

    def oldest_checked(
        self, peers: Iterable[ChatInfo], before: int, unanswered: Mapping[Peer, int]
    ) -> tuple[int, ChatInfo, list[int]] | None: ...

    def pending(self) -> int: ...

    def erase_step(self) -> bool: ...
