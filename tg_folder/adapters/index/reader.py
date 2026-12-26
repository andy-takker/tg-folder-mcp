"""Read-only access to the text index. Every tool call opens the file again."""

import asyncio
import contextlib
import sqlite3
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal

from tg_folder.adapters.index.writer import (
    APPLICATION_ID,
    CLOCK_SKEW,
    DATABASE,
    DATE_SHIFT,
    DAY,
    SCHEMA_VERSION,
    SUSPENDED,
    header_ids,
)
from tg_folder.adapters.storage.private_files import (
    UnsafePath,
    check_private_dir,
    check_private_file,
)
from tg_folder.domains.entities.errors import ToolError
from tg_folder.domains.entities.telegram import ChatInfo, Gap, Message, Peer, PeerSlice
from tg_folder.domains.interfaces.backend import ContextSlice
from tg_folder.domains.services.policy import Scope, scope_digest
from tg_folder.domains.services.text_query import Query

ACCESS_TTL = 900  # folder and chat access must be re-verified within this time
FRESH = 300  # older data is marked as stale
VERIFY_TTL = DAY  # a message not re-checked for this long is hidden
BUSY_TIMEOUT = 3.0  # longer than the writer needs to rewrite a large file
MAX_CANDIDATES = 2000  # per chat and search
MAX_CHARACTERS = 500_000  # of candidate texts, per chat and search
RANKED = 200  # newest candidates of a chat among which exact matches come first
MAX_SKIPPED = 500  # candidates of finished chats before the search is restarted without them
MAX_NEIGHBOURS = 200  # rows examined on each side of an anchor
CLOSED_CODES = frozenset({"scope_unverified", "unsupported_folder", "auth_required"})

_COLUMNS = (
    "m.message_id, m.date, m.text, m.author, m.edited_at, m.topic_id, m.reply_to, m.verified_at"
)
type Identity = tuple[str, int]  # profile ID, folder ID
type _Row = tuple[int, int, str, str | None, int | None, int | None, int | None, int]


def connect(directory: Path) -> sqlite3.Connection:
    """Open the index for reading only. Never creates anything."""
    try:
        path = check_private_dir(directory) / DATABASE
        check_private_file(path)
    except FileNotFoundError:
        raise ToolError("index_unavailable") from None
    except UnsafePath:
        raise ToolError(
            "index_unavailable", "The index is missing or its owner or mode is wrong. Run doctor."
        ) from None
    db = sqlite3.connect(
        path.as_uri() + "?mode=ro",
        uri=True,
        isolation_level=None,
        timeout=BUSY_TIMEOUT,
        check_same_thread=False,
    )
    db.execute("PRAGMA query_only = ON")
    db.execute("PRAGMA trusted_schema = OFF")
    db.execute("PRAGMA temp_store = MEMORY")
    return db


def read_identity(directory: Path) -> Identity:
    """Whose index this is, even when it is closed or expired."""
    try:
        with contextlib.closing(connect(directory)) as db:
            if header_ids(db) != (APPLICATION_ID, SCHEMA_VERSION):
                raise ToolError("index_unavailable")
            profile_id, folder_id = db.execute("SELECT profile_id, folder_id FROM meta").fetchone()
            return profile_id, folder_id
    except (sqlite3.Error, TypeError) as exc:
        raise ToolError("index_unavailable") from exc


def suspended(directory: Path) -> bool:
    """A loss of access is known but could not be written into the database."""
    return (directory / SUSPENDED).exists()


class _Chat:
    """State of one chat of the scope."""

    __slots__ = ("info", "number", "reason", "synced_at")

    def __init__(
        self, number: int, info: ChatInfo, checked_at: int | None, synced_at: int | None, now: int
    ) -> None:
        self.number = number
        self.info = info
        self.synced_at = synced_at
        self.reason: str | None = None  # why the chat is hidden
        if checked_at is None:
            self.reason = "chat_unavailable"
        elif not now - ACCESS_TTL < checked_at <= now + CLOCK_SKEW:
            self.reason = "stale"


class _State:
    """Verified header of the index. Reading it starts the read transaction."""

    def __init__(
        self, db: sqlite3.Connection, clock: Callable[[], float], pin: Callable[[Identity], None]
    ) -> None:
        if header_ids(db) != (APPLICATION_ID, SCHEMA_VERSION):
            raise ToolError("index_unavailable")
        profile_id, folder_id, synthetic, retention_days, checked_at, closed = db.execute(
            "SELECT profile_id, folder_id, synthetic, retention_days, folder_checked_at, closed"
            " FROM meta"
        ).fetchone()
        pin((profile_id, folder_id))
        self.synthetic = bool(synthetic)
        if closed is not None:
            raise ToolError(closed if closed in CLOSED_CODES else "index_unavailable")
        if checked_at is None:
            raise ToolError("index_expired")
        # A synthetic index has no Telegram behind it: its clock stands still at creation. The
        # flag is set only when the file is created, and a real writer refuses such a file.
        now = checked_at if synthetic else int(clock())
        if checked_at > now + CLOCK_SKEW:
            raise ToolError("index_unavailable", "The index was checked in the future.")
        if now - checked_at >= ACCESS_TTL:
            raise ToolError("index_expired")
        self.now: int = now
        self.checked_at: int = checked_at
        self.history_start: int = now - retention_days * DAY
        self.chats: dict[Peer, _Chat] = {}
        for number, key, title, forum, username, chat_checked, synced in db.execute(
            "SELECT id, peer, title, forum, username, checked_at, synced_at FROM peers"
            " WHERE peer IS NOT NULL"
        ):
            peer = Peer.parse(key)
            info = ChatInfo(peer, title or key, forum=bool(forum), username=username)
            self.chats[peer] = _Chat(number, info, chat_checked, synced, now)
        self.scope = Scope(
            folder_id,
            tuple(sorted(self.chats)),
            scope_digest(profile_id, folder_id, self.chats),
        )


class _IndexView:
    def __init__(
        self, directory: Path, clock: Callable[[], float], pin: Callable[[Identity], None]
    ) -> None:
        self._directory = directory
        self._clock = clock
        self._pin = pin
        self._db: sqlite3.Connection | None = None
        self._cancelled = False
        self._state: _State
        self.scope: Scope
        self.checked_at: int
        self.history_start: int | None

    # --- connection ----------------------------------------------------------------------------
    async def open(self) -> _State:
        self._state = await self._run(self._open)
        self.scope = self._state.scope
        self.checked_at = self._state.checked_at
        self.history_start = self._state.history_start
        return self._state

    def _open(self) -> _State:
        self._db = db = connect(self._directory)
        db.set_progress_handler(lambda: self._cancelled, 10_000)
        self._check_suspended()
        db.execute("BEGIN")
        return _State(db, self._clock, self._pin)

    def _check_suspended(self) -> None:
        if suspended(self._directory):
            raise ToolError("scope_unverified")

    def close(self) -> None:
        if self._db is not None:
            self._db.close()

    async def _run[T](self, work: Callable[[], T]) -> T:
        """Run in a thread. The thread always ends before this returns, or the connection would be
        closed under it. Cancellation may arrive again and again while waiting.
        """
        task = asyncio.ensure_future(asyncio.to_thread(work))
        try:
            await asyncio.wait({task})
        except asyncio.CancelledError:
            self._cancelled = True
            while not task.done():
                with contextlib.suppress(asyncio.CancelledError):
                    await asyncio.wait({task})
            task.exception()  # mark as seen
            raise
        try:
            return task.result()
        except (sqlite3.Error, ValueError, TypeError) as exc:
            # Missing, busy, damaged or left with a journal that only the writer can roll back.
            raise ToolError("index_unavailable") from exc

    @property
    def _connection(self) -> sqlite3.Connection:
        assert self._db is not None  # noqa: S101 - open() ran
        return self._db

    # --- View ----------------------------------------------------------------------------------
    async def titles(self, peers: tuple[Peer, ...]) -> dict[Peer, ChatInfo]:
        chats = self._state.chats
        return {peer: chats[peer].info for peer in peers if chats[peer].reason is None}

    async def recent(
        self, peers: tuple[Peer, ...], since: int, until: int, limit: int
    ) -> list[PeerSlice]:
        since = max(since, self._state.history_start)

        def work() -> list[PeerSlice]:
            return [
                self._slice(
                    peer, since, until, lambda chat: self._newest(chat, since, until, limit)
                )
                for peer in peers
            ]

        return await self._run(work)

    async def search(
        self, peers: tuple[Peer, ...], query: Query, since: int, until: int, limit: int
    ) -> list[PeerSlice]:
        since = max(since, self._state.history_start)

        def work() -> list[PeerSlice]:
            chats = [chat for peer in peers if (chat := self._state.chats[peer]).reason is None]
            found = self._matches(chats, query, since, until, limit)
            return [
                self._slice(peer, since, until, lambda chat: found[chat.number]) for peer in peers
            ]

        return await self._run(work)

    async def context(self, peer: Peer, message_id: int, before: int, after: int) -> ContextSlice:
        return await self._run(lambda: self._context(peer, message_id, before, after))

    async def confirm(self) -> None:
        """The call reads one snapshot whose age was checked when it was opened. While it is open
        the writer cannot commit, so a loss of access may only be visible as a suspended index.
        """
        self._check_suspended()

    # --- queries, in a worker thread -----------------------------------------------------------
    def _slice(
        self, peer: Peer, since: int, until: int, read: Callable[[_Chat], _Found]
    ) -> PeerSlice:
        chat = self._state.chats[peer]
        if chat.reason is not None:
            return PeerSlice(peer, [], None, [Gap(peer, chat.reason)])
        rows, limited_at = read(chat)
        gaps = self._gaps(chat, since, until)
        if limited_at is not None:
            gaps.append(Gap(peer, "limit", limited_at))
        messages = [_message(peer, row) for row in rows]
        return PeerSlice(peer, messages, chat.synced_at, gaps, chat.info)

    def _newest(self, chat: _Chat, since: int, until: int, limit: int) -> _Found:
        rows: list[_Row] = self._connection.execute(
            f"SELECT {_COLUMNS} FROM messages m"  # noqa: S608 - constant columns
            " WHERE m.peer = ? AND m.date >= ? AND m.date < ? AND m.verified_at > ?"
            " ORDER BY m.date DESC, m.message_id DESC LIMIT ?",
            (chat.number, since, until, self._state.now - VERIFY_TTL, limit + 1),
        ).fetchall()
        return rows[:limit], rows[limit][1] + 1 if len(rows) > limit else None

    def _matches(
        self, chats: list[_Chat], query: Query, since: int, until: int, limit: int
    ) -> dict[int, _Found]:
        """Walk FTS candidates of the chats from new to old and stop as soon as possible.

        One statement serves all chats, because each start of a prefix query has a cost. It is
        restarted without the finished chats only when they would dominate the rest of the walk.
        """
        searches = {chat.number: _ChatSearch(limit, query) for chat in chats}
        open_chats = set(searches)
        above = max(until, 0) << DATE_SHIFT
        fresh = self._state.now - VERIFY_TTL
        while open_chats:
            wanted = " OR ".join(f'"{number}"' for number in sorted(open_chats))
            cursor = self._connection.execute(
                f"SELECT {_COLUMNS}, f.rowid, m.peer FROM messages_fts f"  # noqa: S608
                " CROSS JOIN messages m ON m.rowid = f.rowid"
                " WHERE f.messages_fts MATCH ? AND f.rowid >= ? AND f.rowid < ?"
                " ORDER BY f.rowid DESC",
                (f"peer : ({wanted}) AND text : ({query.fts})", since << DATE_SHIFT, above),
            )
            skipped = 0
            for *columns, rowid, number in cursor:
                if number not in open_chats:
                    skipped += 1
                    if skipped == MAX_SKIPPED:
                        above = rowid
                        break
                    continue
                row: _Row = tuple(columns)
                if searches[number].add(row, row[7] > fresh):
                    open_chats.remove(number)
                    if not open_chats:
                        break
            else:
                break
        return {number: search.result() for number, search in searches.items()}

    def _gaps(self, chat: _Chat, since: int, until: int) -> list[Gap]:
        db, peer, now = self._connection, chat.info.peer, self._state.now
        gaps = []
        if chat.synced_at is None:
            gaps.append(Gap(peer, "history_gap"))
        else:
            [unread] = db.execute(
                "SELECT max(hi_date) FROM gaps WHERE peer = ? AND hi_date >= ?",
                (chat.number, since),
            ).fetchone()
            if unread is not None:
                # Messages sent in the same second may still be unread.
                gaps.append(Gap(peer, "history_gap", unread + 1))
        # Usually nothing is overdue. The other index would walk the whole window to learn that.
        hidden = db.execute(
            "SELECT 1 FROM messages INDEXED BY messages_by_check"
            " WHERE peer = ? AND verified_at <= ? AND date >= ? AND date < ? LIMIT 1",
            (chat.number, now - VERIFY_TTL, since, until),
        ).fetchone()
        if hidden or (chat.synced_at is not None and now - chat.synced_at > FRESH):
            gaps.append(Gap(peer, "stale"))
        return gaps

    def _context(self, peer: Peer, message_id: int, before: int, after: int) -> ContextSlice:
        state, chat = self._state, self._state.chats[peer]
        visible = (state.history_start, state.now - VERIFY_TTL)
        row: _Row | None = None
        if chat.reason is None:
            row = self._connection.execute(
                f"SELECT {_COLUMNS} FROM messages m"  # noqa: S608 - constant columns
                " WHERE m.peer = ? AND m.message_id = ? AND m.date >= ? AND m.verified_at > ?",
                (chat.number, message_id, *visible),
            ).fetchone()
        if row is None:
            raise ToolError("not_available")
        anchor = _message(peer, row)
        gaps = self._gaps(chat, state.now, state.now)
        if anchor.topic_id == 0:
            # The topic is unknown, so any neighbour could belong to another conversation.
            if before or after:
                gaps.append(Gap(peer, "history_gap"))
            return ContextSlice(chat.info, anchor, [], [], chat.synced_at, gaps)
        older, low, older_reasons = self._neighbours(chat, anchor, before, newer=False)
        newer, high, newer_reasons = self._neighbours(chat, anchor, after, newer=True)
        for reason in sorted((older_reasons | newer_reasons) - {gap.reason for gap in gaps}):
            gaps.append(Gap(peer, reason))
        if chat.synced_at is not None:
            unread = self._connection.execute(
                "SELECT hi_date FROM gaps WHERE peer = ? AND hi_id > ? AND lo_id < ?"
                " AND hi_date >= ? ORDER BY hi_id DESC LIMIT 1",
                (chat.number, low, high, state.history_start),
            ).fetchone()
            if unread:
                gaps.append(Gap(peer, "history_gap", unread[0] + 1))
        return ContextSlice(chat.info, anchor, older, newer, chat.synced_at, gaps)

    def _neighbours(
        self, chat: _Chat, anchor: Message, count: int, *, newer: bool
    ) -> tuple[list[Message], int, set[str]]:
        """Nearest messages of the same topic, the last ID covered, and reasons for doubt."""
        if count == 0:
            return [], anchor.id, set()
        side, order = (">", "ASC") if newer else ("<", "DESC")
        rows: list[_Row] = self._connection.execute(
            f"SELECT {_COLUMNS} FROM messages m"  # noqa: S608 - constant fragments
            f" WHERE m.peer = ? AND m.message_id {side} ? ORDER BY m.message_id {order} LIMIT ?",
            (chat.number, anchor.id, MAX_NEIGHBOURS),
        ).fetchall()
        found: list[Message] = []
        reasons: set[str] = set()
        for row in rows:
            if row[5] != anchor.topic_id or row[1] < self._state.history_start:
                continue
            if row[7] <= self._state.now - VERIFY_TTL:
                reasons.add("stale")
                continue
            found.append(_message(anchor.peer, row))
            if len(found) == count:
                return found, row[0], reasons
        if len(rows) == MAX_NEIGHBOURS:
            return found, rows[-1][0], reasons | {"limit"}
        return found, 2**63 - 1 if newer else 0, reasons


# Rows, and the moment from which they are complete when something was left out.
type _Found = tuple[list[_Row], int | None]


class _ChatSearch:
    """Best matches of one chat, fed with candidates in descending date order."""

    __slots__ = ("characters", "cut_at", "exact", "examined", "limit", "other", "query")

    def __init__(self, limit: int, query: Query) -> None:
        self.limit = limit
        self.query = query
        self.exact: list[_Row] = []
        self.other: list[_Row] = []
        self.examined = 0
        self.characters = 0
        self.cut_at: int | None = None  # date of the newest candidate left unread

    def add(self, row: _Row, visible: bool) -> bool:
        """True when no further candidates are needed."""
        self.examined += 1
        self.characters += len(row[2])
        if self.examined > MAX_CANDIDATES or self.characters > MAX_CHARACTERS:
            self.cut_at = row[1]
            return True
        if not visible or self.query.find(row[2]) is None:
            return False
        rows = self.exact if self.query.exact(row[2]) else self.other
        enough = len(self.exact) >= self.limit or (
            self.examined > RANKED and len(self.exact) + len(self.other) >= self.limit
        )
        # Equal timestamps are read to the end, then ordered by message ID.
        if enough and row[1] != max(self.exact[-1:] + self.other[-1:], key=_newest_last)[1]:
            self.cut_at = row[1]
            return True
        rows.append(row)
        return False

    def result(self) -> _Found:
        rows = sorted(self.exact, key=_newest_first) + sorted(self.other, key=_newest_first)
        omitted = [row[1] for row in rows[self.limit :]]
        if self.cut_at is not None:
            omitted.append(self.cut_at)
        return rows[: self.limit], max(omitted) + 1 if omitted else None


def _newest_last(row: _Row) -> int:
    return -row[1]


def _newest_first(row: _Row) -> tuple[int, int]:
    return -row[1], -row[0]


def _message(peer: Peer, row: _Row) -> Message:
    message_id, date, text, author, edited_at, topic_id, reply_to, _ = row
    return Message(peer, message_id, date, text, author, edited_at, topic_id, reply_to)


class IndexBackend:
    mode: Literal["live", "indexed"] = "indexed"
    engine: Literal["telegram", "fts5"] = "fts5"

    def __init__(self, directory: Path, *, clock: Callable[[], float]) -> None:
        self._directory = directory
        self._clock = clock
        self.synthetic = False  # known once a view is open
        self._identity: Identity | None = None

    def _pin(self, identity: Identity) -> None:
        """The first index seen fixes the profile and the folder for the life of the process."""
        if self._identity is None:
            self._identity = identity
        elif identity != self._identity:
            raise ToolError(
                "index_unavailable",
                "The index now belongs to another profile or folder. Restart the MCP server.",
            )

    async def profile_id(self) -> str:
        """The fixed profile of this process. Raises `index_unavailable` while it is unknown."""
        if self._identity is None:
            self._pin(await asyncio.to_thread(read_identity, self._directory))
        assert self._identity is not None  # noqa: S101 - pinned above
        return self._identity[0]

    @asynccontextmanager
    async def view(self) -> AsyncIterator[_IndexView]:
        view = _IndexView(self._directory, self._clock, self._pin)
        try:
            state = await view.open()
            self.synthetic = state.synthetic
            yield view
        finally:
            view.close()

    async def close(self) -> None:
        """Nothing stays open between calls."""
