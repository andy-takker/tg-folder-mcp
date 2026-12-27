"""`Source` on top of Telethon. Nothing is written to disk and no update stream is kept."""

import asyncio
import contextlib
import logging
import time
from collections.abc import AsyncGenerator, Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any

from telethon import TelegramClient, errors, functions, types, utils
from telethon.sessions import StringSession

from tg_folder import __version__
from tg_folder.adapters.storage.private_files import UnsafePath
from tg_folder.adapters.storage.profile import load_secret
from tg_folder.adapters.telegram.rpc_gate import RpcGate
from tg_folder.domains.entities.errors import (
    AuthLost,
    FileReferenceExpired,
    FloodWait,
    NetworkError,
    PeerGone,
    SourceError,
    ToolError,
)
from tg_folder.domains.entities.profile import Profile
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
from tg_folder.domains.services.policy import classify_topic

BATCH = 100  # Telegram's limit for a page and for a list of IDs or peers
RPC_TIMEOUT = 30.0
BLOCK_TIMEOUT = 60.0

_DYNAMIC_RULES = (
    "contacts",
    "non_contacts",
    "groups",
    "broadcasts",
    "bots",
    "exclude_muted",
    "exclude_read",
    "exclude_archived",
)
_AUTH_LOST = (
    errors.UnauthorizedError,
    errors.AuthKeyDuplicatedError,
    errors.AuthKeyNotFound,
)
_PEER_GONE = (
    errors.ChannelPrivateError,
    errors.ChannelInvalidError,
    errors.ChannelIdInvalidError,
    errors.ChannelBannedError,
    errors.ChannelPublicGroupNaError,
    errors.ChatForbiddenError,
    errors.ChatIdInvalidError,
    errors.ChatInvalidError,
    errors.ChatRestrictedError,
    errors.PeerIdInvalidError,
    errors.UserIdInvalidError,
    errors.InputUserDeactivatedError,
)
_STALE_FILE = (
    errors.FileReferenceExpiredError,
    errors.FileReferenceInvalidError,
    errors.FileReferenceEmptyError,
    errors.FilerefUpgradeNeededError,
)

# Telethon logs chat IDs and server messages.
logging.getLogger("telethon").setLevel(logging.CRITICAL + 1)
logging.getLogger("telethon").propagate = False


class _Session(StringSession):  # type: ignore[misc]
    """In-memory session. The stock one keeps names and phones of everyone it sees."""

    def process_entities(self, tlo: Any) -> None:
        pass


class _Client(TelegramClient):  # type: ignore[misc]
    """Telethon without its account-wide update tracking.

    Even with `receive_updates=False` the stock client calls `updates.getDifference` after sign-in
    and on idle timeouts, which downloads messages of chats outside the folder.
    """

    async def _on_login(self, user: Any) -> Any:
        self._mb_entity_cache.set_self_user(user.id, user.bot, user.access_hash)
        self._authorized = True
        return user

    async def _update_loop(self) -> None:
        while True:
            await self._updates_queue.get()


def new_client(api_id: int, api_hash: str, session: str = "") -> Any:
    store = _Session(session)
    store.save_entities = False
    return _Client(
        store,
        api_id,
        api_hash,
        receive_updates=False,
        catch_up=False,
        flood_sleep_threshold=0,
        request_retries=1,
        connection_retries=1,
        raise_last_call_error=True,
        device_model="tg-folder",
        system_version="1.0",
        app_version=__version__,
    )


def _translate(exc: Exception) -> SourceError:
    if isinstance(exc, SourceError):
        return exc
    if isinstance(exc, errors.MultiError):
        failures = [_translate(e) for e in exc.exceptions if e is not None]
        for kind in (AuthLost, PeerGone):
            if any(isinstance(failure, kind) for failure in failures):
                return kind()
        floods = [failure for failure in failures if isinstance(failure, FloodWait)]
        return max(floods, key=lambda flood: flood.seconds, default=NetworkError())
    if isinstance(exc, (errors.FloodWaitError, errors.FloodPremiumWaitError)):
        return FloodWait(max(1, exc.seconds))
    if isinstance(exc, _AUTH_LOST):
        return AuthLost()
    if isinstance(exc, _PEER_GONE):
        return PeerGone()
    if isinstance(exc, _STALE_FILE):
        return FileReferenceExpired()
    return NetworkError()


@contextlib.contextmanager
def telegram_errors() -> Iterator[None]:
    """Replace every library error with a `SourceError` that carries no server text."""
    try:
        yield
    except Exception as exc:
        raise _translate(exc) from None


@dataclass(frozen=True, slots=True)
class _Location:
    file: Any
    dc_id: int


class TelethonSource:
    def __init__(
        self,
        make_client: Callable[[], Any],
        *,
        account: int = 0,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        """Without `account` the first connection decides which account is served."""
        self.gate = RpcGate(monotonic=monotonic)
        self._make_client = make_client
        self._client: Any = None
        self._connecting = asyncio.Lock()
        self._account = account
        # Peers of the configured folder with their access hashes. Nothing else can be addressed.
        self._inputs: dict[Peer, Any] = {}

    # Connection

    async def _connected(self) -> Any:
        async with self._connecting:
            if self._client is not None and self._client.is_connected():
                return self._client
            await self._disconnect()
            client = self._make_client()
            try:
                await client.connect()
                # Answered from the reply that `connect` has just received.
                me = await client.get_me(input_peer=True)
                if me is None or (self._account and me.user_id != self._account):
                    raise AuthLost
            except BaseException:
                with contextlib.suppress(Exception):
                    await client.disconnect()
                raise
            self._client, self._account = client, me.user_id
            return client

    async def _disconnect(self) -> None:
        client, self._client = self._client, None
        if client is not None:
            with contextlib.suppress(Exception):
                await client.disconnect()

    async def close(self) -> None:
        async with self._connecting:
            await self._disconnect()

    async def _invoke(self, request: Any) -> Any:
        """Run one request, or a list of them in one round trip."""

        async def run() -> Any:
            with telegram_errors():
                client = await self._connected()
                try:
                    async with asyncio.timeout(RPC_TIMEOUT):
                        return await client(request)
                except errors.MultiError as exc:
                    # The raised error may be another one, but the wait applies all the same.
                    for failure in map(_translate, filter(None, exc.exceptions)):
                        if isinstance(failure, FloodWait):
                            self.gate.pause(failure.seconds)
                    raise

        return await self.gate.call(run, cost=len(request) if isinstance(request, list) else 1)

    async def account_id(self) -> int:
        async def run() -> None:
            with telegram_errors():
                await self._connected()

        if self._client is None or not self._client.is_connected():
            # Connecting is not a data request and must not shorten the first call.
            await self.gate.call(run, cost=0)
        return self._account

    # Folders

    async def folder(self, folder_id: int) -> Folder | None:
        self_id = await self.account_id()
        for raw in await self._filters():
            if raw.id == folder_id:
                folder = _folder(raw, self_id)
                self._inputs = (
                    {}
                    if folder.unsupported
                    else {
                        peer: item
                        for item in (*raw.pinned_peers, *raw.include_peers)
                        if (peer := _input_key(item, self_id))
                    }
                )
                return folder
        self._inputs = {}
        return None

    async def folders(self) -> list[Folder]:
        self_id = await self.account_id()
        return [_folder(raw, self_id) for raw in await self._filters()]

    async def _filters(self) -> list[Any]:
        result = await self._invoke(functions.messages.GetDialogFiltersRequest())
        with telegram_errors():
            return [f for f in result.filters if not isinstance(f, types.DialogFilterDefault)]

    def _input(self, peer: Peer) -> Any:
        try:
            return self._inputs[peer]
        except KeyError:
            raise PeerGone from None

    # Chats

    async def chats(self, peers: Sequence[Peer]) -> dict[Peer, ChatInfo]:
        known = self._inputs.keys() & set(peers)
        infos = [self._info(entity) for entity in await self._lookup(peers)]
        return {info.peer: info for info in infos if info is not None and info.peer in known}

    async def statuses(self, peers: Sequence[Peer]) -> dict[Peer, ChatStatus]:
        found = dict.fromkeys(peers, ChatStatus(problem="no_access"))
        for entity in await self._lookup(peers):
            match entity:
                case types.ChannelForbidden():
                    key: Peer | None = Peer("channel", entity.id)
                case types.ChatForbidden():
                    key = Peer("chat", entity.id)
                case _:
                    key = _entity_key(entity)
            if key in found:
                found[key] = self._status(entity)
        return found

    def _status(self, entity: Any) -> ChatStatus:
        title = _name(entity)
        if isinstance(entity, types.ChannelForbidden | types.ChatForbidden):
            return ChatStatus(title, "no_access")
        if info := self._info(entity):
            return ChatStatus(title, "protected" if info.noforwards else None)
        if getattr(entity, "min", False):
            return ChatStatus(title, "incomplete")
        return ChatStatus(title, "closed" if getattr(entity, "deactivated", False) else "left")

    async def _lookup(self, peers: Sequence[Peer]) -> list[Any]:
        """Entities of the given peers of the folder. Telegram may leave some out."""
        entities = []
        for kind in ("channel", "chat", "user"):
            batch = [(p, self._inputs[p]) for p in peers if p.kind == kind and p in self._inputs]
            for start in range(0, len(batch), BATCH):
                entities += await self._entities(batch[start : start + BATCH])
        return entities

    async def _entities(self, batch: Sequence[tuple[Peer, Any]]) -> list[Any]:
        inputs = [item for _, item in batch]
        request: Any
        match batch[0][0].kind:
            case "channel":
                request = functions.channels.GetChannelsRequest(
                    [utils.get_input_channel(i) for i in inputs]
                )
            case "chat":
                request = functions.messages.GetChatsRequest([p.id for p, _ in batch])
            case "user":
                request = functions.users.GetUsersRequest([utils.get_input_user(i) for i in inputs])
        try:
            result = await self._invoke(request)
        except PeerGone:
            # One bad peer fails the whole batch. Halving finds it with few requests.
            if len(batch) == 1:
                return []
            half = len(batch) // 2
            return [*await self._entities(batch[:half]), *await self._entities(batch[half:])]
        with telegram_errors():
            return list(getattr(result, "chats", result))

    def _info(self, entity: Any) -> ChatInfo | None:
        """None for chats that are not readable and for entities with incomplete flags.

        The protection of a private chat is not part of the entity.
        """
        key = _entity_key(entity)
        if key is None or getattr(entity, "min", False):
            return None
        title = _name(entity) or str(key)
        if isinstance(entity, types.User):
            return ChatInfo(key, title, forum=bool(entity.bot_forum_view))
        if entity.left or getattr(entity, "deactivated", False):
            return None
        if isinstance(entity, types.Chat):
            return ChatInfo(key, title, noforwards=bool(entity.noforwards))
        username = entity.username or next(
            (u.username for u in entity.usernames or [] if u.active), None
        )
        return ChatInfo(key, title, bool(entity.forum), bool(entity.noforwards), username)

    # Messages

    async def _read(
        self, peer: Peer, request: Any
    ) -> tuple[Any, ChatInfo | None, list[RawMessage]]:
        """Run a message request and convert the answer. Unknown answers are network failures."""
        protected = False
        if peer.kind == "user":
            # Only getFullUser knows whether a private chat is protected.
            full = functions.users.GetFullUserRequest(utils.get_input_user(self._input(peer)))
            result, answer = await self._invoke([request, full])
            with telegram_errors():
                user = answer.full_user
                protected = bool(user.noforwards_my_enabled or user.noforwards_peer_enabled)
        else:
            result = await self._invoke(request)
        with telegram_errors():
            chat, rows = await self._convert(peer, result, protected)
        return result, chat, rows

    async def _convert(
        self, peer: Peer, result: Any, protected: bool
    ) -> tuple[ChatInfo | None, list[RawMessage]]:
        entities = [*result.chats, *result.users]
        infos = {info.peer: info for e in entities if (info := self._info(e))}
        names = {key: _name(e) for e in entities if (key := _entity_key(e))}
        rows = [m for m in result.messages if not isinstance(m, types.MessageEmpty)]
        if (rows or protected) and peer not in infos:
            info = (await self.chats([peer])).get(peer)
            if info is None:
                raise PeerGone
            infos[peer] = info
        if protected:
            infos[peer] = replace(infos[peer], noforwards=True)
        return infos.get(peer), [self._message(row, infos, names) for row in rows]

    def _message(
        self, row: Any, infos: dict[Peer, ChatInfo], names: dict[Peer, str | None]
    ) -> RawMessage:
        peer = _peer(row.peer_id)
        chat = infos.get(peer)
        base = RawMessage(
            peer, row.id, int(row.date.timestamp()), noforwards=chat is not None and chat.noforwards
        )
        if isinstance(row, types.MessageService):
            return replace(base, service=True)
        if row.from_id is not None:
            sender = _peer(row.from_id)
        else:  # private chats and channel posts
            sender = Peer("user", self._account) if row.out and peer.kind == "user" else peer
        signed = row.from_id is not None or peer.kind == "user"
        topic, reply_to, reply_peer = _reply(row.reply_to, chat is not None and chat.forum, peer)
        return replace(
            base,
            text=row.message or "",
            author=row.post_author or (names.get(sender) if signed else None),
            edited_at=int(row.edit_date.timestamp())
            if row.edit_date and not row.edit_hide
            else None,
            topic_id=topic,
            reply_to=reply_to,
            reply_to_peer=reply_peer,
            noforwards=base.noforwards or bool(row.noforwards),
            # An expired media keeps its TTL but loses the file.
            ttl=bool(row.ttl_period) or bool(getattr(row.media, "ttl_seconds", None)),
            forwarded=row.fwd_from is not None,
            media=_media(row.media),
        )

    async def history(
        self, peer: Peer, *, limit: int, before_id: int = 0, until: int | None = None
    ) -> Page:
        while True:
            request = functions.messages.GetHistoryRequest(
                peer=self._input(peer),
                offset_id=before_id,
                offset_date=None if before_id or until is None else _utc(until),
                add_offset=0,
                limit=min(limit, BATCH),
                max_id=0,
                min_id=0,
                hash=0,
            )
            result, chat, rows = await self._read(peer, request)
            ended = _ended(result)
            rows = [
                m
                for m in rows
                if (not before_id or m.id < before_id) and (until is None or m.date < until)
            ]
            if rows or ended:
                return Page(rows, chat, ended)
            # Everything was filtered out: without a row the caller could not go on.
            lowest = min(m.id for m in result.messages)
            if before_id and lowest >= before_id:
                raise NetworkError
            before_id = lowest

    async def around(self, peer: Peer, message_id: int, *, older: int, newer: int) -> Page:
        request = functions.messages.GetHistoryRequest(
            peer=self._input(peer),
            offset_id=message_id,
            offset_date=None,
            add_offset=-(newer + 1),
            limit=min(older + newer + 1, BATCH),
            max_id=0,
            min_id=0,
            hash=0,
        )
        result, chat, rows = await self._read(peer, request)
        after = [m for m in rows if m.id > message_id]
        before = [m for m in rows if m.id <= message_id]
        return Page(after[max(0, len(after) - newer) :] + before[: older + 1], chat, _ended(result))

    async def search(self, peer: Peer, query: str, *, since: int, until: int, limit: int) -> Page:
        request = functions.messages.SearchRequest(
            peer=self._input(peer),
            q=query,
            filter=types.InputMessagesFilterEmpty(),
            min_date=_utc(since - 1),  # exclusive on the server
            max_date=_utc(until),
            offset_id=0,
            add_offset=0,
            limit=min(limit, BATCH),
            max_id=0,
            min_id=0,
            hash=0,
        )
        result, chat, rows = await self._read(peer, request)
        return Page(rows, chat, _ended(result))

    async def get(self, peer: Peer, ids: Sequence[int]) -> dict[int, RawMessage | None]:
        target, found = self._input(peer), dict[int, RawMessage | None]()
        for start in range(0, len(ids), BATCH):
            wanted = ids[start : start + BATCH]
            items = [types.InputMessageID(i) for i in wanted]
            request = (
                functions.channels.GetMessagesRequest(utils.get_input_channel(target), items)
                if peer.kind == "channel"
                else functions.messages.GetMessagesRequest(items)
            )
            result, chat, rows = await self._read(peer, request)
            if chat is not None and chat.noforwards:
                raise PeerGone
            found |= {m.id: None for m in result.messages if m.id in wanted}
            found |= {m.id: m for m in rows if m.id in wanted}
        return found

    # Files

    async def download(self, media: RawMedia, variant: str, offset: int) -> AsyncGenerator[bytes]:
        """Blocks bypass the RPC slots, so text requests keep working during a transfer."""
        if offset % BLOCK:
            raise ValueError("unaligned offset")
        chosen = media.variants[variant]
        location: _Location = chosen.locator
        blocks: Any = None
        try:
            while offset < chosen.size:
                self.gate.check_pause()
                self.gate.requests += 1
                try:
                    with telegram_errors():
                        if blocks is None:
                            client = await self._connected()
                            # Without `limit` and `file_size`: Telethon counts both from zero.
                            blocks = client.iter_download(
                                location.file,
                                offset=offset,
                                request_size=BLOCK,
                                dc_id=location.dc_id,
                            )
                        async with asyncio.timeout(BLOCK_TIMEOUT):
                            chunk = bytes(await anext(blocks, b""))
                except FloodWait as exc:
                    self.gate.pause(exc.seconds)
                    raise
                if not chunk:
                    return
                yield chunk
                if len(chunk) < BLOCK:
                    return
                offset += BLOCK
        finally:
            if blocks is not None:
                # Telethon's close() itself fails when the iterator never got a connection.
                with contextlib.suppress(Exception):
                    await blocks.close()


def open_source(profile: Profile) -> TelethonSource:
    """The secret is read when the first request connects."""

    def make_client() -> Any:
        try:
            secret = load_secret(profile)
            if not secret.session:
                raise AuthLost
            return new_client(secret.api_id, secret.api_hash, secret.session)
        except ToolError, UnsafePath:
            raise AuthLost from None
        except Exception as exc:  # a damaged session string fails in several unrelated ways
            raise AuthLost from exc

    return TelethonSource(make_client, account=profile.account_id)


def _ended(result: Any) -> bool:
    """Whether the answer proves that nothing older exists. The number of rows alone does not."""
    if not result.messages or isinstance(result, types.messages.Messages):
        return True
    newer = result.offset_id_offset or 0
    return not result.inexact and bool(newer + len(result.messages) >= result.count)


def _utc(value: int) -> datetime:
    return datetime.fromtimestamp(value, UTC)


def _peer(value: Any) -> Peer:
    if isinstance(value, types.PeerUser):
        return Peer("user", value.user_id)
    if isinstance(value, types.PeerChat):
        return Peer("chat", value.chat_id)
    return Peer("channel", value.channel_id)


def _input_key(value: Any, self_id: int) -> Peer | None:
    match value:
        case types.InputPeerUser():
            return Peer("user", value.user_id)
        case types.InputPeerChat():
            return Peer("chat", value.chat_id)
        case types.InputPeerChannel():
            return Peer("channel", value.channel_id)
        case types.InputPeerSelf():
            return Peer("user", self_id)
        case _:
            return None


def _entity_key(entity: Any) -> Peer | None:
    match entity:
        case types.User():
            return Peer("user", entity.id)
        case types.Chat():
            return Peer("chat", entity.id)
        case types.Channel():
            return Peer("channel", entity.id)
        case _:
            return None


def _name(entity: Any) -> str | None:
    if isinstance(entity, types.User):
        return " ".join(filter(None, (entity.first_name, entity.last_name))) or None
    return entity.title or None


def _folder(raw: Any, self_id: int) -> Folder:
    title = getattr(getattr(raw, "title", ""), "text", getattr(raw, "title", ""))
    unknown = Folder(raw.id, title, unsupported=("format",))
    if isinstance(raw, types.DialogFilter):
        rules = tuple(name for name in _DYNAMIC_RULES if getattr(raw, name))
        excluded = raw.exclude_peers
    elif isinstance(raw, types.DialogFilterChatlist):
        rules, excluded = (), []
    else:
        return unknown

    def keys(items: Iterable[Any]) -> tuple[Peer | None, ...]:
        return tuple(_input_key(item, self_id) for item in items)

    lists = [keys(raw.pinned_peers), keys(raw.include_peers), keys(excluded)]
    known = [tuple(p for p in items if p is not None) for items in lists]
    if known != lists:
        return unknown
    pinned, include, exclude = known
    return Folder(raw.id, title, pinned, include, exclude, rules)


def _reply(header: Any, forum: bool, peer: Peer) -> tuple[int | None, int | None, Peer | None]:
    """Topic, replied message and its chat when that differs."""
    if header is None:
        topic = classify_topic(
            forum=forum, has_reply=False, forum_topic=False, top_id=None, reply_to_id=None
        )
        return topic, None, None
    if not isinstance(header, types.MessageReplyHeader):  # a reply to a story
        return (0 if forum else None), None, None
    other = _peer(header.reply_to_peer_id) if header.reply_to_peer_id else None
    if other == peer:
        other = None
    topic = classify_topic(
        forum=forum,
        has_reply=True,
        forum_topic=bool(header.forum_topic),
        top_id=header.reply_to_top_id,
        # An ID from another chat says nothing about the topic here.
        reply_to_id=None if other else header.reply_to_msg_id,
    )
    if header.forum_topic and not header.reply_to_top_id and other is None:
        return topic, None, None  # the header only names the topic
    return topic, header.reply_to_msg_id, other


def _media(media: Any) -> RawMedia | None:
    ephemeral = bool(getattr(media, "ttl_seconds", None))
    if isinstance(media, types.MessageMediaPhoto) and isinstance(media.photo, types.Photo):
        photo = media.photo
        sizes = _static_sizes(photo.sizes)
        if not sizes:
            return None

        def photo_variant(size: Any) -> Variant:
            file = types.InputPhotoFileLocation(
                photo.id, photo.access_hash, photo.file_reference, size.type
            )
            return Variant(_bytes(size), "image/jpeg", _Location(file, photo.dc_id))

        variants = {"best": photo_variant(sizes[-1])}
        if len(sizes) > 1:
            variants["thumbnail"] = photo_variant(sizes[0])
        return RawMedia(
            "photo", f"photo:{photo.id}:{sizes[-1].type}", variants, ephemeral=ephemeral
        )
    if isinstance(media, types.MessageMediaDocument) and isinstance(media.document, types.Document):
        document = media.document

        def document_variant(thumb: str, size: int, mime: str | None) -> Variant:
            file = types.InputDocumentFileLocation(
                document.id, document.access_hash, document.file_reference, thumb
            )
            return Variant(size, mime, _Location(file, document.dc_id))

        variants = {"best": document_variant("", document.size, document.mime_type or None)}
        if thumbs := _static_sizes(document.thumbs or []):
            variants["thumbnail"] = document_variant(
                thumbs[0].type, _bytes(thumbs[0]), "image/jpeg"
            )
        name = next(
            (
                a.file_name
                for a in document.attributes
                if isinstance(a, types.DocumentAttributeFilename)
            ),
            None,
        )
        return RawMedia("document", f"document:{document.id}", variants, name, ephemeral)
    return None


def _bytes(size: Any) -> int:
    return int(max(size.sizes) if isinstance(size, types.PhotoSizeProgressive) else size.size)


def _static_sizes(sizes: Iterable[Any]) -> list[Any]:
    """Downloadable images, smallest first. Stripped, cached, path and video sizes are skipped."""
    usable = [s for s in sizes if isinstance(s, (types.PhotoSize, types.PhotoSizeProgressive))]
    return sorted(usable, key=lambda s: (s.w * s.h, _bytes(s)))
