"""`tg-folder chats`: hide a chat from the agent and show it again."""

import asyncio
import copy
from collections.abc import Callable, Iterator

import pytest

from tests.presentors.cli.test_init import Script
from tests.support.bot_api import BotApiStub, pair
from tests.support.stack import CallFailed, Client, Stack
from tests.support.world import FakeSource, World, load_world
from tg_folder.adapters.index.writer import LOCK, IndexWriter
from tg_folder.adapters.storage.private_files import OwnerLock, write_private
from tg_folder.adapters.storage.profile import load_profile, lock_profile
from tg_folder.config import HOME, Instance, new_instance
from tg_folder.domains.entities.errors import ToolError
from tg_folder.domains.entities.telegram import Peer
from tg_folder.presentors.cli.access import run_chats
from tg_folder.presentors.cli.init import run_folder

DEV, RELEASES = Peer("channel", 101), Peer("channel", 102)


class Chats:
    def __init__(self, stack: Stack, instance: Instance) -> None:
        self.stack, self.instance = stack, instance
        self.changes: list[Callable[[World], None]] = []

    @property
    def hidden(self) -> frozenset[Peer]:
        return load_profile(self.stack.private).excluded

    def source(self, _: object) -> FakeSource:
        world = load_world(self.stack.data)
        for change in self.changes:
            change(world)
        return FakeSource(world)

    async def run(self, *answers: str, tty: bool = True) -> tuple[int, str]:
        script = Script([], list(answers), tty)
        status = await run_chats(self.instance, open_source=self.source, console=script)
        return status, script.text

    async def found(self, client: Client) -> set[str]:
        items = (await client.call("tg_search", query="API-314"))["items"]
        return {item["chat"] for item in items}


@pytest.fixture
def chats(monkeypatch: pytest.MonkeyPatch) -> Iterator[Chats]:
    stack = Stack()
    monkeypatch.setenv(HOME, str(stack.root.parent))
    stack.include("channel:105")
    assert stack.sync().returncode == 0
    yield Chats(stack, new_instance(stack.root.name))
    stack.close()


async def test_a_hidden_chat_is_gone_at_once_and_stays_hidden(chats: Chats) -> None:
    async with chats.stack.client("indexed") as client:
        everything = await chats.found(client)
        assert everything == {"channel:101", "channel:105"}
        status, text = await chats.run("1", "yes")
        assert status == 0 and "Hide from the agent: Разработка" in text
        assert chats.hidden == {DEV}
        assert await chats.found(client) == {"channel:105"}  # without another cycle
        assert "повторять запрос".encode() not in (chats.stack.index / "index.sqlite").read_bytes()
        assert (await asyncio.to_thread(chats.stack.sync)).returncode == 0
        assert await chats.found(client) == {"channel:105"}

        status, text = await chats.run("1", "yes")
        assert status == 0 and "Show to the agent again: Разработка" in text
        assert chats.hidden == frozenset()
        assert (await asyncio.to_thread(chats.stack.sync)).returncode == 0
        assert await chats.found(client) == everything


async def test_several_chats_after_a_mistake(chats: Chats) -> None:
    status, text = await chats.run("0", "2, x", "1, 2", "yes")
    assert status == 0 and text.count("Use the numbers of the list.") == 2
    assert chats.hidden == {DEV, RELEASES}


async def test_nothing_changes_without_consent(chats: Chats) -> None:
    assert (await chats.run(""))[0] == 0
    assert (await chats.run("1", "no"))[0] == 1
    with pytest.raises(ToolError, match="invalid_argument"):
        await chats.run("9", "9", "9")
    with pytest.raises(ToolError, match="auth_required"):
        await chats.run(tty=False)
    with lock_profile(chats.stack.private), pytest.raises(ToolError, match="session_busy"):
        await chats.run("1", "yes")
    assert chats.hidden == frozenset()


async def test_a_saved_exclusion_is_always_in_effect(
    chats: Chats, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Whatever fails, a reader that is already open never serves a chat saved as hidden."""
    async with chats.stack.client("indexed") as client:
        everything = await chats.found(client)
        with OwnerLock(chats.stack.index / LOCK), pytest.raises(ToolError, match="session_busy"):
            await chats.run("1", "yes")
        assert chats.hidden == frozenset() and await chats.found(client) == everything

        def fail(*_: object) -> None:
            raise OSError

        with monkeypatch.context() as patch:
            patch.setattr(IndexWriter, "erase_step", fail)
            with pytest.raises(OSError):
                await chats.run("1 2 3", "yes")
        assert len(chats.hidden) == 3 and await chats.found(client) == set()


async def test_the_list_says_why_a_chat_is_not_read(chats: Chats) -> None:
    before = (await chats.run(""))[1]
    assert "skipped" not in before and "in brackets" not in before
    chats.stack.data["chats"][str(DEV)]["noforwards"] = True
    chats.changes.append(lambda world: world.gone.add(RELEASES))
    name = chats.stack.data["chats"][str(RELEASES)]["name"]
    text = (await chats.run(""))[1]
    assert "skipped  Разработка (its content is protected from copying)" in text
    assert f"skipped  {name} (you are not a member)" in text
    assert "visible" in text and "in brackets" in text
    text = (await chats.run("1", "yes"))[1] + (await chats.run(""))[1]
    assert "hidden   Разработка (its content is protected from copying)" in text


async def test_broken_settings_do_not_keep_a_chat_visible(chats: Chats) -> None:
    write_private(chats.instance.settings_file, b"broken")
    async with chats.stack.client("indexed") as client:
        assert (await chats.run("1", "yes"))[0] == 0
        assert await chats.found(client) == {"channel:105"}


@pytest.mark.parametrize("loss", ["protected", "gone", "removed"])
async def test_a_loss_found_here_reaches_an_open_reader_at_once(chats: Chats, loss: str) -> None:
    before = copy.deepcopy(chats.stack.data)
    async with chats.stack.client("indexed") as client:
        everything = await chats.found(client)
        if loss == "protected":
            chats.stack.data["chats"][str(DEV)]["noforwards"] = True
        elif loss == "removed":
            chats.stack.remove(str(DEV))
        else:
            chats.changes.append(lambda world: world.gone.add(DEV))
        assert (await chats.run(""))[0] == 0  # Enter: nothing was chosen
        assert await chats.found(client) == {"channel:105"}
        assert chats.hidden == frozenset()
        assert "повторять запрос".encode() not in (chats.stack.index / "index.sqlite").read_bytes()

        chats.stack.data.clear()
        chats.stack.data.update(before)
        chats.stack.write()
        assert (await asyncio.to_thread(chats.stack.sync)).returncode == 0
        assert await chats.found(client) == everything  # access is back


@pytest.mark.parametrize(
    ("command", "loss"), [("chats", "session"), ("chats", "folder"), ("folder", "session")]
)
async def test_a_lost_session_or_folder_closes_the_index(
    chats: Chats, command: str, loss: str
) -> None:
    def lose(world: World) -> None:
        if loss == "session":
            world.auth_lost = True
        else:
            world.folders.clear()

    code = "auth_required" if loss == "session" else "scope_unverified"
    async with chats.stack.client("indexed") as client:
        assert await chats.found(client)
        chats.changes.append(lose)
        with pytest.raises(ToolError, match=code):
            if command == "chats":
                await chats.run("")
            else:
                await run_folder(
                    chats.instance.private,
                    chats.instance.index,
                    open_source=chats.source,
                    console=Script([], []),
                )
        with pytest.raises(CallFailed, match=code):
            await chats.found(client)


async def test_the_own_bot_is_not_offered(chats: Chats) -> None:
    with BotApiStub() as api:
        pair(chats.instance.bot, api)
        chats.stack.data["chats"][f"user:{api.bot_id}"] = {"name": "Own bot"}
        chats.stack.include(f"user:{api.bot_id}")
        status, text = await chats.run("")
    assert status == 0 and "Разработка" in text and "Own bot" not in text
