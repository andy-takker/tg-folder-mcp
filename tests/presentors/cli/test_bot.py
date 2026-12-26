import argparse
import asyncio
import getpass
import json
import os
import pty
import re
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import warnings
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from tests.support.bot_api import OWNER, STRANGER, BotApiStub, Failure, pair
from tg_folder.adapters import ipc
from tg_folder.adapters.journal import DATABASE, TOKEN, Store
from tg_folder.domains.entities.errors import ToolError
from tg_folder.presentors.cli import bot as command

ROOT = Path(__file__).parents[3]
PROFILE = "profile-a"


@pytest.fixture(autouse=True)
def keep_umask() -> Iterator[None]:
    mask = os.umask(0o022)
    os.umask(mask)
    yield
    os.umask(mask)


@pytest.fixture
def stub() -> Iterator[BotApiStub]:
    with BotApiStub() as value:
        yield value


@pytest.fixture
def home() -> Iterator[Path]:
    """A private directory with a path short enough for a socket."""
    with tempfile.TemporaryDirectory(dir="/tmp", prefix="tgf-") as directory:
        yield Path(directory)


def arguments(*argv: str) -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    command.add_parser(parser.add_subparsers(dest="command", required=True))
    return parser.parse_args(["bot", *argv])


class Operator(command.Console):
    """Types the token, reacts to the pairing code and confirms."""

    def __init__(
        self, token: str, on_code: Callable[[str], object] = lambda _: None, confirm: str = "yes"
    ) -> None:
        self.token = token
        self.on_code = on_code
        self.confirm = confirm
        self.lines: list[str] = []
        self.tty = True

    def interactive(self) -> bool:
        return self.tty

    def show(self, line: str) -> None:
        self.lines.append(line)
        if line.startswith("/start "):
            self.on_code(line.removeprefix("/start "))

    def secret(self, prompt: str) -> str:
        return self.token

    def ask(self, prompt: str) -> str:
        return self.confirm


def init(home: Path, stub: BotApiStub, operator: Operator, *flags: str, **env: Any) -> int:
    environment = command.Environment(base_url=stub.url, console=operator, **env)
    return command.run(arguments("init", "--state", str(home / "bot"), *flags), environment)


def owner_of(home: Path) -> int | None:
    store = Store(home / "bot")
    binding = store.binding()
    store.close()
    return binding.user_id if binding else None


# Pairing


def test_only_the_sender_of_the_code_is_paired(
    home: Path, stub: BotApiStub, capsys: pytest.CaptureFixture[str]
) -> None:
    def on_code(code: str) -> None:
        assert len(code) * 4 >= 64
        origin = {"type": "hidden_user", "date": 1, "sender_user_name": "Synthetic"}
        stub.say("/start", user=STRANGER)
        stub.say("hello", user=STRANGER)
        stub.say("/start 0000", user=STRANGER)
        stub.say(f"/start {code}", user=STRANGER, chat={"id": -5, "type": "group"})
        stub.say(f"/start {code}", user=STRANGER, forward_origin=origin)
        stub.say(f"/start {code}")

    stub.say("/start early", user=STRANGER)
    operator = Operator(stub.token, on_code)
    assert init(home, stub, operator) == 0
    assert owner_of(home) == OWNER
    assert f"User ID: {OWNER}" in operator.lines
    state = home / "bot"
    assert stat.S_IMODE(state.stat().st_mode) == 0o700
    assert {stat.S_IMODE(path.stat().st_mode) for path in state.iterdir()} == {0o600}
    assert stub.token.encode() not in (state / DATABASE).read_bytes()
    captured = capsys.readouterr()
    assert stub.token not in captured.out + captured.err + "".join(operator.lines)
    assert stub.sent == []


def test_wrong_codes_are_limited(home: Path, stub: BotApiStub) -> None:
    def on_code(code: str) -> None:
        for n in range(5):
            stub.say(f"/start {n}", user=STRANGER)
        stub.say(f"/start {code}", user=STRANGER)

    assert init(home, stub, Operator(stub.token, on_code)) == 1
    assert owner_of(home) is None


def test_an_expired_code_does_not_pair(
    home: Path, stub: BotApiStub, capsys: pytest.CaptureFixture[str]
) -> None:
    now = [0.0]

    def on_code(code: str) -> None:
        def late() -> None:
            stub.wait_for(lambda: stub.requests("getUpdates")[-1]["timeout"] > 0)
            now[0] = 601
            stub.say(f"/start {code}")

        threading.Thread(target=late).start()

    assert init(home, stub, Operator(stub.token, on_code), monotonic=lambda: now[0]) == 1
    assert owner_of(home) is None
    assert "expired" in capsys.readouterr().err


def test_nothing_changes_without_confirmation(home: Path, stub: BotApiStub) -> None:
    operator = Operator(stub.token, lambda code: stub.say(f"/start {code}"), confirm="")
    assert init(home, stub, operator) == 1
    assert owner_of(home) is None
    assert not (home / "bot" / TOKEN).exists()


def test_replacing_the_owner_needs_a_flag(home: Path, stub: BotApiStub) -> None:
    pair(home / "bot", stub)
    operator = Operator(stub.token, lambda code: stub.say(f"/start {code}", user=STRANGER))
    assert init(home, stub, operator) == 1
    assert owner_of(home) == OWNER
    assert init(home, stub, operator, "--rebind") == 0
    assert owner_of(home) == STRANGER


def test_init_refusals(home: Path, stub: BotApiStub, capsys: pytest.CaptureFixture[str]) -> None:
    operator = Operator(stub.token)
    operator.tty = False
    assert init(home, stub, operator) == 1
    assert init(home, stub, Operator("not a token")) == 1
    foreign = f"{stub.bot_id}:" + "x" * 35
    assert init(home, stub, Operator(foreign)) == 1
    stub.webhook = "https://example.invalid/hook"
    assert init(home, stub, Operator(stub.token)) == 1
    errors = capsys.readouterr().err
    assert "terminal" in errors and "webhook" in errors
    assert foreign not in errors and "example.invalid" not in errors
    assert owner_of(home) is None


def test_init_refuses_a_terminal_that_shows_the_token(
    home: Path,
    stub: BotApiStub,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def visible(_: str) -> str:
        warnings.warn("echo is on", getpass.GetPassWarning, stacklevel=2)
        return stub.token

    class Real(command.Console):
        def interactive(self) -> bool:
            return True

    monkeypatch.setattr(getpass, "getpass", visible)
    environment = command.Environment(base_url=stub.url, console=Real())
    assert command.run(arguments("init", "--state", str(home / "bot")), environment) == 1
    assert "cannot hide" in capsys.readouterr().err
    assert stub.calls == []


def test_init_in_a_real_terminal_hides_the_token(home: Path, stub: BotApiStub) -> None:
    master, slave = pty.openpty()
    argv = [sys.executable, "-m", "tests.support.fake_bot_main", "bot", "init"]
    argv += ["--state", str(home / "bot")]
    process = subprocess.Popen(
        argv,
        cwd=ROOT,
        env={**os.environ, "TGF_FAKE_BOT_API": stub.url},
        stdin=slave,
        stdout=slave,
        stderr=slave,
        start_new_session=True,
    )
    os.close(slave)
    screen = ""

    def until(pattern: str) -> re.Match[str]:
        nonlocal screen
        while not (match := re.search(pattern, screen)):
            screen += os.read(master, 4096).decode()
        return match

    try:
        until("hidden")
        os.write(master, stub.token.encode() + b"\n")
        code = until(r"/start (\w+)\r\n")[1]
        stub.say(f"/start {code}")
        until("Type yes: ")
        os.write(master, b"yes\n")
        until("Paired")
        assert process.wait(5) == 0
    finally:
        process.kill()
        process.wait()
        os.close(master)
    assert stub.token not in screen
    assert owner_of(home) == OWNER


# The process


class Bot:
    def __init__(self, home: Path, stub: BotApiStub) -> None:
        self.socket = home / "bot.sock"
        self.argv = [sys.executable, "-m", "tests.support.fake_bot_main", "bot", "run"]
        self.argv += ["--state", str(home / "bot"), "--socket", str(self.socket)]
        self.process = subprocess.Popen(
            self.argv,
            cwd=ROOT,
            env={**os.environ, "TGF_FAKE_BOT_API": stub.url},
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        self.errors = ""

    def ready(self) -> Bot:
        assert self.process.stderr is not None
        for line in self.process.stderr:
            self.errors += line
            if line == "bot: ready\n":
                return self
        raise AssertionError("the bot did not start")

    def finish(self, *, stop: bool = True) -> int:
        if stop:
            self.process.send_signal(signal.SIGTERM)
        out, errors = self.process.communicate(timeout=10)
        self.errors += errors
        assert out == ""
        return self.process.returncode

    async def call(self, op: str, **args: Any) -> dict[str, Any]:
        return await ipc.request(
            self.socket, op, args, profile=PROFILE, timeout=30, unavailable="bot_unavailable"
        )


async def test_question_survives_a_restart_of_the_process(home: Path, stub: BotApiStub) -> None:
    pair(home / "bot", stub)
    bot = Bot(home, stub).ready()
    asked = await bot.call("ask", op_id="a" * 32, label="demo", question="go on?")
    waiting = asyncio.create_task(bot.call("wait", request_id=asked["request_id"], wait_s=20))
    await asyncio.sleep(0.05)
    assert bot.finish() == 0
    with pytest.raises(ToolError, match="bot_unavailable"):
        await waiting
    assert not bot.socket.exists()

    stub.reply(stub.sent[0]["message_id"], "yes")
    again = Bot(home, stub).ready()
    reply = await again.call("wait", request_id=asked["request_id"], wait_s=20)
    assert again.finish() == 0
    assert reply["answer"] == {"kind": "text", "text": "yes"}
    assert len(stub.sent) == 1
    log = bot.errors + again.errors
    assert stub.token not in log + " ".join(bot.argv)
    assert "yes" not in log and "go on" not in log and str(OWNER) not in log


async def test_a_second_process_is_refused(home: Path, stub: BotApiStub) -> None:
    pair(home / "bot", stub)
    first = Bot(home, stub).ready()
    second = Bot(home, stub)
    assert second.finish(stop=False) == 1
    assert "session_busy" in second.errors
    assert first.finish() == 0


async def test_a_foreign_poller_is_reported_without_stopping(home: Path, stub: BotApiStub) -> None:
    pair(home / "bot", stub)
    stub.fail("getUpdates", Failure(status=409))
    bot = Bot(home, stub).ready()
    asked = await bot.call("ask", op_id="a" * 32, label="demo", question="go on?")
    assert asked["status"] == "pending"
    assert bot.finish() == 0
    assert "poll_failed Conflict retry_in_s=2" in bot.errors


def test_a_foreign_webhook_stops_the_start_and_stays(home: Path, stub: BotApiStub) -> None:
    pair(home / "bot", stub)
    stub.webhook = "https://example.invalid/hook"
    bot = Bot(home, stub)
    assert bot.finish(stop=False) == 1
    assert "webhook" in bot.errors and "example.invalid" not in bot.errors
    assert [name for name, _ in stub.calls] == ["getMe", "getWebhookInfo"]
    assert not bot.socket.exists()


def test_run_needs_a_pairing_and_a_matching_token(home: Path, stub: BotApiStub) -> None:
    (home / "bot").mkdir(mode=0o700)
    bot = Bot(home, stub)
    assert bot.finish(stop=False) == 1
    assert "bot init" in bot.errors
    pair(home / "bot", stub)
    (home / "bot" / TOKEN).write_text("42:" + "x" * 35)
    bot = Bot(home, stub)
    assert bot.finish(stop=False) == 1
    assert "another bot" in bot.errors and "x" * 35 not in bot.errors


# Status


def test_status_shows_counts_only(
    home: Path, stub: BotApiStub, capsys: pytest.CaptureFixture[str]
) -> None:
    pair(home / "bot", stub)
    store = Store(home / "bot")
    store.add_question(PROFILE, "a" * 32, "SECRETQUESTION", None, 1, 1000)
    store.add_question(PROFILE, "b" * 32, "SECRETQUESTION", None, 1, 40_000)
    store.close()
    environment = command.Environment(clock=lambda: 40_000.0)
    assert command.run(arguments("status", "--state", str(home / "bot")), environment) == 0
    assert json.loads(capsys.readouterr().out) == {
        "paired": True,
        "questions": {"pending": 2},
        "notifications": 0,
    }


def test_missing_aiogram_gives_a_hint(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setitem(sys.modules, "aiogram", None)
    monkeypatch.delitem(sys.modules, "tg_folder.adapters.bot_api", raising=False)
    monkeypatch.delattr("tg_folder.adapters.bot_api", raising=False)
    (home / "bot").mkdir(mode=0o700)
    state = str(home / "bot")
    assert command.run(arguments("run", "--state", state, "--socket", str(home / "s"))) == 1
    error = capsys.readouterr().err
    assert "aiogram is missing" in error and "`bot` extra" in error
