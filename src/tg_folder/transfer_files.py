"""The download directory: unfinished parts, their checkpoints and publication.

.lock                          held by the single owner of the directory
.<job>.part, .<job>.json       unfinished data and its verified prefix
.<job>.json                    name and digest of a finished file
<date>-<job>[-n].<ext>         finished files, never changed or removed here

Every name is generated here and every access is relative to one directory descriptor.
"""

import contextlib
import hashlib
import json
import os
import re
import stat
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

from .errors import ToolError
from .fsutil import OwnerLock, make_private_dir
from .source import BLOCK

VERSION = 1
MAX_AGE_S = 24 * 3600
READ_CHUNK = 1024 * 1024
MAX_CHECKPOINT = 1024

_OWN = re.compile(r"\.([0-9a-f]{16})\.(?:part|json|json\.tmp)")
_FINAL = re.compile(r"[0-9]{8}-([0-9a-f]{16})(?:-[0-9])?\.[a-z0-9]{2,5}")
_HASH = re.compile(r"[0-9a-f]{64}")

_BY_MIME = {
    "application/json": ".json",
    "application/pdf": ".pdf",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation": ".pptx",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": ".xlsx",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": ".docx",
    "application/zip": ".zip",
    "audio/mp4": ".m4a",
    "audio/mpeg": ".mp3",
    "audio/ogg": ".ogg",
    "image/gif": ".gif",
    "image/heic": ".heic",
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
    "text/csv": ".csv",
    "text/markdown": ".md",
    "text/plain": ".txt",
    "video/mp4": ".mp4",
    "video/quicktime": ".mov",
    "video/webm": ".webm",
}
_BY_NAME = {ext: ext for ext in _BY_MIME.values()} | {
    ext: ext for ext in (".7z", ".diff", ".gz", ".jpeg", ".log", ".patch", ".tar", ".yaml", ".yml")
}

type Inode = tuple[int, int]


def safe_extension(name: str | None, mime: str | None) -> str:
    """One of our own constants. The server name only selects it."""
    by_name = _BY_NAME.get(PurePosixPath(name or "").suffix.lower())
    return by_name or _BY_MIME.get(mime or "", ".bin")


def _inode(info: os.stat_result) -> Inode:
    return info.st_dev, info.st_ino


@dataclass(frozen=True, slots=True)
class Checkpoint:
    """A verified prefix of a part, or a whole finished file when `name` is set.

    `key` is a salted hash of the attachment identity.
    """

    key: str
    size: int
    offset: int
    prefix: str
    name: str | None = None


@dataclass(frozen=True, slots=True)
class Finished:
    name: str
    sha256: str
    stamp: tuple[int, ...]


class Part:
    """An open file with the hash of its first `done` bytes."""

    def __init__(self, fd: int, name: str) -> None:
        self.fd = fd
        self.name = name
        self.done = 0
        self._hash = hashlib.sha256()

    def append(self, block: bytes) -> None:
        left = memoryview(block)
        while left:
            written = os.pwrite(self.fd, left, self.done)
            self._hash.update(left[:written])
            self.done += written
            left = left[written:]

    def read_on(self, end: int) -> bool:
        """Hash some more existing bytes. False when `end` is reached or the file is shorter."""
        chunk = os.pread(self.fd, min(READ_CHUNK, end - self.done), self.done)
        self._hash.update(chunk)
        self.done += len(chunk)
        return bool(chunk)

    def digest(self) -> str:
        return self._hash.hexdigest()

    def stamp(self) -> tuple[int, ...]:
        return _stamp(os.fstat(self.fd))

    def sync(self) -> None:
        os.fsync(self.fd)

    def close(self) -> None:
        os.close(self.fd)


class Downloads:
    def __init__(self, path: Path, *, quota: int, reserve: int) -> None:
        self._quota = quota
        self._reserve = reserve
        directory = make_private_dir(path)
        self._lock = OwnerLock(directory / ".lock")
        try:
            self._lock.acquire()
        except ToolError:
            raise ToolError(
                "session_busy", "Another process uses this download directory."
            ) from None
        try:
            self._dir = os.open(
                directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
            )
        except BaseException:
            self._lock.release()
            raise

    def close(self) -> None:
        os.close(self._dir)
        self._lock.release()

    def _names(self) -> list[str]:
        with os.scandir(self._dir) as entries:
            return [entry.name for entry in entries]

    # Unfinished data

    def load(self, now: float) -> dict[str, Checkpoint]:
        """Resumable parts and finished files by job ID. Unusable leftovers of ours are removed."""
        jobs = {match[1] for name in self._names() if (match := _OWN.fullmatch(name))}
        found = {}
        for job_id in jobs:
            checkpoint = self._read_checkpoint(job_id, now)
            if checkpoint and self._lstat(checkpoint.name or f".{job_id}.part"):
                found[job_id] = checkpoint
            else:
                self.discard(job_id)
        return found

    def _read_checkpoint(self, job_id: str, now: float) -> Checkpoint | None:
        try:
            fd = os.open(
                f".{job_id}.json", os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=self._dir
            )
        except OSError:
            return None
        with os.fdopen(fd, "rb") as file:
            raw = file.read(MAX_CHECKPOINT)
        try:
            data: dict[str, Any] = json.loads(raw)
            found = Checkpoint(
                data["key"], data["size"], data["offset"], data["sha256"], data.get("name")
            )
            valid = (
                data["v"] == VERSION
                and data["job"] == job_id
                and found.key[32:48] == job_id
                and _HASH.fullmatch(found.key)
                and _HASH.fullmatch(found.prefix)
                and 0 <= found.offset <= found.size
                and (found.offset % BLOCK == 0 or found.offset == found.size)
                and (
                    data["updated"] > now - MAX_AGE_S
                    if found.name is None
                    else (match := _FINAL.fullmatch(found.name)) and match[1] == job_id
                )
            )
        except KeyError, TypeError, ValueError:
            return None
        return found if valid else None

    def save(self, job_id: str, checkpoint: Checkpoint, now: float) -> None:
        # Not synced: a stale or torn checkpoint only costs a longer download.
        data = {
            "v": VERSION,
            "job": job_id,
            "key": checkpoint.key,
            "size": checkpoint.size,
            "offset": checkpoint.offset,
            "sha256": checkpoint.prefix,
            "updated": int(now),
        }
        if checkpoint.name:
            data["name"] = checkpoint.name
        temp = f".{job_id}.json.tmp"
        with contextlib.suppress(FileNotFoundError):
            os.unlink(temp, dir_fd=self._dir)
        with os.fdopen(self._create(temp), "wb") as file:
            file.write(json.dumps(data).encode())
        os.replace(temp, f".{job_id}.json", src_dir_fd=self._dir, dst_dir_fd=self._dir)

    def discard(self, job_id: str) -> None:
        for suffix in ("part", "json", "json.tmp"):
            with contextlib.suppress(FileNotFoundError):
                os.unlink(f".{job_id}.{suffix}", dir_fd=self._dir)

    def create(self, job_id: str) -> Part:
        self.discard(job_id)
        name = f".{job_id}.part"
        return Part(self._create(name), name)

    def _create(self, name: str) -> int:
        flags = os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
        return os.open(name, flags, 0o600, dir_fd=self._dir)

    def resume(self, job_id: str, offset: int) -> Part | None:
        """Reopen a part cut to `offset`, or None when it cannot hold that prefix."""
        part = self._open(f".{job_id}.part", os.O_RDWR)
        if part is None:
            return None
        info = os.fstat(part.fd)
        if info.st_size < offset or info.st_nlink != 1:
            part.close()
            return None
        os.ftruncate(part.fd, offset)
        return part

    def _open(self, name: str, mode: int) -> Part | None:
        try:
            # O_NONBLOCK: a pipe under this name must not block the process.
            flags = mode | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK
            fd = os.open(name, flags, dir_fd=self._dir)
        except OSError:
            return None
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid():
            os.close(fd)
            return None
        return Part(fd, name)

    # Space

    def _sizes(self) -> Iterator[int]:
        with os.scandir(self._dir) as entries:
            for entry in entries:
                with contextlib.suppress(FileNotFoundError):
                    if entry.is_file(follow_symlinks=False):
                        yield entry.stat(follow_symlinks=False).st_size

    def check_room(self, job_id: str, size: int) -> None:
        """Before a transfer: can the part grow to `size`?"""
        info = self._lstat(f".{job_id}.part")
        grow = size - (info.st_size if info else 0)
        if sum(self._sizes()) + grow > self._quota:
            raise ToolError("quota_exceeded")
        self.check_free(grow)

    def check_quota(self) -> None:
        if sum(self._sizes()) > self._quota:
            raise ToolError("quota_exceeded")

    def check_free(self, needed: int) -> None:
        info = os.statvfs(self._dir)
        if info.f_bavail * info.f_frsize - needed < self._reserve:
            raise ToolError("quota_exceeded")

    # Finished files

    def publish(self, part: Part, verified: tuple[int, ...], stem: str, extension: str) -> Finished:
        """Give a synced part its final name without replacing anything.

        `verified` is the state of the part when its bytes were read back and matched the hash.
        """
        named = self._lstat(part.name)
        if (
            named is None
            or named.st_nlink != 1
            or _stamp(named) != verified
            or part.stamp() != verified
        ):
            raise ToolError("integrity_failed")
        name = self._link(part.name, stem, extension)
        try:
            final = self._lstat(name)
            if final is None or _inode(final) != _inode(named):
                raise ToolError("integrity_failed")
            os.unlink(part.name, dir_fd=self._dir)
            return Finished(name, part.digest(), part.stamp())
        except BaseException:
            os.unlink(name, dir_fd=self._dir)
            raise

    def sync_names(self) -> None:
        os.fsync(self._dir)

    def retract(self, finished: Finished) -> None:
        """Take back a file whose publication could not be completed."""
        if self.intact(finished):
            os.unlink(finished.name, dir_fd=self._dir)

    def _link(self, source: str, stem: str, extension: str) -> str:
        for suffix in ("", *(f"-{n}" for n in range(1, 10))):
            name = f"{stem}{suffix}{extension}"
            with contextlib.suppress(FileExistsError):
                os.link(
                    source,
                    name,
                    src_dir_fd=self._dir,
                    dst_dir_fd=self._dir,
                    follow_symlinks=False,
                )
                return name
        raise ToolError("io_error")

    def open_finished(self, name: str, size: int) -> Part | None:
        part = self._open(name, os.O_RDONLY)
        if part and os.fstat(part.fd).st_size != size:
            part.close()
            return None
        return part

    def intact(self, finished: Finished) -> bool:
        info = self._lstat(finished.name)
        return info is not None and _stamp(info) == finished.stamp

    def _lstat(self, name: str) -> os.stat_result | None:
        try:
            return os.stat(name, dir_fd=self._dir, follow_symlinks=False)
        except FileNotFoundError:
            return None


def _stamp(info: os.stat_result) -> tuple[int, ...]:
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns
