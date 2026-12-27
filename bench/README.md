# Benchmark

Measures start time, latency, memory, CPU and sizes with synthetic data only, through a real MCP
stdio client. No Telegram account or Bot API token is used. It needs Docker unless you pass
`--no-docker`.

```sh
uv sync --locked --all-extras
.venv/bin/python bench/run.py --quick    # about a minute
.venv/bin/python bench/run.py            # full run, about an hour (ten 5-minute idle windows)
```

`bench/results/` (or `--out DIR`) receives `<full|quick>-<os>-<arch>.json` with the raw numbers and
a `.md` summary of the same: environment (CPU, RAM, versions, seed, exact command), pass/fail
against the targets, reader import time, latency and protocol bytes, memory, CPU and RSS per
process for every mode, writer, bot and client combination, source request counts of live and sync
(also with 200 quiet chats), waiting questions, and install, image and index sizes. Full results
are committed; quick ones are ignored by git.

`index_scenarios.py` adds: texts near 4 KB with a query that rejects every candidate; removal of
chats holding 20% and 50% of the messages, expiry and close while a reader is running (writer time,
how long the chat stays visible, reader errors and latency, deleted text left in the file); rows
whose verification is overdue; a container sync that can write only the profile and the index; and,
in full runs only, index growth over 45 days (with `VACUUM` for comparison) and the cycles needed
to re-verify everything after 48 hours offline.

Options: `--idle-s`, `--requests`, `--messages`, `--file-mib` and the others listed by `--help`
override either preset. `--no-docker` skips the image build and container cold start,
`--no-install` the wheel and clean environments (both need a network or a warm cache).

## Reading the numbers

- The data: 100 000 Russian and English messages in 25 chats over 14 days, fixed seed
  (`generate.py`), written by the product's index writer. Quick mode uses 10 000. One message in
  200 is about 4000 characters long.
- Live and sync processes run `fake_server.py`, which holds the synthetic Telegram in the same
  process. Its share of RSS is reported separately; it is largest for sync. Live uses a smaller
  world (`--live-messages`), and its latency contains no network time.
- One process owns a live session, so there is no four-client live scenario.
- `uss` needs privileges on macOS and `pss` exists only on Linux; unavailable values are empty.
- The targets were set for Linux with 2 CPUs and 4 GiB RAM. Run it there (or record the machine)
  before quoting a result.
- The base install includes `cryptography`, usually its heaviest package, through the MCP SDK's
  `pyjwt[crypto]` dependency.
