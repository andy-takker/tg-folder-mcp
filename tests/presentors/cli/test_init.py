import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from telethon import errors, functions, types

from tests.adapters.telegram.test_source import SELF, Stub, channel, dialog_filter, group, user
from tg_folder.adapters.storage.profile import load_profile, load_secret, lock_profile
from tg_folder.domains.entities.errors import ToolError
from tg_folder.domains.entities.telegram import Peer
from tg_folder.presentors.cli import init as setup
from tg_folder.presentors.cli.init import run_init
from tg_folder.presentors.cli.terminal import Console

API_ID, API_HASH = "987654", "abcdef0123456789" * 2
PHONE, CODE, PASSWORD, SESSION = "+1 555 000 11 22", "54321", "pass word ", "SESSIONSTRING"
LOGIN = [API_ID, API_HASH, PHONE, CODE]


class Script(Console):
    """A console with prepared answers that records everything visible."""

    def __init__(self, secrets: list[str], answers: list[str], tty: bool = True) -> None:
        self.secrets, self.answers, self.tty = secrets, answers, tty
        self.output: list[str] = []

    def interactive(self) -> bool:
        return self.tty

    def show(self, text: str) -> None:
        self.output.append(text)

    def ask(self, prompt: str) -> str:
        self.output.append(prompt)
        return self.answers.pop(0)

    def secret(self, prompt: str) -> str:
        self.output.append(prompt)
        return self.secrets.pop(0)

    @property
    def text(self) -> str:
        return "\n".join(self.output)


class Client(Stub):
    def __init__(self, **kw: Any) -> None:
        dynamic = dialog_filter(id=3, title="Everything", groups=True)
        super().__init__(
            {
                functions.messages.GetDialogFiltersRequest: types.messages.DialogFilters(
                    [types.DialogFilterDefault(), dialog_filter(title="Work\x1b[2J"), dynamic]
                ),
                functions.channels.GetChannelsRequest: types.messages.Chats([channel()]),
                functions.messages.GetChatsRequest: types.messages.Chats([group()]),
                functions.users.GetUsersRequest: [user()],
            }
        )
        self.password: str | None = kw.get("password")
        self.refuse: Exception | None = kw.get("refuse")
        self.session = SimpleNamespace(save=lambda: SESSION)
        self.logged_out = 0
        if "account" in kw:
            self.me = types.InputPeerUser(kw["account"], 1)

    async def send_code_request(self, phone: str) -> None:
        assert phone == "15550001122"
        if self.refuse:
            raise self.refuse

    async def sign_in(
        self, phone: str | None = None, code: str | None = None, *, password: str | None = None
    ) -> None:
        if password is not None:
            if password != self.password:
                raise errors.PasswordHashInvalidError(None)
        elif code != CODE:
            raise errors.PhoneCodeInvalidError(None)
        elif self.password:
            raise errors.SessionPasswordNeededError(None)

    async def log_out(self) -> None:
        self.logged_out += 1


async def init(
    path: Path, script: Script, client: Client | None = None, *, force: bool = False
) -> int:
    client = client or Client()
    return await run_init(
        path, force=force, console=script, client_factory=lambda api_id, api_hash: client
    )


async def test_complete_dialogue(tmp_path: Path, capfd: pytest.CaptureFixture[str]) -> None:
    path, client = tmp_path / "private", Client(password=PASSWORD)
    script = Script([*LOGIN, "wrong", PASSWORD], ["yes", "7", "yes", "4242"])
    assert await init(path, script, client) == 0

    profile = load_profile(path)
    assert (profile.account_id, profile.folder_id) == (SELF, 7)
    assert profile.excluded == {Peer("user", 4242)}
    secret = load_secret(profile)
    assert (secret.api_id, secret.api_hash, secret.session) == (int(API_ID), API_HASH, SESSION)
    assert path.stat().st_mode & 0o777 == 0o700
    assert {f.name for f in path.iterdir()} == {"config.json", "secret.json", "owner.lock"}
    assert all(f.stat().st_mode & 0o777 == 0o600 for f in path.iterdir())

    assert "core.telegram.org/api/terms" in script.text
    assert "tos/content-licensing" in script.text
    assert "channel:101  Dev" in script.text and "user:73  Ann" in script.text
    assert "\x1b" not in script.text
    visible = script.text + "".join(capfd.readouterr())
    for hidden in (API_ID, API_HASH, PHONE, "15550001122", CODE, PASSWORD, SESSION):
        assert hidden not in visible
    assert client.logged_out == 0 and not client.connected


async def test_refuses_without_a_terminal(tmp_path: Path) -> None:
    with pytest.raises(ToolError):
        await init(tmp_path / "p", Script([], [], tty=False))
    with pytest.raises(ToolError):  # pytest's own streams are not a terminal either
        await run_init(tmp_path / "p", force=False)
    assert list(tmp_path.iterdir()) == []


async def test_no_consent_no_trace(tmp_path: Path) -> None:
    client = Client()
    assert await init(tmp_path / "p", Script([], ["y"]), client) == 1
    assert client.connects == 0 and list(tmp_path.iterdir()) == []


async def test_unsupported_folder_is_explained_and_another_can_be_chosen(tmp_path: Path) -> None:
    script = Script(list(LOGIN), ["yes", "3", "nope", "7", "yes", ""])
    assert await init(tmp_path / "p", script) == 0
    assert "[not supported: groups]" in script.text and "add the chats one by one" in script.text
    assert load_profile(tmp_path / "p").folder_id == 7


@pytest.mark.parametrize("answers", [["yes", "7", "no"], ["yes", "3", "3", "3"]])
async def test_abandoned_choice_leaves_nothing(tmp_path: Path, answers: list[str]) -> None:
    client = Client()
    script = Script(list(LOGIN), answers)
    if answers[-1] == "no":
        assert await init(tmp_path / "p", script, client) == 1
    else:
        with pytest.raises(ToolError):
            await init(tmp_path / "p", script, client)
    assert list(tmp_path.iterdir()) == []
    assert client.logged_out == 1 and not client.connected


@pytest.mark.parametrize(
    ("refusal", "code"),
    [
        (errors.PhoneNumberBannedError(None), "auth_required"),
        (errors.FloodWaitError(None, 60), "rate_limited"),
        (ConnectionError("SECRET"), "network"),
    ],
)
async def test_failed_sign_in_leaves_nothing(tmp_path: Path, refusal: Exception, code: str) -> None:
    client = Client(refuse=refusal)
    with pytest.raises(ToolError) as caught:
        await init(tmp_path / "p", Script(list(LOGIN), ["yes"]), client)
    assert caught.value.code == code and "SECRET" not in caught.value.hint
    assert list(tmp_path.iterdir()) == [] and not client.connected


async def test_wrong_codes_and_values_are_limited(tmp_path: Path) -> None:
    script = Script([*LOGIN[:3], "11111", "22222", "33333"], ["yes"])
    with pytest.raises(ToolError) as caught:
        await init(tmp_path / "p", script)
    assert caught.value.code == "auth_required"
    with pytest.raises(ToolError) as caught:
        await init(tmp_path / "p", Script(["x", "-1", "0"], ["yes"]))
    assert caught.value.code == "invalid_argument"


async def test_existing_profile_needs_force(tmp_path: Path) -> None:
    path = tmp_path / "p"
    await init(path, Script(list(LOGIN), ["yes", "7", "yes", "4242"]))
    before = load_profile(path)
    client = Client()
    with pytest.raises(ToolError) as caught:
        await init(path, Script([], ["yes"]), client)
    assert "--force" in caught.value.hint and client.connects == 0

    # The same account keeps the profile ID and the exclusions.
    script = Script(list(LOGIN), ["yes", "7", "yes", ""])
    assert await init(path, script, force=True) == 0
    assert load_profile(path) == before
    assert "Settings > Devices" in script.text

    other = Client(account=5)
    assert await init(path, Script(list(LOGIN), ["yes", "7", "yes", ""]), other, force=True) == 0
    after = load_profile(path)
    assert after.account_id == 5 and after.profile_id != before.profile_id
    assert after.excluded == frozenset()


async def test_failed_replacement_keeps_the_old_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "p"
    await init(path, Script(list(LOGIN), ["yes", "7", "yes", ""]))
    files = {f.name: f.read_bytes() for f in path.iterdir()}

    def broken(profile: Any, secret: Any) -> None:
        (profile.path / "secret.json").write_text(json.dumps({"session": secret.session}))
        raise OSError(28, "No space left")

    monkeypatch.setattr(setup, "save_profile", broken)
    client = Client()
    client.session = SimpleNamespace(save=lambda: "NEWSESSION")
    script = Script(list(LOGIN), ["yes", "7", "yes", ""])
    with pytest.raises(OSError):
        await init(path, script, client, force=True)
    assert json.loads((path / "secret.json").read_bytes())["session"] == SESSION
    assert {f.name for f in path.iterdir()} == files.keys()
    assert client.logged_out == 1

    with pytest.raises(OSError):
        await init(tmp_path / "new", Script(list(LOGIN), ["yes", "7", "yes", ""]))
    assert not (tmp_path / "new").exists()


async def test_running_owner_blocks_init(tmp_path: Path) -> None:
    path, client = tmp_path / "p", Client()
    await init(path, Script(list(LOGIN), ["yes", "7", "yes", ""]))
    with lock_profile(path), pytest.raises(ToolError) as caught:
        await init(path, Script([], ["yes"]), client, force=True)
    assert caught.value.code == "session_busy" and client.connects == 0


def test_interrupted_prompt_cleans_up(tmp_path: Path) -> None:
    client = Client()

    class Interrupted(Script):
        def ask(self, prompt: str) -> str:
            if not self.answers:
                raise KeyboardInterrupt
            return super().ask(prompt)

    with pytest.raises(KeyboardInterrupt):
        asyncio.run(init(tmp_path / "p", Interrupted(list(LOGIN), ["yes"]), client))
    assert list(tmp_path.iterdir()) == []
    assert client.logged_out == 1 and not client.connected
