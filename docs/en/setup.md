# Connect your folder

At the end of this page the server reads one folder of your Telegram account. Read [Before you start](before-you-start.md) first.

You need:

- macOS or Linux (Linux outside containers has not been verified);
- [Git](https://git-scm.com/downloads): the installation takes the code from GitHub with it. `git --version` must work;
- a Telegram account and the phone number it uses;
- an ordinary terminal. **Do not run these steps through an agent**: you will type secrets.

## 1. Install uv and the command

If `uv --version` prints nothing useful, install uv as its [documentation](https://docs.astral.sh/uv/getting-started/installation/) describes. Then:

```sh
uv tool install --python 3.14 "tg-folder-mcp[telegram,bot] @ git+https://github.com/andy-takker/tg-folder-mcp"
tg-folder --help
```

The package is not on PyPI, so it is installed from GitHub. `telegram` and `bot` are optional parts: the connection to Telegram and the bot.

If the shell does not find `tg-folder`, run `uv tool update-shell` and open a new terminal.

## 2. Create an API ID

1. Open <https://my.telegram.org> and sign in with the phone number of your account. Telegram sends the code to your Telegram app.
2. Choose **API development tools**.
3. Fill in the form. The title is up to you, but it must not contain the word "Telegram" (clause 2.3 of the terms).
4. Copy **api_id**, a number, and **api_hash**, 32 characters.

A phone number can have only one API ID. If the page already shows one, use it.

Treat the hash as a password. Do not commit it and do not paste it into a chat.

## 3. Prepare the folder in Telegram

1. In Telegram open **Settings → Folders** and create a folder, for example "Agent".
2. Add the chats **one by one**.
3. Do not add chat types such as "Groups", "Channels" or "Unread", and leave the options that exclude muted, read or archived chats off.

Folders with such rules are refused, because their content changes on its own and you would not know what the agent can read. An empty folder is allowed. Later you add chats in Telegram, and the server picks them up.

## 4. Create a bot (optional)

You need a bot only if the agent should send you questions and summaries. You can also add it later.

1. In Telegram open [@BotFather](https://t.me/BotFather) and send `/newbot`.
2. Choose a name and a username that ends in `bot`.
3. Copy the token from the answer.

Use a new bot. A bot whose messages another program already receives is refused.

## 5. Run the setup dialogue

`work` is a name that you choose. It names an **instance**: one connected folder with its own sign-in, index, settings and bot. A name has up to 32 lowercase letters, digits, hyphens or underscores and begins with a letter or a digit.

```sh
tg-folder setup work
```

The questions come in this order. "Hidden" means that the terminal shows nothing while you type or paste.

| Question | What to answer |
|---|---|
| `Do you accept these conditions? Type yes:` | Read the text above it. Type `yes`. Anything else stops the setup |
| `API ID (from https://my.telegram.org):` hidden | The number from step 2 |
| `API hash:` hidden | The 32 characters from step 2 |
| `Phone number with country code:` hidden | For example `+1 555 000 11 22` |
| `Login code:` hidden | The code that Telegram has just sent to your app or by SMS |
| `Two-step verification password:` hidden | Asked only if your account has this password |
| `Folder ID:` | The number in front of your folder in the printed list |
| `Give access to this folder? Type yes:` | Check the printed list of chats first. Then `yes` |
| `Connect a bot that can ask you questions? Type yes:` | `yes`, or Enter to skip the bot |
| `Bot token (hidden):` | The token from step 4 |
| `Pair this user? Type yes:` | See below |

**Pairing the bot.** After the token the terminal prints a line `/start` with a long code. Within ten minutes open a private chat with your bot and send this whole line. The Start button alone is not enough: it sends no code. Then the terminal shows the numeric ID of the bot and of your account. Type `yes` if the user ID is yours. From now on only this account can answer the agent.

At the end the dialogue prints:

- the entry for your MCP client; you need it on the [next page](clients.md);
- the path of the settings file;
- the command that starts everything.

You can run `tg-folder setup work` again at any time. It keeps what is already connected and prints the entry again. If you stop halfway, nothing half-finished is saved.

## 6. Start it

```sh
tg-folder start work
```

Leave it running. This command is the **collector**, which updates the index and downloads files, together with the bot. Ctrl+C stops both. Without it, search works until 15 minutes after the last successful check of the folder and then refuses, because the server can no longer prove that you still have access to the chats.

On macOS you can let the system start it at every login: see [Start at login](running.md#start-at-login-on-macos).

## 7. Wait for the first load

After each update the log shows one line. The numbers here are an example:

```text
2026-12-27 14:58:52 [info     ] sync ok component=sync instance=work chats=12 received=340 stored=322 deleted=0 failed_requests=0 incomplete_chats=0 flood_wait_s=0 seconds=48.3 next_in_s=300
```

The first load is finished when a line says `sync ok` with **`incomplete_chats=0`**. You can also ask in another terminal:

```sh
tg-folder doctor work
```

Look for `index.chats_unsynced: 0` and `index.chats_incomplete: 0`.

How long it takes depends on the number of messages. One update takes at most 500 new messages from one chat and 5000 from all chats, then pauses for five minutes. So small chats are complete after the first update, while a chat with 5000 messages in the last 14 days needs ten updates, which is about an hour.

You do not have to wait. The newest messages come first, and the agent is told what is still missing.

## If something goes wrong

- The folder is marked `[not supported: …]`: it has rules. Go back to step 3.
- A chat is missing: run `tg-folder chats work` after stopping `start`. The list says why a chat is skipped, for example because its content is protected. For a private chat it cannot show protection.
- An error code: look it up in [Troubleshooting](troubleshooting.md).

Next: [Connect a client](clients.md).
