"""Acceptance rows A, B and C through the real CLI, stdio and separate processes."""

import asyncio
import json
import signal
from collections.abc import Iterator

import pytest

from tests.support.stack import SECRETS, CallFailed, Stack, stack_fixture

BASE = ["tg_chats", "tg_recent", "tg_search", "tg_context"]
FILES = ["tg_attachments", "tg_download", "tg_transfer"]
BOT = ["tg_notify", "tg_ask", "tg_wait"]


@pytest.fixture
def stack() -> Iterator[Stack]:
    yield from stack_fixture()


both = pytest.mark.parametrize("mode", ["live", "indexed"])


def prepare(stack: Stack, mode: str) -> None:
    if mode == "indexed":
        done = stack.sync()
        assert done.returncode == 0, done.stderr


def ids(result: dict) -> list[tuple[str, str]]:
    return [(item["chat"], item["message_id"]) for item in result["items"]]


@both
async def test_read_scenario(stack: Stack, mode: str) -> None:
    """A01, A05, A06, A07, B01, B02 on one connection."""
    prepare(stack, mode)
    async with stack.client(mode) as client:
        assert await client.tools() == BASE

        chats = await client.call("tg_chats")
        assert chats["mode"] == mode
        assert [item["chat"] for item in chats["items"]] == ["channel:101", "channel:102"]

        found = await client.call("tg_search", query="API-314")
        assert sorted(ids(found)) == [("channel:101", "10"), ("channel:101", "11")]
        for query in ("!42", "retry_policy", "регрессия", "РЕГРЕССИЯ"):
            assert ids(await client.call("tg_search", query=query)) == [("channel:102", "15")]
        for query in ('"', "", "!!!"):
            with pytest.raises(CallFailed, match="invalid_argument"):
                await client.call("tg_search", query=query)
        assert ids(await client.call("tg_search", query="API-314 OR retry_policy")) == []

        context = await client.call("tg_context", chat="channel:101", message_id="11")
        assert ids(context) == [("channel:101", i) for i in ("10", "11", "12")]

        recent = await client.call("tg_recent")
        assert {key for key, _ in ids(recent)} == {"channel:101", "channel:102"}
        assert len({key for key, _ in ids(recent)[:2]}) == 2  # one from each chat first
        sixteen = next(i for i in recent["items"] if i["message_id"] == "16")
        assert "reply_to" not in sixteen or sixteen["reply_to"] is None

        errors = []
        for chat, message in (("channel:104", "11"), ("channel:999", "1"), ("channel:102", "17")):
            with pytest.raises(CallFailed) as failure:
                await client.call("tg_context", chat=chat, message_id=message)
            errors.append(failure.value.error)
        assert errors[0]["code"] == "not_available" and errors[0] == errors[1] == errors[2]
        with pytest.raises(CallFailed, match="not_available"):
            await client.call("tg_recent", chats=["channel:101", "channel:104"])

        output = "\n".join(client.raw)
    leaks = ["EXCLUDE_", "Соседняя папка", "Исключённый", "Документация", *SECRETS]
    for text in (output, stack.stderr.read_text()):
        assert not [leak for leak in leaks if leak in text]


@both
async def test_folder_changes(stack: Stack, mode: str) -> None:
    """A04 and the start of C01."""
    prepare(stack, mode)
    async with stack.client(mode) as client:
        page = await client.call("tg_chats", limit=1)
        assert page["next_cursor"]
        stack.at("12:05")
        stack.include("channel:105")
        prepare(stack, mode)
        with pytest.raises(CallFailed, match="scope_changed"):
            await client.call("tg_chats", limit=1, cursor=page["next_cursor"])
        found = await client.call("tg_search", query="API-314")
        assert ("channel:105", "11") in ids(found)

        page = await client.call("tg_chats", limit=1)
        stack.at("12:10")
        stack.remove("channel:101")
        prepare(stack, mode)
        with pytest.raises(CallFailed, match="scope_changed"):
            await client.call("tg_chats", limit=1, cursor=page["next_cursor"])
        with pytest.raises(CallFailed, match="not_available"):
            await client.call("tg_context", chat="channel:101", message_id="11")
        assert ids(await client.call("tg_search", query="API-314")) == [("channel:105", "11")]


async def test_index_expires_without_verification(stack: Stack) -> None:
    """C01: usable with a visible age, then stale, then closed."""
    stack.at("12:10")
    prepare(stack, "indexed")
    stack.set(offline=True)
    async with stack.client("indexed") as client:
        stack.at("12:11")
        fresh = await client.call("tg_search", query="API-314")
        assert len(fresh["items"]) == 2 and "stale" not in fresh["reasons"]
        assert fresh["data_as_of"] == fresh["checked_at"] == "2026-01-15T12:10:00Z"
        stack.at("12:16")
        assert stack.sync().returncode == 1
        stale = await client.call("tg_search", query="API-314")
        assert len(stale["items"]) == 2 and stale["partial"] and "stale" in stale["reasons"]
        stack.at("12:25")
        for name, arguments in (("tg_chats", {}), ("tg_search", {"query": "API-314"})):
            with pytest.raises(CallFailed, match="index_expired"):
                await client.call(name, **arguments)


@both
@pytest.mark.parametrize("change", ["empty", "missing", "renumbered", "account", "dynamic"])
async def test_unproven_folder_closes_access(stack: Stack, mode: str, change: str) -> None:
    """A02 and A03, including an index that was filled before the change."""
    prepare(stack, mode)
    folder = stack.data["folder"]
    match change:
        case "empty":
            folder["pinned_peers"], folder["include_peers"] = [], []
        case "missing" | "renumbered":
            folder["id"] = 8
        case "account":
            stack.data["account"] = "user:9002"
        case "dynamic":
            folder["unsupported"] = ["groups"]
    stack.write()
    if mode == "indexed":
        assert stack.sync().returncode == (0 if change == "empty" else 1)
    async with stack.client(mode) as client:
        if change == "empty":
            assert (await client.call("tg_recent"))["items"] == []
            assert (await client.call("tg_chats"))["items"] == []
        else:
            for name, arguments in (("tg_chats", {}), ("tg_search", {"query": "API-314"})):
                with pytest.raises(CallFailed) as failure:
                    await client.call(name, **arguments)
                assert failure.value.code in {
                    "scope_unverified",
                    "auth_required",
                    "unsupported_folder",
                }


async def test_one_owner_many_readers(stack: Stack) -> None:
    """C04: the second owner fails at once, a killed owner frees the lock."""
    async with stack.client("live") as client:
        await client.call("tg_chats")
        done = stack.sync()
        assert done.returncode != 0 and "session_busy" in done.stderr
    prepare(stack, "indexed")
    async with stack.client("indexed") as first, stack.client("indexed") as second:
        for _ in range(3):
            results = await asyncio.gather(
                first.call("tg_search", query="API-314"),
                second.call("tg_search", query="API-314"),
                asyncio.to_thread(stack.sync),
            )
            assert ids(results[0]) == ids(results[1]) and results[2].returncode == 0

    process = await asyncio.create_subprocess_exec(
        *stack.argv(*stack.serve_args("live")),
        env=stack.env,
        cwd=stack.root,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.DEVNULL,
    )
    await asyncio.sleep(1.0)
    process.kill()
    await process.wait()
    assert stack.sync().returncode == 0


async def test_flood_wait_is_visible_and_not_retried(stack: Stack) -> None:
    async with stack.client("live") as client:
        await client.call("tg_chats")
        stack.set(flood=30)
        with pytest.raises(CallFailed, match="rate_limited") as failure:
            await client.call("tg_recent")
        assert 0 < failure.value.error["retry_after_s"] <= 30
        stack.set(flood=0)
        with pytest.raises(CallFailed, match="rate_limited"):
            await client.call("tg_recent")


async def test_live_writes_no_text(stack: Stack) -> None:
    """C06 and the live half of C01."""
    async with stack.client("live") as client:
        await client.call("tg_recent")
        await client.call("tg_search", query="API-314")
    assert not stack.index.exists()
    for path in stack.root.rglob("*"):
        if path.is_file() and path != stack.world_path:
            assert "идемпотентные".encode() not in path.read_bytes(), path


async def test_index_holds_text_only(stack: Stack) -> None:
    """D01: neither excluded texts nor any attachment trace reaches the index files."""
    prepare(stack, "indexed")
    async with stack.client("indexed") as client:
        found = await client.call("tg_search", query="Приложение")
        assert ids(found) == [("channel:102", "21")] and "attachment" not in found["items"][0]
        for message in ("20", "22", "23"):
            with pytest.raises(CallFailed, match="not_available"):
                await client.call("tg_context", chat="channel:102", message_id=message)
    traces = ["EXCLUDE_", "SYNTHETIC_", "octet-stream", "image/", "2147483649", "12345", "photo"]
    for path in stack.index.rglob("*"):
        data = path.read_bytes()
        assert not [t for t in (*traces, *SECRETS) if t.encode() in data], path


@both
@pytest.mark.parametrize("files", [False, True])
@pytest.mark.parametrize("bot", [False, True])
async def test_tool_sets(stack: Stack, mode: str, files: bool, bot: bool) -> None:
    """E01, C07: the tool list depends only on the operator's arguments."""
    prepare(stack, mode)
    extra: list[object] = []
    if files:
        extra += (
            ["--downloads", stack.downloads]
            if mode == "live"
            else ["--transfer-socket", stack.files_socket]
        )
    if bot:
        extra += ["--bot-socket", stack.run_dir / "bot.sock"]
    async with stack.client(mode, *extra) as client:
        assert await client.tools() == BASE + FILES * files + BOT * bot
        listed = await client.session.list_tools()
        assert len(listed.model_dump_json(by_alias=True, exclude_none=True).encode()) <= 12 * 1024
        assert ids(await client.call("tg_search", query="API-314"))
        if files and mode == "indexed":
            with pytest.raises(CallFailed, match="transfer_unavailable"):
                await client.call("tg_attachments", chat="channel:102")
        if bot:
            with pytest.raises(CallFailed, match="bot_unavailable"):
                await client.call("tg_notify", text="Сводка")


async def test_two_profiles_stay_apart(stack: Stack) -> None:
    """C08: another profile cannot take over an index."""
    other = Stack("other")
    try:
        other.data["messages"] = [
            {
                "chat": "channel:101",
                "message_id": "11",
                "date": "2026-01-15T11:00:00Z",
                "text": "API-314 другой проект",
                "topic_id": "1",
            }
        ]
        other.write()
        prepare(stack, "indexed")
        prepare(other, "indexed")
        async with stack.client("indexed") as a, other.client("indexed") as b:
            assert len((await a.call("tg_search", query="API-314"))["items"]) == 2
            [only] = (await b.call("tg_search", query="API-314"))["items"]
            assert "другой проект" in only["text"]
        foreign = other.run("sync", "--profile", other.private, "--index", stack.index)
        assert foreign.returncode != 0
        async with stack.client("indexed") as a:
            assert len((await a.call("tg_search", query="API-314"))["items"]) == 2
    finally:
        other.close()


@pytest.mark.parametrize("stop", ["eof", "term"])
async def test_serve_stops_cleanly(stack: Stack, stop: str) -> None:
    process = await asyncio.create_subprocess_exec(
        *stack.argv(*stack.serve_args("live")),
        env=stack.env,
        cwd=stack.root,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
    )
    assert process.stdin and process.stdout
    hello = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-11-25",
            "capabilities": {},
            "clientInfo": {"name": "t", "version": "0"},
        },
    }
    process.stdin.write(json.dumps(hello).encode() + b"\n")
    await process.stdin.drain()
    assert json.loads(await asyncio.wait_for(process.stdout.readline(), 10))["id"] == 1
    if stop == "eof":
        process.stdin.close()
    else:
        process.send_signal(signal.SIGTERM)
    assert await asyncio.wait_for(process.wait(), 5) == 0
    assert await process.stdout.read() == b""
    assert stack.sync().returncode == 0  # the session lock is free again


def test_demo_needs_no_account(stack: Stack) -> None:
    demo = stack.root / "demo"
    assert stack.run("demo", "--index", demo).returncode == 0
    report = stack.run("doctor", "--index", demo)
    assert report.returncode == 0, report.stdout + report.stderr
    assert "Разработка" not in report.stdout + report.stderr
    assert stack.run("purge", "--index", demo, "--yes").returncode == 0
    assert not demo.exists()
    # A directory that is not an index is never touched.
    (stack.downloads / "mine.txt").write_text("keep")
    assert stack.run("purge", "--index", stack.downloads, "--yes").returncode != 0
    assert (stack.downloads / "mine.txt").read_text() == "keep"


@both
async def test_25_chats_are_walked_by_groups(stack: Stack, mode: str) -> None:
    """B04: eight chats per call; every chat is reached exactly once through the cursor."""
    chats = [f"channel:{number}" for number in range(501, 526)]
    for chat in chats:
        stack.data["chats"][chat] = {"name": chat}
        stack.data["messages"].append(
            {"chat": chat, "message_id": "1", "date": "2026-01-15T11:00:00Z", "text": "ЕДИНЫЙ-7"}
        )
    stack.data["folder"].update(pinned_peers=[], include_peers=chats, exclude_peers=[])
    stack.write()
    prepare(stack, mode)
    async with stack.client(mode) as client:
        seen: list[str] = []
        cursor, calls = {}, 0
        while True:
            found = await client.call("tg_search", query="ЕДИНЫЙ-7", limit=20, **cursor)
            seen += [chat for chat, _ in ids(found)]
            calls += 1
            assert found["coverage"]["chats_available"] == 25
            assert found["coverage"]["chats_scanned"] <= 8
            if found["next_cursor"] is None:
                break
            assert found["partial"] and "more_chats" in found["reasons"]
            cursor = {"cursor": found["next_cursor"]}
        assert calls == 4 and sorted(seen) == chats
        assert not found["partial"]


async def test_a_longer_history_makes_old_messages_searchable(stack: Stack) -> None:
    old = {"date": "2025-08-01T10:00:00Z", "text": "OLDKEY-7 from last summer"}
    stack.data["messages"].append({"chat": "channel:101", "message_id": "1", **old})
    stack.write()
    window = {"query": "OLDKEY-7", "since": "2025-07-20T00:00:00Z"}
    prepare(stack, "indexed")
    async with stack.client("indexed") as client:
        before = await client.call("tg_search", **window)
        assert before["items"] == [] and "history_gap" in before["reasons"]
        days = ("--retention-days", 180)
        done = await asyncio.to_thread(
            stack.run, "sync", "--profile", stack.private, "--index", stack.index, *days
        )
        assert done.returncode == 0, done.stderr
        after = await client.call("tg_search", **window)  # the server was not restarted
        assert ids(after) == [("channel:101", "1")] and not after["reasons"]
        assert ids(await client.call("tg_search", query="OLDKEY-7")) == []  # 14 days by default
