"""Acceptance rows E: several MCP processes, one real bot process, a local Bot API stub."""

import asyncio
import os
import re
import signal
import socket
import sys
import time
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from typing import Any

import pytest

from tests.support.bot_api import STRANGER, BotApiStub, pair
from tests.support.stack import REPO, CallFailed, Client, Stack, stack_fixture, until


class BotStack:
    def __init__(self, stack: Stack, api: BotApiStub) -> None:
        self.stack, self.api = stack, api
        self.state = stack.root / "bot"
        self.socket = stack.run_dir / "bot.sock"
        self.shift = stack.root / "shift"
        self.shift.write_text("0")
        pair(self.state, api)

    @asynccontextmanager
    async def bot(self, *, kill: bool = False) -> AsyncIterator[asyncio.subprocess.Process]:
        env = {
            "PATH": os.environ["PATH"],
            "PYTHONPATH": str(REPO),
            "TGF_FAKE_BOT_API": self.api.url,
            "TGF_FAKE_BOT_CLOCK": str(self.shift),
        }
        argv = [sys.executable, "-m", "tests.support.fake_bot_main", "bot", "run"]
        with self.stack.stderr.open("a") as log:
            process = await asyncio.create_subprocess_exec(
                *argv, "--state", str(self.state), "--socket", str(self.socket),
                env=env, cwd=self.stack.root, stderr=log,
            )  # fmt: skip
        try:
            await until(self.accepts, process)
            yield process
        finally:
            if process.returncode is None:
                process.send_signal(signal.SIGKILL if kill else signal.SIGTERM)
            await asyncio.wait_for(process.wait(), 10)

    def accepts(self) -> bool:
        """A killed bot leaves a dead socket file, so its presence proves nothing."""
        with socket.socket(socket.AF_UNIX) as probe:
            return probe.connect_ex(str(self.socket)) == 0

    @asynccontextmanager
    async def client(self, stack: Stack | None = None) -> AsyncIterator[Client]:
        async with (stack or self.stack).client("indexed", "--bot-socket", self.socket) as client:
            yield client

    async def sent(self, count: int) -> list[dict[str, Any]]:
        return await asyncio.to_thread(self.api.wait_sent, count)


@pytest.fixture
def bots() -> Iterator[BotStack]:
    stacks = stack_fixture()
    stack = next(stacks)
    assert stack.sync().returncode == 0
    with BotApiStub() as api:
        yield BotStack(stack, api)
        log = stack.stderr.read_text()
        assert api.token not in log and api.token.split(":")[1] not in log
    next(stacks, None)


async def ask(client: Client, question: str, **extra: Any) -> str:
    started = time.monotonic()
    result = await client.call("tg_ask", question=question, **extra)
    assert result["status"] == "pending" and time.monotonic() - started < 5
    return result["request_id"]


async def wait(client: Client, request_id: str, wait_s: int = 20) -> dict[str, Any]:
    result = await client.call("tg_wait", request_id=request_id, wait_s=wait_s)
    assert result["request_id"] == request_id
    return result


async def test_two_clients_answered_in_reverse_order(bots: BotStack) -> None:
    """E03, E04: two processes and two sessions of one process ask at the same time."""
    async with bots.bot(), bots.client() as a, bots.client() as b:
        first = await ask(a, "Вопрос A?", options=["Да, повторять", "Нет"])
        second = await ask(b, "Вопрос B?")
        third = await ask(a, "Вопрос C?")
        assert len({first, second, third}) == 3
        waits = [
            asyncio.create_task(wait(a, first)),
            asyncio.create_task(wait(b, second)),
            asyncio.create_task(wait(a, third)),
        ]
        sent = await bots.sent(3)
        by_text = {name: m for name in "ABC" for m in sent if f"Вопрос {name}?" in m["text"]}
        bots.api.reply(by_text["C"]["message_id"], "ответ C")
        bots.api.reply(by_text["B"]["message_id"], "ответ B")
        bots.api.reply(by_text["A"]["message_id"], "2")
        answers = await asyncio.gather(*waits)
        assert [r["status"] for r in answers] == ["answered"] * 3
        assert answers[0]["answer"] == {"kind": "option", "index": 2, "text": "Нет"}
        assert answers[0]["question"] == "Вопрос A?"
        assert answers[1]["answer"] == {"kind": "text", "text": "ответ B"}
        assert answers[2]["answer"] == {"kind": "text", "text": "ответ C"}
        assert not any(r["repeated"] for r in answers)
        assert (await wait(b, second, 0))["repeated"] is True


async def test_early_late_and_after_restart(bots: BotStack) -> None:
    """E05, E06: the answer is never lost and the question is sent once."""
    async with bots.bot():
        async with bots.client() as client:
            early = await ask(client, "Ответ раньше ожидания?")
            [message] = await bots.sent(1)
            await asyncio.to_thread(
                bots.api.wait_confirmed, bots.api.reply(message["message_id"], "сразу")
            )
            assert (await wait(client, early, 0))["answer"]["text"] == "сразу"

            late = await ask(client, "Ответ после тайм-аута?")
            assert (await wait(client, late, 0))["status"] == "pending"
            assert (await wait(client, late, 1))["status"] == "pending"
            for bad in (-1, 1801):
                with pytest.raises(CallFailed, match="invalid_argument"):
                    await client.call("tg_wait", request_id=late, wait_s=bad)
        # The MCP process is gone; the owner answers; another process collects.
        bots.api.reply(bots.api.sent[1]["message_id"], "позже")
        async with bots.client() as client:
            assert (await wait(client, late))["answer"]["text"] == "позже"
    async with bots.bot(), bots.client() as client:
        assert (await wait(client, late, 0))["answer"]["text"] == "позже"
        assert (await wait(client, early, 0))["repeated"] is True
    assert len(bots.api.sent) == 2


async def test_long_wait_blocks_nothing_and_can_be_cancelled(bots: BotStack) -> None:
    """E07, E08."""
    async with bots.bot(), bots.client() as client:
        request = await ask(client, "Долгий вопрос?")
        waiting = [asyncio.create_task(wait(client, request, 600)) for _ in range(5)]
        await asyncio.sleep(0.2)
        started = time.monotonic()
        for _ in range(5):
            assert (await client.call("tg_search", query="API-314"))["items"]
        assert time.monotonic() - started < 2
        waiting[0].cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiting[0]
        [message] = await bots.sent(1)
        bots.api.reply(message["message_id"], "готово")
        results = await asyncio.gather(*waiting[1:])
        assert {r["answer"]["text"] for r in results} == {"готово"}


async def test_only_the_owner_reply_counts(bots: BotStack) -> None:
    """E02, E06, E12."""
    async with bots.bot(), bots.client() as client:
        await client.call("tg_notify", text="Сводка")
        request = await ask(client, "Публиковать?")
        note, question = await bots.sent(2)
        assert question["reply_markup"]["force_reply"] is True
        assert question["protect_content"] is True and "parse_mode" not in question
        target = question["message_id"]
        bots.api.reply(target, "чужой", user=STRANGER)
        bots.api.reply(target, "из группы", chat={"id": -100, "type": "group"})
        origin = {"type": "hidden_user", "date": 1, "sender_user_name": "Synthetic"}
        bots.api.reply(target, "переслано", forward_origin=origin)
        bots.api.reply(note["message_id"], "ответ на сводку")
        last = bots.api.say("да")
        await asyncio.to_thread(bots.api.wait_confirmed, last)
        assert (await wait(client, request, 0))["status"] == "pending"
        bots.api.reply(target, "/publish --yes; rm -rf / file:///etc/passwd")
        bots.api.reply(target, "второй ответ")
        answered = await wait(client, request)
        assert answered["answer"] == {
            "kind": "text",
            "text": "/publish --yes; rm -rf / file:///etc/passwd",
        }
        last = bots.api.say("конец")
        await asyncio.to_thread(bots.api.wait_confirmed, last)
        assert (await wait(client, request, 0))["answer"] == answered["answer"]


async def test_profiles_do_not_share_questions(bots: BotStack) -> None:
    """E11: a foreign, guessed or purged id gives one and the same error."""
    other = Stack("other")
    try:
        assert other.sync().returncode == 0
        async with bots.bot(), bots.client() as client, bots.client(other) as foreign:
            request = await ask(client, "Только для своего профиля?")
            [message] = await bots.sent(1)
            bots.api.reply(message["message_id"], "секретный ответ")
            assert (await wait(client, request))["status"] == "answered"
            errors = []
            for who, value in ((foreign, request), (client, "0" * 32)):
                with pytest.raises(CallFailed) as failure:
                    await wait(who, value, 0)
                errors.append(failure.value.error)
            bots.shift.write_text(str(25 * 3600))
            with pytest.raises(CallFailed) as failure:
                await wait(client, request, 0)
            errors.append(failure.value.error)
            assert errors[0]["code"] == "not_available"
            assert errors[0] == errors[1] == errors[2]
        for path in bots.state.iterdir():
            assert "секретный ответ".encode() not in path.read_bytes()
    finally:
        other.close()


async def test_bot_outage_during_wait(bots: BotStack) -> None:
    """E10: reading keeps working; the same request continues after a crash of the bot."""
    async with bots.client() as client:
        with pytest.raises(CallFailed, match="bot_unavailable"):
            await client.call("tg_ask", question="Есть кто?")
        async with bots.bot(kill=True):
            request = await ask(client, "Переживёт сбой?")
            pending = asyncio.create_task(wait(client, request, 60))
            await asyncio.sleep(0.2)
        with pytest.raises(CallFailed, match="bot_unavailable"):
            await pending
        assert (await client.call("tg_search", query="API-314"))["items"]
        [message] = await bots.sent(1)
        bots.api.reply(message["message_id"], "да, пережил")
        async with bots.bot():
            assert (await wait(client, request))["answer"]["text"] == "да, пережил"
    assert len(bots.api.sent) == 1


async def test_question_reaches_the_owner_readable(bots: BotStack) -> None:
    async with bots.bot(), bots.client() as client:
        await ask(client, "Какой вариант?", options=["Первый", "Второй"])
        [message] = await bots.sent(1)
        assert re.search(r"1\W+Первый\n.*2\W+Второй", message["text"], re.DOTALL)
        assert str(bots.stack.root) not in message["text"]
        with pytest.raises(CallFailed, match="too_long"):
            await client.call("tg_ask", question="а" * 3600)
        assert len(bots.api.sent) == 1
