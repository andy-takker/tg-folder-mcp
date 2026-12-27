from pathlib import Path

import pytest

from tests.adapters.index.test_index import check_consistency
from tests.support.world import load_world
from tg_folder.adapters.index.maintenance import IndexBackend, IndexWriter, diagnose, purge
from tg_folder.domains.entities.errors import ToolError
from tg_folder.domains.entities.telegram import Peer
from tg_folder.domains.services.policy import admit
from tg_folder.domains.services.text_query import Query
from tg_folder.presentors.cli.demo import create_demo

NOW = 1_900_000_000
A, B = Peer("channel", 101), Peer("channel", 102)


async def test_demo_equals_the_admitted_fixture(tmp_path: Path) -> None:
    create_demo(tmp_path / "demo", NOW + 0.7)
    world = load_world()
    shift = NOW - int(world.now)
    expected = {
        (p, m.id, m.date + shift, m.text, m.topic_id, m.reply_to)
        for p in (A, B)
        for raw in world.messages[p].values()
        if (m := admit(raw, world.chats[p]))
    }
    backend = IndexBackend(tmp_path / "demo", clock=lambda: NOW)
    async with backend.view() as view:
        assert backend.synthetic and view.scope.peers == (A, B)
        pieces = await view.recent((A, B), 0, NOW, 50)
    assert {
        (m.peer, m.id, m.date, m.text, m.topic_id, m.reply_to) for p in pieces for m in p.messages
    } == expected
    assert all(p.gaps == [] and p.as_of == NOW for p in pieces)
    assert {p.info.title for p in pieces if p.info} == {world.chats[A].title, world.chats[B].title}
    assert check_consistency(tmp_path / "demo") == 8


async def test_demo_does_not_expire(tmp_path: Path) -> None:
    create_demo(tmp_path, NOW)
    for now in (NOW - 86400, NOW + 40 * 86400):
        async with IndexBackend(tmp_path, clock=lambda now=now: now).view() as view:
            [a, b] = await view.search((A, B), Query.parse("API-314"), 0, NOW, 5)
        assert [m.id for m in a.messages] == [11, 10] and b.messages == a.gaps == []
        assert diagnose(tmp_path, now)["problems"] == []


def test_demo_needs_an_empty_directory(tmp_path: Path) -> None:
    (tmp_path / "file").touch()
    with pytest.raises(ToolError, match="invalid_argument"):
        create_demo(tmp_path, NOW)
    assert [p.name for p in tmp_path.iterdir()] == ["file"]
    create_demo(tmp_path / "demo", NOW)
    with pytest.raises(ToolError, match="invalid_argument"):
        create_demo(tmp_path / "demo", NOW)
    purge(tmp_path / "demo")
    assert not (tmp_path / "demo").exists()


def test_demo_never_becomes_a_real_index(tmp_path: Path) -> None:
    create_demo(tmp_path, NOW)
    with (
        pytest.raises(ToolError, match="index_unavailable"),
        IndexWriter(tmp_path, profile_id="p", folder_id=7, retention_days=14, clock=lambda: NOW),
    ):
        pass


async def test_english_demo_has_the_same_messages(tmp_path: Path) -> None:
    ids = {}
    for language in ("ru", "en"):
        create_demo(tmp_path / language, NOW, language)
        async with IndexBackend(tmp_path / language, clock=lambda: NOW).view() as view:
            pieces = await view.recent((A, B), 0, NOW, 50)
            [found, _] = await view.search((A, B), Query.parse("API-314"), 0, NOW, 5)
        ids[language] = [(m.peer, m.id, m.date, m.reply_to) for p in pieces for m in p.messages]
        assert [m.id for m in found.messages] == [11, 10]
    assert ids["ru"] == ids["en"]
    texts = "".join(m.text for p in pieces for m in p.messages)
    assert texts.isascii() and [p.info.title for p in pieces if p.info] == [
        "Development",
        "Releases",
    ]
