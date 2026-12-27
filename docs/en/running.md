# Running it

## Start and stop

```sh
tg-folder start work
```

This runs two processes: the **collector**, which reads Telegram, updates the index and downloads files, and the **bot**, if you paired one. Ctrl+C stops both. Closing the terminal window stops them too.

If one of them ends with an error, `start` stops the other one and ends as well, so that you notice. Short network failures do not end them: they try again by themselves.

While `start` is not running:

- search works for up to 15 minutes after the last check, then answers `index_expired`;
- files and questions do not work.

When the computer sleeps, nothing is updated. After waking up it can take a moment until the next update.

## Start at login on macOS

```sh
tg-folder autostart on work
```

The instance starts now and after every login. macOS runs it through launchd, its standard service manager, and starts it again after a failure, at most once a minute.

If you have `tg-folder start work` running in a terminal, stop it first. The command refuses otherwise.

```sh
tg-folder autostart status work
tg-folder autostart off work
```

`status` shows whether it runs, the path of the log and its last lines. `off` stops the instance and removes it from login.

| `status` says | Meaning |
|---|---|
| `on, running, pid …` | It works |
| `on, starts again within 60 seconds after a failure` | The last run failed. The log lines below show why |
| `on, but stopped: …` | You have to act: the session is lost, a setting is wrong or the bot token is refused. It does not restart in a loop. Fix the cause, then run `autostart on work` |
| `off` | Autostart is not switched on |

The log goes to `logs/start.log` in the [instance directory](settings.md#instance-directory). Once an hour its size is checked: above 10 MB the content moves to `start.log.1`, which replaces the previous one.

Three things to remember:

- **After an upgrade or a change of `settings.toml`** run `tg-folder autostart on work` again.
- **Before** `folder`, `chats`, `setup --sign-in-again` or `setup --pair-again` run `tg-folder autostart off work`, and afterwards `tg-folder autostart on work`.
- You have to be logged in on the Mac itself. A connection over SSH alone is not enough.

## Start at login on Linux

`tg-folder autostart` refuses to work on Linux. You can write a systemd user service yourself.

> **Not verified.** This unit is an example that nobody has tested.

Save it as `~/.config/systemd/user/tg-folder-work.service`:

```ini
[Unit]
Description=tg-folder work
# Give up after five failures within an hour, for example when the session is lost.
StartLimitIntervalSec=3600
StartLimitBurst=5

[Service]
ExecStart=%h/.local/bin/tg-folder start work
Restart=on-failure
RestartSec=60

[Install]
WantedBy=default.target
```

```sh
systemctl --user daemon-reload
systemctl --user enable --now tg-folder-work
journalctl --user -u tg-folder-work
```

The path in `ExecStart` must be the one that `which tg-folder` prints.

## Logs

`start` writes its log to the terminal, one event per line. It contains codes, numbers and times, never message texts, chat titles or secrets. The numbers below are examples.

```text
2026-12-27 14:58:52 [info     ] starting component=start instance=work parts='sync, bot' stop_with=Ctrl+C
2026-12-27 14:58:52 [info     ] ready component=bot instance=work
2026-12-27 14:59:41 [info     ] sync ok component=sync instance=work chats=12 received=340 stored=322 deleted=1 failed_requests=0 incomplete_chats=0 flood_wait_s=0 seconds=48.3 next_in_s=300
```

For a program that collects logs, set `format = "json"` in the [`[log]`](settings.md#log) section. Every line is then one JSON object:

```json
{"component": "sync", "instance": "work", "code": "rate_limited", "retry_after_s": 25, "chats": 12, "received": 0, "stored": 0, "deleted": 0, "failed_requests": 0, "incomplete_chats": 3, "flood_wait_s": 110, "seconds": 141.0, "next_in_s": 300, "event": "sync failed", "level": "warning", "timestamp": "2026-12-27T11:58:52.145361Z"}
```

Times are local in the text format and UTC in JSON.

### Fields of every event

| Field | Meaning |
|---|---|
| `timestamp` | Time of the event |
| `level` | `info`, `warning` or `error` |
| `event` | What happened, see below |
| `component` | `start`, `sync` (the collector) or `bot` |
| `instance` | Name of the instance |

### Events

| Component | Event | Meaning |
|---|---|---|
| `start` | `starting` | `parts` lists the processes |
| `start` | `part ended, stopping the rest` | `part` ended with the exit status `code`. The reason is in an earlier line of that component. Status 78 means that you have to act |
| `start`, `bot` | `stopped` | Everything is stopped. If you did not ask for it, the reason is in the lines before |
| `sync` | `sync ok` | An update finished |
| `sync` | `sync failed` | An update failed; `code` is an [error code](troubleshooting.md#error-codes) |
| `bot` | `ready` | The bot accepts questions |
| `bot` | `check_failed` | Telegram could not be reached at the start. The bot tries again |
| `bot` | `poll_failed` | Answers could not be fetched. `reason` is the kind of failure, the next attempt is in `retry_in_s` seconds |
| `bot` | `poll_restored` | It works again |
| `bot` | `send_rate_limited` | Telegram asked to wait `retry_after_s` seconds before the next message |
| `bot` | `send_refused` | Telegram refused a message |
| `bot` | `send_uncertain` | It is unknown whether a message was delivered |
| `bot` | `journal_failed` | The bot could not write to its file. It tries again |
| any | `failed` | The process ends. `code` and `hint` say why |

### Fields of `sync ok` and `sync failed`

| Field | Meaning |
|---|---|
| `chats` | Readable chats of the folder |
| `received` | Messages that were not known before |
| `stored` | Messages written to the index, edited ones included. Forwarded, protected and empty messages are received but not stored |
| `deleted` | Messages removed from the index |
| `failed_requests` | Requests that failed because of the network |
| `incomplete_chats` | Chats with history that is not loaded yet. 0 means that everything is loaded |
| `flood_wait_s` | Seconds that this update waited because Telegram asked for it |
| `seconds` | Duration of the update |
| `next_in_s` | Pause until the next update |
| `retry_after_s` | Only after `rate_limited`: how long Telegram asked to wait |

**A pause that Telegram asks for (FloodWait) is not an error.** The collector waits up to 120 seconds within one update. If Telegram wants more, the update ends with `rate_limited`, and the next one continues from the same place.

## Check the state

```sh
tg-folder doctor work
```

`doctor` reads only local files and needs no network. It prints no names, texts or secrets, so you can paste its output into a bug report. The last line is `result: ok` or `result: problems found`; every problem has a line with `PROBLEM` and a hint.

| Line | Meaning |
|---|---|
| `profile.directory`, `profile.config.json`, `profile.secret.json`, `profile.config` | The files of the sign-in exist and are private |
| `profile.session` | `in use by a running process` while `start` runs, otherwise `free` |
| `profile.telethon` | The library for Telegram is installed |
| `index.fts5` | SQLite supports text search |
| `index.directory` | The index directory is private |
| `index.writer_active` | `True` while the collector runs |
| `index.schema_version` | Version of the index format |
| `index.synthetic` | `True` only for the demo |
| `index.retention_days` | `history_days` of the last update |
| `index.folder_age_s` | Seconds since access to the folder was confirmed. From 900 on, the server refuses to answer |
| `index.data_age_s` | Seconds since the chat that waited longest was loaded |
| `index.chats` | Chats of the folder |
| `index.chats_unreadable` | Chats that are skipped. `tg-folder chats` shows why |
| `index.chats_unsynced` | Chats that were never loaded |
| `index.chats_incomplete` | Chats with gaps in their history |
| `index.messages` | Stored messages |
| `index.messages_to_erase` | Messages already hidden and about to be deleted |
| `sync.last_result` | `ok`, or a problem with the error code of the last update |
| `sync.finished_ago_s` | Seconds since the last update ended |
| `sync.failures_in_a_row` | Failed updates since the last good one |
| `sync.last_ok_ago_s` | Seconds since the last good update, or `never` |
| `sync.flood_wait_s` | Seconds that the last update waited for Telegram |

The `sync` lines appear after the first update. What to do about a problem is described in [Troubleshooting](troubleshooting.md#problems-shown-by-doctor).

## Upgrade

1. Stop `tg-folder start`. With autostart you can skip this step.
2. Install the current version:

    ```sh
    uv tool upgrade tg-folder-mcp
    ```

3. Start again: `tg-folder start work`, or `tg-folder autostart on work`.
4. Restart the server in your MCP client.

What has changed is listed in the [changelog](https://github.com/andy-takker/tg-folder-mcp/blob/master/CHANGELOG.md). If `doctor` then reports the problem `format`, the index comes from an incompatible version. Delete it with `purge` (see below); the next start loads the messages again.

## Backup

There is little to save:

- `settings.toml`, if you changed it;
- `files/`, if you need the downloaded files.

The index can always be loaded again from Telegram. **Do not back up `private/` and `bot/`**: they contain keys to your account and your bot. On a new computer run `setup` again.

To keep the directory out of Time Machine on macOS:

```sh
tmutil addexclusion "${TG_FOLDER_HOME:-$HOME/.local/share/tg-folder}"
```

## Remove everything

1. Stop it: Ctrl+C, or `tg-folder autostart off work`.
2. Remove the entry from your MCP client and close the client's session.
3. **End the Telegram session:** in Telegram open **Settings → Devices**, choose the session with the title of your application and end it. Deleting the files alone does not do this.
4. If you had a bot, send `/revoke` to @BotFather, or delete the bot there with `/deletebot`.
5. Find the instance directory. It is the directory of the `settings.toml` that this command shows in its first line:

    ```sh
    tg-folder settings work
    ```

    Put that directory into `DIR` below. The path here is the default one; it is different if you set `TG_FOLDER_HOME`. Then delete the index and the directory. The last command also deletes downloaded files and your settings, so check the path first:

    ```sh
    DIR=~/.local/share/tg-folder/work
    tg-folder purge --index "$DIR/index"
    rm -r "$DIR"
    ```

6. If you need no other instance: `uv tool uninstall tg-folder-mcp`.

Did you delete the directory before switching autostart off? `tg-folder autostart off work` still works.

To delete only the stored messages and keep the connection, the `purge` command of step 5 is enough. The next start loads them again.

What was already sent to a model provider stays there.
