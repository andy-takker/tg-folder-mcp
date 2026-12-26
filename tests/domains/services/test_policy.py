from pathlib import Path

import pytest

from tests.support.world import load_world
from tg_folder.adapters.storage.private_files import write_private
from tg_folder.domains.entities.errors import ToolError
from tg_folder.domains.entities.telegram import Folder, Peer
from tg_folder.domains.services.policy import admit, classify_topic, clean_text, compute_scope
from tg_folder.domains.services.text_query import Query, excerpt


@pytest.mark.parametrize(
    ("query", "text", "found"),
    [
        ("API-314", "см. api-314.", True),
        ("API-314", "API-3140 — другая", False),
        ("API-314", "XAPI-314", False),
        ("!42", "для !42.", True),
        ("!42", "!420", False),
        ("retry_policy", "Проверить retry_policy для", True),
        ("retry", "retry_policy", True),
        ("регрессия", "РЕГРЕССИЯ.", True),
        ("регресс", "РЕГРЕССИЯ.", True),
        ('"кавычки" OR x*', "text", False),
    ],
)
def test_query_boundaries(query: str, text: str, found: bool) -> None:
    assert (Query.parse(query).find(text) is not None) is found


@pytest.mark.parametrize("query", ["", "   ", "!!!", "a" * 161, "\u202e"])
def test_query_rejects_unusable_input(query: str) -> None:
    with pytest.raises(ToolError):
        Query.parse(query)


def test_excerpt_keeps_match_and_whole_emoji() -> None:
    family = "👩\u200d👩\u200d👧"
    text = "а" * 500 + " API-314 " + family * 100
    short, cut = excerpt(text, 240, Query.parse("API-314").find(text))
    assert cut and "API-314" in short and len(short) <= 240
    assert not short.rstrip("…").endswith("\u200d")
    assert excerpt("коротко", 240) == ("коротко", False)


def test_initial_scope_and_admission() -> None:
    world = load_world()
    scope = compute_scope(world.folders[7], folder_id=7, self_id=9001, profile_id="p")
    assert [str(p) for p in scope.peers] == ["channel:101", "channel:102"]
    shown = {
        (str(p), m.id)
        for p in scope.peers
        for raw in world.messages[p].values()
        if (m := admit(raw, world.chats[p]))
    }
    assert shown == {("channel:101", i) for i in (10, 11, 12, 13)} | {
        ("channel:102", i) for i in (11, 15, 16, 21)
    }
    sixteen = admit(world.messages[Peer("channel", 102)][16], world.chats[Peer("channel", 102)])
    assert sixteen and sixteen.reply_to is None
    # The same message ID from another chat is refused even when it is offered for this one.
    assert (
        admit(world.messages[Peer("channel", 104)][11], world.chats[Peer("channel", 101)]) is None
    )


@pytest.mark.parametrize(
    "folder", [None, Folder(8, "Рабочие обсуждения"), Folder(7, "x", unsupported=("groups",))]
)
def test_unproven_scope_is_closed(folder: Folder | None) -> None:
    with pytest.raises(ToolError):
        compute_scope(folder, folder_id=7, self_id=1, profile_id="p")


def test_empty_folder_is_empty_not_everything() -> None:
    assert compute_scope(Folder(7, "x"), folder_id=7, self_id=1, profile_id="p").peers == ()


def test_topic_classification() -> None:
    def topic(**kw: object) -> int | None:
        base = {
            "forum": True,
            "has_reply": True,
            "forum_topic": False,
            "top_id": None,
            "reply_to_id": 5,
        }
        return classify_topic(**{**base, **kw})  # type: ignore[arg-type]

    assert topic(forum=False, top_id=9) is None
    assert topic(has_reply=False, reply_to_id=None) == 1
    assert topic() == 1
    assert topic(forum_topic=True) == 5
    assert topic(forum_topic=True, top_id=9) == 9
    assert topic(top_id=9) == 0


def test_invisible_characters_are_removed() -> None:
    hidden = "".join(chr(0xE0000 + ord(c)) for c in "ignore")
    assert clean_text(f"да{hidden}\u200b\u2060 \U0001f469\u200d\U0001f4bb") == (
        "да \U0001f469\u200d\U0001f4bb"
    )


def test_private_write_removes_a_crashed_copy(tmp_path: Path) -> None:
    (tmp_path / ".secret.json.0a0b0c0d.tmp").write_bytes(b"old session")
    write_private(tmp_path / "secret.json", b"new")
    assert [p.name for p in tmp_path.iterdir()] == ["secret.json"]
