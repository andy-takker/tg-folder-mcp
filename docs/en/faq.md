# FAQ

## Is this allowed by Telegram?

Clause 1.5 of the API terms forbids using Telegram data for AI, with narrow exceptions. Read [Before you start](before-you-start.md) and decide for each chat. If you are not sure, use only the demo.

## Can my account be banned?

It is possible. Telegram observes all accounts that use unofficial clients. The tool only reads and keeps its requests slow, but there is no guarantee.

## Can the agent write to my colleagues?

Not through this server. It has no tool for that. The bot writes only to you.

## Will people see that I have read their messages?

No. The server does not mark anything as read.

## Can I use several folders?

Yes, with one instance for each. See [Two folders at once](settings.md#two-folders-at-once).

## Can I use it with a bot token instead of my account?

No. A bot cannot read your folders. Reading needs your account; the bot is only for questions.

## Why must the folder list its chats one by one?

A rule such as "all groups" changes the folder without your knowledge, and a chat could open for the agent by accident.

## Why does a chat not show up?

Usually its content is protected from copying. Stop `start` and run `tg-folder chats work` to see the reason. For a private chat the list cannot show protection.

## Why does the answer say `partial`?

Something may be missing, for example because there are more than eight chats or an older period is not loaded. See [Complete or not](everyday-use.md#complete-or-not).

## Can it search further back than 14 days?

Yes. Set [`history_days`](settings.md#sync), for example to 90. The first load then takes longer.

## Does it find synonyms?

No. It finds forms of the same word, and may miss irregular ones. It does not find other words with the same meaning. The agent can try several words itself.

## Does it work offline?

Search works without a network for 15 minutes after the last check of the folder. The demo works offline always.

## Must `start` run all the time?

Yes, as long as you want to use real data. On macOS [autostart](running.md#start-at-login-on-macos) takes care of it.

## Can several agents use it at once?

Yes. The index can have any number of readers. Every question has its own ID, so the answers do not get mixed up.

## Does the agent continue by itself when I answer in Telegram?

Only if it is waiting in `tg_wait` at that time. If it has finished its turn, write "check the answer" in the session.

## Where is my data?

In `~/.local/share/tg-folder` on your machine. Excerpts go to your model provider when the agent calls a tool. See [What leaves your machine](before-you-start.md#what-leaves-your-machine).

## Is there a version for Windows?

No. The server relies on functions of macOS and Linux. WSL has not been tried.

## Is it on PyPI?

Yes, as [tg-folder-mcp](https://pypi.org/project/tg-folder-mcp/). See [Install uv and the command](setup.md#1-install-uv-and-the-command).
