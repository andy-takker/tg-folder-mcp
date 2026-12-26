import base64
import json
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from tests.support.memory_backend import MemoryBackend
from tests.support.world import FakeSource, load_world, ts
from tg_folder.adapters.index.maintenance import IndexBackend
from tg_folder.adapters.storage.profile import save_profile
from tg_folder.adapters.telegram.live_backend import LiveBackend
from tg_folder.domains.entities.arguments import (
    AttachmentsArgs,
    ChatsArgs,
    ContextArgs,
    RecentArgs,
    SearchArgs,
    WaitArgs,
    parse,
)
from tg_folder.domains.entities.download import Limits
from tg_folder.domains.entities.errors import ToolError
from tg_folder.domains.entities.profile import Profile, Secret
from tg_folder.domains.entities.telegram import (
    ChatInfo,
    Folder,
    Gap,
    Peer,
    PeerSlice,
    RawMedia,
    RawMessage,
    Variant,
)
from tg_folder.domains.interfaces.backend import IBackend
from tg_folder.domains.services.policy import attachment_view
from tg_folder.domains.use_cases.read_messages import ReadTools, _fit, dump, fits
from tg_folder.presentors.cli.sync import run_sync
from tg_folder.presentors.mcp.server import BOT_TOOLS, READ_TOOLS, TRANSFER_TOOLS
from tg_folder.runtime import Runtime

NOW = ts("2026-01-15T12:00:00Z")
MODELS = {
    "chats": ChatsArgs,
    "recent": RecentArgs,
    "search": SearchArgs,
    "context": ContextArgs,
}


async def ask(backend: MemoryBackend, tool: str, **args: Any) -> dict[str, Any]:
    tools = ReadTools(backend, backend.world.clock)
    return json.loads(await getattr(tools, tool)(parse(MODELS[tool], args)))


async def refused(backend: MemoryBackend, tool: str, **args: Any) -> ToolError:
    with pytest.raises(ToolError) as caught:
        await ask(backend, tool, **args)
    return caught.value


def keys(page: dict[str, Any]) -> list[tuple[str, str]]:
    return [(item["chat"], item["message_id"]) for item in page["items"]]


def synthetic(chats: int = 0) -> MemoryBackend:
    """A folder with channels 1001, 1002, … and no messages."""
    world = load_world()
    peers = tuple(Peer("channel", 1001 + i) for i in range(chats))
    world.folders = {7: Folder(7, "x", include=peers)}
    world.chats = {peer: ChatInfo(peer, f"Чат {peer.id}") for peer in peers}
    world.messages = {}
    return MemoryBackend(world)


def put(backend: MemoryBackend, chat: int, message_id: int, text: str, **more: Any) -> None:
    more.setdefault("date", NOW - 3600 + message_id)
    backend.world.put(RawMessage(Peer("channel", chat), message_id, text=text, **more))


async def test_search_matches_the_exact_key_only() -> None:
    page = await ask(MemoryBackend(load_world()), "search", query="API-314")
    assert keys(page) == [("channel:101", "11"), ("channel:101", "10")]
    assert page["chats"] == {"channel:101": "Разработка"}
    assert (page["engine"], page["mode"], page["partial"]) == ("telegram", "live", False)
    assert page["checked_at"] == page["data_as_of"] == "2026-01-15T12:00:00Z"
    assert page["coverage"] == {
        "chats_scanned": 2,
        "chats_available": 2,
        "since": "2026-01-01T12:00:00Z",
        "until": "2026-01-15T12:00:00Z",
        "gaps": [],
    }
    assert page["items"][0] == {
        "chat": "channel:101",
        "message_id": "11",
        "date": "2026-01-15T11:01:00Z",
        "text": "API-314. Решили повторять только идемпотентные запросы.",
        "truncated": False,
        "topic_id": "10",
        "reply_to": "10",
        "link": "https://t.me/c/101/10/11",
    }
    assert "synthetic" not in page


async def test_synthetic_data_is_marked() -> None:
    backend = MemoryBackend(load_world(), synthetic=True)
    tools = ReadTools(backend, lambda: NOW + 90 * 86_400)
    page = json.loads(await tools.recent(parse(RecentArgs, {})))
    assert page["synthetic"] is True and page["items"]


async def test_context_stays_in_the_topic_in_time_order() -> None:
    page = await ask(MemoryBackend(load_world()), "context", chat="channel:101", message_id="11")
    assert keys(page) == [("channel:101", i) for i in ("10", "11", "12")]
    assert page["next_cursor"] is None and page["partial"] is False


@pytest.mark.parametrize("chat", ["channel:104", "channel:999", "user:777000", "chat:103"])
async def test_foreign_and_unknown_chats_are_indistinguishable(chat: str) -> None:
    backend = MemoryBackend(load_world())
    errors = [
        await refused(backend, "context", chat=chat, message_id="11"),
        await refused(backend, "recent", chats=[chat]),
        await refused(backend, "search", query="API-314", chats=["channel:101", chat]),
    ]
    assert {json.dumps(e.payload()) for e in errors} == {
        json.dumps(ToolError("not_available").payload())
    }
    assert backend.requests == []


async def test_window_is_half_open_and_ties_are_ordered() -> None:
    backend = synthetic(2)
    since, until = NOW - 100, NOW - 50
    for chat in (1002, 1001):
        for number, date in [(1, since - 1), (9, since), (10, since), (11, until)]:
            put(backend, chat, number, "x", date=date)
    window = {"since": "2026-01-15T14:58:20+03:00", "until": "2026-01-15T11:59:10Z"}
    page = await ask(backend, "search", query="x", **window)
    assert keys(page) == [
        ("channel:1001", "10"),
        ("channel:1001", "9"),
        ("channel:1002", "10"),
        ("channel:1002", "9"),
    ]


@pytest.mark.parametrize(
    "window",
    [
        {"since": "2026-01-15T11:00:00Z", "until": "2026-01-15T11:00:00Z"},
        {"since": "2026-01-15T11:00:00Z", "until": "2026-01-14T11:00:00Z"},
        {"since": "2026-01-16T00:00:00Z"},
        {"since": "2025-12-01T00:00:00Z"},
        {"until": "0001-01-01T00:00:00Z"},
        {"until": "9999-12-31T23:59:59-10:00"},
    ],
)
async def test_bad_windows_are_rejected(window: dict[str, str]) -> None:
    error = await refused(MemoryBackend(load_world()), "recent", **window)
    assert error.code == "invalid_argument"


async def test_window_is_cut_to_available_history() -> None:
    backend = MemoryBackend(load_world(), history_start=ts("2026-01-15T11:05:00Z"))
    page = await ask(backend, "search", query="retry_policy")
    assert page["coverage"]["since"] == "2026-01-15T11:05:00Z"
    assert page["reasons"] == ["history_gap"] and keys(page) == [("channel:102", "15")]

    old = await ask(backend, "recent", since="2026-01-10T00:00:00Z", until="2026-01-11T00:00:00Z")
    assert old["items"] == [] and old["reasons"] == ["history_gap"] and old["partial"]
    assert old["coverage"]["since"] == old["coverage"]["until"] == "2026-01-11T00:00:00Z"
    assert old["data_as_of"] is None


async def test_recent_gives_every_active_chat_a_place_first() -> None:
    backend = synthetic(3)
    for number in range(1, 30):
        put(backend, 1001, number, "busy")
    put(backend, 1003, 1, "quiet", date=NOW - 80_000)
    page = await ask(backend, "recent", limit=3)
    assert keys(page) == [("channel:1001", "29"), ("channel:1003", "1"), ("channel:1001", "28")]
    assert page["reasons"] == ["limit"]
    assert (await ask(backend, "recent", chats=["channel:1003"]))["reasons"] == []


async def test_search_prefers_the_exact_phrase_over_newer_messages() -> None:
    backend = synthetic(1)
    put(backend, 1001, 1, "новый релиз готов")
    put(backend, 1001, 2, "релиз ещё не новый")
    page = await ask(backend, "search", query="новый релиз")
    assert [i for _, i in keys(page)] == ["1", "2"]


async def test_25_chats_are_walked_in_groups_with_a_fixed_window() -> None:
    backend = synthetic(25)
    for chat in range(1001, 1026):
        put(backend, chat, 1, "ключ API-1")
    seen, cursor, windows, pages = [], None, set(), 0
    while True:
        more = {"cursor": cursor} if cursor else {}
        page = await ask(backend, "search", query="API-1", **more)
        pages += 1
        seen += [chat for chat, _ in keys(page)]
        windows.add((page["coverage"]["since"], page["coverage"]["until"]))
        assert page["coverage"]["chats_available"] == 25
        assert ("more_chats" in page["reasons"]) is (page["next_cursor"] is not None)
        cursor = page["next_cursor"]
        backend.world.now += 30
        if cursor is None:
            break
    assert pages == 4 and len(windows) == 1
    assert seen == [f"channel:{i}" for i in range(1001, 1026)]
    assert [len(peers) for _, peers in backend.requests] == [8, 8, 8, 1]


async def test_chat_list_pages() -> None:
    backend = synthetic(5)
    backend.world.gone.add(Peer("channel", 1002))
    first = await ask(backend, "chats", limit=3)
    assert [i["chat"] for i in first["items"]] == ["channel:1001", "channel:1003"]
    assert first["reasons"] == ["chat_unavailable", "more_chats"]
    assert first["coverage"]["gaps"] == [{"chat": "channel:1002", "reason": "chat_unavailable"}]
    last = await ask(backend, "chats", limit=3, cursor=first["next_cursor"])
    assert [i["chat"] for i in last["items"]] == ["channel:1004", "channel:1005"]
    assert last["next_cursor"] is None and last["partial"] is False


async def test_empty_folder() -> None:
    backend = synthetic(0)
    for tool in ("chats", "recent"):
        page = await ask(backend, tool)
        assert page["items"] == [] and page["next_cursor"] is None
    assert backend.requests == []


async def test_scope_change_invalidates_the_cursor() -> None:
    backend = synthetic(20)
    for tool in ("chats", "recent"):
        cursor = (await ask(backend, tool, limit=8))["next_cursor"]
        backend.world.exclude("channel:1001")
        assert (await refused(backend, tool, limit=8, cursor=cursor)).code == "scope_changed"
        backend.world.include("channel:1001")


async def test_folder_change_during_a_call_returns_no_data() -> None:
    backend = synthetic(2)
    put(backend, 1001, 1, "secret")
    backend.on_confirm = lambda: backend.world.exclude("channel:1001")
    assert (await refused(backend, "recent")).code == "scope_changed"


def _pack(value: Any) -> str:
    raw = json.dumps(value, separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _unpack(cursor: str) -> list[Any]:
    return json.loads(base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)))


async def test_forged_cursors_are_rejected() -> None:
    backend = synthetic(25)
    good = (await ask(backend, "recent"))["next_cursor"]
    fields = _unpack(good)
    assert len(fields) == 6 and _pack(fields) == good

    def changed(index: int, value: Any) -> str:
        return _pack([*fields[:index], value, *fields[index + 1 :]])

    forged = [
        "!!!",
        "é",
        good + "=",
        good[:-3],
        _pack({}),
        _pack([]),
        _pack(5),
        _pack("x" * 6),
        changed(0, 2),
        changed(0, True),
        changed(1, -8),
        changed(1, 0),
        changed(1, 7),
        changed(1, 800),
        changed(1, 8.0),
        changed(1, "8"),
        changed(2, 0),
        changed(3, 10**30),
        changed(4, None),
        changed(4, "0" * 16),
        changed(5, None),
        changed(5, "channel:104"),
        base64.b64encode(b"[" * 380).decode(),
    ]
    for cursor in forged:
        assert (await refused(backend, "recent", cursor=cursor)).code == "invalid_argument", cursor
    assert (await refused(backend, "recent", cursor=changed(5, "0" * 16))).code == "scope_changed"


async def test_cursor_belongs_to_its_arguments() -> None:
    backend = synthetic(25)
    cursor = (await ask(backend, "search", query="one"))["next_cursor"]
    for tool, args in [
        ("search", {"query": "two"}),
        ("search", {"query": "one", "since": "2026-01-14T00:00:00Z"}),
        ("search", {"query": "one", "chats": ["channel:1001"]}),
        ("recent", {}),
        ("chats", {}),
    ]:
        error = await refused(backend, tool, cursor=cursor, **args)
        assert error.code == "invalid_argument"
    assert await ask(backend, "search", query="one", limit=3, cursor=cursor)


async def test_gaps_are_reported_per_chat() -> None:
    backend = synthetic(3)
    first, second, third = backend.scope().peers
    backend.gaps = {first: Gap(first, "history_gap", NOW - 60)}
    backend.unread = {second: "network", third: "network"}
    page = await ask(backend, "recent")
    assert page["reasons"] == ["history_gap", "network"] and page["partial"]
    assert page["data_as_of"] == "2026-01-15T12:00:00Z"
    assert page["coverage"]["chats_scanned"] == 1
    assert page["coverage"]["gaps"][:2] == [
        {"chat": "channel:1001", "reason": "history_gap", "since": "2026-01-15T11:59:00Z"},
        {"chat": "channel:1002", "reason": "network"},
    ]


async def test_links_and_optional_fields() -> None:
    backend = synthetic(2)
    forum, plain = backend.scope().peers
    private = Peer("user", 73)
    backend.world.include("user:73")
    backend.world.chats |= {
        forum: ChatInfo(forum, "F", forum=True, username="public_name"),
        plain: ChatInfo(plain, "P", username="bad/../name"),
        private: ChatInfo(private, "U", username="somebody"),
    }
    put(backend, 1001, 5, "a", topic_id=1)
    put(backend, 1001, 6, "a", topic_id=5)
    put(backend, 1001, 7, "a", topic_id=0)
    put(backend, 1002, 5, "a", author="Ann\x1b[31m", edited_at=NOW)
    backend.world.put(RawMessage(private, 5, NOW - 60, "a"))
    items = {(i["chat"], i["message_id"]): i for i in (await ask(backend, "recent"))["items"]}
    links = {key: item.get("link") for key, item in items.items()}
    assert links == {
        ("channel:1001", "5"): "https://t.me/public_name/5",
        ("channel:1001", "6"): "https://t.me/public_name/5/6",
        ("channel:1001", "7"): "https://t.me/public_name/7",
        ("channel:1002", "5"): "https://t.me/c/1002/5",
        ("user:73", "5"): None,
    }
    assert "topic_id" not in items["channel:1001", "7"]
    assert items["channel:1002", "5"]["author"] == "Ann[31m"
    assert items["channel:1002", "5"]["edited_at"] == "2026-01-15T12:00:00Z"
    assert "author" not in items["user:73", "5"]


async def test_attachment_metadata_hides_the_locator() -> None:
    backend = synthetic(1)
    backend.media = True
    variants = {
        "best": Variant(2**33, "image/png", {"access_hash": "PRIVATE"}),
        "thumbnail": Variant(10, "image/jpeg", None),
    }
    media = RawMedia("document", "PRIVATE", variants, name="a\u202egnp.exe\n")
    put(backend, 1001, 1, "", media=media)
    page = await ask(backend, "recent")
    assert page["items"][0]["attachment"] == {
        "type": "document",
        "name": "agnp.exe",
        "size": 2**33,
        "mime": "image/png",
        "variants": ["best", "thumbnail"],
    }
    assert "PRIVATE" not in json.dumps(page)


async def test_titles_are_cleaned() -> None:
    backend = synthetic(2)
    first, second = backend.scope().peers
    backend.world.chats[first] = ChatInfo(first, "\x1b]0;evil\x07Имя\n\u202eстрока" + "я" * 500)
    backend.world.chats[second] = ChatInfo(second, "\x00\u200e")
    put(backend, 1001, 1, "x")
    titles = [item["title"] for item in (await ask(backend, "chats"))["items"]]
    assert titles[0].startswith("]0;evilИмя строка") and len(titles[0]) == 128
    assert titles[1] == "channel:1002"
    assert (await ask(backend, "recent"))["chats"] == {"channel:1001": titles[0]}


async def test_excerpt_surrounds_the_match() -> None:
    backend = synthetic(1)
    put(backend, 1001, 1, "до " * 300 + "API-314 здесь" + " после" * 300)
    item = (await ask(backend, "search", query="API-314"))["items"][0]
    assert "API-314" in item["text"] and len(item["text"]) <= 240 and item["truncated"]


async def test_trimmed_context_keeps_the_anchor_and_nearest_neighbours() -> None:
    backend = synthetic(1)
    for number in range(1, 12):
        put(backend, 1001, number, f"{number} " + '"\\😀' * 500)
    page = await ask(backend, "context", chat="channel:1001", message_id="6", before=5, after=5)
    ids = [int(i) for _, i in keys(page)]
    assert page["reasons"] == ["budget"] and page["partial"]
    assert 6 in ids and 1 < len(ids) < 11
    assert ids == list(range(ids[0], ids[-1] + 1))
    assert abs((6 - ids[0]) - (ids[-1] - 6)) <= 1


async def test_trimmed_chat_list_continues_without_loss() -> None:
    backend = synthetic(50)
    for peer in backend.scope().peers:
        backend.world.chats[peer] = ChatInfo(peer, '"\\😀' * 42)
    seen, cursor, trimmed = [], None, False
    while True:
        more = {"cursor": cursor} if cursor else {}
        page = await ask(backend, "chats", limit=50, **more)
        seen += [item["chat"] for item in page["items"]]
        trimmed |= "budget" in page["reasons"]
        cursor = page["next_cursor"]
        if cursor is None:
            break
    assert trimmed and seen == [f"channel:{i}" for i in range(1001, 1051)]


@pytest.mark.parametrize("tool", ["recent", "search"])
async def test_walking_back_through_one_chat_loses_nothing(tool: str) -> None:
    backend = synthetic(2)
    for number in range(1, 61):
        put(backend, 1001, number, "слово", date=NOW - 1000 + number // 2)
    put(backend, 1002, 1, "слово", date=NOW - 5000)
    args: dict[str, Any] = {"chats": ["channel:1001"], "limit": 5}
    if tool == "search":
        args["query"] = "слово"
    seen: set[str] = set()
    for _ in range(60):
        page = await ask(backend, tool, **args)
        seen |= {number for _, number in keys(page)}
        gaps = page["coverage"]["gaps"]
        if not gaps:
            break
        [gap] = gaps
        assert gap["reason"] == "limit" and page["reasons"] == ["limit"]
        args["until"] = gap["since"]
    assert seen == {str(number) for number in range(1, 61)}


async def test_hidden_messages_of_every_chat_are_marked() -> None:
    backend = synthetic(3)
    for chat in (1001, 1002):
        for number in range(1, 4):
            put(backend, chat, number, "x", date=NOW - 100 + chat - 1000 + 10 * number)
    put(backend, 1003, 1, "x", date=NOW - 1)
    page = await ask(backend, "recent", limit=4)
    assert [i for _, i in keys(page)] == ["1", "3", "3", "2"]
    assert page["coverage"]["gaps"] == [
        {"chat": "channel:1001", "reason": "limit", "since": "2026-01-15T11:58:42Z"},
        {"chat": "channel:1002", "reason": "limit", "since": "2026-01-15T11:58:33Z"},
    ]


async def test_messages_dropped_by_the_budget_leave_a_gap() -> None:
    backend = synthetic(1)
    for number in range(1, 21):
        put(backend, 1001, number, '"\\😀' * 200, author="😀" * 120)
    page = await ask(backend, "recent", limit=20)
    shown = [int(number) for _, number in keys(page)]
    assert "budget" in page["reasons"] and shown == list(range(20, 20 - len(shown), -1))
    [gap] = page["coverage"]["gaps"]
    assert ts(gap["since"]) == NOW - 3600 + shown[-1]


async def test_unknown_load_time_of_one_chat_makes_the_group_unknown() -> None:
    backend = synthetic(2)
    first = backend.scope().peers[0]
    backend.never_loaded = {first}
    backend.gaps = {first: Gap(first, "history_gap")}
    page = await ask(backend, "recent")
    assert page["data_as_of"] is None and page["coverage"]["chats_scanned"] == 1


async def test_empty_answer_without_chat_info_counts_as_scanned() -> None:
    backend = synthetic(1)
    [peer] = backend.scope().peers
    empty = PeerSlice(peer, [], NOW, [Gap(peer, "history_gap")])
    backend.answer = [empty]
    page = await ask(backend, "recent")
    assert page["coverage"]["chats_scanned"] == 1
    assert page["data_as_of"] == "2026-01-15T12:00:00Z"


@pytest.mark.parametrize(
    ("before_edge", "length", "clipped"),
    [
        (60, 60, True),
        (120, 60, True),
        (30, 60, True),
        (300, 14 * 86_400, False),
        (301, 14 * 86_400, True),
        (86, 86_400, False),
        (87, 86_400, True),
    ],
)
async def test_small_clipping_is_relative_to_the_window(
    before_edge: int, length: int, clipped: bool
) -> None:
    backend = MemoryBackend(load_world(), history_start=NOW - 20 * 86_400)
    since = NOW - 20 * 86_400 - before_edge
    window = {
        "since": datetime.fromtimestamp(since, UTC).isoformat(),
        "until": datetime.fromtimestamp(since + length, UTC).isoformat(),
    }
    page = await ask(backend, "recent", **window)
    assert ("history_gap" in page["reasons"]) is clipped is page["partial"]


async def test_chat_list_knows_the_state_of_a_local_store() -> None:
    backend = synthetic(4)
    backend.mode, backend.history_start = "indexed", NOW - 14 * 86_400
    first, second, third, fourth = backend.scope().peers
    backend.gaps = {first: Gap(first, "history_gap", NOW - 60), second: Gap(second, "stale")}
    backend.unread = {third: "stale", fourth: "chat_unavailable"}
    for number in (1, 2):
        put(backend, 1001, number, "x")
    page = await ask(backend, "chats")
    assert [item["chat"] for item in page["items"]] == ["channel:1001", "channel:1002"]
    assert page["reasons"] == ["history_gap", "stale", "chat_unavailable"]
    assert [gap["chat"] for gap in page["coverage"]["gaps"]] == [
        f"channel:{number}" for number in (1001, 1002, 1003, 1004)
    ]


@pytest.mark.parametrize("mime", ["text/html; \n<b>", "x", "", None, "a/" + "b" * 200])
def test_unsafe_mime_is_omitted(mime: str | None) -> None:
    view = attachment_view(RawMedia("document", "f", {"best": Variant(1, mime, None)}))
    assert view == {"type": "document", "size": 1, "variants": ["best"]}


async def test_every_value_has_its_own_line() -> None:
    """OMP cuts lines of a tool result after 768 bytes."""
    backend = synthetic(8)
    for chat in range(1001, 1009):
        backend.world.chats[Peer("channel", chat)] = ChatInfo(Peer("channel", chat), "Ж" * 128)
        put(backend, chat, 1, "я" * 240, author="Ю" * 120)
    text = await ReadTools(backend, backend.world.clock).recent(parse(RecentArgs, {}))
    assert max(len(line.encode()) for line in text.split("\n")) < 768
    assert len(json.loads(text)["items"]) == 8


@pytest.mark.parametrize("count", [0, 1, 2, 5, 20, 400])
def test_fit_returns_the_longest_prefix(count: int) -> None:
    entries = ["😀" * 100] * count

    def build(size: int) -> dict[str, Any]:
        return {"items": entries[:size]}

    size = len(json.loads(_fit(build, count))["items"])
    assert size == max(n for n in range(count + 1) if fits(dump(build(n))))


@pytest.mark.parametrize(
    ("text", "moment"),
    [
        ("2026-01-15T12:00:00Z", NOW),
        ("2026-01-15t12:00:00z", NOW),
        ("2026-01-15T15:00:00+03:00", NOW),
        ("2026-01-15T12:00:00.000000000Z", NOW),
        ("2026-01-15T12:00:00.000000001Z", NOW + 1),
        ("2026-01-15T12:00:00.5Z", NOW + 1),
        ("1969-12-31T23:59:58.5Z", -1),
    ],
)
def test_moments(text: str, moment: int) -> None:
    assert parse(RecentArgs, {"since": text}).since == moment


@pytest.mark.parametrize(
    "text",
    ["2026-01-15", "2026-01-15T12:00:00", "2026-01-15 12:00:00Z", "2026-13-01T00:00:00Z", "٢026"],
)
def test_bad_moments(text: str) -> None:
    with pytest.raises(ToolError):
        parse(RecentArgs, {"since": text})


ALL_TOOLS = READ_TOOLS + TRANSFER_TOOLS + BOT_TOOLS
TOOL_NAMES: dict[Any, str] = {
    ChatsArgs: "tg_chats",
    RecentArgs: "tg_recent",
    SearchArgs: "tg_search",
    ContextArgs: "tg_context",
    AttachmentsArgs: "tg_attachments",
    WaitArgs: "tg_wait",
}
CHAT = {"chat": "channel:1"}
MESSAGE = {**CHAT, "message_id": "1"}


@pytest.mark.parametrize(
    ("model", "required", "name", "default", "low", "high"),
    [
        (ChatsArgs, {}, "limit", 25, 1, 50),
        (RecentArgs, {}, "limit", 12, 1, 20),
        (SearchArgs, {"query": "x"}, "limit", 8, 1, 20),
        (ContextArgs, MESSAGE, "before", 3, 0, 5),
        (ContextArgs, MESSAGE, "after", 3, 0, 5),
        (AttachmentsArgs, CHAT, "limit", 5, 1, 10),
        (WaitArgs, {"request_id": "a" * 32}, "wait_s", 40, 0, 1800),
    ],
)
def test_documented_limits(
    model: Any, required: dict[str, Any], name: str, default: int, low: int, high: int
) -> None:
    assert getattr(parse(model, required), name) == default
    for value in (low, high):
        assert getattr(parse(model, {**required, name: value}), name) == value
    for value in (low - 1, high + 1):
        with pytest.raises(ToolError):
            parse(model, {**required, name: value})
    [tool] = [t for t in ALL_TOOLS if t.name == TOOL_NAMES[model]]
    schema = tool.input_schema["properties"][name]
    assert (schema["default"], schema["minimum"], schema["maximum"]) == (default, low, high)


async def test_documented_windows_and_text_sizes() -> None:
    backend = synthetic(1)
    put(backend, 1001, 1, "слово " * 400)
    recent = await ask(backend, "recent")
    found = await ask(backend, "search", query="слово")
    assert recent["coverage"]["since"] == "2026-01-14T12:00:00Z"
    assert found["coverage"]["since"] == "2026-01-01T12:00:00Z"
    longest = {"since": "2025-12-15T12:00:00Z"}
    assert await ask(backend, "recent", **longest)
    longer = {"since": "2025-12-15T11:59:59Z"}
    assert (await refused(backend, "recent", **longer)).code == "invalid_argument"
    around = await ask(backend, "context", chat="channel:1001", message_id="1")
    assert 230 <= len(recent["items"][0]["text"]) <= 240
    assert 1190 <= len(around["items"][0]["text"]) <= 1200


type Factory = Callable[[MemoryBackend], Awaitable[IBackend]]


@pytest.fixture(params=["live", "indexed"])
def real(request: pytest.FixtureRequest, tmp_path: Path) -> Factory:
    """The same synthetic messages behind a real backend."""

    async def create(memory: MemoryBackend) -> IBackend:
        world = memory.world
        directory = tmp_path / "private"
        directory.mkdir(mode=0o700)
        profile = Profile(directory, "p", world.account, 7)
        if request.param == "live":
            return LiveBackend(FakeSource(world), profile, include_media=False, clock=world.clock)
        save_profile(profile, Secret(1, "h", "s"))
        status = await run_sync(
            directory,
            tmp_path / "index",
            watch=None,
            retention_days=14,
            downloads=None,
            transfer_socket=None,
            limits=Limits(),
            runtime=Runtime(lambda _: FakeSource(world), world.clock, sync_interval=0.0),
        )
        assert status == 0
        return IndexBackend(tmp_path / "index", clock=world.clock)

    return create


async def walk(backend: IBackend, limit: int) -> tuple[list[str], set[str]]:
    """Follow the tool description. Returns the first page and everything seen."""
    tools = ReadTools(backend, lambda: NOW)
    args: dict[str, Any] = {"query": "релиз", "chats": ["channel:1001"], "limit": limit}
    first: list[str] = []
    seen: set[str] = set()
    for _ in range(12):
        page = json.loads(await tools.search(parse(SearchArgs, args)))
        numbers = [number for _, number in keys(page)]
        first = first or numbers
        seen |= set(numbers)
        gaps = [gap for gap in page["coverage"]["gaps"] if gap["reason"] == "limit"]
        if not gaps:
            return first, seen
        if "since" in gaps[0]:
            args["until"] = gaps[0]["since"]
        else:
            args["limit"] = 20
    raise AssertionError("the walk does not end")


async def test_walk_reaches_newer_inexact_matches(real: Factory) -> None:
    memory = synthetic(1)
    for number in range(1, 15):
        put(memory, 1001, number, "релиз" if number <= 8 else "релизы")
    first, seen = await walk(await real(memory), 8)
    assert first == [str(number) for number in range(8, 0, -1)]
    assert seen == {str(number) for number in range(1, 15)}


async def test_walk_passes_a_crowded_second(real: Factory) -> None:
    memory = synthetic(1)
    for number in range(1, 12):
        crowded = 3 <= number <= 9
        put(memory, 1001, number, "релиз", date=NOW - 500 + (5 if crowded else number))
    _, seen = await walk(await real(memory), 5)
    assert seen == {str(number) for number in range(1, 12)}


async def test_explicit_until_orders_by_date_only() -> None:
    backend = synthetic(1)
    put(backend, 1001, 1, "новый релиз")
    put(backend, 1001, 2, "релиз ещё не новый")
    page = await ask(backend, "search", query="новый релиз", until="2026-01-15T12:00:00Z")
    assert [number for _, number in keys(page)] == ["2", "1"]
