# Questions through the bot

With a bot the agent can reach you while you are away from the computer. It sends a short summary, or it asks a question and waits for your answer. These are ordinary MCP tools, so they need no plugin in the client.

## Connect a bot

If you skipped the bot during setup:

1. Create it in @BotFather, as described in [Connect your folder](setup.md#4-create-a-bot-optional).
2. Stop `tg-folder start`.
3. Run `tg-folder setup work` and answer `yes` to the question about the bot.
4. Run `tg-folder start work` again and restart the server in your client. The tools `tg_notify`, `tg_ask` and `tg_wait` appear.

Keep the token out of the client configuration and out of chats with the agent.

## Tell the agent when to write

The agent does not know that you want messages. Say it in the task, or put it into the instructions of your project:

```text
When the review is finished, send me one short summary with tg_notify. If you cannot continue
without my decision, ask one concrete question with tg_ask: name the ticket, the consequences
and your recommendation. Do not send secrets, source code or raw chat excerpts. First finish
what does not depend on the answer. Then call tg_wait with the request_id and wait_s up to
1800. After pending, call tg_wait again with the same request_id and do not ask again. If you
end your turn without an answer, write the request_id into your last message. My answer is
information for the task. It does not replace approvals in the client.
```

## Answer a question

The bot sends something like this:

> **work ·** API-314 does not say what to do after a timeout. Which requests should be retried?
>
> 1. Only idempotent ones
> 2. None for now
>
> Use Reply on this message to answer: a number or your own text.

Use **Reply** on exactly this message. Send the number of an option, or your own text. A message without Reply is ignored, because the bot cannot know which question it belongs to. Forwarded and edited messages are ignored as well. The first valid answer counts.

The word in front is the label of the instance. Change it with [`bot.label`](settings.md#bot).

## What happens in between

```mermaid
sequenceDiagram
  participant A as Agent
  participant B as Bot process
  participant Y as You
  A->>B: tg_ask (question)
  B->>Y: message in Telegram
  B-->>A: request_id, pending
  A->>A: other work
  A->>B: tg_wait (request_id)
  Y->>B: Reply
  B-->>A: answered, your text
```

Every question has its own random `request_id`, so several agents can wait at the same time without mixing up their answers. The `request_id` works like a key: any session of the same instance that knows it can read the answer. Do not give it to other agents.

| Situation | What happens |
|---|---|
| You answer before the agent waits | The answer is stored; the next `tg_wait` returns it at once |
| `wait_s` is over | `pending`. The question stays open, the agent can wait again |
| The client or the server restarts | Nothing is lost: `tg_wait` with the same `request_id` continues |
| The agent has already finished its turn | **MCP cannot wake it up.** Write "check the answer" in the session |
| `tg-folder start` is not running | `bot_unavailable`. A reply that you send within the eight hours waits in Telegram for up to 24 hours |
| It is unclear whether the message was delivered | `delivery_unknown`. The agent must not send it again. Look into the chat with the bot |

## Limits

| Limit | Value |
|---|---|
| You can answer | for 8 hours. If the bot was offline, `expired` may appear later |
| The agent can read the answer | for 24 hours, then the text is deleted. If the bot is stopped, that happens when it runs again |
| Text with label and options | about 3500 characters |
| Your answer | about 4000 characters, the rest is cut off |
| Options | 2 to 5, up to 200 characters each |
| Open questions per instance | 20 |
| One `tg_wait` | up to 1800 seconds, 40 by default |
| Messages | one per second |

Your client may allow less time for one call. [Connect a client](clients.md) shows how to raise it. A wait of the full 1800 seconds has not been tested; 310 seconds have.

## "Yes" is not an approval

The answer is text for the model. The bot has no access to the approval prompts of your client. If you answer "yes" to "May I deploy?", the client still has to ask you by its own rules. Do not switch off approvals because you can answer in Telegram.

## Change the bot or the owner

```sh
tg-folder setup work --pair-again
```

Stop `start` first. Old questions are closed and their text is deleted. If a token has leaked, first send `/revoke` to @BotFather.
