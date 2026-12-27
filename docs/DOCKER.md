# Docker

Optional. Every image runs the same `tg-folder` command as a local install.

| Target | Contains | Used for |
|---|---|---|
| `reader` | base package | `serve --mode indexed` |
| `telegram` | base + Telethon | `init`, `sync`, `serve --mode live` |
| `bot` | base + HTTP client | `bot init`, `bot run` |

```sh
docker build --target reader -t tg-folder:reader .
docker build --target telegram -t tg-folder:telegram .
docker build --target bot -t tg-folder:bot .
```

Images are not published. All commands below use the same hardening:

```sh
SAFE="--rm --read-only --cap-drop=ALL --security-opt=no-new-privileges --user $(id -u):$(id -g)"
P="$HOME/.local/share/tg-folder/work"
```

In zsh write `${=SAFE}` instead of `$SAFE`.

## Sign in

This command needs a terminal.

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

The reader gets the index read-only and no network. This is what an MCP client starts:

```sh
docker run -i $SAFE --network none -v "$P/index:/index:ro" \
  tg-folder:reader serve --mode indexed --index /index
```

Do not add `-t`: a TTY breaks the protocol. No ports are published.

## File downloads and the bot

Both use a Unix socket shared through a **named volume**. A bind mount does not work on Docker Desktop for macOS, because a socket cannot cross from the host into the Linux VM. For the same reason, run both ends in containers, or both ends on the host.

A new volume belongs to root. Prepare it once for your user:

```sh
docker volume create tg-folder-run
docker run --rm --user 0:0 --entrypoint /bin/sh -v tg-folder-run:/run/tg-folder tg-folder:reader \
  -c "chown $(id -u):$(id -g) /run/tg-folder && chmod 700 /run/tg-folder"
```

Collector with file access:

```sh
mkdir -p -m 700 "$P/downloads"
docker run $SAFE -v "$P/private:/private" -v "$P/index:/index" -v "$P/downloads:/downloads" \
  -v tg-folder-run:/run/tg-folder tg-folder:telegram sync --profile /private --index /index \
  --watch 300 --downloads /downloads --transfer-socket /run/tg-folder/files.sock
```

Reader:

```sh
docker run -i $SAFE --network none -v "$P/index:/index:ro" -v tg-folder-run:/run/tg-folder \
  tg-folder:reader serve --mode indexed --index /index --transfer-socket /run/tg-folder/files.sock
```

`tg_transfer` returns a path relative to `/downloads`, which is `$P/downloads` on the host. The reader container does not see the files.

The bot needs outgoing network access. Use a separate volume for its socket if the collector must not reach it.

```sh
mkdir -p -m 700 "$P/bot"
docker run -it $SAFE -v "$P/bot:/state" tg-folder:bot bot init --state /state
docker run $SAFE -v "$P/bot:/state" -v tg-folder-run:/run/tg-folder \
  tg-folder:bot bot run --state /state --socket /run/tg-folder/bot.sock
```

Add `--bot-socket /run/tg-folder/bot.sock --bot-label my-project` to the reader.

## Notes

- `-e TG_FOLDER_LOG=json` turns the log of `sync` and `bot run` into JSON lines.
- Two containers respect the session lock only when they mount the same `private` directory on the same machine. Never copy a session to another host.
- Mount only the directories shown. Do not mount your home directory, source code or the Docker socket.
- Anyone who can start containers can read these directories.
