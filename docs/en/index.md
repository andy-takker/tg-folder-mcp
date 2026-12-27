# tg-folder-mcp

tg-folder-mcp lets a coding agent read the text of **one Telegram folder that you choose**. The agent can find what was decided about a ticket, quote the message and give you a link to it. If you want, it can also send you a question through your own Telegram bot and wait for the answer.

It is an MCP server. MCP is the protocol through which agents such as Claude Code, Codex or OMP call external tools. The server runs on your machine and talks to the client over stdin and stdout.

> **Read this before you use a real account.** Telegram's API terms restrict the use of Telegram data with AI. Start with [Before you start](before-you-start.md). The [demo](demo.md) needs no account.

This is an independent project. It is not affiliated with Telegram or endorsed by it.

## Who it is for

You are a developer. Decisions about your tasks are made in Telegram chats, and your agent does not know about them. You are allowed to use these chats with your model provider, and you want to give the agent exactly those chats and nothing else.

## What an exchange looks like

> **You:** What did we decide about API-314?
>
> **Agent** calls `tg_search`, then `tg_context` for the best match.
>
> **Agent:** Retry only idempotent requests. Someone first proposed to retry every request after a timeout; the next message narrowed it down. Source: Development, message 11, with a link.

The [demo](demo.md) contains exactly this conversation.

## How it works

```mermaid
flowchart TD
  TG["Your Telegram folder"] -->|read only| SY["Collector"]
  SY --> DB[("Local index")]
  DB --> SRV["MCP server"]
  SRV <--> AG["Agent in your client"]
  SRV <--> BOT["Your bot (optional)"]
  BOT <--> YOU["You in Telegram"]
```

- The **collector** reads the chats of the folder and stores their text in the **index**, a SQLite file on your disk. It checks the folder again every few minutes.
- The **MCP server** is started by your client. It only reads the index. It has no network access of its own and never opens your Telegram session.
- The **bot** delivers questions of the agent to you and brings your answers back.

One command, `tg-folder start`, runs the collector and the bot. [How it works](how-it-works.md) has the details.

## What it can do

- List the chats of the folder, show recent messages, search the text, and show a message with its neighbours. See [Everyday use](everyday-use.md).
- Find other forms of a Russian or English word (irregular ones may be missed), and ticket keys such as `API-314` exactly.
- Save a photo or a document to your disk when you ask for it. See [Files](files.md).
- Send you a summary or a question and wait for your reply. See [Questions through the bot](questions.md).
- Say how fresh and how complete the messages it returns are.

## What it cannot do

- It cannot send, edit or delete messages from your account, and it does not mark anything as read.
- It cannot reach chats outside the folder, Saved Messages or the chats that deliver login codes.
- It skips protected content, forwarded messages and messages that delete themselves.
- It does not search messages without text. Photos and documents without a caption can still be found as files and saved.
- It does not search by meaning and knows no synonyms.
- It does not transcribe voice messages and does not read text in pictures.
- It cannot wake up an agent that has already finished its turn.
- It does not run on Windows.

## What was tested

| Part | State |
|---|---|
| macOS on Apple Silicon | Automated tests; with a real account: sign-in, first load, a question through the bot |
| Linux in Docker containers, arm64 | Automated tests with a synthetic Telegram |
| Linux outside containers, amd64 | Automated tests with a synthetic Telegram; **not verified with a real account** |
| OMP 19.8.14, Claude Code 2.1.358, Codex 0.180.0 | Automated tests with a local stub instead of a model |
| Other MCP clients | **Not verified** |

## Where to go next

1. [Before you start](before-you-start.md): terms, risks, and what leaves your machine.
2. [Try the demo](demo.md): five commands, no account.
3. [Connect your folder](setup.md): API ID, bot, folder, first load.
4. [Connect a client](clients.md): OMP, Claude Code, Codex.
