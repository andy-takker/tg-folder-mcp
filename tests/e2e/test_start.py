"""`tg-folder start NAME` and `serve NAME`: one command for the collector and the bot."""

import asyncio
import json
import signal
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import datetime, timedelta

import psutil
import pytest

from tests.e2e.test_bot import BotStack
from tests.presentors.cli.test_bot import Operator
from tests.support.bot_api import BotApiStub
from tests.support.stack import Stack, until
from tg_folder.adapters.storage.private_files import write_private
from tg_folder.adapters.storage.profile import load_profile
from tg_folder.config import HOME, new_instance
from tg_folder.domains.entities.errors import ToolError
from tg_folder.domains.entities.telegram import Peer
from tg_folder.presentors.cli import bot
from tg_folder.presentors.cli.setup import run_setup
from tg_folder.runtime import AUTOSTART

READ_TOOLS = {"tg_chats", "tg_context", "tg_recent", "tg_search"}


class Whole(Stack):
    """The directories of a Stack are those of an instance named after its root."""

    api: BotApiStub

    @property
    def name(self) -> str:
        return self.root.name

    @property
    def env(self) -> dict[str, str]:
        return super().env | {
            HOME: str(self.root.parent),
            "TGF_FAKE_BOT_API": self.api.url,
        }

    def serve_args(self, mode: str, *extra: object) -> tuple[object, ...]:
        return ("serve", self.name)

    @asynccontextmanager
    async def started(
        self, ready: str = "ready component=bot"
    ) -> AsyncIterator[asyncio.subprocess.Process]:
        with self.stderr.open("a") as log:
            process = await asyncio.create_subprocess_exec(
                *self.argv("start", self.name), env=self.env, cwd=self.root, stderr=log
            )
        try:
            await until(lambda: ready in self.log and "sync ok" in self.log, process)
            yield process
        finally:
            if process.returncode is None:
                process.terminate()
            await asyncio.wait_for(process.wait(), 20)

    @property
    def log(self) -> str:
        return self.stderr.read_text()

    def free(self) -> bool:
        """Nobody holds the session, so no process was left behind."""
        report = self.run("doctor", "--profile", self.private).stdout
        return "profile.session: free" in report


@pytest.fixture
def whole() -> AsyncIterator[Whole]:
    stack = Whole()
    with BotApiStub() as stack.api:
        BotStack(stack, stack.api)
        try:
            yield stack
        finally:
            stack.close()


async def test_one_command_serves_search_files_and_questions(whole: Whole) -> None:
    async with whole.started() as process, whole.client("indexed") as client:
        assert Peer("user", whole.api.bot_id) in load_profile(whole.private).excluded
        found = await client.call("tg_search", query="API-314")
        assert found["items"]
        job = await client.call("tg_download", chat="channel:102", message_id="20")
        assert (await client.call("tg_transfer", job_id=job["job_id"]))["state"]
        asked = await client.call("tg_ask", question="Ready?")
        [sent] = await asyncio.to_thread(whole.api.wait_sent, 1)
        assert sent["text"].startswith(f"{whole.name} · Ready?")
        whole.api.reply(sent["message_id"], "Yes")
        answer = await client.call("tg_wait", request_id=asked["request_id"], wait_s=10)
        assert answer["answer"]["text"] == "Yes"
        process.send_signal(signal.SIGINT)
        assert await asyncio.wait_for(process.wait(), 20) == 0
    assert whole.free() and "Traceback" not in whole.log


async def test_json_log_is_complete_and_private(whole: Whole) -> None:
    write_private(whole.root / "settings.toml", b'[log]\nformat = "json"\n')
    async with whole.started(ready='"event": "ready"'):
        second = await asyncio.to_thread(whole.run, "start", whole.name)
        assert second.returncode == 1
    events = [json.loads(line) for line in whole.log.splitlines()]  # nothing else is printed
    assert {event["component"] for event in events} == {"start", "sync", "bot"}
    for event in events:
        assert event["instance"] == whole.name and event["level"] in ("info", "error")
        assert datetime.fromisoformat(event["timestamp"]).utcoffset() == timedelta(0)
    [cycle, *_] = [event for event in events if event["event"] == "sync ok"]
    assert cycle["chats"] == 2 and cycle["received"] > 0 and cycle["next_in_s"] == 300
    assert [e["code"] for e in events if e["level"] == "error"] == ["session_busy"]
    for secret in ("API-314", "Разработка", "channel:", whole.api.token, str(whole.root)):
        assert secret not in whole.log


async def test_two_instances_run_side_by_side(whole: Whole) -> None:
    other = Whole()
    with BotApiStub() as other.api:
        BotStack(other, other.api)
        other.remove("channel:101")
        other.include("channel:105")
        try:
            async with (
                whole.started(),
                other.started(),
                whole.client("indexed") as work,
                other.client("indexed") as personal,
            ):
                for stack, client, chat in (
                    (whole, work, "channel:101"),
                    (other, personal, "channel:105"),
                ):
                    items = (await client.call("tg_search", query="API-314"))["items"]
                    assert {item["chat"] for item in items} == {chat}
                    await client.call("tg_ask", question="Ready?")
                    [sent] = await asyncio.to_thread(stack.api.wait_sent, 1)
                    assert sent["text"].startswith(stack.name)
        finally:
            other.close()


async def test_closed_terminal_stops_everything(whole: Whole) -> None:
    async with whole.started() as process:
        process.send_signal(signal.SIGHUP)
        assert await asyncio.wait_for(process.wait(), 20) == 0
    assert whole.free()


async def test_nothing_outlives_a_killed_start(whole: Whole) -> None:
    async with whole.started() as process:
        parts = psutil.Process(process.pid).children()
        assert len(parts) == 2
        process.kill()
        gone, alive = await asyncio.to_thread(psutil.wait_procs, parts, 10)
        assert len(gone) == 2 and not alive
    assert whole.free() and "Traceback" not in whole.log


async def test_failure_of_one_part_is_visible_and_stops_the_rest(whole: Whole) -> None:
    async with whole.started() as process:
        second = whole.run("start", whole.name)
        assert second.returncode == 1 and "session_busy" in second.stderr
        assert process.returncode is None  # the first one is not disturbed
        [bot] = [p for p in psutil.Process(process.pid).children() if "bot" in p.cmdline()]
        bot.kill()
        assert await asyncio.wait_for(process.wait(), 20) == 1
        assert "part=bot code=-9" in whole.log
    assert whole.free()


async def test_settings_switch_the_parts(whole: Whole) -> None:
    settings = whole.root / "settings.toml"
    settings.touch(mode=0o600)
    settings.write_text("[files]\nenabled = false\n[bot]\nenabled = false\n")
    with whole.stderr.open("a") as log:
        process = await asyncio.create_subprocess_exec(
            *whole.argv("start", whole.name), env=whole.env, cwd=whole.root, stderr=log
        )
    try:
        await until(lambda: "sync ok" in whole.log, process)
        async with whole.client("indexed") as client:
            assert sorted(await client.tools()) == [
                "tg_chats",
                "tg_context",
                "tg_recent",
                "tg_search",
            ]
    finally:
        process.terminate()
        assert await asyncio.wait_for(process.wait(), 20) == 0
    assert "bot" not in whole.log


async def test_pairing_hides_the_dialogue_that_a_collector_has_already_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    whole = Whole()
    with BotApiStub() as whole.api:
        try:
            chat = f"user:{whole.api.bot_id}"
            whole.data["chats"][chat] = {"name": "Helper"}
            text = {"date": "2026-01-15T11:30:00Z", "text": "DIALOGUE-1 with the bot"}
            whole.data["messages"].append({"chat": chat, "message_id": "1", **text})
            whole.include(chat)
            monkeypatch.setenv(HOME, str(whole.root.parent))
            client_of, url = bot._client, whole.api.url
            monkeypatch.setattr(
                bot, "_client", lambda token, env: client_of(token, replace(env, base_url=url))
            )
            instance = new_instance(whole.name)
            say = whole.api.say
            operator = Operator(whole.api.token, lambda code: say(f"/start {code}"))

            def setup() -> int:
                return run_setup(instance, sign_in_again=False, pair_again=False, console=operator)

            async with whole.client("indexed") as client:
                with whole.stderr.open("a") as log:
                    process = await asyncio.create_subprocess_exec(
                        *whole.argv("start", whole.name), env=whole.env, cwd=whole.root, stderr=log
                    )
                try:
                    await until(lambda: "sync ok" in whole.log, process)
                    assert (await client.call("tg_search", query="DIALOGUE-1"))["items"]
                    with pytest.raises(ToolError, match="session_busy"):
                        await asyncio.to_thread(setup)
                    assert not instance.paired and process.returncode is None
                finally:
                    process.terminate()
                    await asyncio.wait_for(process.wait(), 20)

                save = bot.journal.save_token

                def saving(*args: object) -> None:
                    assert Peer.parse(chat) in load_profile(whole.private).excluded
                    save(*args)

                monkeypatch.setattr(bot.journal, "save_token", saving)
                assert await asyncio.to_thread(setup) == 0
                # No cycle has run since.
                assert not (await client.call("tg_search", query="DIALOGUE-1"))["items"]
                assert (await client.call("tg_search", query="API-314"))["items"]
            assert instance.paired
            assert b"DIALOGUE-1" not in (whole.index / "index.sqlite").read_bytes()
        finally:
            whole.close()


async def test_autostart_does_not_repeat_what_only_the_operator_can_fix(whole: Whole) -> None:
    environment = whole.env | {AUTOSTART: "1"}
    whole.set(auth_lost=True)
    for expected in (0, 1):  # a success for launchd, a failure in a terminal
        with whole.stderr.open("a") as log:
            process = await asyncio.create_subprocess_exec(
                *whole.argv("start", whole.name), env=environment, cwd=whole.root, stderr=log
            )
        assert await asyncio.wait_for(process.wait(), 30) == expected
        environment = whole.env
    assert "code=auth_required" in whole.log and whole.free()
    report = whole.run("doctor", whole.name)
    assert report.returncode == 1
    assert "sync.last_result: PROBLEM auth_required" in report.stdout
    assert "sync.failures_in_a_row: 2" in report.stdout
    assert "sync.last_ok_ago_s: never" in report.stdout
