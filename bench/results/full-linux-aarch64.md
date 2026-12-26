# tg-folder benchmark

Synthetic data only. Not verified against a live Telegram account.

Command: `.venv/bin/python bench/run.py --no-docker --out /out` (commit unknown)

aarch64, 14 CPUs, 7.7 GiB, Linux-7.0.14-linuxkit-aarch64-with-glibc2.41

Versions: python 3.14.11, sqlite 3.46.1, tg-folder-mcp 0.1.0, mcp 2.4.1, pydantic 2.14.4, telethon 1.46.0, httpx2 2.18.2, psutil 7.2.2

Parameters: quick=False, seed=20261226, messages=100000, live_messages=5000, cold_starts=20, warmups=10, requests=100, memory_calls=1000, idle_s=300, file_mib=256, questions=20, waits=32, watch=300, install=True, docker=False

## Targets

| metric | limit | measured | status |
| --- | --- | --- | --- |
| cold start p95 | 1500 ms | 340.58 ms | pass |
| reader peak RSS | 120 MiB | 82.3 MiB | pass |
| live peak RSS (with synthetic Telegram) | 160 MiB | 87.8 MiB | pass |
| indexed recent p95 | 100 ms | 1.81 ms | pass |
| indexed context p95 | 100 ms | 2.48 ms | pass |
| indexed search_frequent p95 | 200 ms | 2.6 ms | pass |
| indexed search_rare p95 | 200 ms | 2.28 ms | pass |
| indexed search_empty p95 | 200 ms | 1.62 ms | pass |
| 4 KB texts search_never_at_boundary p95 | 200 ms | 64.52 ms | pass |
| 4 KB texts search_8_chats p95 | 200 ms | 2.76 ms | pass |
| 4 KB texts recent_8_chats p95 | 100 ms | 2.49 ms | pass |
| 4 KB texts context_long p95 | 100 ms | 4.38 ms | pass |
| overdue rows recent p95 | 100 ms | 2.94 ms | pass |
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
| indexed | recent | 1.51 | 1.81 | 2.07 |
| indexed | context | 2.07 | 2.48 | 3.38 |
| indexed | search_frequent | 2.13 | 2.6 | 2.7 |
| indexed | search_rare | 1.92 | 2.28 | 2.57 |
| indexed | search_empty | 1.41 | 1.62 | 1.81 |
| live | recent | 1.74 | 2.33 | 3.31 |
| live | context | 0.75 | 0.95 | 1.2 |
| live | search_frequent | 2.81 | 3.62 | 3.99 |
| live | search_rare | 2.58 | 2.97 | 4.51 |
| live | search_empty | 2.18 | 2.51 | 5.92 |

## Bytes

| call | protocol bytes | text bytes |
| --- | --- | --- |
| recent | 6052 | 5352 |
| context | 3265 | 2912 |
| search_frequent | 4280 | 3717 |
| search_rare | 3283 | 2918 |
| search_empty | 558 | 409 |

## Processes

CPU is user+system seconds; the idle window is 300 s. Live and sync processes include the synthetic Telegram (13.7 and 114.0 MiB).

| mode | writer | bot | clients | process | idle-cpu | load-cpu | file-cpu | rss | peak | pss |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| indexed | False | False | 1 | reader-1 | 0.0 | 0.17 | 0.0 | 81.8 | 82.3 | 69.3 |
| indexed | False | False | 4 | reader-1 | 0.0 | 0.07 | 0.0 | 80.7 | 81.2 | 63.1 |
| indexed | False | False | 4 | reader-2 | 0.0 | 0.07 | 0.0 | 80.8 | 81.2 | 63.2 |
| indexed | False | False | 4 | reader-3 | 0.0 | 0.07 | 0.0 | 80.6 | 81.1 | 63.0 |
| indexed | False | False | 4 | reader-4 | 0.0 | 0.08 | 0.0 | 80.6 | 81.1 | 63.0 |
| indexed | False | True | 1 | bot | 0.05 | 0.0 | 0.0 | 47.3 | 47.3 | 36.6 |
| indexed | False | True | 1 | reader-1 | 0.0 | 0.18 | 0.0 | 81.4 | 81.7 | 68.0 |
| indexed | False | True | 4 | bot | 0.04 | 0.0 | 0.0 | 47.2 | 47.2 | 33.8 |
| indexed | False | True | 4 | reader-1 | 0.0 | 0.07 | 0.0 | 80.6 | 81.1 | 62.8 |
| indexed | False | True | 4 | reader-2 | 0.0 | 0.07 | 0.0 | 80.8 | 81.2 | 63.0 |
| indexed | False | True | 4 | reader-3 | 0.0 | 0.07 | 0.0 | 80.6 | 81.1 | 62.8 |
| indexed | False | True | 4 | reader-4 | 0.0 | 0.07 | 0.0 | 80.6 | 81.1 | 62.8 |
| indexed | True | False | 1 | sync | 0.08 | 0.0 | 0.33 | 158.7 | 158.7 | 147.9 |
| indexed | True | False | 1 | reader-1 | 0.0 | 0.15 | 0.02 | 81.4 | 82.0 | 67.9 |
| indexed | True | False | 4 | sync | 0.09 | 0.0 | 0.32 | 158.3 | 158.3 | 144.7 |
| indexed | True | False | 4 | reader-1 | 0.0 | 0.06 | 0.02 | 80.5 | 80.8 | 62.7 |
| indexed | True | False | 4 | reader-2 | 0.0 | 0.07 | 0.0 | 80.8 | 80.8 | 63.0 |
| indexed | True | False | 4 | reader-3 | 0.0 | 0.07 | 0.0 | 80.6 | 80.6 | 62.8 |
| indexed | True | False | 4 | reader-4 | 0.0 | 0.06 | 0.0 | 80.5 | 80.5 | 62.7 |
| indexed | True | True | 1 | sync | 0.09 | 0.0 | 0.37 | 158.2 | 158.2 | 146.0 |
| indexed | True | True | 1 | bot | 0.05 | 0.0 | 0.0 | 47.2 | 47.2 | 35.2 |
| indexed | True | True | 1 | reader-1 | 0.0 | 0.17 | 0.02 | 81.5 | 81.5 | 66.7 |
| indexed | True | True | 4 | sync | 0.09 | 0.0 | 0.38 | 159.5 | 159.5 | 145.5 |
| indexed | True | True | 4 | bot | 0.03 | 0.0 | 0.0 | 47.8 | 47.8 | 34.0 |
| indexed | True | True | 4 | reader-1 | 0.0 | 0.06 | 0.03 | 80.8 | 81.7 | 62.6 |
| indexed | True | True | 4 | reader-2 | 0.0 | 0.06 | 0.0 | 80.8 | 80.8 | 62.6 |
| indexed | True | True | 4 | reader-3 | 0.0 | 0.06 | 0.0 | 80.6 | 81.4 | 62.4 |
| indexed | True | True | 4 | reader-4 | 0.0 | 0.06 | 0.0 | 80.5 | 81.4 | 62.4 |
| live | False | False | 1 | live-1 | 0.0 | 0.18 | 0.3 | 86.7 | 86.7 | 76.8 |
| live | False | True | 1 | bot | 0.05 | 0.0 | 0.0 | 47.6 | 47.6 | 37.1 |
| live | False | True | 1 | live-1 | 0.0 | 0.19 | 0.36 | 87.8 | 87.8 | 75.3 |

## Reader imports

```json
{
  "import_ms": 330.7,
  "rss_before_mib": 12.1,
  "rss_after_mib": 80.9,
  "modules": 643,
  "heaviest_self_ms": {
    "mcp_types": 130.5,
    "mcp": 54.3,
    "pydantic": 15.1,
    "tg_folder": 12.3,
    "httpx2": 6.9,
    "asyncio": 6.7,
    "pydantic_core": 6.4,
    "anyio": 5.4,
    "starlette": 3.9,
    "uvicorn": 3.8
  }
}
```

## Memory over one process

```json
{
  "calls": 1000,
  "start_rss_mib": 78.3,
  "early_rss_mib": 80.7,
  "end_rss_mib": 81.0,
  "peak_rss_mib": 81.2,
  "drift_mib": 0.3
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
  "startup_and_first_cycle_cpu_s": 0.62,
  "next_cycle_cpu_s": 0.08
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
  "startup_and_first_cycle_cpu_s": 0.27,
  "next_cycle_cpu_s": 0.09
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
    "window_s": 60,
    "bot_cpu_s": 0.03,
    "bot_peak_rss_mib": 47.8
  },
  {
    "mode": "indexed",
    "writer": false,
    "clients": 4,
    "questions": 20,
    "open_waits": 32,
    "window_s": 60,
    "bot_cpu_s": 0.03,
    "bot_peak_rss_mib": 47.9
  },
  {
    "mode": "indexed",
    "writer": true,
    "clients": 1,
    "questions": 20,
    "open_waits": 32,
    "window_s": 60,
    "bot_cpu_s": 0.02,
    "bot_peak_rss_mib": 47.8
  },
  {
    "mode": "indexed",
    "writer": true,
    "clients": 4,
    "questions": 20,
    "open_waits": 32,
    "window_s": 60,
    "bot_cpu_s": 0.02,
    "bot_peak_rss_mib": 48.2
  },
  {
    "mode": "live",
    "writer": false,
    "clients": 1,
    "questions": 20,
    "open_waits": 32,
    "window_s": 60,
    "bot_cpu_s": 0.02,
    "bot_peak_rss_mib": 48.1
  }
]
```

## Texts near 4 KB

```json
{
  "messages": 5000,
  "calls": {
    "search_never_at_boundary": {
      "p50_ms": 61.29,
      "p95_ms": 64.52,
      "max_ms": 65.55
    },
    "search_8_chats": {
      "p50_ms": 2.45,
      "p95_ms": 2.76,
      "max_ms": 2.85
    },
    "recent_8_chats": {
      "p50_ms": 2.24,
      "p95_ms": 2.49,
      "max_ms": 2.61
    },
    "context_long": {
      "p50_ms": 4.0,
      "p95_ms": 4.38,
      "max_ms": 4.68
    }
  }
}
```

## Chat removal, expiry and close with a concurrent reader

```json
{
  "messages": 100000,
  "remove_20_percent": {
    "writer_s": 1.227,
    "before": "ok",
    "after": "not_available",
    "visible_s": 0.089,
    "reader_calls": 18,
    "reader_outcomes": {
      "ok": 2,
      "not_available": 16
    },
    "max_latency_ms": 867.4,
    "removed_messages": 19929,
    "residue": {
      "sampled": 200,
      "found": 0
    }
  },
  "remove_50_percent": {
    "writer_s": 2.554,
    "before": "ok",
    "after": "not_available",
    "visible_s": 0.45,
    "reader_calls": 13,
    "reader_outcomes": {
      "ok": 2,
      "not_available": 11
    },
    "max_latency_ms": 1479.7,
    "removed_messages": 50041,
    "residue": {
      "sampled": 200,
      "found": 0
    }
  },
  "retention_after_3_days_offline": {
    "writer_s": 11.7,
    "before": "empty",
    "after": "empty",
    "visible_s": null,
    "reader_calls": 128,
    "reader_outcomes": {
      "empty": 128
    },
    "max_latency_ms": 1490.8
  },
  "close_index": {
    "writer_s": 0.268,
    "before": "ok",
    "after": "auth_required",
    "visible_s": 0.028,
    "reader_calls": 226,
    "reader_outcomes": {
      "ok": 3,
      "auth_required": 223
    },
    "max_latency_ms": 92.8,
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
      "p50_ms": 2.62,
      "p95_ms": 2.94,
      "max_ms": 2.99
    },
    "search_frequent": {
      "p50_ms": 1.98,
      "p95_ms": 2.19,
      "max_ms": 2.27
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
  "final_bytes": 52117504,
  "largest_bytes": 56586240,
  "free_bytes": 4096,
  "after_vacuum_bytes": 47603712
}
```

## Recovery after 48 hours offline

```json
{
  "rows": 100000,
  "cycles": 20,
  "rows_left": 0,
  "compute_s": 22.3,
  "hours_at_watch_300": 1.7,
  "get_requests": 988
}
```

## Index

```json
{
  "filled_bytes": 58368000,
  "after_cleanup_to_1_day_bytes": 58368000,
  "write_s": 4.45,
  "cleanup_s": 54.0
}
```

## Installation

```json
{
  "wheel_bytes": 110167,
  "venv": {
    "base": {
      "bytes": 30386912,
      "heaviest": {
        "cryptography": 14364460,
        "pydantic_core": 4780370,
        "pydantic": 1836273,
        "mcp": 1611333,
        "rpds": 1044007
      }
    },
    "telegram": {
      "bytes": 37812617,
      "heaviest": {
        "cryptography": 14364460,
        "telethon": 6117792,
        "pydantic_core": 4780370,
        "pydantic": 1836273,
        "mcp": 1611333
      }
    },
    "bot": {
      "bytes": 30386900,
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
