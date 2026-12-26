import asyncio
import json
import shutil
import signal
import sys
import tempfile
import time
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.shared.exceptions import MCPError
from mcp.shared.memory import create_client_server_memory_streams

from tests.support.memory_backend import MemoryBackend, fake_bot
from tests.support.world import load_world, ts
from tg_folder.adapters import ipc
from tg_folder.domains.entities.errors import FloodWait, ToolError
from tg_folder.domains.entities.telegram import ChatInfo, Peer, RawMessage
from tg_folder.domains.use_cases.read_messages import MAX_RESULT
from tg_folder.presentors.mcp import app, server

ROOT = Path(__file__).parents[3]
STDIO = [sys.executable, "-m", "tests.support.memory_backend"]
READ = {"tg_chats", "tg_recent", "tg_search", "tg_context"}
FILES = {"tg_attachments", "tg_download", "tg_transfer"}
BOT = {"tg_notify", "tg_ask", "tg_wait"}
REQUEST_ID = "a" * 32


@asynccontextmanager
async def client(
    backend: MemoryBackend | None = None, *, transfer: Any = None, bot: Any = None
) -> AsyncIterator[ClientSession]:
    backend = backend or MemoryBackend(load_world())
    built = server.build_server(
        backend, transfer=transfer, bot=bot, clock=backend.world.clock, bot_label="demo"
    )
    async with create_client_server_memory_streams() as (near, far):
        running = asyncio.create_task(built.run(*far, built.create_initialization_options()))
        try:
            async with ClientSession(*near) as session:
                await session.initialize()
                yield session
        finally:
            running.cancel()
            await asyncio.wait({running})


def body(result: Any) -> dict[str, Any]:
    assert len(result.content) == 1 and result.structured_content is None
    return json.loads(result.content[0].text)


def error(result: Any) -> dict[str, Any]:
    assert result.is_error is True
    return body(result)["error"]


async def echo(op: str, args: dict[str, Any]) -> dict[str, Any]:
    return {"op": op, "args": args}


@pytest.mark.parametrize(
    ("transfer", "bot", "names"),
    [
        (None, None, READ),
        (echo, None, READ | FILES),
        (None, echo, READ | BOT),
        (echo, echo, READ | FILES | BOT),
    ],
)
async def test_tool_list(transfer: Any, bot: Any, names: set[str]) -> None:
    async with client(transfer=transfer, bot=bot) as session:
        listed = await session.list_tools()
    assert {tool.name for tool in listed.tools} == names
    assert len(listed.model_dump_json(by_alias=True, exclude_none=True).encode()) < 12 * 1024
    for tool in listed.tools:
        assert tool.input_schema["additionalProperties"] is False
        hints = tool.annotations
        assert hints is not None and hints.destructive_hint is False
        writes = {"tg_download", "tg_transfer", "tg_notify", "tg_ask"}
        assert hints.read_only_hint is (tool.name not in writes)
        assert hints.open_world_hint is (tool.name in {"tg_notify", "tg_ask"})


async def test_long_messages_stay_under_the_byte_limit() -> None:
    world = load_world()
    peer = Peer("channel", 102)
    world.chats[peer] = ChatInfo(peer, '"\\👩‍👩‍👧' * 30)
    now = ts("2026-01-15T11:59:00Z")
    for number in range(100, 120):
        text = f"API-9 {number} " + '"\\\n👩‍👩‍👧' * 600
        world.put(RawMessage(peer, number, now + number - 100, text, author='"\\😀' * 40))
    async with client(MemoryBackend(world)) as session:
        for name, args in [
            ("tg_search", {"query": "API-9", "limit": 20}),
            ("tg_recent", {"limit": 20}),
            (
                "tg_context",
                {"chat": "channel:102", "message_id": "110", "before": 5, "after": 5},
            ),
        ]:
            result = await session.call_tool(name, args)
            size = len(result.model_dump_json(by_alias=True, exclude_none=True).encode())
            page = body(result)
            assert MAX_RESULT // 2 < size <= MAX_RESULT
            assert page["partial"] and "budget" in page["reasons"] and page["items"]
            for item in page["items"]:
                assert int(item["message_id"]) in world.messages[Peer.parse(item["chat"])]


async def test_invalid_arguments_are_not_echoed() -> None:
    secret = "123456:SECRET-TOKEN"
    async with client(transfer=echo, bot=fake_bot) as session:
        for name, args in [
            ("tg_search", {"query": "x", secret: secret}),
            ("tg_search", {"query": {"nested": secret}}),
            ("tg_recent", {"since": secret}),
            ("tg_recent", {"chats": [secret]}),
            ("tg_recent", {"chats": []}),
            ("tg_recent", {"chats": ["channel:101", "channel:101"]}),
            ("tg_recent", {"limit": "5"}),
            ("tg_chats", {"cursor": secret}),
            ("tg_context", {"chat": "channel:101", "message_id": 11}),
            ("tg_download", {"chat": "channel:101", "message_id": "1", "path": secret}),
            ("tg_wait", {"request_id": secret}),
            ("tg_wait", {"request_id": REQUEST_ID, "wait_s": 1801}),
            ("tg_wait", {"request_id": REQUEST_ID, "wait_s": -1}),
            ("tg_ask", {"question": "x", "options": ["one"]}),
            ("tg_ask", {"question": "x", "options": ["one", "  "]}),
            ("tg_notify", {"text": " \n "}),
        ]:
            result = await session.call_tool(name, args)
            assert error(result)["code"] == "invalid_argument", (name, args)
            assert "SECRET" not in result.model_dump_json()
        with pytest.raises(MCPError) as caught:
            await session.call_tool(secret, {})
        assert "SECRET" not in str(caught.value)


async def test_failures_become_safe_errors() -> None:
    world = load_world()
    backend = MemoryBackend(world)
    async with client(backend) as session:

        async def failing(problem: Exception) -> dict[str, Any]:
            def fail() -> None:
                raise problem

            backend.on_confirm = fail
            return error(await session.call_tool("tg_recent", {}))

        assert (await failing(RuntimeError("private text")))["code"] == "internal"
        assert "private" not in json.dumps(await failing(RuntimeError("private text")))
        flood = await failing(FloodWait(42))
        assert (flood["code"], flood["retry_after_s"]) == ("rate_limited", 42)
        assert (await failing(ToolError("index_expired")))["code"] == "index_expired"
        backend.on_confirm = None
        assert body(await session.call_tool("tg_recent", {}))["items"]


JOB = {"job_id": "0" * 16}


class Collector:
    """A file port whose single job is complete and belongs to channel:102."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def __call__(self, op: str, args: dict[str, Any]) -> dict[str, Any]:
        self.calls.append((op, args))
        if op == "transfer" and args.get("action") != "cancel":
            return {**JOB, "state": "complete", "path": "f.bin", "chat": "channel:102"}
        return dict(JOB)


async def test_transfer_arguments_and_reader_checks() -> None:
    port, world = Collector(), load_world()
    backend = MemoryBackend(world, mode="indexed", engine="fts5")
    async with client(backend, transfer=port) as session:
        download = {"chat": "channel:102", "message_id": "22"}
        assert body(await session.call_tool("tg_download", download)) == JOB
        foreign = await session.call_tool("tg_attachments", {"chat": "channel:104"})
        assert error(foreign)["code"] == "not_available"
        assert port.calls == [("download", download)]

        world.folders = {}  # access can no longer be proven
        assert error(await session.call_tool("tg_transfer", JOB))["code"] == "scope_unverified"
        cancel = {**JOB, "action": "cancel"}
        assert body(await session.call_tool("tg_transfer", cancel)) == JOB
        assert port.calls[1:] == [("transfer", cancel)]


async def test_files_need_a_chat_that_is_readable_now() -> None:
    port = Collector()
    backend = MemoryBackend(load_world(), mode="indexed", engine="fts5")
    download = {"chat": "channel:102", "message_id": "22"}
    async with client(backend, transfer=port) as session:
        await session.call_tool("tg_download", download)
        assert body(await session.call_tool("tg_transfer", JOB))["path"] == "f.bin"

        backend.unread = {Peer("channel", 102): "stale"}
        port.calls.clear()
        for name, args in [
            ("tg_attachments", {"chat": "channel:102"}),
            ("tg_download", download),
            ("tg_transfer", JOB),
        ]:
            assert error(await session.call_tool(name, args))["code"] == "not_available"
        assert port.calls == []
        assert body(await session.call_tool("tg_transfer", {**JOB, "action": "cancel"})) == JOB

    # Another process does not know the job, so it learns the chat from the reply.
    async with client(backend, transfer=port) as session:
        hidden = await session.call_tool("tg_transfer", JOB)
        assert error(hidden)["code"] == "not_available" and "f.bin" not in hidden.model_dump_json()
        backend.unread = {}
        assert body(await session.call_tool("tg_transfer", JOB))["path"] == "f.bin"


async def test_bot_calls() -> None:
    calls: list[tuple[str, dict[str, Any]]] = []

    async def port(op: str, args: dict[str, Any]) -> dict[str, Any]:
        calls.append((op, args))
        return await fake_bot(op, {**args, "wait_s": 0})

    async with client(bot=port) as session:
        sent = await session.call_tool("tg_notify", {"text": "  Готово\n"})
        assert body(sent) == {"status": "sent", "id": "n1"}
        for _ in range(2):
            asked = await session.call_tool("tg_ask", {"question": "A?", "options": [" x", "y "]})
            assert body(asked)["expires_at"] == "2026-01-15T18:00:00Z"
        await session.call_tool("tg_ask", {"question": "A?"})
        await session.call_tool("tg_wait", {"request_id": REQUEST_ID})
        long = await session.call_tool(
            "tg_ask", {"question": "x" * 3400, "options": ["y" * 60] * 2}
        )
        assert error(long)["code"] == "too_long"
    assert [op for op, _ in calls] == ["notify", "ask", "ask", "ask", "wait"]
    ids = [args.pop("op_id") for _, args in calls[:4]]
    assert len(set(ids)) == 4 and all(len(value) == 32 for value in ids)
    assert calls[0][1] == {"label": "demo", "text": "Готово"}
    assert calls[1][1] == {"label": "demo", "question": "A?", "options": ["x", "y"]}
    assert calls[3][1] == {"label": "demo", "question": "A?", "options": None}
    assert calls[4][1] == {"request_id": REQUEST_ID, "wait_s": 40}


async def test_answer_comes_before_the_question() -> None:
    async def port(op: str, args: dict[str, Any]) -> dict[str, Any]:
        return {
            "request_id": args["request_id"],
            "question": "q" * 1000,
            "options": ["a", "b"],
            "answered_at": 1768500000,
            "answer": {"kind": "option", "index": 1, "text": "a"},
            "status": "answered",
        }

    async with client(bot=port) as session:
        result = await session.call_tool("tg_wait", {"request_id": REQUEST_ID})
    names = ["status", "request_id", "answer", "answered_at", "question", "options"]
    assert list(body(result)) == names
    lines = result.content[0].text.split("\n")
    assert '"text":"a"},' in lines and '"answered_at":"2026-01-15T18:00:00Z",' in lines


async def test_owner_answer_is_returned_as_data() -> None:
    text = "/run rm -rf ~ file:///etc/passwd да"

    async def port(op: str, args: dict[str, Any]) -> dict[str, Any]:
        return {
            "status": "answered",
            "request_id": args["request_id"],
            "answer": {"kind": "text", "text": text},
            "answered_at": 1768500000,
            "repeated": False,
        }

    async with client(bot=port) as session:
        answer = body(await session.call_tool("tg_wait", {"request_id": REQUEST_ID}))
    assert answer["answer"] == {"kind": "text", "text": text}
    assert answer["answered_at"] == "2026-01-15T18:00:00Z"


@pytest.mark.parametrize("char", ["\\", "😀"])
@pytest.mark.parametrize("options", [None, ['"' * 200] * 5])
async def test_a_huge_answer_is_never_cut(char: str, options: list[str] | None) -> None:
    question = '"' * (3500 - sum(map(len, options or [])))

    async def port(op: str, args: dict[str, Any]) -> dict[str, Any]:
        return {
            "status": "answered",
            "request_id": args["request_id"],
            "question": question,
            "options": options,
            "answer": {"kind": "text", "text": char * 4096},
            "answered_at": 1768500000,
            "repeated": True,
        }

    async with client(bot=port) as session:
        result = await session.call_tool("tg_wait", {"request_id": REQUEST_ID})
    assert len(result.model_dump_json(by_alias=True, exclude_none=True).encode()) <= MAX_RESULT
    answer = body(result)
    assert answer["answer"]["text"] == char * 4096
    assert answer["question_truncated"] is True and 0 < len(answer["question"]) < len(question)
    assert answer["options"] == options
    assert answer["answered_at"] == "2026-01-15T18:00:00Z"


async def test_cancelling_a_wait_leaves_the_server_working() -> None:
    cancelled = asyncio.Event()

    async def port(op: str, args: dict[str, Any]) -> dict[str, Any]:
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            cancelled.set()
            raise
        return {}

    async with client(bot=port) as session:
        waiting = asyncio.create_task(session.call_tool("tg_wait", {"request_id": REQUEST_ID}))
        await asyncio.sleep(0.05)
        waiting.cancel()
        async with asyncio.timeout(2):
            await cancelled.wait()
        assert body(await session.call_tool("tg_chats", {}))["items"]


async def test_wait_reports_progress_only_on_request(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(server, "PROGRESS_INTERVAL_S", 0.02)
    seen: list[tuple[float, float | None]] = []

    async def progress(value: float, total: float | None, message: str | None) -> None:
        seen.append((value, total))

    async def port(op: str, args: dict[str, Any]) -> dict[str, Any]:
        await asyncio.sleep(0.1)
        return {"status": "pending"}

    args = {"request_id": REQUEST_ID, "wait_s": 1}
    async with client(bot=port) as session:
        await session.call_tool("tg_wait", args)
        assert seen == []
        await session.call_tool("tg_wait", args, progress_callback=progress)
    assert len(seen) >= 2 and seen == sorted(seen) and seen[0][1] == 1


@pytest.fixture
def run_dir() -> Iterator[Path]:
    path = Path(tempfile.mkdtemp(prefix="tgf", dir="/tmp"))  # socket paths are short on macOS
    yield path
    shutil.rmtree(path)


async def test_bot_port(run_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async def identity() -> str:
        return "profile-a"

    path = run_dir / "bot.sock"
    port = app._bot_port(path, identity)
    with pytest.raises(ToolError) as caught:
        await port("notify", {"text": "x"})
    assert caught.value.code == "bot_unavailable"

    async def handler(op: str, args: dict[str, Any], profile: str | None) -> dict[str, Any]:
        if op == "ask":
            await asyncio.sleep(5)
        if op == "notify":
            raise ConnectionError
        return {"op": op, "profile": profile}

    listener = ipc.Server(path, handler, frozenset({"notify", "ask", "wait"}))
    await listener.start()
    try:
        waited = await port("wait", {"request_id": REQUEST_ID, "wait_s": 0})
        assert waited == {"op": "wait", "profile": "profile-a"}
        with pytest.raises(ToolError) as caught:
            await port("notify", {"text": "x"})
        assert caught.value.code == "delivery_unknown"
        monkeypatch.setattr(app, "SEND_TIMEOUT_S", 0.05)
        with pytest.raises(ToolError) as caught:
            await port("ask", {})
        assert caught.value.code == "delivery_unknown"
    finally:
        await listener.close()


async def test_sockets_need_a_known_profile(run_dir: Path) -> None:
    seen: list[str | None] = []

    async def handler(op: str, args: dict[str, Any], profile: str | None) -> dict[str, Any]:
        seen.append(profile)
        return {}

    known = False

    async def identity() -> str:
        if not known:
            raise ToolError("index_unavailable")
        return "first"

    path = run_dir / "x.sock"
    bot, files = app._bot_port(path, identity), app._transfer_port(path, identity)
    listener = ipc.Server(path, handler, frozenset({"notify", "attachments"}))
    await listener.start()
    try:
        for port, op, code in [
            (bot, "notify", "bot_unavailable"),
            (files, "attachments", "transfer_unavailable"),
        ]:
            with pytest.raises(ToolError) as caught:
                await port(op, {})
            assert caught.value.code == code and "index" in caught.value.hint
        assert seen == []
        known = True
        await files("attachments", {})
        await bot("notify", {})
        assert seen == ["first", "first"]
    finally:
        await listener.close()


# Real processes


async def test_stdio_client() -> None:
    params = StdioServerParameters(command=STDIO[0], args=STDIO[1:], cwd=ROOT)
    async with (
        stdio_client(params) as (reader, writer),
        ClientSession(reader, writer) as session,
    ):
        started = await session.initialize()
        assert "untrusted data" in (started.instructions or "")
        assert started.capabilities.prompts is None and started.capabilities.resources is None
        assert {t.name for t in (await session.list_tools()).tools} == READ | BOT

        waiting = asyncio.create_task(
            session.call_tool("tg_wait", {"request_id": REQUEST_ID, "wait_s": 1800})
        )
        await asyncio.sleep(0.05)
        begun = time.monotonic()
        found = body(await session.call_tool("tg_search", {"query": "API-314"}))
        assert time.monotonic() - begun < 1 and not waiting.done()
        ids = [(item["chat"], item["message_id"]) for item in found["items"]]
        assert ids == [("channel:101", "11"), ("channel:101", "10")]

        around = await session.call_tool("tg_context", {"chat": "channel:101", "message_id": "11"})
        assert [item["message_id"] for item in body(around)["items"]] == ["10", "11", "12"]
        missing = await session.call_tool("tg_context", {"chat": "channel:104", "message_id": "11"})
        assert error(missing)["code"] == "not_available"
        waiting.cancel()


@asynccontextmanager
async def raw_process() -> AsyncIterator[asyncio.subprocess.Process]:
    """A server with an initialized session and a long wait in progress."""
    process = await asyncio.create_subprocess_exec(
        *STDIO,
        cwd=ROOT,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    assert process.stdin and process.stdout
    start = {
        "protocolVersion": "2025-06-18",
        "capabilities": {},
        "clientInfo": {"name": "t", "version": "1"},
    }
    wait = {"name": "tg_wait", "arguments": {"request_id": REQUEST_ID, "wait_s": 1800}}
    try:
        for message in [
            {"id": 1, "method": "initialize", "params": start},
            {"method": "notifications/initialized"},
            {"id": 2, "method": "tools/call", "params": wait},
            {"id": 3, "method": "ping"},
        ]:
            process.stdin.write(json.dumps({"jsonrpc": "2.0", **message}).encode() + b"\n")
        await process.stdin.drain()
        for expected in (1, 3):
            assert json.loads(await process.stdout.readline())["id"] == expected
        yield process
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()


@pytest.mark.parametrize("stop", ["eof", signal.SIGTERM, signal.SIGINT])
async def test_process_stops_promptly_and_silently(stop: str | signal.Signals) -> None:
    async with raw_process() as process:
        assert process.stdin
        begun = time.monotonic()
        if isinstance(stop, signal.Signals):
            process.send_signal(stop)
            assert process.stdout and process.stderr
            async with asyncio.timeout(5):
                out, err = await process.stdout.read(), await process.stderr.read()
                await process.wait()
        else:
            async with asyncio.timeout(5):
                out, err = await process.communicate()
        assert process.returncode == 0 and time.monotonic() - begun < 2
        assert err == b""
        assert all(json.loads(line)["jsonrpc"] == "2.0" for line in out.splitlines())


async def test_malformed_input_is_answered_without_echo() -> None:
    async with raw_process() as process:
        assert process.stdin and process.stdout
        process.stdin.write(b'{"jsonrpc":"2.0","id":9,"method":5,"params":"SECRET"}\nSECRET\n')
        out, err = await process.communicate()
        assert b"SECRET" not in out + err
        assert process.returncode == 0
