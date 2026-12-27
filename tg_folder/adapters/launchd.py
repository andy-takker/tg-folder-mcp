"""A launch agent of macOS: a process that launchd runs for one user after login."""

import os
import plistlib
import re
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from tg_folder.adapters.storage.private_files import write_private
from tg_folder.domains.entities.errors import ToolError

STOP_S = 30  # `start` gives its parts 20 seconds
NOT_FOUND = 113


@dataclass(frozen=True, slots=True)
class AgentState:
    pid: int | None
    last_status: int | None  # exit status of the previous run, None before the first end


def _launchctl(*arguments: str) -> tuple[int, str]:
    done = subprocess.run(
        ["/bin/launchctl", *arguments], capture_output=True, text=True, check=False, timeout=60
    )
    return done.returncode, done.stdout


def _refused(status: int) -> ToolError:
    return ToolError("io_error", f"launchd refused, status {status}. Log in on the Mac itself.")


class LaunchAgent:
    def __init__(
        self,
        label: str,
        *,
        directory: Path | None = None,
        launchctl: Callable[..., tuple[int, str]] = _launchctl,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._label = label
        self._domain = f"gui/{os.getuid()}"
        self.file = (directory or Path.home() / "Library/LaunchAgents") / f"{label}.plist"
        self._launchctl = launchctl
        self._sleep = sleep

    def state(self) -> AgentState | None:
        """None when launchd does not know the agent."""
        code, text = self._launchctl("print", f"{self._domain}/{self._label}")
        if code == NOT_FOUND:
            return None
        if code != 0:
            raise _refused(code)
        # The agent's own fields have one tab, those of nested sections have more.
        pid = re.search(r"^\tpid = (\d+)$", text, re.MULTILINE)
        status = re.search(r"^\tlast exit code = (\d+)", text, re.MULTILINE)
        return AgentState(pid and int(pid[1]), status and int(status[1]))

    def load(self, settings: dict[str, Any]) -> None:
        """Start the agent now and after every login. It must not be loaded already."""
        self.file.parent.mkdir(parents=True, exist_ok=True)
        write_private(self.file, plistlib.dumps({"Label": self._label} | settings))
        # A login over SSH alone has no graphical session, and launchd refuses this domain.
        code, _ = self._launchctl("bootstrap", self._domain, str(self.file))
        if code != 0:
            self.file.unlink(missing_ok=True)
            raise _refused(code)

    def unload(self) -> bool:
        """Stop the agent and forget it. False when there was none."""
        loaded = self.state() is not None
        existed = self.file.exists()
        self.file.unlink(missing_ok=True)
        if not loaded:
            return existed
        self._launchctl("bootout", f"{self._domain}/{self._label}")
        for _ in range(STOP_S * 2):  # it returns before the process has ended
            if self.state() is None:
                return True
            self._sleep(0.5)
        raise ToolError("timeout", "launchd has not stopped the agent yet. Repeat the command.")
