"""Reads Telegram on demand. Nothing is kept between calls."""

import asyncio
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Literal

from tg_folder.domains.entities.errors import (
    AuthLost,
    BudgetExceeded,
    FloodWait,
    NetworkError,
    PeerGone,
    SourceError,
    ToolError,
    tool_error,
)
from tg_folder.domains.entities.profile import Profile
from tg_folder.domains.entities.telegram import ChatInfo, Gap, Message, Peer, PeerSlice, RawMessage
from tg_folder.domains.interfaces.backend import ContextSlice
from tg_folder.domains.interfaces.source import Budget, ISource, Page, current_budget
from tg_folder.domains.services.policy import Scope, admit, compute_scope
from tg_folder.domains.services.text_query import Query

REQUESTS = 16
CANDIDATES = 200
PAGE = 100
MIN_PAGE = 10  # a smaller page is not worth a request
DEADLINE = 12.0
RECHECK_AFTER = 15.0
RECHECK_TIMEOUT = 5.0
NEAR = 20
FORUM_OLDER, FORUM_NEWER = 50, 49  # one full page with the anchor

# (peer, size, before_id, until) -> page; history uses the ID and search uses the date.
type Load = Callable[[Peer, int, int, int], Awaitable[Page]]
type Failure = SourceError | TimeoutError


class _Candidates:
    """Messages one call may examine: an equal share per chat, then whatever was not used."""

    def __init__(self, chats: int) -> None:
        self.share = min(PAGE, max(1, CANDIDATES // max(1, chats)))
        self.left = CANDIDATES - self.share * chats

    def take(self) -> int:
        size = min(PAGE, self.left)
        if size < MIN_PAGE:
            return 0
        self.left -= size
        return size


class LiveView:
    history_start: int | None = None

    def __init__(self, backend: LiveBackend) -> None:
        self._source = backend.source
        self._profile = backend.profile
        self._media = backend.include_media
        self._clock = backend.clock
        self._monotonic = backend.monotonic
        self._deadline = self._monotonic() + DEADLINE
        self.scope: Scope
        self.checked_at: int
        self._checked: float

    async def verify(self, timeout: float) -> None:
        """Read the folder. Without a fresh answer nothing may be shown."""
        started, moment = self._monotonic(), int(self._clock())
        try:
            async with asyncio.timeout(timeout):
                account = await self._source.account_id()
                if account != self._profile.account_id:
                    raise ToolError("auth_required", "The session belongs to another account.")
                folder = await self._source.folder(self._profile.folder_id)
        except NetworkError, TimeoutError:
            raise ToolError("scope_unverified") from None
        except SourceError as exc:
            raise tool_error(exc) from None
        self.scope = compute_scope(
            folder,
            folder_id=self._profile.folder_id,
            self_id=account,
            profile_id=self._profile.profile_id,
            excluded=self._profile.excluded,
        )
        self.checked_at, self._checked = moment, started

    async def confirm(self) -> None:
        if self._monotonic() - self._checked <= RECHECK_AFTER:
            return
        digest = self.scope.digest
        # The check must not fail because the data requests used up the call budget.
        token = current_budget.set(Budget(REQUESTS))
        try:
            await self.verify(RECHECK_TIMEOUT)
        finally:
            current_budget.reset(token)
        if self.scope.digest != digest:
            raise ToolError("scope_changed")

    async def titles(self, peers: tuple[Peer, ...]) -> dict[Peer, ChatInfo]:
        infos = await self._single(self._source.chats(peers)) if peers else {}
        return {peer: info for peer, info in infos.items() if not info.noforwards}

    async def recent(
        self, peers: tuple[Peer, ...], since: int, until: int, limit: int
    ) -> list[PeerSlice]:
        def load(peer: Peer, size: int, before_id: int, _: int) -> Awaitable[Page]:
            return self._source.history(peer, limit=size, before_id=before_id, until=until)

        return await self._each(peers, load, since, until, limit, None)

    async def search(
        self, peers: tuple[Peer, ...], query: Query, since: int, until: int, limit: int
    ) -> list[PeerSlice]:
        def load(peer: Peer, size: int, _: int, upper: int) -> Awaitable[Page]:
            return self._source.search(peer, query.text, since=since, until=upper, limit=size)

        return await self._each(peers, load, since, until, limit, query)

    async def context(self, peer: Peer, message_id: int, before: int, after: int) -> ContextSlice:
        as_of = int(self._clock())
        older, newer = NEAR if before else 0, NEAR if after else 0
        found = await self._context(peer, message_id, before, after, older, newer, as_of)
        if found.info.forum and found.anchor.topic_id and found.gaps:
            # Neighbours of one topic are spread between messages of the others.
            older, newer = FORUM_OLDER if before else 0, FORUM_NEWER if after else 0
            found = await self._context(peer, message_id, before, after, older, newer, as_of)
        return found

    async def _context(
        self,
        peer: Peer,
        message_id: int,
        before: int,
        after: int,
        older: int,
        newer: int,
        as_of: int,
    ) -> ContextSlice:
        page = await self._single(self._source.around(peer, message_id, older=older, newer=newer))
        info = page.chat
        rows = self._admitted(peer, page)
        anchor = next((m for m in rows if m.id == message_id), None)
        if info is None or anchor is None:
            raise ToolError("not_available")
        if anchor.topic_id == 0:
            return ContextSlice(info, anchor, [], [], as_of, [Gap(peer, "history_gap")])
        same = sorted((m for m in rows if m.topic_id == anchor.topic_id), key=lambda m: m.id)
        above = [m for m in reversed(same) if m.id < message_id]
        below = [m for m in same if m.id > message_id]
        ids = [m.id for m in page.messages]
        cut = (len(above) < before and sum(i < message_id for i in ids) >= older) or (
            len(below) < after and sum(i > message_id for i in ids) >= newer
        )
        gaps = [Gap(peer, "limit")] if cut else []
        return ContextSlice(info, anchor, above[:before], below[:after], as_of, gaps)

    async def _single[T](self, request: Awaitable[T]) -> T:
        try:
            async with asyncio.timeout(self._left()):
                return await request
        except TimeoutError:
            raise ToolError("timeout") from None
        except SourceError as exc:
            raise tool_error(exc) from None

    async def _each(
        self,
        peers: tuple[Peer, ...],
        load: Load,
        since: int,
        until: int,
        limit: int,
        query: Query | None,
    ) -> list[PeerSlice]:
        """Read the chats side by side. The gate of the source limits real concurrency.

        Every chat pays for its first page before any answer arrives, so further pages use only
        what is left of the budget.
        """
        pool = _Candidates(len(peers))

        async def attempt(peer: Peer) -> PeerSlice | Failure:
            try:
                return await self._read(peer, load, pool, since, until, limit, query)
            except (SourceError, TimeoutError) as exc:
                return exc

        async with asyncio.TaskGroup() as group:
            tasks = [group.create_task(attempt(peer)) for peer in peers]
        results = [task.result() for task in tasks]
        _raise_if_useless(results)
        return [
            item
            if isinstance(item, PeerSlice)
            else PeerSlice(peer, [], None, [Gap(peer, _reason(item))])
            for peer, item in zip(peers, results, strict=True)
        ]

    async def _read(
        self,
        peer: Peer,
        load: Load,
        pool: _Candidates,
        since: int,
        until: int,
        limit: int,
        query: Query | None,
    ) -> PeerSlice:
        """Page back until the window is covered, a match is left over or the limits are reached."""
        as_of = int(self._clock())
        found: dict[int, Message] = {}
        info: ChatInfo | None = None
        size, lowest, upper = pool.share, 0, until
        stopped: str | None = None  # why messages before `upper` were not examined
        while True:
            try:
                async with asyncio.timeout(self._left()):
                    page = await load(peer, size, lowest, upper)
            except AuthLost, PeerGone:
                raise
            except (SourceError, TimeoutError) as exc:
                if not lowest:
                    raise
                stopped = _reason(exc)
                break
            if page.chat is not None and page.chat.noforwards:
                raise PeerGone
            info = page.chat or info
            pool.left += size - len(page.messages)
            for message in self._admitted(peer, page):
                if since <= message.date < until and (
                    query is None or query.find(message.text) is not None
                ):
                    found[message.id] = message
            own = [m for m in page.messages if m.peer == peer]
            position = lowest, upper
            if own:
                lowest = min(m.id for m in own)
                # Other messages of the same second may still be unseen.
                upper = min(upper, min(m.date for m in own) + 1)
            if page.ended or upper <= since:
                break
            if len(found) > limit or (lowest, upper) == position or not (size := pool.take()):
                stopped = "limit"
                break

        rows = sorted(
            found.values(),
            key=lambda m: (query is not None and query.exact(m.text), m.date, m.id),
            reverse=True,
        )
        edges = [m.date + 1 for m in rows[limit:]] + ([upper] if stopped else [])
        gaps = [Gap(peer, stopped or "limit", max(edges))] if edges else []
        return PeerSlice(peer, rows[:limit], as_of, gaps, info)

    def _admitted(self, peer: Peer, page: Page) -> list[Message]:
        chat = page.chat
        if chat is None or chat.peer != peer:
            return []

        def public(raw: RawMessage) -> Message | None:
            return admit(raw, chat, media=self._media)

        return [m for raw in page.messages if (m := public(raw)) is not None]

    def _left(self) -> float:
        return max(0.0, self._deadline - self._monotonic())


class LiveBackend:
    mode: Literal["live", "indexed"] = "live"
    engine: Literal["telegram", "fts5"] = "telegram"
    synthetic = False

    def __init__(
        self,
        source: ISource,
        profile: Profile,
        *,
        include_media: bool,
        clock: Callable[[], float],
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self.source = source
        self.profile = profile
        self.include_media = include_media
        self.clock = clock
        self.monotonic = monotonic

    @asynccontextmanager
    async def view(self) -> AsyncIterator[LiveView]:
        token = current_budget.set(Budget(REQUESTS))
        try:
            view = LiveView(self)
            await view.verify(DEADLINE)
            yield view
        finally:
            current_budget.reset(token)

    async def close(self) -> None:
        await self.source.close()


def _reason(failure: Failure) -> str:
    match failure:
        case TimeoutError():
            return "timeout"
        case FloodWait():
            return "rate_limited"
        case BudgetExceeded():
            return "budget"
        case PeerGone():
            return "chat_unavailable"
        case _:
            return "network"


def _raise_if_useless(results: list[PeerSlice | Failure]) -> None:
    """Fail when the session is lost or when no chat was read for a passing reason.

    A group of only unreadable chats is a valid empty result: an error would block the way to the
    groups behind it.
    """
    for item in results:
        if isinstance(item, AuthLost):
            raise tool_error(item)
    if any(isinstance(item, PeerSlice) for item in results):
        return
    passing = [item for item in results if not isinstance(item, (PeerSlice, PeerGone))]
    if not passing:
        return
    flood = next((item for item in passing if isinstance(item, FloodWait)), None)
    reason = flood or passing[0]
    raise ToolError("timeout") if isinstance(reason, TimeoutError) else tool_error(reason)
