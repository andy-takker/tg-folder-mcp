# Files

The agent can save a photo or a document from a chat of the folder to your disk. It happens only when a tool is called for one particular attachment. Nothing is downloaded in advance, and the index does not even record that a message had an attachment.

Downloads are switched on by default and work while `tg-folder start` is running.

## Ask for a file

- "Download the last diagram from the Releases chat."
- "Save the PDF from the message about API-314."

The agent takes three steps:

1. `tg_attachments` shows what is attached: one message, or the last 50 messages of a chat.
2. `tg_download` starts the download and returns at once with a `job_id`.
3. `tg_transfer` shows the progress and, at the end, the name of the file and its SHA-256 checksum.

If several files fit, the agent should ask you which one you mean.

## Where the files are

In `files` inside the [instance directory](settings.md#instance-directory), by default `~/.local/share/tg-folder/work/files`. The tools return only the name of the file, relative to this directory.

The server chooses the name itself, for example `20261227-0123456789abcdef.pdf`: the date, the number of the job and an extension. From the name given by the sender it takes only the extension, and only a known one. If there is none, it goes by the type of the file. An unknown type gets `.bin`.

The server never runs, unpacks or deletes finished files. It may read a saved file again to check that it has not changed. It also **does not scan them for malware**. Clean the directory yourself.

## Which version of a photo you get

`variant` can be:

- `best`, the default: for a photo the largest version that Telegram keeps, which is not the original of the camera; for a document the original bytes;
- `thumbnail`: a small preview, if Telegram has one.

## Limits

| Limit | Default | Setting |
|---|---|---|
| Size of one file | 4096 MB | `files.max_file_mb` |
| Everything in the directory | 8192 MB | `files.quota_mb` |
| Disk space that stays free | 512 MB | `files.reserve_mb` |
| Downloads at the same time | 1 | — |
| File requests per minute | 30 | — |

A file is available only while its message is within `history_days`. To change the limits or to switch downloads off, see [Settings](settings.md#files).

## Interrupted downloads

If the connection breaks for a moment, the download goes on by itself. If it stops with the state `paused`, for example because `start` was stopped, ask for the same file again within 24 hours: it continues from where it was. An older unfinished part is deleted at the next `start`.

If you lose access to the chat or the attachment is replaced during a download, the download stops and its unfinished data is deleted. A finished file stays.

## Permission in the client

`tg_download` writes to your disk, so your client may ask you first. A non-interactive run needs a permission in advance: see [Connect a client](clients.md).
