# OMP

`tg-folder setup work` prints this entry with your paths. `work` is the name of the instance. Never put tokens or session data here.

| File | Use |
|---|---|
| [indexed.json](indexed.json) | The usual entry. Needs `tg-folder start work` or `tg-folder autostart on work` |
| [live.json](live.json) | [Live mode](../../docs/en/how-it-works.md#live-mode): asks Telegram on every call. The profile is made with `tg-folder init --profile DIR`, and only one MCP process can use it |

Merge the entry into `mcpServers` of `.omp/mcp.json` in your project or of `~/.omp/agent/mcp.json`. Keep the other servers and do not commit your paths. Then run `/mcp reload` and `/mcp list`: there are 7 tools, or 10 with a bot.

## Long waits and long texts

By default OMP 19.8.14 runs MCP tools as commands of its shell. A call then goes to the background after 60 seconds and ends after 300 seconds whatever `timeout` in `mcp.json` says, and output lines longer than 768 bytes are cut. Two ways out were tested:

- `tools.commands: false` in the OMP settings. Tools are called directly; an answer arrived after 310 seconds and long texts were complete. This changes the behaviour of your other MCP servers too.
- Keep the default and wait in parts of up to 240 seconds. `pending` is not an error: another `tg_wait` with the same `request_id` continues. `tools.outputMaxColumns: 0` keeps long texts complete.

In the approval mode `always-ask` allow the tools you need in `tools.approval`, for example `mcp__tg_work_tg_ask: allow`.

## Instructions for the agent

- [Reading Telegram safely](../../docs/en/everyday-use.md#instructions-for-the-agent)
- [When to send a summary or a question](../../docs/en/questions.md#tell-the-agent-when-to-write)

In Russian: [reading](../../docs/ru/everyday-use.md#инструкция-для-агента), [questions](../../docs/ru/questions.md#скажите-агенту-когда-писать).

More: [Connect a client](../../docs/en/clients.md#omp), [OMP documentation](https://omp.sh/docs/mcp).
