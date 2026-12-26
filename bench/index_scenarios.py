"""Scenarios on the index: long texts, removal, overdue rows, growth, recovery, no temp dir."""

import asyncio
import contextlib
import json
import shutil
import sqlite3
import subprocess
import time
from collections import Counter
from collections.abc import Callable
from pathlib import Path
from typing import Any

import generate
import harness

HOUR, DAY = 3600, 86_400


def _copy(index: Path, target: Path) -> Path:
    shutil.copytree(index, target)
    return target


def _serve(index: Path) -> list[str]:
    return [harness.BIN, "serve", "--mode=indexed", f"--index={index}"]


async def long_texts(
    work: Path, env: dict[str, str], *, count: int, warmups: int, requests: int
) -> dict[str, Any]:
    """Every text near Telegram's limit, and the query that must reject all its candidates."""
    now = int(time.time())
    found = generate.messages(count, now=now, long_texts=True)
    index = work / "index-long"
    generate.write_index(index, found, now)
    first = generate.chats()[0].peer
    eight = [str(chat.peer) for chat in generate.chats()[:8]]
    anchor = {"chat": str(first), "message_id": str(len(found[first]) // 2)}
    calls: harness.Calls = {
        "search_never_at_boundary": ("tg_search", {"query": generate.NO_BOUNDARY}),
        "search_8_chats": ("tg_search", {"query": generate.FREQUENT, "chats": eight}),
        "recent_8_chats": ("tg_recent", {"chats": eight, "limit": 20}),
        "context_long": ("tg_context", anchor | {"before": 5, "after": 5}),
    }
    timings = await harness.latency(_serve(index), env, calls, warmups, requests)
    return {"messages": count, "calls": timings}


def _residue(index: Path, removed: list[str], kept: set[str]) -> dict[str, int]:
    """Texts of removed messages that can still be read from the database file."""
    # Short texts never cross a page boundary; texts that also exist elsewhere prove nothing.
    unique = [text for text in removed if len(text) < 500 and text not in kept]
    sample = unique[:: max(len(unique) // 200, 1)][:200]
    content = (index / "index.sqlite").read_bytes()
    return {"sampled": len(sample), "found": sum(text.encode() in content for text in sample)}


async def _during(
    env: dict[str, str],
    index: Path,
    probe: tuple[str, dict[str, Any]],
    write: Callable[[], None],
) -> dict[str, Any]:
    """Run `write` in a thread while one reader repeats `probe`."""
    samples: list[tuple[float, float, str]] = []  # finished at, seconds, outcome
    async with harness.mcp_server(_serve(index), env) as (session, _):

        async def read() -> str:
            started = time.perf_counter()
            result = await session.call_tool(*probe)
            answer = json.loads(result.content[0].text)
            outcome = answer["error"]["code"] if result.is_error else "ok"
            if outcome == "ok" and not answer["items"]:
                outcome = "empty"
            finished = time.perf_counter()
            samples.append((finished, finished - started, outcome))
            return outcome

        before = await read()
        samples.clear()
        done = asyncio.Event()

        async def reading() -> None:
            while not done.is_set():
                await read()

        reader = asyncio.create_task(reading())
        started = time.perf_counter()
        await asyncio.to_thread(write)
        written = time.perf_counter()
        done.set()
        await reader
        after = await read()

    # Meaningful only when the reader saw data before the write; overdue rows are already hidden.
    gone = None
    if before == "ok":
        gone = next((at for at, _, outcome in samples if outcome != "ok"), None)
    outcomes = Counter(outcome for _, _, outcome in samples)
    return {
        "writer_s": round(written - started, 3),
        "before": before,
        "after": after,
        # None when the probe returned data until the end, or none even before the write.
        "visible_s": None if gone is None else round(gone - started, 3),
        "reader_calls": len(samples),
        "reader_outcomes": dict(outcomes),
        "max_latency_ms": round(max(seconds for _, seconds, _ in samples) * 1000, 1),
    }


async def chat_removal(work: Path, env: dict[str, str], *, count: int) -> dict[str, Any]:
    """One chat with 20% and one with 50% of all messages leave; also expiry and close."""
    now = int(time.time())
    shares = [0.2, 0.5, *[0.3 / (generate.CHATS - 2)] * (generate.CHATS - 2)]
    found = generate.messages(count, now=now, weights=shares)
    skewed = work / "index-skewed"
    generate.write_index(skewed, found, now)
    infos = generate.chats()
    report: dict[str, Any] = {"messages": count}

    for name, victim in (("remove_20_percent", infos[0]), ("remove_50_percent", infos[1])):
        index = _copy(skewed, work / f"index-{name}")
        remaining = [chat for chat in infos if chat != victim]

        def remove(index: Path = index, remaining: list = remaining) -> None:
            with generate.index_writer(index, time.time) as writer:
                writer.apply_scope([chat.peer for chat in remaining], int(time.time()))
                generate.erase(writer)

        probe = ("tg_recent", {"chats": [str(victim.peer)], "since": _iso_days_ago(14)})
        report[name] = await _during(env, index, probe, remove)
        report[name]["removed_messages"] = len(found[victim.peer])
        report[name]["residue"] = _residue(
            index,
            [row.text for row in found[victim.peer]],
            {row.text for chat in remaining for row in found[chat.peer]},
        )

    # Data that is three days old and only now past retention, as after three days offline.
    stale = generate.messages(count, now=now - 3 * DAY, weights=shares)
    index = work / "index-offline"
    generate.write_index(index, stale, now - 3 * DAY)
    with generate.index_writer(index, lambda: now - 3 * DAY) as writer:
        writer.apply_chats({chat.peer: chat for chat in infos}, now)
        writer.apply_scope([chat.peer for chat in infos], now)

    def expire() -> None:
        with generate.index_writer(index, time.time) as writer:
            writer.apply_scope([chat.peer for chat in infos], int(time.time()))
            generate.erase(writer)

    probe = ("tg_search", {"query": generate.FREQUENT})
    report["retention_after_3_days_offline"] = await _during(env, index, probe, expire)

    index = _copy(skewed, work / "index-closed")

    def close() -> None:
        with generate.index_writer(index, time.time) as writer:
            writer.close_index("auth_required")
            generate.erase(writer)

    report["close_index"] = await _during(env, index, ("tg_recent", {}), close)
    report["close_index"]["residue"] = _residue(
        index, [row.text for rows in found.values() for row in rows], set()
    )
    return report


def _iso_days_ago(days: int) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - days * DAY + HOUR))


async def overdue_rows(
    work: Path, env: dict[str, str], index: Path, *, keep: int, warmups: int, requests: int
) -> dict[str, Any]:
    """Only the newest `keep` rows of each chat were re-verified within 24 hours."""
    copy = _copy(index, work / "index-overdue")
    generate.refresh_index(copy, int(time.time()))
    overdue = generate.age_verification(copy, 25 * HOUR, keep_newest=keep)
    calls: harness.Calls = {
        "recent": ("tg_recent", {}),
        "search_frequent": ("tg_search", {"query": generate.FREQUENT}),
    }
    timings = await harness.latency(_serve(copy), env, calls, warmups, requests)
    return {"verified_per_chat": keep, "overdue_rows": overdue, "calls": timings}


def index_growth(work: Path, *, count: int, days: int = 45) -> dict[str, Any]:
    """A constant number of messages in the window, rolled forward one day at a time."""
    end = int(time.time())
    total = count * (generate.DAYS + days) // generate.DAYS
    found = generate.messages(total, now=end, span_days=generate.DAYS + days)
    start = end - (generate.DAYS + days) * DAY
    batches: list[dict[Any, list[Any]]] = [{} for _ in range(generate.DAYS + days)]
    for peer, rows in found.items():
        for row in rows:
            day = min((row.date - start - 1) // DAY, len(batches) - 1)
            batches[day].setdefault(peer, []).append(row)

    index = work / "index-growth"
    infos = generate.chats()
    heads = dict.fromkeys(found, 0)
    clock = [start]
    series = []
    with generate.index_writer(index, lambda: clock[0]) as writer:
        for day, batch in enumerate(batches):
            clock[0] = start + (day + 1) * DAY
            generate.verify_access(writer, infos, clock[0])
            generate.erase(writer)
            for chat in infos:
                if rows := batch.get(chat.peer):
                    generate.add_messages(writer, chat, rows, heads[chat.peer], clock[0])
                    heads[chat.peer] = rows[-1].id
            if day >= generate.DAYS - 1:
                series.append((index / "index.sqlite").stat().st_size)

    database = index / "index.sqlite"
    with contextlib.closing(sqlite3.connect(database)) as db:
        [free] = db.execute("PRAGMA freelist_count").fetchone()
        [page] = db.execute("PRAGMA page_size").fetchone()
        [rows_left] = db.execute("SELECT count(*) FROM messages").fetchone()
        before = database.stat().st_size
        db.execute("VACUUM")
    return {
        "days_after_first_window": days,
        "messages_in_window": rows_left,
        "first_window_bytes": series[0],
        "final_bytes": before,
        "largest_bytes": max(series),
        "free_bytes": free * page,
        "after_vacuum_bytes": database.stat().st_size,
    }


async def recovery(
    env: dict[str, str], index: Path, sync: list[str], *, limit_s: int = 1800
) -> dict[str, Any]:
    """One-shot sync cycles after 48 hours offline until every row is verified again."""
    calls = Path(env["TGF_BENCH_CALLS"])
    generate.refresh_index(index, int(time.time()))
    rows = generate.age_verification(index, 48 * HOUR)
    threshold = int(time.time()) - 24 * HOUR
    cycles, started, left = 0, time.monotonic(), rows
    while left and time.monotonic() - started < limit_s:
        process = await asyncio.create_subprocess_exec(
            *sync, env=env, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL
        )
        if await process.wait():
            raise RuntimeError(f"sync failed after {cycles} cycles")
        cycles += 1
        left = generate.unverified_since(index, threshold)
    requests = harness.logged(calls)
    return {
        "rows": rows,
        "cycles": cycles,
        "rows_left": left,
        "compute_s": round(time.monotonic() - started, 1),
        # At the documented `--watch 300` the pause between cycles dominates.
        "hours_at_watch_300": round(cycles * 300 / HOUR, 1),
        "get_requests": requests["get"],
    }


# Writes a synthetic profile (first run) and the fake world read from stdin.
_SEED_PRIVATE = """
import sys
from pathlib import Path
from tg_folder.adapters.storage.private_files import write_private
from tg_folder.adapters.storage.profile import save_profile
from tg_folder.domains.entities.profile import Profile, Secret
private = Path("/data/private")
save_profile(Profile(private, "fake-bench", 9001, 7), Secret(1, "synthetic", "synthetic"))
write_private(private / "world.json", sys.stdin.buffer.read())
"""


def sync_without_temp_dir(docker: str, image: str) -> dict[str, Any]:
    """Backfill, then two large chats leave: root read-only, no tmpfs, only the index writable."""
    now = int(time.time())
    found = generate.messages(3000, now=now, chat_count=3)
    fixture, _ = generate.world(found, now=now, file_bytes=1)
    private, index = (f"{harness.DOCKER_PREFIX}{name}-{now}" for name in ("private", "index"))
    hardened = ["--network=none", "--read-only", "--cap-drop=ALL"]
    hardened.append("--security-opt=no-new-privileges")

    def run(*args: str, stdin: str | None = None) -> subprocess.CompletedProcess[str]:
        command = [docker, "run", "--rm", *hardened, *args]
        return subprocess.run(command, input=stdin, capture_output=True, text=True, timeout=600)

    def seed() -> None:
        done = run(
            "-i",
            f"-v{private}:/data/private",
            "--entrypoint=python",
            image,
            "-c",
            _SEED_PRIVATE,
            stdin=json.dumps(fixture),
        )
        if done.returncode:
            raise RuntimeError(f"cannot seed the volume: {done.stderr.strip()[-300:]}")

    steps = {}
    try:
        seed()
        for step in ("backfill_1", "backfill_2", "two_chats_leave"):
            if step == "two_chats_leave":
                fixture["folder"]["include_peers"] = fixture["folder"]["include_peers"][:1]
                seed()
            done = run(
                "--env=TGF_FAKE_WORLD=/data/private/world.json",
                f"-v{private}:/data/private",
                f"-v{index}:/data/index",
                image,
                "sync",
                "--profile=/data/private",
                "--index=/data/index",
            )
            message = (done.stderr.strip().splitlines() or [""])[-1]
            steps[step] = {"ok": done.returncode == 0, "message": message[:200]}
    finally:
        subprocess.run([docker, "volume", "rm", "-f", private, index], capture_output=True)
    return {"ok": all(step["ok"] for step in steps.values()), "steps": steps}
