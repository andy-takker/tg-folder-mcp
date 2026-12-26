"""`tg-folder init`: consent, sign-in and the choice of a folder in the operator's terminal."""

import asyncio
import contextlib
import re
import sys
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any, Protocol

from telethon import errors

from .errors import AuthLost, SourceError, ToolError, tool_error
from .fsutil import UnsafePath, make_private_dir, write_private
from .model import MAX_ID, Folder, Peer
from .policy import clean_label, compute_scope
from .profile import (
    CONFIG,
    LOCK,
    SECRET,
    Profile,
    Secret,
    load_profile,
    new_profile_id,
    save_profile,
)
from .telethon_source import TelethonSource, new_client, telegram_errors
from .terminal import prompting, read_secret

ATTEMPTS = 3
LOGOUT_TIMEOUT = 10.0

NOTICE = """\
Before you start:
 - This tool uses the Telegram API with your own API ID. The API terms apply to you:
   https://core.telegram.org/api/terms
 - Telegram restricts the use of its content for AI. Read the licensing terms:
   https://telegram.org/tos/content-licensing
 - Every chat of the selected folder becomes readable for the connected AI client. A chat added to
   the folder later is included automatically, without another question.
 - Excerpts of messages are passed to the model provider of that client. Make sure that you may
   share them.
What you type at the hidden prompts is not displayed."""

STATIC_FOLDER = """\
This folder cannot be used: its composition depends on dynamic rules or has an unknown format.
In Telegram open Settings > Folders, create a folder, add the chats one by one, and leave the chat
types and the "exclude muted / read / archived" options off. Then choose that folder."""

_RULES = {
    "contacts": "contacts",
    "non_contacts": "non-contacts",
    "groups": "groups",
    "broadcasts": "channels",
    "bots": "bots",
    "exclude_muted": "exclude muted",
    "exclude_read": "exclude read",
    "exclude_archived": "exclude archived",
    "format": "unknown format",
}

_REFUSALS: dict[type[Exception], str] = {
    errors.ApiIdInvalidError: "Telegram rejected the API ID or hash.",
    errors.ApiIdPublishedFloodError: "This API ID is blocked. Create your own.",
    errors.PhoneNumberInvalidError: "Telegram rejected the phone number.",
    errors.PhoneNumberBannedError: "This account is banned.",
    errors.PhoneNumberUnoccupiedError: "There is no Telegram account with this number.",
    errors.PhoneNumberFloodError: "Too many sign-in attempts. Try again tomorrow.",
    errors.PhonePasswordFloodError: "Too many sign-in attempts. Try again tomorrow.",
    errors.PhoneCodeExpiredError: "The code has expired. Start init again.",
}


class Console(Protocol):
    def interactive(self) -> bool: ...

    def show(self, text: str) -> None: ...

    def ask(self, prompt: str) -> str: ...

    def secret(self, prompt: str) -> str: ...


class Terminal:
    def interactive(self) -> bool:
        return sys.stdin.isatty() and sys.stdout.isatty()

    def show(self, text: str) -> None:
        print(text, flush=True)

    def ask(self, prompt: str) -> str:
        with prompting():
            return input(prompt)

    def secret(self, prompt: str) -> str:
        return read_secret(prompt)


async def run_init(
    directory: Path,
    *,
    force: bool,
    console: Console | None = None,
    client_factory: Callable[[int, str], Any] = new_client,
) -> int:
    """Return 0 after saving a profile and 1 when the operator declines. Failures raise."""
    console = console or Terminal()
    if not console.interactive():
        raise ToolError("auth_required", "init works only in an interactive terminal.")
    console.show(NOTICE)
    if not _agrees(console, "Do you accept these conditions? Type yes to continue: "):
        console.show("Cancelled. Nothing was saved.")
        return 1

    path, created = _prepare(directory)
    saved = False
    try:
        with Profile(path, "", 0, 0).lock():
            exists = (path / CONFIG).exists() or (path / SECRET).exists()
            if exists and not force:
                raise ToolError(
                    "invalid_argument", "This profile already exists. Use --force to replace it."
                )
            saved = await _sign_in_and_save(path, console, client_factory)
    finally:
        if created and not saved:
            (path / LOCK).unlink(missing_ok=True)
            path.rmdir()
    if not saved:
        console.show("Cancelled. Nothing was saved.")
        return 1
    console.show("The profile is saved.")
    if exists:
        console.show(
            "The previous session stays signed in. End it in Telegram: Settings > Devices."
        )
    return 0


async def _sign_in_and_save(
    path: Path, console: Console, client_factory: Callable[[int, str], Any]
) -> bool:
    api_id = int(_valid(console, "API ID (from https://my.telegram.org): ", r"[1-9][0-9]{0,9}"))
    api_hash = _valid(console, "API hash: ", r"[0-9a-fA-F]{32}").lower()
    client = client_factory(api_id, api_hash)
    source = TelethonSource(lambda: client)
    signed_in = saved = False
    try:
        await _login(client.connect())
        await _sign_in(client, console)
        signed_in = True
        account = await source.account_id()
        previous = _previous(path, account)
        chosen = await _choose_folder(source, account, previous, console)
        if chosen is None:
            return False
        excluded = _ask_exclusions(console, previous.excluded if previous else frozenset())
        profile = Profile(
            path,
            previous.profile_id if previous else new_profile_id(),
            account,
            chosen,
            excluded,
        )
        _store(profile, Secret(api_id, api_hash, client.session.save()))
        saved = True
        return True
    except SourceError as exc:
        raise _explained(exc) from None
    finally:
        if signed_in and not saved:
            # Do not leave an authorized session that nobody can use or see.
            with contextlib.suppress(Exception):
                async with asyncio.timeout(LOGOUT_TIMEOUT):
                    await client.log_out()
        await source.close()
        with contextlib.suppress(Exception):
            await client.disconnect()


def _explained(exc: SourceError) -> ToolError:
    if isinstance(exc, AuthLost):
        return ToolError("auth_required", "Telegram did not accept this sign-in.")
    return tool_error(exc)


# Dialogue


def _agrees(console: Console, prompt: str) -> bool:
    return console.ask(prompt).strip().lower() == "yes"


def _valid(console: Console, prompt: str, pattern: str) -> str:
    for _ in range(ATTEMPTS):
        value = console.secret(prompt).strip()
        if re.fullmatch(pattern, value, re.ASCII):
            return value
        console.show("The value has a wrong format.")
    raise ToolError("invalid_argument", "Too many wrong values.")


async def _login(request: Awaitable[Any], *expected: type[Exception]) -> Exception | None:
    """Run one sign-in step. Returns an expected refusal, anything else raises a safe error."""
    try:
        await request
    except expected as exc:
        return exc
    except Exception as exc:
        for kind, hint in _REFUSALS.items():
            if isinstance(exc, kind):
                raise ToolError("auth_required", hint) from None
        with telegram_errors():
            raise
    return None


async def _sign_in(client: Any, console: Console) -> None:
    raw = _valid(console, "Phone number with country code: ", r"\+?[0-9 ()-]{5,25}")
    phone = re.sub(r"[^0-9]", "", raw)
    await _login(client.send_code_request(phone))
    console.show("Telegram sent a login code to your app or by SMS.")
    for _ in range(ATTEMPTS):
        code = _valid(console, "Login code: ", r"[0-9 -]{3,20}")
        refusal = await _login(
            client.sign_in(phone, re.sub(r"[^0-9]", "", code)),
            errors.SessionPasswordNeededError,
            errors.PhoneCodeInvalidError,
        )
        if refusal is None:
            return
        if isinstance(refusal, errors.SessionPasswordNeededError):
            await _check_password(client, console)
            return
        console.show("The code is wrong.")
    raise ToolError("auth_required", "Too many wrong codes. Start init again.")


async def _check_password(client: Any, console: Console) -> None:
    for _ in range(ATTEMPTS):
        password = console.secret("Two-step verification password: ")
        if password and not await _login(
            client.sign_in(password=password), errors.PasswordHashInvalidError
        ):
            return
        console.show("The password is wrong.")
    raise ToolError("auth_required", "Too many wrong passwords. Start init again.")


async def _choose_folder(
    source: TelethonSource,
    account: int,
    previous: Profile | None,
    console: Console,
) -> int | None:
    """Return the folder ID, or None when the operator rejects the shown composition."""
    folders = {folder.id: folder for folder in await source.folders()}
    if not folders:
        raise ToolError("unsupported_folder", "The account has no folders. Create one in Telegram.")
    console.show("Folders of this account:")
    for folder in folders.values():
        mark = f"  [not supported: {_rules(folder)}]" if folder.unsupported else ""
        console.show(f"{folder.id:>5}  {clean_label(folder.title) or '-'}{mark}")
    for _ in range(ATTEMPTS):
        answer = console.ask("Folder ID: ").strip()
        chosen = folders.get(int(answer)) if re.fullmatch(r"[0-9]{1,9}", answer) else None
        if chosen is None:
            console.show("There is no folder with this ID.")
        elif chosen.unsupported:
            console.show(f"{STATIC_FOLDER}\nFound: {_rules(chosen)}.")
        else:
            await _show_composition(source, account, chosen.id, previous, console)
            agreed = _agrees(console, "Give access to this folder? Type yes to continue: ")
            return chosen.id if agreed else None
    raise ToolError("unsupported_folder", "No usable folder was chosen.")


async def _show_composition(
    source: TelethonSource,
    account: int,
    folder_id: int,
    previous: Profile | None,
    console: Console,
) -> None:
    scope = compute_scope(
        await source.folder(folder_id),
        folder_id=folder_id,
        self_id=account,
        profile_id="",
        excluded=previous.excluded if previous else frozenset(),
    )
    infos = await source.chats(scope.peers)
    console.show(f"Chats that will be readable now: {len(infos)}")
    for peer in scope.peers:
        if peer in infos:
            console.show(f"  {peer}  {clean_label(infos[peer].title) or '-'}")
    if hidden := len(scope.peers) - len(infos):
        console.show(f"Not available to this account: {hidden}")
    if not scope.peers:
        console.show("The folder is empty. Chats added to it later will be included.")


def _rules(folder: Folder) -> str:
    return ", ".join(_RULES[name] for name in folder.unsupported)


def _ask_exclusions(console: Console, current: frozenset[Peer]) -> frozenset[Peer]:
    skip = "keep the current exclusions" if current else "skip"
    for _ in range(ATTEMPTS):
        answer = console.ask(
            f"Numeric user ID of your notification bot to exclude its chat (Enter to {skip}): "
        ).strip()
        if not answer:
            return current
        if re.fullmatch(r"[1-9][0-9]{0,18}", answer, re.ASCII) and int(answer) <= MAX_ID:
            return current | {Peer("user", int(answer))}
        console.show("The value has a wrong format.")
    raise ToolError("invalid_argument", "Too many wrong values.")


# Storage


def _prepare(directory: Path) -> tuple[Path, bool]:
    created = not directory.exists()
    return make_private_dir(directory), created


def _previous(path: Path, account: int) -> Profile | None:
    """The replaced profile of the same account. Its ID keeps the index usable."""
    try:
        profile = load_profile(path)
    except ToolError, UnsafePath:
        return None
    return profile if profile.account_id == account else None


def _store(profile: Profile, secret: Secret) -> None:
    """Both files or neither: a new session must not stay next to an old configuration."""
    path = profile.path / SECRET
    before = path.read_bytes() if path.exists() else None
    try:
        save_profile(profile, secret)
    except BaseException:
        if before is None:
            path.unlink(missing_ok=True)
        else:
            write_private(path, before)
        raise
