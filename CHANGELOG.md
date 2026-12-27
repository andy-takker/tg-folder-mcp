# Changelog

Changes that users notice. Versions follow [Semantic Versioning](https://semver.org/).

## 0.1.0

First public version.

- **Read one Telegram folder.** An agent lists chats, shows recent messages, searches the text and reads the messages around a match. It cannot send anything from your account or reach other chats.
- **Search by word forms** in Russian and English. Irregular forms may be missed. Ticket keys such as `API-314` match exactly.
- **Local index** for 14 days by default, up to 3650. The MCP server needs neither the network nor your Telegram session. A live mode without an index is available too.
- **Honest answers.** Lists of chats, recent messages, search results and context say how fresh they are and whether something may be missing.
- **Files on request**, with limits for size and disk space. Interrupted downloads continue.
- **Questions through your own bot.** The agent sends a summary or a question and waits for your reply.
- **One dialogue and one command:** `tg-folder setup` connects everything, `tg-folder start` runs it. `tg-folder autostart` does it at every login on macOS.
- **`tg-folder chats`** hides single chats of the folder from the agent.
- **`tg-folder doctor`** checks the installation without the network and prints no private data. It also shows how the last update ended.
- **A demo** with invented messages in Russian or English, without an account.
- Logs as text or JSON.
- Examples for Claude Code, Codex and OMP. Docker images that you build yourself.
