"""Real Telethon objects, no network: a stub client answers with prepared TL replies."""

import asyncio
import logging
from collections.abc import Callable
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from telethon import errors, functions, types

from tg_folder.adapters.storage.profile import save_profile
from tg_folder.adapters.telegram.rpc_gate import RpcGate
from tg_folder.adapters.telegram.source import TelethonSource, new_client, open_source
from tg_folder.domains.entities.errors import (
    AuthLost,
    BudgetExceeded,
    FileReferenceExpired,
    FloodWait,
    NetworkError,
    PeerGone,
    SourceError,
)
from tg_folder.domains.entities.profile import Profile, Secret
from tg_folder.domains.entities.telegram import Peer
from tg_folder.domains.interfaces.source import BLOCK, Budget, current_budget
from tg_folder.domains.services.policy import admit, compute_scope

SELF = 9001
NOW = 1_768_478_400
CHANNEL, CHAT, USER = Peer("channel", 101), Peer("chat", 42), Peer("user", 73)


def when(value: int) -> datetime:
    return datetime.fromtimestamp(value, UTC)


def channel(id: int = 101, title: str = "Dev", **kw: Any) -> types.Channel:
    base = {"photo": types.ChatPhotoEmpty(), "date": when(NOW), "access_hash": id * 7}
    return types.Channel(id, title, **(base | kw))


def group(id: int = 42, title: str = "Group", **kw: Any) -> types.Chat:
    return types.Chat(id, title, types.ChatPhotoEmpty(), 3, when(NOW), 1, **kw)


def user(id: int = 73, first: str | None = "Ann", **kw: Any) -> types.User:
    return types.User(id, first_name=first, access_hash=id * 7, phone="15550001122", **kw)


def message(id: int, text: str = "text", peer: Any = None, **kw: Any) -> types.Message:
    base = {"date": when(NOW + id), "message": text}
    return types.Message(id, peer or types.PeerChannel(101), **(base | kw))


def reply(rows: list[Any], chats: Any = None, users: Any = ()) -> types.messages.Messages:
    chats = [channel()] if chats is None else chats
    return types.messages.Messages(rows, [], list(chats), list(users))


def part(rows: list[Any], count: int, **kw: Any) -> types.messages.MessagesSlice:
    return types.messages.MessagesSlice(count, rows, [], [channel()], [], **kw)


def dialog_filter(**kw: Any) -> types.DialogFilter:
    base: dict[str, Any] = {
        "id": 7,
        "title": types.TextWithEntities("Work", []),
        "pinned_peers": [],
        "include_peers": [
            types.InputPeerChannel(101, 707),
            types.InputPeerChat(42),
            types.InputPeerUser(73, 511),
        ],
        "exclude_peers": [],
    }
    return types.DialogFilter(**(base | kw))


class Stub:
    """Answers by request type; a list request gets a list, like in Telethon."""

    def __init__(self, answers: dict[type, Any] | None = None) -> None:
        self.answers: dict[type, Any] = {
            functions.messages.GetDialogFiltersRequest: types.messages.DialogFilters(
                [types.DialogFilterDefault(), dialog_filter()]
            ),
            functions.users.GetFullUserRequest: full_user(),
        } | (answers or {})
        self.sent: list[Any] = []
        self.connects = self.disconnects = 0
        self.connected = False
        self.me: Any = types.InputPeerUser(SELF, 1)
        self.files: Any = None

    async def connect(self) -> None:
        self.connects += 1
        self.connected = True

    async def disconnect(self) -> None:
        self.disconnects += 1
        self.connected = False

    def is_connected(self) -> bool:
        return self.connected

    async def get_me(self, input_peer: bool = False) -> Any:
        assert input_peer
        return self.me

    async def __call__(self, request: Any) -> Any:
        if isinstance(request, list):
            return [await self(item) for item in request]
        self.sent.append(request)
        answer = self.answers[type(request)]
        if callable(answer):
            answer = answer(request)
        if isinstance(answer, BaseException):
            raise answer
        return answer

    def iter_download(self, file: Any, **kw: Any) -> Any:
        self.files = self.files(file, **kw) if callable(self.files) else self.files
        return self.files

    def count(self, kind: type) -> int:
        return sum(isinstance(r, kind) for r in self.sent)


def full_user(**flags: Any) -> Any:
    flags = {"noforwards_my_enabled": None, "noforwards_peer_enabled": None} | flags
    return types.users.UserFull(SimpleNamespace(**flags), [], [])


HISTORY = functions.messages.GetHistoryRequest


async def ready(answers: dict[type, Any] | None = None, **kw: Any) -> tuple[TelethonSource, Stub]:
    stub = Stub(answers)
    source = TelethonSource(lambda: stub, **kw)
    assert await source.folder(7) is not None
    stub.sent.clear()
    return source, stub


async def convert(row: Any, *, chats: Any = None, users: Any = (), peer: Peer = CHANNEL) -> Any:
    source, _ = await ready({HISTORY: reply([row], chats, users)})
    return (await source.history(peer, limit=10)).messages[0]


# Connection


async def test_nothing_happens_before_the_first_request() -> None:
    made: list[Stub] = []

    def make() -> Stub:
        made.append(Stub())
        return made[-1]

    source = TelethonSource(make)
    await source.close()
    assert made == []
    assert await source.account_id() == SELF
    assert await source.account_id() == SELF
    assert (made[0].connects, source.gate.requests) == (1, 0)  # not a data request
    await source.close()
    assert made[0].disconnects == 1


async def test_parallel_requests_share_one_connection_and_reconnect_later() -> None:
    made: list[Stub] = []

    def make() -> Stub:
        made.append(Stub())
        return made[-1]

    source = TelethonSource(make)
    await asyncio.gather(*(source.folder(7) for _ in range(4)))
    assert len(made) == 1
    made[0].connected = False
    await source.folder(7)
    assert len(made) == 2 and made[0].disconnects == 1


async def test_another_account_is_refused_on_every_connection() -> None:
    made: list[Stub] = []

    def make() -> Stub:
        made.append(Stub())
        made[-1].me = types.InputPeerUser(888 if len(made) == 2 else SELF, 1)
        return made[-1]

    source = TelethonSource(make)  # `init` does not know the account in advance
    await source.folder(7)
    made[0].connected = False
    with pytest.raises(AuthLost):
        await source.folder(7)
    assert made[1].sent == [] and not made[1].connected
    assert await source.account_id() == SELF

    stranger = Stub()
    with pytest.raises(AuthLost):
        await TelethonSource(lambda: stranger, account=5).folder(7)
    assert stranger.sent == [] and not stranger.connected


async def test_unauthorized_session_is_closed_and_reported() -> None:
    stub = Stub()
    stub.me = None
    with pytest.raises(AuthLost):
        await TelethonSource(lambda: stub).account_id()
    assert not stub.connected


async def test_cancelled_connection_is_closed() -> None:
    stub = Stub()

    async def hang() -> None:
        stub.connected = True
        await asyncio.sleep(60)

    stub.connect = hang  # type: ignore[method-assign]
    task = asyncio.create_task(TelethonSource(lambda: stub).account_id())
    await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not stub.connected


async def test_missing_or_damaged_secret_is_a_lost_session(tmp_path: Any) -> None:
    tmp_path.chmod(0o700)
    profile = Profile(tmp_path, "p", SELF, 7)
    with pytest.raises(AuthLost):
        await open_source(profile).account_id()
    save_profile(profile, Secret(1, "0" * 32, "1damaged"))
    with pytest.raises(AuthLost) as caught:
        await open_source(profile).account_id()
    assert "damaged" not in str(caught.value)


async def test_real_client_keeps_no_people_and_no_update_state() -> None:
    client = new_client(1, "0" * 32)
    client.session.process_entities(types.contacts.ResolvedPeer(None, [], [user()]))
    assert not client.session._entities
    assert client.flood_sleep_threshold == 0
    requests: list[Any] = []

    async def record(*args: Any, **kw: Any) -> None:
        requests.append(args)

    client._call = record
    await client._on_login(user(SELF))
    assert requests == []  # the stock client asks for the account-wide difference here
    assert (await client.get_me(input_peer=True)).user_id == SELF
    assert not logging.getLogger("telethon.client.users").isEnabledFor(logging.CRITICAL)


@pytest.mark.parametrize(
    ("raised", "expected"),
    [
        (errors.AuthKeyUnregisteredError(None), AuthLost),
        (errors.UserDeactivatedBanError(None), AuthLost),
        (errors.SessionRevokedError(None), AuthLost),
        (errors.AuthKeyDuplicatedError(None), AuthLost),
        (errors.ChannelPrivateError(None), PeerGone),
        (errors.PeerIdInvalidError(None), PeerGone),
        (errors.ChatAdminRequiredError(None), NetworkError),
        (errors.ServerError(None, "SECRET"), NetworkError),
        (ConnectionError("SECRET"), NetworkError),
        (ValueError("SECRET"), NetworkError),
    ],
)
async def test_library_errors_never_escape(raised: Exception, expected: type[SourceError]) -> None:
    source, _ = await ready({HISTORY: raised})
    with pytest.raises(expected) as caught:
        await source.history(CHANNEL, limit=1)
    assert "SECRET" not in str(caught.value)


@pytest.mark.parametrize("kind", [errors.FloodWaitError, errors.FloodPremiumWaitError])
async def test_flood_pauses_every_later_request(kind: type) -> None:
    now = [100.0]
    source, stub = await ready({HISTORY: kind(None, 30)}, monotonic=lambda: now[0])
    with pytest.raises(FloodWait) as caught:
        await source.history(CHANNEL, limit=1)
    assert caught.value.seconds == 30
    stub.sent.clear()
    now[0] += 10
    with pytest.raises(FloodWait) as caught:
        await source.folder(7)
    assert caught.value.seconds == 20 and stub.sent == []
    now[0] += 21
    assert await source.folder(7)


# Folders


async def folder_of(raw: Any) -> Any:
    stub = Stub({functions.messages.GetDialogFiltersRequest: types.messages.DialogFilters([raw])})
    return await TelethonSource(lambda: stub).folder(7)


async def test_explicit_folder_and_self_chat() -> None:
    folder = await folder_of(
        dialog_filter(
            pinned_peers=[types.InputPeerSelf(), types.InputPeerChannel(101, 1)],
            exclude_peers=[types.InputPeerChat(42)],
        )
    )
    assert folder.title == "Work" and folder.unsupported == ()
    assert folder.pinned == (Peer("user", SELF), CHANNEL)
    scope = compute_scope(folder, folder_id=7, self_id=SELF, profile_id="p")
    assert scope.peers == (CHANNEL, USER)


@pytest.mark.parametrize(
    "flag",
    [
        "contacts",
        "non_contacts",
        "groups",
        "broadcasts",
        "bots",
        "exclude_muted",
        "exclude_read",
        "exclude_archived",
    ],
)
async def test_dynamic_rules_are_named(flag: str) -> None:
    assert (await folder_of(dialog_filter(**{flag: True}))).unsupported == (flag,)


async def test_chatlist_is_supported_and_unknown_formats_are_not() -> None:
    chatlist = types.DialogFilterChatlist(
        7, "Shared", [types.InputPeerChannel(101, 1)], [types.InputPeerChat(42)]
    )
    folder = await folder_of(chatlist)
    assert (folder.title, folder.pinned, folder.include) == ("Shared", (CHANNEL,), (CHAT,))
    assert folder.exclude == folder.unsupported == ()

    odd = types.InputPeerUserFromMessage(types.InputPeerChat(42), 1, 73)
    for name in ("pinned_peers", "include_peers", "exclude_peers"):
        assert (await folder_of(dialog_filter(**{name: [odd]}))).unsupported == ("format",)
    future = SimpleNamespace(id=7, title="New kind")
    assert (await folder_of(future)).unsupported == ("format",)


async def test_only_peers_of_the_current_folder_are_addressable() -> None:
    source, stub = await ready({HISTORY: reply([])})
    with pytest.raises(PeerGone):
        await source.history(Peer("channel", 104), limit=1)
    assert await source.chats([Peer("channel", 104)]) == {}
    assert stub.sent == []
    await source.history(CHANNEL, limit=1)
    assert stub.sent[0].peer.access_hash == 707

    stub.answers[functions.messages.GetDialogFiltersRequest] = types.messages.DialogFilters(
        [dialog_filter(id=8), types.DialogFilterDefault()]
    )
    assert await source.folder(7) is None
    with pytest.raises(PeerGone):
        await source.history(CHANNEL, limit=1)
    assert [f.id for f in await source.folders()] == [8]


# Chats


async def test_unreadable_chats_are_absent() -> None:
    peers = [types.InputPeerChannel(i, i) for i in range(1, 7)] + [types.InputPeerChat(42)]
    filters = types.messages.DialogFilters([dialog_filter(include_peers=peers)])
    source, _ = await ready(
        {
            functions.messages.GetDialogFiltersRequest: filters,
            functions.channels.GetChannelsRequest: types.messages.Chats(
                [
                    channel(1, forum=True, noforwards=True, username="open"),
                    channel(2, left=True),
                    types.ChannelForbidden(3, 3, "Hidden"),
                    channel(4, min=True),
                    channel(99),
                    channel(
                        5, usernames=[types.Username("off"), types.Username("on", active=True)]
                    ),
                ]
            ),
            functions.messages.GetChatsRequest: types.messages.Chats([group(deactivated=True)]),
        }
    )
    found = await source.chats([Peer("channel", i) for i in range(1, 7)] + [CHAT])
    assert {p.id for p in found} == {1, 5}
    first = found[Peer("channel", 1)]
    assert first.forum and first.noforwards and first.username == "open"
    assert found[Peer("channel", 5)].username == "on"

    statuses = await source.statuses([Peer("channel", i) for i in range(1, 7)] + [CHAT])
    assert {peer.id: status.problem for peer, status in statuses.items()} == {
        1: "protected",
        2: "left",
        3: "no_access",
        4: "incomplete",
        5: None,
        6: "no_access",  # not in the answer
        CHAT.id: "closed",
    }
    assert statuses[Peer("channel", 3)].title == "Hidden"
    assert statuses[Peer("channel", 2)].title and statuses[Peer("channel", 6)].title is None


async def test_one_bad_peer_does_not_hide_the_others() -> None:
    ids = range(1, 26)
    filters = types.messages.DialogFilters(
        [dialog_filter(include_peers=[types.InputPeerChannel(i, i) for i in ids])]
    )

    def answer(request: Any) -> Any:
        asked = [i.channel_id for i in request.id]
        if 13 in asked:
            return errors.ChannelInvalidError(None)
        return types.messages.Chats([channel(i) for i in asked])

    source, stub = await ready(
        {
            functions.messages.GetDialogFiltersRequest: filters,
            functions.channels.GetChannelsRequest: answer,
        }
    )
    found = await source.chats([Peer("channel", i) for i in ids])
    assert {p.id for p in found} == set(ids) - {13}
    assert len(stub.sent) <= 11


# Messages


async def test_text_fields_and_author() -> None:
    row = message(
        5,
        "hello",
        from_id=types.PeerUser(73),
        edit_date=when(NOW + 50),
        reply_to=types.MessageReplyHeader(reply_to_msg_id=3, quote_text="QUOTE"),
        media=types.MessageMediaWebPage(types.WebPageEmpty(1)),
    )
    got = await convert(row, users=[user(last_name="Lee")])
    assert (got.peer, got.id, got.date, got.text) == (CHANNEL, 5, NOW + 5, "hello")
    assert (got.author, got.edited_at, got.reply_to) == ("Ann Lee", NOW + 50, 3)
    assert got.topic_id is None and got.media is None and got.reply_to_peer is None
    assert "QUOTE" not in repr(got) and "1555" not in repr(got)


async def test_channel_posts_and_hidden_edits() -> None:
    row = message(5, post=True, edit_date=when(NOW), edit_hide=True)
    got = await convert(row)
    assert got.author is None and got.edited_at is None
    assert (await convert(message(5, post_author="Editor"))).author == "Editor"


@pytest.mark.parametrize(
    ("fields", "reason"),
    [
        ({"noforwards": True}, "noforwards"),
        ({"ttl_period": 60}, "ttl"),
        ({"media": types.MessageMediaPhoto(ttl_seconds=10)}, "ttl"),
        ({"media": types.MessageMediaDocument(ttl_seconds=0x7FFFFFFF)}, "ttl"),
        ({"fwd_from": types.MessageFwdHeader(when(NOW), from_name="X")}, "forwarded"),
        ({"fwd_from": types.MessageFwdHeader(when(NOW), imported=True)}, "forwarded"),
    ],
)
async def test_restricted_messages_are_marked(fields: dict[str, Any], reason: str) -> None:
    source, _ = await ready({HISTORY: reply([message(5, **fields)])})
    page = await source.history(CHANNEL, limit=1)
    assert getattr(page.messages[0], reason) is True
    assert page.chat and admit(page.messages[0], page.chat, media=True) is None


async def test_service_message_and_deleted_message() -> None:
    service = types.MessageService(
        6, types.PeerChannel(101), when(NOW), action=types.MessageActionChatEditTitle("SECRET")
    )
    source, _ = await ready({HISTORY: reply([service, types.MessageEmpty(5, None)])})
    page = await source.history(CHANNEL, limit=5)
    assert [(m.id, m.service, m.text) for m in page.messages] == [(6, True, "")]


async def test_foreign_message_keeps_its_real_chat() -> None:
    foreign = message(5, peer=types.PeerChannel(104))
    source, _ = await ready({HISTORY: reply([foreign, message(4)], [channel(), channel(104)])})
    page = await source.history(CHANNEL, limit=5)
    assert [m.peer.id for m in page.messages] == [104, 101]
    assert page.chat
    assert [m.id for r in page.messages if (m := admit(r, page.chat))] == [4]


@pytest.mark.parametrize(
    ("header", "topic", "reply_to"),
    [
        (None, 1, None),
        (types.MessageReplyHeader(reply_to_msg_id=3), 1, 3),
        (types.MessageReplyHeader(forum_topic=True, reply_to_msg_id=9), 9, None),
        (types.MessageReplyHeader(forum_topic=True, reply_to_msg_id=11, reply_to_top_id=9), 9, 11),
        (types.MessageReplyHeader(reply_to_msg_id=11, reply_to_top_id=9), 0, 11),
        (types.MessageReplyStoryHeader(types.PeerUser(73), 1), 0, None),
        (
            types.MessageReplyHeader(
                forum_topic=True, reply_to_msg_id=11, reply_to_peer_id=types.PeerChannel(104)
            ),
            0,
            11,
        ),
    ],
)
async def test_forum_topics(header: Any, topic: int, reply_to: int | None) -> None:
    got = await convert(message(12, reply_to=header), chats=[channel(forum=True)])
    assert (got.topic_id, got.reply_to) == (topic, reply_to)


async def test_reply_to_another_chat_names_that_chat() -> None:
    header = types.MessageReplyHeader(
        reply_to_msg_id=11, reply_to_peer_id=types.PeerChannel(104), reply_to_top_id=9
    )
    got = await convert(message(12, reply_to=header))
    assert got.topic_id is None and got.reply_to_peer == Peer("channel", 104)


async def test_private_chat_authors_and_protection() -> None:
    peer = types.PeerUser(73)
    rows = [message(6, peer=peer, out=True), message(5, peer=peer)]
    people = [user(), user(SELF, "Me")]
    full = functions.users.GetFullUserRequest
    source, stub = await ready(
        {
            HISTORY: reply(rows, [], people),
            functions.messages.GetMessagesRequest: reply(rows, [], people),
            functions.users.GetUsersRequest: [user()],
        }
    )
    page = await source.history(USER, limit=5)
    assert [(m.author, m.noforwards) for m in page.messages] == [("Me", False), ("Ann", False)]

    # Protection of private chats is absent from the messages, so every answer brings it along.
    stub.answers[full] = full_user(noforwards_peer_enabled=True)
    page = await source.history(USER, limit=5)
    assert page.chat and page.chat.noforwards and all(m.noforwards for m in page.messages)
    with pytest.raises(PeerGone):  # rows alone cannot say that the whole chat is protected
        await source.get(USER, [5])
    assert not (await source.chats([USER]))[USER].noforwards  # not known there

    stub.answers[full] = full_user()
    page = await source.history(USER, limit=5)
    assert page.chat and not page.chat.noforwards
    assert (await source.get(USER, [5]))[5]
    assert stub.count(full) == 5


async def test_exact_read_of_a_protected_group_loses_the_chat() -> None:
    by_channel = functions.channels.GetMessagesRequest
    row = message(5, noforwards=True)
    source, stub = await ready({by_channel: reply([row], [channel(noforwards=True)])})
    with pytest.raises(PeerGone):
        await source.get(CHANNEL, [5])
    # One protected message says nothing about its chat.
    stub.answers[by_channel] = reply([row])
    found = (await source.get(CHANNEL, [5]))[5]
    assert found and found.noforwards


async def test_requests_sent_together_are_all_charged() -> None:
    peer = types.PeerUser(73)
    source, stub = await ready({HISTORY: reply([message(5, peer=peer)], [], [user()])})
    budget = Budget(3)
    token = current_budget.set(budget)
    try:
        before = source.gate.requests
        await source.history(USER, limit=5)
        assert (budget.spent, source.gate.requests - before, len(stub.sent)) == (2, 2, 2)
        with pytest.raises(BudgetExceeded):
            await source.history(USER, limit=5)
        assert len(stub.sent) == 2
    finally:
        current_budget.reset(token)


def together(*failures: Exception | None) -> errors.MultiError:
    requests = [functions.help.GetConfigRequest() for _ in failures]
    return errors.MultiError(list(failures), [None for _ in failures], requests)


@pytest.mark.parametrize(
    ("failures", "expected", "pause"),
    [
        ((None, errors.ChannelPrivateError(None)), PeerGone, 0),
        ((errors.ServerError(None, "x"), errors.FloodWaitError(None, 90)), FloodWait, 90),
        ((errors.FloodWaitError(None, 5), errors.FloodWaitError(None, 90)), FloodWait, 90),
        ((errors.FloodWaitError(None, 90), errors.AuthKeyUnregisteredError(None)), AuthLost, 90),
        ((errors.UserIdInvalidError(None), errors.FloodWaitError(None, 90)), PeerGone, 90),
        ((errors.UserIdInvalidError(None), errors.SessionRevokedError(None)), AuthLost, 0),
        ((errors.ServerError(None, "x"), errors.UserIdInvalidError(None)), PeerGone, 0),
        ((None, errors.ServerError(None, "x")), NetworkError, 0),
    ],
)
async def test_every_failure_of_a_batch_counts(
    failures: tuple[Exception | None, ...], expected: type[SourceError], pause: int
) -> None:
    source, stub = await ready({HISTORY: together(*failures)}, monotonic=lambda: 0.0)
    with pytest.raises(expected) as caught:
        await source.history(USER, limit=5)
    if isinstance(caught.value, FloodWait):
        assert caught.value.seconds == pause
    stub.sent.clear()
    if pause:
        with pytest.raises(FloodWait) as paused:
            await source.folder(7)
        assert paused.value.seconds == pause and stub.sent == []
    else:
        assert await source.folder(7)


@pytest.mark.parametrize(
    ("result", "ended"),
    [
        (reply([message(5)]), True),
        (reply([]), True),
        (part([message(5)], 1), True),
        (part([], 40), True),
        (part([message(5)], 40), False),
        (part([message(5)], 1, inexact=True), False),
        (part([message(5)], 40, offset_id_offset=39), True),
        (part([message(5)], 40, offset_id_offset=38), False),
        (part([message(5), types.MessageEmpty(4, None)], 2), True),
        (
            types.messages.ChannelMessages(
                1, 2, [message(5), types.MessageEmpty(4, None)], [], [channel()], []
            ),
            True,
        ),
    ],
)
async def test_only_the_server_proves_the_end(result: Any, ended: bool) -> None:
    search = functions.messages.SearchRequest
    source, _ = await ready({HISTORY: result, search: result})
    assert (await source.history(CHANNEL, limit=100)).ended is ended
    page = await source.search(CHANNEL, "x", since=NOW, until=NOW + 99, limit=100)
    assert page.ended is ended


async def test_unexpected_answers_are_temporary_failures() -> None:
    odd = types.messages.MessagesNotModified(1)
    source, stub = await ready(
        {
            HISTORY: odd,
            functions.messages.SearchRequest: odd,
            functions.channels.GetMessagesRequest: odd,
            functions.channels.GetChannelsRequest: types.UpdatesTooLong(),
        }
    )
    for request in (
        source.history(CHANNEL, limit=1),
        source.around(CHANNEL, 5, older=1, newer=1),
        source.search(CHANNEL, "x", since=1, until=NOW, limit=1),
        source.get(CHANNEL, [1]),
        source.chats([CHANNEL]),
    ):
        with pytest.raises(NetworkError):
            await request
    stub.answers[functions.users.GetFullUserRequest] = types.UpdatesTooLong()
    stub.answers[HISTORY] = reply([], [], [user()])
    with pytest.raises(NetworkError):
        await source.history(USER, limit=1)
    stub.answers[functions.messages.GetDialogFiltersRequest] = types.UpdatesTooLong()
    with pytest.raises(NetworkError):
        await source.folder(7)


async def test_missing_chat_info_is_requested_only_for_messages() -> None:
    channels = functions.channels.GetChannelsRequest
    source, stub = await ready(
        {HISTORY: reply([], []), channels: types.messages.Chats([channel(forum=True)])}
    )
    assert await source.history(CHANNEL, limit=5) is not None
    assert stub.count(channels) == 0
    stub.answers[HISTORY] = reply([message(5)], [])
    page = await source.history(CHANNEL, limit=5)
    assert page.chat and page.chat.forum and page.messages[0].topic_id == 1
    stub.answers[channels] = types.messages.Chats([channel(left=True)])
    with pytest.raises(PeerGone):
        await source.history(CHANNEL, limit=5)


async def test_history_looks_below_rows_it_cannot_return() -> None:
    def answer(request: Any) -> Any:
        return part([message(i) for i in range(9, 0, -1) if i < request.offset_id][:3], 9)

    source, stub = await ready({HISTORY: answer})
    # Rows 9..7 are too new, so the source looks further down.
    page = await source.history(CHANNEL, limit=3, before_id=10, until=NOW + 5)
    assert [m.id for m in page.messages] == [4] and not page.ended and len(stub.sent) == 2
    page = await source.history(CHANNEL, limit=3, before_id=1)
    assert page.messages == [] and page.ended

    stub.answers[HISTORY] = part([message(20)], 40)
    with pytest.raises(NetworkError):
        await source.history(CHANNEL, limit=3, before_id=10)


async def test_around_asks_for_both_sides_and_trims() -> None:
    source, stub = await ready({HISTORY: reply([message(i) for i in range(20, 0, -1)])})
    page = await source.around(CHANNEL, 10, older=2, newer=3)
    assert [m.id for m in page.messages] == [13, 12, 11, 10, 9, 8]
    request = stub.sent[0]
    assert (request.offset_id, request.add_offset, request.limit) == (10, -4, 6)
    page = await source.around(CHANNEL, 10, older=1, newer=0)
    assert [m.id for m in page.messages] == [10, 9]


async def test_search_covers_the_whole_window() -> None:
    search = functions.messages.SearchRequest
    source, stub = await ready({search: reply([message(3)])})
    await source.search(CHANNEL, "x", since=NOW + 2, until=NOW + 4, limit=500)
    request = stub.sent[0]
    assert request.limit == 100
    assert request.min_date < when(NOW + 2) and request.max_date >= when(NOW + 4)


async def test_get_distinguishes_deleted_from_unknown() -> None:
    by_channel = functions.channels.GetMessagesRequest
    by_id = functions.messages.GetMessagesRequest
    source, stub = await ready(
        {
            by_channel: reply([message(1), types.MessageEmpty(2, None), message(9)]),
            by_id: reply([message(1, peer=types.PeerUser(73))], [group()], [user()]),
        }
    )
    found = await source.get(CHANNEL, [1, 2, 3])
    assert found[1] and found[2] is None and set(found) == {1, 2}
    assert stub.sent[0].channel.access_hash == 707
    # Without a channel the server knows only account-wide IDs, so the owner must stay visible.
    other = (await source.get(CHAT, [1]))[1]
    assert other and other.peer == USER


# Attachments


def photo(*sizes: Any, **kw: Any) -> types.MessageMediaPhoto:
    return types.MessageMediaPhoto(
        photo=types.Photo(55, 6, b"ref", when(NOW), list(sizes), 4), **kw
    )


def document(*thumbs: Any, name: str | None = "a.bin", **kw: Any) -> types.MessageMediaDocument:
    attributes = [types.DocumentAttributeFilename(name)] if name else []
    return types.MessageMediaDocument(
        document=types.Document(
            66, 6, b"ref", when(NOW), "image/png", 3 * BLOCK, 4, attributes, thumbs=list(thumbs)
        ),
        **kw,
    )


async def media_of(media: Any) -> Any:
    return (await convert(message(5, media=media))).media


async def test_photo_variants() -> None:
    got = await media_of(
        photo(
            types.PhotoStrippedSize("i", b"x" * 50),
            types.PhotoSizeProgressive("y", 1280, 960, [100, 90_000, 40_000]),
            types.PhotoSize("m", 320, 240, 9_000),
            types.PhotoSize("x", 800, 600, 50_000),
            types.PhotoPathSize("j", b"p"),
        )
    )
    assert got.kind == "photo" and not got.ephemeral and "y" in got.fingerprint
    assert {k: v.size for k, v in got.variants.items()} == {"best": 90_000, "thumbnail": 9_000}
    assert got.variants["best"].locator.file.thumb_size == "y"
    assert "ref" not in repr(got)

    single = await media_of(photo(types.PhotoSize("m", 320, 240, 9_000)))
    assert set(single.variants) == {"best"}
    assert await media_of(photo(types.PhotoStrippedSize("i", b"x"))) is None


async def test_document_variants() -> None:
    got = await media_of(
        document(types.PhotoStrippedSize("i", b"x"), types.PhotoSize("m", 320, 240, 9_000))
    )
    assert (got.kind, got.name) == ("document", "a.bin")
    assert (got.variants["best"].size, got.variants["best"].mime) == (3 * BLOCK, "image/png")
    assert got.variants["best"].locator.file.thumb_size == ""
    assert got.variants["thumbnail"].locator.file.thumb_size == "m"
    assert set((await media_of(document(name=None))).variants) == {"best"}


async def test_view_once_media_is_ephemeral_and_others_are_not_attachments() -> None:
    once = await media_of(photo(types.PhotoSize("m", 1, 1, 1), ttl_seconds=0x7FFFFFFF))
    assert once.ephemeral
    assert (await media_of(document(ttl_seconds=5))).ephemeral
    assert await media_of(types.MessageMediaGeo(types.GeoPointEmpty())) is None
    assert await media_of(types.MessageMediaPhoto(photo=types.PhotoEmpty(1))) is None


class Blocks:
    def __init__(self, blocks: list[Any]) -> None:
        self.blocks, self.closed, self.args = blocks, False, {}
        self.file: Any = None

    def __call__(self, file: Any, **kw: Any) -> Blocks:
        self.file, self.args = file, kw
        return self

    async def __anext__(self) -> bytes:
        if not self.blocks:
            raise StopAsyncIteration
        block = self.blocks.pop(0)
        if isinstance(block, Exception):
            raise block
        if isinstance(block, Callable):  # type: ignore[arg-type]
            await block()
        return block

    async def close(self) -> None:
        self.closed = True


async def downloading(blocks: list[Any]) -> tuple[TelethonSource, Stub, Any, Blocks]:
    source, stub = await ready({HISTORY: reply([message(5, media=document())])})
    media = (await source.history(CHANNEL, limit=1)).messages[0].media
    stub.files = files = Blocks(blocks)
    return source, stub, media, files


async def test_download_resumes_and_stops_at_the_known_size() -> None:
    source, _, media, files = await downloading([b"b" * BLOCK, b"c" * BLOCK, b"extra"])
    got = [len(b) async for b in source.download(media, "best", BLOCK)]
    assert got == [BLOCK, BLOCK] and files.closed
    assert files.args == {"offset": BLOCK, "request_size": BLOCK, "dc_id": 4}
    assert files.file.file_reference == b"ref"
    assert [b async for b in source.download(media, "best", 3 * BLOCK)] == []
    with pytest.raises(ValueError):
        await anext(source.download(media, "best", 5))


@pytest.mark.parametrize(
    ("raised", "expected"),
    [
        (errors.FileReferenceExpiredError(None), FileReferenceExpired),
        (errors.FileReferenceInvalidError(None), FileReferenceExpired),
        (errors.FloodWaitError(None, 9), FloodWait),
        (ConnectionError("x"), NetworkError),
    ],
)
async def test_download_errors(raised: Exception, expected: type[SourceError]) -> None:
    source, _, media, files = await downloading([b"b" * BLOCK, raised])
    stream = source.download(media, "best", 0)
    assert len(await anext(stream)) == BLOCK
    with pytest.raises(expected):
        await anext(stream)
    assert files.closed
    if expected is FloodWait:
        with pytest.raises(FloodWait):
            await source.history(CHANNEL, limit=1)


async def test_downloads_leave_the_slots_to_text_and_close_when_cancelled() -> None:
    waiting = asyncio.Event()

    async def hang() -> None:
        waiting.set()
        await asyncio.sleep(60)

    source, _, media, files = await downloading([hang])
    source.gate = RpcGate(concurrency=1)

    async def consume() -> None:
        async for _ in source.download(media, "best", 0):
            pass

    task = asyncio.create_task(consume())
    await waiting.wait()
    async with asyncio.timeout(1):
        assert (await source.history(CHANNEL, limit=1)).messages
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert files.closed


async def test_download_works_with_the_real_iterator() -> None:
    """The public iterator must accept any aligned offset and return plain blocks."""
    data = bytes(range(256)) * (3 * BLOCK // 256)
    client = new_client(1, "0" * 32)
    client.session.set_dc(4, "127.0.0.1", 443)

    async def answer(sender: Any, request: Any, **kw: Any) -> Any:
        part = data[request.offset : request.offset + request.limit]
        return types.upload.File(types.storage.FileJpeg(), 0, part)

    client._call = answer
    source, stub, media, _ = await downloading([])
    stub.iter_download = client.iter_download  # type: ignore[method-assign]
    for start in (0, BLOCK, 2 * BLOCK):
        parts = [b async for b in source.download(media, "best", start)]
        assert b"".join(parts) == data[start:] and all(type(b) is bytes for b in parts)
