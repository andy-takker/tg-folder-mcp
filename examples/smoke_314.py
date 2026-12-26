"""Local compatibility probe only. No account, Bot API calls or external network."""
import asyncio
import sqlite3
import sys
from importlib.metadata import version
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.server.mcpserver import MCPServer
from telethon import TelegramClient

server = MCPServer("compatibility-probe")


@server.tool()
def probe(query: str) -> str:
    """Search one synthetic row using SQLite FTS5."""
    db = sqlite3.connect(":memory:")
    try:
        db.execute("CREATE VIRTUAL TABLE msgs USING fts5(body)")
        db.execute("INSERT INTO msgs VALUES (?)", ("API-314. Правки",))
        return db.execute(
            "SELECT body FROM msgs WHERE msgs MATCH ? LIMIT 1", (query,)
        ).fetchone()[0]
    finally:
        db.close()


async def run() -> None:
    assert sys.version_info[:2] == (3, 14)
    assert callable(TelegramClient.iter_download)
    params = StdioServerParameters(
        command=sys.executable, args=[str(Path(__file__).resolve()), "--server"]
    )
    async with asyncio.timeout(30):
        async with stdio_client(params) as (reader, writer):
            async with ClientSession(reader, writer) as session:
                await session.initialize()
                assert [t.name for t in (await session.list_tools()).tools] == ["probe"]
                result = await session.call_tool("probe", {"query": "правки"})
                assert not result.is_error and "API-314" in result.content[0].text
    print(sys.version.split()[0], sqlite3.sqlite_version, version("mcp"), version("telethon"), "OK")


if __name__ == "__main__":
    if sys.argv[1:] == ["--server"]:
        server.run(transport="stdio")
    else:
        asyncio.run(run())
