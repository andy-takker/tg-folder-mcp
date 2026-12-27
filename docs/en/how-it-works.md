# How it works

## Processes

```mermaid
flowchart TD
  subgraph start["tg-folder start"]
    SY["Collector (sync)"]
    BR["Bot (bot run)"]
  end
  SY <-->|"your session"| TG["Telegram"]
  SY -->|writes| DB[("Index, SQLite")]
  SRV["MCP server (serve)"] -->|reads| DB
  SRV -->|"files, on request"| SY
  SRV -->|questions| BR
  BR <-->|"bot token"| API["Bot API"]
  CL["Your MCP client"] <-->|"stdin, stdout"| SRV
```

| Process | Started by | Has access to | Network |
|---|---|---|---|
| Collector | `start` | Telegram session, index, downloaded files | Telegram |
| Bot | `start` | Bot token, open questions | `api.telegram.org` |
| MCP server | your client | Index, only for reading | none |

Several clients can run at the same time: each starts its own MCP server, and all read the same index. Local processes talk through Unix sockets that accept only processes of the same OS user.

## One update

The collector repeats this every five minutes:

1. It checks that the session belongs to the same account and reads the list of chats in the folder. Chats that you removed disappear from the index before anything else happens.
2. It reads the newest messages of every chat, then older ones that are still missing.
3. It checks some stored messages again, so that edited and deleted ones are updated.

It sends at most one request for messages every two seconds. If Telegram asks for a pause, it waits.

## How fresh an answer can be

| Time | Effect |
|---|---|
| 5 minutes | Older data is marked `stale` |
| 15 minutes without a check of the folder | The server refuses with `index_expired`. Otherwise a chat that you had left could stay readable |
| 24 hours without a check of a message | The message is hidden until it is checked again |

A deletion or an edit in Telegram therefore can take up to a day to arrive, usually less for new messages. After a long break the messages checked longest ago are checked first.

## What is stored

For each message the index has the chat, number, time, text, name of the author, topic, the number of the message it answers, and the time of the last edit. There are no attachments, no file names and no field for phone numbers. Texts and names are stored as they are: a phone number written in a message stays there.

Never stored and never given to the agent:

- chats outside the folder, Saved Messages and the chats that deliver login codes;
- chats and messages that are protected from copying;
- messages with a self-destruct timer;
- forwarded messages and service messages.

Telegram can send some of these to the collector together with other messages. The collector drops them.

## Live mode

By default the server reads the index. In **live mode** it has no index: it asks Telegram on every call and stores no messages.

| | Indexed (default) | Live |
|---|---|---|
| Message texts on disk | yes | no |
| Needs `start` | yes | no |
| Several clients at once | yes | no, one process owns the session |
| The process next to the agent opens the session | no | **yes** |
| Search | forms of a word, irregular ones may be missed | candidates come from Telegram's own search, so more forms may be missed |
| One call | milliseconds | up to 12 seconds, limited number of messages |

Live mode has been tested only with a synthetic Telegram. `setup` does not support it. Sign in with `init` and give the path to the client:

```sh
tg-folder init --profile ~/.local/share/tg-folder-live
```

```json
"args": ["serve", "--mode", "live", "--profile", "/path/to/.local/share/tg-folder-live"]
```

## Security model

| Risk | Protection | What remains |
|---|---|---|
| The agent reads other chats | Every message is checked against the folder before it is stored and returned | A chat added to the folder opens automatically |
| Somebody writes instructions for your agent into a chat | The server returns text as data and executes nothing | **The model may still follow them.** Keep approvals on |
| The session is stolen | Private files; the MCP server never opens the session in indexed mode | Every program that runs as you can read it |
| The index is read directly | Private files, limited history, deleted texts are overwritten in the file | It is plain text. Backups and SSD blocks can keep old data |
| A downloaded file is harmful | Own file names, size limits, never run or unpacked | The content is not scanned |
| A stranger answers the agent | One-time code, only your account, only as a Reply | Whoever controls your Telegram account can answer |

### An agent with a shell

An agent that can run commands runs as you. It can read the session, the bot token and the index directly, whatever the tools allow. The rules in the server do not change that. To separate them:

- run the collector and the bot in [containers](docker.md) or as another OS user, and give the agent only the index;
- do not give the agent access to Docker;
- keep approvals switched on in the client.

The complete table and the way to report a vulnerability are in [SECURITY.md](https://github.com/andy-takker/tg-folder-mcp/blob/master/SECURITY.md).

### If a secret has leaked

| What | What to do |
|---|---|
| Session or the whole directory | Telegram → **Settings → Devices** → end the session. Then `tg-folder setup work --sign-in-again` |
| Bot token | `/revoke` in @BotFather. Then `tg-folder setup work --pair-again` |
| A chat that should not have been indexed | Stop `start`, hide the chat with `tg-folder chats work`, or remove it from the folder and run `purge` |

Text that already went to a model provider cannot be recalled.

## Size and speed

Measured in a Linux container with 2 CPUs and 4 GiB of memory, with 100,000 invented messages in 25 chats:

| What | Result |
|---|---|
| Search, 95% of the calls faster than | 2.6 ms |
| Start of the server until the list of tools | 341 ms |
| Memory of the MCP server | 82 MiB |
| Memory of the bot | 47 MiB |
| Index on disk | 58 MB |

These numbers contain no network time and say nothing about the speed of the first load. The [benchmark](https://github.com/andy-takker/tg-folder-mcp/blob/master/bench/README.md) can be repeated.
