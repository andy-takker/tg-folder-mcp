# Docker

You do not need Docker. It is an option if you want to keep the Telegram session away from your agent, or already run everything in containers. Every image runs the same `tg-folder` command as a local install.

In containers you use the [single parts](commands.md#single-parts) instead of `setup` and `start`, and you give every path yourself.

> The images are tested on arm64 and amd64 with a synthetic Telegram, not with a real account.

## Build the images

The images are not published. Clone the repository and build them:

```sh
git clone https://github.com/andy-takker/tg-folder-mcp
cd tg-folder-mcp
docker build --target reader -t tg-folder:reader .
docker build --target telegram -t tg-folder:telegram .
docker build --target bot -t tg-folder:bot .
```

| Target | Contains | Used for |
|---|---|---|
| `reader` | base package | `serve --mode indexed` |
| `telegram` | base and Telethon | `init`, `sync`, `serve --mode live` |
| `bot` | base and an HTTP client | `bot init`, `bot run` |

All commands below use the same protection: a read-only file system, no privileges, your own user ID.

```sh
SAFE="--rm --read-only --cap-drop=ALL --security-opt=no-new-privileges --user $(id -u):$(id -g)"
P="$HOME/.local/share/tg-folder-docker/work"
```

In zsh, the default shell of macOS, write `${=SAFE}` instead of `$SAFE`.

## Sign in

This command needs a terminal. It asks about the account and the folder like [`setup`](setup.md#5-run-the-setup-dialogue), but it does not connect a bot.

Its last question is the numeric ID of your bot. Enter it, so that the agent does not read the chat with the bot. The ID is the number before the colon in the bot token. Type only this number, not the token. Without a bot press Enter.

```sh
mkdir -p -m 700 "$P/private"
docker run -it $SAFE -v "$P/private:/private" tg-folder:telegram init --profile /private
```

## Collector and reader

```sh
mkdir -p -m 700 "$P/index"
docker run $SAFE -v "$P/private:/private" -v "$P/index:/index" \
  tg-folder:telegram sync --profile /private --index /index --watch 300
```

The reader gets the index read-only and has no network. This is the command that your MCP client starts:

```sh
docker run -i $SAFE --network none -v "$P/index:/index:ro" \
  tg-folder:reader serve --mode indexed --index /index
```

Do not add `-t`: a terminal breaks the protocol. No ports are published.

In a client configuration there is no shell, so write every argument out: `docker` as the command, then `run`, `-i`, `--rm` and so on as separate entries of `args`, with full paths instead of `$P` and numbers instead of `$(id -u)`.

## File downloads and the bot

Both use a Unix socket shared through a **named volume**. A bind mount does not work on Docker Desktop for macOS, because a socket cannot cross from the Mac into the Linux virtual machine. For the same reason run both ends in containers, or both ends on the host.

A new volume does not belong to your user. Prepare it once. Keep `:nocopy` in this and in all later commands: without it Docker changes the owner of an empty volume back, and the socket is refused.

```sh
docker volume create tg-folder-run
docker run --rm --user 0:0 --entrypoint /bin/sh -v tg-folder-run:/run/tg-folder:nocopy tg-folder:reader \
  -c "chown $(id -u):$(id -g) /run/tg-folder && chmod 700 /run/tg-folder"
```

Collector with file access:

```sh
mkdir -p -m 700 "$P/downloads"
docker run $SAFE -v "$P/private:/private" -v "$P/index:/index" -v "$P/downloads:/downloads" \
  -v tg-folder-run:/run/tg-folder:nocopy tg-folder:telegram sync --profile /private --index /index \
  --watch 300 --downloads /downloads --transfer-socket /run/tg-folder/files.sock
```

Reader:

```sh
docker run -i $SAFE --network none -v "$P/index:/index:ro" -v tg-folder-run:/run/tg-folder:nocopy \
  tg-folder:reader serve --mode indexed --index /index --transfer-socket /run/tg-folder/files.sock
```

`tg_transfer` returns a path relative to `/downloads`, which is `$P/downloads` on your machine. The reader container does not see the files.

The bot needs outgoing network access. If the collector must not reach its socket, prepare a separate volume for it in the same way. `bot init` connects the bot, but does not hide the chat with it: that is what the question of `init` is for.

```sh
mkdir -p -m 700 "$P/bot"
docker run -it $SAFE -v "$P/bot:/state" tg-folder:bot bot init --state /state
docker run $SAFE -v "$P/bot:/state" -v tg-folder-run:/run/tg-folder:nocopy \
  tg-folder:bot bot run --state /state --socket /run/tg-folder/bot.sock
```

Add `--bot-socket /run/tg-folder/bot.sock --bot-label my-project` to the reader.

## Notes

- `-e TG_FOLDER_LOG=json` turns the log of `sync` and `bot run` into JSON. The fields are described in [Logs](running.md#logs).
- Two containers respect the lock of the session only if they mount the same `private` directory on the same machine. Never copy a session to another host.
- Mount only the directories shown here. Do not mount your home directory, source code or the Docker socket.
- Everyone who can start containers can read these directories. An agent with access to Docker can do it too.
