# tg-folder benchmark

Synthetic data only. Not verified against a live Telegram account.

Command: `.venv/bin/python bench/run.py --no-docker --idle-s 1 --out /out` (commit unknown)

aarch64, 14 CPUs, 7.7 GiB, Linux-7.0.14-linuxkit-aarch64-with-glibc2.41

Versions: python 3.14.11, sqlite 3.46.1, tg-folder-mcp 0.1.0, mcp 2.4.1, pydantic 2.14.4, telethon 1.46.0, httpx2 2.18.2, psutil 7.2.2

Parameters: quick=False, seed=20261226, messages=100000, live_messages=5000, cold_starts=20, warmups=10, requests=100, memory_calls=1000, idle_s=1, file_mib=256, questions=20, waits=32, watch=300, install=True, docker=False

## Targets

| metric | limit | measured | status |
| --- | --- | --- | --- |
| cold start p95 | 1500 ms | 315.15 ms | pass |
| reader peak RSS | 120 MiB | 81.4 MiB | pass |
| live peak RSS (with synthetic Telegram) | 160 MiB | 86.2 MiB | pass |
| indexed recent p95 | 100 ms | 1.46 ms | pass |
| indexed context p95 | 100 ms | 1.82 ms | pass |
| indexed search_frequent p95 | 200 ms | 2.28 ms | pass |
| indexed search_rare p95 | 200 ms | 1.64 ms | pass |
| indexed search_empty p95 | 200 ms | 1.22 ms | pass |
| 4 KB texts search_never_at_boundary p95 | 200 ms | 63.11 ms | pass |
| 4 KB texts search_8_chats p95 | 200 ms | 2.79 ms | pass |
| 4 KB texts recent_8_chats p95 | 100 ms | 2.51 ms | pass |
| 4 KB texts context_long p95 | 100 ms | 3.75 ms | pass |
| overdue rows recent p95 | 100 ms | 2.87 ms | pass |
| overdue rows search_frequent p95 | 200 ms | 2.28 ms | pass |
| tools/list, 4 tools | 12288 bytes | 3501 bytes | pass |
| tools/list, 10 tools | 12288 bytes | 6720 bytes | pass |
| recent summary text | 8192 bytes | 5352 bytes | pass |
| largest response | 24576 bytes | 6052 bytes | pass |
| source requests before the first live read | 0  | 0  | pass |
| reader IP sockets | 0  | 0  | pass |

## Latency through MCP

| mode | call | p50 ms | p95 ms | max ms |
| --- | --- | --- | --- | --- |
| indexed | recent | 1.26 | 1.46 | 1.57 |
| indexed | context | 1.55 | 1.82 | 2.01 |
| indexed | search_frequent | 2.06 | 2.28 | 2.4 |
| indexed | search_rare | 1.45 | 1.64 | 1.75 |
| indexed | search_empty | 1.05 | 1.22 | 1.71 |
| live | recent | 1.37 | 1.49 | 1.71 |
| live | context | 0.68 | 0.76 | 0.9 |
| live | search_frequent | 2.82 | 3.15 | 3.27 |
| live | search_rare | 1.95 | 2.2 | 2.37 |
| live | search_empty | 1.88 | 2.22 | 3.0 |

## Bytes

| call | protocol bytes | text bytes |
| --- | --- | --- |
| recent | 6052 | 5352 |
| context | 3265 | 2912 |
| search_frequent | 4280 | 3717 |
| search_rare | 3283 | 2918 |
| search_empty | 558 | 409 |

## Processes

CPU is user+system seconds; the idle window is 1 s. Live and sync processes include the synthetic Telegram (13.7 and 114.0 MiB).

| mode | writer | bot | clients | process | idle-cpu | load-cpu | file-cpu | rss | peak | pss |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| indexed | False | False | 1 | reader-1 | 0.0 | 0.17 | 0.0 | 80.8 | 80.8 | 70.1 |
| indexed | False | False | 4 | reader-1 | 0.0 | 0.07 | 0.0 | 80.4 | 80.7 | 63.2 |
| indexed | False | False | 4 | reader-2 | 0.0 | 0.08 | 0.0 | 80.7 | 80.7 | 63.5 |
| indexed | False | False | 4 | reader-3 | 0.0 | 0.07 | 0.0 | 80.5 | 80.7 | 63.3 |
| indexed | False | False | 4 | reader-4 | 0.0 | 0.08 | 0.0 | 80.5 | 80.6 | 63.3 |
| indexed | False | True | 1 | bot | 0.0 | 0.0 | 0.0 | 47.2 | 47.2 | 36.5 |
| indexed | False | True | 1 | reader-1 | 0.0 | 0.18 | 0.0 | 80.8 | 81.1 | 67.4 |
| indexed | False | True | 4 | bot | 0.0 | 0.0 | 0.0 | 47.2 | 47.2 | 33.8 |
| indexed | False | True | 4 | reader-1 | 0.0 | 0.07 | 0.0 | 80.6 | 81.1 | 62.8 |
| indexed | False | True | 4 | reader-2 | 0.0 | 0.08 | 0.0 | 80.8 | 81.2 | 63.1 |
| indexed | False | True | 4 | reader-3 | 0.0 | 0.08 | 0.0 | 80.6 | 81.1 | 62.8 |
| indexed | False | True | 4 | reader-4 | 0.0 | 0.07 | 0.0 | 80.6 | 81.2 | 62.8 |
| indexed | True | False | 1 | sync | 0.0 | 0.0 | 0.35 | 152.9 | 152.9 | 142.1 |
| indexed | True | False | 1 | reader-1 | 0.0 | 0.18 | 0.02 | 80.8 | 81.2 | 67.4 |
| indexed | True | False | 4 | sync | 0.0 | 0.0 | 0.36 | 152.5 | 152.5 | 138.9 |
| indexed | True | False | 4 | reader-1 | 0.0 | 0.07 | 0.01 | 80.6 | 81.1 | 62.8 |
| indexed | True | False | 4 | reader-2 | 0.0 | 0.07 | 0.0 | 80.8 | 81.1 | 63.0 |
| indexed | True | False | 4 | reader-3 | 0.0 | 0.06 | 0.0 | 80.6 | 81.4 | 62.8 |
| indexed | True | False | 4 | reader-4 | 0.0 | 0.06 | 0.0 | 80.6 | 81.1 | 62.8 |
| indexed | True | True | 1 | sync | 0.0 | 0.0 | 0.34 | 153.9 | 153.9 | 141.7 |
| indexed | True | True | 1 | bot | 0.0 | 0.0 | 0.0 | 47.2 | 47.2 | 35.2 |
| indexed | True | True | 1 | reader-1 | 0.0 | 0.17 | 0.01 | 80.8 | 81.1 | 66.0 |
| indexed | True | True | 4 | sync | 0.0 | 0.0 | 0.35 | 153.0 | 153.0 | 139.0 |
| indexed | True | True | 4 | bot | 0.0 | 0.0 | 0.0 | 47.1 | 47.1 | 33.4 |
| indexed | True | True | 4 | reader-1 | 0.0 | 0.07 | 0.01 | 80.4 | 80.7 | 62.3 |
| indexed | True | True | 4 | reader-2 | 0.0 | 0.08 | 0.0 | 80.8 | 80.8 | 62.6 |
| indexed | True | True | 4 | reader-3 | 0.0 | 0.06 | 0.0 | 80.5 | 80.5 | 62.4 |
| indexed | True | True | 4 | reader-4 | 0.0 | 0.07 | 0.0 | 80.5 | 80.5 | 62.4 |
| live | False | False | 1 | live-1 | 0.0 | 0.19 | 0.38 | 86.1 | 86.1 | 76.2 |
| live | False | True | 1 | bot | 0.0 | 0.0 | 0.0 | 47.2 | 47.2 | 36.7 |
| live | False | True | 1 | live-1 | 0.0 | 0.2 | 0.37 | 86.2 | 86.2 | 73.8 |

## Reader imports

```json
{
  "import_ms": 292.5,
  "rss_before_mib": 12.1,
  "rss_after_mib": 80.9,
  "modules": 643,
  "heaviest_self_ms": {
    "mcp_types": 123.2,
    "mcp": 51.8,
    "pydantic": 16.0,
    "tg_folder": 12.0,
    "httpx2": 6.8,
    "pydantic_core": 6.1,
    "asyncio": 5.8,
    "anyio": 5.4,
    "starlette": 4.0,
    "uvicorn": 3.9
  }
}
```

## Memory over one process

```json
{
  "calls": 1000,
  "start_rss_mib": 78.4,
  "early_rss_mib": 80.8,
  "end_rss_mib": 80.8,
  "peak_rss_mib": 80.8,
  "drift_mib": 0.0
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
  "rss_mib": 151.6,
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
  "startup_and_first_cycle_cpu_s": 0.57,
  "next_cycle_cpu_s": 0.09
}
```

## Sync with 200 quiet chats

```json
{
  "rss_mib": 42.1,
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
  "startup_and_first_cycle_cpu_s": 0.25,
  "next_cycle_cpu_s": 0.07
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
    "window_s": 2,
    "bot_cpu_s": 0.02,
    "bot_peak_rss_mib": 47.8
  },
  {
    "mode": "indexed",
    "writer": false,
    "clients": 4,
    "questions": 20,
    "open_waits": 32,
    "window_s": 2,
    "bot_cpu_s": 0.01,
    "bot_peak_rss_mib": 47.7
  },
  {
    "mode": "indexed",
    "writer": true,
    "clients": 1,
    "questions": 20,
    "open_waits": 32,
    "window_s": 2,
    "bot_cpu_s": 0.01,
    "bot_peak_rss_mib": 47.8
  },
  {
    "mode": "indexed",
    "writer": true,
    "clients": 4,
    "questions": 20,
    "open_waits": 32,
    "window_s": 2,
    "bot_cpu_s": 0.02,
    "bot_peak_rss_mib": 47.7
  },
  {
    "mode": "live",
    "writer": false,
    "clients": 1,
    "questions": 20,
    "open_waits": 32,
    "window_s": 2,
    "bot_cpu_s": 0.02,
    "bot_peak_rss_mib": 47.7
  }
]
```

## Texts near 4 KB

```json
{
  "messages": 5000,
  "calls": {
    "search_never_at_boundary": {
      "p50_ms": 62.53,
      "p95_ms": 63.11,
      "max_ms": 63.8
    },
    "search_8_chats": {
      "p50_ms": 2.49,
      "p95_ms": 2.79,
      "max_ms": 3.12
    },
    "recent_8_chats": {
      "p50_ms": 2.28,
      "p95_ms": 2.51,
      "max_ms": 2.67
    },
    "context_long": {
      "p50_ms": 3.47,
      "p95_ms": 3.75,
      "max_ms": 3.89
    }
  }
}
```

## Chat removal, expiry and close with a concurrent reader

```json
{
  "messages": 100000,
  "remove_20_percent": {
    "writer_s": 1.428,
    "before": "ok",
    "after": "not_available",
    "visible_s": 0.063,
    "reader_calls": 167,
    "reader_outcomes": {
      "ok": 1,
      "not_available": 166
    },
    "max_latency_ms": 658.9,
    "removed_messages": 19929,
    "residue": {
      "sampled": 200,
      "found": 0
    }
  },
  "remove_50_percent": {
    "writer_s": 2.559,
    "before": "ok",
    "after": "not_available",
    "visible_s": 0.042,
    "reader_calls": 564,
    "reader_outcomes": {
      "ok": 2,
      "not_available": 562
    },
    "max_latency_ms": 141.1,
    "removed_messages": 50041,
    "residue": {
      "sampled": 200,
      "found": 0
    }
  },
  "retention_after_3_days_offline": {
    "writer_s": 1.787,
    "before": "empty",
    "after": "empty",
    "visible_s": null,
    "reader_calls": 21,
    "reader_outcomes": {
      "empty": 21
    },
    "max_latency_ms": 568.5
  },
  "close_index": {
    "writer_s": 0.285,
    "before": "ok",
    "after": "auth_required",
    "visible_s": 0.044,
    "reader_calls": 213,
    "reader_outcomes": {
      "ok": 3,
      "auth_required": 210
    },
    "max_latency_ms": 87.3,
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
      "p50_ms": 2.59,
      "p95_ms": 2.87,
      "max_ms": 2.99
    },
    "search_frequent": {
      "p50_ms": 2.06,
      "p95_ms": 2.28,
      "max_ms": 2.36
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
  "compute_s": 17.2,
  "hours_at_watch_300": 1.7,
  "get_requests": 988
}
```

## Index

```json
{
  "filled_bytes": 58368000,
  "after_cleanup_to_1_day_bytes": 3674112,
  "write_s": 3.86,
  "cleanup_s": 6.36
}
```

## Installation

```json
{
  "wheel_bytes": 110402,
  "venv": {
    "base": {
      "bytes": 30388168,
      "heaviest": {
        "cryptography": 14364460,
        "pydantic_core": 4780370,
        "pydantic": 1836273,
        "mcp": 1611333,
        "rpds": 1044007
      }
    },
    "telegram": {
      "bytes": 37813873,
      "heaviest": {
        "cryptography": 14364460,
        "telethon": 6117792,
        "pydantic_core": 4780370,
        "pydantic": 1836273,
        "mcp": 1611333
      }
    },
    "bot": {
      "bytes": 30388156,
      "heaviest": {
        "cryptography": 14364460,
        "pydantic_core": 4780370,
        "pydantic": 1836273,
        "mcp": 1611333,
        "rpds": 1044007
      }
    }
  }
}
```

## Docker

```json
{
  "skipped": "--no-docker"
}
```
