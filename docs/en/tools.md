# Tools

The agent calls these tools; you normally do not. This page is for the details: arguments, defaults, limits and the fields of the results.

| Tool | Purpose | Available |
|---|---|---|
| [`tg_chats`](#tg_chats) | List the chats of the folder | always |
| [`tg_recent`](#tg_recent) | Latest messages | always |
| [`tg_search`](#tg_search) | Search the text | always |
| [`tg_context`](#tg_context) | A message with its neighbours | always |
| [`tg_attachments`](#tg_attachments) | What is attached to messages | with files |
| [`tg_download`](#tg_download) | Start a download | with files |
| [`tg_transfer`](#tg_transfer) | State of a download, or cancel it | with files |
| [`tg_notify`](#tg_notify) | Send you a message | with the bot |
| [`tg_ask`](#tg_ask) | Ask you a question | with the bot |
| [`tg_wait`](#tg_wait) | Wait for your answer | with the bot |

## Common rules

- **Chat key:** `channel:101` for channels and supergroups, `chat:42` for small groups, `user:73` for private chats. The agent gets the keys from `tg_chats`.
- **Message number:** a string such as `"11"`. It is unique only within its chat.
- **Time:** RFC 3339 with an offset, such as `2026-12-01T00:00:00+03:00`. Results are in UTC. `since` is included, `until` is not.
- **Unknown arguments** are refused.
- A result has at most 24 KiB. If something had to be left out, `reasons` contains `budget`.
- An error looks like `{"error": {"code": "…", "hint": "…"}}`, sometimes with `retry_after_s`. All codes are in [Troubleshooting](troubleshooting.md#error-codes).

The four reading tools return these fields:

| Field | Meaning |
|---|---|
| `mode` | `indexed`, or `live` for [live mode](how-it-works.md#live-mode) |
| `synthetic` | `true` only for the demo |
| `checked_at` | When access to the folder was last confirmed |
| `data_as_of` | The oldest load time among the chats of this answer, or `null` if it is unknown |
| `partial` | `true` if something may be missing |
| `reasons` | Why: [the list](everyday-use.md#complete-or-not) |
| `next_cursor` | Value for the next page, or `null` |
| `items` | The results |

`tg_recent`, `tg_search` and `tg_context` also return `chats`, a map from chat keys to titles, and items with these fields:

| Field | Meaning |
|---|---|
| `chat`, `message_id`, `date` | Where and when |
| `text` | The text or an excerpt |
| `truncated` | `true` if the text was shortened |
| `author` | Display name, if known |
| `edited_at` | Time of the last edit |
| `topic_id` | Topic, in groups with topics |
| `reply_to` | Number of the message in the same chat that this one answers |
| `link` | Link to the message; only for channels and supergroups |
| `attachment` | Only in live mode with downloads: type, size, versions, name |

`tg_chats`, `tg_recent` and `tg_search` return `coverage`:

| Field | Meaning |
|---|---|
| `chats_scanned`, `chats_available` | Chats read by this call, chats in the folder |
| `since`, `until` | The period that was really searched. Not in `tg_chats` |
| `gaps` | Gaps by chat: `chat`, `reason`, and sometimes `since`, from which moment the data is complete |

### Pages

Without `chats`, `tg_recent` and `tg_search` walk through the folder in groups of eight chats. To get the next group, the agent repeats the same arguments with `cursor` set to `next_cursor`. The cursor does not page inside one chat. For the reason `limit` the agent repeats the call for that chat with `until` set to `since` of its gap. If the gap has no `since`, it repeats the call with a higher `limit`, up to 20.

## `tg_chats`

| Argument | Default | Limits |
|---|---|---|
| `limit` | 25 | 1 to 50 |
| `cursor` | — | `next_cursor` of the previous page |

Each item has `chat` and `title`.

## `tg_recent`

| Argument | Default | Limits |
|---|---|---|
| `since` | 24 hours before `until` | the period is at most 3650 days |
| `until` | now | |
| `chats` | the whole folder | 1 to 8 different keys |
| `limit` | 12 | 1 to 20 |
| `cursor` | — | |

The newest message of every active chat comes first, then the others by date. An excerpt has up to 240 characters.

## `tg_search`

| Argument | Default | Limits |
|---|---|---|
| `query` | **required** | 1 to 160 characters |
| `since` | 14 days before `until` | the period is at most 3650 days |
| `until` | now | |
| `chats` | the whole folder | 1 to 8 different keys |
| `limit` | 8 | 1 to 20 |
| `cursor` | — | |

The rules of matching are in [How search works](everyday-use.md#how-search-works). There are no operators: quotes, `OR` and `*` have no special meaning.

Messages with the exact phrase come first, then the newest. If `until` is given, the order is strictly by date. An excerpt has up to 240 characters around the match.

The index gives candidates from new to old, and the search does not always look at all of them. In one chat it stops when it has enough results: `limit` exact phrases, or `limit` results of any kind after 200 candidates. It also stops after 2,000 candidates or 500,000 characters. The chat then has the reason `limit`, even if nothing was found.

The result has one more field, `engine`: `fts5` for the index, `telegram` for live mode.

## `tg_context`

| Argument | Default | Limits |
|---|---|---|
| `chat` | **required** | |
| `message_id` | **required** | |
| `before` | 3 | 0 to 5 |
| `after` | 3 | 0 to 5 |

Returns the message and its neighbours in the same chat and topic, the oldest first, with up to 1200 characters each.

## `tg_attachments`

| Argument | Default | Limits |
|---|---|---|
| `chat` | **required** | |
| `message_id` | — | Without it: the last 50 messages of the chat |
| `limit` | 5 | 1 to 10 |

Asks Telegram through the collector and downloads nothing.

| Field | Meaning |
|---|---|
| `items` | `chat`, `message_id`, `date`, `type` (`photo` or `document`), `size` in bytes, `variants`, and `name` and `mime` if known |
| `scanned` | How many `messages` were looked at, `newest_id`, `oldest_id` |
| `partial` | `true` if there may be more |

## `tg_download`

| Argument | Default | Limits |
|---|---|---|
| `chat` | **required** | |
| `message_id` | **required** | |
| `variant` | `best` | `best` or `thumbnail` |

Starts or resumes a download and returns at once, with the same fields as `tg_transfer`. A second request for the same attachment does not start a second download.

## `tg_transfer`

| Argument | Default | Limits |
|---|---|---|
| `job_id` | **required** | from `tg_download` |
| `action` | `status` | `status` or `cancel` |

| Field | Meaning |
|---|---|
| `job_id`, `size`, `bytes_done` | The job, expected and saved bytes |
| `state` | `running`, `paused`, `complete`, `failed` or `cancelled` |
| `poll_after_s` | While it runs: when to ask again |
| `error`, `hint`, `retry_after_s` | Why it stopped |
| `chat`, `path`, `sha256`, `mime` | When complete. `path` is relative to the [download directory](files.md#where-the-files-are) |

`cancel` deletes only unfinished data.

## `tg_notify`

| Argument | Default | Limits |
|---|---|---|
| `text` | **required** | 1 to 3500 characters together with the label, see [Length](#length) |

Returns `status` (`sent` or `delivery_unknown`) and `id`. It expects no reply.

## `tg_ask`

| Argument | Default | Limits |
|---|---|---|
| `question` | **required** | 3500 characters together with the label and the options, see [Length](#length) |
| `options` | — | 2 to 5 texts, up to 200 characters each |

Returns at once: `status` (`pending` or `delivery_unknown`), `request_id` and `expires_at`.

## `tg_wait`

| Argument | Default | Limits |
|---|---|---|
| `request_id` | **required** | from `tg_ask` |
| `wait_s` | 40 | 0 to 1800 seconds |

| `status` | Meaning | More fields |
|---|---|---|
| `answered` | You have answered | `answer`, `answered_at`, `repeated`, `question`, `options` |
| `pending` | No answer yet, the question is open | `expires_at` |
| `expired` | Eight hours are over. While the bot is offline the status stays `pending` | |
| `delivery_unknown` | It is unknown whether you got the question | |
| `closed` | The bot or its owner was replaced | |

`answer` is `{"kind": "option", "index": 1, "text": "…"}` or `{"kind": "text", "text": "…"}`. `repeated` is `true` if this answer was already returned before. A very long question may come back shortened, with `question_truncated: true`.

## Length

Telegram counts UTF-16 units. Most letters are one unit, most emoji are two.

- A message to you has at most 3500 units. The label, the separator after it, the numbers of the options and the line breaks count too. A longer one is refused with `too_long`.
- Your answer is cut at 4096 units when it arrives. `tg_wait` returns all that was stored.
