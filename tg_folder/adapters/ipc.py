"""Small JSON-lines protocol over a private Unix socket.

One request and one reply per connection.
Both sides verify that the peer process runs under the same user.
"""

import asyncio
import contextlib
import json
import os
import socket
import stat
import struct
import sys
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from tg_folder.adapters.storage.private_files import UnsafePath, check_private_dir
from tg_folder.domains.entities.errors import ToolError

VERSION = 1
MAX_LINE = 24 * 1024
MAX_PATH = 103 if sys.platform == "darwin" else 107
MAX_CONNECTIONS = 128  # waiting questions hold a connection each

type Reply = dict[str, Any]
# (operation, arguments, profile claimed by the caller) -> reply
type Handler = Callable[[str, dict[str, Any], str | None], Awaitable[Reply]]


def _peer_uid(sock: socket.socket) -> int:
    if sys.platform == "darwin":
        # struct xucred { u_int cr_version; uid_t cr_uid; ... }; SOL_LOCAL = 0
        raw = sock.getsockopt(0, socket.LOCAL_PEERCRED, 76)
        return int(struct.unpack_from("=II", raw)[1])
    raw = sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
    return int(struct.unpack("3i", raw)[1])


def _encode(message: dict[str, Any]) -> bytes:
    line = json.dumps(message, ensure_ascii=False, separators=(",", ":")).encode() + b"\n"
    if len(line) > MAX_LINE:
        raise ToolError("internal", "The local message is too large.")
    return line


def socket_path(path: Path) -> Path:
    """Validate a socket location: private parent directory and a path the OS accepts."""
    parent = check_private_dir(path.parent)
    full = parent / path.name
    if len(os.fsencode(full)) > MAX_PATH:
        raise UnsafePath(f"socket path is longer than {MAX_PATH} bytes")
    return full


class Server:
    def __init__(self, path: Path, handler: Handler, operations: frozenset[str]) -> None:
        self._path = path
        self._handler = handler
        self._operations = operations
        self._server: asyncio.Server | None = None
        self._inode: tuple[int, int] | None = None
        self._tasks: set[asyncio.Task[None]] = set()
        self._closing = False

    async def start(self) -> None:
        path = self._path = socket_path(self._path)
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            self._remove_stale(path)
            old_umask = os.umask(0o177)
            try:
                sock.bind(os.fspath(path))
            finally:
                os.umask(old_umask)
            info = path.lstat()
            self._inode = (info.st_dev, info.st_ino)
            self._server = await asyncio.start_unix_server(
                self._accept, sock=sock, limit=MAX_LINE, cleanup_socket=False
            )
        except BaseException:
            sock.close()
            raise

    @staticmethod
    def _remove_stale(path: Path) -> None:
        """Remove a dead socket of this user. Never touch a live one or another file type."""
        try:
            info = path.lstat()
        except FileNotFoundError:
            return
        if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.geteuid():
            raise UnsafePath(f"refusing to replace: {path}")
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
            probe.settimeout(1)
            try:
                probe.connect(os.fspath(path))
            except ConnectionRefusedError:
                path.unlink()
            except OSError:
                raise UnsafePath(f"cannot verify the existing socket: {path}") from None
            else:
                raise ToolError("session_busy", "Another process already serves this socket.")

    async def _accept(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        # A connection accepted just before `close` may reach this point after it.
        if task is None or self._closing:
            writer.close()
            return
        if len(self._tasks) >= MAX_CONNECTIONS:
            # The caller must learn that nothing was processed. Closing before its request has been
            # read would break its connection and lose this answer.
            busy = ToolError("rate_limited", "Too many open requests.", retry_after_s=5)
            with contextlib.suppress(OSError, EOFError, TimeoutError, asyncio.LimitOverrunError):
                async with asyncio.timeout(1):
                    await reader.readuntil(b"\n")
                writer.write(_encode({"v": VERSION, "ok": False, "error": busy.payload()}))
            writer.close()
            return
        self._tasks.add(task)
        try:
            if _peer_uid(writer.get_extra_info("socket")) == os.geteuid():
                await self._serve(reader, writer)
        except ConnectionError, asyncio.IncompleteReadError, TimeoutError:
            pass
        finally:
            self._tasks.discard(task)
            writer.close()

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        async def send(message: dict[str, Any]) -> None:
            writer.write(_encode({"v": VERSION, **message}))
            await writer.drain()

        try:
            async with asyncio.timeout(5):
                line = await reader.readuntil(b"\n")
        except asyncio.LimitOverrunError:
            return
        # A closed client cancels its own request, for example a waiting question.
        closed = asyncio.create_task(reader.read(1))
        work = asyncio.create_task(self._answer(line, send))
        try:
            await asyncio.wait({closed, work}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for part in (closed, work):
                part.cancel()
            with contextlib.suppress(asyncio.CancelledError, ConnectionError):
                await work

    async def _answer(self, line: bytes, send: Callable[[dict[str, Any]], Awaitable[None]]) -> None:
        try:
            try:
                request = json.loads(line)
            except ValueError, RecursionError:
                raise ToolError("invalid_argument") from None
            if (
                not isinstance(request, dict)
                or request.get("v") != VERSION
                or request.get("op") not in self._operations
                or not isinstance(request.get("args"), dict)
                or not isinstance(request.get("profile"), str | None)
                or request.keys() - {"v", "op", "args", "profile"}
            ):
                raise ToolError("invalid_argument")
            reply = await self._handler(request["op"], request["args"], request.get("profile"))
            await send({"ok": True, "result": reply})
        except ToolError as exc:
            await send({"ok": False, "error": exc.payload()})
        except ConnectionError, asyncio.CancelledError:
            raise
        except Exception:
            await send({"ok": False, "error": ToolError("internal").payload()})

    async def close(self) -> None:
        if self._server is None:
            return
        self._closing = True
        self._server.close()
        for task in list(self._tasks):
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        with contextlib.suppress(FileNotFoundError):
            info = self._path.lstat()
            if (info.st_dev, info.st_ino) == self._inode:
                self._path.unlink()
        self._server = None


async def request(
    path: Path,
    operation: str,
    args: dict[str, Any],
    *,
    profile: str | None = None,
    timeout: float = 20,
    unavailable: str = "transfer_unavailable",
    interrupted: str | None = None,
) -> dict[str, Any]:
    """Send one request. A missing or foreign server becomes `unavailable`.

    `interrupted` replaces it when the connection was lost after the request had been sent, for
    operations whose effect may already have happened.
    """
    line = _encode({"v": VERSION, "op": operation, "args": args, "profile": profile})
    failure = unavailable
    try:
        async with asyncio.timeout(timeout):
            reader, writer = await asyncio.open_unix_connection(
                os.fspath(socket_path(path)), limit=MAX_LINE
            )
            try:
                if _peer_uid(writer.get_extra_info("socket")) != os.geteuid():
                    raise ToolError(unavailable)
                failure = interrupted or unavailable
                writer.write(line)
                await writer.drain()
                raw = await reader.readuntil(b"\n")
            finally:
                writer.close()
    except TimeoutError:
        raise ToolError("timeout") from None
    except OSError, UnsafePath, asyncio.IncompleteReadError, asyncio.LimitOverrunError:
        raise ToolError(failure) from None
    try:
        reply = json.loads(raw)
    except ValueError:
        raise ToolError(failure) from None
    if not isinstance(reply, dict) or reply.get("v") != VERSION:
        raise ToolError(failure)
    if reply.get("ok") is True and isinstance(reply.get("result"), dict):
        result: dict[str, Any] = reply["result"]
        return result
    raise ToolError.from_payload(reply.get("error"))
