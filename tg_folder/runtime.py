"""Replaceable edges of the process: the Telegram source and the wall clock.

The released CLI always uses the defaults. Tests start the same CLI with another Runtime.
"""

import os
import signal
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass

from tg_folder.domains.entities.profile import Profile
from tg_folder.domains.interfaces.source import ISource

SUPERVISED = "TG_FOLDER_SUPERVISED"
INSTALL = (
    "Install the command again with its extras: uv tool install --python 3.14"
    ' "tg-folder-mcp[telegram,bot] @ git+https://github.com/andy-takker/tg-folder-mcp"'
)
AUTOSTART = "TG_FOLDER_AUTOSTART"  # set by the launch agent of `autostart`
NEEDS_OPERATOR = 78  # EX_CONFIG
# Another attempt ends the same way until a person changes something.
_FINAL = frozenset({"auth_required", "invalid_argument", "missing_extra", "refused", "unsafe_path"})


def exit_status(code: str) -> int:
    """Status of a process that ended with this error.

    A part tells `start` whether another attempt makes sense. launchd starts again whatever ends
    with a failure, so under `autostart` a final error has to look like a success.
    """
    if code in _FINAL:
        if SUPERVISED in os.environ:
            return NEEDS_OPERATOR
        if AUTOSTART in os.environ:
            return 0
    return 1


def stop_with_supervisor() -> None:
    """Under `start`, stdin is a pipe that ends when `start` dies, even from SIGKILL."""

    def watch() -> None:
        while os.read(0, 1):
            pass
        os.kill(os.getpid(), signal.SIGTERM)

    if os.environ.get(SUPERVISED):
        threading.Thread(target=watch, daemon=True).start()


def _telethon(profile: Profile) -> ISource:
    from tg_folder.adapters.telegram.source import open_source

    return open_source(profile)


@dataclass(frozen=True, slots=True)
class Runtime:
    open_source: Callable[[Profile], ISource] = _telethon
    clock: Callable[[], float] = time.time
    # Seconds between message requests of `sync`. With one second the real Telegram answered about
    # the ninth request with FloodWait, which also stops file downloads of the same session.
    sync_interval: float = 2.0
    # How `start` runs the other commands. -P: a directory with our name in the current one must
    # not replace the installed package.
    command: tuple[str, ...] = (sys.executable, "-P", "-m", "tg_folder")
