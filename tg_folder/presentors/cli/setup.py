"""`tg-folder setup`: everything one instance needs, in one dialogue. Safe to repeat."""

import argparse
import asyncio
import json
import os
import shutil
import sys
from typing import Any

from tg_folder.adapters.storage.profile import owned_profile
from tg_folder.config import HOME, Instance
from tg_folder.domains.entities.errors import ToolError
from tg_folder.domains.entities.telegram import Peer
from tg_folder.presentors.cli.terminal import Console

LONGEST_CALL_MS = 1_860_000  # above the 1800 seconds of the longest `tg_wait`


def client_entry(instance: Instance) -> str:
    """The server entry for an MCP client. OMP and Claude Code read this format."""
    server: dict[str, Any] = {
        "type": "stdio",
        "command": shutil.which("tg-folder") or sys.argv[0],
        "args": ["serve", instance.name],
        "timeout": LONGEST_CALL_MS,
    }
    if HOME in os.environ:  # a client may not pass it on, and another home has other instances
        server["env"] = {HOME: str(instance.path.parent.absolute())}
    return json.dumps({"mcpServers": {f"tg-{instance.name}": server}}, indent=2)


def run_setup(
    instance: Instance, *, sign_in_again: bool, pair_again: bool, console: Console | None = None
) -> int:
    console = console or Console()
    if not console.interactive():
        raise ToolError("auth_required", "setup works only in an interactive terminal.")
    instance.create()
    if sign_in_again or not instance.signed_in:
        from tg_folder.presentors.cli.init import run_init

        signing_in = run_init(
            instance.private,
            force=sign_in_again,
            index=instance.index,
            console=console,
            ask_exclusions=False,
        )
        if status := asyncio.run(signing_in):
            return status
    else:
        console.show("The Telegram account is already connected.")
    if pair_again or (
        not instance.paired and console.agrees("Connect a bot that can ask you questions?")
    ):
        from tg_folder.presentors.cli import bot
        from tg_folder.presentors.cli.access import set_excluded

        arguments = argparse.Namespace(bot_command="init", state=instance.bot, rebind=pair_again)
        # Holding the profile keeps a collector from reading on without the exclusion.
        with owned_profile(instance.private) as profile:

            def exclude(bot_id: int) -> None:
                set_excluded(instance, profile, profile.excluded | {Peer("user", bot_id)})

            if status := bot.run(
                arguments, bot.Environment(console=console, before_saving=exclude)
            ):
                return status
    console.show(f"\nAdd this server to your MCP client:\n{client_entry(instance)}")
    console.show(f"\nSettings: {instance.settings_file}")
    console.show(f"Start everything with: tg-folder start {instance.name}")
    if sys.platform == "darwin":
        console.show(f"Or start it after every login: tg-folder autostart on {instance.name}")
    return 0
