"""The local socket through which MCP processes ask the collector for attachments."""

from pathlib import Path
from typing import Any

from tg_folder.adapters import ipc
from tg_folder.domains.entities.errors import ToolError
from tg_folder.domains.use_cases.transfer_files import OPERATIONS, TransferManager


async def serve_transfers(manager: TransferManager, socket: Path) -> ipc.Server:
    """Start the socket. The caller closes the server before the manager."""

    async def answer(op: str, args: dict[str, Any], profile: str | None) -> ipc.Reply:
        if profile != manager.profile_id:
            raise ToolError("transfer_unavailable")
        return await manager.handle(op, args)

    server = ipc.Server(socket, answer, OPERATIONS)
    await server.start()
    return server
