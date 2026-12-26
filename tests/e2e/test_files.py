"""Acceptance rows D through the real CLI in both modes."""

import asyncio
import contextlib
import hashlib
import sqlite3
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from typing import Any

import pytest

from tests.support.stack import CallFailed, Client, Stack, stack_fixture, until
from tests.support.world import PHOTO_BEST, PHOTO_THUMB, content

both = pytest.mark.parametrize("mode", ["live", "indexed"])
CHAT = "channel:102"


@pytest.fixture
def stack() -> Iterator[Stack]:
    stacks = stack_fixture()
    stack = next(stacks)
    # Keep the large document out of ordinary runs; D04 has its own test profile.
    stack.message(CHAT, 21)["media"]["size"] = 40 * 512 * 1024 + 7
    stack.write()
    yield stack
    next(stacks, None)


@asynccontextmanager
async def reader(stack: Stack, mode: str) -> AsyncIterator[Client]:
    if mode == "live":
        async with stack.client("live", "--downloads", stack.downloads) as client:
            yield client
    else:
        async with (
            stack.collector(),
            stack.client("indexed", "--transfer-socket", stack.files_socket) as client,
        ):
            yield client


async def finish(client: Client, job: dict[str, Any]) -> dict[str, Any]:
    async with asyncio.timeout(20):
        while job["state"] == "running":
            await asyncio.sleep(0.05)
            job = await client.call("tg_transfer", job_id=job["job_id"])
    return job


def files(stack: Stack) -> list[str]:
    """Published files only."""
    return sorted(p.name for p in stack.downloads.iterdir() if not p.name.startswith("."))


@both
async def test_photo_without_text_and_original_document(stack: Stack, mode: str) -> None:
    """D02, D03."""
    async with reader(stack, mode) as client:
        listed = await client.call("tg_attachments", chat=CHAT)
        by_id = {item["message_id"]: item for item in listed["items"]}
        assert set(by_id) == {"20", "21", "22"}
        assert by_id["20"]["type"] == "photo" and "thumbnail" in by_id["20"]["variants"]

        for message, variant, size in (
            ("20", "best", PHOTO_BEST),
            ("20", "thumbnail", PHOTO_THUMB),
            ("22", "best", 12345),
        ):
            job = await client.call("tg_download", chat=CHAT, message_id=message, variant=variant)
            done = await finish(client, job)
            assert done["state"] == "complete", done
            data = (stack.downloads / done["path"]).read_bytes()
            assert data == content(f"{CHAT}/{message}:1:{variant}", size)
            assert done["sha256"] == hashlib.sha256(data).hexdigest()
            assert "SYNTHETIC" not in done["path"]
            again = await client.call("tg_download", chat=CHAT, message_id=message, variant=variant)
            assert again["job_id"] == done["job_id"]
        assert len(files(stack)) == 3

        with pytest.raises(CallFailed, match="variant_unavailable"):
            await client.call("tg_download", chat=CHAT, message_id="22", variant="thumbnail")
        for chat, message in ((CHAT, "23"), (CHAT, "999"), ("channel:104", "11")):
            with pytest.raises(CallFailed, match="not_available"):
                await client.call("tg_download", chat=chat, message_id=message)
        assert len(files(stack)) == 3
    if mode == "indexed":
        for path in stack.index.rglob("*"):
            assert b"SYNTHETIC" not in path.read_bytes()
        with contextlib.closing(sqlite3.connect(stack.index / "index.sqlite")) as db:
            stored = {number for (number,) in db.execute("SELECT message_id FROM messages")}
        # The photo without text left no row at all, although it was listed and downloaded.
        assert 21 in stored and 20 not in stored


@both
async def test_reads_continue_and_revocation_wins(stack: Stack, mode: str) -> None:
    """D04 (parallel reads, one transfer), D06 (revoked before publication)."""
    stack.set(download_delay=0.05)
    async with reader(stack, mode) as client:
        job = await client.call("tg_download", chat=CHAT, message_id="21")
        assert job["state"] == "running"
        same = await client.call("tg_download", chat=CHAT, message_id="21")
        assert same["job_id"] == job["job_id"]
        with pytest.raises(CallFailed, match="transfer_busy"):
            await client.call("tg_download", chat=CHAT, message_id="20")
        assert (await client.call("tg_search", query="API-314"))["items"]
        status = await client.call("tg_transfer", job_id=job["job_id"])
        assert status["state"] == "running"

        stack.remove(CHAT)
        try:
            state = (await finish(client, status))["state"]
        except CallFailed as failure:
            state = failure.code
        assert state in {"failed", "not_available"}
        assert files(stack) == []
        await until(lambda: not list(stack.downloads.glob("**/*.part")))
        if mode == "indexed":
            # The collector reports the loss to the index at once, before the next cycle.
            chats = await client.call("tg_chats")
            assert CHAT not in [item["chat"] for item in chats["items"]]


@both
async def test_cancel_removes_only_the_partial_file(stack: Stack, mode: str) -> None:
    stack.set(download_delay=0.05)
    async with reader(stack, mode) as client:
        kept = await finish(client, await client.call("tg_download", chat=CHAT, message_id="22"))
        job = await client.call("tg_download", chat=CHAT, message_id="21")
        gone = await client.call("tg_transfer", job_id=job["job_id"], action="cancel")
        assert gone["state"] == "cancelled"
        assert files(stack) == [kept["path"]]


async def test_collector_outlives_reader_and_resumes_after_restart(stack: Stack) -> None:
    """D05, D08."""
    stack.set(download_delay=0.05)
    expected = content(f"{CHAT}/21:1:best", stack.message(CHAT, 21)["media"]["size"])
    socket = ("--transfer-socket", stack.files_socket)
    async with stack.collector():
        async with stack.client("indexed", *socket) as client:
            job = await client.call("tg_download", chat=CHAT, message_id="21")
        async with stack.client("indexed", *socket) as client:
            await asyncio.sleep(0.4)
            status = await client.call("tg_transfer", job_id=job["job_id"])
            assert status["state"] == "running" and status["bytes_done"] > 0
    assert files(stack) == []

    async with stack.client("indexed", *socket) as client:
        assert (await client.call("tg_search", query="API-314"))["items"]
        with pytest.raises(CallFailed, match="transfer_unavailable"):
            await client.call("tg_attachments", chat=CHAT)
        stack.set(download_delay=0)
        async with stack.collector():
            resumed = await client.call("tg_download", chat=CHAT, message_id="21")
            assert resumed["bytes_done"] >= status["bytes_done"]
            done = await finish(client, resumed)
            assert (stack.downloads / done["path"]).read_bytes() == expected


async def test_socket_of_another_profile_is_refused(stack: Stack) -> None:
    other = Stack("other")
    try:
        assert other.sync().returncode == 0
        async with (
            stack.collector(),
            other.client("indexed", "--transfer-socket", stack.files_socket) as client,
        ):
            with pytest.raises(CallFailed, match="transfer_unavailable"):
                await client.call("tg_attachments", chat=CHAT)
            assert (await client.call("tg_search", query="API-314"))["items"]
    finally:
        other.close()


async def test_message_outside_retention_has_no_files(stack: Stack) -> None:
    """D09: the collector applies the same window as the index."""
    stack.message(CHAT, 20)["date"] = "2025-12-20T11:20:00Z"
    stack.write()
    async with reader(stack, "indexed") as client:
        with pytest.raises(CallFailed, match="not_available"):
            await client.call("tg_download", chat=CHAT, message_id="20")


@pytest.mark.parametrize(
    ("change", "code"),
    [
        ({"auth_lost": True}, "auth_required"),
        ({"account": "user:9002"}, "auth_required"),
        ({"folder": {"id": 8, "title": "x"}}, "scope_unverified"),
    ],
)
async def test_loss_found_by_a_file_request_closes_the_index(
    stack: Stack, change: dict[str, Any], code: str
) -> None:
    """SPEC 3.8 and 5.1: the text index is closed at once, not at the next cycle."""
    async with reader(stack, "indexed") as client:
        assert (await client.call("tg_search", query="API-314"))["items"]
        stack.set(**change)
        with pytest.raises(CallFailed, match=code):
            await client.call("tg_attachments", chat=CHAT)
        with pytest.raises(CallFailed, match=code):
            await client.call("tg_search", query="API-314")
