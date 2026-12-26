# Security

## What is protected, and how

| Risk | Where it comes from | Protection | What remains |
|---|---|---|---|
| The agent reads chats outside the folder | A guessed ID, a forged cursor, a reply to another chat | Live mode and file requests check the folder in Telegram each time. The index follows the last `sync` and refuses to answer 15 minutes after the last successful check. Every message is checked against its real chat before it is stored or returned. Unknown and forbidden chats give the same error. | A chat you add to the folder is available without another confirmation. |
| Login codes and private notes leak | Service dialogs, Saved Messages | Always excluded, even when present in the folder. | None known. |
| Protected or temporary content is kept | Chats with restricted saving, self-destructing messages, forwards | Skipped entirely. | Ordinary text may contain content copied from elsewhere. |
| Instructions inside messages | Anyone who can write to a chat | The server returns text as data and executes nothing. Control characters are removed. | **Your model may still follow such text.** Keep approvals enabled in your client. |
| The Telegram session is stolen | Any process with your OS user, backups | Private directory (0700), files (0600). In indexed mode the MCP process never opens the session. | File modes do not protect against your own user. See below. |
| The index is read directly | Same as above | Same modes, 14-day window, deleted rows are overwritten in the database file. | The index is plain text. While a deletion runs, the old rows are also in SQLite's rollback journal, which is removed but not overwritten. Copies of expired messages can stay in free parts of the file until the weekly compaction; a removed chat is compacted away at once. Overwriting does not reach SSD spare blocks, snapshots or backups. |
| A downloaded file harms the system | The sender | Generated names, no overwriting, no unpacking, no opening, size and disk limits. | The content is not scanned. |
| Someone else answers the agent | Strangers writing to the bot | Pairing needs a one-time code and your local confirmation. Only your account, in your private chat, as a Reply to a waiting question. | Whoever controls your Telegram account can answer. |
| Answers mix between agents | Several sessions share one bot | Each question has a random 128-bit `request_id` and belongs to one profile. | A session that learns the `request_id` of another session in the same profile can read its answer. |
| "Yes" in Telegram approves an action | A question that looks like a permission request | The answer is data for the model. The bot has no access to your client's permission prompts. | Do not configure your client to skip approvals because an answer arrived. |

## Limits of one OS user

An agent with a shell runs as you, and can read everything you can: the session file, the bot token, the index. Tool restrictions do not change that. For stronger separation:

- run `sync` and `bot run` under another OS user or in containers, and give the agent's side only the index (read-only) and the socket directory;
- do not give the agent access to the Docker socket, which bypasses that separation;
- keep profile directories outside repositories, synced folders and backups.

The local sockets accept only processes of the same OS user. If you split users, run the reader in a container with the same UID as the collector, as shown in [docs/DOCKER.md](docs/DOCKER.md).

## Secrets

Secrets are typed into `tg-folder setup` (or `init` and `bot init`) in a terminal. They are never accepted as arguments, read from `.env`, or requested through MCP. Do not paste them into a chat with an agent.

- **Session exposed?** Telegram → Settings → Devices → end the session. Then run `tg-folder setup NAME --sign-in-again`.
- **Bot token exposed?** `/revoke` in @BotFather, then run `tg-folder setup NAME --pair-again`.
- **Lost control of what was indexed?** Stop `start`, run `purge`, remove the chat from the folder. Fragments already sent to a model provider cannot be recalled.

## Network

| Process | Connects to |
|---|---|
| `serve NAME`, `serve --mode indexed` | nothing |
| `serve --mode live`, `sync`, `init`, `folder` | Telegram (MTProto) |
| `bot init`, `bot run` | `api.telegram.org` |

## Reporting

Please report vulnerabilities privately through GitHub Security Advisories of this repository. Do not include real messages, sessions or tokens.
