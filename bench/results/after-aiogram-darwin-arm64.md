# tg-folder benchmark

Synthetic data only. Not verified against a live Telegram account.

Command: `.venv/bin/python bench/run.py --no-install --no-docker --idle-s 30 --warmups 5 --out /tmp/tgbench` (commit 1c5b2aa-dirty)

Apple M4 Max, 14 CPUs, 36.0 GiB, macOS-27.3.1-arm64-arm-64bit-Mach-O

Versions: python 3.14.5, sqlite 3.50.4, tg-folder-mcp 0.1.0, mcp 2.4.1, pydantic 2.14.4, telethon 1.46.0, aiogram 3.34.0, psutil 7.2.2

Parameters: quick=False, seed=20261226, messages=100000, live_messages=5000, cold_starts=20, warmups=5, requests=100, memory_calls=1000, idle_s=30, file_mib=256, questions=20, waits=32, watch=300, install=False, docker=False

## Targets

| metric | limit | measured | status |
| --- | --- | --- | --- |
| cold start p95 | 1500 ms | 301.1 ms | pass |
| reader peak RSS | 120 MiB | 80.7 MiB | pass |
| live peak RSS (with synthetic Telegram) | 160 MiB | 84.9 MiB | pass |
| indexed recent p95 | 100 ms | 1.39 ms | pass |
| indexed context p95 | 100 ms | 1.69 ms | pass |
| indexed search_frequent p95 | 200 ms | 2.08 ms | pass |
| indexed search_rare p95 | 200 ms | 1.69 ms | pass |
| indexed search_empty p95 | 200 ms | 1.2 ms | pass |
| 4 KB texts search_never_at_boundary p95 | 200 ms | 60.22 ms | pass |
| 4 KB texts search_8_chats p95 | 200 ms | 2.47 ms | pass |
| 4 KB texts recent_8_chats p95 | 100 ms | 2.45 ms | pass |
| 4 KB texts context_long p95 | 100 ms | 3.41 ms | pass |
| overdue rows recent p95 | 100 ms | 2.42 ms | pass |
| overdue rows search_frequent p95 | 200 ms | 2.19 ms | pass |
| tools/list, 4 tools | 12288 bytes | 3501 bytes | pass |
| tools/list, 10 tools | 12288 bytes | 6720 bytes | pass |
| recent summary text | 8192 bytes | 5352 bytes | pass |
| largest response | 24576 bytes | 6052 bytes | pass |
| source requests before the first live read | 0  | 0  | pass |
| reader IP sockets | 0  | 0  | pass |

## Latency through MCP

| mode | call | p50 ms | p95 ms | max ms |
| --- | --- | --- | --- | --- |
| indexed | recent | 1.27 | 1.39 | 1.54 |
| indexed | context | 1.48 | 1.69 | 1.84 |
| indexed | search_frequent | 1.84 | 2.08 | 2.24 |
| indexed | search_rare | 1.43 | 1.69 | 1.77 |
| indexed | search_empty | 1.1 | 1.2 | 1.31 |
| live | recent | 1.32 | 1.48 | 1.58 |
| live | context | 0.69 | 0.74 | 0.91 |
| live | search_frequent | 2.2 | 2.39 | 2.68 |
| live | search_rare | 1.51 | 1.66 | 1.71 |
| live | search_empty | 1.42 | 1.55 | 1.72 |

## Bytes

| call | protocol bytes | text bytes |
| --- | --- | --- |
| recent | 6052 | 5352 |
| context | 3265 | 2912 |
| search_frequent | 4280 | 3717 |
| search_rare | 3283 | 2918 |
| search_empty | 558 | 409 |

## Processes

CPU is user+system seconds; the idle window is 30 s. Live and sync processes include the synthetic Telegram (13.8 and 112.6 MiB).

| mode | writer | bot | clients | process | idle-cpu | load-cpu | file-cpu | rss | peak | pss |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| indexed | False | False | 1 | reader-1 | 0.0 | 0.156 | 0.0 | 80.2 | 80.2 | None |
| indexed | False | False | 4 | reader-1 | 0.0 | 0.058 | 0.0 | 80.5 | 80.5 | None |
| indexed | False | False | 4 | reader-2 | 0.0 | 0.058 | 0.0 | 80.5 | 80.5 | None |
| indexed | False | False | 4 | reader-3 | 0.0 | 0.058 | 0.0 | 80.4 | 80.4 | None |
| indexed | False | False | 4 | reader-4 | 0.0 | 0.058 | 0.0 | 80.4 | 80.4 | None |
| indexed | False | True | 1 | bot | 0.008 | 0.0 | 0.0 | 170.0 | 170.0 | None |
| indexed | False | True | 1 | reader-1 | 0.0 | 0.154 | 0.0 | 80.3 | 80.3 | None |
| indexed | False | True | 4 | bot | 0.008 | 0.0 | 0.0 | 170.2 | 170.2 | None |
| indexed | False | True | 4 | reader-1 | 0.0 | 0.07 | 0.0 | 80.4 | 80.4 | None |
| indexed | False | True | 4 | reader-2 | 0.0 | 0.072 | 0.0 | 80.4 | 80.4 | None |
| indexed | False | True | 4 | reader-3 | 0.0 | 0.071 | 0.0 | 80.4 | 80.4 | None |
| indexed | False | True | 4 | reader-4 | 0.0 | 0.071 | 0.0 | 80.3 | 80.3 | None |
| indexed | True | False | 1 | sync | 0.0 | 0.0 | 0.32 | 152.4 | 152.4 | None |
| indexed | True | False | 1 | reader-1 | 0.0 | 0.152 | 0.009 | 80.4 | 80.4 | None |
| indexed | True | False | 4 | sync | 0.0 | 0.0 | 0.325 | 151.9 | 151.9 | None |
| indexed | True | False | 4 | reader-1 | 0.0 | 0.073 | 0.01 | 80.2 | 80.2 | None |
| indexed | True | False | 4 | reader-2 | 0.0 | 0.073 | 0.0 | 80.4 | 80.4 | None |
| indexed | True | False | 4 | reader-3 | 0.0 | 0.074 | 0.0 | 80.4 | 80.4 | None |
| indexed | True | False | 4 | reader-4 | 0.0 | 0.073 | 0.0 | 80.5 | 80.5 | None |
| indexed | True | True | 1 | sync | 0.0 | 0.0 | 0.323 | 152.4 | 152.4 | None |
| indexed | True | True | 1 | bot | 0.009 | 0.0 | 0.0 | 170.2 | 170.2 | None |
| indexed | True | True | 1 | reader-1 | 0.0 | 0.145 | 0.01 | 80.3 | 80.3 | None |
| indexed | True | True | 4 | sync | 0.0 | 0.0 | 0.333 | 152.5 | 152.5 | None |
| indexed | True | True | 4 | bot | 0.009 | 0.0 | 0.0 | 170.1 | 170.1 | None |
| indexed | True | True | 4 | reader-1 | 0.0 | 0.063 | 0.01 | 80.5 | 80.5 | None |
| indexed | True | True | 4 | reader-2 | 0.0 | 0.064 | 0.0 | 80.3 | 80.3 | None |
| indexed | True | True | 4 | reader-3 | 0.0 | 0.062 | 0.0 | 80.3 | 80.3 | None |
| indexed | True | True | 4 | reader-4 | 0.0 | 0.064 | 0.0 | 80.4 | 80.4 | None |
| live | False | False | 1 | live-1 | 0.0 | 0.127 | 0.353 | 84.9 | 84.9 | None |
| live | False | True | 1 | bot | 0.007 | 0.0 | 0.0 | 170.1 | 170.1 | None |
| live | False | True | 1 | live-1 | 0.0 | 0.152 | 0.311 | 84.8 | 84.8 | None |

## Reader imports

```json
{
  "import_ms": 249.1,
  "rss_before_mib": 18.0,
  "rss_after_mib": 75.7,
  "modules": 659,
  "heaviest_self_ms": {
    "mcp_types": 101.2,
    "mcp": 43.8,
    "pydantic": 14.4,
    "tg_folder": 12.5,
    "pydantic_core": 5.7,
    "httpx2": 5.5,
    "cryptography": 5.4,
    "asyncio": 5.2,
    "anyio": 4.9,
    "starlette": 4.2
  }
}
```

## Memory over one process

```json
{
  "calls": 1000,
  "start_rss_mib": 76.9,
  "early_rss_mib": 80.5,
  "end_rss_mib": 80.7,
  "peak_rss_mib": 80.7,
  "drift_mib": 0.2
}
```

## Source requests of live

```json
{
  "before_first_read": 0,
  "recent": {
    "account_id": 1,
    "folder": 1,
    "history": 8
  },
  "context": {
    "account_id": 1,
    "folder": 1,
    "around": 1
  },
  "search_frequent": {
    "account_id": 1,
    "folder": 1,
    "search": 8
  },
  "search_rare": {
    "account_id": 1,
    "folder": 1,
    "search": 8
  },
  "search_empty": {
    "account_id": 1,
    "folder": 1,
    "search": 8
  },
  "recent (again)": {
    "account_id": 1,
    "folder": 1,
    "history": 8
  }
}
```

## Source requests and CPU of sync

```json
{
  "rss_mib": 153.6,
  "first_cycle": {
    "account_id": 1,
    "folder": 1,
    "chats": 1,
    "history": 25,
    "get": 10
  },
  "next_cycle": {
    "account_id": 1,
    "folder": 1,
    "chats": 1,
    "history": 25,
    "get": 10
  },
  "startup_and_first_cycle_cpu_s": 0.49,
  "next_cycle_cpu_s": 0.115
}
```

## Sync with 200 quiet chats

```json
{
  "rss_mib": 44.4,
  "first_cycle": {
    "account_id": 1,
    "folder": 1,
    "chats": 1,
    "history": 200
  },
  "next_cycle": {
    "account_id": 1,
    "folder": 1,
    "chats": 1,
    "history": 200
  },
  "startup_and_first_cycle_cpu_s": 0.26,
  "next_cycle_cpu_s": 0.122
}
```

## Waiting questions

```json
[
  {
    "mode": "indexed",
    "writer": false,
    "clients": 1,
    "questions": 20,
    "open_waits": 32,
    "window_s": 30,
    "bot_cpu_s": 0.033,
    "bot_peak_rss_mib": 170.7
  },
  {
    "mode": "indexed",
    "writer": false,
    "clients": 4,
    "questions": 20,
    "open_waits": 32,
    "window_s": 30,
    "bot_cpu_s": 0.02,
    "bot_peak_rss_mib": 170.9
  },
  {
    "mode": "indexed",
    "writer": true,
    "clients": 1,
    "questions": 20,
    "open_waits": 32,
    "window_s": 30,
    "bot_cpu_s": 0.026,
    "bot_peak_rss_mib": 171.0
  },
  {
    "mode": "indexed",
    "writer": true,
    "clients": 4,
    "questions": 20,
    "open_waits": 32,
    "window_s": 30,
    "bot_cpu_s": 0.016,
    "bot_peak_rss_mib": 170.8
  },
  {
    "mode": "live",
    "writer": false,
    "clients": 1,
    "questions": 20,
    "open_waits": 32,
    "window_s": 30,
    "bot_cpu_s": 0.022,
    "bot_peak_rss_mib": 170.9
  }
]
```

## Texts near 4 KB

```json
{
  "messages": 5000,
  "calls": {
    "search_never_at_boundary": {
      "p50_ms": 59.37,
      "p95_ms": 60.22,
      "max_ms": 61.17
    },
    "search_8_chats": {
      "p50_ms": 2.22,
      "p95_ms": 2.47,
      "max_ms": 2.71
    },
    "recent_8_chats": {
      "p50_ms": 2.18,
      "p95_ms": 2.45,
      "max_ms": 2.52
    },
    "context_long": {
      "p50_ms": 3.08,
      "p95_ms": 3.41,
      "max_ms": 3.61
    }
  }
}
```

## Chat removal, expiry and close with a concurrent reader

```json
{
  "messages": 100000,
  "remove_20_percent": {
    "writer_s": 1.012,
    "before": "ok",
    "after": "not_available",
    "visible_s": 0.004,
    "reader_calls": 220,
    "reader_outcomes": {
      "ok": 1,
      "not_available": 219
    },
    "max_latency_ms": 130.0,
    "removed_messages": 19929,
    "residue": {
      "sampled": 200,
      "found": 0
    }
  },
  "remove_50_percent": {
    "writer_s": 2.022,
    "before": "ok",
    "after": "not_available",
    "visible_s": 0.006,
    "reader_calls": 709,
    "reader_outcomes": {
      "ok": 2,
      "not_available": 707
    },
    "max_latency_ms": 95.3,
    "removed_messages": 50041,
    "residue": {
      "sampled": 200,
      "found": 0
    }
  },
  "retention_after_3_days_offline": {
    "writer_s": 2.38,
    "before": "empty",
    "after": "empty",
    "visible_s": null,
    "reader_calls": 83,
    "reader_outcomes": {
      "empty": 83
    },
    "max_latency_ms": 240.8
  },
  "close_index": {
    "writer_s": 0.242,
    "before": "ok",
    "after": "auth_required",
    "visible_s": 0.006,
    "reader_calls": 243,
    "reader_outcomes": {
      "ok": 2,
      "auth_required": 241
    },
    "max_latency_ms": 49.1,
    "residue": {
      "sampled": 200,
      "found": 0
    }
  }
}
```

## Rows not re-verified for 25 hours

```json
{
  "verified_per_chat": 500,
  "overdue_rows": 87500,
  "calls": {
    "recent": {
      "p50_ms": 2.14,
      "p95_ms": 2.42,
      "max_ms": 2.63
    },
    "search_frequent": {
      "p50_ms": 1.95,
      "p95_ms": 2.19,
      "max_ms": 2.31
    }
  }
}
```

## Index growth at a constant message count

```json
{
  "days_after_first_window": 45,
  "messages_in_window": 100000,
  "first_window_bytes": 49004544,
  "final_bytes": 48218112,
  "largest_bytes": 49004544,
  "free_bytes": 0,
  "after_vacuum_bytes": 47337472
}
```

## Recovery after 48 hours offline

```json
{
  "rows": 100000,
  "cycles": 20,
  "rows_left": 0,
  "compute_s": 13.5,
  "hours_at_watch_300": 1.7,
  "get_requests": 988
}
```

## Index

```json
{
  "filled_bytes": 58368000,
  "after_cleanup_to_1_day_bytes": 3665920,
  "write_s": 3.36,
  "cleanup_s": 5.19
}
```

## Installation

```json
{
  "skipped": "--no-install"
}
```

## Docker

```json
{
  "skipped": "--no-docker"
}
```
