"""`tg-folder bot init | run | status`."""

import argparse
import asyncio
import hmac
import importlib
import json
import secrets
import signal
import sqlite3
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

import structlog

from tg_folder.adapters import ipc, journal
from tg_folder.adapters.storage.private_files import (
    UnsafePath,
    check_private_dir,
    make_private_dir,
    private_umask,
)
from tg_folder.domains.entities.errors import ToolError
from tg_folder.presentors import log
from tg_folder.presentors.cli.terminal import Console
from tg_folder.runtime import exit_status, stop_with_supervisor

if TYPE_CHECKING:
    from tg_folder.adapters.bot_api import BotApi

PAIRING_S = 600
MAX_WRONG_CODES = 5
logger = structlog.get_logger()


@dataclass(frozen=True, slots=True)
class Environment:
    """Replaceable edges. The CLI always uses the defaults."""

    base_url: str | None = None
    clock: Callable[[], float] = time.time
    monotonic: Callable[[], float] = time.monotonic
    console: Console = field(default_factory=Console)
    # Called with the ID of a confirmed bot before anything about it is saved.
    before_saving: Callable[[int], None] | None = None


class Refused(Exception):
    """A final, operator-readable reason without any private data."""


def add_parser(subparsers: Any) -> None:
    bot = subparsers.add_parser("bot", help="notifications and questions through a Telegram bot")
    actions = bot.add_subparsers(dest="bot_command", required=True)

    init = actions.add_parser("init", help="store the bot token and pair the owner (terminal only)")
    init.add_argument("--state", type=Path, required=True, metavar="DIR")
    init.add_argument(
        "--rebind", action="store_true", help="replace the owner or token; closes old questions"
    )

    run_ = actions.add_parser("run", help="serve MCP processes and receive answers")
    run_.add_argument("--state", type=Path, required=True, metavar="DIR")
    run_.add_argument("--socket", type=Path, required=True, metavar="PATH")

    status = actions.add_parser("status", help="show counts without any content")
    status.add_argument("--state", type=Path, required=True, metavar="DIR")


def _report(event: str, **fields: object) -> None:
    (logger.info if event == "poll_restored" else logger.warning)(event, **fields)


def run(args: argparse.Namespace, environment: Environment | None = None) -> int:
    private_umask()
    env = environment or Environment()
    try:
        match args.bot_command:
            case "init":
                return asyncio.run(_init(args.state, args.rebind, env))
            case "run":
                log.configure("bot")
                stop_with_supervisor()
                importlib.import_module("tg_folder.adapters.bot_api")  # needs the extra
                return asyncio.run(_run(args.state, args.socket, env))
            case _:
                directory = check_private_dir(args.state)
                print(json.dumps(journal.counts(directory, int(env.clock()))))
                return 0
    except KeyboardInterrupt:
        print("Cancelled.", file=sys.stderr)
        return 130
    except ToolError as exc:
        return _fail(exc.code, exc.hint)
    except (Refused, UnsafePath) as exc:
        return _fail("refused", str(exc))
    except ModuleNotFoundError as exc:
        if exc.name != "httpx2":
            raise
        hint = "Install the `bot` extra, for example `uv sync --extra bot`."
        return _fail("missing_extra", hint)
    except sqlite3.Error, OSError:
        return _fail("io_error", "The state directory or the socket cannot be used.")
    except Exception as exc:  # a traceback could quote private data
        return _fail("internal", f"Unexpected {type(exc).__name__}.")


def _fail(code: str, hint: str) -> int:
    log.fail(code, hint)
    return exit_status(code)


def _client(token: str, env: Environment) -> BotApi:
    from tg_folder.adapters.bot_api import BASE_URL, BotApi

    return BotApi(token, base_url=env.base_url or BASE_URL)


# bot run


async def _run(state: Path, socket: Path, env: Environment) -> int:
    task = asyncio.current_task()
    assert task is not None  # noqa: S101 - always inside asyncio.run
    loop = asyncio.get_running_loop()
    for number in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(number, task.cancel)
    try:
        await _serve(check_private_dir(state), socket, env)
    except asyncio.CancelledError:
        logger.info("stopped")
    return 0


async def _serve(directory: Path, socket: Path, env: Environment) -> None:
    from tg_folder.domains.entities import bot as api
    from tg_folder.domains.entities.bot import WebhookSet, WrongBot
    from tg_folder.domains.use_cases.ask_owner import OPERATIONS, Broker

    with journal.lock(directory):
        token = journal.load_token(directory)
        store = journal.Store(directory)
        try:
            binding = store.binding()
            if binding is None:
                raise ToolError("auth_required", "Run `tg-folder bot init` in a terminal first.")
            if journal.token_bot_id(token) != binding.bot_id:
                raise Refused("the token belongs to another bot; run `bot init --rebind`")
            async with _client(token, env) as client:
                broker = Broker(
                    client,
                    store,
                    binding,
                    report=_report,
                    clock=env.clock,
                    monotonic=env.monotonic,
                )
                try:
                    await broker.check()
                except WebhookSet:
                    raise Refused(_WEBHOOK) from None
                except WrongBot:
                    raise Refused("the token belongs to another bot") from None
                except api.Unauthorized:
                    raise Refused(_BAD_TOKEN) from None
                except api.ApiError as exc:
                    # Stored answers stay readable; polling repeats the check.
                    _report("check_failed", reason=type(exc).__name__)
                server = ipc.Server(socket, broker.handle, OPERATIONS)
                await server.start()
                logger.info("ready")
                try:
                    await broker.run()
                finally:
                    await broker.close()
                    await server.close()
        finally:
            store.close()


_WEBHOOK = "the bot has a webhook, so another service receives its updates; it was left unchanged"
_BAD_TOKEN = "Telegram does not accept the token"  # noqa: S105 - a message


# bot init


async def _init(state: Path, rebind: bool, env: Environment) -> int:
    from tg_folder.domains.entities import bot as api

    console = env.console
    if not console.interactive():
        raise Refused("`bot init` needs an interactive terminal")
    directory = make_private_dir(state)
    with journal.lock(directory):
        store = journal.Store(directory)
        try:
            if store.binding() is not None and not rebind:
                raise Refused("an owner is already paired; use --rebind to replace")
            token = console.secret("Bot token (hidden): ").strip()
            bot_id = journal.token_bot_id(token)
            if bot_id is None:
                raise Refused("this is not a bot token")
            async with _client(token, env) as client:
                try:
                    if await client.get_me() != bot_id:
                        raise Refused(_BAD_TOKEN)
                    if await client.has_webhook():
                        raise Refused(_WEBHOOK)
                    owner = await _pair(client, store, bot_id, env)
                except api.Unauthorized:
                    raise Refused(_BAD_TOKEN) from None
                except api.Conflict:
                    raise Refused("another process receives the updates of this bot") from None
                except api.ApiError as exc:
                    raise Refused(f"Telegram request failed: {type(exc).__name__}") from None
            console.show(f"Bot ID:  {bot_id}")
            console.show(f"User ID: {owner}")
            console.show(f"Chat ID: {owner} (private)")
            if not console.agrees("Pair this user?"):
                raise Refused("not confirmed; nothing was changed")
            if env.before_saving:
                env.before_saving(bot_id)
            journal.save_token(directory, token)
            store.bind(bot_id, owner, owner, int(env.clock()))
        finally:
            store.close()
    console.show("Paired.")
    if env.before_saving is None:
        console.show("Start `tg-folder bot run`.")
        console.show(f'To hide this dialog from the reader, add "user:{bot_id}" to "excluded".')
    return 0


async def _pair(client: BotApi, store: journal.Store, bot_id: int, env: Environment) -> int:
    """Wait for `/start CODE` in a private chat. Returns the user ID, which is also the chat ID."""
    from tg_folder.domains.entities import bot as api
    from tg_folder.domains.use_cases.ask_owner import digest, private_text

    async def receive(wait_s: int) -> list[dict[str, Any]]:
        now = int(env.clock())
        updates = await client.get_updates(store.next_offset(bot_id, now), wait_s=wait_s)
        # The previous owner may still answer until the new one is confirmed.
        store.apply(bot_id, digest(updates, bot_id, store.binding()), now)
        return updates

    while await receive(0):
        pass  # messages sent before the code existed prove nothing

    code = secrets.token_hex(10)
    deadline = env.monotonic() + PAIRING_S
    env.console.show(f"Within {PAIRING_S // 60} minutes send this to the bot in a private chat:")
    env.console.show(f"/start {code}")
    wrong = 0
    while (left := deadline - env.monotonic()) > 0:
        try:
            updates = await receive(max(1, min(30, int(left))))
        except api.NotSent, api.Uncertain:
            await asyncio.sleep(2)
            continue
        except api.RetryAfter as exc:
            await asyncio.sleep(exc.seconds)
            continue
        if env.monotonic() >= deadline:
            break
        for update in updates:
            typed = private_text(update.get("message"))
            if typed is None:
                continue
            command, _, received = typed[1].strip().partition(" ")
            if command != "/start" or not received:
                continue  # Telegram sends a bare /start when a chat is opened
            if hmac.compare_digest(received.strip().encode("utf-8", "replace"), code.encode()):
                return typed[0]
            wrong += 1
            if wrong >= MAX_WRONG_CODES:
                raise Refused("too many wrong codes; run `bot init` again")
    raise Refused("the pairing code has expired; run `bot init` again")
