"""`tg-folder sync`: cycles of the collector and the socket for attachment requests."""

import asyncio
import contextlib
import signal
import sqlite3
import sys
import time
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path

from tg_folder.adapters.index.writer import IndexWriter
from tg_folder.adapters.storage.downloads import Downloads
from tg_folder.adapters.storage.profile import load_profile, lock_profile
from tg_folder.domains.entities.download import Limits
from tg_folder.domains.entities.errors import SourceError, ToolError, tool_error
from tg_folder.domains.entities.profile import Profile
from tg_folder.domains.interfaces.source import ISource
from tg_folder.domains.use_cases.sync_index import Cycle, erase
from tg_folder.runtime import Runtime

ERASE_RETRY = 5.0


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
    source: ISource,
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
    from tg_folder.domains.use_cases.transfer_files import TransferManager
    from tg_folder.presentors.ipc import serve_transfers

    manager = TransferManager(
        source,
        profile,
        Downloads(downloads, limits),
        limits=limits,
        retention_days=retention_days,
        index=writer,
        clock=clock,
    )
    try:
        server = await serve_transfers(manager, socket)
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
        lock_profile(profile.path),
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
