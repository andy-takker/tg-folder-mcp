"""`tg-folder serve`: connects the MCP server to its backend, downloads and bot."""

import contextlib
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from tg_folder.adapters import ipc
from tg_folder.adapters.storage.profile import load_profile, lock_profile
from tg_folder.domains.entities.download import Limits
from tg_folder.domains.entities.errors import ToolError
from tg_folder.domains.interfaces.backend import IBackend
from tg_folder.domains.services.policy import clean_label
from tg_folder.presentors.mcp.server import (
    Identity,
    Port,
    build_server,
    serve_stdio,
    silence_libraries,
)
from tg_folder.runtime import Runtime

WAIT_MARGIN_S = 15
SEND_TIMEOUT_S = 60  # the bot sends one message per second and waits for Telegram


@dataclass(frozen=True, slots=True)
class ServeOptions:
    mode: Literal["live", "indexed"]
    profile: Path | None = None
    index: Path | None = None
    downloads: Path | None = None
    limits: Limits = field(default_factory=Limits)
    transfer_socket: Path | None = None
    bot_socket: Path | None = None
    bot_label: str = ""


async def _profile_id(identity: Identity, unavailable: str) -> str:
    """An index can be unreadable for a while, for example before the first sync."""
    try:
        return await identity()
    except ToolError as exc:
        raise ToolError(unavailable, exc.hint) from None


def _transfer_port(socket: Path, identity: Identity) -> Port:
    async def call(op: str, args: dict[str, Any]) -> dict[str, Any]:
        profile = await _profile_id(identity, "transfer_unavailable")
        return await ipc.request(socket, op, args, profile=profile)

    return call


def _bot_port(socket: Path, identity: Identity) -> Port:
    async def call(op: str, args: dict[str, Any]) -> dict[str, Any]:
        profile = await _profile_id(identity, "bot_unavailable")
        waiting = op == "wait"
        try:
            return await ipc.request(
                socket,
                op,
                args,
                profile=profile,
                timeout=args["wait_s"] + WAIT_MARGIN_S if waiting else SEND_TIMEOUT_S,
                unavailable="bot_unavailable",
                interrupted=None if waiting else "delivery_unknown",
            )
        except ToolError as exc:
            # The bot may still deliver the message, so the agent must not send it again.
            if exc.code == "timeout" and not waiting:
                raise ToolError("delivery_unknown") from None
            raise

    return call


async def run_serve(options: ServeOptions, runtime: Runtime) -> int:
    silence_libraries()
    transfer: Port | None = None
    backend: IBackend
    async with contextlib.AsyncExitStack() as stack:
        if options.mode == "live":
            assert options.profile is not None  # noqa: S101 - guaranteed by the CLI
            profile = load_profile(options.profile)
            stack.enter_context(lock_profile(profile.path))
            source = runtime.open_source(profile)
            from tg_folder.adapters.telegram.live_backend import LiveBackend

            backend = LiveBackend(
                source,
                profile,
                include_media=options.downloads is not None,
                clock=runtime.clock,
            )
            stack.push_async_callback(backend.close)  # closes the source too
            if options.downloads:
                from tg_folder.adapters.storage.downloads import Downloads
                from tg_folder.domains.use_cases.transfer_files import TransferManager

                manager = TransferManager(
                    source,
                    profile,
                    Downloads(options.downloads, options.limits),
                    limits=options.limits,
                    clock=runtime.clock,
                )
                stack.push_async_callback(manager.close)
                transfer = manager.handle

            async def identity() -> str:
                return profile.profile_id

        else:
            assert options.index is not None  # noqa: S101 - guaranteed by the CLI
            from tg_folder.adapters.index.maintenance import IndexBackend

            backend = index = IndexBackend(options.index, clock=runtime.clock)
            identity = index.profile_id
            stack.push_async_callback(backend.close)
            if options.transfer_socket:
                transfer = _transfer_port(options.transfer_socket, identity)

        server = build_server(
            backend,
            transfer=transfer,
            bot=_bot_port(options.bot_socket, identity) if options.bot_socket else None,
            clock=runtime.clock,
            bot_label=clean_label(options.bot_label, 64) or "project",
        )
        interrupted = await serve_stdio(server)
    if interrupted:
        os._exit(0)
    return 0
