"""`tg-folder autostart` with a replaced launchctl. Never touches the agents of this user."""

import plistlib
import sys
from pathlib import Path
from typing import Any

import pytest

from tg_folder.adapters.launchd import LaunchAgent
from tg_folder.adapters.storage.private_files import OwnerLock, make_private_dir, write_private
from tg_folder.config import HOME, Instance, new_instance
from tg_folder.domains.entities.errors import ToolError
from tg_folder.presentors.cli import autostart, start
from tg_folder.presentors.cli.app import main
from tg_folder.runtime import AUTOSTART, NEEDS_OPERATOR, SUPERVISED, Runtime, exit_status


class Launchctl:
    """Knows one agent, as the real one does after `bootstrap`."""

    def __init__(self) -> None:
        self.loaded: dict[str, Any] | None = None
        self.fields = "\tpid = 42\n"
        self.stops_after = 0
        self.refuses = False

    def __call__(self, action: str, target: str, path: str = "") -> tuple[int, str]:
        match action:
            case "bootstrap":
                if self.refuses or self.loaded is not None:
                    return 5, ""
                self.loaded = plistlib.loads(Path(path).read_bytes())
            case "bootout":
                self.stopping = True
            case _:
                if self.loaded is not None and getattr(self, "stopping", False):
                    self.stops_after -= 1
                    if self.stops_after < 0:
                        self.loaded, self.stopping = None, False
                if self.loaded is None:
                    return 113, ""
                nested = "\t\tpid = 7\n"
                return 0, f"{target} = {{\n{nested}{self.fields}}}\n"
        return 0, ""


@pytest.fixture
def instance(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Instance:
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setenv(HOME, str(tmp_path / "home"))
    made = new_instance("work")
    made.create()
    write_private(make_private_dir(made.private) / "config.json", b"{}")
    return made


@pytest.fixture
def launchctl() -> Launchctl:
    return Launchctl()


@pytest.fixture
def agent(tmp_path: Path, launchctl: Launchctl) -> LaunchAgent:
    return LaunchAgent(
        "test.work",
        directory=tmp_path / "LaunchAgents",
        launchctl=launchctl,
        sleep=lambda _seconds: None,
    )


def turn(action: str, instance: Instance, agent: LaunchAgent) -> int:
    runtime = Runtime(command=("/python", "-m", "tg_folder"))
    return autostart.run_autostart(
        action, instance, runtime, agent=agent, sleep=lambda _seconds: None
    )


def test_on_repeat_and_off(
    instance: Instance,
    agent: LaunchAgent,
    launchctl: Launchctl,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert turn("on", instance, agent) == 0
    assert "running, pid 42" in capsys.readouterr().out
    settings = plistlib.loads(agent.file.read_bytes())
    assert settings == launchctl.loaded
    assert settings["ProgramArguments"] == ["/python", "-m", "tg_folder", "start", "work"]
    assert settings["EnvironmentVariables"][HOME] == str(instance.path.parent)
    assert settings["RunAtLoad"] and settings["KeepAlive"] == {"SuccessfulExit": False}
    assert settings["StandardErrorPath"] == str(instance.log_file)
    assert settings["Umask"] == 0o077

    launchctl.stops_after = 3  # launchd answers before the process has ended
    assert turn("on", instance, agent) == 0
    assert turn("off", instance, agent) == 0
    assert launchctl.loaded is None and not agent.file.exists()
    capsys.readouterr()
    assert turn("status", instance, agent) == 1
    assert "autostart: off" in capsys.readouterr().out
    turn("off", instance, agent)
    assert "It was off" in capsys.readouterr().out


def test_a_manual_start_is_not_doubled(instance: Instance, agent: LaunchAgent) -> None:
    with OwnerLock(make_private_dir(instance.run) / "start.lock"), pytest.raises(ToolError) as info:
        turn("on", instance, agent)
    assert info.value.code == "session_busy" and not agent.file.exists()


def test_refused_agent_leaves_nothing(
    instance: Instance, agent: LaunchAgent, launchctl: Launchctl
) -> None:
    launchctl.refuses = True
    with pytest.raises(ToolError, match="io_error"):
        turn("on", instance, agent)
    assert not agent.file.exists()


def test_wrong_settings_are_found_before_the_start(instance: Instance, agent: LaunchAgent) -> None:
    write_private(instance.settings_file, b"[sync]\ninterval_s = 1\n")
    with pytest.raises(ToolError, match="invalid_argument"):
        turn("on", instance, agent)
    assert not agent.file.exists()


@pytest.mark.parametrize(
    ("fields", "text"),
    [("\tlast exit code = 0\n", "but stopped"), ("\tlast exit code = 1\n", "starts again")],
)
def test_status_of_a_stopped_agent(
    instance: Instance,
    agent: LaunchAgent,
    launchctl: Launchctl,
    capsys: pytest.CaptureFixture[str],
    fields: str,
    text: str,
) -> None:
    launchctl.fields = fields
    make_private_dir(instance.log_file.parent)
    instance.log_file.write_text("".join(f"line {n}\n" for n in range(2000)))
    assert turn("on", instance, agent) == 1
    out = capsys.readouterr().out
    assert text in out and "line 1999" in out and "line 1994\n" not in out


def test_other_systems_get_an_explanation(
    instance: Instance, agent: LaunchAgent, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    with pytest.raises(ToolError) as info:
        turn("on", instance, agent)
    assert "systemd" in info.value.hint


async def test_long_log_is_emptied_in_place(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(start, "MAX_LOG", 10)
    path = tmp_path / "start.log"
    start.trim_log(path)
    with path.open("a") as held:  # by launchd
        held.write("x" * 11)
        held.flush()
        start.trim_log(path)
        held.write("new")
    assert path.read_text() == "new"
    assert path.with_name("start.log.1").read_text() == "x" * 11


def test_off_works_without_the_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, agent: LaunchAgent
) -> None:
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setenv(HOME, str(tmp_path / "gone"))
    monkeypatch.setattr(autostart, "agent_of", lambda _instance: agent)
    assert main(["autostart", "off", "work"]) == 0
    assert main(["autostart", "on", "work"]) == 1


def test_homes_do_not_share_an_agent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    files = set()
    for home in ("a", "b"):
        monkeypatch.setenv(HOME, str(tmp_path / home))
        files.add(autostart.agent_of(new_instance("work")).file.name)
    monkeypatch.delenv(HOME)
    files.add(autostart.agent_of(new_instance("work")).file.name)
    assert len(files) == 3


def test_other_launchctl_errors_are_not_an_absent_agent(tmp_path: Path) -> None:
    agent = LaunchAgent("test.work", directory=tmp_path, launchctl=lambda *_: (125, ""))
    with pytest.raises(ToolError, match="io_error"):
        agent.unload()


def test_only_final_errors_stop_the_restarts(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (AUTOSTART, SUPERVISED):
        monkeypatch.delenv(name, raising=False)
    assert exit_status("auth_required") == exit_status("network") == 1
    monkeypatch.setenv(AUTOSTART, "1")
    assert exit_status("auth_required") == 0
    assert exit_status("session_busy") == exit_status("network") == 1
    monkeypatch.setenv(SUPERVISED, "work")
    assert exit_status("auth_required") == NEEDS_OPERATOR and exit_status("network") == 1
