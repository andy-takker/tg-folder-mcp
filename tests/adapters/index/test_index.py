"""The index itself: schema, reading rules, expiry, locking, diagnostics and removal."""

import asyncio
import contextlib
import os
import random
import sqlite3
import subprocess
import sys
import threading
import time
from collections.abc import Iterator, Sequence
from pathlib import Path

import pytest

from tg_folder.adapters.index.maintenance import (
    IndexBackend,
    IndexWriter,
    diagnose,
    purge,
    read_profile_id,
)
from tg_folder.adapters.index.reader import _IndexView, _State
from tg_folder.domains.entities.errors import ToolError
from tg_folder.domains.entities.telegram import ChatInfo, Peer, PeerSlice, RawMessage
from tg_folder.domains.interfaces.source import Page
from tg_folder.domains.services.policy import scope_digest
from tg_folder.domains.services.text_query import Query

NOW = 1_768_478_400
DAY = 86400
A, B = Peer("channel", 101), Peer("chat", 5)


class Clock:
    now = float(NOW)

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def directory(tmp_path: Path) -> Path:
    return tmp_path / "index"


def open_writer(directory: Path, clock: Clock, **changes: object) -> IndexWriter:
    options = {"profile_id": "p1", "folder_id": 7, "retention_days": 14, "clock": clock}
    return IndexWriter(directory, **{**options, **changes})  # type: ignore[arg-type]


def message(peer: Peer, message_id: int, text: str = "слово", **changes: object) -> RawMessage:
    fields = {"date": NOW - 10_000 + message_id, "text": text}
    return RawMessage(peer, message_id, **{**fields, **changes})  # type: ignore[arg-type]


def fill(
    writer: IndexWriter,
    messages: Sequence[RawMessage],
    *,
    forum: bool = False,
    peers: Sequence[Peer] = (A, B),
    complete: bool = True,
    at: int = NOW,
) -> None:
    infos = {peer: ChatInfo(peer, f"Чат {peer.id}", forum=forum) for peer in peers}
    writer.apply_scope(peers, at)
    writer.apply_chats(infos, at)
    for peer in peers:
        writer.store_page(
            infos[peer], Page([m for m in messages if m.peer == peer], ended=complete), at
        )


def check_consistency(directory: Path) -> int:
    """The text index covers exactly the stored messages. Returns their number."""
    with sqlite3.connect(directory / "index.sqlite") as db:
        db.execute("INSERT INTO messages_fts(messages_fts, rank) VALUES ('integrity-check', 1)")
        [messages] = db.execute("SELECT count(*) FROM messages").fetchone()
        [indexed] = db.execute("SELECT count(*) FROM messages_fts_docsize").fetchone()
        assert db.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        assert not db.execute("PRAGMA foreign_key_check").fetchall()
        assert not db.execute("SELECT 1 FROM peers WHERE peer IS NULL").fetchone()
        secure = "SELECT v FROM messages_fts_config WHERE k = 'secure-delete'"
        assert db.execute(secure).fetchone() == (1,)
    db.close()
    assert indexed == messages
    return int(messages)


def erase_all(writer: IndexWriter) -> int:
    steps = 0
    while writer.erase_step():
        steps += 1
    return steps


async def search(
    directory: Path,
    clock: Clock,
    query: str,
    peers: tuple[Peer, ...] = (A, B),
    since: int = 0,
    until: int = NOW + 100,
    limit: int = 10,
) -> list[PeerSlice]:
    async with IndexBackend(directory, clock=clock).view() as view:
        return await view.search(peers, Query.parse(query), since, until, limit)


async def code_of(directory: Path, clock: Clock) -> str:
    with pytest.raises(ToolError) as failure:
        async with IndexBackend(directory, clock=clock).view():
            pass
    return failure.value.code


def ids(piece: PeerSlice) -> list[int]:
    return [m.id for m in piece.messages]


def reasons(piece: PeerSlice) -> dict[str, int | None]:
    return {gap.reason: gap.since for gap in piece.gaps}


# --- reading ------------------------------------------------------------------------------------
async def test_scope_and_titles_come_from_the_index(directory: Path, clock: Clock) -> None:
    with open_writer(directory, clock) as writer:
        fill(writer, [message(A, 1)])
    async with IndexBackend(directory, clock=clock).view() as view:
        assert view.scope.peers == (A, B)
        assert view.scope.digest == scope_digest("p1", 7, (B, A))
        assert view.checked_at == NOW and view.history_start == NOW - 14 * DAY
        assert {p: i.title for p, i in (await view.titles((A, B))).items()} == {
            A: "Чат 101",
            B: "Чат 5",
        }


async def test_window_and_order_with_equal_timestamps(directory: Path, clock: Clock) -> None:
    """B03: `since` is included, `until` is not, ties are ordered by numeric message ID."""
    rows = [message(A, i, "равное слово", date=NOW - 100) for i in (9, 10, 100)]
    rows += [message(A, 200, "граница слово", date=NOW - 50)]
    with open_writer(directory, clock) as writer:
        # Stored in the order 100, 10, 9; an edit must not change the order either.
        fill(writer, rows)
    for limit, expected in ((10, [100, 10, 9]), (2, [100, 10]), (1, [100])):
        async with IndexBackend(directory, clock=clock).view() as view:
            [recent] = await view.recent((A,), NOW - 100, NOW - 50, limit)
        [found] = await search(directory, clock, "слово", (A,), NOW - 100, NOW - 50, limit)
        assert ids(recent) == ids(found) == expected
        assert ("limit" in reasons(recent)) == ("limit" in reasons(found)) == (limit < 3)


async def test_ties_do_not_depend_on_insertion_order(directory: Path, clock: Clock) -> None:
    info = ChatInfo(A, "x")
    with open_writer(directory, clock) as writer:
        writer.apply_scope([A], NOW)
        writer.apply_chats({A: info}, NOW)
        for i in (5, 30, 7):
            writer.store_page(info, Page([message(A, i, "слово", date=NOW - 5)]), NOW)
    [found] = await search(directory, clock, "слово", (A,), limit=2)
    assert ids(found) == [30, 7]


async def test_search_is_literal_and_bounded_per_chat(directory: Path, clock: Clock) -> None:
    """B01, B02 and one busy chat next to a quiet one."""
    rows = [message(A, i, f"API-3140 шум {i}") for i in range(1, 700)]
    rows += [message(A, 700, "см. api-314."), message(B, 3, "!42 retry_policy РЕГРЕССИЯ API-314")]
    with open_writer(directory, clock) as writer:
        fill(writer, rows)
    a, b = await search(directory, clock, "API-314")
    assert ids(a) == [700] and ids(b) == [3]
    a, b = await search(directory, clock, "шум", limit=5)
    assert ids(a) == [699, 698, 697, 696, 695] and ids(b) == []
    # The quiet chat is still reached after the busy one is satisfied.
    a, b = await search(directory, clock, "API", limit=5)
    assert len(a.messages) == 5 and ids(b) == [3]
    for query, expected in (("!42", [3]), ("retry_policy", [3]), ("регрессия", [3]), ("!4", [])):
        assert ids((await search(directory, clock, query))[1]) == expected
    for query in ("API-314 OR шум", 'peer : "1"', "шум* NOT x", '") OR ("'):
        assert [ids(s) for s in await search(directory, clock, query)] == [[], []]


async def test_peer_number_is_not_searchable(directory: Path, clock: Clock) -> None:
    with open_writer(directory, clock) as writer:
        fill(writer, [message(A, 1, "без числа"), message(B, 1, "есть 1")])
    assert [ids(s) for s in await search(directory, clock, "1")] == [[], [1]]


async def test_false_candidates_have_a_ceiling(
    directory: Path, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("tg_folder.adapters.index.reader.MAX_CANDIDATES", 50)
    with open_writer(directory, clock) as writer:
        fill(writer, [message(A, 1, "API-314"), *(message(A, i, "API 314") for i in range(2, 99))])
    [found] = await search(directory, clock, "API-314", (A,))
    assert ids(found) == [] and reasons(found)["limit"] == message(A, 48).date + 1


async def test_long_texts_have_a_ceiling(
    directory: Path, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("tg_folder.adapters.index.reader.MAX_CHARACTERS", 10_000)
    with open_writer(directory, clock) as writer:
        fill(writer, [message(A, i, "API 314 " + "я" * 992) for i in range(1, 40)])
    [found] = await search(directory, clock, "API-314", (A,))
    assert ids(found) == [] and reasons(found) == {"limit": message(A, 29).date + 1}


async def test_context_stays_in_the_topic(directory: Path, clock: Clock) -> None:
    topics = {10: 10, 11: 10, 12: 13, 13: 10, 14: 0, 15: 10}
    with open_writer(directory, clock) as writer:
        fill(writer, [message(A, i, topic_id=t) for i, t in topics.items()], forum=True)
    async with IndexBackend(directory, clock=clock).view() as view:
        piece = await view.context(A, 11, 3, 3)
        assert [m.id for m in piece.older] == [10] and [m.id for m in piece.newer] == [13, 15]
        assert piece.gaps == []
        piece = await view.context(A, 11, 0, 1)
        assert piece.older == [] and [m.id for m in piece.newer] == [13]
        unknown = await view.context(A, 14, 3, 3)
        assert (unknown.older, unknown.newer) == ([], []) and unknown.gaps
        with pytest.raises(ToolError, match="not_available"):
            await view.context(B, 11, 3, 3)


async def test_exact_phrases_come_before_newer_matches(directory: Path, clock: Clock) -> None:
    rows = [message(A, 1, "вышел новый релиз"), message(A, 2, "новый релиз отменён")]
    rows += [message(A, i, "релиз ещё не новый") for i in range(3, 60)]
    with open_writer(directory, clock) as writer:
        fill(writer, rows)
    for limit, expected in ((1, [2]), (2, [2, 1]), (4, [2, 1, 59, 58])):
        [found] = await search(directory, clock, "новый релиз", (A,), limit=limit)
        assert ids(found) == expected
        newest_omitted = 59 if limit < 3 else 57
        assert reasons(found) == {"limit": message(A, newest_omitted).date + 1}
    [found] = await search(directory, clock, "новый релиз", (A,), limit=59)
    assert ids(found)[:3] == [2, 1, 59] and reasons(found) == {}


async def test_ranking_looks_at_a_bounded_number_of_candidates(
    directory: Path, clock: Clock
) -> None:
    rows = [message(A, 1, "новый релиз")]
    rows += [message(A, i, "релиз ещё не новый") for i in range(2, 400)]
    with open_writer(directory, clock) as writer:
        fill(writer, rows)
    [found] = await search(directory, clock, "новый релиз", (A,), limit=3)
    assert ids(found) == [399, 398, 397]
    assert reasons(found) == {"limit": message(A, 396).date + 1}


@pytest.mark.parametrize("tool", ["recent", "search"])
@pytest.mark.parametrize("limit", [1, 5, 7])
async def test_walking_back_through_the_limit_loses_nothing(
    directory: Path, clock: Clock, tool: str, limit: int
) -> None:
    rows = [message(A, i, f"запись {i}", date=NOW - 1000 + i) for i in range(1, 61)]
    with open_writer(directory, clock) as writer:
        fill(writer, rows)
    seen: list[int] = []
    until: int | None = NOW
    while until is not None:
        async with IndexBackend(directory, clock=clock).view() as view:
            if tool == "recent":
                [piece] = await view.recent((A,), 0, until, limit)
            else:
                [piece] = await view.search((A,), Query.parse("запись"), 0, until, limit)
        seen += ids(piece)
        until = reasons(piece).get("limit")
    assert seen == list(range(60, 0, -1))


async def test_stress_marks_belong_to_the_word(directory: Path, clock: Clock) -> None:
    with open_writer(directory, clock) as writer:
        fill(writer, [message(A, 1, "старый за\u0301мок"), message(A, 2, "за дверью")])
    for query, expected in (("за\u0301мок", [1]), ("за\u0301мо", [1]), ("за", [2]), ("мок", [])):
        assert ids((await search(directory, clock, query))[0]) == expected


async def test_context_reports_skipped_neighbours(directory: Path, clock: Clock) -> None:
    info = ChatInfo(A, "x")
    rows = [message(A, i) for i in range(1, 9)]
    with open_writer(directory, clock) as writer:
        fill(writer, rows, peers=[A])
        clock.now = later = NOW + DAY
        writer.apply_scope([A], later)
        writer.apply_chats({A: info}, later)
        writer.store_page(info, Page([rows[7]]), later)
        writer.store_exact(info, {m.id: m for m in rows if m.id not in (4, 8)}, later)
    async with IndexBackend(directory, clock=clock).view() as view:
        piece = await view.context(A, 5, 2, 1)
        assert [m.id for m in piece.older] == [3, 2]
        assert [gap.reason for gap in piece.gaps] == ["stale"]
        assert (await view.context(A, 6, 1, 1)).gaps == []


async def test_context_scan_is_bounded(directory: Path, clock: Clock) -> None:
    rows = [message(A, i, topic_id=1 if i in (1, 500) else 2) for i in range(1, 501)]
    with open_writer(directory, clock) as writer:
        fill(writer, rows, forum=True)
    async with IndexBackend(directory, clock=clock).view() as view:
        piece = await view.context(A, 500, 3, 3)
    assert piece.older == [] and [gap.reason for gap in piece.gaps] == ["limit"]


async def test_context_reports_only_gaps_next_to_it(directory: Path, clock: Clock) -> None:
    info = ChatInfo(A, "x")
    with open_writer(directory, clock) as writer:
        fill(writer, [message(A, i) for i in range(1, 6)], peers=[A])
        writer.store_page(info, Page([message(A, i) for i in range(50, 56)]), NOW)
    async with IndexBackend(directory, clock=clock).view() as view:
        assert (await view.context(A, 3, 1, 1)).gaps == []
        assert (await view.context(A, 53, 2, 2)).gaps == []
        for anchor in (5, 50):
            [gap] = (await view.context(A, anchor, 1, 1)).gaps
            assert (gap.reason, gap.since) == ("history_gap", message(A, 50).date + 1)


# --- freshness ----------------------------------------------------------------------------------
async def test_expiry_timeline(directory: Path, clock: Clock) -> None:
    """C01: checked at 12:10, read at 12:11, 12:16 and 12:25."""
    with open_writer(directory, clock) as writer:
        fill(writer, [message(A, 1)])
    clock.now = NOW + 60
    [piece, _] = await search(directory, clock, "слово")
    assert ids(piece) == [1] and piece.as_of == NOW and reasons(piece) == {}
    clock.now = NOW + 6 * 60
    [piece, _] = await search(directory, clock, "слово")
    assert ids(piece) == [1] and reasons(piece) == {"stale": None}
    clock.now = NOW + 15 * 60 - 1
    assert ids((await search(directory, clock, "слово"))[0]) == [1]
    clock.now = NOW + 15 * 60
    assert await code_of(directory, clock) == "index_expired"


async def test_clock_in_the_future(directory: Path, clock: Clock) -> None:
    with open_writer(directory, clock) as writer:
        fill(writer, [])
    clock.now = NOW - 60
    await search(directory, clock, "слово")
    clock.now = NOW - 61
    assert await code_of(directory, clock) == "index_unavailable"
    assert diagnose(directory, clock.now)["problems"] == ["clock"]


async def test_stale_access_hides_one_chat(directory: Path, clock: Clock) -> None:
    with open_writer(directory, clock) as writer:
        fill(writer, [message(A, 1), message(B, 1)])
        clock.now = NOW + 900
        # The folder answered, the per-chat check did not.
        writer.apply_scope([A, B], NOW + 900)
    async with IndexBackend(directory, clock=clock).view() as view:
        assert view.scope.peers == (A, B) and await view.titles((A, B)) == {}
        for piece in await view.recent((A, B), 0, NOW + 1000, 5):
            assert piece.messages == [] and reasons(piece) == {"stale": None}
            assert piece.as_of is None and piece.info is None
        with pytest.raises(ToolError, match="not_available"):
            await view.context(A, 1, 1, 1)


async def test_unverified_messages_are_hidden(directory: Path, clock: Clock) -> None:
    info = ChatInfo(A, "x")
    with open_writer(directory, clock) as writer:
        fill(writer, [message(A, 1), message(A, 2)], peers=[A])
        clock.now = later = NOW + DAY
        writer.apply_scope([A], later)
        writer.apply_chats({A: info}, later)
        writer.store_exact(info, {2: message(A, 2)}, later)
        writer.store_page(info, Page([message(A, 3)]), later)
    async with IndexBackend(directory, clock=clock).view() as view:
        [recent] = await view.recent((A,), 0, later, 5)
        [found] = await view.search((A,), Query.parse("слово"), 0, later, 5)
        assert ids(recent) == ids(found) == [3, 2]
        assert "stale" in reasons(recent) and "stale" in reasons(found)
        # Outside the requested window there is nothing to warn about.
        [window] = await view.recent((A,), message(A, 2).date, later, 5)
        assert "stale" not in reasons(window)
        with pytest.raises(ToolError, match="not_available"):
            await view.context(A, 1, 1, 1)
        assert [m.id for m in (await view.context(A, 2, 1, 1)).older] == []


async def test_retention_applies_without_cleanup(directory: Path, clock: Clock) -> None:
    edge = NOW - 14 * DAY
    with open_writer(directory, clock) as writer:
        fill(writer, [message(A, 1, date=edge - 1), message(A, 2, date=edge), message(A, 3)])
        assert check_consistency(directory) == 2
        clock.now = NOW + 1
        async with IndexBackend(directory, clock=clock).view() as view:
            [piece] = await view.recent((A,), 0, NOW, 5)
            assert ids(piece) == [3]
            with pytest.raises(ToolError, match="not_available"):
                await view.context(A, 2, 1, 1)
        writer.apply_scope([A, B], NOW + 1)
        erase_all(writer)
        assert writer.deleted == 1
    assert check_consistency(directory) == 1


async def test_history_gap_has_a_confirmed_start(directory: Path, clock: Clock) -> None:
    with open_writer(directory, clock) as writer:
        fill(writer, [message(A, 50), message(A, 51)], complete=False)
    [a, b] = await search(directory, clock, "слово")
    assert reasons(a) == {"history_gap": message(A, 50).date + 1}
    assert reasons(b) == {"history_gap": None}  # an empty page alone proves nothing
    [a, _] = await search(directory, clock, "слово", since=message(A, 51).date)
    assert reasons(a) == {}


async def test_new_and_unreadable_chats_are_marked(directory: Path, clock: Clock) -> None:
    with open_writer(directory, clock) as writer:
        writer.apply_scope([A, B], NOW)
        writer.apply_chats({A: ChatInfo(A, "x"), B: ChatInfo(B, "y", noforwards=True)}, NOW)
    a, b = await search(directory, clock, "слово")
    assert reasons(a) == {"history_gap": None} and a.as_of is None
    assert reasons(b) == {"chat_unavailable": None} and b.info is None and b.as_of is None


# --- writing ------------------------------------------------------------------------------------
async def test_longer_retention_reads_the_history_again(directory: Path, clock: Clock) -> None:
    old = message(A, 1, date=NOW - 10 * DAY)
    with open_writer(directory, clock, retention_days=7) as writer:
        fill(writer, [old, message(A, 2)], peers=[A])
        assert writer.pending() == 0
    with open_writer(directory, clock) as writer:
        writer.apply_scope([A], NOW)
        assert writer.pending() == 1
        fill(writer, [old, message(A, 2)], peers=[A])
    assert check_consistency(directory) == 2


async def test_forum_switch_discards_old_topics(directory: Path, clock: Clock) -> None:
    with open_writer(directory, clock) as writer:
        fill(writer, [message(A, 1)], peers=[A])
        writer.apply_chats({A: ChatInfo(A, "x", forum=True)}, NOW)
        assert writer.pending() == 1
        erase_all(writer)
    assert check_consistency(directory) == 0


@pytest.mark.parametrize("reason", ["scope_unverified", "unsupported_folder", "auth_required"])
async def test_closed_index_is_empty_and_can_reopen(
    directory: Path, clock: Clock, reason: str
) -> None:
    with open_writer(directory, clock) as writer:
        fill(writer, [message(A, i, "СЕКРЕТНЫЙ текст") for i in range(1, 60)])
        writer.close_index(reason)
        assert await code_of(directory, clock) == reason
        assert diagnose(directory, NOW)["problems"] == [reason]
        assert erase_all(writer) == 1  # nothing readable is left, so one step is enough
        assert check_consistency(directory) == 0
        for needle in ("СЕКРЕТНЫЙ", "секретный", "Чат 101", "channel:101"):
            assert needle.encode() not in (directory / "index.sqlite").read_bytes()
        fill(writer, [message(A, 1), message(A, 2)])
        writer.store_exact(ChatInfo(A, "x"), {1: None}, NOW)
        assert [ids(s) for s in await search(directory, clock, "слово")] == [[2], []]
    assert check_consistency(directory) == 1


async def test_removed_text_leaves_the_file(directory: Path, clock: Clock) -> None:
    with open_writer(directory, clock) as writer:
        fill(writer, [message(A, 1, "ПЕРВЫЙ"), message(A, 2, "ВТОРОЙ"), message(B, 1, "ТРЕТИЙ")])
        writer.store_exact(ChatInfo(A, "x"), {1: None, 2: message(A, 2, "НОВЫЙ")}, NOW)
        writer.revoke(B)
        erase_all(writer)
    data = (directory / "index.sqlite").read_bytes()
    assert "НОВЫЙ".encode() in data and "новый".encode() in data
    for word in ("первый", "второй", "третий"):
        assert word.encode() not in data and word.upper().encode() not in data
    assert check_consistency(directory) == 1
    async with IndexBackend(directory, clock=clock).view() as view:
        # The folder still lists the chat; only its content is gone.
        assert view.scope.peers == (A, B) and list(await view.titles((A, B))) == [A]


@pytest.mark.parametrize(
    "changes", [{"profile_id": "p2"}, {"folder_id": 8}, {"synthetic": True}], ids=str
)
def test_foreign_index_is_refused(directory: Path, clock: Clock, changes: dict) -> None:
    with open_writer(directory, clock) as writer:
        fill(writer, [message(A, 1)])
    with (
        pytest.raises(ToolError, match="index_unavailable"),
        open_writer(directory, clock, **changes),
    ):
        pass
    assert check_consistency(directory) == 1
    with open_writer(directory, clock):  # the refused owner released the lock
        pass


def test_one_writer_and_private_files(directory: Path, clock: Clock) -> None:
    with open_writer(directory, clock) as writer:
        fill(writer, [message(A, 1)])
        assert diagnose(directory, NOW)["writer_active"] is True
        with pytest.raises(ToolError, match="session_busy"), open_writer(directory, clock):
            pass
        with pytest.raises(ToolError, match="session_busy"):
            purge(directory)
        assert directory.stat().st_mode & 0o777 == 0o700
        assert {p.name: p.stat().st_mode & 0o777 for p in directory.iterdir()} == {
            "index.sqlite": 0o600,
            "writer.lock": 0o600,
        }
    assert diagnose(directory, NOW)["writer_active"] is False


def test_failed_transaction_leaves_nothing(directory: Path, clock: Clock) -> None:
    info = ChatInfo(A, "x")
    with open_writer(directory, clock) as writer:
        fill(writer, [message(A, 1)], peers=[A])
        broken = message(A, 60, author=object())
        with pytest.raises((sqlite3.Error, TypeError, AttributeError)):
            writer.store_page(info, Page([message(A, 61), broken]), NOW)
        assert writer.next_gap(A) is None
        assert check_consistency(directory) == 1
        writer.store_page(info, Page([message(A, 61)]), NOW)
        gap = writer.next_gap(A)
        assert gap and (gap.lo_id, gap.hi_id) == (1, 61)


# --- failures -----------------------------------------------------------------------------------
async def test_unusable_databases(directory: Path, clock: Clock) -> None:
    assert await code_of(directory, clock) == "index_unavailable"
    assert not directory.exists()  # a reader never creates anything
    directory.mkdir(mode=0o700)
    path = directory / "index.sqlite"
    path.touch(0o600)
    path.chmod(0o600)
    assert await code_of(directory, clock) == "index_unavailable"
    path.write_bytes(b"not a database" * 100)
    assert await code_of(directory, clock) == "index_unavailable"
    assert read_profile_id(directory) is None
    with pytest.raises(ToolError, match="index_unavailable"), open_writer(directory, clock):
        pass
    path.unlink()
    with open_writer(directory, clock) as writer:
        fill(writer, [message(A, i, "слово " * 50) for i in range(1, 100)])
    good = path.read_bytes()
    path.write_bytes(good[:4096] + b"\x55" * (len(good) - 4096))
    assert await code_of(directory, clock) == "index_unavailable"
    path.write_bytes(good)
    db = sqlite3.connect(path)
    db.execute("PRAGMA user_version = 2")
    db.close()
    assert await code_of(directory, clock) == "index_unavailable"
    assert diagnose(directory, NOW)["problems"] == ["format"]
    with pytest.raises(ToolError, match="index_unavailable"), open_writer(directory, clock):
        pass


async def test_busy_database_is_an_error_not_a_cached_answer(
    directory: Path, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("tg_folder.adapters.index.reader.BUSY_TIMEOUT", 0.05)
    with open_writer(directory, clock) as writer:
        fill(writer, [message(A, 1)])
    backend = IndexBackend(directory, clock=clock)
    async with backend.view():
        pass
    other = sqlite3.connect(directory / "index.sqlite", isolation_level=None)
    other.execute("BEGIN EXCLUSIVE")
    assert await code_of(directory, clock) == "index_unavailable"
    other.execute("ROLLBACK")
    other.close()
    async with backend.view():
        pass


CRASH = """
import os, sqlite3, sys
db = sqlite3.connect(sys.argv[1], isolation_level=None)
db.execute("PRAGMA cache_size = 1")
db.execute("PRAGMA cache_spill = 1")
db.execute("BEGIN IMMEDIATE")
db.execute("UPDATE messages SET text = text || ' ОБРЫВ'")
os._exit(9)
"""


async def test_crashed_writer_leaves_a_recoverable_index(directory: Path, clock: Clock) -> None:
    """C04: with a hot journal the reader refuses, the next writer rolls back."""
    with open_writer(directory, clock) as writer:
        fill(writer, [message(A, i, "слово " * 100) for i in range(1, 100)])
    path = directory / "index.sqlite"
    done = subprocess.run([sys.executable, "-c", CRASH, str(path)], check=False)
    assert done.returncode == 9 and (directory / "index.sqlite-journal").stat().st_size
    assert await code_of(directory, clock) == "index_unavailable"
    with open_writer(directory, clock):
        pass
    [found, _] = await search(directory, clock, "слово", limit=200)
    assert len(found.messages) == 99
    assert check_consistency(directory) == 99
    assert [ids(s) for s in await search(directory, clock, "ОБРЫВ")] == [[], []]


async def test_view_is_one_snapshot(directory: Path, clock: Clock) -> None:
    """A page committed between two reads of a call must not appear in the second one."""
    with open_writer(directory, clock) as writer:
        fill(writer, [message(A, 1)])
        writer._db.execute("PRAGMA busy_timeout = 20")
        async with (
            IndexBackend(directory, clock=clock).view() as first,
            IndexBackend(directory, clock=clock).view() as second,
        ):
            for view in (first, second, first):
                [piece] = await view.recent((A,), 0, NOW, 5)
                assert ids(piece) == [1]
                with pytest.raises(sqlite3.OperationalError):
                    writer.store_page(ChatInfo(A, "x"), Page([message(A, 2)]), NOW)
        writer.store_page(ChatInfo(A, "x"), Page([message(A, 2)]), NOW)
    [piece, _] = await search(directory, clock, "слово")
    assert ids(piece) == [2, 1]


async def test_cancellation_stops_the_query(
    directory: Path, clock: Clock, caplog: pytest.LogCaptureFixture
) -> None:
    with open_writer(directory, clock) as writer:
        fill(writer, [message(A, i) for i in range(1, 50)])
    entered = threading.Event()
    async with IndexBackend(directory, clock=clock).view() as view:

        def endless() -> None:
            entered.set()
            view._connection.execute(
                "WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n)"
                " SELECT count(*) FROM n"
            ).fetchone()

        task = asyncio.create_task(view._run(endless))
        await asyncio.to_thread(entered.wait)
        started = time.monotonic()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert time.monotonic() - started < 0.3
    assert caplog.records == []


async def test_repeated_cancellation_waits_for_the_thread(directory: Path, clock: Clock) -> None:
    """AnyIO cancels a task again at every suspension point."""
    with open_writer(directory, clock) as writer:
        fill(writer, [])
    entered, release, finished = threading.Event(), threading.Event(), threading.Event()
    view = _IndexView(directory, clock, lambda _identity: None)
    original = view._open

    def slow_open() -> _State:
        entered.set()
        release.wait(2)
        try:
            return original()
        finally:
            finished.set()

    view._open = slow_open  # type: ignore[method-assign]

    async def use() -> None:
        try:
            await view.open()
        finally:
            assert finished.is_set()
            view.close()

    task = asyncio.create_task(use())
    await asyncio.to_thread(entered.wait)
    for _ in range(5):
        task.cancel()
        await asyncio.sleep(0.002)
    assert not task.done()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    with open_writer(directory, clock) as writer:  # no transaction was left behind
        writer._db.execute("PRAGMA busy_timeout = 0")
        fill(writer, [message(A, 1)])


# --- loss of access -------------------------------------------------------------------------------
async def test_a_big_chat_is_hidden_at_once_and_erased_in_steps(
    directory: Path, clock: Clock
) -> None:
    rows = [message(A, i, f"УДАЛИТЬ уникум{i}") for i in range(1, 951)]
    with open_writer(directory, clock) as writer:
        fill(writer, [*rows, message(B, 1, "остаться")])
        writer.restrict([B])
        async with IndexBackend(directory, clock=clock).view() as view:
            assert view.scope.peers == (B,)
        assert diagnose(directory, NOW)["messages_to_erase"] == 950
        assert diagnose(directory, NOW)["messages"] == 1
        for _ in range(3):
            assert writer.erase_step()
        # The chat returns to the folder while its old copy is still being erased.
        fill(writer, [message(A, 7, "остаться"), message(B, 1, "остаться")])
        a, b = await search(directory, clock, "остаться")
        assert ids(a) == [7] and ids(b) == [1]
        assert [ids(s) for s in await search(directory, clock, "УДАЛИТЬ")] == [[], []]
    # Another process continues after a restart.
    with open_writer(directory, clock) as writer:
        assert writer.leftovers.is_set()
        assert 7 <= erase_all(writer) < 50 and not writer.leftovers.is_set()
    assert check_consistency(directory) == 2
    data = (directory / "index.sqlite").read_bytes()
    assert not [w for w in ("УДАЛИТЬ", "удалить", "уникум") if w.encode() in data]


def test_no_copy_of_an_erased_text_remains(directory: Path, clock: Clock) -> None:
    """Page splits during a newest-to-oldest backfill leave copies in unused parts of pages.

    How many depends on the build of SQLite, so only the state after the rewrite is certain.
    """
    peers = [Peer("channel", i) for i in range(1, 7)]
    infos = {peer: ChatInfo(peer, "x") for peer in peers}
    lengths = random.Random(1)
    path, word = directory / "index.sqlite", "УДАЛИТЬ".encode()

    def compacted() -> int | None:
        with contextlib.closing(sqlite3.connect(path)) as db:
            at: int | None = db.execute("SELECT vacuumed_at FROM meta").fetchone()[0]
        return at

    with open_writer(directory, clock) as writer:
        fill(writer, [], peers=peers)
        for low in range(1901, 0, -100):
            for n, peer in enumerate(peers):
                text = ("УДАЛИТЬ " if n == 2 else "оставить ") * lengths.randint(3, 40)
                rows = [
                    message(peer, i, text, date=NOW - DAY + i * 40 + n)
                    for i in range(low, low + 100)
                ]
                writer.store_page(infos[peer], Page(rows, ended=True), NOW)
        writer.revoke(peers[2])
        erase_all(writer)
        # A reader in the way postpones the rewrite.
        writer._db.execute("PRAGMA busy_timeout = 10")
        reader = sqlite3.connect(path, isolation_level=None)
        reader.execute("BEGIN")
        reader.execute("SELECT count(*) FROM meta").fetchone()
        writer.compact()
        assert compacted() is None
        reader.close()
    with open_writer(directory, clock) as writer:
        writer.compact()
        assert compacted() is not None
        assert word not in path.read_bytes()
    assert check_consistency(directory) == 10_000


def test_mass_expiry_shrinks_the_file_without_waiting(directory: Path, clock: Clock) -> None:
    """A shorter retention, or a long time offline."""
    path, word = directory / "index.sqlite", "УДАЛИТЬ".encode()
    old = [message(A, i, "УДАЛИТЬ " * 20, date=NOW - 3 * DAY + i) for i in range(1, 3001)]
    with open_writer(directory, clock) as writer:
        fill(writer, [*old, message(A, 4000, "остаться")])
        writer.compact()  # the weekly rewrite is not due soon
        size = path.stat().st_size
    with open_writer(directory, clock, retention_days=1) as writer:
        writer.apply_scope([A, B], NOW)
        for _ in range(3):
            assert writer.erase_step()
    # Another process finishes after a restart.
    with open_writer(directory, clock, retention_days=1) as writer:
        assert erase_all(writer) < 100
        writer.compact()
    assert path.stat().st_size < size / 5
    assert word not in path.read_bytes() and "удалить".encode() not in path.read_bytes()
    assert check_consistency(directory) == 1


def test_the_file_is_rewritten_weekly(directory: Path, clock: Clock) -> None:
    path = directory / "index.sqlite"
    with open_writer(directory, clock) as writer:
        fill(writer, [message(A, i, "слово " * 50) for i in range(1, 400)])
        writer.store_exact(ChatInfo(A, "x"), dict.fromkeys(range(1, 400)), NOW)
        writer.compact()
        size = path.stat().st_size
        clock.now += 7 * DAY
        writer.compact()
        assert path.stat().st_size < size / 2


@pytest.mark.parametrize("loss", ["restrict", "revoke", "close"])
async def test_unsaved_loss_suspends_the_index(directory: Path, clock: Clock, loss: str) -> None:
    """The denial must survive a busy database and a restart of the collector."""
    with open_writer(directory, clock) as writer:
        fill(writer, [message(A, 1), message(B, 1)])
        writer._db.execute("PRAGMA busy_timeout = 10")
        async with IndexBackend(directory, clock=clock).view() as view:
            match loss:
                case "restrict":
                    writer.restrict([B])
                case "revoke":
                    writer.revoke(A)
                case "close":
                    writer.close_index("auth_required")
            with pytest.raises(ToolError, match="scope_unverified"):
                await view.confirm()
        assert await code_of(directory, clock) == "scope_unverified"
        assert diagnose(directory, NOW)["problems"] == ["suspended"]
    with open_writer(directory, clock) as writer:
        writer.apply_scope([A, B], NOW)
        assert await code_of(directory, clock) == "scope_unverified"
        writer.apply_chats({p: ChatInfo(p, "x") for p in (A, B)}, NOW)
        a, b = await search(directory, clock, "слово")
        # The revoked chat may be readable again, but its old text is not.
        assert ids(a) == ([] if loss == "revoke" else [1]) and ids(b) == [1]
        erase_all(writer)
    assert check_consistency(directory) == (1 if loss == "revoke" else 2)


async def test_a_saved_closure_ends_the_suspension(directory: Path, clock: Clock) -> None:
    with open_writer(directory, clock) as writer:
        fill(writer, [message(A, 1)])
        writer._db.execute("PRAGMA busy_timeout = 10")
        async with IndexBackend(directory, clock=clock).view():
            writer.revoke(A)
        writer.close_index("unsupported_folder")
        assert await code_of(directory, clock) == "unsupported_folder"
        assert not (directory / "suspended").exists()


async def test_reader_keeps_one_identity(directory: Path, tmp_path: Path, clock: Clock) -> None:
    with open_writer(directory, clock) as writer:
        fill(writer, [message(A, 1)])
    backend = IndexBackend(directory, clock=clock)
    async with backend.view():
        pass
    for changes in ({"profile_id": "p2"}, {"folder_id": 8}):
        purge(directory)
        with open_writer(directory, clock, **changes) as writer:
            fill(writer, [message(A, 1)])
        with pytest.raises(ToolError, match="index_unavailable") as failure:
            async with backend.view():
                pass
        assert "Restart" in failure.value.hint
    purge(directory)
    with open_writer(directory, clock) as writer:
        fill(writer, [message(A, 1)])
    async with backend.view():
        pass


async def test_text_and_sockets_share_the_identity(directory: Path, clock: Clock) -> None:
    backend = IndexBackend(directory, clock=clock)
    with pytest.raises(ToolError, match="index_unavailable"):
        await backend.profile_id()  # not created yet; the failure is not remembered
    with open_writer(directory, clock) as writer:
        assert await backend.profile_id() == "p1"  # known before the first sync
        fill(writer, [message(A, 1)])
    purge(directory)
    assert await backend.profile_id() == "p1"
    with open_writer(directory, clock, profile_id="p2") as writer:
        fill(writer, [message(A, 1)])
    assert await backend.profile_id() == "p1"
    with pytest.raises(ToolError, match="index_unavailable"):
        async with backend.view():
            pass
    other = IndexBackend(directory, clock=clock)
    async with other.view():
        assert await other.profile_id() == "p2"


@pytest.mark.parametrize("problem", ["directory", "file", "link", "file link"])
async def test_reader_refuses_unsafe_paths(
    directory: Path, tmp_path: Path, clock: Clock, problem: str
) -> None:
    with open_writer(directory, clock) as writer:
        fill(writer, [message(A, 1)])
    target, path = directory, directory / "index.sqlite"
    match problem:
        case "directory":
            directory.chmod(0o750)
        case "file":
            path.chmod(0o640)
        case "link":
            target = tmp_path / "link"
            target.symlink_to(directory)
        case "file link":
            path.rename(tmp_path / "real")
            path.symlink_to(tmp_path / "real")
    assert await code_of(target, clock) == "index_unavailable"
    assert read_profile_id(target) is None


async def test_reader_works_in_a_read_only_directory(directory: Path, clock: Clock) -> None:
    with open_writer(directory, clock) as writer:
        fill(writer, [message(A, 1)])
    (directory / "index.sqlite").chmod(0o400)
    directory.chmod(0o500)
    try:
        assert ids((await search(directory, clock, "слово"))[0]) == [1]
    finally:
        directory.chmod(0o700)


# --- diagnostics and removal ----------------------------------------------------------------------
def test_diagnose_reports_numbers_only(directory: Path, clock: Clock) -> None:
    assert diagnose(directory, NOW) == {"problems": ["missing"]}
    with open_writer(directory, clock) as writer:
        assert diagnose(directory, NOW)["problems"] == ["index_expired"]
        writer.apply_scope([A, B], NOW)
        writer.apply_chats({A: ChatInfo(A, "Чат 101")}, NOW)
        assert diagnose(directory, NOW)["problems"] == ["syncing"]
        writer.store_page(ChatInfo(A, "x"), Page([message(A, 1), message(A, 2)]), NOW)
    report = diagnose(directory, NOW + 10)
    assert report["problems"] == [] and report["folder_age_s"] == report["data_age_s"] == 10
    assert report["messages"] == 2 and report["chats"] == 2 and report["chats_incomplete"] == 1
    assert not [t for t in ("Чат", "слово", "101", "p1") if t in str(report)]
    assert diagnose(directory, NOW + 900)["problems"] == ["index_expired"]
    directory.chmod(0o755)
    assert diagnose(directory, NOW)["problems"] == ["permissions"]


def test_profile_id(directory: Path, clock: Clock) -> None:
    assert read_profile_id(directory) is None
    with open_writer(directory, clock) as writer:
        assert read_profile_id(directory) == "p1"
        writer.close_index("auth_required")
        assert read_profile_id(directory) == "p1"


@pytest.fixture
def filled(directory: Path, clock: Clock) -> Iterator[Path]:
    with open_writer(directory, clock) as writer:
        fill(writer, [message(A, 1)])
    yield directory


def test_purge_removes_the_index(filled: Path) -> None:
    (filled / "index.sqlite-journal").touch()
    purge(filled)
    assert not filled.exists()


def test_purge_keeps_foreign_files(filled: Path) -> None:
    (filled / "notes.txt").write_text("mine")
    purge(filled)
    assert [p.name for p in filled.iterdir()] == ["notes.txt"]


def test_purge_removes_a_damaged_index(filled: Path) -> None:
    path = filled / "index.sqlite"
    path.write_bytes(path.read_bytes()[:3000])
    purge(filled)
    assert not filled.exists()


@pytest.mark.parametrize("kind", ["empty", "other", "link"])
def test_purge_refuses_other_directories(filled: Path, tmp_path: Path, kind: str) -> None:
    other = tmp_path / "other"
    other.mkdir(mode=0o700)
    if kind == "other":
        db = sqlite3.connect(other / "index.sqlite")
        db.execute("CREATE TABLE t(x)")
        db.close()
    elif kind == "link":
        os.symlink(filled / "index.sqlite", other / "index.sqlite")
    before = sorted(other.iterdir())
    with pytest.raises(ToolError, match="index_unavailable"):
        purge(other)
    assert sorted(other.iterdir()) == before and (filled / "index.sqlite").exists()
