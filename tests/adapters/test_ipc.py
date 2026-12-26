import asyncio
import contextlib
import gc
import json
import os
import shutil
import socket
import tempfile
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest

from tests.support.world import FakeSource, World, content, load_world
from tg_folder.adapters import ipc
from tg_folder.adapters.storage.downloads import Downloads
from tg_folder.adapters.storage.private_files import UnsafePath
from tg_folder.domains.entities.download import Limits
from tg_folder.domains.entities.errors import ToolError
from tg_folder.domains.entities.profile import Profile
from tg_folder.domains.use_cases import transfer_files as transfer
from tg_folder.domains.use_cases.transfer_files import TransferManager
from tg_folder.presentors.ipc import serve_transfers

KEY = "channel:102"


class Collector:
    def __init__(self, base: Path) -> None:
        self.world: World = load_world()
        self.socket = base / "files.sock"
        self.downloads = base / "downloads"
        self.ticks = 0.0
        self.manager = TransferManager(
            FakeSource(self.world),
            Profile(base, "own-profile", self.world.account, 7),
            Downloads(self.downloads, Limits(reserve=0)),
            limits=Limits(reserve=0),
            clock=self.world.clock,
            monotonic=lambda: self.ticks,
        )

    async def ask(self, op: str, *, profile: str | None = "own-profile", **args: Any) -> Any:
        return await ipc.request(self.socket, op, args, profile=profile)


@pytest.fixture
async def collector() -> AsyncIterator[Collector]:
    # pytest's own directories are too deep for a socket path on macOS.
    base = Path(tempfile.mkdtemp(prefix="tgf-", dir="/tmp")).resolve()
    collector = Collector(base)
    server = await serve_transfers(collector.manager, collector.socket)
    yield collector
    await server.close()
    await collector.manager.close()
    shutil.rmtree(base)


async def test_file_arrives_through_the_socket(collector: Collector) -> None:
    listed = await collector.ask("attachments", chat=KEY)
    assert [item["message_id"] for item in listed["items"]] == ["22", "21", "20"]
    # Every request uses its own connection: a closed reader does not stop the collector.
    job = await collector.ask("download", chat=KEY, message_id="22")
    async with asyncio.timeout(5):
        while (view := await collector.ask("transfer", job_id=job["job_id"]))["state"] == "running":
            await asyncio.sleep(0.001)
    assert view["state"] == "complete"
    expected = content(f"{KEY}/22:1:best", 12345)
    assert (collector.downloads / view["path"]).read_bytes() == expected
    assert not Path(view["path"]).is_absolute()
    assert collector.socket.stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize("profile", ["other-profile", "", None])
async def test_foreign_profile(collector: Collector, profile: str | None) -> None:
    with pytest.raises(ToolError) as caught:
        await collector.ask("download", profile=profile, chat=KEY, message_id="22")
    assert caught.value.code == "transfer_unavailable"
    assert collector.world.calls == []


async def test_process_of_another_user(
    collector: Collector, monkeypatch: pytest.MonkeyPatch
) -> None:
    line = json.dumps(
        {"v": 1, "op": "attachments", "args": {"chat": KEY}, "profile": "own-profile"}
    )

    async def send() -> bytes:
        reader, writer = await asyncio.open_unix_connection(collector.socket)
        try:
            writer.write(line.encode() + b"\n")
            return await reader.read()
        except ConnectionError:
            return b""
        finally:
            writer.close()
            with contextlib.suppress(ConnectionError):
                await writer.wait_closed()

    assert json.loads(await send())["ok"] is True  # the kernel reports this user
    collector.world.calls.clear()
    monkeypatch.setattr(ipc, "_peer_uid", lambda _: os.geteuid() + 1)
    assert await send() == b""
    assert collector.world.calls == []


async def test_only_three_operations(collector: Collector) -> None:
    for op, args in [("get", {}), ("download", {"chat": KEY, "message_id": "22", "name": "x"})]:
        with pytest.raises(ToolError) as caught:
            await collector.ask(op, **args)
        assert caught.value.code == "invalid_argument"


async def test_requests_are_rate_limited_but_status_is_not(collector: Collector) -> None:
    for _ in range(transfer.RATE_LIMIT):
        await collector.ask("attachments", chat=KEY, message_id="20")
    collector.ticks = 20
    with pytest.raises(ToolError) as caught:
        await collector.ask("download", chat=KEY, message_id="20")
    assert (caught.value.code, caught.value.retry_after_s) == ("rate_limited", 40)
    with pytest.raises(ToolError) as caught:
        await collector.ask("transfer", job_id="0" * 16)
    assert caught.value.code == "not_available"
    collector.ticks = 60
    assert (await collector.ask("attachments", chat=KEY, message_id="20"))["items"]


async def test_largest_answer_fits_one_message(collector: Collector) -> None:
    from tg_folder.domains.entities.telegram import Peer, RawMedia, RawMessage, Variant

    for number in range(100, 110):
        media = RawMedia("document", "f", {"best": Variant(2**40, "a/" + "b" * 80, {})}, "😀" * 999)
        message = RawMessage(Peer.parse(KEY), number, int(collector.world.now), media=media)
        collector.world.put(message)
    result = await collector.ask("attachments", chat=KEY, limit=10)
    assert len(result["items"]) == 10
    assert len(json.dumps(result, ensure_ascii=False).encode()) < ipc.MAX_LINE


# CPython 3.14 prints a harmless traceback when a connection outlives its closed server.
@pytest.mark.filterwarnings("ignore::pytest.PytestUnraisableExceptionWarning")
async def test_overflow_is_answered_and_late_connections_are_refused(
    collector: Collector, monkeypatch: pytest.MonkeyPatch
) -> None:
    release = asyncio.Event()
    handled = 0

    async def handler(_op: str, _args: dict[str, Any], _profile: str | None) -> dict[str, Any]:
        nonlocal handled
        handled += 1
        await release.wait()
        return {}

    async def ask() -> str:
        try:
            await ipc.request(path, "hold", {}, profile=None, interrupted="delivery_unknown")
        except ToolError as exc:
            return exc.code
        return "ok"

    monkeypatch.setattr(ipc, "MAX_CONNECTIONS", 4)
    path = collector.socket.with_name("hold.sock")
    server = ipc.Server(path, handler, frozenset({"hold"}))
    await server.start()
    held = [asyncio.create_task(ask()) for _ in range(4)]
    while handled < 4:
        await asyncio.sleep(0.01)
    assert set(await asyncio.gather(*(ask() for _ in range(40)))) == {"rate_limited"}
    release.set()
    assert await asyncio.gather(*held) == ["ok"] * 4

    await server.close()

    # Close at every step between the kernel accepting a connection and its handler starting.
    for steps in range(8):
        server = ipc.Server(path, handler, frozenset({"hold"}))
        await server.start()
        with socket.socket(socket.AF_UNIX) as client:
            client.connect(os.fspath(path))
            client.sendall(b'{"v":1,"op":"hold","args":{},"profile":null}\n')
            for _ in range(steps):
                await asyncio.sleep(0)
            await server.close()
            handled = 0
            await asyncio.sleep(0.02)
            assert handled == 0, steps
    gc.collect()  # the traceback belongs to this test


async def test_stopped_collector(tmp_path: Path) -> None:
    tmp_path.chmod(0o700)
    with pytest.raises(ToolError) as caught:
        await ipc.request(tmp_path / "s", "download", {}, profile="own-profile")
    assert caught.value.code == "transfer_unavailable"
    assert os.listdir(tmp_path) == []


async def test_socket_path_too_long(collector: Collector) -> None:
    long = collector.socket.with_name("x" * 120)
    with pytest.raises(UnsafePath):
        await serve_transfers(collector.manager, long)
    assert not long.exists()
