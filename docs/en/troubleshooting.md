# Troubleshooting

Start with this command. It needs no network and prints no private data:

```sh
tg-folder doctor work
```

Then look at the last lines of the log of `start`. With autostart, `tg-folder autostart status work` shows them.

## Common situations

| What you see | What to do |
|---|---|
| The agent does not use Telegram | Say "look in Telegram". Check that the client lists the [tools](clients.md#check-that-it-works) |
| `index_expired` | Start `tg-folder start work`, wait for `sync ok`. If it is already running, look for `sync failed` in its log |
| The agent finds nothing | Look at `partial` and `reasons`. Try fewer words and a longer period. See [How search works](everyday-use.md#how-search-works) |
| Old messages are missing | They are older than [`history_days`](settings.md#sync), or the first load is still running |
| One chat is missing | Stop `start` and run `tg-folder chats work`. The list gives the reason. Only the protection of a private chat is not shown there |
| Forwarded messages are missing | They are always skipped |
| No tools for files or the bot | The bot is not paired, or `files.enabled` or `bot.enabled` is `false`. After a change restart the server in the client |
| `start` ends at once | The line with `failed` or `part ended` gives the code. Look it up below |
| `tg_wait` breaks off early | The client limits the length of a call. See [Connect a client](clients.md) |
| `tg-folder: command not found` | Run `uv tool update-shell` and open a new terminal |

## Error codes

The agent sees these codes in tool results, you see them in the terminal and in the log.

### Access and index

| Code | Meaning | What to do |
|---|---|---|
| `index_expired` | Access to the folder was never confirmed, or not for 15 minutes | Run `tg-folder start work`. If it is running, look for `sync failed` in its log |
| `index_unavailable` | The index is missing, damaged, busy or belongs to another folder now | Run `doctor`. After `tg-folder folder` restart the server in the client |
| `scope_unverified` | The folder could not be checked, or it no longer exists | Wait for the next update. If the folder was deleted, [choose another one](#choose-another-folder) |
| `scope_changed` | Chats were added to the folder or removed from it between two pages | The agent repeats the request without `cursor` |
| `unsupported_folder` | The folder has rules such as "all groups", or the account has no folders | Prepare a folder with chats added [one by one](setup.md#3-prepare-the-folder-in-telegram), then [choose it](#choose-another-folder) |
| `not_available` | The chat, message or download does not exist here, or you have no access. The server does not say which | Stop `start` and check the chat with `tg-folder chats work` |
| `auth_required` | The Telegram session is lost or the sign-in is not finished | Stop `start`, run `tg-folder setup work --sign-in-again` |
| `session_busy` | Another process uses the session, the index or the directory | Stop `tg-folder start` or run `tg-folder autostart off work`, then repeat |

#### Choose another folder

1. In Telegram, create a folder or remove the rules from the old one.
2. Stop `start`, or run `tg-folder autostart off work`. The commands `folder` and `chats` refuse while the collector runs.
3. Run `tg-folder folder work` and choose the folder. If you repaired the same folder, skip this step.
4. Start again and restart the server in your MCP client.

### Requests

| Code | Meaning | What to do |
|---|---|---|
| `invalid_argument` | An argument, a setting or a name is wrong. The hint says where to look | Correct it |
| `rate_limited` | Telegram, or the server itself, asks to wait | Wait `retry_after_s` seconds. The collector does this itself |
| `timeout` | The time limit of the call was reached | Narrow the request: fewer chats, a shorter period |
| `network` | No connection to Telegram | Check the network. The next update tries again |
| `internal` | An unexpected error | Report it with the output of `doctor`, see [below](#report-a-bug) |

### Files

| Code | Meaning | What to do |
|---|---|---|
| `transfer_unavailable` | The collector is not running | Run `tg-folder start work` |
| `transfer_busy` | Another download is running | Wait for it or cancel it |
| `variant_unavailable` | There is no thumbnail | Ask for `best` |
| `file_too_large` | The file is larger than `files.max_file_mb` | Raise the limit in the [settings](settings.md#files) |
| `quota_exceeded` | The directory is full, or the disk would have too little free space | Delete old files or raise `files.quota_mb` |
| `media_changed` | The attachment was replaced | Ask for it again |
| `integrity_failed` | The received data does not match the attachment | Ask for it again |
| `io_error` | A file, a directory or a socket cannot be used. `autostart` also reports this if macOS refuses the service | Check free space and permissions. For `autostart`, log in on the Mac itself |

### Bot

| Code | Meaning | What to do |
|---|---|---|
| `bot_unavailable` | The bot is not running or has no connection to Telegram | Run `tg-folder start work`, look for `bot` in the log |
| `too_many_questions` | 20 questions are open | Answer some, or wait until they expire after 8 hours. The bot must be online for that |
| `delivery_unknown` | It is unknown whether Telegram accepted the message | Look into the chat with the bot. The agent must not repeat the message |
| `too_long` | The message with its label and options has more than 3500 characters. Most emoji count as two | The agent shortens the text |

### Only in the terminal

| Code | Meaning | What to do |
|---|---|---|
| `unsafe_path` | A directory or file is open to others, belongs to another user or is a link. Or the path of a socket is too long | See [Unsafe path](#unsafe-path) |
| `missing_extra` | An optional part is not installed | Repeat the [installation](setup.md#1-install-uv-and-the-command) with `[telegram,bot]` |
| `refused` | The bot cannot be used. The hint gives the reason, see the next table | |

#### Unsafe path

| Cause | What to do |
|---|---|
| Open to others | `chmod 700` for the directory, `chmod 600` for the file |
| Belongs to another user | Use a directory that belongs to you. `chmod` does not help |
| It is a link | Use the real directory |
| `socket path is longer than …` | Set `TG_FOLDER_HOME` to a shorter path, the same for all commands and the client. The limit is 103 bytes on macOS and 107 on Linux |

#### Refused bot

| Hint of `refused` | What to do |
|---|---|
| `the bot has a webhook` | Another service uses this bot. Create a new one |
| `another process receives the updates of this bot` | Stop the other program or create a new bot |
| `Telegram does not accept the token` | The token is wrong or revoked. Get a new one in @BotFather and run `tg-folder setup work --pair-again` |
| `this is not a bot token` | Copy the whole token, digits and colon included |
| `the pairing code has expired`, `too many wrong codes` | Run `setup` again and send the whole `/start` line |

## Messages of the sign-in

| Message | What to do |
|---|---|
| `Telegram rejected the API ID or hash.` | Copy both again from <https://my.telegram.org> |
| `This API ID is blocked. Create your own.` | You used a published ID. See [Use your own API ID](before-you-start.md#use-your-own-api-id) |
| `Telegram rejected the phone number.` | Write it with the country code |
| `Too many sign-in attempts. Try again tomorrow.` | Wait. More attempts make it worse |
| `The code has expired. Start init again.` | Run `tg-folder setup work` again |
| `This account is banned.` | The project cannot help. Telegram names an [address](https://core.telegram.org/api/obtaining_api_id) for such cases |
| `This terminal cannot hide the input.` | Use an ordinary terminal instead of a window inside another program |

## Problems shown by doctor

A line with `PROBLEM` starts with the name of the check.

| Problem | Meaning | What to do |
|---|---|---|
| `profile.directory`, `index.directory` | The directory does not exist or has a wrong mode | Before the first `start` there is no index yet: this is normal. Otherwise see `unsafe_path` above |
| `profile.config.json`, `profile.secret.json` | A file of the sign-in is missing or open to others | Missing: stop `start`, then `tg-folder setup work --sign-in-again`. Mode: `chmod 600` on the file |
| `profile.config` | The profile is damaged | `tg-folder setup work --sign-in-again` |
| `profile.telethon` | The library for Telegram is missing | Repeat the installation with `[telegram,bot]` |
| `index.fts5` | This Python has SQLite without text search | Install with the Python of uv: `--python 3.14` |
| `index: missing` | There is no index | Run `start` |
| `index: permissions` | The directory or its files are open to others, belong to another user or are links | See [Unsafe path](#unsafe-path) |
| `index: format` | The index comes from an incompatible version | `purge`, then `start` |
| `index: unreadable` | The file is damaged or busy | Run `start`. If that does not help: `purge`, then `start` |
| `index: clock` | The last check lies in the future | Correct the clock of the computer |
| `index: index_expired` | Access was never confirmed, or not for 15 minutes | Run `start`. If it is running, look for `sync failed` in its log |
| `index: suspended` | A loss of access could not be written, so reading is closed | Run `start` and wait for an update |
| `index: syncing` | Some chats were never loaded | Normal during the first load. Otherwise wait for the next update |
| `index: auth_required`, `index: scope_unverified`, `index: unsupported_folder` | The index was closed for this reason | See the [code](#access-and-index) above |
| `index.profile` | The index belongs to another profile | `purge`, then `start` |
| `sync.last_result` | The last update failed with this code | See the code above. `sync.failures_in_a_row` shows whether it is a single failure |

When `doctor` mentions `sync` in a hint, `tg-folder start` does the same.

## Report a bug

Open an [issue](https://github.com/andy-takker/tg-folder-mcp/issues) with the output of `tg-folder doctor work`, the lines from the log and the versions of the OS and the client.

**Never post** the content of chats, names of people or companies, session files, bot tokens or the API hash. Report vulnerabilities [privately](https://github.com/andy-takker/tg-folder-mcp/blob/master/SECURITY.md).
