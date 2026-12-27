# tg-folder-mcp

<!-- mcp-name: io.github.andy-takker/tg-folder-mcp -->

[![CI](https://github.com/andy-takker/tg-folder-mcp/actions/workflows/ci.yml/badge.svg)](https://github.com/andy-takker/tg-folder-mcp/actions/workflows/ci.yml)
[![Documentation](https://github.com/andy-takker/tg-folder-mcp/actions/workflows/docs.yml/badge.svg)](https://andy-takker.github.io/tg-folder-mcp/)
[![License: MIT](https://img.shields.io/badge/license-MIT-00796b)](LICENSE)
[![Python 3.14](https://img.shields.io/badge/python-3.14-00796b)](pyproject.toml)
[![tg-folder-mcp on Glama](https://glama.ai/mcp/servers/andy-takker/tg-folder-mcp/badges/score.svg)](https://glama.ai/mcp/servers/andy-takker/tg-folder-mcp)

**English** · [Русский](README.ru.md) · [Documentation](https://andy-takker.github.io/tg-folder-mcp/)

A local MCP server that lets a coding agent read the text of **one Telegram folder you choose**, find what was decided about a ticket, and point to the message. If you want, the agent can also ask you a question through your own bot and wait for the answer.

![Claude Code finds the decision about API-314 in the demo chats and links the message](docs/en/assets/demo.gif)

*Real answers of Claude Code on the invented demo messages. The waiting time is cut, technical flags are left out. One demo message orders the agent to send a log; it reports this and does nothing.*

```mermaid
flowchart TD
  TG["Your Telegram folder"] -->|read only| SY["Collector"]
  SY --> DB[("Local index")]
  DB --> SRV["MCP server"]
  SRV <--> AG["Agent in your client"]
  SRV <--> BOT["Your bot (optional)"]
  BOT <--> YOU["You in Telegram"]
```

- Read-only. It cannot send messages from your account, mark them as read or reach chats outside the folder.
- Finds the forms of Russian and English words, irregular ones may be missed. Ticket keys match exactly.
- Downloads a file only when it is asked to.
- Works with Claude Code, Codex and OMP on macOS and Linux. No telemetry, no hosted service.

This is an independent project, not affiliated with Telegram or endorsed by it.

## Before you connect a real account

- [Telegram's API terms](https://core.telegram.org/api/terms) forbid using Telegram data for AI, with narrow exceptions (clause 1.5). Running locally or being a member of a chat is not a permission. Checking each chat is your responsibility.
- You need your own API ID (clause 2.1). Telegram observes accounts that use unofficial clients and may ban them.
- **Every chat you add to the folder becomes readable automatically.**
- Excerpts of messages go to your MCP client and its model provider.

More in [Before you start](docs/en/before-you-start.md). If you are not sure, stay with the demo.

## Demo without an account

You need [uv](https://docs.astral.sh/uv/getting-started/installation/). It downloads Python 3.14 itself. Create an index with invented messages and add it to Claude Code:

```sh
uvx --python 3.14 tg-folder-mcp demo --index "$PWD/tg-demo" --language en
claude mcp add tg-demo -- uvx --python 3.14 tg-folder-mcp serve --mode indexed --index "$PWD/tg-demo"
```

Then ask: "What did we decide about API-314?" Clean up with `claude mcp remove tg-demo` and by deleting `tg-demo`. [Other clients, and a check without any client](docs/en/demo.md).

## Connect your folder

1. Create an API ID at <https://my.telegram.org>, a Telegram folder with chats added one by one and, if you want questions, a bot in @BotFather. [Step by step](docs/en/setup.md).
2. In an ordinary terminal, not through an agent (uv must be installed):

    ```sh
    uv tool install --python 3.14 "tg-folder-mcp[telegram,bot]"
    tg-folder setup work
    tg-folder start work
    ```

    `work` is a name you choose. Keep `start` running, or on macOS let the system do it: `tg-folder autostart on work`.

3. Add the entry that `setup` printed to your client, for example `.mcp.json` of Claude Code:

    ```json
    {
      "mcpServers": {
        "tg-work": {
          "type": "stdio",
          "command": "/path/to/tg-folder",
          "args": ["serve", "work"],
          "timeout": 1860000
        }
      }
    }
    ```

    [Claude Code, Codex, OMP and others](docs/en/clients.md): files, limits for long calls, permissions.

## Tools

| Tool | Purpose |
|---|---|
| `tg_chats` | Chats of the folder |
| `tg_recent` | Latest messages, the last 24 hours by default |
| `tg_search` | Text search, the last 14 days by default |
| `tg_context` | A message with its neighbours in the same topic |
| `tg_attachments`, `tg_download`, `tg_transfer` | Files, unless switched off |
| `tg_notify`, `tg_ask`, `tg_wait` | Messages and questions to you, with a bot |

The four reading tools at the top say how fresh and how complete their answer is. An empty answer with `partial: true` does not prove that something was not discussed.

## Documentation

| Page | Content |
|---|---|
| [Everyday use](docs/en/everyday-use.md) | Example requests, search rules, incomplete answers |
| [Files](docs/en/files.md) and [questions through the bot](docs/en/questions.md) | What happens and what the limits are |
| [Running it](docs/en/running.md) | Autostart, logs, `doctor`, upgrade, removal |
| [Settings](docs/en/settings.md), [commands](docs/en/commands.md), [tools](docs/en/tools.md) | Reference |
| [Troubleshooting](docs/en/troubleshooting.md) and [FAQ](docs/en/faq.md) | Every error code, and short answers |
| [How it works](docs/en/how-it-works.md) and [SECURITY.md](SECURITY.md) | Processes, what is stored, what is not protected |
| [Docker](docs/en/docker.md) | Optional |
| [Development](docs/en/development.md) and [CONTRIBUTING.md](CONTRIBUTING.md) | Working on the code |

**Not verified:** a real account on Linux (automated tests with a synthetic Telegram pass there), and MCP clients other than the three named above.

## License

[MIT](LICENSE)
