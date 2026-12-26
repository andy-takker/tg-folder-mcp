"""The SQLite text index: schema and the single writer.

The only way a message enters the index is `admit(..., media=False)`, so no attachment trace can
be stored. Every public method is one short transaction and never waits for the network.

Loss of access takes effect in a tiny transaction that detaches a chat: its `peers` row loses the
key and with it every reader. The detached rows are erased afterwards by `erase_step`.
"""

import asyncio
import contextlib
import os
import sqlite3
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from .errors import ToolError
from .fsutil import OwnerLock, check_private_file, make_private_dir
from .model import ChatInfo, Peer, RawMessage
from .policy import MAX_TITLE, admit, clean_label
from .source import Page

DATABASE = "index.sqlite"
JOURNAL = "index.sqlite-journal"
LOCK = "writer.lock"
# Present while a loss of access could not be saved. Readers refuse everything. Holds chat keys.
SUSPENDED = "suspended"
APPLICATION_ID = 0x54474649  # "TGFI"
SCHEMA_VERSION = 1
DAY = 86400
# rowid = date << DATE_SHIFT | n, so a descending rowid is a descending date.
DATE_SHIFT = 24
BATCH = 100
BUSY_TIMEOUT = 5.0
CLOCK_SKEW = 60
# Each step of erasing blocks the event loop for about 5 ms.
ERASE_BATCH = 100  # messages
MASS_EXPIRY = 1000  # more expired messages than this are erased like a detached chat
MERGE_PAGES = 64
VACUUM_PERIOD = 7 * DAY

ON_REMOVED = """CREATE TRIGGER messages_removed AFTER DELETE ON messages BEGIN
    INSERT INTO messages_fts(messages_fts, rowid, peer, text)
    VALUES ('delete', old.rowid, old.peer, old.text);
END"""

SCHEMA = (
    """CREATE TABLE meta(
        id INTEGER PRIMARY KEY CHECK (id = 1),
        profile_id TEXT NOT NULL,
        folder_id INTEGER NOT NULL,
        synthetic INTEGER NOT NULL,
        retention_days INTEGER NOT NULL,
        folder_checked_at INTEGER,
        closed TEXT,
        vacuumed_at INTEGER
    ) STRICT""",
    # vacuumed_at: NULL while erased text may remain in the unused parts of the file.
    # peer: NULL for a detached chat whose messages wait to be erased.
    # checked_at: last confirmed access, NULL while the chat is not readable.
    # synced_at: last time the newest page was applied, NULL before the first one.
    # head_id: highest message ID seen. Everything below it is either read or inside a gap.
    """CREATE TABLE peers(
        id INTEGER PRIMARY KEY,
        peer TEXT UNIQUE,
        title TEXT,
        forum INTEGER NOT NULL DEFAULT 0,
        username TEXT,
        checked_at INTEGER,
        synced_at INTEGER,
        head_id INTEGER NOT NULL DEFAULT 0
    ) STRICT""",
    # IDs strictly between lo_id and hi_id are not read yet. hi_date is the date of hi_id.
    """CREATE TABLE gaps(
        peer INTEGER NOT NULL REFERENCES peers(id) ON DELETE CASCADE,
        lo_id INTEGER NOT NULL,
        hi_id INTEGER NOT NULL,
        hi_date INTEGER NOT NULL,
        PRIMARY KEY (peer, hi_id)
    ) STRICT, WITHOUT ROWID""",
    """CREATE TABLE messages(
        rowid INTEGER PRIMARY KEY,
        peer INTEGER NOT NULL REFERENCES peers(id) ON DELETE CASCADE,
        message_id INTEGER NOT NULL,
        date INTEGER NOT NULL,
        text TEXT NOT NULL,
        author TEXT,
        edited_at INTEGER,
        topic_id INTEGER,
        reply_to INTEGER,
        verified_at INTEGER NOT NULL,
        UNIQUE (peer, message_id)
    ) STRICT""",
    "CREATE INDEX messages_by_date ON messages(peer, date, message_id)",
    "CREATE INDEX messages_by_check ON messages(peer, verified_at, date)",
    # The peer number is indexed as a token, so a frequent word in other chats costs nothing.
    """CREATE VIRTUAL TABLE messages_fts USING fts5(
        peer, text, content='messages', content_rowid='rowid',
        tokenize="unicode61 remove_diacritics 0 tokenchars '_'"
    )""",
    "INSERT INTO messages_fts(messages_fts, rank) VALUES ('secure-delete', 1)",
    """CREATE TRIGGER messages_added AFTER INSERT ON messages BEGIN
        INSERT INTO messages_fts(rowid, peer, text) VALUES (new.rowid, new.peer, new.text);
    END""",
    ON_REMOVED,
    """CREATE TRIGGER messages_edited AFTER UPDATE OF text ON messages BEGIN
        INSERT INTO messages_fts(messages_fts, rowid, peer, text)
        VALUES ('delete', old.rowid, old.peer, old.text);
        INSERT INTO messages_fts(rowid, peer, text) VALUES (new.rowid, new.peer, new.text);
    END""",
    f"PRAGMA application_id = {APPLICATION_ID}",
    f"PRAGMA user_version = {SCHEMA_VERSION}",
)


@dataclass(frozen=True, slots=True)
class HistoryGap:
    lo_id: int
    hi_id: int


@dataclass(slots=True)
class Applied:
    """What one page or one exact answer changed."""

    stored: int = 0
    fresh: int = 0  # received messages that were not known before; they spend the cycle budget
    # Known messages missing from the returned range. They need an exact check, not a deletion.
    suspects: tuple[int, ...] = ()
    # The page proved something about the range, so asking for the next one makes sense.
    progressed: bool = False


def header_ids(connection: sqlite3.Connection) -> tuple[int, int]:
    """(application_id, schema version)"""
    [application] = connection.execute("PRAGMA application_id").fetchone()
    [version] = connection.execute("PRAGMA user_version").fetchone()
    return application, version


class IndexWriter:
    """Exclusive owner of one index. Use as a context manager."""

    def __init__(
        self,
        directory: Path,
        *,
        profile_id: str,
        folder_id: int,
        retention_days: int,
        clock: Callable[[], float],
        synthetic: bool = False,
    ) -> None:
        self._directory = directory
        self._profile_id = profile_id
        self._folder_id = folder_id
        self._retention_days = retention_days
        self._clock = clock
        self._synthetic = synthetic
        self._db: sqlite3.Connection
        # Raised by every loss of access or content. An answer requested under an older revision
        # must not grant anything.
        self.revision = 0
        self.folder: frozenset[Peer] | None = None  # as last verified through `restrict`
        self._denied: set[Peer] = set()  # already reported by `deny`
        self.deleted = 0  # messages withdrawn from readers since start
        self.leftovers = asyncio.Event()  # detached messages wait for `erase_step`

    def __enter__(self) -> IndexWriter:
        directory = make_private_dir(self._directory)
        self._marker = directory / SUSPENDED
        self._lock = OwnerLock(directory / LOCK).acquire()
        try:
            self._db = self._connect(directory / DATABASE)
            try:
                self._prepare()
            except BaseException:
                self._db.close()
                raise
        except BaseException as exc:
            self._lock.release()
            if isinstance(exc, sqlite3.Error):
                raise ToolError("index_unavailable") from None
            raise
        return self

    def __exit__(self, *_: object) -> None:
        self._db.close()
        self._lock.release()

    def _connect(self, path: Path) -> sqlite3.Connection:
        # SQLite gives its journal the mode of the database file.
        os.close(os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600))
        check_private_file(path)
        return sqlite3.connect(path, isolation_level=None, timeout=BUSY_TIMEOUT)

    def _prepare(self) -> None:
        db = self._db
        db.execute("PRAGMA secure_delete = ON")
        db.execute("PRAGMA foreign_keys = ON")
        db.execute("PRAGMA trusted_schema = OFF")
        # The index directory may be the only writable place, and it must not get temporary files.
        db.execute("PRAGMA temp_store = MEMORY")
        # Large deletions stay in memory, so readers are locked out only during the commit.
        db.execute("PRAGMA cache_size = -65536")
        if header_ids(db) == (0, 0) and not db.execute("SELECT 1 FROM sqlite_schema").fetchone():
            db.execute("PRAGMA journal_mode = DELETE")
            with self._transaction():
                for statement in SCHEMA:
                    db.execute(statement)
                db.execute(
                    "INSERT INTO meta(id, profile_id, folder_id, synthetic, retention_days,"
                    " vacuumed_at) VALUES (1, ?, ?, ?, ?, ?)",
                    (
                        self._profile_id,
                        self._folder_id,
                        self._synthetic,
                        self._retention_days,
                        self._now(),
                    ),
                )
            return
        if header_ids(db) != (APPLICATION_ID, SCHEMA_VERSION):
            raise ToolError("index_unavailable", "The index has another format. Purge it first.")
        owner = db.execute("SELECT profile_id, folder_id, synthetic FROM meta").fetchone()
        if owner != (self._profile_id, self._folder_id, self._synthetic):
            raise ToolError("index_unavailable", "The index belongs to another profile or folder.")
        if db.execute("SELECT 1 FROM peers WHERE peer IS NULL").fetchone():
            self.leftovers.set()

    @contextmanager
    def _transaction(self) -> Iterator[None]:
        self._db.execute("BEGIN IMMEDIATE")
        try:
            yield
            self._db.execute("COMMIT")
        except BaseException:
            if self._db.in_transaction:
                self._db.execute("ROLLBACK")
            raise

    def _now(self) -> int:
        return int(self._clock())

    def _edge(self) -> int:
        """Messages sent before this moment are outside the retention window.

        It moves only with a saved folder check. A failed attempt under a wrong clock therefore
        deletes nothing, and a saved one is recognized by `_checked_ahead`.
        """
        [edge] = self._db.execute(
            "SELECT coalesce(folder_checked_at, 0) - retention_days * ? FROM meta", (DAY,)
        ).fetchone()
        return int(edge)

    # --- loss of access, see source.AccessIndex ------------------------------------------------
    def restrict(self, scope: Collection[Peer]) -> None:
        """Detach every chat outside the folder that was just verified."""
        self.folder = frozenset(scope)
        keep = set(map(str, scope))
        with contextlib.suppress(sqlite3.Error):
            if all(key in keep for _, key in self._attached()):
                return

        def change() -> None:
            for number, key in self._attached():
                if key not in keep:
                    self._detach(number)

        self._withdraw(change)

    def revoke(self, peer: Peer) -> None:
        """Hide one chat of the scope. It stays listed as unavailable until a later check."""
        self._refuse({peer})

    def deny(self, peers: Collection[Peer]) -> None:
        """Hide the unreadable chats found by a cycle. Ones that stay unreadable are no news."""
        if news := set(peers) - self._denied:
            self._refuse(news)

    def _refuse(self, peers: set[Peer]) -> None:
        self._denied |= peers
        keys = set(map(str, peers))

        def change() -> None:
            for number, key in self._attached():
                if key in keys:
                    self._forget(number, key)

        self._withdraw(change, keys)

    def close_index(self, reason: str) -> None:
        """Hide everything. A later successful check reopens the index."""

        def change() -> None:
            self._db.execute("UPDATE meta SET closed = ?", (reason,))
            for number, _ in self._attached():
                self._detach(number)

        if self._withdraw(change):
            self._marker.unlink(missing_ok=True)

    def _withdraw(self, change: Callable[[], None], keys: Iterable[str] = ()) -> bool:
        """Save a loss of access, or suspend the whole index when that is impossible."""
        self.revision += 1
        try:
            with self._transaction():
                change()
        except sqlite3.Error:
            flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW | os.O_CLOEXEC
            with os.fdopen(os.open(self._marker, flags, 0o600), "w") as file:
                # The folder check does not tell why a chat was revoked, so remember its key.
                file.writelines(f"{key}\n" for key in keys)
                file.flush()
                os.fsync(file.fileno())
            return False
        return True

    def erase_step(self) -> bool:
        """Erase some detached or expired messages. True when more may be left.

        The row of a detached chat goes last, so a restart continues where this process stopped.
        """
        db = self._db
        if self._erase_mass_expiry():
            return True
        if not db.execute("SELECT 1 FROM peers WHERE peer IS NULL").fetchone():
            self.leftovers.clear()
            return self._erase_expired()
        detached = db.execute(
            "SELECT id FROM peers WHERE peer IS NULL"
            " AND EXISTS (SELECT 1 FROM messages WHERE messages.peer = peers.id) LIMIT 1"
        ).fetchone()
        with self._transaction():
            if detached is None:
                if self._merge_text_index():
                    db.execute("DELETE FROM peers WHERE peer IS NULL")
                    db.execute("UPDATE meta SET vacuumed_at = NULL")
            elif self._any_attached_message():
                self._delete_with_tombstones(
                    db.execute(
                        "SELECT rowid FROM messages WHERE peer = ? LIMIT ?",
                        (*detached, ERASE_BATCH),
                    ).fetchall()
                )
            else:
                # Nothing is left to keep, so clear everything at once.
                db.execute("DROP TRIGGER messages_removed")
                db.execute("DELETE FROM peers WHERE peer IS NULL")
                db.execute("INSERT INTO messages_fts(messages_fts) VALUES ('delete-all')")
                db.execute(ON_REMOVED)
                db.execute("UPDATE meta SET vacuumed_at = NULL")
        return True

    def compact(self) -> None:
        """Rewrite the file after erasing, and weekly against growth.

        Moving rows between pages leaves copies that `secure_delete` never overwrites. A failure,
        for example a busy database, only postpones the work until the next call.
        """
        now, [last] = self._now(), self._db.execute("SELECT vacuumed_at FROM meta").fetchone()
        if last is not None and 0 <= now - last < VACUUM_PERIOD:
            return
        with contextlib.suppress(sqlite3.Error):
            self._db.execute("VACUUM")
            self._db.execute("UPDATE meta SET vacuumed_at = ?", (now,))

    def _delete_with_tombstones(self, rows: list[tuple[int]]) -> None:
        """Ten times faster than secure deletion of every word.

        It needs the merge that ends the erasing of detached chats: that rewrites the text index
        without the deleted words.
        """
        self._secure_text_deletion(False)
        self._db.executemany("DELETE FROM messages WHERE rowid = ?", rows)
        self._secure_text_deletion(True)

    def _erase_mass_expiry(self) -> bool:
        """After a shorter retention or days offline. False when little or nothing is expired."""
        db, edge = self._db, self._edge() << DATE_SHIFT
        if not db.execute(
            "SELECT 1 FROM messages WHERE rowid < ? LIMIT 1 OFFSET ?", (edge, MASS_EXPIRY)
        ).fetchone():
            return False
        with self._transaction():
            if not db.execute("SELECT 1 FROM peers WHERE peer IS NULL").fetchone():
                # An empty detached chat: it asks for the merge, also after a restart.
                db.execute("INSERT INTO peers(peer) VALUES (NULL)")
                self.leftovers.set()
            rows = db.execute(
                "SELECT rowid FROM messages WHERE rowid < ? LIMIT ?", (edge, ERASE_BATCH)
            ).fetchall()
            self._delete_with_tombstones(rows)
            self.deleted += len(rows)
        return True

    def _erase_expired(self) -> bool:
        db, edge = self._db, self._edge() << DATE_SHIFT
        if not db.execute("SELECT 1 FROM messages WHERE rowid < ?", (edge,)).fetchone():
            return False
        with self._transaction():
            self.deleted += db.execute(
                "DELETE FROM messages WHERE rowid IN"
                " (SELECT rowid FROM messages WHERE rowid < ? LIMIT ?)",
                (edge, ERASE_BATCH // 4),
            ).rowcount
        return True

    def _secure_text_deletion(self, on: bool) -> None:
        self._db.execute(
            "INSERT INTO messages_fts(messages_fts, rank) VALUES ('secure-delete', ?)", (on,)
        )

    def _merge_text_index(self) -> bool:
        """One bounded part of rewriting the text index. True when nothing is left to merge."""
        before = self._db.total_changes
        self._db.execute(
            "INSERT INTO messages_fts(messages_fts, rank) VALUES ('merge', ?)", (-MERGE_PAGES,)
        )
        return self._db.total_changes - before < 2  # as documented for the FTS5 command

    # --- scope ---------------------------------------------------------------------------------
    def apply_scope(self, peers: Collection[Peer], checked_at: int) -> None:
        """Hide chats that left the folder, add new ones, confirm the folder check."""
        db, keys = self._db, set(map(str, peers))
        with self._transaction():
            [retention] = db.execute("SELECT retention_days FROM meta").fetchone()
            if self._retention_days > retention or self._checked_ahead():
                # Messages may be missing below the former edge, or were deleted by a clock that
                # ran ahead: walk the whole history again.
                db.execute("DELETE FROM gaps")
                db.execute("UPDATE peers SET synced_at = NULL, head_id = 0")
                # Checks made in the future would look fresh for too long.
                db.execute(
                    "UPDATE messages SET verified_at = 0 WHERE verified_at > ?", (self._now(),)
                )
            owed = self._owed()
            known = set()
            for number, key in self._attached():
                if key not in keys or key in owed:
                    self._detach(number)
                else:
                    known.add(key)
            db.executemany(
                "INSERT INTO peers(peer) VALUES (?)", [(k,) for k in sorted(keys - known)]
            )
            db.execute(
                "UPDATE meta SET folder_checked_at = ?, retention_days = ?, closed = NULL",
                (checked_at, self._retention_days),
            )
            db.execute("DELETE FROM gaps WHERE hi_date < ?", (self._edge(),))

    def apply_chats(self, infos: Mapping[Peer, ChatInfo], checked_at: int) -> None:
        """Record access to each chat of the scope, which completes the verification."""
        db = self._db
        with self._transaction():
            for number, key in self._attached():
                info = infos.get(Peer.parse(key))
                [forum, readable] = db.execute(
                    "SELECT forum, checked_at IS NOT NULL FROM peers WHERE id = ?", (number,)
                ).fetchone()
                if info is None or info.noforwards:
                    if readable:
                        self._forget(number, key)
                    continue
                if readable and info.forum != bool(forum):
                    number = self._forget(number, key)  # stored topics mean nothing any more
                db.execute(
                    "UPDATE peers SET title = ?, forum = ?, username = ?, checked_at = ?"
                    " WHERE id = ?",
                    (
                        clean_label(info.title, MAX_TITLE) or key,
                        info.forum,
                        info.username,
                        checked_at,
                        number,
                    ),
                )
        self._denied -= {peer for peer, info in infos.items() if not info.noforwards}
        self._marker.unlink(missing_ok=True)

    # --- history -------------------------------------------------------------------------------
    def open_chats(self) -> list[Peer]:
        """Readable chats, the longest unsynchronized first."""
        rows = self._db.execute(
            "SELECT peer FROM peers WHERE checked_at IS NOT NULL ORDER BY synced_at, id"
        )
        return [Peer.parse(key) for (key,) in rows]

    def unfinished_chats(self) -> list[Peer]:
        """Chats with unread ranges. The one that got the least history so far comes first."""
        rows = self._db.execute(
            "SELECT peers.peer FROM gaps JOIN peers ON peers.id = gaps.peer"
            " WHERE checked_at IS NOT NULL GROUP BY peers.id ORDER BY max(hi_date) DESC, peers.id"
        )
        return [Peer.parse(key) for (key,) in rows]

    def next_gap(self, peer: Peer) -> HistoryGap | None:
        """The newest unread range."""
        row = self._db.execute(
            "SELECT lo_id, hi_id FROM gaps JOIN peers ON peers.id = gaps.peer"
            " WHERE peers.peer = ? ORDER BY hi_id DESC LIMIT 1",
            (str(peer),),
        ).fetchone()
        return HistoryGap(*row) if row else None

    def store_page(
        self, chat: ChatInfo, page: Page, asked_at: int, gap: HistoryGap | None = None
    ) -> Applied:
        """Apply the newest page, or the page right below `gap.hi_id`, with its progress."""
        below = gap.hi_id if gap else None
        rows = sorted(
            (
                raw
                for raw in page.messages
                if raw.peer == chat.peer and raw.id > 0 and (below is None or raw.id < below)
            ),
            key=lambda raw: raw.id,
            reverse=True,
        )
        # A page with foreign records proves nothing about the range it was asked for.
        proven = len(rows) == len(page.messages)
        ended = proven and page.ended
        with self._transaction():
            peer = self._row(chat.peer)
            if peer is None:  # revoked while the request was running
                return Applied()
            number, head = peer
            result = Applied(self._apply(number, chat, rows, asked_at))
            result.fresh = len(rows) if gap else sum(1 for raw in rows if raw.id > head)
            lowest = 0 if ended else rows[-1].id if rows else None
            if lowest is not None:
                result.suspects = self._missing(number, rows, lowest, below)
            if not proven or not (rows or ended):
                return result
            result.progressed = True
            finished = ended or rows[-1].date < self._edge()
            if gap is None:
                if rows and rows[-1].id > head and not finished:
                    self._db.execute(
                        "INSERT INTO gaps(peer, lo_id, hi_id, hi_date) VALUES (?, ?, ?, ?)",
                        (number, head, rows[-1].id, rows[-1].date),
                    )
                self._db.execute(
                    "UPDATE peers SET head_id = ?, synced_at = ? WHERE id = ?",
                    (max([head, *(raw.id for raw in rows[:1])]), asked_at, number),
                )
            elif finished or rows[-1].id <= gap.lo_id:
                self._db.execute(
                    "DELETE FROM gaps WHERE peer = ? AND hi_id = ?", (number, gap.hi_id)
                )
            else:
                self._db.execute(
                    "UPDATE gaps SET hi_id = ?, hi_date = ? WHERE peer = ? AND hi_id = ?",
                    (rows[-1].id, rows[-1].date, number, gap.hi_id),
                )
            return result

    def store_exact(
        self, chat: ChatInfo, answer: Mapping[int, RawMessage | None], asked_at: int
    ) -> Applied:
        """Apply `Source.get`. Only an explicit None deletes; foreign records are ignored."""
        with self._transaction():
            peer = self._row(chat.peer)
            if peer is None:
                return Applied()
            rows = [
                raw
                for key, raw in answer.items()
                if raw is not None and raw.peer == chat.peer and raw.id == key
            ]
            stored = self._apply(peer[0], chat, rows, asked_at)
            for key, raw in answer.items():
                if raw is None:
                    self._delete(peer[0], key)
            return Applied(stored)

    def oldest_checked(
        self, peers: Iterable[ChatInfo], before: int, unanswered: Mapping[Peer, int]
    ) -> tuple[int, ChatInfo, list[int]] | None:
        """Time of the oldest individual check, its chat and up to 100 IDs to check next.

        `unanswered` skips that many of the oldest rows, which stayed unknown in this cycle.
        """
        best: tuple[int, ChatInfo, list[int]] | None = None
        for chat in peers:
            rows = self._db.execute(
                "SELECT verified_at, message_id FROM messages"
                " WHERE peer = (SELECT id FROM peers WHERE peer = ?) AND verified_at < ?"
                " ORDER BY verified_at, date, rowid LIMIT ? OFFSET ?",
                (str(chat.peer), before, BATCH, unanswered.get(chat.peer, 0)),
            ).fetchall()
            if rows and (best is None or rows[0][0] < best[0]):
                best = rows[0][0], chat, [message_id for _, message_id in rows]
        return best

    def pending(self) -> int:
        """Readable chats whose history is not complete yet."""
        [count] = self._db.execute(
            "SELECT count(*) FROM peers WHERE checked_at IS NOT NULL AND"
            " (synced_at IS NULL OR EXISTS (SELECT 1 FROM gaps WHERE gaps.peer = peers.id))"
        ).fetchone()
        return int(count)

    # --- inside a transaction ------------------------------------------------------------------
    def _attached(self) -> list[tuple[int, str]]:
        """(number, key) of every chat of the scope."""
        return self._db.execute("SELECT id, peer FROM peers WHERE peer IS NOT NULL").fetchall()

    def _any_attached_message(self) -> bool:
        [found] = self._db.execute(
            "SELECT EXISTS (SELECT 1 FROM peers WHERE peer IS NOT NULL AND"
            " EXISTS (SELECT 1 FROM messages WHERE messages.peer = peers.id))"
        ).fetchone()
        return bool(found)

    def _checked_ahead(self) -> bool:
        """Something was checked later than now: the clock was wrong then or is wrong now."""
        limit = self._now() + CLOCK_SKEW
        [found] = self._db.execute(
            "SELECT EXISTS (SELECT 1 FROM meta WHERE folder_checked_at > ?) OR"
            " EXISTS (SELECT 1 FROM peers WHERE peer IS NOT NULL AND (synced_at > ? OR"
            " EXISTS (SELECT 1 FROM messages WHERE peer = peers.id AND verified_at > ?)))",
            (limit, limit, limit),
        ).fetchone()
        return bool(found)

    def _owed(self) -> set[str]:
        """Chats whose revocation could not be saved before."""
        try:
            return set(self._marker.read_text().split())
        except FileNotFoundError:
            return set()

    def _row(self, peer: Peer) -> tuple[int, int] | None:
        """(number, head_id) of a readable chat."""
        row: tuple[int, int] | None = self._db.execute(
            "SELECT id, head_id FROM peers WHERE peer = ? AND checked_at IS NOT NULL",
            (str(peer),),
        ).fetchone()
        return row

    def _detach(self, number: int) -> None:
        """Hide a chat at once, whatever its size. `erase_step` removes its messages."""
        db = self._db
        [count] = db.execute("SELECT count(*) FROM messages WHERE peer = ?", (number,)).fetchone()
        db.execute("DELETE FROM gaps WHERE peer = ?", (number,))
        if count == 0:
            db.execute("DELETE FROM peers WHERE id = ?", (number,))
            return
        db.execute(
            "UPDATE peers SET peer = NULL, title = NULL, username = NULL, checked_at = NULL,"
            " synced_at = NULL WHERE id = ?",
            (number,),
        )
        self.deleted += count
        self.leftovers.set()

    def _forget(self, number: int, key: str) -> int:
        """Drop everything known about a chat of the scope. Returns its new number."""
        self._detach(number)
        fresh = self._db.execute("INSERT INTO peers(peer) VALUES (?)", (key,)).lastrowid
        assert fresh is not None  # noqa: S101 - an INSERT always sets it
        return fresh

    def _delete(self, number: int, message_id: int) -> None:
        """Remove a message that is gone or may no longer be stored."""
        deleted = self._db.execute(
            "DELETE FROM messages WHERE peer = ? AND message_id = ?", (number, message_id)
        ).rowcount
        self.deleted += deleted
        self.revision += deleted

    def _missing(
        self, number: int, rows: Sequence[RawMessage], lowest: int, below: int | None
    ) -> tuple[int, ...]:
        """Known IDs from `lowest` up that the page should have contained."""
        found = self._db.execute(
            "SELECT message_id FROM messages WHERE peer = ? AND message_id >= ?"
            " AND message_id < ? ORDER BY message_id DESC LIMIT ?",
            (number, lowest, below or 2**63 - 1, len(rows) + BATCH),
        )
        present = {raw.id for raw in rows}
        return tuple(key for (key,) in found if key not in present)[:BATCH]

    def _apply(self, number: int, chat: ChatInfo, rows: Iterable[RawMessage], asked_at: int) -> int:
        """Upsert admitted messages, delete those that may no longer be stored. Returns upserts."""
        db, stored, edge = self._db, 0, self._edge()
        for raw in rows:
            message = admit(raw, chat, media=False)
            if message is None or message.date < edge:
                self._delete(number, raw.id)
                continue
            stored += 1
            details = (
                message.author,
                message.edited_at,
                message.topic_id,
                message.reply_to,
                asked_at,
            )
            known = db.execute(
                "SELECT rowid, date, text FROM messages WHERE peer = ? AND message_id = ?",
                (number, message.id),
            ).fetchone()
            if known and known[1] == message.date:
                db.execute(
                    "UPDATE messages SET author = ?, edited_at = ?, topic_id = ?, reply_to = ?,"
                    " verified_at = ? WHERE rowid = ?",
                    (*details, known[0]),
                )
                if known[2] != message.text:
                    db.execute(
                        "UPDATE messages SET text = ? WHERE rowid = ?", (message.text, known[0])
                    )
                continue
            self._delete(number, message.id)
            first = message.date << DATE_SHIFT
            [last] = db.execute(
                "SELECT max(rowid) FROM messages WHERE rowid >= ? AND rowid < ?",
                (first, first + (1 << DATE_SHIFT)),
            ).fetchone()
            db.execute(
                "INSERT INTO messages(rowid, peer, message_id, date, text, author, edited_at,"
                " topic_id, reply_to, verified_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    first if last is None else last + 1,
                    number,
                    message.id,
                    message.date,
                    message.text,
                    *details,
                ),
            )
        return stored
