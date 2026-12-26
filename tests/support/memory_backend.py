"""`Backend` directly over the synthetic World, plus a stdio server for client tests.

python -m tests.support.memory_backend serves the fixture with a fake bot whose `wait` really waits.
"""

import asyncio
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any, Literal

from tg_folder.domains.entities.errors import ToolError
from tg_folder.domains.entities.telegram import ChatInfo, Gap, Message, Peer, PeerSlice
from tg_folder.domains.interfaces.backend import ContextSlice, IView
from tg_folder.domains.services.policy import Scope, admit, compute_scope
from tg_folder.domains.services.text_query import Query

from .world import World, load_world


@dataclass
class MemoryBackend:
    world: World
    mode: Literal["live", "indexed"] = "live"
    engine: Literal["telegram", "fts5"] = "telegram"
    synthetic: bool = False
    media: bool = False
    history_start: int | None = None
    gaps: dict[Peer, Gap] = field(default_factory=dict)  # the chat is read, with this gap
    unread: dict[Peer, str] = field(default_factory=dict)  # the chat could not be read
    never_loaded: set[Peer] = field(default_factory=set)
    answer: list[PeerSlice] | None = None  # returned by `recent` as it is
    on_confirm: Callable[[], None] | None = None
    requests: list[tuple[str, tuple[Peer, ...]]] = field(default_factory=list)

    def scope(self) -> Scope:
        return compute_scope(
            self.world.folders.get(7), folder_id=7, self_id=self.world.account, profile_id="memory"
        )

    @asynccontextmanager
    async def view(self) -> AsyncIterator[IView]:
        yield _MemoryView(self)

    async def close(self) -> None: ...


class _MemoryView:
    def __init__(self, backend: MemoryBackend) -> None:
        self._backend = backend
        self._world = backend.world
        self.scope = backend.scope()
        self.checked_at = int(backend.world.now)
        self.history_start = backend.history_start

    def _admitted(self, peer: Peer) -> list[Message]:
        """Newest first."""
        chat = self._world.chats[peer]
        rows = self._world.messages.get(peer, {}).values()
        found = [m for raw in rows if (m := admit(raw, chat, media=self._backend.media))]
        return sorted(found, key=lambda m: (m.date, m.id), reverse=True)

    async def titles(self, peers: tuple[Peer, ...]) -> dict[Peer, ChatInfo]:
        self._backend.requests.append(("titles", peers))
        hidden = self._world.gone | self._backend.unread.keys()
        return {peer: self._world.chats[peer] for peer in peers if peer not in hidden}

    def _slices(
        self,
        peers: tuple[Peer, ...],
        limit: int,
        accept: Callable[[Message], bool],
        first: Callable[[Message], bool] = lambda _: False,
    ) -> list[PeerSlice]:
        slices = []
        for peer in peers:
            if reason := self._backend.unread.get(peer):
                slices.append(PeerSlice(peer, [], None, [Gap(peer, reason)]))
                continue
            gaps = [gap] if (gap := self._backend.gaps.get(peer)) else []
            found = [m for m in self._admitted(peer) if accept(m)]
            found.sort(key=lambda m: not first(m))
            if omitted := found[limit:]:
                gaps.append(Gap(peer, "limit", max(m.date for m in omitted) + 1))
            as_of = None if peer in self._backend.never_loaded else self.checked_at
            slices.append(PeerSlice(peer, found[:limit], as_of, gaps, self._world.chats[peer]))
        return slices

    async def recent(
        self, peers: tuple[Peer, ...], since: int, until: int, limit: int
    ) -> list[PeerSlice]:
        self._backend.requests.append(("recent", peers))
        if self._backend.answer is not None:
            return self._backend.answer
        return self._slices(peers, limit, lambda m: since <= m.date < until)

    async def search(
        self, peers: tuple[Peer, ...], query: Query, since: int, until: int, limit: int
    ) -> list[PeerSlice]:
        self._backend.requests.append(("search", peers))
        return self._slices(
            peers,
            limit,
            lambda m: since <= m.date < until and query.find(m.text) is not None,
            lambda m: query.exact(m.text),
        )

    async def context(self, peer: Peer, message_id: int, before: int, after: int) -> ContextSlice:
        rows = self._admitted(peer)
        anchor = next((m for m in rows if m.id == message_id), None)
        if anchor is None:
            raise ToolError("not_available")
        same = [m for m in rows if m.topic_id == anchor.topic_id]
        older = [m for m in same if m.id < message_id][:before]
        newer = [m for m in reversed(same) if m.id > message_id][:after]
        return ContextSlice(self._world.chats[peer], anchor, older, newer, self.checked_at)

    async def confirm(self) -> None:
        if self._backend.on_confirm:
            self._backend.on_confirm()
            self.scope = self._backend.scope()


async def fake_bot(op: str, args: dict[str, Any]) -> dict[str, Any]:
    if op == "wait":
        await asyncio.sleep(args["wait_s"])
        return {"status": "pending", "request_id": args["request_id"], "expires_at": 1768500000}
    if op == "ask":
        return {"status": "pending", "request_id": args["op_id"], "expires_at": 1768500000}
    return {"status": "sent", "id": "n1"}


async def _main() -> None:
    import os

    from tg_folder.presentors.mcp.server import build_server, serve_stdio, silence_libraries

    silence_libraries()
    world = load_world()
    server = build_server(
        MemoryBackend(world), transfer=None, bot=fake_bot, clock=world.clock, bot_label="demo"
    )
    if await serve_stdio(server):
        os._exit(0)


if __name__ == "__main__":
    asyncio.run(_main())
