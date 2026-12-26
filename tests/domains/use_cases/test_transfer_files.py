import asyncio
import contextlib
import errno
import hashlib
import json
import os
import time
from collections.abc import AsyncGenerator, AsyncIterator, Callable, Collection, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

import psutil
import pytest

from tests.support.world import FakeSource, World, content, load_world
from tg_folder.adapters.storage.downloads import Downloads, Part
from tg_folder.domains.entities.download import Limits
from tg_folder.domains.entities.errors import FloodWait, NetworkError, ToolError
from tg_folder.domains.entities.profile import Profile
from tg_folder.domains.entities.telegram import ChatInfo, Peer, RawMedia, RawMessage, Variant
from tg_folder.domains.interfaces.source import BLOCK, Budget, ISource, Page, current_budget
from tg_folder.domains.use_cases import transfer_files as transfer
from tg_folder.domains.use_cases.transfer_files import TransferManager

CHAT = Peer("channel", 102)
KEY = str(CHAT)
SMALL = Limits(reserve=0)


class Index:
    """Records what the access index is told."""

    def __init__(self) -> None:
        self.revision = 0
        self.scopes: list[set[Peer]] = []
        self.revoked: list[Peer] = []
        self.closed: list[str] = []

    def restrict(self, scope: Collection[Peer]) -> None:
        self.revision += 1  # allowed even when nothing was lost
        self.scopes.append(set(scope))

    def revoke(self, peer: Peer) -> None:
        self.revision += 1
        self.revoked.append(peer)

    def close_index(self, reason: str) -> None:
        self.revision += 1
        self.closed.append(reason)


class Rig:
    """One download directory with its owner, which can be restarted."""

    def __init__(self, tmp_path: Path) -> None:
        self.world: World = load_world()
        self.source: ISource = FakeSource(self.world)
        self.downloads = tmp_path / "downloads"
        self.profile = Profile(tmp_path, "test-profile", self.world.account, 7)
        self.index = Index()
        self.sleeps: list[float] = []
        self.ticks = 0.0
        self.on_sleep: Callable[[], None] = lambda: None
        self.options: dict[str, Any] = {"limits": SMALL}
        self._manager: TransferManager | None = None

    @property
    def manager(self) -> TransferManager:
        if self._manager is None:
            self._manager = TransferManager(
                self.source,
                self.profile,
                Downloads(self.downloads, self.options.get("limits", Limits())),
                index=self.index,
                clock=self.world.clock,
                monotonic=lambda: self.ticks,
                sleep=self._sleep,
                **self.options,
            )
        return self._manager

    async def _sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.on_sleep()

    async def close(self) -> None:
        if self._manager:
            await self._manager.close()
            self._manager = None

    async def download(self, message_id: int, variant: str = "best") -> dict[str, Any]:
        args = {"chat": KEY, "message_id": str(message_id), "variant": variant}
        return await self.manager.handle("download", args)

    async def status(self, job: dict[str, Any], action: str = "status") -> dict[str, Any]:
        args = {"job_id": job["job_id"], "action": action}
        return await self.manager.handle("transfer", args)

    async def settled(self, job: dict[str, Any]) -> dict[str, Any]:
        async with asyncio.timeout(20):
            while (view := await self.status(job))["state"] == "running":
                await asyncio.sleep(0.001)
        return view

    async def fetch(self, message_id: int, variant: str = "best") -> dict[str, Any]:
        return await self.settled(await self.download(message_id, variant))

    async def until(self, condition: Callable[[], bool]) -> None:
        async with asyncio.timeout(5):
            while not condition():
                await asyncio.sleep(0.001)

    def document(
        self, message_id: int, size: int, *, version: int = 1, name: str | None = None, ref: int = 1
    ) -> bytes:
        """Post a document and return its bytes."""
        seed = f"doc{message_id}:{version}"
        locator = {"seed": seed, "size": size, "ref": ref}
        media = RawMedia("document", seed, {"best": Variant(size, None, locator)}, name)
        self.world.put(RawMessage(CHAT, message_id, int(self.world.now) - 60, media=media))
        return content(seed, size) if size < 2**26 else b""

    def names(self) -> list[str]:
        """Everything in the directory except the lock and the records of finished files."""
        found = [p for p in self.downloads.iterdir() if p.name != ".lock"]
        return sorted(p.name for p in found if not (p.suffix == ".json" and _is_record(p)))

    def finals(self) -> list[str]:
        return [name for name in self.names() if not name.startswith(".")]

    def data(self, view: dict[str, Any]) -> bytes:
        return (self.downloads / view["path"]).read_bytes()


def _is_record(path: Path) -> bool:
    return "name" in json.loads(path.read_text())


@pytest.fixture
async def rig(tmp_path: Path) -> AsyncIterator[Rig]:
    tmp_path.chmod(0o700)
    rig = Rig(tmp_path)
    yield rig
    await rig.close()


@contextlib.contextmanager
def refused(code: str) -> Any:
    with pytest.raises(ToolError) as caught:
        yield caught
    assert caught.value.code == code


# What is offered and delivered


async def test_attachment_list_has_only_permitted_metadata(rig: Rig) -> None:
    result = await rig.manager.handle("attachments", {"chat": KEY})
    assert [item["message_id"] for item in result["items"]] == ["22", "21", "20"]
    assert result["items"][0] == {
        "chat": KEY,
        "message_id": "22",
        "date": "2026-01-15T11:22:00Z",
        "type": "document",
        "name": "SYNTHETIC_ORIGINAL.png",
        "size": 12345,
        "mime": "image/png",
        "variants": ["best"],
    }
    assert result["items"][2]["variants"] == ["best", "thumbnail"]
    assert result["scanned"] == {"messages": 10, "newest_id": "23", "oldest_id": "11"}
    assert result["partial"] is False
    assert rig.world.count("file") == 0
    assert rig.names() == []


async def test_attachment_list_is_bounded_and_says_so(rig: Rig) -> None:
    for number in range(100, 160):
        rig.document(number, 10)
    result = await rig.manager.handle("attachments", {"chat": KEY, "limit": 10})
    assert [item["message_id"] for item in result["items"]] == [str(n) for n in range(159, 149, -1)]
    assert result["scanned"] == {"messages": 50, "newest_id": "159", "oldest_id": "110"}
    assert result["partial"] is True


async def test_foreign_rows_leave_no_trace_in_the_scan(rig: Rig) -> None:
    foreign = rig.world.messages[Peer("channel", 104)][11]
    strange = replace(foreign, id=5000)
    rig.world.tamper = lambda rows: [strange, *rows, replace(foreign, id=1)]
    result = await rig.manager.handle("attachments", {"chat": KEY})
    assert result["scanned"] == {"messages": 10, "newest_id": "23", "oldest_id": "11"}
    assert result["partial"] is True  # such an answer proves nothing about the end


async def test_page_of_another_chat_is_refused(rig: Rig) -> None:
    class Wrong(FakeSource):
        async def history(self, peer: Peer, **options: Any) -> Page:
            return await super().history(Peer("channel", 104), **options)

    rig.source = Wrong(rig.world)
    with refused("network"):
        await rig.manager.handle("attachments", {"chat": KEY})


async def test_scan_uses_the_proof_of_the_end(rig: Rig) -> None:
    await rig.manager.handle("attachments", {"chat": KEY})
    assert rig.world.count("history") == 1
    # A short page without the proof is followed by another request.
    rig.world.tamper = lambda rows: rows[:4]
    result = await rig.manager.handle("attachments", {"chat": KEY})
    assert result["scanned"]["messages"] == 10 and result["partial"] is False


async def test_attachments_of_one_message(rig: Rig) -> None:
    one = await rig.manager.handle("attachments", {"chat": KEY, "message_id": "20"})
    assert [item["message_id"] for item in one["items"]] == ["20"]
    assert (await rig.manager.handle("attachments", {"chat": KEY, "message_id": "15"}))[
        "items"
    ] == []
    for hidden in ("23", "17", "999"):
        with refused("not_available"):
            await rig.manager.handle("attachments", {"chat": KEY, "message_id": hidden})


async def test_untrusted_name_and_mime_are_cleaned_in_the_list(rig: Rig) -> None:
    variant = Variant(3, "text/html; \n<b>", {})
    media = RawMedia("document", "x", {"best": variant}, "a\u202e\n\x1b[31mb.txt")
    rig.world.put(RawMessage(CHAT, 50, int(rig.world.now), media=media))
    result = await rig.manager.handle("attachments", {"chat": KEY, "message_id": "50"})
    assert result["items"][0]["name"] == "a [31mb.txt"
    assert "mime" not in result["items"][0]


@pytest.mark.parametrize(("variant", "size"), [("best", 300_000), ("thumbnail", 5_000)])
async def test_photo_without_caption(rig: Rig, variant: str, size: int) -> None:
    started = await rig.download(20, variant)
    assert started["state"] == "running" and started["size"] == size
    assert "path" not in started
    done = await rig.settled(started)
    expected = content(f"{KEY}/20:1:{variant}", size)
    assert rig.data(done) == expected
    assert done["sha256"] == hashlib.sha256(expected).hexdigest()
    assert done["mime"] == "image/jpeg" and done["chat"] == KEY
    assert done["path"] == f"20260115-{done['job_id']}.jpg"
    assert rig.finals() == rig.names() == [done["path"]]
    assert (rig.downloads / done["path"]).stat().st_mode & 0o777 == 0o600


async def test_image_document_is_byte_exact(rig: Rig) -> None:
    done = await rig.fetch(22)
    assert rig.data(done) == content(f"{KEY}/22:1:best", 12345)
    assert done["path"].endswith(".png")


async def test_missing_thumbnail_never_falls_back(rig: Rig) -> None:
    with refused("variant_unavailable"):
        await rig.download(22, "thumbnail")
    assert rig.world.count("file") == 0


async def test_empty_file(rig: Rig) -> None:
    rig.document(50, 0)
    done = await rig.fetch(50)
    assert rig.data(done) == b"" and done["sha256"] == hashlib.sha256().hexdigest()


# Access


@pytest.mark.parametrize("message_id", [15, 23, 24, 25, 26, 999])
async def test_inadmissible_messages(rig: Rig, message_id: int) -> None:
    """Text only, protected, view-once, temporary, forwarded, missing."""
    variants = {"best": Variant(10, None, {"seed": "s", "size": 10, "ref": 1})}
    plain, once = (RawMedia("photo", "f", variants, ephemeral=flag) for flag in (False, True))
    now = int(rig.world.now)
    rig.world.put(RawMessage(CHAT, 24, now, media=once))
    rig.world.put(RawMessage(CHAT, 25, now, media=plain, ttl=True))
    rig.world.put(RawMessage(CHAT, 26, now, media=plain, forwarded=True))
    with refused("not_available"):
        await rig.download(message_id)
    assert rig.world.count("file") == 0 and rig.names() == []


async def test_protected_chat(rig: Rig) -> None:
    rig.world.chats[CHAT] = ChatInfo(CHAT, "x", noforwards=True)
    for op in ({"message_id": "22"}, {}):
        with refused("not_available"):
            await rig.manager.handle("attachments", {"chat": KEY, **op})
    assert rig.index.revoked == [CHAT, CHAT]


async def test_protection_seen_only_in_the_history(rig: Rig) -> None:
    def protect(name: str) -> None:
        if name == "history":
            rig.world.chats[CHAT] = ChatInfo(CHAT, "x", noforwards=True)

    rig.world.hook = protect
    with refused("not_available"):
        await rig.manager.handle("attachments", {"chat": KEY})
    assert rig.index.revoked == [CHAT]


LOSSES = {
    "session": "auth_required",
    "account": "auth_required",
    "folder": "scope_unverified",
    "rules": "unsupported_folder",
}


def _lose_profile(world: World, how: str) -> None:
    match how:
        case "session":
            world.auth_lost = True
        case "account":
            world.account = 1
        case "folder":
            world.folders.clear()
        case "rules":
            world.set_folder(7, unsupported=("groups",))


@pytest.mark.parametrize("how", LOSSES)
async def test_loss_of_the_profile_closes_the_index(rig: Rig, how: str) -> None:
    _lose_profile(rig.world, how)
    with refused(LOSSES[how]):
        await rig.manager.handle("attachments", {"chat": KEY})
    assert rig.index.closed == [LOSSES[how]] and rig.index.revoked == []


async def test_every_folder_check_restricts_the_index(rig: Rig) -> None:
    rig.world.exclude("channel:101")
    await rig.manager.handle("attachments", {"chat": KEY, "message_id": "20"})
    assert rig.index.scopes == [{CHAT}]


async def test_network_trouble_revokes_nothing(rig: Rig) -> None:
    rig.world.offline = True
    with refused("network"):
        await rig.download(22)
    assert (rig.index.scopes, rig.index.revoked, rig.index.closed) == ([], [], [])


OTHER = Peer("channel", 101)


@pytest.mark.parametrize("how", ["excluded", "gone", "protected", *LOSSES])
async def test_newer_loss_beats_the_last_check_of_a_job(rig: Rig, how: str) -> None:
    """The job's own check was answered before the loss, but the answer arrives after it."""
    rig.document(50, 2 * BLOCK)
    source = rig.source = Late(rig.world)
    job = await rig.download(50)
    source.hold = lambda: rig.world.count("file") == 2
    await source.held.wait()
    match how:
        case "excluded":
            rig.world.exclude(KEY)
        case "gone":
            rig.world.gone.add(CHAT)
        case "protected":
            rig.world.chats[CHAT] = ChatInfo(CHAT, "x", noforwards=True)
        case _:
            _lose_profile(rig.world, how)
    # A folder check for any chat shows the loss; a lost chat itself is noticed by its own.
    chat = OTHER if how == "excluded" else CHAT
    with contextlib.suppress(ToolError):
        await rig.manager.handle("attachments", {"chat": str(chat)})
    source.release.set()
    view = await rig.settled(job)
    assert (view["state"], view["error"]) == ("failed", LOSSES.get(how, "not_available"))
    assert rig.names() == []


async def test_newer_loss_beats_a_request_in_flight(rig: Rig) -> None:
    source = rig.source = Late(rig.world)
    source.hold = lambda: True
    request = asyncio.create_task(rig.download(22))
    await source.held.wait()
    rig.world.exclude(KEY)
    await rig.manager.handle("attachments", {"chat": str(OTHER)})
    source.release.set()
    with refused("not_available"):
        await request
    assert rig.names() == [] and rig.world.count("file") == 0


async def test_loss_recorded_by_the_collector_beats_the_last_check(rig: Rig) -> None:
    """Sync tells only the index. The manager learns from its revision."""
    rig.document(50, 2 * BLOCK)
    source = rig.source = Late(rig.world)
    job = await rig.download(50)
    source.hold = lambda: rig.world.count("file") == 2
    await source.held.wait()
    rig.world.exclude(KEY)
    rig.index.revision += 1
    source.release.set()
    view = await rig.settled(job)
    assert (view["state"], view["error"]) == ("failed", "not_available")
    assert rig.names() == []


async def test_loss_recorded_by_the_collector_beats_a_status(rig: Rig) -> None:
    source = rig.source = Late(rig.world)
    done = await rig.fetch(22)
    source.hold = lambda: True
    request = asyncio.create_task(rig.status(done))
    await source.held.wait()
    rig.world.exclude(KEY)
    rig.index.revision += 1
    source.release.set()
    with refused("not_available"):
        await request


async def test_unrelated_revision_only_repeats_the_check(rig: Rig) -> None:
    data = rig.document(50, 2 * BLOCK)

    def move(name: str) -> None:
        if name == "get" and rig.world.count("file") == 2 and rig.world.count("get") < 4:
            rig.index.revision += 1

    rig.world.hook = move
    assert rig.data(await rig.fetch(50)) == data
    assert rig.world.count("file") == 2


async def test_endless_revisions_never_publish(rig: Rig) -> None:
    rig.document(50, 2 * BLOCK)

    def move(name: str) -> None:
        if name == "get" and rig.world.count("file") == 2:
            rig.index.revision += 1

    rig.world.hook = move
    view = await rig.fetch(50)
    assert (view["state"], view["error"]) == ("paused", "network") and rig.finals() == []


async def test_parallel_checks_do_not_disturb_each_other(rig: Rig) -> None:
    rig.world.delay = 0.001
    one = {"chat": KEY, "message_id": "20"}
    await asyncio.gather(*(rig.manager.handle("attachments", one) for _ in range(8)))
    assert rig.world.count("get") == 8


@pytest.mark.parametrize(
    ("how", "seen_by"),
    [
        ("deleted", "message"),  # absence from a page is not an explicit deletion
        ("protected", "message"),
        ("protected", "scan"),
        ("replaced", "message"),
        ("replaced", "scan"),
    ],
)
async def test_lost_message_beats_the_last_check_of_its_job(
    rig: Rig, how: str, seen_by: str
) -> None:
    rig.document(50, 2 * BLOCK)
    source = rig.source = Late(rig.world)
    job = await rig.download(50)
    source.hold = lambda: rig.world.count("file") == 2
    await source.held.wait()
    _lose_message(rig, how)
    args = {"chat": KEY} | ({"message_id": "50"} if seen_by == "message" else {})
    with contextlib.suppress(ToolError):
        await rig.manager.handle("attachments", args)
    # The answer to the job's own question still says that everything is fine.
    source.release.set()
    view = await rig.settled(job)
    expected = "media_changed" if how == "replaced" else "not_available"
    assert (view["state"], view["error"]) == ("failed", expected) and rig.names() == []


def _lose_message(rig: Rig, how: str) -> None:
    match how:
        case "deleted":
            rig.world.delete(KEY, 50)
        case "protected":
            rig.world.edit(KEY, 50, noforwards=True)
        case "replaced":
            rig.document(50, 2 * BLOCK, version=2)


@pytest.mark.parametrize("how", ["deleted", "protected", "replaced"])
async def test_lost_message_beats_requests_in_flight(rig: Rig, how: str) -> None:
    rig.document(50, 2 * BLOCK)
    source = rig.source = Late(rig.world)
    source.hold = lambda: True
    request = asyncio.create_task(rig.download(50))
    await source.held.wait()
    _lose_message(rig, how)
    with contextlib.suppress(ToolError):
        await rig.manager.handle("attachments", {"chat": KEY, "message_id": "50"})
    source.release.set()
    if how != "replaced":
        with refused("not_available"):
            await request
        assert rig.world.count("file") == 0
        return
    done = await rig.settled(await request)
    assert rig.data(done) == content("doc50:2", 2 * BLOCK)


async def test_lost_message_removes_paused_data_of_this_message_only(rig: Rig) -> None:
    rig.world.drop_after = 0
    jobs = {}
    for number in (50, 51):
        rig.document(number, 2 * BLOCK)
        jobs[number] = await rig.fetch(number)
    rig.world.delete(KEY, 50)
    with refused("not_available"):
        await rig.manager.handle("attachments", {"chat": KEY, "message_id": "50"})
    assert (await rig.status(jobs[50]))["state"] == "failed"
    assert (await rig.status(jobs[51]))["state"] == "paused"
    assert rig.names() == [f".{jobs[51]['job_id']}.{kind}" for kind in ("json", "part")]


@pytest.mark.parametrize("how", ["moved", "replaced"])
async def test_file_changed_during_the_status_check(rig: Rig, how: str) -> None:
    done = await rig.fetch(22)
    path = rig.downloads / done["path"]

    def change(name: str) -> None:
        if name == "get" and path.exists():
            path.unlink()
            if how == "replaced":
                path.write_bytes(bytes(12345))

    rig.world.hook = change
    with refused("not_available"):
        await rig.status(done)


async def test_loss_of_another_chat_does_not_disturb_a_job(rig: Rig) -> None:
    data = rig.document(50, 2 * BLOCK)
    source = rig.source = Late(rig.world)
    job = await rig.download(50)
    source.hold = lambda: rig.world.count("file") == 2
    await source.held.wait()
    rig.world.gone.add(OTHER)
    with refused("not_available"):
        await rig.manager.handle("attachments", {"chat": str(OTHER)})
    source.release.set()
    assert rig.data(await rig.settled(job)) == data


async def test_loss_removes_paused_data(rig: Rig) -> None:
    rig.document(50, 3 * BLOCK)
    rig.world.drop_after = 0
    job = await rig.fetch(50)
    rig.world.exclude(KEY)
    await rig.manager.handle("attachments", {"chat": str(OTHER)})
    assert rig.names() == [] and (await rig.status(job))["error"] == "not_available"


async def test_retention_window(rig: Rig) -> None:
    rig.options["retention_days"] = 1
    await rig.fetch(22)
    # The index keeps a message through the whole second in which it reaches the edge.
    sent = rig.world.messages[CHAT][22].date
    rig.world.now = sent + 86400 + 0.9
    await rig.download(22)
    rig.world.now = sent + 86401
    with refused("not_available"):
        await rig.download(22)
    listed = await rig.manager.handle("attachments", {"chat": KEY})
    assert listed["items"] == [] and listed["partial"] is False


async def test_path_of_a_finished_job_needs_current_access(rig: Rig) -> None:
    job = await rig.fetch(22)
    rig.world.offline = True
    with refused("network"):
        await rig.status(job)
    rig.world.offline = False
    rig.world.exclude(KEY)
    with refused("not_available"):
        await rig.status(job)
    assert CHAT not in rig.index.scopes[-1]
    assert rig.finals() == [job["path"]]  # the local copy belongs to the operator


@pytest.mark.parametrize("how", ["excluded", "gone", "protected", "deleted"])
async def test_revocation_during_transfer(rig: Rig, how: str) -> None:
    rig.document(50, 5 * BLOCK)

    def revoke(name: str) -> None:
        if name != "file" or rig.world.count("file") != 2:
            return
        rig.ticks += 61
        match how:
            case "excluded":
                rig.world.exclude(KEY)
            case "gone":
                rig.world.gone.add(CHAT)
            case "protected":
                rig.world.edit(KEY, 50, noforwards=True)
            case "deleted":
                rig.world.messages[CHAT][50] = None  # type: ignore[assignment]

    rig.world.hook = revoke
    view = await rig.fetch(50)
    assert (view["state"], view["error"]) == ("failed", "not_available")
    assert "path" not in view and rig.names() == []
    assert rig.world.count("file") == 2
    assert rig.index.revoked == ([CHAT] if how == "gone" else [])


async def test_revocation_right_before_publication(rig: Rig) -> None:
    rig.document(50, 2 * BLOCK)

    def revoke(name: str) -> None:
        if name == "account_id" and rig.world.count("file") == 2:
            rig.world.exclude(KEY)

    rig.world.hook = revoke
    view = await rig.fetch(50)
    assert (view["state"], view["error"]) == ("failed", "not_available")
    assert rig.names() == [] and CHAT not in rig.index.scopes[-1]


async def test_unverified_access_before_publication_pauses(rig: Rig) -> None:
    data = rig.document(50, 2 * BLOCK + 5)

    def fail(name: str) -> None:
        if name == "folder" and rig.world.count("file") == 3:
            raise NetworkError

    rig.world.hook = fail
    view = await rig.fetch(50)
    assert (view["state"], view["error"]) == ("paused", "network")
    assert rig.finals() == []
    rig.world.hook = None
    done = await rig.fetch(50)
    assert rig.data(done) == data and rig.world.count("file") == 3


async def test_denied_resume_removes_the_part(rig: Rig) -> None:
    rig.document(50, 3 * BLOCK)
    rig.world.drop_after = 0
    job = await rig.fetch(50)
    assert job["state"] == "paused" and rig.names()
    rig.world.exclude(KEY)
    with refused("not_available"):
        await rig.download(50)
    assert rig.names() == []
    assert (await rig.status(job))["state"] == "failed"


# Interruptions


async def test_connection_drops_continue_from_the_offset(rig: Rig) -> None:
    data = rig.document(50, 5 * BLOCK + 7)
    rig.world.drop_after = 2
    done = await rig.fetch(50)
    assert rig.data(done) == data
    assert rig.world.count("file") == 6  # no block was requested twice
    assert rig.sleeps == [1.0, 2.0]


async def test_reconnects_are_bounded_then_an_explicit_request_continues(rig: Rig) -> None:
    data = rig.document(50, 6 * BLOCK)
    rig.world.drop_after = 1
    paused = await rig.fetch(50)
    assert (paused["state"], paused["error"]) == ("paused", "network")
    assert paused["bytes_done"] == 4 * BLOCK and rig.sleeps == [1.0, 2.0, 4.0]
    before = rig.world.count("file")
    await rig.status(paused)
    assert rig.world.count("file") == before
    rig.world.drop_after = None
    done = await rig.fetch(50)
    assert done["job_id"] == paused["job_id"]
    assert rig.data(done) == data and rig.world.count("file") == 6


async def test_stall_without_progress_pauses(rig: Rig) -> None:
    rig.options["stall_s"] = 0.01
    rig.document(50, 2 * BLOCK)
    rig.world.download_delay = 5
    view = await rig.fetch(50)
    assert (view["state"], view["error"]) == ("paused", "network") and len(rig.sleeps) == 3


async def test_flood_wait_pauses_with_the_remaining_time(rig: Rig) -> None:
    rig.document(50, 3 * BLOCK)

    def flood(name: str) -> None:
        if name == "file" and rig.world.count("file") == 2:
            raise FloodWait(90)

    rig.world.hook = flood
    view = await rig.fetch(50)
    assert (view["state"], view["error"], view["retry_after_s"]) == ("paused", "rate_limited", 90)
    rig.ticks += 30
    assert (await rig.status(view))["retry_after_s"] == 60


async def test_restart_resumes_only_on_request(rig: Rig) -> None:
    data = rig.document(50, 4 * BLOCK + 9, name="SECRET_NAME.txt")
    rig.world.download_delay = 0.01
    job = await rig.download(50)
    await rig.until(lambda: rig.world.count("file") >= 3)
    await rig.close()
    assert rig.names() == [f".{job['job_id']}.json", f".{job['job_id']}.part"]
    saved = (rig.downloads / rig.names()[0]).read_text()
    assert set(json.loads(saved)) == {"v", "job", "key", "size", "offset", "sha256", "updated"}
    assert not any(secret in saved for secret in ("SECRET", KEY, "doc50", "txt"))

    fetched = rig.world.count("file")
    view = await rig.status(job)
    assert view["state"] == "paused" and view["bytes_done"] >= 2 * BLOCK
    assert view["bytes_done"] % BLOCK == 0 and rig.world.count("file") == fetched
    done = await rig.fetch(50)
    assert done["job_id"] == job["job_id"] and rig.data(done) == data
    assert rig.world.count("file") == fetched + 5 - view["bytes_done"] // BLOCK


async def _interrupted(rig: Rig, blocks: int = 3) -> tuple[bytes, Path]:
    """A paused job of a previous process with at least one verified block."""
    data = rig.document(50, blocks * BLOCK)
    rig.world.drop_after = 1
    rig.on_sleep = lambda: setattr(rig.world, "offline", True)
    paused = await rig.fetch(50)
    assert paused["state"] == "paused" and paused["bytes_done"] == BLOCK
    await rig.close()
    rig.world.offline, rig.world.drop_after = False, None
    return data, rig.downloads / f".{paused['job_id']}.part"


async def test_unverified_tail_is_cut(rig: Rig) -> None:
    data, part = await _interrupted(rig)
    with part.open("ab") as file:
        file.write(b"garbage")
    before = rig.world.count("file")
    assert rig.data(await rig.fetch(50)) == data
    assert rig.world.count("file") == before + 2


@pytest.mark.parametrize("damage", ["byte", "short", "symlink", "hardlink", "missing", "fifo"])
async def test_damaged_prefix_starts_over(rig: Rig, tmp_path: Path, damage: str) -> None:
    data, part = await _interrupted(rig)
    outside = tmp_path / "outside"
    outside.write_bytes(part.read_bytes())
    match damage:
        case "byte":
            with part.open("r+b") as file:
                file.write(b"\xff\xff\xff")
        case "short":
            os.truncate(part, 100)
        case "symlink":
            part.unlink()
            part.symlink_to(outside)
        case "hardlink":
            part.unlink()
            os.link(outside, part)
        case "missing":
            part.unlink()
        case "fifo":
            part.unlink()
            os.mkfifo(part, 0o600)
    original = outside.read_bytes()
    before = rig.world.count("file")
    done = await rig.fetch(50)
    assert rig.data(done) == data and rig.world.count("file") == before + 3
    assert outside.read_bytes() == original
    assert not (rig.downloads / done["path"]).is_symlink()


async def test_damaged_checkpoint_is_discarded(rig: Rig) -> None:
    data, part = await _interrupted(rig)
    part.with_suffix(".json").write_text('{"v":1,"offset":1e999}')
    assert rig.manager and rig.names() == []
    assert rig.data(await rig.fetch(50)) == data


async def test_start_removes_only_own_old_leftovers(rig: Rig) -> None:
    kept = await rig.fetch(22)
    _, part = await _interrupted(rig)
    mine = rig.downloads / ".notes"
    mine.write_text("operator")
    rig.world.now += 23 * 3600
    assert rig.manager and part.exists()
    await rig.close()
    rig.world.now += 2 * 3600
    assert rig.manager and rig.names() == [".notes", kept["path"]]


async def test_expired_reference_is_refreshed(rig: Rig) -> None:
    data = rig.document(50, 4 * BLOCK)

    def expire(name: str) -> None:
        if name == "file" and rig.world.count("file") == 3:
            rig.world.valid_ref = 2
            rig.document(50, 4 * BLOCK, ref=2)

    rig.world.hook = expire
    assert rig.data(await rig.fetch(50)) == data
    assert rig.sleeps == []


async def test_reference_refreshes_are_bounded(rig: Rig) -> None:
    rig.document(50, BLOCK)
    rig.world.valid_ref = 2
    view = await rig.fetch(50)
    assert view["state"] == "paused"
    assert rig.world.count("file") == transfer.MAX_REFRESHES + 1


async def test_media_replaced_during_transfer(rig: Rig) -> None:
    rig.document(50, 4 * BLOCK)

    def replace(name: str) -> None:
        if name == "file" and rig.world.count("file") == 2:
            rig.document(50, 4 * BLOCK, version=2, ref=2)
            rig.world.valid_ref = 2

    rig.world.hook = replace
    view = await rig.fetch(50)
    assert (view["state"], view["error"]) == ("failed", "media_changed")
    assert rig.names() == []


@pytest.mark.parametrize("restart", [False, True])
async def test_media_replaced_while_paused(rig: Rig, restart: bool) -> None:
    rig.document(50, 3 * BLOCK)
    rig.world.drop_after = 0
    old = await rig.fetch(50)
    if restart:
        await rig.close()
    data = rig.document(50, 3 * BLOCK, version=2)
    rig.world.drop_after = None
    done = await rig.fetch(50)
    assert done["job_id"] != old["job_id"] and rig.data(done) == data
    assert (await rig.status(old))["error"] == "media_changed"
    assert rig.names() == [done["path"]]


async def test_media_replaced_after_completion(rig: Rig) -> None:
    old = await rig.fetch(22)
    rig.document(22, 12345, version=2)
    with refused("media_changed"):
        await rig.status(old)


# One job at a time


async def test_duplicate_busy_and_cancel(rig: Rig) -> None:
    rig.document(50, 50 * BLOCK)
    rig.world.download_delay = 0.005
    first, second = await asyncio.gather(rig.download(50), rig.download(50))
    assert first["job_id"] == second["job_id"]
    with refused("transfer_busy"):
        await rig.download(22)
    await rig.until(lambda: rig.world.count("file") >= 3)
    # Reads through the same source and status requests keep working meanwhile.
    assert (await rig.manager.handle("attachments", {"chat": KEY, "message_id": "20"}))["items"]
    running = await rig.status(first)
    assert running["state"] == "running" and 0 < running["bytes_done"] < running["size"]
    assert running["poll_after_s"] >= 1

    rig.world.offline = True  # cancelling needs no authorization
    cancelled = await rig.status(first, "cancel")
    assert cancelled["state"] == "cancelled" and rig.names() == []
    rig.world.offline = False
    fetched = rig.world.count("file")
    await asyncio.sleep(0.02)
    assert rig.world.count("file") == fetched
    assert (await rig.fetch(22))["state"] == "complete"


async def test_cancel_immediately_after_start(rig: Rig) -> None:
    job = await rig.download(22)
    assert (await rig.status(job, "cancel"))["state"] == "cancelled"
    assert rig.names() == []


async def test_cancel_during_publication_keeps_a_consistent_result(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    linked = asyncio.Event()
    loop = asyncio.get_running_loop()

    def slow(_: Downloads) -> None:
        loop.call_soon_threadsafe(linked.set)
        time.sleep(0.05)

    monkeypatch.setattr(Downloads, "sync_names", slow)
    job = await rig.download(22)
    await linked.wait()
    view = await rig.status(job, "cancel")
    assert view["state"] == "complete" and "path" not in view
    assert len(rig.finals()) == 1


async def test_unsynced_publication_is_taken_back(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(_: Downloads) -> None:
        raise OSError(errno.EIO, "x")

    monkeypatch.setattr(Downloads, "sync_names", broken)
    view = await rig.fetch(22)
    assert (view["state"], view["error"]) == ("failed", "io_error") and rig.names() == []


async def test_cancel_after_restart_and_after_completion(rig: Rig) -> None:
    _, part = await _interrupted(rig)
    job = {"job_id": part.name[1:17]}
    assert (await rig.status(job, "cancel"))["state"] == "cancelled"
    assert rig.names() == []
    done = await rig.fetch(22)
    assert (await rig.status(done, "cancel"))["state"] == "complete"
    assert rig.finals() == [done["path"]]


async def test_finished_file_is_reused(rig: Rig) -> None:
    done = await rig.fetch(22)
    fetched = rig.world.count("file")
    assert await rig.download(22) == done
    await rig.close()
    with refused("not_available"):  # the message behind an old job ID is not remembered
        await rig.status(done)
    assert await rig.fetch(22) == done
    assert rig.world.count("file") == fetched

    (rig.downloads / done["path"]).unlink()
    with refused("not_available"):
        await rig.status(done)
    assert (await rig.fetch(22))["path"] == done["path"]
    assert rig.world.count("file") == fetched + 1


@pytest.mark.parametrize("restart", [False, True])
@pytest.mark.parametrize("same_size", [False, True])
async def test_changed_finished_file_is_not_reused(
    rig: Rig, restart: bool, same_size: bool
) -> None:
    done = await rig.fetch(22)
    path = rig.downloads / done["path"]
    foreign = bytes(12345 if same_size else 5)
    path.write_bytes(foreign)
    if restart:
        await rig.close()
    fetched = rig.world.count("file")
    again = await rig.fetch(22)
    assert again["path"] != done["path"] and again["sha256"] == done["sha256"]
    assert hashlib.sha256(rig.data(again)).hexdigest() == again["sha256"]
    assert path.read_bytes() == foreign and rig.world.count("file") == fetched + 1
    await rig.close()
    assert await rig.fetch(22) == again  # the record names the new file now


async def test_touched_finished_file_is_verified_locally(rig: Rig) -> None:
    done = await rig.fetch(22)
    (rig.downloads / done["path"]).touch()
    fetched = rig.world.count("file")
    assert await rig.fetch(22) == done and rig.world.count("file") == fetched


async def test_cancelled_verification_keeps_the_finished_file(rig: Rig) -> None:
    done = await rig.fetch(22)
    await rig.close()
    job = await rig.download(22)
    assert (await rig.status(job, "cancel"))["state"] == "cancelled"
    fetched = rig.world.count("file")
    assert await rig.fetch(22) == done and rig.world.count("file") == fetched


async def test_file_without_a_record_is_not_trusted(rig: Rig) -> None:
    done = await rig.fetch(22)
    await rig.close()
    (rig.downloads / f".{done['job_id']}.json").unlink()
    again = await rig.fetch(22)
    assert again["path"] != done["path"] and len(rig.finals()) == 2


@pytest.mark.parametrize("name", ["../outside", ".lock", "20260115-0000000000000000.png", 5])
async def test_forged_record_is_discarded(rig: Rig, name: Any) -> None:
    done = await rig.fetch(22)
    await rig.close()
    record = rig.downloads / f".{done['job_id']}.json"
    record.write_text(json.dumps(json.loads(record.read_text()) | {"name": name}))
    assert rig.manager and not record.exists()


@pytest.mark.parametrize("when", ["reconnect", "streaming", "last check"])
async def test_published_digest_is_of_the_real_bytes(rig: Rig, when: str) -> None:
    rig.document(50, 3 * BLOCK)
    job: dict[str, Any] = {}

    def damage() -> None:
        with (rig.downloads / f".{job['job_id']}.part").open("r+b") as file:
            file.write(b"\xff\xff\xff\xff\xff")

    def hook(name: str) -> None:
        files = rig.world.count("file")
        if (when == "streaming" and name == "file" and files == 2) or (
            when == "last check" and name == "get" and files == 3
        ):
            damage()

    if when == "reconnect":
        rig.world.drop_after = 2
        rig.on_sleep = damage
    rig.world.hook = hook
    job |= await rig.download(50)
    view = await rig.settled(job)
    assert (view["state"], view["error"]) == ("failed", "integrity_failed")
    assert rig.names() == []


async def test_transfer_does_not_spend_the_tool_budget(rig: Rig) -> None:
    rig.document(50, 20 * BLOCK)
    token = current_budget.set(Budget(requests=6))
    try:
        job = await rig.download(50)
    finally:
        current_budget.reset(token)
    assert (await rig.settled(job))["state"] == "complete"


async def test_unknown_job_and_bad_arguments(rig: Rig) -> None:
    with refused("not_available"):
        await rig.status({"job_id": "0" * 16})
    for op, args in [
        ("download", {"chat": KEY, "message_id": "20", "path": "/tmp/x"}),
        ("transfer", {"job_id": "../../etc/passwd"}),
        ("delete", {}),
    ]:
        with refused("invalid_argument"):
            await rig.manager.handle(op, args)


async def test_closed_manager_refuses(rig: Rig) -> None:
    manager = rig.manager
    await rig.close()
    with refused("transfer_unavailable"):
        await manager.handle("download", {"chat": KEY, "message_id": "22"})


async def test_requests_to_telegram_are_throttled(rig: Rig) -> None:
    """The same in both modes; only stopping and watching an unfinished job is free."""
    done = await rig.fetch(22)
    rig.document(50, 3 * BLOCK)
    rig.world.drop_after = 0
    paused = await rig.fetch(50)
    with refused("rate_limited") as caught:
        for _ in range(transfer.RATE_LIMIT):
            await rig.status(done)
    assert caught.value.retry_after_s == transfer.RATE_WINDOW_S
    calls = len(rig.world.calls)
    for request in (rig.status(done), rig.download(22)):
        with refused("rate_limited"):
            await request
    with refused("rate_limited"):
        await rig.manager.handle("attachments", {"chat": KEY})
    assert (await rig.status(paused))["state"] == "paused"
    assert (await rig.status(paused, "cancel"))["state"] == "cancelled"
    assert len(rig.world.calls) == calls
    rig.ticks += transfer.RATE_WINDOW_S
    assert (await rig.status(done))["path"] == done["path"]


# Disk


def test_default_limits() -> None:
    assert Limits() == Limits(max_file=4 * 2**30, quota=8 * 2**30, reserve=512 * 2**20)


@pytest.mark.parametrize(
    ("size", "files", "code"),
    [(4 * 2**30 + 1, 0, "file_too_large"), (4 * 2**30, 2, "quota_exceeded")],
)
async def test_defaults_are_applied(rig: Rig, size: int, files: int, code: str) -> None:
    rig.options = {}
    assert rig.manager
    for number in range(files):  # sparse
        path = rig.downloads / f"{number}.bin"
        path.touch()
        os.truncate(path, 2**31 + 1)
    rig.document(50, size)
    with refused(code):
        await rig.download(50)


async def test_limits_before_start(rig: Rig) -> None:
    rig.options["limits"] = Limits(max_file=12344, reserve=0)
    with refused("file_too_large"):
        await rig.download(22)
    await rig.close()
    rig.options["limits"] = Limits(quota=300_000 + 12344, reserve=0)
    photo = await rig.fetch(20)
    with refused("quota_exceeded"):
        await rig.download(22)
    await rig.close()
    rig.options["limits"] = Limits(reserve=2**62)
    with refused("quota_exceeded"):
        await rig.download(22)
    assert rig.names() == [photo["path"]]


async def test_quota_counts_paused_data_once(rig: Rig) -> None:
    data, _ = await _interrupted(rig)
    rig.options["limits"] = Limits(quota=len(data) + 1000, reserve=0)
    rig.document(51, 2 * BLOCK + 2000)
    with refused("quota_exceeded"):
        await rig.download(51)
    assert rig.data(await rig.fetch(50)) == data


async def test_quota_is_checked_while_writing(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(transfer, "CHECKPOINT", BLOCK)
    rig.options["limits"] = Limits(quota=5 * BLOCK, reserve=0)
    rig.document(50, 4 * BLOCK)

    def fill(name: str) -> None:
        if name == "file" and rig.world.count("file") == 2:
            (rig.downloads / "operator.bin").write_bytes(bytes(4 * BLOCK))

    rig.world.hook = fill
    view = await rig.fetch(50)
    assert (view["state"], view["error"]) == ("failed", "quota_exceeded")
    assert rig.names() == ["operator.bin"]


@pytest.mark.parametrize(
    ("number", "code"), [(errno.ENOSPC, "quota_exceeded"), (errno.EIO, "io_error")]
)
async def test_write_errors(
    rig: Rig, monkeypatch: pytest.MonkeyPatch, number: int, code: str
) -> None:
    rig.document(50, 3 * BLOCK)
    pwrite = os.pwrite

    def failing(fd: int, data: bytes, offset: int) -> int:
        if offset >= BLOCK:
            raise OSError(number, "/private/name")
        return pwrite(fd, data, offset)

    monkeypatch.setattr(os, "pwrite", failing)
    view = await rig.fetch(50)
    assert (view["state"], view["error"]) == ("failed", code)
    assert "/private/name" not in str(view) and rig.names() == []


async def test_short_writes_are_completed(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    data = rig.document(50, BLOCK + 10)
    pwrite = os.pwrite
    monkeypatch.setattr(os, "pwrite", lambda fd, part, at: pwrite(fd, part[:100_000], at))
    assert rig.data(await rig.fetch(50)) == data


@pytest.mark.parametrize("target", ["file", "symlink"])
async def test_part_swapped_before_publication(rig: Rig, tmp_path: Path, target: str) -> None:
    rig.document(50, 2 * BLOCK)
    outside = tmp_path / "outside"
    outside.write_bytes(bytes(2 * BLOCK))
    job: dict[str, Any] = {}

    def swap(name: str) -> None:
        if name == "get" and rig.world.count("file") == 2:
            part = rig.downloads / f".{job['job_id']}.part"
            part.unlink()
            if target == "file":
                part.write_bytes(bytes(2 * BLOCK))
            else:
                part.symlink_to(outside)

    rig.world.hook = swap
    job |= await rig.download(50)
    view = await rig.settled(job)
    assert (view["state"], view["error"]) == ("failed", "integrity_failed")
    assert rig.names() == [] and outside.read_bytes() == bytes(2 * BLOCK)


@pytest.mark.parametrize("kind", ["file", "symlink"])
async def test_existing_destination_is_never_replaced(rig: Rig, tmp_path: Path, kind: str) -> None:
    rig.world.download_delay = 0.01
    job = await rig.download(22)
    taken = rig.downloads / f"20260115-{job['job_id']}.png"
    outside = tmp_path / "outside"
    outside.write_text("operator")
    if kind == "file":
        taken.write_text("operator")
    else:
        taken.symlink_to(outside)
    done = await rig.settled(job)
    assert done["path"] == f"20260115-{job['job_id']}-1.png"
    assert taken.read_text() == outside.read_text() == "operator"
    assert rig.data(done) == content(f"{KEY}/22:1:best", 12345)


@pytest.mark.parametrize(
    ("name", "extension"),
    [
        ("../../../etc/passwd", ".bin"),
        ("/tmp/evil.sh", ".bin"),
        ("report.pdf\x00.exe", ".bin"),
        ("..", ".bin"),
        ("page.html", ".bin"),
        ("x.PDF", ".pdf"),
        ("../up/notes.txt", ".txt"),
        (None, ".bin"),
    ],
)
async def test_server_names_never_reach_the_path(
    rig: Rig, name: str | None, extension: str
) -> None:
    data = rig.document(50, 100, name=name)
    done = await rig.fetch(50)
    assert done["path"] == f"20260115-{done['job_id']}{extension}"
    assert rig.finals() == [done["path"]] and rig.data(done) == data


async def test_second_owner_is_refused(rig: Rig) -> None:
    assert rig.manager
    with refused("session_busy"):
        Downloads(rig.downloads, SMALL)


class Late(FakeSource):
    """Answers `get` at once but delivers one answer only after `release`."""

    def __init__(self, world: World) -> None:
        super().__init__(world)
        self.hold: Callable[[], bool] = lambda: False
        self.held, self.release = asyncio.Event(), asyncio.Event()

    async def get(self, peer: Peer, ids: Sequence[int]) -> dict[int, RawMessage | None]:
        answer = await super().get(peer, ids)
        if self.hold() and not self.held.is_set():
            self.held.set()
            await self.release.wait()
        return answer


class Feed(FakeSource):
    """Serves arbitrary blocks and remembers the requested offsets."""

    def __init__(self, world: World, blocks: Callable[[int], bytes]) -> None:
        super().__init__(world)
        self.blocks = blocks
        self.offsets: list[int] = []

    async def download(self, media: RawMedia, variant: str, offset: int) -> AsyncGenerator[bytes]:
        self.offsets.append(offset)
        while block := self.blocks(offset):
            yield block
            offset += len(block)


@pytest.mark.parametrize(
    "sizes", [[BLOCK, 5], [BLOCK, BLOCK, 11], [100, BLOCK], [BLOCK + 1], [BLOCK]]
)
async def test_wrong_amount_of_data_is_never_published(rig: Rig, sizes: list[int]) -> None:
    rig.document(50, 2 * BLOCK + 10)
    left = list(sizes)
    rig.source = Feed(rig.world, lambda _offset: bytes(left.pop(0)) if left else b"")
    view = await rig.fetch(50)
    assert (view["state"], view["error"]) == ("failed", "integrity_failed")
    assert rig.names() == []


async def test_offsets_beyond_2_gib(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    """Message 21 is 2 GiB + 1 byte. The sink stays sparse."""
    size, block, dropped = 2**31 + 1, bytes(BLOCK), []

    def feed(offset: int) -> bytes:
        if offset == 2**31 and not dropped:
            dropped.append(offset)
            raise NetworkError
        return block[: size - offset]

    def sparse(part: Part, data: bytes) -> None:
        part.done += len(data)
        os.truncate(part.fd, part.done)

    def unread(part: Part, end: int) -> bool:
        part.done = end
        return True

    source = rig.source = Feed(rig.world, feed)
    monkeypatch.setattr(Part, "append", sparse)
    monkeypatch.setattr(Part, "read_on", unread)
    view = await rig.fetch(21)
    assert view["state"] == "complete" and view["bytes_done"] == view["size"] == size
    assert source.offsets == [0, 2**31]
    assert (rig.downloads / view["path"]).stat().st_size == size


@pytest.mark.large
async def test_2_gib_for_real(rig: Rig, request: pytest.FixtureRequest) -> None:
    if "large" not in request.config.getoption("-m"):
        pytest.skip("writes 2 GiB; run with -m large")
    await rig.fetch(20)
    process = psutil.Process()
    base = peak = process.memory_info().rss
    started = time.perf_counter()
    job = await rig.download(21)
    async with asyncio.timeout(600):
        while (view := await rig.status(job))["state"] == "running":
            peak = max(peak, process.memory_info().rss)
            await asyncio.sleep(0.02)
    elapsed = time.perf_counter() - started
    assert view["state"] == "complete" and view["size"] == view["bytes_done"] == 2**31 + 1

    seed, digest = f"{KEY}/21:1:best", hashlib.sha256()
    for offset in range(0, 2**31 + 1, BLOCK):
        digest.update(content(seed, 2**31 + 1, offset, BLOCK))
    path = rig.downloads / view["path"]
    with path.open("rb") as file:
        assert hashlib.file_digest(file, "sha256").hexdigest() == digest.hexdigest()
    path.unlink()
    assert view["sha256"] == digest.hexdigest()
    print(f"\n2 GiB + 1: {elapsed:.1f} s, added RSS {(peak - base) / 2**20:.1f} MiB")
    assert peak - base < 32 * 2**20
