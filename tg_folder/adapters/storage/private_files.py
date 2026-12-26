"""Private directories, private files and advisory locks."""

import fcntl
import json
import os
import secrets
import stat
from pathlib import Path
from typing import Any

from tg_folder.domains.entities.errors import ToolError


class UnsafePath(Exception):
    """The path is a link, has a foreign owner or is readable by others."""


def private_umask() -> None:
    os.umask(0o077)


def check_private_dir(path: Path) -> Path:
    """Require an existing real directory, owned by this user and closed to everyone else."""
    try:
        info = path.lstat()
    except FileNotFoundError:
        raise UnsafePath(f"directory does not exist: {path}") from None
    if not stat.S_ISDIR(info.st_mode):
        raise UnsafePath(f"not a directory: {path}")
    if info.st_uid != os.geteuid():
        raise UnsafePath(f"directory belongs to another user: {path}")
    if info.st_mode & 0o077:
        raise UnsafePath(f"directory must have mode 0700: {path}")
    return path.resolve()


def make_private_dir(path: Path) -> Path:
    """Create the last component with mode 0700, or verify it when it exists."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        path.mkdir(mode=0o700)
    except FileExistsError:
        return check_private_dir(path)
    path.chmod(0o700)
    return path.resolve()


def check_private_file(path: Path) -> None:
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise UnsafePath(f"file must be regular, owned by this user, mode 0600: {path}")


def write_private(path: Path, data: bytes) -> None:
    """Atomically replace a 0600 file. The caller owns the directory exclusively."""
    # A crash in the middle of an earlier call left a copy of the content.
    for leftover in path.parent.glob(f".{path.name}.*.tmp"):
        leftover.unlink(missing_ok=True)
    temp = path.with_name(f".{path.name}.{secrets.token_hex(4)}.tmp")
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, "wb") as file:
            file.write(data)
            file.flush()
            os.fsync(file.fileno())
        temp.replace(path)
    except BaseException:
        temp.unlink(missing_ok=True)
        raise


def write_private_json(path: Path, value: Any) -> None:
    write_private(path, json.dumps(value, ensure_ascii=False).encode())


def read_private_json(path: Path) -> Any:
    check_private_file(path)
    return json.loads(path.read_bytes())


class OwnerLock:
    """Exclusive advisory lock held for the whole ownership of a session or an index."""

    def __init__(self, path: Path) -> None:
        self._path = path
        self._fd: int | None = None

    def acquire(self) -> OwnerLock:
        fd = os.open(self._path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(fd)
            raise ToolError("session_busy") from None
        self._fd = fd
        return self

    def release(self) -> None:
        if self._fd is not None:
            os.close(self._fd)
            self._fd = None

    def __enter__(self) -> OwnerLock:
        return self.acquire()

    def __exit__(self, *_: object) -> None:
        self.release()
