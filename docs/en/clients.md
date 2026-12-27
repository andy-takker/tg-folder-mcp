# Connect a client

An **MCP client** is the program your agent runs in. It starts the server itself, with the command `tg-folder serve work`. You add one entry to its configuration.

`tg-folder setup work` prints this entry with your paths, in the format of OMP and Claude Code. Run it again whenever you need the entry; it changes nothing.

In the examples replace `/path/to/tg-folder` with the output of `which tg-folder`, and `work` with the name of your instance.

Three rules for every client:

- **Never put a token, an API hash or a session into the configuration.** The server does not need them.
- Do not commit the entry with your paths to a shared repository.
- `tg-folder start work` must be running. The client starts only the reading part.

If you set `TG_FOLDER_HOME`, the client needs it too. `setup` adds it to the entry it prints.

## Claude Code

Add the server for all your projects:

```sh
claude mcp add-json --scope user tg-work '{"type":"stdio","command":"/path/to/tg-folder","args":["serve","work"],"timeout":1860000}'
```

Without `--scope user` the server is available only in the current project. Claude Code stores both kinds in `~/.claude.json`.

You can also write it to the file `.mcp.json` in the root of a project. Claude Code then asks you to approve the server when it starts there:

```json
{
  "mcpServers": {
    "tg-work": {
      "type": "stdio",
      "command": "/path/to/tg-folder",
      "args": ["serve", "work"],
      "timeout": 1860000
    }
  }
}
```

**Long calls.** `timeout` is in milliseconds and limits a whole call. `tg_wait` may wait for your answer for up to 1800 seconds, so the entry allows 1860. Without `timeout`, Claude Code ends a call after 30 minutes without a response or progress.

**Permissions.** In a normal session Claude Code asks before it uses a tool, and you can allow it permanently. A non-interactive run cannot ask and refuses. Allow the tools in `~/.claude/settings.json`, or in `.claude/settings.local.json` of the project:

```json
{
  "enabledMcpjsonServers": ["tg-work"],
  "permissions": {
    "allow": [
      "mcp__tg-work__tg_chats",
      "mcp__tg-work__tg_recent",
      "mcp__tg-work__tg_search",
      "mcp__tg-work__tg_context",
      "mcp__tg-work__tg_notify",
      "mcp__tg-work__tg_ask",
      "mcp__tg-work__tg_wait"
    ]
  }
}
```

`enabledMcpjsonServers` approves the server from `.mcp.json`. Leave out the tools that you want to confirm each time.

To allow downloads too, add `mcp__tg-work__tg_attachments`, `mcp__tg-work__tg_download` and `mcp__tg-work__tg_transfer`.

**Check.** `claude mcp get tg-work` must report that it is connected. Inside a session, `/mcp` lists the tools.

Documentation: [MCP in Claude Code](https://code.claude.com/docs/en/mcp).

## Codex

Add this to `~/.codex/config.toml`. A project that you trust can have its own `.codex/config.toml`.

```toml
[mcp_servers.tg-work]
command = "/path/to/tg-folder"
args = ["serve", "work"]
tool_timeout_sec = 1860
```

**Long calls.** `tool_timeout_sec` is in seconds. The documentation gives 60 as the default; Codex 0.180.0 was observed to stop a call after 300. Without the setting, long waits for your answer fail.

**Permissions.** A non-interactive run of Codex 0.180.0 refuses tools that send or write something until you allow them:

```toml
[mcp_servers.tg-work.tools.tg_notify]
approval_mode = "approve"

[mcp_servers.tg-work.tools.tg_ask]
approval_mode = "approve"
```

For file downloads add the same for `tg_download` and `tg_transfer`.

If you use `TG_FOLDER_HOME`:

```toml
[mcp_servers.tg-work.env]
TG_FOLDER_HOME = "/path/to/instances"
```

**Check.** `codex mcp list` shows the server. Inside a session, `/mcp` shows the active ones.

Documentation: [MCP in Codex](https://developers.openai.com/codex/mcp).

## OMP

Add the entry to one of these files:

| Where it applies | File |
|---|---|
| One project | `.omp/mcp.json` in the project |
| All projects | `~/.omp/agent/mcp.json` |
| One OMP profile | `~/.omp/profiles/NAME/agent/mcp.json` |

```json
{
  "mcpServers": {
    "tg-work": {
      "command": "/path/to/tg-folder",
      "args": ["serve", "work"],
      "timeout": 1860000
    }
  }
}
```

If the file already has servers, add `tg-work` next to them.

**Long calls.** `timeout` is in milliseconds. With its default settings, OMP 19.8.14 runs MCP tools as commands of its shell. Then three other limits apply: a call goes to the background after 60 seconds, ends after 300 seconds whatever `timeout` says, and output lines longer than 768 bytes are cut. There are two ways out, and both were tried:

- Set `tools.commands: false` in the OMP settings. Tools are called directly, and long waits and long texts work. This changes the behaviour of your other MCP servers too.
- Keep the default and let the agent wait in parts of up to 240 seconds. `tools.outputMaxColumns: 0` stops the cutting of long lines.

**Permissions.** If OMP asks before every tool, allow the ones you trust in `tools.approval`, for example `mcp__tg_work_tg_ask: allow`.

**Check.** Run `/mcp reload`, then `/mcp list`. You should see 7 tools, or 10 with a bot.

Documentation: [MCP in OMP](https://omp.sh/docs/mcp).

## Other clients

> **Not verified.** The server uses standard MCP over stdio, so other clients should work, but nobody has tried them with this project.

Many clients read this form:

```json
{
  "mcpServers": {
    "tg-work": {
      "command": "/path/to/tg-folder",
      "args": ["serve", "work"]
    }
  }
}
```

Look up how your client limits the length of a call. If the limit is below 40 seconds, tell the agent to pass a smaller `wait_s` to `tg_wait` and to repeat the call.

## Check that it works

Ask the agent: "List the chats you can read in Telegram." It should call `tg_chats` and show the chats of your folder. Then ask for the messages of the last 24 hours.

| What you see | What it means |
|---|---|
| 4 tools | Files are switched off and no bot is paired |
| 7 tools | Reading and files, or reading and the bot |
| 10 tools | Reading, files and the bot |
| `index_expired` | `tg-folder start` is not running, has not finished its first check, or its updates fail. Look at its log |
| No tools at all | The path in `command` is wrong. Run it yourself: `/path/to/tg-folder doctor work` |

After you pair a bot or switch files on or off, restart the server in the client, so that it shows the new set of tools.

The repository contains the same files as [examples](https://github.com/andy-takker/tg-folder-mcp/tree/master/examples).

Next: [Everyday use](everyday-use.md).
