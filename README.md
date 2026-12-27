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

Then try it in your own client: take one of the [example configurations](#connect-a-client) and replace its arguments with `serve --mode indexed --index DIR`, where `DIR` is the path that `echo "$DEMO"` prints.

## Connect your folder

Run these yourself in a normal terminal, not through an agent. You need an API ID and hash from <https://my.telegram.org> and, for questions, a bot token from @BotFather. `work` is a name you choose.

```sh
uv tool install --python 3.14 ".[telegram,bot]"
tg-folder setup work
tg-folder start work
```

`setup` signs in with hidden input, lists your folders, pairs the bot if you want one, and prints the entry for your MCP client. It is safe to repeat. The folder must list its chats explicitly. Folders built from rules such as "all groups" or "unread" are refused.

`start` runs everything the server needs: the collector that updates the index, file downloads and the bot. Keep it running. Ctrl+C stops all of it. Without it, search works for up to 15 minutes and then refuses.

### Change something

| What | How |
|---|---|
| Another Telegram folder | Stop `start`, run `tg-folder folder work`. No new sign-in. The index of the old folder is deleted |
| Hide a chat of the folder from the agent, or show it again | Stop `start`, run `tg-folder chats work`. Hidden messages leave the index at once. The list also says why a chat is skipped, for example because its content is protected |
| Update interval, history, file limits, bot label, switching files or the bot off | `tg-folder settings work` prints the values and the path of `settings.toml`. Edit the file |
| How far back the agent can search | `history_days` in `settings.toml`, 14 by default, for example 90 or 180. Each instance has its own value. More days mean a longer first load |
| JSON logs | `format = "json"` in the `[log]` section of `settings.toml`. Every line then is one event with a UTC time, a level and the fields. For `sync` and `bot run` without `start` set `TG_FOLDER_LOG=json` |
| Another account or a lost session | `tg-folder setup work --sign-in-again` |
| Another bot or owner | `tg-folder setup work --pair-again` |
| Different folders for work and private life | `tg-folder setup personal` and `tg-folder start personal`. Put `serve work` into one client profile and `serve personal` into the other. Each has its own sign-in, index, settings and bot; the Telegram account may be the same |

After a change, restart `tg-folder start` and the server in your MCP client.

Everything of one instance is in `~/.local/share/tg-folder/NAME`. Set `TG_FOLDER_HOME` to use another place. `setup` adds it to the entry it prints; the client needs it too.

### Files and questions

Files are downloaded only on request of the agent, never automatically. The index does not even record that a message had an attachment.

For questions the agent calls `tg_ask`, gets a `request_id` at once, and calls `tg_wait` when it has nothing else to do. You answer with **Reply** to the question in Telegram, with the number of an option or your own text. The answer survives a restart of the client or the server. MCP has no way to wake up an agent that has already finished its turn: in that case ask it to check the answer.

### Separate commands

`start` runs `sync --watch` and `bot run`, which you can also start yourself, for example in [containers](docs/DOCKER.md) or under another OS user. `serve --mode live --profile DIR` asks Telegram on every call and stores no messages, but only one process can use the session. See `tg-folder COMMAND --help`.

## Connect a client

| Client | Example | Longest call without extra settings |
|---|---|---|
| OMP | [examples/omp](examples/omp/WORKFLOW.md) | 5 minutes, see the settings there |
| Claude Code | [examples/claude-code/mcp.json](examples/claude-code/mcp.json) | 30 minutes |
| Codex | [examples/codex/config.toml](examples/codex/config.toml) | 5 minutes in 0.180.0, 60 seconds in its documentation |

The examples raise the limit to 1860 seconds so that `tg_wait` can wait up to 30 minutes. `tg-folder setup` prints the entry with your paths. Never put a token in a client configuration.

`tg_ask`, `tg_notify` and downloads act outside your machine or write files, so a client may ask you to approve them. Claude Code and Codex refuse them in non-interactive runs until you allow them; the examples show how.

## Tools

| Tool | Purpose |
|---|---|
| `tg_chats` | Chats available in the folder |
| `tg_recent` | Latest messages, the last 24 hours by default |
| `tg_search` | Text search, the last 14 days by default, any kept period on request |
| `tg_context` | A message with its neighbours in the same topic |
| `tg_attachments`, `tg_download`, `tg_transfer` | With downloads enabled |
| `tg_notify`, `tg_ask`, `tg_wait` | With the bot enabled |

Ticket keys match exactly: `API-314` does not find `API-3140`. A word of four or more letters also matches longer words that start with it. There is no morphology.

Answers say how fresh and how complete they are. An empty answer with `partial: true` does not prove that something was not discussed.

## Clean up

```sh
tg-folder purge --index ~/.local/share/tg-folder/work/index
```

Stop `start` and the MCP client first. To revoke access, end the session in Telegram under Settings → Devices, then delete `private` in the directory of the instance. To revoke the bot, use `/revoke` in @BotFather and delete `bot` there.

## Docker

Optional. The images run the same command. See [docs/DOCKER.md](docs/DOCKER.md).

## Development

The package has three layers: `tg_folder/domains` holds the rules and use cases, `tg_folder/adapters` works with Telegram, SQLite, files and sockets, `tg_folder/presentors` is the MCP server and the command line. import-linter checks that imports point inwards.

```sh
make develop
make lint-ci test-ci
```

Tests use synthetic data only. The design is described in [docs/PLAN.md](docs/PLAN.md), acceptance results in [docs/RESULTS.md](docs/RESULTS.md), measurements in [bench/README.md](bench/README.md).

## License

[MIT](LICENSE)
