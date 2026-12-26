"""Prompts for the operator's terminal."""

import contextlib
import getpass
import signal
import sys
import warnings
from collections.abc import Iterator

from tg_folder.domains.entities.errors import ToolError


@contextlib.contextmanager
def prompting() -> Iterator[None]:
    """Let Ctrl-C end a prompt: asyncio's own handler only marks the blocked task as cancelled."""
    previous = signal.signal(signal.SIGINT, signal.default_int_handler)
    try:
        yield
    except EOFError:
        raise KeyboardInterrupt from None
    finally:
        signal.signal(signal.SIGINT, previous)


def read_secret(prompt: str) -> str:
    """Hidden input. Refuses to read when the terminal would display what is typed."""
    with prompting(), warnings.catch_warnings():
        # getpass falls back to visible input with only a warning.
        warnings.simplefilter("error", getpass.GetPassWarning)
        try:
            return getpass.getpass(prompt)
        except getpass.GetPassWarning:
            raise ToolError("io_error", "This terminal cannot hide the input.") from None


class Console:
    """The terminal of the operator."""

    def interactive(self) -> bool:
        return sys.stdin.isatty() and sys.stdout.isatty()

    def show(self, text: str) -> None:
        print(text, flush=True)

    def ask(self, prompt: str) -> str:
        with prompting():
            return input(prompt)

    def secret(self, prompt: str) -> str:
        return read_secret(prompt)

    def agrees(self, prompt: str) -> bool:
        return self.ask(f"{prompt} Type yes: ").strip().lower() == "yes"
