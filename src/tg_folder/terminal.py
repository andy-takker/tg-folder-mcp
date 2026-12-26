"""Prompts for the operator's terminal."""

import contextlib
import getpass
import signal
import warnings
from collections.abc import Iterator

from .errors import ToolError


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
