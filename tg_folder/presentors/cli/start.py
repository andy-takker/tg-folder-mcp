"""`tg-folder start`: the collector and the bot of one instance under one command.

They stay separate processes: the bot must not hold the Telegram session. When one of them ends,
the other is stopped too, so that a failure is visible instead of leaving half of the tools dead.
"""

import asyncio
import os
import shutil
import signal
from pathlib import Path

import structlog

from tg_folder.adapters.storage.private_files import OwnerLock, make_private_dir
from tg_folder.adapters.storage.profile import owned_profile
from tg_folder.config import Instance
from tg_folder.domains.entities.errors import ToolError
from tg_folder.presentors import log
from tg_folder.presentors.cli.access import bot_peer, set_excluded
from tg_folder.runtime import AUTOSTART, NEEDS_OPERATOR, SUPERVISED, Runtime, exit_status

STOP_S = 20
MAX_LOG = 10 * 1024**2
logger = structlog.get_logger()


def commands(instance: Instance) -> dict[str, list[str]]:
    """The arguments of every process this instance needs."""
    settings = instance.settings()
    sync = ["sync", "--profile", str(instance.private), "--index", str(instance.index)]
    sync += ["--watch", str(settings.sync.interval_s)]
    sync += ["--retention-days", str(settings.sync.history_days)]
    if settings.files.enabled:
        limits = settings.files.limits
        sync += ["--downloads", str(instance.files), "--transfer-socket"]
        sync += [str(instance.files_socket), "--max-file-bytes", str(limits.max_file)]
        sync += ["--quota-bytes", str(limits.quota), "--reserve-bytes", str(limits.reserve)]
    result = {"sync": sync}
    if instance.paired and settings.bot.enabled:
        bot = ["bot", "run", "--state", str(instance.bot), "--socket", str(instance.bot_socket)]
        result["bot"] = bot
    return result


async def run_start(instance: Instance, runtime: Runtime) -> int:
    """Run until a signal, which returns 0, or until one of the processes ends, which returns 1."""
    if not instance.signed_in:
        raise ToolError("auth_required", f"Run `tg-folder setup {instance.name}` first.")
    wanted = commands(instance)
    form = instance.settings().log.format
    log.configure("start", form, instance.name)
    environment = os.environ | {SUPERVISED: instance.name, log.LOG_FORMAT: form}
    lock = OwnerLock(make_private_dir(instance.run) / "start.lock")
    with lock:  # two starts could otherwise take one part each, and both would fail
        if own := bot_peer(instance):
            with owned_profile(instance.private) as profile:
                set_excluded(instance, profile, profile.excluded | {own})
        trimming = asyncio.create_task(_keep_log_short(instance.log_file))
        try:
            return await _supervise(wanted, runtime, environment)
        finally:
            trimming.cancel()


def trim_log(path: Path) -> None:
    """Keep one older part. launchd holds the file open, so it is emptied, not replaced."""
    if path.exists() and path.stat().st_size > MAX_LOG:
        shutil.copyfile(path, path.with_name(f"{path.name}.1"))
        os.truncate(path, 0)


async def _keep_log_short(path: Path) -> None:
    while AUTOSTART in os.environ:
        await asyncio.to_thread(trim_log, path)
        await asyncio.sleep(3600)


async def _supervise(
    wanted: dict[str, list[str]], runtime: Runtime, environment: dict[str, str]
) -> int:
    stop, loop = asyncio.Event(), asyncio.get_running_loop()
    # A closed terminal window sends SIGHUP.
    for number in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        loop.add_signal_handler(number, stop.set)
    logger.info("starting", parts=", ".join(wanted), stop_with="Ctrl+C")
    running: dict[str, asyncio.subprocess.Process] = {}
    try:
        for part, arguments in wanted.items():
            # In its own group a process gets one signal from here and none from the terminal: a
            # second one would interrupt its cleanup.
            running[part] = await asyncio.create_subprocess_exec(
                *runtime.command,
                *arguments,
                stdin=asyncio.subprocess.PIPE,  # its end tells them that this process is gone
                env=environment,
                process_group=0,
            )
        ended = [asyncio.create_task(process.wait()) for process in running.values()]
        stopping = asyncio.create_task(stop.wait())
        await asyncio.wait([*ended, stopping], return_when=asyncio.FIRST_COMPLETED)
        for part, process in running.items():
            if process.returncode is not None:
                logger.error("part ended, stopping the rest", part=part, code=process.returncode)
        if stop.is_set():
            return 0
        final = any(process.returncode == NEEDS_OPERATOR for process in running.values())
        return exit_status("auth_required") if final else 1
    finally:
        await _stop(running)


async def _stop(running: dict[str, asyncio.subprocess.Process]) -> None:
    alive = [process for process in running.values() if process.returncode is None]
    for process in alive:
        process.terminate()
    try:
        async with asyncio.timeout(STOP_S):
            for process in alive:
                await process.wait()
    except TimeoutError:
        for process in alive:
            if process.returncode is None:
                process.kill()
                await process.wait()
    logger.info("stopped")
