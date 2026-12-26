"""Limits and records of attachment downloads."""

from dataclasses import dataclass
from pathlib import PurePosixPath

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


def safe_extension(name: str | None, mime: str | None) -> str:
    """One of our own constants. The server name only selects it."""
    by_name = _BY_NAME.get(PurePosixPath(name or "").suffix.lower())
    return by_name or _BY_MIME.get(mime or "", ".bin")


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


@dataclass(frozen=True, slots=True)
class Limits:
    max_file: int = 4 * 1024**3
    quota: int = 8 * 1024**3  # everything in the download directory, unfinished data included
    reserve: int = 512 * 1024**2
