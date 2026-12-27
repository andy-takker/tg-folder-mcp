# Claude Code

`tg-folder setup work` prints this entry with your paths. `work` is the name of the instance. Never put tokens or session data here.

| File | Use |
|---|---|
| [mcp.json](mcp.json) | The server. Merge it into `.mcp.json` of your project and do not commit the real paths, or pass the inner object to `claude mcp add-json tg-work '…'` |
| [settings.json](settings.json) | Permission for the bot tools. Merge it into `~/.claude/settings.json` or the untracked `.claude/settings.local.json` of your project |

`timeout` is in milliseconds and caps a whole tool call. `tg_wait` may wait up to 1800 seconds, so the example allows 1860. Without a `timeout` for the server, Claude Code fails a call that has sent neither a response nor progress for 30 minutes (`CLAUDE_CODE_MCP_TOOL_IDLE_TIMEOUT`).

## Approvals

A non-interactive run cannot ask for permission, so without [settings.json](settings.json) Claude Code 2.1.358 refuses `tg_ask` and nothing reaches you. Merge it only if the agent may message you without asking each time. `enabledMcpjsonServers` approves the server of `.mcp.json`.

In such a run the reading tools and downloads (`mcp__tg-work__tg_search`, `mcp__tg-work__tg_download`, …) need entries of their own.

More: [Connect a client](../../docs/en/clients.md#claude-code), [Claude Code documentation](https://code.claude.com/docs/en/mcp).
