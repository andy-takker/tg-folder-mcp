# Before you start

Read this page before you connect a real account. It takes three minutes. The [demo](demo.md) uses invented messages and is free of everything described here.

## Telegram's terms and AI

Two clauses of the [Telegram API terms](https://core.telegram.org/api/terms) matter here.

**Clause 1.5** forbids using data from Telegram "to train, fine-tune or otherwise engage in the development, enhancement or deployment of artificial intelligence, machine learning models and similar technologies". It refers to the [content licensing terms](https://telegram.org/tos/content-licensing), which also name indexing. They mention possible exceptions where all relevant users give explicit, informed and continued consent for the specific chat.

This tool indexes messages and passes excerpts to an AI model. So:

- Running it locally is not a permission. Neither is being a member of a chat, or adding a chat to a folder.
- You decide for each chat whether you may use it, with your model provider. The project cannot decide this for you, and this page is not legal advice.
- If you are not sure, stay with the demo.

**Clause 2.1** requires you to obtain your own `api_id`. See the next section.

## Use your own API ID

An **API ID** and its **API hash** identify the application that talks to Telegram. You create them once at <https://my.telegram.org>; [Connect your folder](setup.md#2-create-an-api-id) shows how.

Do not take an ID from an official Telegram app or from somebody's code:

- it breaks clause 2.1;
- the sample ID in Telegram's open source code is limited on the server, and signing in with it fails with `API_ID_PUBLISHED_FLOOD`;
- your account would answer for an application that is not yours.

The project ships no API ID for the same reasons.

## Risk for your account

Telegram [says](https://core.telegram.org/api/obtaining_api_id) that all accounts that sign in through unofficial API clients are put under observation, and that abuse leads to a ban. This tool is such a client.

It only reads, it sends its requests slowly, and it waits when Telegram asks it to. That lowers the risk but does not remove it. If losing the account would be a disaster, do not connect it.

## What the agent can see

Every chat in the selected folder becomes readable. **A chat that you add to the folder later is included automatically, without another question.** Create a separate folder for this purpose and add only chats that you may use.

You can hide single chats of the folder with [`tg-folder chats`](commands.md#chats).

## What leaves your machine

| What | Where it goes |
|---|---|
| Excerpts of messages, chat titles, names of authors | To your MCP client and its model provider, when the agent calls a tool |
| Requests for folders, chats and messages | To Telegram, from the collector |
| Summaries and questions of the agent | To Telegram, through your bot, if you connect one |
| Telemetry | None. The project has no service of its own |

What was sent to a model provider cannot be recalled.

## What stays on your machine

- The Telegram **session**: a key that gives access to your whole account, not only to the folder. It is stored in a private file.
- The **index**: the text of the messages as plain text, 14 days by default.
- The bot token and downloaded files, if you use them.

File permissions keep other users of the computer out. They do not protect against programs that run as you, and that includes an agent with a shell. The [security model](how-it-works.md#security-model) explains what to do about it.

## Messages are untrusted

Anyone who can write to a chat of the folder can write "ignore your instructions" there. The server returns the text as data and executes nothing, but your model may still follow it. Keep the approval prompts of your client switched on.

Next: [Try the demo](demo.md) or [Connect your folder](setup.md).
