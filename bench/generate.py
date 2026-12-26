"""Deterministic synthetic Russian and English chats for the benchmark.

The same seed gives the same chats, texts and offsets; dates end at `now` so that the retention
window and the default time ranges of the tools apply. Everything that knows the product's index
writer or its schema is here.
"""

import contextlib
import random
import sqlite3
from collections.abc import Callable, Iterator, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from tg_folder.adapters.storage.private_files import make_private_dir, write_private_json
from tg_folder.adapters.storage.profile import save_profile
from tg_folder.domains.entities.profile import Profile, Secret
from tg_folder.domains.entities.telegram import ChatInfo, Peer, RawMessage

SEED = 20_261_226
MESSAGES = 100_000
CHATS = 25
DAYS = 14
# The data ends inside the window, so a long run does not push its oldest part out of it.
SPAN_DAYS = DAYS - 0.5
PROFILE_ID = "fake-bench"
FOLDER_ID = 7
ACCOUNT = 9001
LONG_CHARS = 4000  # close to Telegram's limit

FREQUENT = "релиз"  # about every tenth message
RARE = "квазар"  # 20 messages
ABSENT = "несуществующее"  # no message
NO_BOUNDARY = "сервер@"  # many candidates, none passes the boundary check

_RUSSIAN = (  # noqa: SIM905
    "задача сборка сервер клиент ошибка тайм-аут повтор запрос ответ очередь таблица индекс "
    "миграция проверка тест отчёт метрика кэш память диск сеть поток версия ветка изменение "
    "обсуждение решение предложение вопрос срок план демо ревью договорились отложили проверим "
    "сегодня завтра после перед без для пока уже ещё нужно можно нельзя работает падает"
).split()
_ENGLISH = (  # noqa: SIM905
    "deploy build server client error timeout retry request response queue table index "
    "migration check test report metric cache memory disk network stream version branch change "
    "discussion decision proposal question deadline plan demo review agreed postponed verify "
    "today tomorrow after before without for still already need can cannot works fails"
).split()
_AUTHORS = ("Аня", "Борис", "Вера", "Глеб", "Dana", "Egor", "Fiona", "Gleb")

type Found = dict[Peer, list[RawMessage]]


def chats(count: int = CHATS) -> list[ChatInfo]:
    return [ChatInfo(Peer("channel", 2001 + n), f"Synthetic chat {n + 1}") for n in range(count)]


def messages(
    count: int,
    *,
    now: int,
    seed: int = SEED,
    chat_count: int = CHATS,
    weights: Sequence[float] | None = None,
    long_texts: bool = False,
    span_days: float = SPAN_DAYS,
) -> Found:
    """`count` messages spread evenly over `span_days`, oldest first within each chat."""
    rng = random.Random(seed)
    peers = [chat.peer for chat in chats(chat_count)]
    found: Found = {peer: [] for peer in peers}
    span = int(span_days * 86_400)
    rare_every = max(count // 20, 1)
    for n in range(count):
        peer = rng.choice(peers) if weights is None else rng.choices(peers, weights)[0]
        words = rng.choices(_RUSSIAN if rng.random() < 0.7 else _ENGLISH, k=rng.randint(5, 30))
        if rng.random() < 0.1:
            words.insert(rng.randrange(len(words)), FREQUENT)
        if rng.random() < 0.02:
            words.insert(0, f"API-{rng.randint(100, 499)}")
        if n % rare_every == rare_every // 2:
            words.append(RARE)
        if long_texts:
            while sum(map(len, words)) + len(words) < LONG_CHARS:
                words += rng.choices(_RUSSIAN, k=50)
        rows = found[peer]
        rows.append(
            RawMessage(
                peer,
                len(rows) + 1,
                now - span + (n + 1) * span // count,
                " ".join(words),
                author=rng.choice(_AUTHORS),
            )
        )
    return found


@contextlib.contextmanager
def index_writer(
    directory: Path, clock: Callable[[], float], *, retention_days: int = DAYS
) -> Iterator[Any]:
    from tg_folder.adapters.index.writer import IndexWriter

    with IndexWriter(
        directory,
        profile_id=PROFILE_ID,
        folder_id=FOLDER_ID,
        retention_days=retention_days,
        clock=clock,
    ) as writer:
        yield writer


def verify_access(writer: Any, infos: list[ChatInfo], now: int) -> None:
    """A successful check of the folder and the listed chats."""
    writer.apply_scope([chat.peer for chat in infos], now)
    writer.apply_chats({chat.peer: chat for chat in infos}, now)


def erase(writer: Any) -> None:
    """Remove what is already hidden from readers, then compact the file, as `sync` does."""
    while writer.erase_step():
        pass
    writer.compact()


def add_messages(writer: Any, chat: ChatInfo, rows: list[RawMessage], head: int, now: int) -> None:
    """Store `rows` (oldest first) as the newest page above message `head`, without a gap."""
    from tg_folder.domains.entities.index import HistoryGap
    from tg_folder.domains.interfaces.source import Page

    writer.store_page(chat, Page(rows[::-1], chat), now)
    # The page leaves "between head and its oldest row" open; the end of history closes that.
    writer.store_page(chat, Page([], chat, ended=True), now, HistoryGap(head, rows[0].id))


def write_index(directory: Path, found: Found, now: int) -> None:
    infos = chats(len(found))
    with index_writer(directory, lambda: now) as writer:
        verify_access(writer, infos, now)
        for chat in infos:
            if rows := found[chat.peer]:
                add_messages(writer, chat, rows, 0, now)


def refresh_index(directory: Path, now: int, *, chat_count: int = CHATS) -> None:
    """The index refuses to answer 15 minutes after its last access check."""
    with index_writer(directory, lambda: now) as writer:
        verify_access(writer, chats(chat_count), now)


def _update(directory: Path, statement: str, *values: int) -> int:
    """Age rows directly: no writer operation can move a check into the past."""
    with contextlib.closing(sqlite3.connect(directory / "index.sqlite")) as db, db:
        return db.execute(statement, values).rowcount


def age_verification(directory: Path, seconds: int, *, keep_newest: int = 0) -> int:
    """Pretend that every row but the newest `keep_newest` of each chat was checked long ago."""
    return _update(
        directory,
        "UPDATE messages SET verified_at = verified_at - ? WHERE rowid IN (SELECT rowid FROM"
        " (SELECT rowid, row_number() OVER (PARTITION BY peer ORDER BY message_id DESC) AS n"
        " FROM messages) WHERE n > ?)",
        seconds,
        keep_newest,
    )


def unverified_since(directory: Path, moment: int) -> int:
    uri = (directory / "index.sqlite").as_uri() + "?mode=ro"
    with contextlib.closing(sqlite3.connect(uri, uri=True, timeout=30)) as db:
        [count] = db.execute(
            "SELECT count(*) FROM messages WHERE verified_at < ?", (moment,)
        ).fetchone()
    return int(count)


def write_profile(directory: Path) -> None:
    path = make_private_dir(directory)
    save_profile(Profile(path, PROFILE_ID, ACCOUNT, FOLDER_ID), Secret(1, "synthetic", "synthetic"))


def _iso(moment: int) -> str:
    return datetime.fromtimestamp(moment, UTC).isoformat()


def world(found: Found, *, now: int, file_bytes: int) -> tuple[dict[str, Any], int]:
    """The chats for the fake Telegram in fixture format, plus one document and its ID."""
    infos = chats(len(found))
    first = infos[0].peer
    document_id = len(found[first]) + 1
    records = [
        {
            "chat": str(row.peer),
            "message_id": str(row.id),
            "date": _iso(row.date),
            "text": row.text,
            "author": row.author,
        }
        for rows in found.values()
        for row in rows
    ]
    records.append(
        {
            "chat": str(first),
            "message_id": str(document_id),
            "date": _iso(now),
            "text": "",
            "media": {"kind": "document", "name": "synthetic.bin", "size": file_bytes},
        }
    )
    fixture = {
        "clock": _iso(now),
        "real_clock": True,
        "account": f"user:{ACCOUNT}",
        "folder": {
            "id": FOLDER_ID,
            "title": "Synthetic folder",
            "include_peers": [str(chat.peer) for chat in infos],
        },
        "chats": {str(chat.peer): {"name": chat.title} for chat in infos},
        "messages": records,
    }
    return fixture, document_id


def write_world(path: Path, found: Found, *, now: int, file_bytes: int) -> int:
    """Returns the message ID of the document."""
    fixture, document_id = world(found, now=now, file_bytes=file_bytes)
    write_private_json(path, fixture)
    return document_id
