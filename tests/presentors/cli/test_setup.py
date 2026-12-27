"""The dialogues of an instance: setup and another folder."""

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from tests.adapters.telegram.test_source import SELF
from tests.presentors.cli.test_init import LOGIN, PASSWORD, Client, Script
from tests.support.bot_api import BotApiStub, pair
from tests.support.world import FakeSource, load_world
from tg_folder.adapters.index.maintenance import read_profile_id
from tg_folder.adapters.index.writer import IndexWriter
from tg_folder.adapters.storage.profile import load_profile, load_secret, lock_profile, save_profile
from tg_folder.config import HOME, Instance, new_instance
from tg_folder.domains.entities.errors import ToolError
from tg_folder.domains.entities.profile import Profile, Secret
from tg_folder.domains.entities.telegram import Folder, Peer
from tg_folder.presentors.cli import init
from tg_folder.presentors.cli.init import run_folder
from tg_folder.presentors.cli.setup import run_setup

OLD = Secret(1, "hash", "session")


@pytest.fixture
def instance(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Instance:
    monkeypatch.setenv(HOME, str(tmp_path))
    return new_instance("work")


def connected(instance: Instance, folder: int = 7, account: int = 9001) -> Profile:
    instance.create()
    instance.private.mkdir(mode=0o700, exist_ok=True)
    profile = Profile(instance.private, "own", account, folder, frozenset({Peer("user", 5)}))
    save_profile(profile, OLD)
    return profile


def index(instance: Instance) -> None:
    owner = load_profile(instance.private)
    with IndexWriter(
        instance.index,
        profile_id=owner.profile_id,
        folder_id=owner.folder_id,
        retention_days=14,
        clock=lambda: 1_768_478_400,
    ):
        pass
    assert read_profile_id(instance.index)


class TestFolder:
    def change(
        self, instance: Instance, *answers: str, edit: Any = lambda world: None
    ) -> tuple[int, Script]:
        world, script = load_world(), Script([], list(answers))
        world.folders[8] = Folder(8, "Other", (Peer("channel", 105),), ())
        edit(world)
        run = run_folder(
            instance.private,
            instance.index,
            open_source=lambda _: FakeSource(world),
            console=script,
        )
        return asyncio.run(run), script

    def test_another_folder_keeps_the_session_and_drops_the_old_texts(
        self, instance: Instance
    ) -> None:
        before = connected(instance)
        index(instance)
        status, script = self.change(instance, "8", "yes")
        assert status == 0 and "Other" in script.text
        after = load_profile(instance.private)
        assert (after.folder_id, after.profile_id) == (8, "own")
        assert after.excluded == before.excluded
        assert load_secret(after) == OLD
        assert not instance.index.exists()

    @pytest.mark.parametrize(("answers", "status"), [(("8", "no"), 1), (("7", "yes"), 0)])
    def test_nothing_changes_without_a_new_choice(
        self, instance: Instance, answers: tuple[str, ...], status: int
    ) -> None:
        connected(instance)
        index(instance)
        assert self.change(instance, *answers)[0] == status
        assert load_profile(instance.private).folder_id == 7
        assert read_profile_id(instance.index)

    def test_failures_change_nothing(self, instance: Instance) -> None:
        connected(instance)
        index(instance)

        def lose(world: Any) -> None:
            world.auth_lost = True

        def switch(world: Any) -> None:
            world.account = 1

        for edit in (lose, switch):
            with pytest.raises(ToolError, match="auth_required"):
                self.change(instance, "8", "yes", edit=edit)
        with lock_profile(instance.private), pytest.raises(ToolError, match="session_busy"):
            self.change(instance, "8", "yes")
        assert load_profile(instance.private).folder_id == 7
        assert read_profile_id(instance.index)


class TestSetup:
    @pytest.fixture(autouse=True)
    def telegram(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Sign in to the synthetic account of test_init."""
        original = init.run_init

        async def signing_in(path: Path, **options: Any) -> int:
            client = Client(password=PASSWORD)
            return await original(path, **options, client_factory=lambda *_: client)

        monkeypatch.setattr(init, "run_init", signing_in)

    def test_first_run_ends_with_an_entry_for_the_client(self, instance: Instance) -> None:
        script = Script([*LOGIN, PASSWORD], ["yes", "7", "yes", "no"])
        assert run_setup(instance, sign_in_again=False, pair_again=False, console=script) == 0
        assert instance.signed_in and not instance.paired
        entry = json.loads(script.text[script.text.index("{") : script.text.rindex("}") + 1])
        server = entry["mcpServers"]["tg-work"]
        assert server["args"] == ["serve", "work"] and server["timeout"] > 1_800_000
        assert server["env"] == {HOME: str(instance.path.parent)}
        assert "tg-folder start work" in script.text

    def test_repeating_it_keeps_the_account_and_the_bot(self, instance: Instance) -> None:
        before = connected(instance)
        with BotApiStub() as stub:
            pair(instance.bot, stub)
            script = Script([], [])
            assert run_setup(instance, sign_in_again=False, pair_again=False, console=script) == 0
        assert load_profile(instance.private) == before and load_secret(before) == OLD
        assert instance.paired

    @pytest.mark.parametrize(("account", "kept"), [(SELF + 1, False), (SELF, True)])
    def test_new_session_keeps_the_index_only_for_the_same_folder(
        self, instance: Instance, account: int, kept: bool
    ) -> None:
        connected(instance, account=account)
        index(instance)
        script = Script([*LOGIN, PASSWORD], ["yes", "7", "yes", "no"])
        assert run_setup(instance, sign_in_again=True, pair_again=False, console=script) == 0
        assert instance.index.exists() is kept

    def test_interrupted_new_session_never_leaves_the_old_index_readable(
        self, instance: Instance, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        connected(instance, folder=8)
        index(instance)

        def interrupt(*_: Any) -> None:
            raise KeyboardInterrupt

        monkeypatch.setattr(init, "_store", interrupt)
        script = Script([*LOGIN, PASSWORD], ["yes", "7", "yes"])
        with pytest.raises(KeyboardInterrupt):
            run_setup(instance, sign_in_again=True, pair_again=False, console=script)
        assert not instance.index.exists()

    def test_needs_a_terminal(self, instance: Instance) -> None:
        script = Script([], [], tty=False)
        with pytest.raises(ToolError, match="auth_required"):
            run_setup(instance, sign_in_again=False, pair_again=False, console=script)
        assert not instance.path.exists()
