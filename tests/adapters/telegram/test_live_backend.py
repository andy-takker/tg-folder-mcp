import asyncio
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from telethon import functions, types

from tests.adapters.telegram.test_source import NOW, SELF, Stub, dialog_filter, message, reply, user
from tests.support.world import FakeSource, World, load_world
from tg_folder.adapters.telegram.live_backend import LiveBackend
from tg_folder.adapters.telegram.source import TelethonSource
from tg_folder.domains.entities.errors import ToolError
from tg_folder.domains.entities.profile import Profile
from tg_folder.domains.entities.telegram import ChatInfo, Gap, Peer, RawMessage
from tg_folder.domains.interfaces.source import Page
from tg_folder.domains.services.text_query import Query

DEV, RELEASES, DOCS = Peer("channel", 101), Peer("channel", 102), Peer("channel", 105)
DAY = 86_400


class Clock:
    def __init__(self) -> None:
        self.value = 1000.0

    def __call__(self) -> float:
        return self.value


def backend(
    world: World, *, media: bool = False, monotonic: Clock | None = None, **profile: Any
) -> LiveBackend:
    monotonic = monotonic or Clock()
    fields = {"profile_id": "p", "account_id": world.account, "folder_id": 7} | profile
    return LiveBackend(
        FakeSource(world, monotonic=monotonic),
        Profile(Path("/nonexistent"), **fields),
        include_media=media,
        clock=world.clock,
        monotonic=monotonic,
    )


def crowd(world: World, count: int) -> tuple[Peer, ...]:
    """Replace the folder with `count` chats of one message each."""
    peers = tuple(Peer("channel", 1000 + i) for i in range(count))
    world.set_folder(7, pinned=(), include=peers, exclude=())
    for peer in peers:
        world.chats[peer] = ChatInfo(peer, "t")
        world.put(RawMessage(peer, 1, int(world.now) - 60, "hello API-314"))
    return peers


def window(world: World, span: int = DAY) -> tuple[int, int]:
    return int(world.now) - span, int(world.now)


async def code_of(world: World, **profile: Any) -> ToolError:
    with pytest.raises(ToolError) as caught:
        async with backend(world, **profile).view():
            pytest.fail("the view must not open")
    return caught.value


# Scope


async def test_view_reads_only_the_folder() -> None:
    world = load_world()
    async with backend(world).view() as view:
        assert view.scope.peers == (DEV, RELEASES)
        assert view.checked_at == int(world.now) and view.history_start is None
    assert [name for name, _ in world.calls] == ["account_id", "folder"]


async def test_unproven_access_closes_the_view() -> None:
    world = load_world()
    assert (await code_of(world, account_id=1)).code == "auth_required"
    assert world.count("folder") == 0
    assert (await code_of(world, folder_id=9)).code == "scope_unverified"
    world.set_folder(7, unsupported=("groups",))
    assert (await code_of(world)).code == "unsupported_folder"
    world.offline = True
    assert (await code_of(world)).code == "scope_unverified"
    world.offline, world.auth_lost = False, True
    assert (await code_of(world)).code == "auth_required"
    world.auth_lost, world.flood = False, 17
    error = await code_of(world)
    assert (error.code, error.retry_after_s) == ("rate_limited", 17)
    assert world.count("history", "search", "chats") == 0


async def test_slow_folder_check_is_not_an_open_door(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("tg_folder.adapters.telegram.live_backend.DEADLINE", 0.02)
    world = load_world()
    world.delay = 5
    assert (await code_of(world)).code == "scope_unverified"


async def test_folder_changes_apply_to_the_next_view() -> None:
    world = load_world()
    live = backend(world)
    world.include("channel:105")
    async with live.view() as view:
        assert DOCS in view.scope
    world.exclude("channel:101")
    async with live.view() as view:
        assert DEV not in view.scope


async def test_confirm_repeats_an_old_check() -> None:
    world, mono = load_world(), Clock()
    async with backend(world, monotonic=mono).view() as view:
        mono.value += 15
        await view.confirm()
        assert world.count("folder") == 1
        mono.value += 1
        world.now += 16
        await view.confirm()
        assert world.count("folder") == 2 and view.checked_at == int(world.now)
        mono.value += 16
        world.exclude("channel:101")
        with pytest.raises(ToolError) as caught:
            await view.confirm()
        assert caught.value.code == "scope_changed"
        world.offline = True
        mono.value += 16
        with pytest.raises(ToolError) as caught:
            await view.confirm()
        assert caught.value.code == "scope_unverified"


async def test_confirm_works_after_the_budget_is_spent() -> None:
    world, mono = load_world(), Clock()
    peers = crowd(world, 25)
    async with backend(world, monotonic=mono).view() as view:
        await view.recent(peers, *window(world), 5)
        mono.value += 16
        await view.confirm()


# Recent


async def test_recent_returns_admitted_messages_newest_first() -> None:
    world = load_world()
    async with backend(world).view() as view:
        dev, releases = await view.recent((DEV, RELEASES), *window(world), 12)
    assert [m.id for m in dev.messages] == [13, 12, 11, 10]
    assert [m.id for m in releases.messages] == [21, 16, 15, 11]
    assert all(m.media is None for m in releases.messages)
    assert dev.gaps == [] and dev.info and dev.as_of == int(world.now)
    assert world.count("history") == 2


async def test_attachments_appear_only_when_enabled() -> None:
    world = load_world()
    async with backend(world, media=True).view() as view:
        (part,) = await view.recent((RELEASES,), *window(world), 20)
        found = await view.context(RELEASES, 20, 0, 1)
        (matches,) = await view.search((RELEASES,), Query.parse("протоколу"), *window(world), 5)
    media = {m.id: m.media for m in part.messages if m.media}
    assert {20, 21, 22} <= media.keys()
    assert (media[20].kind, set(media[20].variants)) == ("photo", {"best", "thumbnail"})
    assert (media[21].name, media[21].variants["best"].size) == (
        "SYNTHETIC_LARGE.bin",
        2147483649,
    )
    assert found.anchor.media == media[20] and found.newer[0].media == media[21]
    assert [m.media for m in matches.messages] == [media[21]]


async def test_window_includes_only_the_lower_bound() -> None:
    world = load_world()
    since, until = (world.messages[DEV][i].date for i in (10, 12))
    everything = Query.parse("API-314")
    async with backend(world).view() as view:
        (part,) = await view.recent((DEV,), since, until, 12)
        assert [m.id for m in part.messages] == [11, 10] and part.gaps == []
        (part,) = await view.recent((DEV,), since + 1, until + 1, 12)
        assert [m.id for m in part.messages] == [12, 11]
        middle = world.messages[DEV][11].date
        (part,) = await view.search((DEV,), everything, since + 1, middle + 1, 12)
        assert [m.id for m in part.messages] == [11]
        (part,) = await view.search((DEV,), everything, since, middle, 12)
        assert [m.id for m in part.messages] == [10] and part.gaps == []


async def test_equal_timestamps_are_ordered_by_id() -> None:
    world = load_world()
    for i in (30, 32, 31):
        world.put(RawMessage(DEV, i, int(world.now) - 5, f"m{i}", topic_id=1))
    async with backend(world).view() as view:
        (part,) = await view.recent((DEV,), *window(world), 3)
    assert [m.id for m in part.messages] == [32, 31, 30]


async def test_omitted_messages_are_reported() -> None:
    world = load_world()
    now = int(world.now)
    for i in range(100, 600):
        world.put(RawMessage(DEV, i, now - 1000 + i, "noise", topic_id=1))
    async with backend(world).view() as view:
        dev, releases = await view.recent((DEV, RELEASES), now - DAY, now, 5)
        assert [m.id for m in dev.messages] == [599, 598, 597, 596, 595]
        # 594 is the newest omitted message: a call with `until = since` returns it.
        assert dev.gaps == [Gap(DEV, "limit", now - 1000 + 594 + 1)]
        assert releases.gaps == []
        assert world.count("history") == 2
        (dev,) = await view.recent((DEV,), now - DAY, now, 5)
        assert dev.gaps[0].since == now - 1000 + 594 + 1


async def test_walking_back_over_equal_timestamps_loses_nothing() -> None:
    world = load_world()
    now = int(world.now)
    world.messages[DEV] = {}
    for i in range(1, 61):
        world.put(RawMessage(DEV, i, now - 100 + i // 3, "word", topic_id=1))
    seen: set[int] = set()
    until: int | None = now
    while until is not None:
        async with backend(world).view() as view:
            (part,) = await view.recent((DEV,), now - DAY, until, 5)
        seen |= {m.id for m in part.messages}
        until = part.gaps[0].since if part.gaps else None
    assert seen == set(range(1, 61))


def shorten(live: LiveBackend, size: int) -> None:
    """The server returns fewer rows than asked, which proves nothing."""
    for name in ("history", "search"):
        plain = getattr(live.source, name)

        async def short(peer: Peer, *args: Any, _plain: Any = plain, **kw: Any) -> Any:
            page = await _plain(peer, *args, **kw)
            return Page(page.messages[:size], page.chat, page.ended and len(page.messages) <= size)

        setattr(live.source, name, short)


async def test_short_pages_are_followed_to_the_end() -> None:
    world = load_world()
    for i in range(100, 120):
        world.put(RawMessage(RELEASES, i, int(world.now) - 1000 + i, "word"))
    live = backend(world)
    shorten(live, 7)
    word = Query.parse("word")
    async with live.view() as view:
        (part,) = await view.recent((RELEASES,), *window(world), 50)
        assert len(part.messages) == 24 and part.gaps == []
        # Search can go on only by date, which works when the server matches dates closely.
        world.loose = 1
        (part,) = await view.search((RELEASES,), word, *window(world), 50)
        assert len(part.messages) == 20 and part.gaps == []
        assert len({m.id for m in part.messages}) == 20


async def test_unfinished_reading_keeps_its_messages() -> None:
    world = load_world()
    now = int(world.now)
    for i in range(100, 200):
        world.put(RawMessage(RELEASES, i, now - 1000 + i, "word"))
    live = backend(world)
    shorten(live, 3)
    async with live.view() as view:
        (part,) = await view.recent((RELEASES,), now - DAY, now, 100)
        assert [m.id for m in part.messages] == list(range(199, 157, -1))
        assert part.gaps == [Gap(RELEASES, "budget", now - 1000 + 158 + 1)]
    async with live.view() as view:
        world.hook = lambda name: world.failing.add(RELEASES) if len(world.calls) == 20 else None
        (part,) = await view.recent((RELEASES,), now - DAY, now, 100)
        assert [m.id for m in part.messages] == [199, 198, 197]
        assert part.gaps == [Gap(RELEASES, "network", now - 1000 + 197 + 1)]


async def test_candidates_are_bounded() -> None:
    world = load_world()
    now = int(world.now)
    for i in range(100, 900):
        world.put(RawMessage(DEV, i, now - 1000 + i, "noise", topic_id=1, forwarded=True))
    async with backend(world).view() as view:
        (dev,) = await view.recent((DEV,), now - DAY, now, 5)
        assert world.count("history") == 2
        assert dev.messages == [] and dev.as_of == now
        assert dev.gaps == [Gap(DEV, "limit", now - 1000 + 700 + 1)]


async def test_search_stops_when_one_second_fills_a_page() -> None:
    world = load_world()
    now = int(world.now)
    for i in range(100, 400):
        world.put(RawMessage(DEV, i, now - 50, "word words", topic_id=1, forwarded=True))
    async with backend(world).view() as view:
        (dev,) = await view.search((DEV,), Query.parse("word"), now - DAY, now, 5)
    assert dev.messages == [] and dev.gaps == [Gap(DEV, "limit", now - 49)]


async def test_empty_answer_is_a_successful_one() -> None:
    world = load_world()
    live = backend(world)

    async def nothing(*args: Any, **kw: Any) -> Page:
        return Page([], None, ended=True)

    live.source.search = nothing  # type: ignore[method-assign]
    async with live.view() as view:
        (part,) = await view.search((DEV,), Query.parse("word"), *window(world), 5)
    assert (part.messages, part.gaps, part.as_of) == ([], [], int(world.now))


async def test_protected_chat_is_unavailable_not_empty() -> None:
    world = load_world()
    world.chats[DEV] = replace(world.chats[DEV], noforwards=True)
    async with backend(world).view() as view:
        dev, releases = await view.recent((DEV, RELEASES), *window(world), 5)
        assert dev.gaps == [Gap(DEV, "chat_unavailable")] and releases.messages
        assert set(await view.titles((DEV, RELEASES))) == {RELEASES}
        with pytest.raises(ToolError) as caught:
            await view.context(DEV, 11, 1, 1)
        assert caught.value.code == "not_available"


async def test_tampered_chat_is_dropped() -> None:
    world = load_world()
    foreign = world.messages[Peer("channel", 104)][11]
    world.tamper = lambda rows: [foreign, *rows]
    async with backend(world).view() as view:
        parts = await view.recent((DEV, RELEASES), *window(world), 20)
        found = await view.context(DEV, 11, 5, 5)
    texts = [m.text for part in parts for m in part.messages]
    texts += [m.text for m in (*found.older, found.anchor, *found.newer)]
    assert texts and not any("EXCLUDE" in text for text in texts)


# Partial results


async def test_one_failing_chat_is_a_gap() -> None:
    world = load_world()
    world.failing.add(DEV)
    async with backend(world).view() as view:
        dev, releases = await view.recent((DEV, RELEASES), *window(world), 5)
        assert (dev.messages, dev.as_of, dev.gaps[0].reason) == ([], None, "network")
        assert releases.messages
        with pytest.raises(ToolError) as caught:
            await view.recent((DEV,), *window(world), 5)
        assert caught.value.code == "network"


async def test_group_of_unreadable_chats_does_not_block_the_next_group() -> None:
    world = load_world()
    world.gone |= {DEV, RELEASES}
    async with backend(world).view() as view:
        parts = await view.search((DEV, RELEASES), Query.parse("API-314"), *window(world), 5)
        assert [p.gaps[0].reason for p in parts] == ["chat_unavailable"] * 2
        assert await view.titles((DEV, RELEASES)) == {}
        world.failing.add(DEV)
        with pytest.raises(ToolError) as caught:
            await view.recent((DEV, RELEASES), *window(world), 5)
        assert caught.value.code == "network"


async def test_flood_stops_the_remaining_chats() -> None:
    world = load_world()
    peers = crowd(world, 8)
    async with backend(world).view() as view:
        seen: list[str] = []

        def third(name: str) -> None:
            seen.append(name)
            if len(seen) == 3:
                world.flood = 30

        world.hook = third
        parts = await view.recent(peers, *window(world), 5)
        reasons = [p.gaps[0].reason if p.gaps else None for p in parts]
        assert reasons == [None, None] + ["rate_limited"] * 6
        assert len(seen) == 3
        with pytest.raises(ToolError) as caught:
            await view.recent(peers, *window(world), 5)
        assert caught.value.code == "rate_limited" and caught.value.retry_after_s == 30
        assert len(seen) == 3


async def test_revoked_session_discards_everything() -> None:
    world = load_world()
    async with backend(world).view() as view:
        calls: list[str] = []

        def second(name: str) -> None:
            calls.append(name)
            world.auth_lost = len(calls) == 2

        world.hook = second
        with pytest.raises(ToolError) as caught:
            await view.recent((DEV, RELEASES), *window(world), 5)
    assert caught.value.code == "auth_required"


async def test_budget_limits_25_chats() -> None:
    world = load_world()
    peers = crowd(world, 25)
    live = backend(world)
    async with live.view() as view:
        parts = await view.recent(peers, *window(world), 5)
        assert len(parts) == 25 and len(world.calls) == 16
        assert [p.gaps[0].reason for p in parts if p.gaps] == ["budget"] * 11
        with pytest.raises(ToolError) as caught:
            await view.recent(peers[:1], *window(world), 5)
        assert caught.value.code == "timeout"
    # Every call starts with its own budget.
    async with live.view() as view:
        assert (await view.recent(peers[24:], *window(world), 5))[0].messages


async def test_deadline_keeps_finished_chats() -> None:
    world, mono = load_world(), Clock()
    async with backend(world, monotonic=mono).view() as view:
        plain = view._source.history

        async def history(peer: Peer, **kw: Any) -> Any:
            if peer == DEV:
                await asyncio.sleep(60)
            return await plain(peer, **kw)

        view._source.history = history  # type: ignore[method-assign]
        mono.value += 11.95
        dev, releases = await view.recent((DEV, RELEASES), *window(world), 5)
        assert dev.gaps[0].reason == "timeout" and releases.messages
        mono.value += 1
        with pytest.raises(ToolError) as caught:
            await view.recent((DEV,), *window(world), 5)
        assert caught.value.code == "timeout"


async def test_cancellation_stops_all_requests() -> None:
    world = load_world()
    peers = crowd(world, 8)

    async def call() -> None:
        async with backend(world).view() as view:
            world.delay = 60
            await view.recent(peers, *window(world), 5)

    before = len(asyncio.all_tasks())
    task = asyncio.create_task(call())
    while world.count("history") < 2:
        await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert world.count("history") == 2 and len(asyncio.all_tasks()) == before


# Search


async def test_search_checks_boundaries_itself() -> None:
    world = load_world()
    async with backend(world).view() as view:
        dev, releases = await view.search(
            (DEV, RELEASES), Query.parse("API-314"), *window(world), 8
        )
    assert [m.id for m in dev.messages] == [11, 10]
    assert releases.messages == [] and releases.gaps == []


async def test_exact_matches_come_before_newer_ones() -> None:
    world = load_world()
    now = int(world.now)
    texts = ["старый новый релиз", "новый релиз", "релиз новый", "релиз ещё не новый"]
    world.messages[RELEASES] = {}
    for i, text in enumerate(texts, 1):
        world.put(RawMessage(RELEASES, i, now - 100 + i, text))
    async with backend(world).view() as view:
        query = Query.parse("новый релиз")
        (part,) = await view.search((RELEASES,), query, *window(world), 3)
        assert [m.id for m in part.messages] == [2, 1, 4]
        assert part.gaps == [Gap(RELEASES, "limit", now - 100 + 3 + 1)]
        (part,) = await view.search((RELEASES,), query, *window(world), 1)
        assert [m.id for m in part.messages] == [2]
        assert part.gaps == [Gap(RELEASES, "limit", now - 100 + 4 + 1)]


async def test_private_chats_cost_two_requests_each() -> None:
    people = [types.InputPeerUser(i, i) for i in range(1, 9)]

    def answer(request: Any) -> Any:
        peer = types.PeerUser(request.peer.user_id)
        return reply([message(5, peer=peer)], [], [user(request.peer.user_id)])

    stub = Stub(
        {
            functions.messages.GetDialogFiltersRequest: types.messages.DialogFilters(
                [dialog_filter(include_peers=people)]
            ),
            functions.messages.GetHistoryRequest: answer,
        }
    )
    live = LiveBackend(
        TelethonSource(lambda: stub, account=SELF),
        Profile(Path("/nonexistent"), "p", SELF, 7),
        include_media=False,
        clock=lambda: NOW + 60,
    )
    async with live.view() as view:
        parts = await view.recent(view.scope.peers, NOW, NOW + 60, 5)
    assert [bool(p.messages) for p in parts] == [True] * 7 + [False]
    assert [g.reason for p in parts for g in p.gaps] == ["budget"]
    assert len(stub.sent) == 15


# Context


async def test_context_stays_in_the_topic() -> None:
    world = load_world()
    async with backend(world).view() as view:
        found = await view.context(DEV, 11, 3, 3)
        assert [m.id for m in found.older] == [10] and [m.id for m in found.newer] == [12]
        assert found.info.peer == DEV and found.gaps == []
        alone = await view.context(DEV, 11, 0, 0)
        assert alone.older == alone.newer == []


async def test_context_neighbours_are_nearest_first() -> None:
    world = load_world()
    for i in range(30, 40):
        world.put(RawMessage(RELEASES, i, int(world.now) - 100 + i, f"m{i}"))
    async with backend(world).view() as view:
        found = await view.context(RELEASES, 35, 2, 3)
    assert [m.id for m in found.older] == [34, 33]
    assert [m.id for m in found.newer] == [36, 37, 38]


async def test_context_widens_once_in_a_busy_forum() -> None:
    world = load_world()
    for i in range(100, 400):
        topic = 100 if i % 30 == 0 else 200
        world.put(RawMessage(DEV, i, int(world.now) - 1000 + i, f"m{i}", topic_id=topic))
    async with backend(world).view() as view:
        found = await view.context(DEV, 240, 1, 1)
        assert [m.id for m in (*found.older, *found.newer)] == [210, 270]
        assert found.gaps == []
        found = await view.context(DEV, 240, 5, 5)
        assert [g.reason for g in found.gaps] == ["limit"]
    assert world.count("around") == 4


async def test_unknown_topic_returns_the_anchor_alone() -> None:
    world = load_world()
    world.edit("channel:101", 11, topic_id=0)
    world.edit("channel:101", 12, topic_id=0)
    async with backend(world).view() as view:
        found = await view.context(DEV, 11, 3, 3)
    assert found.older == found.newer == []
    assert [g.reason for g in found.gaps] == ["history_gap"]


@pytest.mark.parametrize("message_id", [17, 18, 19, 20, 999])
async def test_context_needs_a_permitted_anchor(message_id: int) -> None:
    world = load_world()
    async with backend(world).view() as view:
        with pytest.raises(ToolError) as caught:
            await view.context(RELEASES, message_id, 3, 3)
    assert caught.value.code == "not_available"
