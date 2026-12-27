"""Which chats of the folder the agent may read, and `tg-folder chats` to change it."""

import re
import time
from collections.abc import AsyncIterator, Callable, Collection, Iterator
from contextlib import asynccontextmanager, contextmanager
from dataclasses import replace
from pathlib import Path

from tg_folder.adapters.index.writer import DATABASE, IndexWriter
from tg_folder.adapters.journal import load_token, token_bot_id
from tg_folder.adapters.storage.profile import owned_profile, save_config
from tg_folder.config import Instance
from tg_folder.domains.entities.errors import AuthLost, SourceError, ToolError, tool_error
from tg_folder.domains.entities.profile import Profile
from tg_folder.domains.entities.telegram import Peer
from tg_folder.domains.interfaces.source import ISource
from tg_folder.domains.services.policy import clean_label, compute_scope
from tg_folder.presentors.cli.terminal import Console

ATTEMPTS = 3
PROBLEMS = {
    "protected": "its content is protected from copying",
    "left": "you are not a member",
    "closed": "the chat is closed",
    "incomplete": "Telegram sent incomplete data",
    "no_access": "Telegram gives no access",
}


@contextmanager
def _open_index(directory: Path, profile: Profile) -> Iterator[IndexWriter | None]:
    """The existing index, to take chats away from readers. The caller owns the profile."""
    if not (directory / DATABASE).exists():
        yield None
        return
    with IndexWriter(
        directory,
        profile_id=profile.profile_id,
        folder_id=profile.folder_id,
        retention_days=1,  # not applied: only a cycle changes what the index has saved
        clock=time.time,
    ) as writer:
        yield writer


def _erase(writer: IndexWriter) -> None:
    if not writer.leftovers.is_set():
        return
    while writer.erase_step():
        pass
    writer.compact()


def _close_index(directory: Path, profile: Profile, reason: str) -> None:
    with _open_index(directory, profile) as writer:
        if writer:
            writer.close_index(reason)
            _erase(writer)


@asynccontextmanager
async def saved_session(
    directory: Path, index: Path, open_source: Callable[[Profile], ISource]
) -> AsyncIterator[tuple[Profile, ISource]]:
    """Own the profile and its session, confirmed to belong to the same account."""
    with owned_profile(directory) as profile:
        source = open_source(profile)
        try:
            if await source.account_id() != profile.account_id:
                raise AuthLost
            yield profile, source
        except SourceError as exc:
            error = tool_error(exc)
            if isinstance(exc, AuthLost):
                _close_index(index, profile, error.code)
            raise error from None
        finally:
            await source.close()


def bot_peer(instance: Instance) -> Peer | None:
    """The dialogue with the own bot. It must not come back to the agent as chat messages."""
    bot_id = token_bot_id(load_token(instance.bot)) if instance.paired else None
    return None if bot_id is None else Peer("user", bot_id)


def set_excluded(instance: Instance, profile: Profile, excluded: Collection[Peer]) -> None:
    """Save the exclusions. The caller owns the profile.

    A running `serve` reads the index without waiting for the next cycle. So the chats disappear
    there first, all at once: a failure must not leave a saved exclusion that is not in effect.
    """
    with _open_index(instance.index, profile) as writer:
        if writer:
            writer.deny(excluded)
        save_config(replace(profile, excluded=frozenset(excluded)))
        if writer:
            _erase(writer)


async def _verified_peers(
    source: ISource, instance: Instance, profile: Profile
) -> tuple[Peer, ...]:
    """Chats of the folder, hidden ones included. A lost folder closes the index."""
    folder = await source.folder(profile.folder_id)
    try:
        return compute_scope(
            folder,
            folder_id=profile.folder_id,
            self_id=profile.account_id,
            profile_id=profile.profile_id,
        ).peers
    except ToolError as exc:
        _close_index(instance.index, profile, exc.code)
        raise


async def run_chats(
    instance: Instance,
    *,
    open_source: Callable[[Profile], ISource],
    console: Console | None = None,
) -> int:
    """Hide chats or show them again. Returns 1 when the operator declines."""
    console = console or Console()
    if not console.interactive():
        raise ToolError("auth_required", "chats works only in an interactive terminal.")
    async with saved_session(instance.private, instance.index, open_source) as (profile, source):
        scope = await _verified_peers(source, instance, profile)
        own = bot_peer(instance)
        peers = [peer for peer in scope if peer != own]
        statuses = await source.statuses(peers) if peers else {}
        # A running `serve` must not keep a loss of access that is known here until the next cycle.
        with _open_index(instance.index, profile) as writer:
            if writer:
                writer.restrict(set(scope) - profile.excluded)
                writer.deny([peer for peer in peers if statuses[peer].problem])
                _erase(writer)
        if not peers:
            console.show("The folder has no chats to choose from.")
            return 0
        names = {peer: clean_label(statuses[peer].title) or str(peer) for peer in peers}
        console.show("Chats of the folder:")
        for number, peer in enumerate(peers, 1):
            problem = statuses[peer].problem
            hidden = peer in profile.excluded
            mark = "hidden " if hidden else "skipped" if problem else "visible"
            reason = f" ({PROBLEMS[problem]})" if problem else ""
            console.show(f"{number:>4}  {mark}  {names[peer]}{reason}")
        if any(status.problem for status in statuses.values()):
            console.show("The agent never gets a chat with a reason in brackets.")
        chosen = _choose(console, peers)
        hide, show = chosen - profile.excluded, chosen & profile.excluded
        if not chosen:
            console.show("Nothing was changed.")
            return 0
        for title, group in (("Hide from the agent", hide), ("Show to the agent again", show)):
            if group:
                console.show(f"{title}: {', '.join(names[p] for p in peers if p in group)}")
        if not console.agrees("Save this?"):
            console.show("Cancelled. Nothing was changed.")
            return 1
        set_excluded(instance, profile, (profile.excluded | hide) - show)
    console.show("Saved. Messages of hidden chats are deleted from the index.")
    console.show(f"Start again with: tg-folder start {instance.name}")
    return 0


def _choose(console: Console, peers: list[Peer]) -> set[Peer]:
    for _ in range(ATTEMPTS):
        answer = console.ask("Numbers to switch, such as 2 5 (Enter to change nothing): ")
        numbers = re.split(r"[\s,]+", answer.strip()) if answer.strip() else []
        if all(re.fullmatch(r"[0-9]{1,6}", n, re.ASCII) for n in numbers) and all(
            1 <= int(n) <= len(peers) for n in numbers
        ):
            return {peers[int(n) - 1] for n in numbers}
        console.show("Use the numbers of the list.")
    raise ToolError("invalid_argument", "Too many wrong values.")
