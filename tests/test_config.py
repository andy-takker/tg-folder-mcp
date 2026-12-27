"""Settings and the directory of an instance."""

from pathlib import Path

import pytest

from tg_folder.adapters.storage.private_files import UnsafePath
from tg_folder.config import HOME, Settings, find_instance, new_instance, parse_settings
from tg_folder.domains.entities.download import Limits
from tg_folder.domains.entities.errors import ToolError


@pytest.fixture(autouse=True)
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv(HOME, str(tmp_path / "home"))
    return tmp_path / "home"


def test_new_settings_file_holds_the_defaults() -> None:
    instance = new_instance("work")
    assert not instance.path.exists()
    instance.create()
    assert instance.settings_file.stat().st_mode & 0o777 == 0o600
    settings = instance.settings()
    assert (settings.sync, settings.files) == (Settings().sync, Settings().files)
    assert settings.files.limits == Limits()
    assert settings.bot.label == "work"


def test_settings_of_the_operator_survive_and_may_be_partial() -> None:
    instance = new_instance("work")
    instance.create()
    instance.settings_file.write_text("[sync]\nhistory_days = 180\n[files]\nenabled = false\n")
    instance.create()
    settings = instance.settings()
    assert (settings.sync.history_days, settings.sync.interval_s) == (180, 300)
    assert not settings.files.enabled and settings.bot.enabled


@pytest.mark.parametrize(
    "text",
    [
        "[sync]\ninterval_s = 5",
        "[sync]\ninterval_s = 601",  # the reader would lose access between two cycles
        "[sync]\nhistory_days = 3651",
        '[sync]\nhistory_days = "14"',
        "[sync]\nhistory_days = true",
        "[files]\nenabled = 1",
        "[files]\nquota_mb = 0",
        "[bot]\ntoken = '123:SECRET'",
        "[log]\nformat = 'SECRET'",
        "[other]\nSECRET = 1",
        "sync = 1",
        "SECRET",
    ],
)
def test_wrong_settings_are_refused_without_repeating_them(text: str) -> None:
    with pytest.raises(ToolError, match="invalid_argument") as caught:
        parse_settings(text)
    assert "SECRET" not in caught.value.hint and "token" not in caught.value.hint


@pytest.mark.parametrize("name", ["", "..", "a/b", "/etc", "Work", "-x", "a" * 33, "a\n"])
def test_a_name_is_never_a_path(name: str) -> None:
    with pytest.raises(ToolError, match="invalid_argument"):
        find_instance(name)


def test_name_may_be_omitted_only_when_there_is_one() -> None:
    with pytest.raises(ToolError) as caught:
        find_instance(None)
    assert "setup" in caught.value.hint
    for name in ("work", "home"):
        new_instance(name).create()
        new_instance(name).private.mkdir(mode=0o700)
        if name == "work":
            assert find_instance(None).name == "work"
    with pytest.raises(ToolError) as caught:
        find_instance(None)
    assert "home, work" in caught.value.hint
    assert find_instance("home").name == "home"


def test_directory_open_to_others_is_refused() -> None:
    instance = new_instance("work")
    instance.create()
    instance.path.chmod(0o755)
    with pytest.raises(UnsafePath):
        find_instance("work")
