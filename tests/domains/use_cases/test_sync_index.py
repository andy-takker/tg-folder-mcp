"""Collector cycles against the synthetic Telegram."""

import asyncio
import itertools
import os
import signal
import sqlite3
import tempfile
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import replace
from pathlib import Path

import pytest

from tests.adapters.index.test_index import check_consistency
from tests.support.world import FakeSource, World, load_world, ts
from tg_folder.adapters.index.maintenance import IndexBackend, IndexWriter, diagnose
from tg_folder.adapters.storage.private_files import make_private_dir
from tg_folder.adapters.storage.profile import lock_profile, save_profile
from tg_folder.domains.entities.download import Limits
from tg_folder.domains.entities.errors import AuthLost, FloodWait, NetworkError, ToolError
from tg_folder.domains.entities.profile import Profile, Secret
from tg_folder.domains.entities.telegram import ChatInfo, Folder, Message, Peer, RawMessage
from tg_folder.domains.services.text_query import Query
from tg_folder.domains.use_cases import sync_index as sync_module
from tg_folder.domains.use_cases.sync_index import Cycle, Report
from tg_folder.presentors.cli.sync import run_sync
from tg_folder.runtime import Runtime

A, B, C = Peer("channel", 101), Peer("channel", 102), Peer("channel", 105)
DAY = 86400


class Bench:
    """One world, one profile and one index with an open writer."""

    def __init__(self, root: Path, world: World) -> None:
        self.world = world
        self.index = root / "index"
        self.profile = Profile(make_private_dir(root / "private"), "profile-1", 9001, 7)
        save_profile(self.profile, Secret(1, "hash", "session"))
        self.monotonic = 0.0
        self.source = FakeSource(world, monotonic=lambda: self.monotonic)

    async def cycle(self) -> Report:
        """A cycle of a fresh process: nothing survives except the file."""
        with IndexWriter(
            self.index, profile_id="profile-1", folder_id=7, retention_days=14, clock=self.now
        ) as writer:
            cycle = Cycle(self.source, self.profile, writer, self.now)
            try:
                await cycle.run()
            finally:
                self.report = cycle.report
                await sync_module.erase(writer)
        return cycle.report

    def now(self) -> float:
        return self.world.now

    async def rows(self, *peers: Peer) -> dict[Peer, dict[int, Message]]:
        async with IndexBackend(self.index, clock=self.now).view() as view:
            pieces = await view.recent(peers or view.scope.peers, 0, 2**37, 100_000)
        return {piece.peer: {m.id: m for m in piece.messages} for piece in pieces}

    async def ids(self, peer: Peer) -> list[int]:
        return sorted((await self.rows(peer))[peer])

    async def reasons(self, peer: Peer) -> set[str]:
        async with IndexBackend(self.index, clock=self.now).view() as view:
            [piece] = await view.recent((peer,), 0, 2**37, 1000)
        return {gap.reason for gap in piece.gaps}


@pytest.fixture
def bench(tmp_path: Path) -> Iterator[Bench]:
    bench = Bench(tmp_path, load_world())
    yield bench
    # Every scenario, including the failed ones, must leave matching tables.
    if (bench.index / "index.sqlite").exists():
        check_consistency(bench.index)


def flood_history(world: World, peer: Peer, count: int, *, step: int = 60) -> None:
    """Replace a chat with `count` messages, one per `step` seconds, IDs 1..count."""
    world.messages[peer] = {}
    for i in range(1, count + 1):
        world.put(RawMessage(peer, i, int(world.now) - (count - i + 1) * step, f"запись {i}"))


def only(world: World, *peers: Peer) -> None:
    world.set_folder(7, pinned=(), include=peers, exclude=())


# --- content --------------------------------------------------------------------------------------
async def test_first_cycle_stores_the_admitted_texts(bench: Bench) -> None:
    report = await bench.cycle()
    rows = await bench.rows()
    assert {p: sorted(r) for p, r in rows.items()} == {A: [10, 11, 12, 13], B: [11, 15, 16, 21]}
    assert rows[A][11].reply_to == 10 and rows[A][11].topic_id == 10
    assert rows[B][16].reply_to is None and rows[B][21].media is None
    assert (report.chats, report.stored, report.pending) == (2, 8, 0)
    assert bench.world.count("file") == 0


async def test_files_contain_no_excluded_or_attachment_data(bench: Bench) -> None:
    """D01, A06: messages 20-23 leave nothing but the caption of 21."""
    traces = ["EXCLUDE_", "SYNTHETIC_", "octet-stream", "image/", "2147483649", "12345", "photo"]
    traces += ["document", "thumbnail", "Соседняя папка", "Исключённый", "777000", "chat:103"]
    seen: set[str] = set()

    def scan(_name: str) -> None:
        for path in bench.index.iterdir():
            seen.add(path.name)
            data = path.read_bytes()
            assert not [t for t in traces if t.encode() in data]
            assert (2147483649).to_bytes(8, "big") not in data

    bench.world.hook = scan
    await bench.cycle()
    await bench.cycle()
    scan("end")
    assert seen == {"index.sqlite", "writer.lock"}
    assert "Приложение".encode() in (bench.index / "index.sqlite").read_bytes()


async def test_tampered_records_are_never_stored(bench: Bench) -> None:
    """A07: the API answers with a message of another chat."""
    await bench.cycle()
    foreign = RawMessage(Peer("channel", 104), 14, int(bench.world.now) - 5, "EXCLUDE_TAMPERED")

    def swap(rows: list[RawMessage]) -> list[RawMessage]:
        return [replace(foreign, id=m.id) for m in rows[:1]] + rows[1:]

    bench.world.tamper = swap
    bench.world.now += 60
    await bench.cycle()
    assert await bench.ids(A) == [10, 11, 12, 13]  # not even a deletion follows from it
    assert b"EXCLUDE_TAMPERED" not in (bench.index / "index.sqlite").read_bytes()


# --- scope ----------------------------------------------------------------------------------------
async def test_folder_changes(bench: Bench) -> None:
    """A04: added by itself, removed before anything is loaded."""
    await bench.cycle()
    bench.world.include("channel:105")
    await bench.cycle()
    assert await bench.ids(C) == [11]

    bench.world.exclude("channel:101")
    bench.world.calls.clear()
    left: list[int] = []

    def watch(name: str) -> None:
        if name in {"history", "get"}:
            left.append("идемпотентные".encode() in (bench.index / "index.sqlite").read_bytes())

    bench.world.hook = watch
    await bench.cycle()
    names = [name for name, _ in bench.world.calls]
    assert names[:3] == ["account_id", "folder", "chats"] and "history" in names
    assert left and not any(left)
    assert ("history", "channel:101") not in bench.world.calls
    assert set(await bench.rows()) == {B, C}


@pytest.mark.parametrize(
    ("change", "code"),
    [
        (lambda w: w.folders.clear(), "scope_unverified"),
        (lambda w: w.folders.update({7: Folder(8, "Рабочие обсуждения")}), "scope_unverified"),
        (lambda w: w.set_folder(7, unsupported=("groups",)), "unsupported_folder"),
        (lambda w: setattr(w, "account", 9002), "auth_required"),
        (lambda w: setattr(w, "auth_lost", True), "auth_required"),
    ],
)
async def test_confirmed_loss_erases_the_index(
    bench: Bench, change: Callable[[World], object], code: str
) -> None:
    """A02."""
    await bench.cycle()
    change(bench.world)
    with pytest.raises((ToolError, AuthLost)):
        await bench.cycle()
    with pytest.raises(ToolError) as failure:
        await bench.rows()
    assert failure.value.code == code
    assert check_consistency(bench.index) == 0
    assert "идемпотентные".encode() not in (bench.index / "index.sqlite").read_bytes()


async def test_empty_folder_is_a_success(bench: Bench) -> None:
    await bench.cycle()
    only(bench.world)
    await bench.cycle()
    assert await bench.rows() == {} and check_consistency(bench.index) == 0
    assert diagnose(bench.index, bench.world.now)["problems"] == []


async def test_network_failure_changes_nothing(bench: Bench) -> None:
    await bench.cycle()
    before = (bench.index / "index.sqlite").read_bytes()
    bench.world.offline = True
    bench.world.now += 360
    with pytest.raises(NetworkError):
        await bench.cycle()
    assert (bench.index / "index.sqlite").read_bytes() == before
    assert await bench.reasons(A) == {"stale"}
    bench.world.now += 540
    with pytest.raises(ToolError, match="index_expired"):
        await bench.rows()


@pytest.mark.parametrize("how", ["gone", "protected"])
async def test_unreadable_chat_loses_its_rows(bench: Bench, how: str) -> None:
    await bench.cycle()
    if how == "gone":
        bench.world.gone.add(A)
    else:
        bench.world.chats[A] = replace(bench.world.chats[A], noforwards=True)
    await bench.cycle()
    assert await bench.ids(A) == [] and await bench.reasons(A) == {"chat_unavailable"}
    assert check_consistency(bench.index) == 4
    bench.world.gone.clear()
    bench.world.chats[A] = ChatInfo(A, "Разработка", forum=True)
    await bench.cycle()
    assert await bench.ids(A) == [10, 11, 12, 13]


@pytest.mark.parametrize("how", ["gone", "protected"])
async def test_chat_lost_between_requests(bench: Bench, how: str) -> None:
    await bench.cycle()

    def lose(name: str) -> None:
        if name == "history":
            if how == "gone":
                bench.world.gone.add(A)
            else:
                bench.world.chats[A] = replace(bench.world.chats[A], noforwards=True)

    bench.world.hook = lose
    await bench.cycle()
    assert await bench.reasons(A) == {"chat_unavailable"} and len(await bench.ids(B)) == 4


def writer_for(bench: Bench) -> IndexWriter:
    return IndexWriter(
        bench.index, profile_id="profile-1", folder_id=7, retention_days=14, clock=bench.now
    )


async def test_revocation_during_a_page_request_wins(bench: Bench) -> None:
    """The file handler reports a loss while a page of the same chat is on its way."""
    with writer_for(bench) as writer:
        bench.world.hook = lambda name: writer.revoke(A) if name == "history" else None
        await Cycle(bench.source, bench.profile, writer, bench.now).run()
        await sync_module.erase(writer)
    assert (await bench.rows())[A] == {} and await bench.reasons(A) == {"chat_unavailable"}


@pytest.mark.parametrize("request_name", ["account_id", "folder", "chats"])
@pytest.mark.parametrize("loss", ["restrict", "revoke", "close"])
async def test_older_answers_cannot_restore_access(
    bench: Bench, monkeypatch: pytest.MonkeyPatch, request_name: str, loss: str
) -> None:
    """The loss is found by a file request after the cycle was already asked and answered."""
    await bench.cycle()
    reported = False
    with writer_for(bench) as writer:
        original = getattr(bench.source, request_name)

        async def delayed(*args: object) -> object:
            nonlocal reported
            answer = await original(*args)
            if not reported:
                reported = True
                match loss:
                    case "restrict":
                        bench.world.exclude("channel:101")
                        writer.restrict([B])
                    case "revoke":
                        bench.world.gone.add(A)
                        writer.revoke(A)
                    case "close":
                        bench.world.set_folder(7, unsupported=("groups",))
                        writer.close_index("unsupported_folder")
            return answer

        monkeypatch.setattr(bench.source, request_name, delayed)
        cycle = Cycle(bench.source, bench.profile, writer, bench.now)
        if loss == "close":
            with pytest.raises(ToolError, match="unsupported_folder"):
                await cycle.run()
            with pytest.raises(ToolError, match="unsupported_folder"):
                await bench.rows()
        else:
            await cycle.run()
            assert not (await bench.rows()).get(A) and len(await bench.ids(B)) == 4
        await sync_module.erase(writer)


@pytest.mark.parametrize("request_name", ["folder", "chats"])
async def test_a_loss_survives_a_disconnect_during_the_check(
    bench: Bench, monkeypatch: pytest.MonkeyPatch, request_name: str
) -> None:
    await bench.cycle()
    with writer_for(bench) as writer:
        original = getattr(bench.source, request_name)

        async def delayed(*args: object) -> object:
            answer = await original(*args)
            writer.close_index("auth_required")
            bench.world.offline = True
            return answer

        monkeypatch.setattr(bench.source, request_name, delayed)
        with pytest.raises(NetworkError):
            await Cycle(bench.source, bench.profile, writer, bench.now).run()
        await sync_module.erase(writer)
    with pytest.raises(ToolError, match="auth_required"):
        await bench.rows()


def lose_access(world: World, how: str) -> None:
    match how:
        case "removed":
            world.exclude("channel:101")
        case "gone":
            world.gone.add(A)
        case "protected":
            world.chats[A] = replace(world.chats[A], noforwards=True)


@pytest.mark.parametrize("how", ["removed", "gone", "protected"])
async def test_a_loss_found_by_a_blocked_cycle_is_not_forgotten(bench: Bench, how: str) -> None:
    await bench.cycle()
    lose_access(bench.world, how)
    with writer_for(bench) as writer:
        writer._db.execute("PRAGMA busy_timeout = 10")
        reader = sqlite3.connect(bench.index / "index.sqlite", isolation_level=None)

        def block(name: str) -> None:
            """A slow reader starts just before the answer that brings the loss."""
            if name == ("folder" if how == "removed" else "chats"):
                reader.execute("BEGIN")
                reader.execute("SELECT count(*) FROM meta").fetchone()

        bench.world.hook = block
        with pytest.raises(sqlite3.Error):
            await Cycle(bench.source, bench.profile, writer, bench.now).run()
        reader.close()
        bench.world.hook = None
    with pytest.raises(ToolError, match="scope_unverified"):
        await bench.rows()
    await bench.cycle()
    assert not (await bench.rows()).get(A) and len(await bench.ids(B)) == 4


@pytest.mark.parametrize("how", ["removed", "gone", "protected"])
async def test_a_denial_counts_even_in_an_outdated_answer(
    bench: Bench, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    """Another chat is lost meanwhile and the connection breaks before the check is repeated."""
    bench.world.include("channel:105")
    await bench.cycle()
    lose_access(bench.world, how)
    request_name = "folder" if how == "removed" else "chats"
    with writer_for(bench) as writer:
        original = getattr(bench.source, request_name)

        async def delayed(*args: object) -> object:
            answer = await original(*args)
            writer.revoke(C)
            bench.world.offline = True
            return answer

        monkeypatch.setattr(bench.source, request_name, delayed)
        with pytest.raises(NetworkError):
            await Cycle(bench.source, bench.profile, writer, bench.now).run()
        await sync_module.erase(writer)
    rows = await bench.rows()
    assert not rows.get(A) and not rows[C] and len(rows[B]) == 4


async def test_unchanged_checks_elsewhere_do_not_disturb_the_cycle(bench: Bench) -> None:
    with writer_for(bench) as writer:
        bench.world.hook = lambda _name: writer.restrict([A, B])
        await Cycle(bench.source, bench.profile, writer, bench.now).run()
        assert writer.revision == 0
    assert bench.world.count("folder") == 1 and len(await bench.ids(A)) == 4


async def test_a_chat_removed_during_its_first_check_is_not_added(
    bench: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The newer check elsewhere found nothing to remove, because the chat was not stored yet."""
    with writer_for(bench) as writer:
        original = bench.source.folder
        answers = 0

        async def delayed(folder_id: int) -> Folder | None:
            nonlocal answers
            answer = await original(folder_id)
            answers += 1
            if answers == 1:
                bench.world.exclude("channel:101")
                writer.restrict([B])
            else:
                assert "channel:101" not in str(await bench_scope(bench))
            return answer

        monkeypatch.setattr(bench.source, "folder", delayed)
        await Cycle(bench.source, bench.profile, writer, bench.now).run()
    assert answers == 2 and set(await bench.rows()) == {B}


async def bench_scope(bench: Bench) -> list[str]:
    try:
        return [str(peer) for peer in await bench.rows()]
    except ToolError:
        return []


async def test_everything_the_cycle_withdraws_raises_the_revision(bench: Bench) -> None:
    """A running download compares the revision before it is published."""
    await bench.cycle()

    async def raised() -> bool:
        before = writer.revision
        await Cycle(bench.source, bench.profile, writer, bench.now).run()
        return writer.revision > before

    with writer_for(bench) as writer:
        assert not await raised()
        bench.world.delete("channel:102", 15)
        assert await raised()
        bench.world.edit("channel:102", 16, noforwards=True)
        assert await raised()
        lose_access(bench.world, "gone")
        assert await raised()
        assert not await raised()  # nothing new about a chat that stays unavailable
        lose_access(bench.world, "removed")
        assert await raised()
        assert not await raised()
        bench.world.folders.clear()
        with pytest.raises(ToolError):
            await raised()
        await sync_module.erase(writer)


@pytest.mark.parametrize("fail", ["verification", "history"])
async def test_failed_attempts_with_a_wrong_clock_erase_nothing(bench: Bench, fail: str) -> None:
    only(bench.world, B)
    flood_history(bench.world, B, 200, step=3600)
    assert await run(bench) == 0
    now = bench.world.now
    bench.world.now = now + 10 * DAY
    bench.world.hook = lambda name: setattr(
        bench.world, "offline", fail == "verification" or name == "history"
    )
    assert await run(bench) == 1
    bench.world.hook, bench.world.offline = None, False
    bench.world.now = now + 60
    assert await run(bench) == 0
    assert await bench.ids(B) == list(range(1, 201)) and await bench.reasons(B) == set()


async def test_endless_revocations_do_not_hang_the_check(bench: Bench) -> None:
    with writer_for(bench) as writer:
        bench.world.hook = lambda name: writer.revoke(A) if name == "chats" else None
        with pytest.raises(ToolError, match="scope_unverified"):
            await Cycle(bench.source, bench.profile, writer, bench.now).run()


async def test_protected_private_chat_returns(bench: Bench) -> None:
    """`chats` does not know the protection of a private chat; only its pages do."""
    chats = bench.source.chats

    async def unaware(peers: list[Peer]) -> dict[Peer, ChatInfo]:
        return {p: replace(i, noforwards=False) for p, i in (await chats(peers)).items()}

    bench.source.chats = unaware  # type: ignore[assignment,method-assign]
    await bench.cycle()
    info = bench.world.chats[A]
    bench.world.chats[A] = replace(info, noforwards=True)
    for _ in range(2):
        await bench.cycle()
        assert await bench.reasons(A) == {"chat_unavailable"}
    bench.world.chats[A] = info
    await bench.cycle()
    assert await bench.ids(A) == [10, 11, 12, 13]


async def test_clock_that_ran_ahead_is_repaired(bench: Bench) -> None:
    """Nothing deleted or marked as verified in the future may stay that way unnoticed."""
    only(bench.world, B)
    flood_history(bench.world, B, 200, step=3600)
    await bench.cycle()
    now = bench.world.now
    bench.world.now = now + 10 * DAY
    await bench.cycle()
    assert check_consistency(bench.index) < 200
    bench.world.now = now + 60
    bench.world.edit("channel:102", 200, noforwards=True)
    await bench.cycle()
    assert await bench.ids(B) == list(range(1, 200)) and await bench.reasons(B) == set()


# --- history --------------------------------------------------------------------------------------
async def test_backfill_limits_and_continuation(bench: Bench) -> None:
    """500 messages of a chat per cycle, then the next cycle goes on."""
    only(bench.world, B)
    flood_history(bench.world, B, 1234)
    for expected in (500, 1000, 1234):
        report = await bench.cycle()
        assert report.received <= 500
        assert await bench.ids(B) == list(range(1234 - expected + 1, 1235))
        assert ("history_gap" in await bench.reasons(B)) == (expected != 1234)
        bench.world.now += 300
    assert bench.report.pending == 0


async def test_cycle_limit_is_shared_in_turn(bench: Bench, monkeypatch: pytest.MonkeyPatch) -> None:
    """B04: a busy chat does not hold back the others, and known messages cost nothing."""
    monkeypatch.setattr(sync_module, "CYCLE_LIMIT", 700)
    only(bench.world, A, B, C)
    for peer in (A, B, C):
        flood_history(bench.world, peer, 450)
    bench.world.calls.clear()
    report = await bench.cycle()
    assert report.received == 700
    order = [detail for name, detail in bench.world.calls if name == "history"]
    assert order == [str(p) for p in (A, B, C, A, B, C, A)]
    bench.world.now += 300
    bench.world.calls.clear()
    assert (await bench.cycle()).received == 650
    order = [detail for name, detail in bench.world.calls if name == "history"]
    assert order[3:5] == [str(B), str(C)]  # the ones that got less last time go first
    assert check_consistency(bench.index) == 1350 and bench.report.pending == 0


@pytest.mark.parametrize(("count", "size", "limit"), [(50, 12, 500), (60, 15, 500), (2, 120, 150)])
async def test_many_busy_chats_finish_their_history(
    bench: Bench, monkeypatch: pytest.MonkeyPatch, count: int, size: int, limit: int
) -> None:
    """The newest pages alone could spend the whole budget in every cycle."""
    if count > 2:
        monkeypatch.setattr(sync_module, "BATCH", 10)
    monkeypatch.setattr(sync_module, "CYCLE_LIMIT", limit)
    peers = [Peer("channel", 1000 + i) for i in range(count)]
    for peer in peers:
        bench.world.chats[peer] = ChatInfo(peer, "x")
        flood_history(bench.world, peer, size)
    only(bench.world, *peers)
    cycles = 0
    while cycles == 0 or bench.report.pending:
        assert (await bench.cycle()).received <= limit
        bench.world.now += 300
        cycles += 1
        assert cycles <= 3
    assert check_consistency(bench.index) == count * size


async def test_interrupted_backfill_resumes(bench: Bench) -> None:
    """C02: a break inside a page and a new post between pages lose and repeat nothing."""
    only(bench.world, B)
    flood_history(bench.world, B, 420)
    seen = 0

    def interfere(name: str) -> None:
        nonlocal seen
        if name != "history":
            return
        seen += 1
        if seen == 2:
            bench.world.put(RawMessage(B, 421, int(bench.world.now), "новая между страницами"))
        if seen in {3, 5}:
            raise NetworkError

    bench.world.hook = interfere
    assert (await bench.cycle()).failed == 1
    assert await bench.ids(B) == list(range(221, 421))
    assert "history_gap" in await bench.reasons(B)
    assert (await bench.cycle()).failed == 1
    assert await bench.ids(B) == list(range(221, 422))
    bench.world.hook = None
    await bench.cycle()
    assert await bench.ids(B) == list(range(1, 422)) and await bench.reasons(B) == set()


async def test_long_pause_opens_a_gap_in_the_middle(bench: Bench) -> None:
    only(bench.world, B)
    flood_history(bench.world, B, 150)
    await bench.cycle()
    for i in range(151, 501):
        bench.world.put(RawMessage(B, i, int(bench.world.now) - 500 + i, f"запись {i}"))
    calls = 0

    def stop(name: str) -> None:
        nonlocal calls
        calls += name == "history"
        if name == "history" and calls == 2:
            raise NetworkError

    bench.world.hook = stop
    await bench.cycle()
    assert await bench.ids(B) == [*range(1, 151), *range(401, 501)]
    async with IndexBackend(bench.index, clock=bench.now).view() as view:
        [piece] = await view.recent((B,), 0, 2**37, 1000)
    [gap] = piece.gaps
    assert (gap.reason, gap.since) == ("history_gap", bench.world.messages[B][401].date + 1)
    bench.world.hook = None
    await bench.cycle()
    assert await bench.ids(B) == list(range(1, 501)) and await bench.reasons(B) == set()


async def test_short_page_does_not_finish_the_history(bench: Bench) -> None:
    only(bench.world, B)
    flood_history(bench.world, B, 30)
    bench.world.tamper = lambda rows: rows[:7]
    await bench.cycle()
    assert await bench.ids(B) == list(range(1, 31)) and await bench.reasons(B) == set()


async def test_repeated_cycle_is_idempotent(bench: Bench) -> None:
    await bench.cycle()
    before = await bench.rows()
    report = await bench.cycle()
    assert await bench.rows() == before and report.deleted == 0


async def test_retention_edge_ends_the_backfill(bench: Bench) -> None:
    only(bench.world, B)
    flood_history(bench.world, B, 400, step=DAY // 10)  # 40 days
    await bench.cycle()
    assert await bench.ids(B) == list(range(261, 401)) and await bench.reasons(B) == set()
    bench.world.now += DAY
    report = await bench.cycle()
    assert report.deleted == 10 and check_consistency(bench.index) == 130


# --- changes --------------------------------------------------------------------------------------
CHANGES: list[tuple[dict[str, object], bool]] = [
    ({"text": "Исправленный текст", "edited_at": ts("2026-01-15T11:59:00Z")}, True),
    ({"noforwards": True}, False),
    ({"ttl": True}, False),
    ({"forwarded": True}, False),
    ({"text": ""}, False),
]


@pytest.mark.parametrize("old", [False, True], ids=["tail", "deep"])
@pytest.mark.parametrize(("change", "kept"), CHANGES, ids=lambda v: str(v)[:16])
async def test_edits_and_new_restrictions(
    bench: Bench, change: dict[str, object], kept: bool, old: bool
) -> None:
    """C03, both in the newest page and below it."""
    only(bench.world, B)
    flood_history(bench.world, B, 250)
    target = 5 if old else 249
    await bench.cycle()
    bench.world.edit("channel:102", target, **change)
    bench.world.now += 300
    await bench.cycle()
    rows = (await bench.rows(B))[B]
    assert len(rows) == (250 if kept else 249)
    async with IndexBackend(bench.index, clock=bench.now).view() as view:
        [stale] = await view.search((B,), Query.parse(str(target)), 0, 2**37, 5)
        [new] = await view.search((B,), Query.parse("Исправленный"), 0, 2**37, 5)
    assert target not in [m.id for m in stale.messages]
    assert [m.id for m in new.messages] == ([target] if kept else [])
    if kept:
        assert rows[target].edited_at == change["edited_at"]


@pytest.mark.parametrize("target", [5, 249])
async def test_deletion_needs_an_explicit_answer(bench: Bench, target: int) -> None:
    only(bench.world, B)
    flood_history(bench.world, B, 250)
    await bench.cycle()

    # The message is missing from pages and exact answers without being reported as deleted.
    bench.world.tamper = lambda rows: [m for m in rows if m.id != target]
    bench.world.now += 300
    await bench.cycle()
    assert target in await bench.ids(B)

    bench.world.tamper = None
    bench.world.delete("channel:102", target)
    bench.world.now += 300
    report = await bench.cycle()
    assert target not in await bench.ids(B) and report.deleted == 1


async def test_failed_check_keeps_the_message(bench: Bench) -> None:
    await bench.cycle()
    bench.world.delete("channel:102", 15)

    def fail(name: str) -> None:
        if name == "get":
            raise NetworkError

    bench.world.hook = fail
    await bench.cycle()
    assert 15 in await bench.ids(B)
    bench.world.hook = None
    await bench.cycle()
    assert await bench.ids(B) == [11, 16, 21]


async def test_cleared_chat(bench: Bench) -> None:
    await bench.cycle()
    bench.world.messages[B].clear()
    await bench.cycle()
    assert await bench.ids(B) == [] and len(await bench.ids(A)) == 4


async def test_unknown_messages_disappear_after_a_day(bench: Bench) -> None:
    """The rest is re-verified in time although one message never gets an answer."""
    only(bench.world, B)
    flood_history(bench.world, B, 350)
    await bench.cycle()
    bench.world.tamper = lambda rows: [m for m in rows if m.id != 7]
    for _ in range(25):
        bench.world.now += 3600
        await bench.cycle()
    assert await bench.ids(B) == [i for i in range(1, 351) if i != 7]
    assert "stale" in await bench.reasons(B)


async def test_overdue_messages_return_quickly_after_a_long_pause(
    bench: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    """More requests are spent only while something was not checked for half a day."""
    monkeypatch.setattr("tg_folder.adapters.index.writer.BATCH", 10)
    only(bench.world, B)
    flood_history(bench.world, B, 500)
    await bench.cycle()
    for pause, requests in ((3600, 10), (DAY, 25), (300, 15)):
        bench.world.now += pause
        bench.world.calls.clear()
        await bench.cycle()
        assert bench.world.count("get") == requests
    assert len(await bench.ids(B)) == 500


# --- failures of one chat and of the session ------------------------------------------------------
async def test_one_failing_chat_does_not_stop_the_others(bench: Bench) -> None:
    await bench.cycle()
    bench.world.failing.add(A)
    bench.world.put(RawMessage(B, 30, int(bench.world.now), "свежая запись"))
    report = await bench.cycle()
    assert report.failed == 1 and 30 in await bench.ids(B)
    assert await bench.ids(A) == [10, 11, 12, 13]


async def test_lost_connection_ends_the_cycle_early(bench: Bench) -> None:
    peers = [Peer("channel", i) for i in range(1, 26)]
    for peer in peers:
        bench.world.chats[peer] = ChatInfo(peer, "x")
    only(bench.world, *peers)
    bench.world.failing.update(peers)
    with pytest.raises(NetworkError):
        await bench.cycle()
    assert bench.world.count("history") == 3


async def test_flood_wait_ends_the_cycle_and_keeps_progress(bench: Bench) -> None:
    only(bench.world, B)
    flood_history(bench.world, B, 400)

    def flood(name: str) -> None:
        if bench.world.count("history") == 3:
            bench.world.flood = 140

    bench.world.hook = flood
    with pytest.raises(FloodWait):
        await bench.cycle()
    requests = len(bench.world.calls)
    assert await bench.ids(B) == list(range(201, 401))
    with pytest.raises(FloodWait):
        await bench.cycle()
    assert len(bench.world.calls) == requests  # nothing is sent during the pause
    bench.world.hook = None
    bench.monotonic += 141
    await bench.cycle()
    assert await bench.ids(B) == list(range(1, 401))


async def test_short_flood_waits_are_waited_out_within_a_limit(bench: Bench) -> None:
    only(bench.world, B)
    flood_history(bench.world, B, 400)
    pauses: list[float] = []

    async def sleep(seconds: float) -> None:
        pauses.append(seconds)
        bench.monotonic += seconds

    def flood(name: str) -> None:
        if name == "history" and bench.world.count("history") in floods:
            bench.world.flood = 50

    bench.world.hook = flood
    for floods, waited, stored in (({2, 4}, [50, 50], 400), (range(1000), [50, 50], 400)):
        pauses.clear()
        with IndexWriter(
            bench.index, profile_id="profile-1", folder_id=7, retention_days=14, clock=bench.now
        ) as writer:
            cycle = Cycle(bench.source, bench.profile, writer, bench.now, sleep=sleep)
            if isinstance(floods, range):  # Telegram keeps refusing: the cycle gives up
                with pytest.raises(FloodWait):
                    await cycle.run()
            else:
                await cycle.run()
        assert pauses == waited and cycle.report.waited == 100
        assert len(await bench.ids(B)) == stored


@pytest.mark.parametrize("step", ["account_id", "folder", "chats"])
async def test_flood_wait_during_the_access_check(bench: Bench, step: str) -> None:
    """The whole check starts over, so a chat that left the folder meanwhile is not loaded."""
    pauses: list[float] = []

    async def sleep(seconds: float) -> None:
        pauses.append(seconds)
        bench.monotonic += seconds
        only(bench.world, B)

    def flood(name: str) -> None:
        if name == step and not pauses:
            bench.world.flood = 6

    bench.world.hook = flood
    with IndexWriter(
        bench.index, profile_id="profile-1", folder_id=7, retention_days=14, clock=bench.now
    ) as writer:
        cycle = Cycle(bench.source, bench.profile, writer, bench.now, sleep=sleep)
        await cycle.run()
    assert pauses == [6] and cycle.report.waited == 6
    assert set(await bench.rows()) == {B}


async def test_session_lost_in_the_middle(bench: Bench) -> None:
    await bench.cycle()

    def lose(name: str) -> None:
        bench.world.auth_lost = name == "history"

    bench.world.hook = lose
    with pytest.raises(AuthLost):
        await bench.cycle()
    with pytest.raises(ToolError, match="auth_required"):
        await bench.rows()


async def test_readers_during_sync(bench: Bench) -> None:
    """C04: two readers in other threads see complete pages while the writer works."""
    only(bench.world, B)
    flood_history(bench.world, B, 480)
    bench.world.delay = 0.005
    done = threading.Event()

    async def read_all() -> list[int]:
        sizes: list[int] = []
        while not done.is_set():
            try:
                found = await bench.ids(B)
            except ToolError as exc:
                assert exc.code in {"index_unavailable", "index_expired"}
                assert not sizes  # only before the first folder check
                continue
            except KeyError:
                continue
            assert found == list(range(481 - len(found), 481))
            sizes.append(len(found))
        return sizes

    readers = [asyncio.create_task(asyncio.to_thread(asyncio.run, read_all())) for _ in range(2)]
    try:
        await bench.cycle()
    finally:
        done.set()
    for sizes in await asyncio.gather(*readers):
        assert sizes == sorted(sizes) and set(sizes) <= {0, 100, 200, 300, 400, 480}
        assert len(set(sizes)) > 1
    assert len(await bench.ids(B)) == 480


# --- the command ----------------------------------------------------------------------------------
async def run(bench: Bench, **changes: object) -> int:
    def open_source(_profile: Profile) -> FakeSource:
        bench.source = FakeSource(bench.world)
        return bench.source

    options: dict[str, object] = {
        "watch": None,
        "retention_days": 14,
        "downloads": None,
        "transfer_socket": None,
        "limits": Limits(),
        "runtime": Runtime(open_source=open_source, clock=bench.now, sync_interval=0.0),
    }
    return await run_sync(bench.profile.path, bench.index, **{**options, **changes})  # type: ignore[arg-type]


async def test_single_run(bench: Bench, capsys: pytest.CaptureFixture[str]) -> None:
    assert await run(bench) == 0
    assert bench.source.closed
    bench.world.offline = True
    assert await run(bench) == 1
    output = capsys.readouterr()
    lines = output.err.splitlines()
    assert output.out == "" and len(lines) == 2
    assert "sync ok " in lines[0] and "chats=2 " in lines[0] and "stored=8 " in lines[0]
    assert "sync failed " in lines[1] and "code=network " in lines[1]
    for secret in ("channel", "101", "Разработка", "API", "9001", "profile-1"):
        assert secret not in output.err


async def test_partial_failure_is_a_failed_run(bench: Bench) -> None:
    bench.world.failing.add(A)
    assert await run(bench) == 1
    assert len(await bench.ids(B)) == 4


async def test_session_and_index_are_locked(bench: Bench) -> None:
    with lock_profile(bench.profile.path), pytest.raises(ToolError, match="session_busy"):
        await run(bench)
    assert bench.world.calls == []
    taken: list[str] = []

    def check(_name: str) -> None:
        with pytest.raises(ToolError, match="session_busy"):
            lock_profile(bench.profile.path).acquire()
        taken.append("held")

    bench.world.hook = check
    assert await run(bench) == 0
    assert taken
    with lock_profile(bench.profile.path):
        pass


async def test_index_must_not_share_the_private_directory(bench: Bench) -> None:
    bench.index = bench.profile.path
    with pytest.raises(ToolError, match="invalid_argument"):
        await run(bench)


@pytest.mark.parametrize("number", [signal.SIGTERM, signal.SIGINT])
async def test_watch_repeats_and_stops_on_a_signal(bench: Bench, number: int) -> None:
    def later(name: str) -> None:
        if name == "account_id" and bench.world.count("account_id") == 3:
            os.kill(os.getpid(), number)

    bench.world.hook = later
    bench.world.delay = 0.001
    async with asyncio.timeout(5):
        assert await run(bench, watch=0) == 0
    assert bench.world.count("account_id") == 3 and bench.source.closed
    assert len(await bench.ids(A)) == 4


async def test_watch_waits_for_the_flood_pause(
    bench: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    pauses: list[float] = []
    real = asyncio.wait_for

    async def record(awaitable: object, timeout: float) -> object:
        pauses.append(timeout)
        if len(pauses) == 2:
            os.kill(os.getpid(), signal.SIGTERM)
            return await real(awaitable, 1)  # type: ignore[arg-type]
        return await real(awaitable, 0.001)  # type: ignore[arg-type]

    monkeypatch.setattr(sync_module.asyncio, "wait_for", record)
    bench.world.flood = 777
    assert await run(bench, watch=300) == 0
    assert pauses[0] == 777 and pauses[1] > 700


async def test_message_requests_are_spread_evenly(bench: Bench) -> None:
    """A burst made the real Telegram answer with FloodWait during the first load."""
    flood_history(bench.world, B, 350)
    times: list[float] = []

    def note(name: str) -> None:
        if name in {"history", "get"}:
            times.append(time.monotonic())

    bench.world.hook = note
    with IndexWriter(
        bench.index, profile_id="profile-1", folder_id=7, retention_days=14, clock=bench.now
    ) as writer:
        await Cycle(bench.source, bench.profile, writer, bench.now, 0.03).run()
    gaps = [later - earlier for earlier, later in itertools.pairwise(times)]
    # The schedule is fixed, so a request that starts late may shorten the next gap a little.
    assert len(gaps) >= 4 and min(gaps) > 0.015
    assert times[-1] - times[0] >= 0.03 * len(gaps) * 0.95


@pytest.mark.parametrize("flooded", [False, True])
async def test_checks_by_id_are_rare_and_run_between_other_requests(
    bench: Bench, monkeypatch: pytest.MonkeyPatch, flooded: bool
) -> None:
    """Every fourth one in half a minute cost 25 seconds of FloodWait, in every cycle."""
    monkeypatch.setattr("tg_folder.adapters.index.writer.BATCH", 1)
    peers = [Peer("channel", i) for i in range(1, 26)]
    for peer in peers:
        bench.world.chats[peer] = ChatInfo(peer, "x")
    only(bench.world, *peers)
    for peer in peers:
        flood_history(bench.world, peer, 3)
    await bench.cycle()
    bench.world.now += 3600
    times: dict[str, list[float]] = {"history": [], "get": []}

    def note(name: str) -> None:
        if name in times:
            times[name].append(time.monotonic())
        if flooded and name == "get" and len(times["get"]) == 2:
            bench.world.flood = 1

    async def sleep(seconds: float) -> None:
        bench.monotonic += seconds
        await asyncio.sleep(0.02 * 6 * 1.5)  # the slot after the refused request passes meanwhile

    bench.world.hook = note
    with writer_for(bench) as writer:
        await Cycle(bench.source, bench.profile, writer, bench.now, 0.02, sleep).run()
    gaps = [later - earlier for earlier, later in itertools.pairwise(times["get"])]
    assert len(gaps) >= 3 and min(gaps) > 0.02 * 6 * 0.8
    assert sum(moment < times["history"][-1] for moment in times["get"]) >= 3


async def test_watch_ends_when_the_account_is_lost(bench: Bench) -> None:
    bench.world.auth_lost = True
    async with asyncio.timeout(5):
        assert await run(bench, watch=300) == 1


async def test_loss_between_cycles_is_erased(bench: Bench, monkeypatch: pytest.MonkeyPatch) -> None:
    """In watch mode the file handler may revoke a chat long before the next cycle."""
    writers: list[IndexWriter] = []
    enter = IndexWriter.__enter__

    def remember(self: IndexWriter) -> IndexWriter:
        writers.append(self)
        return enter(self)

    monkeypatch.setattr(IndexWriter, "__enter__", remember)
    running = asyncio.create_task(run(bench, watch=300))
    async with asyncio.timeout(5):
        while not (writers and diagnose(bench.index, bench.world.now)["problems"] == []):
            await asyncio.sleep(0.005)
        writers[0].revoke(A)
        while diagnose(bench.index, bench.world.now)["messages_to_erase"]:
            await asyncio.sleep(0.005)
        assert not running.done()
        os.kill(os.getpid(), signal.SIGTERM)
        assert await running == 0
    assert check_consistency(bench.index) == 4


async def test_file_socket_serves_before_the_first_cycle(bench: Bench, tmp_path: Path) -> None:
    present: list[bool] = []
    # The system limits the length of socket paths, so tmp_path is too deep.
    with tempfile.TemporaryDirectory(prefix="tgf-", dir="/tmp") as short:
        socket = Path(short) / "files.sock"
        bench.world.hook = lambda _name: present.append(socket.exists())
        downloads = make_private_dir(tmp_path / "downloads")
        assert await run(bench, downloads=downloads, transfer_socket=socket) == 0
        assert present and all(present) and not socket.exists()
