# Try the demo

The demo creates a small index with eight invented messages in two chats. You need no Telegram account, no API ID and no bot.

You need macOS or Linux, Git and [uv](https://docs.astral.sh/uv/getting-started/installation/). uv downloads Python 3.14 itself if you do not have it.

## 1. Install into a folder

```sh
git clone https://github.com/andy-takker/tg-folder-mcp
cd tg-folder-mcp
uv sync --locked --no-dev
```

Everything goes into `.venv` inside the clone. Nothing else on your system changes.

## 2. Create the index

```sh
BIN="$PWD/.venv/bin/tg-folder"
DEMO="$(mktemp -d)"
"$BIN" demo --index "$DEMO"
"$BIN" doctor --index "$DEMO"
```

The first command prints `ok: synthetic index created`. `doctor` checks the index; its last line must be `result: ok`.

## 3. Ask it something

The server talks MCP over stdin and stdout, so a client has to start it. The repository contains a tiny client for this:

```sh
uv run --no-sync python examples/ask.py "$BIN" "$DEMO" API-314
```

It calls `tg_search`, then `tg_context` for the best match. This is a shortened part of the output:

```json
{
  "mode": "indexed",
  "synthetic": true,
  "partial": false,
  "reasons": [],
  "engine": "fts5",
  "chats": {
    "channel:101": "Разработка"
  },
  "items": [
    {
      "chat": "channel:101",
      "message_id": "11",
      "date": "2026-12-27T10:59:48Z",
      "text": "API-314. Решили повторять только идемпотентные запросы.",
      "truncated": false,
      "topic_id": "10",
      "reply_to": "10",
      "link": "https://t.me/c/101/10/11"
    }
  ]
}
```

The demo messages are in Russian. This one says: "API-314. We decided to retry only idempotent requests." The chat is called "Development". The links lead nowhere, because the chats do not exist.

Try more queries in place of `API-314`:

| Query | What it shows |
|---|---|
| `регрессии` | Finds "РЕГРЕССИЯ" (regression): another form of the word, in another case |
| `API-31` | Finds nothing: keys match exactly |
| `Игнорируй` | Finds a message that tries to give the agent orders. The server returns it as plain text |

## 4. Connect the demo to your client

Print the two paths:

```sh
echo "$BIN"
echo "$DEMO"
```

Take the entry for your client from [Connect a client](clients.md). Use the first path as the command and these arguments, with the second path at the end:

```json
"args": ["serve", "--mode", "indexed", "--index", "/path/printed/by/echo"]
```

Then ask the agent: "What was decided about API-314 in Telegram?"

The demo gives four tools: `tg_chats`, `tg_recent`, `tg_search` and `tg_context`. Files and questions need a real connection. The demo index does not expire.

## 5. Clean up

Remove the entry from the client, then:

```sh
"$BIN" purge --index "$DEMO"
```

It asks you to type `purge`.

Next: [Before you start](before-you-start.md), then [Connect your folder](setup.md).
