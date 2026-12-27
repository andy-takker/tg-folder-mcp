"""Command line. Every command imports only what it needs, so a reader runs without extras."""

import argparse
import asyncio
import json
import os
import re
import sys
from collections.abc import Callable
from dataclasses import asdict
from pathlib import Path
from typing import TYPE_CHECKING, Any, Never

from tg_folder.adapters.storage.private_files import UnsafePath, private_umask
from tg_folder.domains.entities.errors import SourceError, ToolError, tool_error
from tg_folder.domains.entities.index import MAX_HISTORY_DAYS
from tg_folder.runtime import INSTALL, Runtime, exit_status, stop_with_supervisor

if TYPE_CHECKING:
    from tg_folder.domains.entities.download import Limits
    from tg_folder.presentors.mcp.app import ServeOptions

FAILED, USAGE, INTERRUPTED = 1, 2, 130
# Import name of an optional dependency -> the extra that provides it.
EXTRAS = {"telethon": "telegram", "cryptg": "telegram", "httpx2": "bot"}


class Parser(argparse.ArgumentParser):
    """Never repeats argument values: a secret typed by mistake must not reach a log."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **{"allow_abbrev": False, **kwargs})

    def error(self, message: str) -> Never:
        named = re.match(r"argument (--[a-z-]+)", message)
        if message.startswith("the following arguments are required: "):
            self.reject(message)
        self.reject(f"check {named[1]}" if named else "unknown or misplaced argument")

    def reject(self, reason: str) -> Never:
        self.print_usage(sys.stderr)
        self.exit(USAGE, f"error: invalid_argument: {reason}\n")


def _bounded(low: int, high: int | None = None) -> Callable[[str], int]:
    def number(value: str) -> int:
        result = int(value)
        if result < low or (high is not None and result > high):
            raise ValueError
        return result

    return number


def _add_limits(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--max-file-bytes", type=_bounded(1), metavar="N")
    parser.add_argument("--quota-bytes", type=_bounded(1), metavar="N")
    parser.add_argument("--reserve-bytes", type=_bounded(0), metavar="N")


def _parser(*, with_bot: bool) -> Parser:
    parser = Parser(prog="tg-folder", description="Read-only MCP server for one Telegram folder")
    commands = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")

    setup = commands.add_parser("setup", help="connect an account, a folder and a bot")
    setup.add_argument("name", metavar="NAME", help="your name for this instance, such as work")
    setup.add_argument("--sign-in-again", action="store_true", help="replace the Telegram session")
    setup.add_argument("--pair-again", action="store_true", help="replace the bot or its owner")

    for command, text in (
        ("start", "run everything an instance needs"),
        ("folder", "select another Telegram folder without signing in again"),
        ("chats", "hide chats of the folder from the agent, or show them again"),
        ("settings", "show the settings and the path of their file"),
    ):
        named = commands.add_parser(command, help=text)
        named.add_argument("name", nargs="?", metavar="NAME", help="may be omitted if only one")

    autostart = commands.add_parser("autostart", help="run `start` after every login, macOS only")
    autostart.add_argument("action", choices=("on", "off", "status"))
    autostart.add_argument("name", nargs="?", metavar="NAME", help="may be omitted if only one")

    # The commands below name every path themselves; containers and scripts use them.
    init = commands.add_parser("init", help="sign in and choose a folder, interactive only")
    init.add_argument("--profile", type=Path, required=True, metavar="DIR")
    init.add_argument("--force", action="store_true", help="replace an existing profile")

    doctor = commands.add_parser("doctor", help="check local files without network access")
    doctor.add_argument("name", nargs="?", metavar="NAME")
    doctor.add_argument("--profile", type=Path, metavar="DIR")
    doctor.add_argument("--index", type=Path, metavar="DIR")

    demo = commands.add_parser("demo", help="create a synthetic index in an empty directory")
    demo.add_argument("--index", type=Path, required=True, metavar="DIR")
    demo.add_argument("--language", choices=("ru", "en"), default="ru", help="of the messages")

    serve = commands.add_parser("serve", help="run the MCP server on stdio")
    serve.add_argument("name", nargs="?", metavar="NAME", help="an instance made by setup")
    serve.add_argument("--mode", choices=("live", "indexed"), help="needed without NAME")
    serve.add_argument("--profile", type=Path, metavar="DIR", help="live only")
    serve.add_argument("--index", type=Path, metavar="DIR", help="indexed only")
    serve.add_argument("--downloads", type=Path, metavar="DIR", help="live: enable attachments")
    serve.add_argument(
        "--transfer-socket", type=Path, metavar="PATH", help="indexed: enable attachments via sync"
    )
    serve.add_argument("--bot-socket", type=Path, metavar="PATH", help="enable the bot tools")
    serve.add_argument(
        "--bot-label", metavar="TEXT", help="project prefix, the current directory name by default"
    )
    _add_limits(serve)

    sync = commands.add_parser("sync", help="update the local text index")
    sync.add_argument("--profile", type=Path, required=True, metavar="DIR")
    sync.add_argument("--index", type=Path, required=True, metavar="DIR")
    sync.add_argument("--watch", type=_bounded(1), metavar="SECONDS", help="repeat after a pause")
    days = _bounded(1, MAX_HISTORY_DAYS)
    sync.add_argument("--retention-days", type=days, default=14, metavar="DAYS")
    sync.add_argument("--downloads", type=Path, metavar="DIR")
    sync.add_argument("--transfer-socket", type=Path, metavar="PATH")
    _add_limits(sync)

    purge = commands.add_parser("purge", help="delete the local text index")
    purge.add_argument("--index", type=Path, required=True, metavar="DIR")
    purge.add_argument("--yes", action="store_true", help="skip the typed confirmation")

    if with_bot:
        from tg_folder.presentors.cli import bot as bot_command

        bot_command.add_parser(commands)
    else:
        commands.add_parser("bot", help="owner notifications and questions")
    return parser


def build_parser() -> Parser:
    """The complete parser. `check_args` applies the rules argparse cannot express."""
    return _parser(with_bot=True)


def check_args(parser: Parser, args: argparse.Namespace) -> None:
    """Reject inconsistent combinations with exit status 2."""
    problem = _problem(args)
    if problem:
        parser.reject(problem)


def _problem(args: argparse.Namespace) -> str | None:
    match args.command:
        case "doctor" if bool(args.name) == bool(args.profile or args.index):
            return "doctor needs either NAME or --profile, --index or both"
        case "serve":
            return _serve_problem(args)
        case "sync":
            return _sync_problem(args)
        case _:
            return None


def _serve_problem(args: argparse.Namespace) -> str | None:
    if args.name is not None:
        given = {name for name, value in vars(args).items() if value is not None}
        return "NAME replaces all options of serve" if given - {"command", "name"} else None
    if args.mode is None:
        return "serve needs NAME or --mode"
    if args.mode == "live":
        needed, foreign = "profile", ("index", "transfer_socket")
    else:
        needed, foreign = "index", ("profile", "downloads")
    if getattr(args, needed) is None:
        return f"--mode {args.mode} needs --{needed}"
    for name in foreign:
        if getattr(args, name) is not None:
            return f"--{name.replace('_', '-')} does not work with --mode {args.mode}"
    if args.bot_label is not None and args.bot_socket is None:
        return "--bot-label needs --bot-socket"
    return _limits_problem(args) or _nested(args.profile, args.downloads)


def _sync_problem(args: argparse.Namespace) -> str | None:
    if (args.downloads is None) != (args.transfer_socket is None):
        return "--downloads and --transfer-socket work only together"
    if args.downloads and args.watch is None:
        return "--downloads needs --watch, otherwise nobody serves the socket"
    return _limits_problem(args) or _nested(args.profile, args.index, args.downloads)


def _limits_problem(args: argparse.Namespace) -> str | None:
    limits = (args.max_file_bytes, args.quota_bytes, args.reserve_bytes)
    if args.downloads is None and any(value is not None for value in limits):
        return "download limits need --downloads"
    return None


def _nested(*paths: Path | None) -> str | None:
    """The session, the index and the downloads have different readers."""
    known = [path.resolve() for path in paths if path is not None]
    for i, first in enumerate(known):
        for second in known[i + 1 :]:
            if first.is_relative_to(second) or second.is_relative_to(first):
                return "profile, index and downloads must be separate directories"
    return None


def _init(args: argparse.Namespace, runtime: Runtime) -> int:
    from tg_folder.presentors.cli.init import run_init

    return asyncio.run(run_init(args.profile, force=args.force))


def _setup(args: argparse.Namespace, runtime: Runtime) -> int:
    from tg_folder.config import new_instance
    from tg_folder.presentors.cli.setup import run_setup

    return run_setup(
        new_instance(args.name), sign_in_again=args.sign_in_again, pair_again=args.pair_again
    )


def _start(args: argparse.Namespace, runtime: Runtime) -> int:
    from tg_folder.config import find_instance
    from tg_folder.presentors.cli.start import run_start

    instance = find_instance(args.name)
    return asyncio.run(run_start(instance, runtime))


def _autostart(args: argparse.Namespace, runtime: Runtime) -> int:
    from tg_folder.config import find_instance, new_instance
    from tg_folder.presentors.cli.autostart import run_autostart

    # An agent outlives a directory that was removed by hand, and must still go away.
    removable = args.action == "off" and args.name is not None
    instance = new_instance(args.name) if removable else find_instance(args.name)
    return run_autostart(args.action, instance, runtime)


def _folder(args: argparse.Namespace, runtime: Runtime) -> int:
    from tg_folder.config import find_instance
    from tg_folder.presentors.cli.init import run_folder

    instance = find_instance(args.name)
    return asyncio.run(
        run_folder(instance.private, instance.index, open_source=runtime.open_source)
    )


def _chats(args: argparse.Namespace, runtime: Runtime) -> int:
    from tg_folder.config import find_instance
    from tg_folder.presentors.cli.access import run_chats

    return asyncio.run(run_chats(find_instance(args.name), open_source=runtime.open_source))


def _settings(args: argparse.Namespace, runtime: Runtime) -> int:
    from tg_folder.config import find_instance

    instance = find_instance(args.name)
    instance.create()
    print(instance.settings_file)
    settings = asdict(instance.settings())
    for section, values in settings.items():
        for name, value in values.items():
            print(f"{section}.{name} = {json.dumps(value, ensure_ascii=False)}")
    return 0


def _doctor(args: argparse.Namespace, runtime: Runtime) -> int:
    from tg_folder.presentors.cli.doctor import run_doctor

    if args.name is not None:
        from tg_folder.config import find_instance

        instance = find_instance(args.name)
        instance.settings()  # a wrong value stops `start` as well
        return run_doctor(instance.private, instance.index, runtime.clock())
    return run_doctor(args.profile, args.index, runtime.clock())


def _demo(args: argparse.Namespace, runtime: Runtime) -> int:
    from tg_folder.presentors.cli.demo import create_demo

    create_demo(args.index, runtime.clock(), args.language)
    print("ok: synthetic index created")
    return 0


def _serve(args: argparse.Namespace, runtime: Runtime) -> int:
    from tg_folder.presentors.mcp.app import ServeOptions, run_serve

    if args.name is not None:
        return asyncio.run(run_serve(_instance_options(args.name), runtime))
    options = ServeOptions(
        mode=args.mode,
        profile=args.profile,
        index=args.index,
        downloads=args.downloads,
        limits=_limits(args),
        transfer_socket=args.transfer_socket,
        bot_socket=args.bot_socket,
        # A label is shown in Telegram, so it never contains a full path.
        bot_label=Path(args.bot_label or Path.cwd()).name,
    )
    return asyncio.run(run_serve(options, runtime))


def _instance_options(name: str) -> ServeOptions:
    from tg_folder.config import find_instance
    from tg_folder.presentors.mcp.app import ServeOptions

    instance = find_instance(name)
    settings = instance.settings()
    return ServeOptions(
        mode="indexed",
        index=instance.index,
        transfer_socket=instance.files_socket if settings.files.enabled else None,
        bot_socket=instance.bot_socket if instance.paired and settings.bot.enabled else None,
        bot_label=settings.bot.label or name,
    )


def _limits(args: argparse.Namespace) -> Limits:
    from tg_folder.domains.entities.download import Limits

    given = {
        "max_file": args.max_file_bytes,
        "quota": args.quota_bytes,
        "reserve": args.reserve_bytes,
    }
    return Limits(**{name: value for name, value in given.items() if value is not None})


def _sync(args: argparse.Namespace, runtime: Runtime) -> int:
    from tg_folder.presentors.cli.sync import run_sync

    stop_with_supervisor()
    return asyncio.run(
        run_sync(
            args.profile,
            args.index,
            watch=args.watch,
            retention_days=args.retention_days,
            downloads=args.downloads,
            transfer_socket=args.transfer_socket,
            limits=_limits(args),
            runtime=runtime,
        )
    )


def _purge(args: argparse.Namespace, runtime: Runtime) -> int:
    from tg_folder.adapters.index.maintenance import purge

    if not args.yes:
        print("This deletes the local text index. Type purge to continue: ", end="", flush=True)
        if sys.stdin.readline().strip() != "purge":
            print("cancelled", file=sys.stderr)
            return FAILED
    purge(args.index)
    print("ok: index deleted")
    return 0


def _bot(args: argparse.Namespace, runtime: Runtime) -> int:
    from tg_folder.presentors.cli import bot as command

    return command.run(args)


COMMANDS: dict[str, Callable[[argparse.Namespace, Runtime], int]] = {
    "setup": _setup,
    "start": _start,
    "autostart": _autostart,
    "folder": _folder,
    "chats": _chats,
    "settings": _settings,
    "init": _init,
    "doctor": _doctor,
    "demo": _demo,
    "serve": _serve,
    "sync": _sync,
    "purge": _purge,
    "bot": _bot,
}


def _fail(code: str, hint: str) -> int:
    from tg_folder.presentors.log import fail

    fail(code, hint)
    return exit_status(code)


def _run(argv: list[str], runtime: Runtime) -> int:
    parser = _parser(with_bot=argv[:1] == ["bot"])
    args = parser.parse_args(argv)
    check_args(parser, args)
    return COMMANDS[args.command](args, runtime)


def main(argv: list[str] | None = None, runtime: Runtime | None = None) -> int:
    private_umask()
    try:
        return _run(sys.argv[1:] if argv is None else argv, runtime or Runtime())
    except KeyboardInterrupt:
        return INTERRUPTED
    except ToolError as exc:
        return _fail(exc.code, exc.hint)
    except SourceError as exc:
        error = tool_error(exc)
        return _fail(error.code, error.hint)
    except UnsafePath as exc:
        # The part after the colon is the path itself.
        return _fail("unsafe_path", str(exc).split(":")[0])
    except ModuleNotFoundError as exc:
        extra = EXTRAS.get((exc.name or "").split(".")[0])
        if extra is None:
            return _fail("internal", "The installation is incomplete.")
        return _fail("missing_extra", f"The extra `{extra}` is missing. {INSTALL}")
    except OSError as exc:
        return _fail("io_error", os.strerror(exc.errno) if exc.errno else "File operation failed.")
    except Exception as exc:
        # The text of an unexpected exception may quote chat content or a secret.
        return _fail("internal", f"Unexpected {type(exc).__name__}.")
