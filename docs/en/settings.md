# Settings

Each instance has its own `settings.toml`. This command prints the path of the file and the values in effect:

```sh
tg-folder settings work
```

Edit the file in any editor. Then restart `tg-folder start` and the server in your MCP client. If the instance starts at login, run `tg-folder autostart on work` again instead of `start`.

A key that is missing has its default value. An unknown key or a value outside its range stops `start` with `invalid_argument`. For a wrong value the message names the key. For an unknown key it names only the section, because a secret pasted by mistake must not get into the log.

## The file

This is the file that `setup` creates for the name `work`:

```toml
[sync]
interval_s = 300      # pause between two updates of the index; at most 600
history_days = 14     # how much history is kept, 1 to 3650; more means a longer first load

[files]
enabled = true        # downloads on request of the agent
max_file_mb = 4096
quota_mb = 8192       # everything in the download directory
reserve_mb = 512      # disk space that stays free

[bot]
enabled = true        # used only after pairing
label = "work"      # shown in front of every question

[log]
format = "console"    # messages of `start`: "console" for people, "json" for log collectors
```

### `[sync]`

| Key | Default | Range | Meaning |
|---|---|---|---|
| `interval_s` | 300 | 10 to 600 | Pause in seconds between two updates of the index |
| `history_days` | 14 | 1 to 3650 | How far back messages are kept and can be searched |

**More history has a price.** The first load takes longer, and every message must be checked again once a day, so that edited and deleted messages disappear. An update checks about 1000 stored messages, or 2500 when it is behind. By calculation, not measurement, checking 100,000 messages takes six to seven hours. After a long break stored messages come back into the search gradually: each stays hidden until it is checked again, and those that were checked longest ago go first.

If you lower `history_days`, older messages are deleted with the next update.

A small `interval_s` means more requests to Telegram, which may answer with a forced pause. The default is a good choice.

### `[files]`

| Key | Default | Range | Meaning |
|---|---|---|---|
| `enabled` | `true` | `true`, `false` | Offer the file tools to the agent |
| `max_file_mb` | 4096 | 1 to 2147483648 | Largest single file |
| `quota_mb` | 8192 | 1 to 2147483648 | Limit for everything in the download directory |
| `reserve_mb` | 512 | 0 to 2147483648 | Disk space that must stay free |

A megabyte here is 1024 × 1024 bytes.

### `[bot]`

| Key | Default | Values | Meaning |
|---|---|---|---|
| `enabled` | `true` | `true`, `false` | Run the bot and offer its tools. Has an effect only after pairing |
| `label` | the name of the instance | text, 64 characters are shown | Stands in front of every message of the agent |

### `[log]`

| Key | Default | Values | Meaning |
|---|---|---|---|
| `format` | `"console"` | `"console"`, `"json"` | Format of the [log](running.md#logs) of `start` |

## Things that are not in the file

| What | Command |
|---|---|
| Another Telegram folder | [`tg-folder folder work`](commands.md#folder) |
| Hide a chat from the agent or show it again | [`tg-folder chats work`](commands.md#chats) |
| Another account or a lost session | [`tg-folder setup work --sign-in-again`](commands.md#setup) |
| Another bot or owner | [`tg-folder setup work --pair-again`](commands.md#setup) |

**Another account does not change the owner of the bot.** To change both, use `tg-folder setup work --sign-in-again --pair-again`.

Stop `start` before you run any of them. With autostart, run `tg-folder autostart off work` before and `tg-folder autostart on work` after.

## Environment variables

| Variable | Meaning |
|---|---|
| `TG_FOLDER_HOME` | Directory that holds all instances. Default: `~/.local/share/tg-folder`. Every command and the MCP client must see the same value. Keep the path short: the path of a socket in `run/` may have at most 103 bytes on macOS and 107 on Linux |
| `TG_FOLDER_LOG` | `console` or `json`: the log format of `sync` and `bot run` when you start them without `start`, for example in [Docker](docker.md) |

Secrets are never read from environment variables or from `.env` files.

## Instance directory

By default it is `~/.local/share/tg-folder/work`. `tg-folder settings work` shows the path of the `settings.toml` in it. It contains:

| Path | Content | Secret |
|---|---|---|
| `settings.toml` | The settings above | no |
| `private/` | The Telegram session, API ID and hash, the chosen folder | **yes: access to the whole account** |
| `index/` | The text of the messages | yes |
| `files/` | Downloaded files | depends on the files |
| `bot/` | The bot token, open questions and answers | **yes** |
| `run/` | Sockets between the processes | no |
| `logs/start.log` | The log, when autostart is used | no |

Directories have mode 0700, files 0600. If a directory or file is open to others, belongs to another user or is a link, the commands refuse to work.

Keep the directory out of repositories, synchronized folders and shared backups. Do not copy a session to another computer; sign in there again.

## Two folders at once

One instance reads one folder. For work and private life, create two:

```sh
tg-folder setup work
tg-folder setup personal
```

Start each in its own terminal, or with autostart:

```sh
tg-folder start work
tg-folder start personal
```

Put `serve work` into one client configuration and `serve personal` into another, for example into different projects. If both are in the same configuration, the agent sees both folders.

Each instance has its own sign-in, index, settings and bot. The Telegram account may be the same. Use a different bot for each instance, because only one program can receive the messages of a bot.

With a single instance you may leave out its name in `start`, `folder`, `chats` and `settings`.
