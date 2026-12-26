# Claude Code

Merge the `tg-work` entry of [mcp.json](mcp.json) into `.mcp.json` of your project (do not commit
the real paths), or pass the object to `claude mcp add-json tg-work '…'`. Replace every `/ABS`
prefix with an absolute path outside your worktrees. Never put tokens or session data here.

Replace `PROJECT` with a short project name, it starts every bot message. Drop `--bot-socket` with its label or `--transfer-socket` with its path when you do not run that process.

`timeout` is in milliseconds and caps a whole tool call. `tg_wait` may wait up to 1800 seconds, so
the example allows 1860. Without a per-server `timeout`, Claude Code fails a stdio tool call that
has sent neither a response nor progress for 30 minutes
(`CLAUDE_CODE_MCP_TOOL_IDLE_TIMEOUT`); a longer per-server `timeout` extends that idle limit too.

## Approvals for the bot tools

A non-interactive run cannot ask for permission, so without it Claude Code 2.1.358 refuses
`tg_ask` and nothing reaches you. If the agent may message you without asking each time, merge
[settings.json](settings.json) into `~/.claude/settings.json` or the untracked
`.claude/settings.local.json` of your project. `enabledMcpjsonServers` approves the project server
of `.mcp.json`. The read tools and downloads (`mcp__tg-work__tg_search`,
`mcp__tg-work__tg_download`, …) need their own entries in such a run too.

See [the Claude Code MCP documentation](https://code.claude.com/docs/en/mcp).
