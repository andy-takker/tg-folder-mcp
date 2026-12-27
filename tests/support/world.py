"""Synthetic Telegram. Loads the fixture format and serves it through the ISource protocol."""

import asyncio
import json
import random
import time
from collections.abc import AsyncGenerator, Callable, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from tg_folder.adapters.telegram.rpc_gate import RpcGate
from tg_folder.domains.entities.errors import (
    AuthLost,
    FileReferenceExpired,
    FloodWait,
    NetworkError,
    PeerGone,
)
from tg_folder.domains.entities.telegram import (
    ChatInfo,
    ChatStatus,
    Folder,
    Peer,
    RawMedia,
    RawMessage,
    Variant,
)
from tg_folder.domains.interfaces.source import BLOCK, Page

FIXTURE = Path(__file__).parents[2] / "fixtures" / "folder.json"
PHOTO_BEST, PHOTO_THUMB = 300_000, 5_000


def ts(value: str) -> int:
    return int(datetime.fromisoformat(value).timestamp())


def content(seed: str, size: int, offset: int = 0, length: int | None = None) -> bytes:
    """Deterministic file bytes. `offset` is BLOCK-aligned, so large files need no storage."""
    end = size if length is None else min(size, offset + length)
    base = _base(seed)
    out = bytearray()
    while offset < end:
        block = (offset // BLOCK).to_bytes(8, "big") + base[8:]
        out += block[: min(BLOCK, end - offset)]
        offset += BLOCK
    return bytes(out)


_bases: dict[str, bytes] = {}


def _base(seed: str) -> bytes:
    if seed not in _bases:
        _bases[seed] = random.Random(seed).randbytes(BLOCK)
    return _bases[seed]


def _media(data: dict[str, Any], key: str) -> RawMedia:
    version = data.get("version", 1)
    seed = f"{key}:{version}"
    if data["kind"] == "photo":
        sizes = {"best": data.get("size", PHOTO_BEST), "thumbnail": PHOTO_THUMB}
        names = data.get("variants", ["best"])
        mime = "image/jpeg"
    else:
        sizes = {"best": data["size"], "thumbnail": PHOTO_THUMB}
        names = ["best", *data.get("variants", [])]
        mime = data.get("mime")
    variants = {
        name: Variant(
            sizes[name],
            mime if name == "best" else "image/jpeg",
            {"seed": f"{seed}:{name}", "size": sizes[name], "ref": data.get("ref", 1)},
        )
        for name in names
    }
    return RawMedia(
        data["kind"],
        seed,
        variants,
        data.get("name"),
        ephemeral=bool(data.get("ttl_seconds")),
    )


@dataclass
class World:
    """Mutable server state. Tests change attributes between calls."""

    now: float
    account: int
    folders: dict[int, Folder]
    chats: dict[Peer, ChatInfo]
    messages: dict[Peer, dict[int, RawMessage]]
    events: list[dict[str, Any]] = field(default_factory=list)
    offline: bool = False
    auth_lost: bool = False
    flood: int = 0  # the next request fails with this wait
    gone: set[Peer] = field(default_factory=set)
    failing: set[Peer] = field(default_factory=set)
    delay: float = 0.0
    loose: int = 60  # seconds by which the server overshoots requested dates
    valid_ref: int = 1
    download_delay: float = 0.0
    drop_after: int | None = None  # break the connection after this many blocks
    # Called with the method name before every request; may mutate the world or raise.
    hook: Callable[[str], None] | None = None
    # Replaces what `history`/`get` return, to simulate a misbehaving API.
    tamper: Callable[[list[RawMessage]], list[RawMessage]] | None = None
    calls: list[tuple[str, str]] = field(default_factory=list)

    def clock(self) -> float:
        return self.now

    def count(self, *names: str) -> int:
        return sum(1 for name, _ in self.calls if name in names)

    def put(self, message: RawMessage) -> None:
        self.messages.setdefault(message.peer, {})[message.id] = message

    def edit(self, peer: str, message_id: int, **changes: Any) -> None:
        key = Peer.parse(peer)
        self.messages[key][message_id] = replace(self.messages[key][message_id], **changes)

    def delete(self, peer: str, message_id: int) -> None:
        del self.messages[Peer.parse(peer)][message_id]

    def set_folder(self, folder_id: int, **changes: Any) -> None:
        self.folders[folder_id] = replace(self.folders[folder_id], **changes)

    def include(self, peer: str, folder_id: int = 7) -> None:
        folder = self.folders[folder_id]
        self.set_folder(folder_id, include=(*folder.include, Peer.parse(peer)))

    def exclude(self, peer: str, folder_id: int = 7) -> None:
        """Remove the chat from every list of the folder."""
        key, folder = Peer.parse(peer), self.folders[folder_id]
        self.set_folder(
            folder_id,
            pinned=tuple(p for p in folder.pinned if p != key),
            include=tuple(p for p in folder.include if p != key),
        )


def recent_world() -> str:
    """The shared fixture with every date moved so that it ends now, on the real clock."""
    world = json.loads(FIXTURE.read_text())
    shift = int(time.time()) - ts(world["clock"])

    def moved(value: str) -> str:
        return datetime.fromtimestamp(ts(value) + shift, UTC).isoformat()

    world["clock"] = moved(world["clock"])
    world["real_clock"] = True
    for message in world["messages"]:
        for key in ("date", "edited_at"):
            if key in message:
                message[key] = moved(message[key])
    return json.dumps(world, ensure_ascii=False)


def load_world(data: dict[str, Any] | None = None) -> World:
    data = data or json.loads(FIXTURE.read_text())
    raw = data["folder"]
    folder = Folder(
        raw["id"],
        raw["title"],
        *(
            tuple(map(Peer.parse, raw.get(name, [])))
            for name in ("pinned_peers", "include_peers", "exclude_peers")
        ),
        tuple(raw.get("unsupported", [])),
    )
    chats = {}
    for key, info in data["chats"].items():
        peer = Peer.parse(key)
        chats[peer] = ChatInfo(
            peer,
            info["name"],
            forum=info.get("forum", False),
            noforwards=info.get("noforwards", False),
            username=info.get("username"),
        )
    now = ts(data["clock"])
    world = World(now, Peer.parse(data["account"]).id, {folder.id: folder}, chats, {})
    for item in data["messages"]:
        peer = Peer.parse(item["chat"])
        chats.setdefault(peer, ChatInfo(peer, str(peer)))
        topic = int(item.get("topic_id", 0)) if chats[peer].forum else None
        world.put(
            RawMessage(
                peer,
                int(item["message_id"]),
                ts(item["date"]),
                item["text"],
                author=item.get("author"),
                edited_at=ts(item["edited_at"]) if "edited_at" in item else None,
                topic_id=topic,
                reply_to=int(item["reply_to"]) if "reply_to" in item else None,
                reply_to_peer=Peer.parse(item["reply_to_peer"])
                if "reply_to_peer" in item
                else None,
                noforwards=item.get("noforwards", False),
                ttl="ttl_period" in item,
                forwarded=item.get("forwarded", False),
                service=item.get("service", False),
                media=_media(item["media"], f"{peer}/{item['message_id']}")
                if "media" in item
                else None,
            )
        )
    world.events = data.get("events", [])
    for name in ("offline", "auth_lost", "flood", "delay", "download_delay", "valid_ref"):
        if name in data:
            setattr(world, name, data[name])
    return world


class FakeSource:
    def __init__(self, world: World, *, monotonic: Callable[[], float] | None = None) -> None:
        self.world = world
        self.gate = RpcGate(monotonic=monotonic) if monotonic else RpcGate()
        self.closed = False

    async def _rpc[T](self, name: str, detail: object, answer: Callable[[], T]) -> T:
        async def run() -> T:
            world = self.world
            world.calls.append((name, str(detail)))
            if world.hook:
                world.hook(name)
            if world.delay:
                await asyncio.sleep(world.delay)
            if world.offline:
                raise NetworkError
            if world.auth_lost:
                raise AuthLost
            if world.flood:
                seconds, world.flood = world.flood, 0
                raise FloodWait(seconds)
            return answer()

        return await self.gate.call(run)

    def _readable(self, peer: Peer) -> ChatInfo:
        if peer in self.world.failing:
            raise NetworkError
        if peer in self.world.gone or peer not in self.world.chats:
            raise PeerGone
        return self.world.chats[peer]

    def _rows(self, peer: Peer) -> list[RawMessage]:
        rows = self.world.messages.get(peer, {})
        return [rows[key] for key in sorted(rows, reverse=True)]

    def _page(self, peer: Peer, rows: list[RawMessage], limit: int | None = None) -> Page:
        info = self._readable(peer)
        page = rows[:limit]
        shown = self.world.tamper(page) if self.world.tamper else page
        ended = limit is not None and len(rows) <= limit and len(shown) == len(page)
        return Page(shown, info, ended)

    async def account_id(self) -> int:
        return await self._rpc("account_id", "", lambda: self.world.account)

    async def folder(self, folder_id: int) -> Folder | None:
        return await self._rpc("folder", folder_id, lambda: self.world.folders.get(folder_id))

    async def folders(self) -> list[Folder]:
        return await self._rpc("folder", "all", lambda: list(self.world.folders.values()))

    async def chats(self, peers: Sequence[Peer]) -> dict[Peer, ChatInfo]:
        return await self._rpc(
            "chats",
            len(peers),
            lambda: {
                p: self.world.chats[p]
                for p in peers
                if p in self.world.chats and p not in self.world.gone
            },
        )

    async def statuses(self, peers: Sequence[Peer]) -> dict[Peer, ChatStatus]:
        def status(peer: Peer) -> ChatStatus:
            chat = self.world.chats[peer]
            if peer in self.world.gone:
                return ChatStatus(chat.title, "left")
            return ChatStatus(chat.title, "protected" if chat.noforwards else None)

        return await self._rpc("statuses", len(peers), lambda: {p: status(p) for p in peers})

    async def history(
        self, peer: Peer, *, limit: int, before_id: int = 0, until: int | None = None
    ) -> Page:
        def answer() -> Page:
            rows = [
                m
                for m in self._rows(peer)
                if (not before_id or m.id < before_id)
                and (until is None or m.date < until + self.world.loose)
            ]
            return self._page(peer, rows, limit)

        return await self._rpc("history", peer, answer)

    async def around(self, peer: Peer, message_id: int, *, older: int, newer: int) -> Page:
        def answer() -> Page:
            rows = self._rows(peer)
            after = [m for m in rows if m.id > message_id][-newer:] if newer else []
            before = [m for m in rows if m.id <= message_id][: older + 1]
            return self._page(peer, after + before)

        return await self._rpc("around", peer, answer)

    async def search(self, peer: Peer, query: str, *, since: int, until: int, limit: int) -> Page:
        def answer() -> Page:
            # Deliberately loose, like the server: callers must check boundaries themselves.
            needles = [part.strip("!\"'").casefold() for part in query.split()]
            rows = [
                m
                for m in self._rows(peer)
                if since - self.world.loose <= m.date < until + self.world.loose
                and all(n in m.text.casefold() for n in needles)
            ]
            return self._page(peer, rows, limit)

        return await self._rpc("search", peer, answer)

    async def get(self, peer: Peer, ids: Sequence[int]) -> dict[int, RawMessage | None]:
        def answer() -> dict[int, RawMessage | None]:
            if self._readable(peer).noforwards:
                raise PeerGone
            found = {i: self.world.messages.get(peer, {}).get(i) for i in ids}
            if self.world.tamper:
                rows = self.world.tamper([m for m in found.values() if m])
                return {m.id: m for m in rows}
            return found

        return await self._rpc("get", f"{peer} {list(ids)[:3]}", answer)

    async def download(self, media: RawMedia, variant: str, offset: int) -> AsyncGenerator[bytes]:
        if offset % BLOCK:
            raise AssertionError("unaligned offset")
        locator: dict[str, Any] = media.variants[variant].locator
        blocks = 0
        while offset < locator["size"]:

            def answer(offset: int = offset) -> bytes:
                if locator["ref"] != self.world.valid_ref:
                    raise FileReferenceExpired
                return content(locator["seed"], locator["size"], offset, BLOCK)

            if self.world.drop_after is not None and blocks >= self.world.drop_after:
                raise NetworkError
            if self.world.download_delay:
                await asyncio.sleep(self.world.download_delay)
            chunk = await self._rpc("file", locator["seed"], answer)
            yield chunk
            blocks += 1
            offset += len(chunk)

    async def close(self) -> None:
        self.closed = True
