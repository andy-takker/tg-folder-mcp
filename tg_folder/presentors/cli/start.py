"""`tg-folder start`: the collector and the bot of one instance under one command.

They stay separate processes: the bot must not hold the Telegram session. When one of them ends,
the other is stopped too, so that a failure is visible instead of leaving half of the tools dead.
"""

import asyncio
import os
import signal
import sys
import time
from dataclasses import replace

from tg_folder.adapters.index.writer import DATABASE, IndexWriter
from tg_folder.adapters.journal import load_token, token_bot_id
from tg_folder.adapters.storage.private_files import OwnerLock, make_private_dir
from tg_folder.adapters.storage.profile import owned_profile, save_config
from tg_folder.config import Instance
from tg_folder.domains.entities.errors import ToolError
from tg_folder.domains.entities.profile import Profile
from tg_folder.domains.entities.telegram import Peer
from tg_folder.runtime import SUPERVISED, Runtime

STOP_S = 20


def _report(line: str) -> None:
    print(f"start: {line}", file=sys.stderr, flush=True)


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


def exclude_bot(instance: Instance, profile: Profile, bot_id: int) -> None:
    """The dialogue with the own bot must not come back to the agent as chat messages.

    The caller owns the profile. What the index already has is erased at once, because `serve`
    reads it without waiting for the next cycle.
    """
    peer = Peer("user", bot_id)
    if peer not in profile.excluded:
        save_config(replace(profile, excluded=profile.excluded | {peer}))
    if not (instance.index / DATABASE).exists():
        return
    with IndexWriter(
        instance.index,
        profile_id=profile.profile_id,
        folder_id=profile.folder_id,
        retention_days=instance.settings().sync.history_days,
        clock=time.time,
    ) as writer:
        writer.revoke(peer)
        while writer.erase_step():
            pass
        writer.compact()


async def run_start(instance: Instance, runtime: Runtime) -> int:
    """Run until a signal, which returns 0, or until one of the processes ends, which returns 1."""
    if not instance.signed_in:
        raise ToolError("auth_required", f"Run `tg-folder setup {instance.name}` first.")
    wanted = commands(instance)
    lock = OwnerLock(make_private_dir(instance.run) / "start.lock")
    with lock:  # two starts could otherwise take one part each, and both would fail
        if instance.paired and (bot_id := token_bot_id(load_token(instance.bot))) is not None:
            with owned_profile(instance.private) as profile:
                exclude_bot(instance, profile, bot_id)
        return await _supervise(instance.name, wanted, runtime)


async def _supervise(name: str, wanted: dict[str, list[str]], runtime: Runtime) -> int:
    stop, loop = asyncio.Event(), asyncio.get_running_loop()
    # A closed terminal window sends SIGHUP.
    for number in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        loop.add_signal_handler(number, stop.set)
    _report(f"{name}: {', '.join(wanted)}. Press Ctrl+C to stop.")
    running: dict[str, asyncio.subprocess.Process] = {}
    try:
        for part, arguments in wanted.items():
            # In its own group a process gets one signal from here and none from the terminal: a
            # second one would interrupt its cleanup.
            running[part] = await asyncio.create_subprocess_exec(
                *runtime.command,
                *arguments,
                stdin=asyncio.subprocess.PIPE,  # its end tells them that this process is gone
                env=os.environ | {SUPERVISED: "1"},
                process_group=0,
            )
        ended = [asyncio.create_task(process.wait()) for process in running.values()]
        stopping = asyncio.create_task(stop.wait())
        await asyncio.wait([*ended, stopping], return_when=asyncio.FIRST_COMPLETED)
        for part, process in running.items():
            if process.returncode is not None:
                _report(f"{part} ended with code {process.returncode}; stopping the rest")
        return 0 if stop.is_set() else 1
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
    _report("stopped")
