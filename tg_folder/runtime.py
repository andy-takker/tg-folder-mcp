"""Replaceable edges of the process: the Telegram source and the wall clock.

The released CLI always uses the defaults. Tests start the same CLI with another Runtime.
"""

import time
from collections.abc import Callable
from dataclasses import dataclass

from tg_folder.domains.entities.profile import Profile
from tg_folder.domains.interfaces.source import ISource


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
