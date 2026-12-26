"""The private journal of the bot: binding, questions, answers and processed updates.

token        the bot token, 0600
bot.sqlite   everything else, 0600; secure_delete overwrites removed content with zeros
bot.lock     held by the single process that uses the bot

Life of a question: `pending` -> `answered` | `expired` | `delivery_unknown` | `closed`. Only
`pending` and `answered` rows have content. A final row disappears a day after it became final.
"""

import json
import os
import re
import secrets
import sqlite3
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from ..errors import ToolError
from ..fsutil import OwnerLock, check_private_file, write_private

DATABASE = "bot.sqlite"
TOKEN = "token"  # noqa: S105 - a file name
LOCK = "bot.lock"
SCHEMA_VERSION = 1

QUESTION_TTL = 8 * 3600
FINAL_TTL = 24 * 3600
TELEGRAM_TTL = 24 * 3600  # Telegram drops undelivered updates after this time
UPDATE_TTL = 2 * TELEGRAM_TTL
DATE_SLACK = 1  # message dates are whole seconds
BUSY_S = 0.5  # the event loop stands still while SQLite waits for a reader
OFFSET_TTL = 3 * 24 * 3600

_TOKEN = re.compile(r"([1-9][0-9]{0,18}):[A-Za-z0-9_-]{20,100}", re.ASCII)
_CHOICE = re.compile(r"([1-9]) *\.?", re.ASCII)

_SCHEMA = f"""
BEGIN;
CREATE TABLE binding (
    one INTEGER PRIMARY KEY CHECK (one = 1),
    bot_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    chat_id INTEGER NOT NULL,
    generation INTEGER NOT NULL
) STRICT;
CREATE TABLE questions (
    request_id TEXT PRIMARY KEY,
    profile TEXT NOT NULL,
    op_id TEXT NOT NULL,
    generation INTEGER NOT NULL,
    status TEXT NOT NULL,
    question TEXT,
    options TEXT,
    message_id INTEGER,
    created_at INTEGER NOT NULL,
    expires_at INTEGER NOT NULL,
    answered_at INTEGER,
    answer_index INTEGER,
    answer TEXT,
    delivered INTEGER NOT NULL DEFAULT 0,
    delete_at INTEGER,
    UNIQUE (profile, op_id)
) STRICT;
CREATE INDEX question_message ON questions (message_id);
CREATE TABLE notifications (
    id TEXT PRIMARY KEY,
    profile TEXT NOT NULL,
    op_id TEXT NOT NULL,
    status TEXT NOT NULL,
    created_at INTEGER NOT NULL,
    UNIQUE (profile, op_id)
) STRICT;
CREATE TABLE updates (
    bot_id INTEGER NOT NULL,
    update_id INTEGER NOT NULL,
    processed_at INTEGER NOT NULL,
    PRIMARY KEY (bot_id, update_id)
) STRICT, WITHOUT ROWID;
CREATE TABLE polling (
    bot_id INTEGER PRIMARY KEY,
    next_offset INTEGER NOT NULL,
    updated_at INTEGER NOT NULL
) STRICT;
PRAGMA user_version = {SCHEMA_VERSION};
COMMIT;
"""


@dataclass(frozen=True, slots=True)
class Binding:
    bot_id: int
    user_id: int
    chat_id: int
    generation: int


@dataclass(frozen=True, slots=True)
class Reply:
    """A message of the owner that answers one message of the bot."""

    message_id: int
    text: str
    date: int  # when Telegram received it


@dataclass(frozen=True, slots=True)
class Question:
    request_id: str
    status: str
    question: str | None
    options: list[str] | None
    expires_at: int
    answered_at: int | None
    answer_index: int | None
    answer: str | None
    delivered: bool


@dataclass(frozen=True, slots=True)
class Notification:
    id: str
    status: str


def lock(directory: Path) -> OwnerLock:
    return OwnerLock(directory / LOCK)


def token_bot_id(token: str) -> int | None:
    """A token starts with the ID of its bot. None when the text is not a token."""
    match = _TOKEN.fullmatch(token)
    return int(match[1]) if match else None


def save_token(directory: Path, token: str) -> None:
    write_private(directory / TOKEN, token.encode())


def load_token(directory: Path) -> str:
    path = directory / TOKEN
    try:
        check_private_file(path)
        token = path.read_text("ascii").strip()
    except FileNotFoundError, UnicodeDecodeError:
        token = ""
    if token_bot_id(token) is None:
        raise ToolError("auth_required", "Run `tg-folder bot init` in a terminal first.")
    return token


def cut(text: str, units: int) -> str:
    """Limit the length in UTF-16 units, which is how Telegram counts characters."""
    return text.encode("utf-16-le")[: units * 2].decode("utf-16-le", "ignore")


class Store:
    def __init__(self, directory: Path) -> None:
        path = directory / DATABASE
        # Create the file first: the journal inherits its mode.
        os.close(os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600))
        check_private_file(path)
        self._db = sqlite3.connect(path, isolation_level=None, timeout=BUSY_S)
        self._db.row_factory = sqlite3.Row
        # A rollback journal is deleted after each commit; a WAL would keep removed content.
        self._db.execute("PRAGMA journal_mode = DELETE")
        self._db.execute("PRAGMA synchronous = FULL")
        self._db.execute("PRAGMA secure_delete = ON")
        self._db.execute("PRAGMA temp_store = MEMORY")
        version = self._db.execute("PRAGMA user_version").fetchone()[0]
        if version == 0:
            self._db.executescript(_SCHEMA)
        elif version != SCHEMA_VERSION:
            self._db.close()
            raise ToolError("io_error", "The bot journal has an unsupported version.")

    def close(self) -> None:
        self._db.close()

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

    # Binding

    def binding(self) -> Binding | None:
        row = self._db.execute(
            "SELECT bot_id, user_id, chat_id, generation FROM binding"
        ).fetchone()
        return Binding(*row) if row else None

    def bind(self, bot_id: int, user_id: int, chat_id: int, now: int) -> None:
        """Replace the owner. Everything asked under the previous binding loses its content."""
        with self._transaction():
            self._db.execute(
                "UPDATE questions SET status = 'closed', question = NULL, options = NULL,"
                " answer = NULL, answer_index = NULL, delete_at = ?"
                " WHERE status IN ('pending', 'answered')",
                (now + FINAL_TTL,),
            )
            self._db.execute(
                "INSERT INTO binding VALUES (1, ?, ?, ?, 1) ON CONFLICT DO UPDATE SET"
                " bot_id = excluded.bot_id, user_id = excluded.user_id,"
                " chat_id = excluded.chat_id, generation = generation + 1",
                (bot_id, user_id, chat_id),
            )

    # Questions

    def recover(self, now: int) -> None:
        """After a crash nobody knows whether an unconfirmed message was sent."""
        with self._transaction():
            self._db.execute(
                "UPDATE questions SET status = 'delivery_unknown', question = NULL,"
                " options = NULL, delete_at = ?"
                " WHERE status = 'pending' AND message_id IS NULL",
                (now + FINAL_TTL,),
            )
            self._db.execute(
                "UPDATE notifications SET status = 'delivery_unknown' WHERE status = 'sending'"
            )

    def purge(self, now: int, read_until: int) -> list[str]:
        """Apply all time limits. Returns the questions that have just expired.

        A question expires only when every reply sent before its deadline has been read
        (`read_until`), or when Telegram no longer keeps such a reply.
        """
        with self._transaction():
            expired = self._db.execute(
                "UPDATE questions SET status = 'expired', question = NULL, options = NULL,"
                " delete_at = ? WHERE status = 'pending'"
                " AND (expires_at + ? < ? OR expires_at <= ?) RETURNING request_id",
                (now + FINAL_TTL, DATE_SLACK, read_until, now - TELEGRAM_TTL),
            ).fetchall()
            self._db.execute("DELETE FROM questions WHERE delete_at <= ?", (now,))
            self._db.execute("DELETE FROM notifications WHERE created_at <= ?", (now - FINAL_TTL,))
            self._db.execute("DELETE FROM updates WHERE processed_at <= ?", (now - UPDATE_TTL,))
        return [row[0] for row in expired]

    def _question(self, where: str, *values: str | int) -> Question | None:
        row = self._db.execute(
            "SELECT request_id, status, question, options, expires_at, answered_at,"  # noqa: S608
            f" answer_index, answer, delivered FROM questions WHERE {where}",
            values,
        ).fetchone()
        if row is None:
            return None
        fields = dict(row)
        fields["options"] = json.loads(row["options"]) if row["options"] else None
        fields["delivered"] = bool(row["delivered"])
        return Question(**fields)

    def question(self, profile: str, request_id: str, now: int) -> Question | None:
        """The question unless its time is over, even when it could not be purged yet."""
        return self._question(
            "profile = ? AND request_id = ? AND (delete_at IS NULL OR delete_at > ?)",
            profile,
            request_id,
            now,
        )

    def question_by_operation(self, profile: str, op_id: str) -> Question | None:
        return self._question("profile = ? AND op_id = ?", profile, op_id)

    def open_questions(self, profile: str) -> int:
        row = self._db.execute(
            "SELECT count(*) FROM questions WHERE profile = ? AND status = 'pending'", (profile,)
        ).fetchone()
        return int(row[0])

    def next_deadline(self) -> int | None:
        """The moment from which reading all updates settles the oldest open question."""
        row = self._db.execute(
            "SELECT min(expires_at) FROM questions WHERE status = 'pending'"
        ).fetchone()
        return None if row[0] is None else int(row[0]) + DATE_SLACK + 1

    def add_question(
        self,
        profile: str,
        op_id: str,
        question: str,
        options: list[str] | None,
        generation: int,
        now: int,
    ) -> tuple[str, int]:
        """Record a question before it is sent. Returns its request ID and expiry."""
        request_id = secrets.token_hex(16)
        expires_at = now + QUESTION_TTL
        self._db.execute(
            "INSERT INTO questions (request_id, profile, op_id, generation, status, question,"
            " options, created_at, expires_at) VALUES (?, ?, ?, ?, 'pending', ?, ?, ?, ?)",
            (
                request_id,
                profile,
                op_id,
                generation,
                question,
                json.dumps(options, ensure_ascii=False) if options else None,
                now,
                expires_at,
            ),
        )
        return request_id, expires_at

    def confirm_question(self, request_id: str, message_id: int) -> None:
        self._db.execute(
            "UPDATE questions SET message_id = ? WHERE request_id = ?", (message_id, request_id)
        )

    def doubt_question(self, request_id: str, now: int) -> None:
        self._db.execute(
            "UPDATE questions SET status = 'delivery_unknown', question = NULL, options = NULL,"
            " delete_at = ? WHERE request_id = ?",
            (now + FINAL_TTL, request_id),
        )

    def drop_question(self, request_id: str) -> None:
        self._db.execute("DELETE FROM questions WHERE request_id = ?", (request_id,))

    def mark_delivered(self, request_id: str) -> None:
        self._db.execute("UPDATE questions SET delivered = 1 WHERE request_id = ?", (request_id,))

    # Notifications. Their text is never stored.

    def notification_by_operation(self, profile: str, op_id: str) -> Notification | None:
        row = self._db.execute(
            "SELECT id, status FROM notifications WHERE profile = ? AND op_id = ?",
            (profile, op_id),
        ).fetchone()
        return Notification(*row) if row else None

    def add_notification(self, profile: str, op_id: str, now: int) -> str:
        identifier = secrets.token_hex(8)
        self._db.execute(
            "INSERT INTO notifications VALUES (?, ?, ?, 'sending', ?)",
            (identifier, profile, op_id, now),
        )
        return identifier

    def finish_notification(self, identifier: str, status: str) -> None:
        self._db.execute("UPDATE notifications SET status = ? WHERE id = ?", (status, identifier))

    def drop_notification(self, identifier: str) -> None:
        self._db.execute("DELETE FROM notifications WHERE id = ?", (identifier,))

    # Updates

    def next_offset(self, bot_id: int, now: int) -> int | None:
        """None restarts from the oldest waiting update.

        After a quiet week Telegram continues from a random update ID, possibly a lower one, and
        an old offset would hide it.
        """
        row = self._db.execute(
            "SELECT next_offset FROM polling WHERE bot_id = ? AND updated_at > ?",
            (bot_id, now - OFFSET_TTL),
        ).fetchone()
        return int(row[0]) if row else None

    def apply(self, bot_id: int, updates: Iterable[tuple[int, Reply | None]], now: int) -> set[str]:
        """Record updates, their answers and the next offset in one transaction.

        Returns the answered questions.
        """
        answered = set()
        last = None
        with self._transaction():
            for update_id, reply in updates:
                last = update_id if last is None else max(last, update_id)
                fresh = self._db.execute(
                    "INSERT OR IGNORE INTO updates VALUES (?, ?, ?)", (bot_id, update_id, now)
                ).rowcount
                if fresh and reply is not None and (request_id := self._answer(reply, now)):
                    answered.add(request_id)
            if last is not None:
                self._db.execute(
                    "INSERT OR REPLACE INTO polling VALUES (?, ?, ?)", (bot_id, last + 1, now)
                )
        return answered

    def _answer(self, reply: Reply, now: int) -> str | None:
        row = self._db.execute(
            "SELECT request_id, options FROM questions WHERE message_id = ?"
            " AND status = 'pending' AND expires_at + ? >= ?"
            " AND generation = (SELECT generation FROM binding)",
            (reply.message_id, DATE_SLACK, reply.date),
        ).fetchone()
        if row is None:
            return None
        options = json.loads(row["options"]) if row["options"] else []
        choice = _CHOICE.fullmatch(reply.text)
        index = int(choice[1]) if choice and int(choice[1]) <= len(options) else None
        self._db.execute(
            "UPDATE questions SET status = 'answered', answer_index = ?, answer = ?,"
            " answered_at = ?, delete_at = ? WHERE request_id = ?",
            (
                index,
                reply.text if index is None else options[index - 1],
                reply.date,
                now + FINAL_TTL,
                row["request_id"],
            ),
        )
        return str(row["request_id"])


def counts(directory: Path, now: int) -> dict[str, object]:
    """Aggregates for `bot status`. Reads beside a running broker and changes nothing."""
    path = directory / DATABASE
    try:
        check_private_file(path)
    except FileNotFoundError:
        return {"paired": False}
    db = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)
    try:
        paired = db.execute("SELECT count(*) FROM binding").fetchone()[0] == 1
        questions = dict(
            db.execute(
                "SELECT status, count(*) FROM questions"
                " WHERE delete_at IS NULL OR delete_at > ? GROUP BY status",
                (now,),
            ).fetchall()
        )
        notifications = db.execute("SELECT count(*) FROM notifications").fetchone()[0]
    finally:
        db.close()
    return {"paired": paired, "questions": questions, "notifications": notifications}
