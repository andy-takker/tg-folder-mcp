"""The local text index: reading, writing, diagnostics and removal."""

import contextlib
import fcntl
import os
import sqlite3
from pathlib import Path

from tg_folder.adapters.index.last_cycle import LAST_CYCLE
from tg_folder.adapters.index.reader import (
    ACCESS_TTL,
    IndexBackend,
    connect,
    read_identity,
    suspended,
)
from tg_folder.adapters.index.writer import (
    APPLICATION_ID,
    CLOCK_SKEW,
    DATABASE,
    JOURNAL,
    LOCK,
    SCHEMA_VERSION,
    SUSPENDED,
    IndexWriter,
    header_ids,
)
from tg_folder.adapters.storage.private_files import (
    OwnerLock,
    UnsafePath,
    check_private_dir,
    check_private_file,
)
from tg_folder.domains.entities.errors import ToolError

__all__ = ["IndexBackend", "IndexWriter", "diagnose", "purge", "read_profile_id"]


def read_profile_id(directory: Path) -> str | None:
    """Random local ID of the profile that owns the index, or None when it cannot be read."""
    try:
        return read_identity(directory)[0]
    except ToolError:
        return None


def _writer_active(directory: Path) -> bool:
    try:
        fd = os.open(directory / LOCK, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError:
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except OSError:
        return True
    finally:
        os.close(fd)
    return False


def diagnose(directory: Path, now: float) -> dict[str, object]:
    """Numbers and codes only: no names, texts, keys or profile ID.

    `problems` is empty for a usable index. Codes: `missing`, `permissions`, `format`,
    `unreadable`, `clock`, `index_expired`, `suspended` (a loss of access could not be saved),
    `syncing` (some readable chat was never loaded) and the code that closed the index.
    """
    report: dict[str, object] = {}
    try:
        check_private_dir(directory)
        check_private_file(directory / DATABASE)
    except UnsafePath:
        return {"problems": ["permissions" if directory.exists() else "missing"]}
    except FileNotFoundError:
        return {"problems": ["missing"]}
    report["writer_active"] = _writer_active(directory)
    try:
        with contextlib.closing(connect(directory)) as db:
            application, version = header_ids(db)
            if (application, version) != (APPLICATION_ID, SCHEMA_VERSION):
                return report | {"problems": ["format"]}
            db.execute("BEGIN")
            synthetic, retention_days, checked_at, closed = db.execute(
                "SELECT synthetic, retention_days, folder_checked_at, closed FROM meta"
            ).fetchone()
            chats, readable, unsynced, oldest = db.execute(
                "SELECT count(*), count(checked_at),"
                " count(*) FILTER (WHERE checked_at IS NOT NULL AND synced_at IS NULL),"
                " min(synced_at) FILTER (WHERE checked_at IS NOT NULL) FROM peers"
                " WHERE peer IS NOT NULL"
            ).fetchone()
            [gaps] = db.execute("SELECT count(DISTINCT peer) FROM gaps").fetchone()
            messages, erasing = db.execute(
                "SELECT count(peers.peer), count(*) - count(peers.peer)"
                " FROM messages JOIN peers ON peers.id = messages.peer"
            ).fetchone()
    except ToolError, sqlite3.Error, TypeError:
        return report | {"problems": ["unreadable"]}
    age = None if checked_at is None else int(now) - checked_at
    problems = []
    if closed is not None:
        problems.append(closed)
    elif age is not None and age < -CLOCK_SKEW and not synthetic:
        problems.append("clock")
    elif age is None or (age >= ACCESS_TTL and not synthetic):
        problems.append("index_expired")
    if suspended(directory):
        problems.append("suspended")
    if unsynced:
        problems.append("syncing")
    return report | {
        "schema_version": version,
        "synthetic": bool(synthetic),
        "retention_days": retention_days,
        "folder_age_s": age,
        "data_age_s": None if oldest is None else int(now) - oldest,
        "chats": chats,
        "chats_unreadable": chats - readable,
        "chats_unsynced": unsynced,
        "chats_incomplete": gaps,
        "messages": messages,
        "messages_to_erase": erasing,
        "problems": problems,
    }


def _is_index(path: Path) -> bool:
    """Look at the file header, so that a damaged index can still be removed."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError:
        return False
    with os.fdopen(fd, "rb") as file:
        head = file.read(100)
    return head[:16] == b"SQLite format 3\0" and head[68:72] == APPLICATION_ID.to_bytes(4, "big")


def purge(directory: Path) -> None:
    """Remove the files of an index, and the directory when nothing else is in it."""
    path = check_private_dir(directory)
    if not _is_index(path / DATABASE):
        raise ToolError("index_unavailable", "This directory does not contain an index.")
    with OwnerLock(path / LOCK):
        # While the database exists, an interrupted purge can be repeated.
        for name in (LAST_CYCLE, JOURNAL, DATABASE, SUSPENDED, LOCK):
            (path / name).unlink(missing_ok=True)
    with contextlib.suppress(OSError):
        path.rmdir()
