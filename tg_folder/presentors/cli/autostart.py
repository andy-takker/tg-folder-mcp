"""`tg-folder autostart`: launchd keeps `start` of one instance running, macOS only."""

import os
import shutil
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from tg_folder.adapters.launchd import STOP_S, AgentState, LaunchAgent
from tg_folder.adapters.storage.private_files import OwnerLock, make_private_dir
from tg_folder.config import HOME, Instance
from tg_folder.domains.entities.errors import ToolError
from tg_folder.runtime import AUTOSTART, Runtime

LABEL = "io.github.andy-takker.tg-folder"
MAX_LOG = 10 * 1024**2
RESTART_S = 60
SETTLE_S = 3.0  # a wrong setting shows within this time
TAIL = 5


def agent_of(instance: Instance) -> LaunchAgent:
    return LaunchAgent(f"{LABEL}.{instance.name}")


def agent_settings(instance: Instance, command: tuple[str, ...]) -> dict[str, Any]:
    environment = {AUTOSTART: "1"}
    if HOME in os.environ:  # launchd does not know the variables of this terminal
        environment[HOME] = str(instance.path.parent.absolute())
    return {
        "ProgramArguments": [*command, "start", instance.name],
        "EnvironmentVariables": environment,
        "WorkingDirectory": str(instance.path.absolute()),
        "RunAtLoad": True,
        "KeepAlive": {"SuccessfulExit": False},
        "ThrottleInterval": RESTART_S,
        "ExitTimeOut": STOP_S,
        "Umask": 0o077,
        "StandardOutPath": str(instance.log_file.absolute()),
        "StandardErrorPath": str(instance.log_file.absolute()),
    }


def trim_log(path: Path) -> None:
    """Keep one older part. launchd holds the file open, so it is emptied and not replaced."""
    if path.exists() and path.stat().st_size > MAX_LOG:
        shutil.copyfile(path, path.with_name(f"{path.name}.1"))
        os.truncate(path, 0)


def run_autostart(
    action: str,
    instance: Instance,
    runtime: Runtime,
    *,
    agent: LaunchAgent | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> int:
    if sys.platform != "darwin":
        raise ToolError(
            "invalid_argument",
            "autostart uses launchd of macOS. On Linux run `tg-folder start` as a systemd service.",
        )
    agent = agent or agent_of(instance)
    match action:
        case "on":
            _turn_on(instance, runtime, agent)
            sleep(SETTLE_S)
            return _show(instance, agent)
        case "off":
            stopped = agent.unload()
            print("Autostart is off, the instance is stopped." if stopped else "It was off.")
            return 0
        case _:
            return _show(instance, agent)


def _turn_on(instance: Instance, runtime: Runtime, agent: LaunchAgent) -> None:
    if not instance.signed_in:
        raise ToolError("auth_required", f"Run `tg-folder setup {instance.name}` first.")
    instance.settings()  # a wrong value would only show in the log
    agent.unload()
    try:
        with OwnerLock(make_private_dir(instance.run) / "start.lock"):
            pass
    except ToolError:
        raise ToolError(
            "session_busy", "Stop the running `tg-folder start` first, then repeat."
        ) from None
    make_private_dir(instance.log_file.parent)
    instance.log_file.touch(mode=0o600)
    agent.load(agent_settings(instance, runtime.command))


def _show(instance: Instance, agent: LaunchAgent) -> int:
    state = agent.state()
    print(f"autostart: {_describe(state)}")
    print(f"log: {instance.log_file}")
    if instance.log_file.exists():
        with instance.log_file.open("rb") as file:
            file.seek(max(0, instance.log_file.stat().st_size - 4096))
            lines = file.read().decode("utf-8", "replace").splitlines()
        for line in lines[-TAIL:]:
            print(f"  {line}")
    return int(state is None or state.pid is None)


def _describe(state: AgentState | None) -> str:
    match state:
        case None:
            return "off"
        case AgentState(pid=int(pid)):
            return f"on, running, pid {pid}"
        case AgentState(last_status=0):
            return "on, but stopped: the log says what you have to do, then run `autostart on`"
        case _:
            return f"on, starts again within {RESTART_S} seconds after a failure"
