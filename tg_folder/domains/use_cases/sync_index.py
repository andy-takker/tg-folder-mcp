"""The collector: the only process that reads Telegram for the index."""

import asyncio
import contextlib
import sqlite3
import time
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from tg_folder.domains.entities.errors import (
    AuthLost,
    FloodWait,
    NetworkError,
    PeerGone,
    ToolError,
)
from tg_folder.domains.entities.index import BATCH, HistoryGap
from tg_folder.domains.entities.profile import Profile
from tg_folder.domains.entities.telegram import ChatInfo, Peer
from tg_folder.domains.interfaces.index_writer import IIndexWriter
from tg_folder.domains.interfaces.source import ISource
from tg_folder.domains.services.policy import compute_scope

CHAT_LIMIT = 500  # new messages of one chat per cycle
CYCLE_LIMIT = 5000  # new messages per cycle
RECHECKS = 10  # requests per cycle for messages that were not checked for the longest time
# After a long pause many messages are hidden until they are checked again. The reader refuses 15
# minutes after the last check of access, so the checks must not delay the next cycle too much.
MAX_RECHECKS = 25
# Requests by message ID have a limit of their own: the real Telegram answered every fourth one in
# half a minute with a FloodWait of 25 seconds, while history was read every two seconds.
CHECK_PACE = 6  # intervals between two of them
OVERDUE = 12 * 3600
MAX_FAILURES = 3  # network failures in a row that end the cycle
MAX_CHECKS = 5  # attempts to verify access while other requests keep reporting its loss
FLOOD_WAITS = 120  # seconds one cycle may spend waiting as Telegram asked; then it ends


@dataclass(slots=True)
class Report:
    """Counts of one cycle. Safe to print."""

    chats: int = 0
    received: int = 0  # messages not seen before
    stored: int = 0
    deleted: int = 0
    failed: int = 0
    pending: int = 0
    waited: int = 0  # seconds of FloodWait


class _Pace:
    """When the next request of one kind may start. Nobody waits for them, and bursts cause
    FloodWait, so they are spread evenly."""

    def __init__(self, interval: float) -> None:
        self.interval = interval
        self.next = 0.0

    def due(self) -> bool:
        return self.next <= time.monotonic()


async def _turn(*paces: _Pace) -> None:
    """Wait for a start that suits all of them, and count it for each."""
    now = time.monotonic()
    start = max(now, *(pace.next for pace in paces))
    if start > now:
        await asyncio.sleep(start - now)
    for pace in paces:
        pace.next = start + pace.interval


async def erase(writer: IIndexWriter) -> None:
    """Erase what readers no longer see, leaving the event loop free between the steps."""
    while True:
        if not writer.erase_step():
            return
        await asyncio.sleep(0)


class Cycle:
    """One pass: verify access, close what was lost, then read history."""

    def __init__(
        self,
        source: ISource,
        profile: Profile,
        writer: IIndexWriter,
        clock: Callable[[], float],
        interval: float = 0.0,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._requests = _Pace(interval)
        self._checks = _Pace(interval * CHECK_PACE)
        self._rechecks = 0
        self._unanswered: dict[Peer, int] = {}
        self._sleep = sleep
        self._source = source
        self._profile = profile
        self._writer = writer
        self._clock = clock
        self._chats: dict[Peer, ChatInfo] = {}  # readable and not failed in this cycle
        self._received: dict[Peer, int] = {}
        self._failures_in_row = 0
        self.report = Report()

    async def run(self) -> None:
        started, deleted = self._now(), self._writer.deleted
        try:
            await self._verify()
            await erase(self._writer)
            for peer in self._writer.open_chats():
                await self._read_page(peer, None)
                await self._recheck_one(started)
            await self._fill_gaps(started)
            while await self._recheck(started):
                pass
        except AuthLost:
            self._writer.close_index("auth_required")
            raise
        finally:
            self.report.deleted = self._writer.deleted - deleted
            with contextlib.suppress(sqlite3.Error):
                self.report.pending = self._writer.pending()

    def _now(self) -> int:
        return int(self._clock())

    async def _verify(self) -> None:
        """Access first: nothing is loaded before the lost chats are gone from the index."""
        for _ in range(MAX_CHECKS):
            if await self._patiently(self._verified):
                return
        raise ToolError("scope_unverified", "Access kept changing during the check.")

    async def _verified(self) -> bool:
        """False when access was lost elsewhere meanwhile: these answers may be older than that."""
        writer, revision, checked_at = self._writer, self._writer.revision, self._now()
        writer.folder = None
        if await self._source.account_id() != self._profile.account_id:
            raise AuthLost
        folder = await self._source.folder(self._profile.folder_id)
        try:
            scope = compute_scope(
                folder,
                folder_id=self._profile.folder_id,
                self_id=self._profile.account_id,
                profile_id=self._profile.profile_id,
                excluded=self._profile.excluded,
            )
        except ToolError as exc:
            writer.close_index(exc.code)
            raise
        # What these answers deny is applied in any case, what they grant only when it is current.
        current = writer.revision == revision and (
            writer.folder is None or writer.folder.issuperset(scope.peers)
        )
        writer.restrict(scope.peers)
        if not current:
            return False
        revision = writer.revision
        writer.apply_scope(scope.peers, checked_at)
        checked_at = self._now()
        infos = await self._source.chats(scope.peers) if scope.peers else {}
        current = writer.revision == revision
        writer.deny([p for p in scope.peers if p not in infos or infos[p].noforwards])
        if not current:
            return False
        writer.apply_chats(infos, checked_at)
        self._chats = {peer: infos[peer] for peer in writer.open_chats()}
        self.report.chats = len(self._chats)
        return True

    async def _patiently[T](self, request: Callable[[], Awaitable[T]]) -> T:
        """Send nothing for as long as Telegram asks, then start `request` over."""
        while True:
            try:
                return await request()
            except FloodWait as exc:
                if self.report.waited + exc.seconds > FLOOD_WAITS:
                    raise
                self.report.waited += exc.seconds
                await self._sleep(exc.seconds)

    async def _ask[T](
        self, peer: Peer, request: Callable[[], Awaitable[T]], *paces: _Pace
    ) -> T | None:
        """The answer, or None when this chat is skipped for the rest of the cycle."""

        async def paced() -> T:
            await _turn(self._requests, *paces)
            return await request()

        try:
            answer = await self._patiently(paced)
        except PeerGone:
            self._writer.revoke(peer)
            del self._chats[peer]
            return None
        except NetworkError:
            self.report.failed += 1
            self._failures_in_row += 1
            if self._failures_in_row >= MAX_FAILURES:
                raise
            del self._chats[peer]
            return None
        self._failures_in_row = 0
        return answer

    async def _read_page(self, peer: Peer, gap: HistoryGap | None) -> bool:
        """Load and store one page. True when it is worth asking for the next one."""
        left = min(CHAT_LIMIT - self._received.get(peer, 0), CYCLE_LIMIT - self.report.received)
        if left <= 0 or peer not in self._chats:
            return False
        limit, before_id = min(BATCH, left), gap.hi_id if gap else 0
        asked_at = self._now()
        page = await self._ask(
            peer, lambda: self._source.history(peer, limit=limit, before_id=before_id)
        )
        if page is None:
            return False
        if page.chat is not None and page.chat.peer == peer:
            self._chats[peer] = page.chat
        chat = self._chats[peer]
        if chat.noforwards:
            self._writer.revoke(peer)
            del self._chats[peer]
            return False
        applied = self._writer.store_page(chat, page, asked_at, gap)
        self._received[peer] = self._received.get(peer, 0) + applied.fresh
        self.report.received += applied.fresh
        self.report.stored += applied.stored
        if applied.suspects:
            await self._check(chat, list(applied.suspects))
        return applied.progressed

    async def _fill_gaps(self, started: int) -> None:
        """Unread ranges, newest first, one page per chat in turn."""
        queue = deque(self._writer.unfinished_chats())
        while queue:
            peer = queue.popleft()
            gap = self._writer.next_gap(peer)
            if gap is not None and await self._read_page(peer, gap):
                queue.append(peer)
            await self._recheck_one(started)

    async def _check(self, chat: ChatInfo, ids: list[int]) -> int:
        """Ask for exact messages. Returns how many IDs stayed unknown."""
        asked_at = self._now()
        answer = await self._ask(chat.peer, lambda: self._source.get(chat.peer, ids), self._checks)
        if answer is None:
            return 0
        wanted = {key: raw for key, raw in answer.items() if key in ids}
        self.report.stored += self._writer.store_exact(chat, wanted, asked_at).stored
        known = sum(
            1
            for key, raw in wanted.items()
            if raw is None or (raw.peer == chat.peer and raw.id == key)
        )
        return len(ids) - known

    async def _recheck_one(self, started: int) -> None:
        """Between other requests, so that the slow pace of the checks costs no time."""
        if self._checks.due():
            await self._recheck(started)

    async def _recheck(self, started: int) -> bool:
        """Re-verify messages whose last individual check is the oldest. False when it is enough."""
        if self._rechecks >= MAX_RECHECKS:
            return False
        found = self._writer.oldest_checked(self._chats.values(), started, self._unanswered)
        if found is None:
            return False
        checked_at, chat, ids = found
        if self._rechecks >= RECHECKS and checked_at > started - OVERDUE:
            return False
        self._rechecks += 1
        unknown = await self._check(chat, ids)
        self._unanswered[chat.peer] = self._unanswered.get(chat.peer, 0) + unknown
        return True
