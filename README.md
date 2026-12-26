# tg-folder-mcp

[Русская версия](README.ru.md)

A local MCP server that lets a coding agent read the text of **one Telegram folder you choose**, find what was decided about a ticket, and point to the source message.

- Read-only access to Telegram. It cannot send, mark as read, or reach chats outside the folder.
- Two modes. `live` asks Telegram on every call and stores no messages. `indexed` searches a small local SQLite index and needs neither the network nor your Telegram session.
- Optional file downloads, on request only.
- Optional owner channel: the agent can send you a summary or a question through your own bot and wait for your reply. It uses plain MCP tools, so it works in OMP, Claude Code, Codex and other MCP clients.
- stdio only. No telemetry, no hosted service.

This is an independent project. It is not affiliated with or endorsed by Telegram.

## Before you connect a real account

Read this first. The demo below needs no account.

- The [Telegram API terms](https://core.telegram.org/api/terms) (clause 1.5) and the [content licensing terms](https://telegram.org/tos/content-licensing) restrict indexing and using Telegram content with AI. Running locally, being a member of a chat, or adding a chat to a folder is not permission. Checking that you may use each chat, with your model provider, is your responsibility. If you are not sure, stay with the demo data.
- **Every chat you add to the folder becomes readable automatically**, without another confirmation. Use a separate folder for this purpose and add only the chats you are allowed to use.
- Message excerpts returned by the tools go to your MCP client and its model provider.
- Any process running as your OS user can read your session file. See [SECURITY.md](SECURITY.md).

## Try the demo

Requires [uv](https://docs.astral.sh/uv/) on macOS or Linux. Run in the cloned repository:

```sh
uv python install 3.14
uv sync --python 3.14 --locked --no-dev --extra telegram
BIN="$PWD/.venv/bin/tg-folder"
DEMO="$(mktemp -d)"
"$BIN" demo --index "$DEMO"
"$BIN" doctor --index "$DEMO"
```

`serve` speaks MCP on stdin and stdout, so start it from a client. To see it answer without an agent:

```sh
uv run --no-sync python examples/ask.py "$BIN" "$DEMO" API-314
```

Then try it in your own client with one of the [example configurations](#connect-a-client).

## Connect your folder

Run these yourself in a normal terminal, not through an agent. You need an API ID and hash from <https://my.telegram.org>.

```sh
P="$HOME/.local/share/tg-folder/work"
"$BIN" init --profile "$P/private"
"$BIN" doctor --profile "$P/private"
```

`init` asks for the login code and 2FA password with hidden input, lists your folders with their IDs, and saves your choice. The folder must list its chats explicitly. Folders built from rules such as "all groups" or "unread" are refused.

### Live or indexed

| | `live` | `indexed` |
|---|---|---|
| Start | `serve --mode live --profile "$P/private"` | `sync` in a terminal, then `serve --mode indexed --index "$P/index"` |
| Who holds the Telegram session | the MCP process | only `sync` |
| Stored on disk | the session, no messages | message text of the last 14 days |
| Several agents at once | one process per session | any number of readers |
| When Telegram is unreachable | an error | answers for up to 15 minutes, then refuses |

`indexed` is the better choice for an agent that has a shell.

```sh
"$BIN" sync --profile "$P/private" --index "$P/index" --watch 300
```

To switch modes, stop the current owner of the session, change the arguments in the client configuration, and reconnect. The server never switches by itself.

### File downloads

Off by default. Nothing is ever downloaded automatically, and the index never records that a message had an attachment.

- live: add `--downloads "$P/downloads"` to `serve`.
- indexed: the collector downloads, the reader only asks it through a local socket.

```sh
mkdir -p -m 700 "$P/run"
"$BIN" sync --profile "$P/private" --index "$P/index" --watch 300 \
  --downloads "$P/downloads" --transfer-socket "$P/run/files.sock"
```

Add `--transfer-socket "$P/run/files.sock"` to `serve`. Defaults: 4 GiB per file, 8 GiB for the directory, 512 MiB of disk space kept free.

### Questions to the owner through your bot

Off by default. Create a bot with @BotFather, then:

```sh
uv sync --python 3.14 --locked --no-dev --extra telegram --extra bot
mkdir -p -m 700 "$P/run"
"$BIN" bot init --state "$P/bot"
"$BIN" bot run --state "$P/bot" --socket "$P/run/bot.sock"
```

Add `--bot-socket "$P/run/bot.sock" --bot-label my-project` to `serve`. The label starts every message, so you can tell projects apart. One `bot run` process serves all your projects and clients.

The agent calls `tg_ask`, gets a `request_id` at once, and calls `tg_wait` when it has nothing else to do. You answer with **Reply** to the question in Telegram. The answer survives a restart of the client or the server. MCP has no way to wake up an agent that has already finished its turn: in that case ask it to check the answer.

## Connect a client

| Client | Example | Longest call without extra settings |
|---|---|---|
| OMP | [examples/omp](examples/omp/WORKFLOW.md) | 5 minutes, see the settings there |
| Claude Code | [examples/claude-code/mcp.json](examples/claude-code/mcp.json) | 30 minutes |
| Codex | [examples/codex/config.toml](examples/codex/config.toml) | 5 minutes in 0.180.0, 60 seconds in its documentation |

The examples raise the limit to 1860 seconds so that `tg_wait` can wait up to 30 minutes. Replace the `/ABS/...` paths. Never put a token in a client configuration.

`tg_ask`, `tg_notify` and downloads act outside your machine or write files, so a client may ask you to approve them. Claude Code and Codex refuse them in non-interactive runs until you allow them; the examples show how.

## Tools

| Tool | Purpose |
|---|---|
| `tg_chats` | Chats available in the folder |
| `tg_recent` | Latest messages, the last 24 hours by default |
| `tg_search` | Text search, the last 14 days by default |
| `tg_context` | A message with its neighbours in the same topic |
| `tg_attachments`, `tg_download`, `tg_transfer` | With downloads enabled |
| `tg_notify`, `tg_ask`, `tg_wait` | With the bot enabled |

Ticket keys match exactly: `API-314` does not find `API-3140`. A word of four or more letters also matches longer words that start with it. There is no morphology.

Answers say how fresh and how complete they are. An empty answer with `partial: true` does not prove that something was not discussed.

## Clean up

```sh
"$BIN" purge --index "$P/index"
```

Stop `sync` and `serve` first. To revoke access, end the session in Telegram under Settings → Devices, then delete `$P/private`. To revoke the bot, use `/revoke` in @BotFather and delete `$P/bot`.

## Docker

Optional. The images run the same command. See [docs/DOCKER.md](docs/DOCKER.md).

## Development

```sh
uv sync --locked --all-extras
uv run ruff check . && uv run mypy && uv run pytest
```

Tests use synthetic data only. The design is described in [docs/PLAN.md](docs/PLAN.md), acceptance results in [docs/RESULTS.md](docs/RESULTS.md), measurements in [bench/README.md](bench/README.md).

## License

[MIT](LICENSE)
