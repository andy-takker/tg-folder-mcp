"""The collector: the only process that reads Telegram for the index."""

import asyncio
import contextlib
import signal
import sqlite3
import sys
import time
from collections import deque
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from .errors import AuthLost, FloodWait, NetworkError, PeerGone, SourceError, ToolError, tool_error
from .index_writer import BATCH, HistoryGap, IndexWriter
from .model import ChatInfo, Peer
from .policy import compute_scope
from .profile import Profile, load_profile
from .runtime import Runtime
from .source import Source

if TYPE_CHECKING:
    from .transfer import Limits

CHAT_LIMIT = 500  # new messages of one chat per cycle
CYCLE_LIMIT = 5000  # new messages per cycle
RECHECKS = 10  # requests per cycle for messages that were not checked for the longest time
# After a long pause many messages are hidden until they are checked again.
MAX_RECHECKS = 50
OVERDUE = 12 * 3600
MAX_FAILURES = 3  # network failures in a row that end the cycle
MAX_CHECKS = 5  # attempts to verify access while other requests keep reporting its loss
FLOOD_WAITS = 120  # seconds one cycle may spend waiting as Telegram asked; then it ends
ERASE_RETRY = 5.0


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


async def erase(writer: IndexWriter) -> None:
    """Erase what readers no longer see, leaving the event loop free between the steps."""
    while True:
        if not writer.erase_step():
            return
        await asyncio.sleep(0)


class Cycle:
    """One pass: verify access, close what was lost, then read history."""

    def __init__(
        self,
        source: Source,
        profile: Profile,
        writer: IndexWriter,
        clock: Callable[[], float],
        interval: float = 0.0,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._interval = interval
        self._sleep = sleep
        self._next_request = 0.0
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
            await self._fill_gaps()
            await self._recheck(started)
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

    async def _pace(self) -> None:
        """Spread message requests evenly: nobody waits for them, and bursts cause FloodWait."""
        now = time.monotonic()
        if self._next_request > now:
            await asyncio.sleep(self._next_request - now)
        self._next_request = max(now, self._next_request) + self._interval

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

    async def _ask[T](self, peer: Peer, request: Callable[[], Awaitable[T]]) -> T | None:
        """The answer, or None when this chat is skipped for the rest of the cycle."""

        async def paced() -> T:
            await self._pace()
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

    async def _fill_gaps(self) -> None:
        """Unread ranges, newest first, one page per chat in turn."""
        queue = deque(self._writer.unfinished_chats())
        while queue:
            peer = queue.popleft()
            gap = self._writer.next_gap(peer)
            if gap is not None and await self._read_page(peer, gap):
                queue.append(peer)

    async def _check(self, chat: ChatInfo, ids: list[int]) -> int:
        """Ask for exact messages. Returns how many IDs stayed unknown."""
        asked_at = self._now()
        answer = await self._ask(chat.peer, lambda: self._source.get(chat.peer, ids))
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

    async def _recheck(self, started: int) -> None:
        """Re-verify the messages whose last individual check is the oldest."""
        unanswered: dict[Peer, int] = {}
        for attempt in range(MAX_RECHECKS):
            found = self._writer.oldest_checked(self._chats.values(), started, unanswered)
            if found is None:
                return
            checked_at, chat, ids = found
            if attempt >= RECHECKS and checked_at > started - OVERDUE:
                return
            unknown = await self._check(chat, ids)
            unanswered[chat.peer] = unanswered.get(chat.peer, 0) + unknown


async def _attempt(cycle: Cycle, writer: IndexWriter) -> ToolError | None:
    """Run one cycle and print its summary. Expected failures are returned, not raised."""
    started = time.monotonic()
    error: ToolError | None = None
    try:
        await cycle.run()
        if cycle.report.failed:
            error = ToolError("network")
    except ToolError as exc:
        error = exc
    except SourceError as exc:
        error = tool_error(exc)
    except sqlite3.Error:
        error = ToolError("index_unavailable")
    try:
        await erase(writer)  # chats lost during the cycle, also when it failed
        writer.compact()
    except sqlite3.Error:
        error = error or ToolError("index_unavailable")
    report = cycle.report
    outcome = "ok" if error is None else f"failed code={error.code}"
    if error is not None and error.retry_after_s is not None:
        outcome += f" retry_after_s={error.retry_after_s}"
    print(
        f"sync {outcome} chats={report.chats} received={report.received} stored={report.stored}"
        f" deleted={report.deleted} failed_requests={report.failed}"
        f" incomplete_chats={report.pending} flood_wait_s={report.waited}"
        f" seconds={time.monotonic() - started:.1f}",
        file=sys.stderr,
        flush=True,
    )
    return error


@asynccontextmanager
async def _stop_signal() -> AsyncGenerator[asyncio.Event]:
    loop, stop = asyncio.get_running_loop(), asyncio.Event()
    signals = (signal.SIGTERM, signal.SIGINT)
    for number in signals:
        loop.add_signal_handler(number, stop.set)
    try:
        yield stop
    finally:
        for number in signals:
            loop.remove_signal_handler(number)


async def _until_stopped[T](stop: asyncio.Event, work: Awaitable[T]) -> T | None:
    """The result of `work`, or None when a stop signal cancelled it."""
    task = asyncio.ensure_future(work)
    stopped = asyncio.ensure_future(stop.wait())
    try:
        await asyncio.wait({task, stopped}, return_when=asyncio.FIRST_COMPLETED)
        return task.result() if task.done() else None
    finally:
        for pending in (task, stopped):
            pending.cancel()
        await asyncio.gather(task, stopped, return_exceptions=True)


@asynccontextmanager
async def _background_erasure(writer: IndexWriter) -> AsyncGenerator[None]:
    """File requests may discover a loss of access between two cycles."""

    async def work() -> None:
        while True:
            await writer.leftovers.wait()
            try:
                await erase(writer)
                writer.compact()
            except sqlite3.Error:
                await asyncio.sleep(ERASE_RETRY)

    task = asyncio.create_task(work())
    try:
        yield
    finally:
        task.cancel()
        await asyncio.wait({task})


@asynccontextmanager
async def _file_access(
    source: Source,
    profile: Profile,
    writer: IndexWriter,
    clock: Callable[[], float],
    *,
    retention_days: int,
    downloads: Path,
    socket: Path,
    limits: Limits,
) -> AsyncGenerator[None]:
    """Serve attachment requests with the same session for as long as the collector runs."""
    from .transfer import TransferManager

    manager = TransferManager(
        source,
        profile,
        downloads,
        limits=limits,
        retention_days=retention_days,
        index=writer,
        clock=clock,
    )
    try:
        server = await manager.serve(socket)
        try:
            yield
        finally:
            await server.close()
    finally:
        await manager.close()


def _load(profile_dir: Path, index_dir: Path) -> Profile:
    profile = load_profile(profile_dir)
    if index_dir.resolve() == profile.path:
        raise ToolError("invalid_argument", "The index needs a directory of its own.")
    return profile


async def run_sync(
    profile_dir: Path,
    index_dir: Path,
    *,
    watch: int | None,
    retention_days: int,
    downloads: Path | None,
    transfer_socket: Path | None,
    limits: Limits,
    runtime: Runtime,
) -> int:
    """Run one cycle, or cycles `watch` seconds apart until a stop signal.

    Returns 1 when a single run failed or was interrupted, or when the account must sign in again.
    Problems before the first cycle are raised as ToolError or UnsafePath.
    """
    profile = _load(profile_dir, index_dir)
    with (
        profile.lock(),
        IndexWriter(
            index_dir,
            profile_id=profile.profile_id,
            folder_id=profile.folder_id,
            retention_days=retention_days,
            clock=runtime.clock,
        ) as writer,
    ):
        async with _stop_signal() as stop, contextlib.AsyncExitStack() as cleanup:
            source = runtime.open_source(profile)
            cleanup.push_async_callback(source.close)
            await cleanup.enter_async_context(_background_erasure(writer))
            if downloads is not None and transfer_socket is not None:
                await cleanup.enter_async_context(
                    _file_access(
                        source,
                        profile,
                        writer,
                        runtime.clock,
                        retention_days=retention_days,
                        downloads=downloads,
                        socket=transfer_socket,
                        limits=limits,
                    )
                )
            while True:
                cycle = Cycle(source, profile, writer, runtime.clock, runtime.sync_interval)
                attempt = _attempt(cycle, writer)
                error = await _until_stopped(stop, attempt)
                if watch is None:
                    return int(stop.is_set() or error is not None)
                if stop.is_set():
                    return 0
                if error is not None and error.code == "auth_required":
                    return 1  # only `init` can help, and it needs the session lock
                pause = max(watch, (error.retry_after_s or 0) if error else 0)
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(stop.wait(), pause)
                    return 0
