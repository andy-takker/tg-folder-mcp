# Commands

`tg-folder COMMAND --help` prints the options of a command. `NAME` is the name that you gave to `setup`, such as `work`.

| Command | Purpose |
|---|---|
| [`setup`](#setup) | Connect an account, a folder and a bot |
| [`start`](#start) | Run everything an instance needs |
| [`autostart`](#autostart) | Start it at every login, macOS only |
| [`folder`](#folder) | Choose another Telegram folder |
| [`chats`](#chats) | Hide chats from the agent or show them again |
| [`settings`](#settings) | Show the settings and the path of their file |
| [`doctor`](#doctor) | Check the local files |
| [`serve`](#serve) | The MCP server; your client starts it |
| [`purge`](#purge) | Delete the index |
| [`demo`](#demo) | Create an index with invented messages |
| [`init`](#init), [`sync`](#sync), [`bot`](#bot) | Single parts, for containers and scripts |

Exit status: 0 success, 1 failure, 2 wrong arguments. Ctrl+C is the normal way to stop `start`, `serve`, `bot run` and `sync --watch`, so they end with 0. A dialogue ends with 130, a single `sync` with 1.

## Commands for an instance

### `setup`

```text
tg-folder setup NAME [--sign-in-again] [--pair-again]
```

The dialogue that connects everything. It needs a terminal and can be repeated. See [Connect your folder](setup.md).

| Option | Effect |
|---|---|
| `--sign-in-again` | Replace the Telegram session, for another account or after a lost session. You choose the folder again. The index stays if account and folder are the same |
| `--pair-again` | Replace the bot or its owner. Old questions are closed |

After `--sign-in-again` the previous session stays signed in at Telegram. End it under **Settings → Devices**.

> **Another account does not change the bot.** After `--sign-in-again` the bot still writes to the owner you paired before, now about the chats of the new account. To change both, run `tg-folder setup work --sign-in-again --pair-again`.

### `start`

```text
tg-folder start [NAME]
```

Runs the collector and the bot until Ctrl+C. See [Running it](running.md).

### `autostart`

```text
tg-folder autostart on|off|status [NAME]
```

macOS only. `on` starts the instance now and at every login, `off` stops it, `status` shows the state and the last lines of the log. `status` ends with status 0 only if the instance is running. See [Start at login](running.md#start-at-login-on-macos).

### `folder`

```text
tg-folder folder [NAME]
```

Choose another Telegram folder without signing in again. Stop `start` first. The index of the old folder is deleted. Afterwards start again and restart the server in the client.

### `chats`

```text
tg-folder chats [NAME]
```

Lists the chats of the folder. Stop `start` first. Each chat is `visible`, `hidden` or `skipped`; for a skipped chat the reason is given. Type the numbers of the chats that you want to switch, for example `2 5`. The messages of a hidden chat are deleted from the index at once.

The agent never gets the title or the messages of a skipped chat, whatever you choose. It may see the key of the chat with the reason `chat_unavailable`. The reasons in the list are: the content is protected from copying, you are not a member, the chat is closed, Telegram sent incomplete data, or Telegram gives no access.

For a private chat the list cannot show protection: Telegram tells it only when messages are read. Such a chat can be `visible` here and still give nothing.

### `settings`

```text
tg-folder settings [NAME]
```

Prints the path of `settings.toml` and the values in effect. See [Settings](settings.md).

### `doctor`

```text
tg-folder doctor NAME
tg-folder doctor [--profile DIR] [--index DIR]
```

Checks local files without network access. The [meaning of every line](running.md#check-the-state) is described separately. Ends with status 1 if there are problems.

### `serve`

```text
tg-folder serve NAME
```

The MCP server on stdin and stdout. Your client starts it. In a terminal it only waits for input.

### `purge`

```text
tg-folder purge --index DIR [--yes]
```

Deletes an index after you type `purge`. `--yes` skips the question. It refuses a directory that contains no index. Stop `start` and close the client first.

For the instance `work` in the default place. If you set `TG_FOLDER_HOME`, use the directory of the file that `tg-folder settings work` shows:

```sh
tg-folder purge --index ~/.local/share/tg-folder/work/index
```

### `demo`

```text
tg-folder demo --index DIR [--language ru|en]
```

Creates an index with invented messages. `--language en` writes them in English, the default is `ru`. The directory must be new or empty. See [Try the demo](demo.md).

## Single parts

`start` runs `sync` and `bot run` for you. You need the commands below only for [Docker](docker.md), for another OS user or for [live mode](how-it-works.md#live-mode). They know nothing about names; you give every path yourself.

### `init`

```text
tg-folder init --profile DIR [--force]
```

Signs in, chooses the folder and saves both in `DIR`. `--force` replaces an existing profile. It also asks for the numeric ID of your bot, so that the chat with it can be excluded; Enter skips this. It does not connect the bot: that is `bot init`.

### `sync`

```text
tg-folder sync --profile DIR --index DIR [options]
```

Updates the index once, or repeatedly with `--watch`.

| Option | Default | Meaning |
|---|---|---|
| `--watch SECONDS` | one update | Repeat after this pause, a whole number from 1 |
| `--retention-days DAYS` | 14 | How much history is kept, 1 to 3650 |
| `--downloads DIR` | off | Allow downloads into this directory. Needs `--transfer-socket` and `--watch` |
| `--transfer-socket PATH` | — | Socket for file requests |
| `--max-file-bytes N` | 4 GiB | Largest file |
| `--quota-bytes N` | 8 GiB | Limit for the directory |
| `--reserve-bytes N` | 512 MiB | Disk space that stays free |

The three `--…-bytes` options work only together with `--downloads`. `--profile`, `--index` and `--downloads` must be separate directories, none inside another.

### `serve` with paths

```text
tg-folder serve --mode indexed --index DIR [--transfer-socket PATH] [--bot-socket PATH] [--bot-label TEXT]
tg-folder serve --mode live --profile DIR [--downloads DIR] [--bot-socket PATH] [--bot-label TEXT]
```

| Option | Meaning |
|---|---|
| `--mode` | `indexed` reads the index, `live` asks Telegram on every call |
| `--index DIR` | The index, only with `indexed` |
| `--profile DIR` | The profile made by `init`, only with `live` |
| `--transfer-socket PATH` | The socket of `sync`; adds the file tools. Only with `indexed` |
| `--downloads DIR` | Adds the file tools in `live`, together with the three `--…-bytes` limits of `sync` |
| `--bot-socket PATH` | The socket of `bot run`; adds the bot tools |
| `--bot-label TEXT` | Label in front of messages. Needs `--bot-socket`. Default: the name of the current directory |

### `bot`

```text
tg-folder bot init --state DIR [--rebind]
tg-folder bot run --state DIR --socket PATH
tg-folder bot status --state DIR
```

`init` stores the token and pairs the owner, `--rebind` replaces them. `run` serves the MCP servers and receives answers. `status` prints JSON: `paired` (`true` or `false`), `questions` with a number for every state, and the number of `notifications`. Before the first pairing there is only `paired`.
