"""Ask an indexed server one question through a real MCP client.

Usage: python examples/ask.py /path/to/tg-folder INDEX_DIR QUERY
"""

import asyncio
import json
import sys

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


async def ask(binary: str, index: str, query: str) -> None:
    server = StdioServerParameters(
        command=binary, args=["serve", "--mode", "indexed", "--index", index]
    )
    async with stdio_client(server) as streams, ClientSession(*streams) as session:
        await session.initialize()
        found = await session.call_tool("tg_search", {"query": query})
        result = json.loads(found.content[0].text)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        if result.get("items"):
            best = result["items"][0]
            around = await session.call_tool(
                "tg_context", {"chat": best["chat"], "message_id": best["message_id"]}
            )
            print(json.dumps(json.loads(around.content[0].text), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    if len(sys.argv) != 4:
        raise SystemExit(__doc__)
    asyncio.run(ask(*sys.argv[1:]))
