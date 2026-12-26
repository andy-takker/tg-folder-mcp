import getpass
import warnings

import pytest

from tg_folder.domains.entities.errors import ToolError
from tg_folder.presentors.cli import terminal


def test_visible_input_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    read: list[str] = []

    def fallback(prompt: str) -> str:
        warnings.warn("Can not control echo", getpass.GetPassWarning, stacklevel=2)
        read.append(prompt)
        return "SECRET"

    monkeypatch.setattr(getpass, "getpass", fallback)
    with pytest.raises(ToolError) as caught:
        terminal.read_secret("Token: ")
    assert caught.value.code == "io_error" and read == []


def test_end_of_input_cancels(monkeypatch: pytest.MonkeyPatch) -> None:
    def closed(prompt: str) -> str:
        raise EOFError

    monkeypatch.setattr(getpass, "getpass", closed)
    with pytest.raises(KeyboardInterrupt):
        terminal.read_secret("Token: ")
