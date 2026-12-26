"""The owner channel in real installed clients: OMP, Claude Code and Codex.

    pytest -m clients tests/test_clients.py

Each client runs non-interactively with its shipped example, the real `tg-folder` program, a real
bot process, a local Bot API stub and a scripted local model. No account, no user configuration and
no outside network is used; see `support/clients_driver.py`. A client that is not installed is
skipped.
"""

import asyncio
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any

import pytest

from tests.e2e.test_bot import BotStack
from tests.support.bot_api import BotApiStub
from tests.support.clients_driver import Done, Setup, client_session, find_client, servers
from tests.support.model_stub import Call, ModelStub, Result
from tests.support.stack import Stack, stack_fixture

pytestmark = pytest.mark.clients

EXAMPLE_ONLY = Setup(approve=False)


@pytest.fixture(autouse=True)
def selected(request: pytest.FixtureRequest) -> None:
    if "clients" not in request.config.getoption("-m"):
        pytest.skip("starts installed clients; run with -m clients")


@pytest.fixture
def bots(selected: None) -> Iterator[BotStack]:
    stacks = stack_fixture()
    stack = next(stacks)
    move_to_now(stack)
    assert stack.sync().returncode == 0
    with BotApiStub() as api:
        yield BotStack(stack, api)
    next(stacks, None)


def move_to_now(stack: Stack) -> None:
    """The clients start the real program, which reads the real clock."""
    now = datetime.now(UTC)
    shift = now - datetime.fromisoformat(stack.data["clock"])
    for message in stack.data["messages"]:
        moved = datetime.fromisoformat(message["date"]) + shift
        message["date"] = moved.strftime("%Y-%m-%dT%H:%M:%SZ")
    stack.set(clock=now.strftime("%Y-%m-%dT%H:%M:%SZ"))


def ask(question: str) -> Call:
    return Call("tg_ask", {"question": question})


def wait(seconds: int) -> Call:
    def arguments(results: list[Result]) -> dict[str, Any]:
        [asked] = [result for result in results if result.tool == "tg_ask"]
        return {"request_id": asked.data["request_id"], "wait_s": seconds}

    return Call("tg_wait", arguments)


class Run:
    def __init__(self, model: ModelStub, task: asyncio.Task[Done]) -> None:
        self.model, self.task = model, task

    async def reached(self, step: int) -> None:
        """The client has received this call from the model and had time to pass it on."""
        await self.until(lambda: step in self.model.issued)
        await asyncio.sleep(0.5)
        assert len(self.model.results) == step, self.model.results[step:]

    async def until(self, condition: Callable[[], bool]) -> None:
        async with asyncio.timeout(40):
            while not condition():
                assert not self.task.done(), (self.model.errors, self.task.result())
                await asyncio.sleep(0.05)

    async def finish(self, seconds: float = 40) -> list[Result]:
        done = await asyncio.wait_for(asyncio.shield(self.task), seconds)
        assert done.code == 0 and not self.model.errors, (self.model.errors, done)
        # Everything outside was refused; a model provider must not even be tried.
        assert not [line for line in self.model.other if "anthropic" in line or "openai" in line]
        return self.model.results


@asynccontextmanager
async def running(
    name: str, bots: BotStack, steps: list[Call | str], setup: Setup
) -> AsyncIterator[Run]:
    binary = find_client(name)
    if binary is None:
        pytest.skip(f"{name} is not installed")
    with ModelStub(steps) as model:
        async with client_session(name, binary, bots.stack, model, setup) as task:
            yield Run(model, task)


async def reply(bots: BotStack, question: str, answer: str) -> None:
    [message] = [m for m in bots.api.sent if question in m["text"]]
    bots.api.reply(message["message_id"], answer)


@pytest.mark.parametrize(
    ("name", "setup"),
    [
        pytest.param("omp", EXAMPLE_ONLY, id="omp"),
        pytest.param("omp", Setup(approve=True), id="omp-always-ask"),
        pytest.param("omp", Setup(approve=False, shared=False), id="omp-not-shared"),
        pytest.param("omp", Setup(approve=True, commands=False), id="omp-top-level-tools"),
        pytest.param("claude", Setup(), id="claude"),
        pytest.param("codex", Setup(), id="codex"),
    ],
)
async def test_search_ask_wait_notify(bots: BotStack, name: str, setup: Setup) -> None:
    steps: list[Call | str] = [
        Call("tg_search", {"query": "API-314"}),
        ask("Какие запросы повторять?"),
        wait(30),
        Call("tg_notify", {"text": "Готово"}),
        "done",
    ]
    async with bots.bot(), running(name, bots, steps, setup) as run:
        await run.reached(2)
        await reply(bots, "Какие запросы повторять?", "только идемпотентные")
        search, asked, answered, notified = await run.finish()
    assert '"message_id":"11"' in search.text and "API-314" in search.text
    assert asked.data["status"] == "pending"
    assert answered.data["status"] == "answered"
    assert answered.data["request_id"] == asked.data["request_id"]
    assert answered.data["question"] == "Какие запросы повторять?"
    assert answered.data["answer"] == {"kind": "text", "text": "только идемпотентные"}
    assert notified.data["status"] == "sent"
    assert len(bots.api.sent) == 2


@pytest.mark.parametrize(
    ("first", "second", "setup", "processes"),
    [
        pytest.param("claude", "codex", Setup(), 2, id="claude-codex"),
        pytest.param("omp", "claude", Setup(), 2, id="omp-claude"),
        pytest.param("omp", "omp", EXAMPLE_ONLY, 1, id="omp-omp-one-shared-server"),
        pytest.param("omp", "omp", Setup(approve=False, shared=False), 2, id="omp-omp-not-shared"),
    ],
)
async def test_two_sessions_answered_in_reverse_order(
    bots: BotStack, first: str, second: str, setup: Setup, processes: int
) -> None:
    def steps(question: str) -> list[Call | str]:
        return [ask(question), wait(30), "done"]

    async with (
        bots.bot(),
        running(first, bots, steps("Вопрос A?"), setup) as a,
        running(second, bots, steps("Вопрос B?"), setup) as b,
    ):
        await a.reached(1)
        await b.reached(1)
        assert await asyncio.to_thread(servers, bots.stack) == processes
        await reply(bots, "Вопрос B?", "ответ B")
        await b.until(lambda: len(b.model.results) == 2)
        assert len(a.model.results) == 1  # still waiting for its own answer
        await reply(bots, "Вопрос A?", "ответ A")
        results = {"A": await a.finish(), "B": await b.finish()}
    for letter, (asked, answered) in results.items():
        assert answered.data["request_id"] == asked.data["request_id"]
        assert answered.data["question"] == f"Вопрос {letter}?"
        assert answered.data["answer"]["text"] == f"ответ {letter}"
        assert answered.data["repeated"] is False


@pytest.mark.parametrize("name", ["omp", "claude", "codex"])
async def test_wait_continues_after_pending(bots: BotStack, name: str) -> None:
    steps: list[Call | str] = [ask("Долгий вопрос?"), wait(1), wait(30), "done"]
    async with bots.bot(), running(name, bots, steps, Setup()) as run:
        await run.reached(2)
        await reply(bots, "Долгий вопрос?", "после паузы")
        asked, pending, answered = await run.finish()
    assert pending.data["status"] == "pending"
    assert pending.data["request_id"] == asked.data["request_id"]
    assert answered.data["request_id"] == asked.data["request_id"]
    assert answered.data["answer"]["text"] == "после паузы"
    assert len(bots.api.sent) == 1


@pytest.mark.parametrize(
    ("name", "setup"),
    [
        pytest.param("omp", EXAMPLE_ONLY, id="omp"),
        pytest.param("omp", Setup(approve=False, columns=0), id="omp-no-column-limit"),
        pytest.param("omp", Setup(approve=False, commands=False), id="omp-top-level-tools"),
        pytest.param("claude", Setup(), id="claude"),
        pytest.param("codex", Setup(), id="codex"),
    ],
)
async def test_long_question_does_not_hide_the_answer(
    bots: BotStack, name: str, setup: Setup
) -> None:
    question = "Подробное описание задачи и последствий. " * 20
    steps: list[Call | str] = [ask(question), wait(30), "done"]
    async with bots.bot(), running(name, bots, steps, setup) as run:
        await run.reached(1)
        await reply(bots, "Подробное описание", "второй вариант")
        _, answered = await run.finish()
    assert "второй вариант" in answered.text


@pytest.mark.parametrize("name", ["claude", "codex"])
async def test_example_alone_does_not_approve_questions(bots: BotStack, name: str) -> None:
    """Nobody can approve in a non-interactive run, so the owner gets nothing."""
    steps: list[Call | str] = [ask("Без разрешения?"), "done"]
    async with bots.bot(), running(name, bots, steps, EXAMPLE_ONLY) as run:
        [refused] = await run.finish()
    assert "request_id" not in refused.text
    assert "permission" in refused.text or "approval" in refused.text
    assert bots.api.sent == []


async def test_slow_codex_wait_beyond_its_documented_default(bots: BotStack) -> None:
    """Slow, about 70 s. The documented default of `tool_timeout_sec` is 60 s.

    Codex 0.180 itself allows 300 s, so passing 65 s alone would prove nothing about the example.
    The second session shows that this setting does limit the call.
    """

    def steps(question: str) -> list[Call | str]:
        return [ask(question), wait(120), "done"]

    async with (
        bots.bot(),
        running("codex", bots, steps("С примером?"), Setup()) as example,
        running("codex", bots, steps("С коротким пределом?"), Setup(timeout=3)) as short,
    ):
        await example.reached(1)
        _, failed = await short.finish()
        await asyncio.sleep(65)
        assert len(example.model.results) == 1
        await reply(bots, "С примером?", "через минуту")
        _, answered = await example.finish()
    assert answered.data["answer"]["text"] == "через минуту"
    assert "timed out" in failed.text
