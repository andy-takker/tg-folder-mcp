"""Benchmark tg-folder over a real MCP stdio client with synthetic data only.

    .venv/bin/python bench/run.py --quick

Writes raw JSON and a Markdown summary into bench/results/. See bench/README.md.
"""

import argparse
import asyncio
import contextlib
import json
import os
import platform
import shlex
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from collections import Counter
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl

import generate
import index_scenarios
import psutil
from aiogram.types import BotFullInfo
from harness import (
    BIN,
    DOCKER_PREFIX,
    FAKE,
    MIB,
    ROOT,
    Calls,
    PeakRss,
    call,
    command_output,
    cpu_seconds,
    daemon,
    latency,
    logged,
    mcp_server,
    memory_info,
    percentiles,
    progress,
)
from mcp import ClientSession

from tg_folder.adapters import journal as bot_store
from tg_folder.adapters.storage.private_files import make_private_dir

FIRST_CHAT = str(generate.chats()[0].peer)
PROTOCOL_VERSION = "2025-06-18"
IMAGE_TARGETS = ("reader", "telegram", "bot")
MANY_CHATS = 200
# Run in a fresh interpreter: import time, then RSS of a reader that has served nothing yet.
READER_IMPORTS = (
    "import tg_folder.presentors.cli.app, tg_folder.presentors.mcp.app,"
    " tg_folder.adapters.index.maintenance"
)
IMPORT_PROBE = f"""
import psutil, sys, time
me = psutil.Process()
before, started = me.memory_info().rss, time.perf_counter()
{READER_IMPORTS}
print(time.perf_counter() - started, before, me.memory_info().rss, len(sys.modules))
"""

PRESETS: dict[str, dict[str, int]] = {
    "full": {
        "messages": generate.MESSAGES,
        "live_messages": 5000,
        "cold_starts": 20,
        "warmups": 10,
        "requests": 100,
        "memory_calls": 1000,
        "idle_s": 300,
        "file_mib": 256,
        "questions": 20,
        "waits": 32,  # the most that one profile may keep open
        "watch": 300,
    },
    "quick": {
        "messages": 10_000,
        "live_messages": 1000,
        "cold_starts": 5,
        "warmups": 3,
        "requests": 40,
        "memory_calls": 100,
        "idle_s": 1,
        "file_mib": 8,
        "questions": 2,
        "waits": 10,
        "watch": 300,
    },
}


def read_calls(anchor: int) -> Calls:
    return {
        "recent": ("tg_recent", {}),
        "context": ("tg_context", {"chat": FIRST_CHAT, "message_id": str(anchor)}),
        "search_frequent": ("tg_search", {"query": generate.FREQUENT}),
        "search_rare": ("tg_search", {"query": generate.RARE}),
        "search_empty": ("tg_search", {"query": generate.ABSENT}),
    }


class StubBotApi:
    """The four Bot API methods on localhost. Nobody ever answers a question."""

    def __init__(self) -> None:
        self.sent = 0
        self._connections: set[asyncio.Task[None]] = set()

    async def __aenter__(self) -> str:
        self._server = await asyncio.start_server(self._serve, "127.0.0.1", 0)
        return f"http://127.0.0.1:{self._server.sockets[0].getsockname()[1]}"

    async def __aexit__(self, *_: object) -> None:
        self._server.close()
        for task in self._connections:
            task.cancel()
        await asyncio.gather(*self._connections, return_exceptions=True)

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        assert task is not None
        self._connections.add(task)
        try:
            while head := await reader.readuntil(b"\r\n\r\n"):
                request, *headers = head.decode("latin-1").split("\r\n")
                length = next(
                    (
                        int(line.split(":")[1])
                        for line in headers
                        if line.lower().startswith("content-length")
                    ),
                    0,
                )
                params = dict(parse_qsl((await reader.readexactly(length)).decode()))
                result = await self._result(request.split()[1].rsplit("/", 1)[1], params)
                body = json.dumps({"ok": True, "result": result}).encode()
                writer.write(
                    b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                    b"Content-Length: %d\r\n\r\n%s" % (len(body), body)
                )
                await writer.drain()
        except asyncio.IncompleteReadError, ConnectionError:
            pass
        finally:
            writer.close()

    async def _result(self, method: str, params: dict[str, Any]) -> Any:
        match method:
            case "getMe":
                flags = [name for name, f in BotFullInfo.model_fields.items() if f.is_required()]
                return dict.fromkeys(flags, False) | {"id": 1000, "is_bot": True, "first_name": "b"}
            case "getWebhookInfo":
                return {"url": "", "has_custom_certificate": False, "pending_update_count": 0}
            case "getUpdates":
                await asyncio.sleep(int(params.get("timeout", 0)))
                return []
            case _:
                self.sent += 1
                chat = {"id": int(params["chat_id"]), "type": "private"}
                return {"message_id": self.sent, "date": int(time.time()), "chat": chat}


# --- setup -----------------------------------------------------------------------------------


class Bench:
    def __init__(self, config: argparse.Namespace, work: Path, bot_api: str) -> None:
        self.config = config
        self.work = work
        now = int(time.time())
        progress(f"generating {config.messages} messages")
        found = generate.messages(config.messages, now=now, seed=config.seed)
        self.index = work / "index"
        started = time.perf_counter()
        generate.write_index(self.index, found, now)
        self.index_write_s = round(time.perf_counter() - started, 2)
        self.anchor = len(found[generate.chats()[0].peer]) // 2
        self.profile = work / "profile"
        generate.write_profile(self.profile)
        self.run_dir = make_private_dir(work / "run")

        file_bytes = config.file_mib * MIB
        self.sync_world = work / "sync-world.json"
        self.sync_document = generate.write_world(
            self.sync_world, found, now=now, file_bytes=file_bytes
        )
        live = generate.messages(config.live_messages, now=now, seed=config.seed)
        self.live_world = work / "live-world.json"
        self.live_document = generate.write_world(
            self.live_world, live, now=now, file_bytes=file_bytes
        )
        self.live_anchor = len(live[generate.chats()[0].peer]) // 2
        many = generate.messages(MANY_CHATS * 10, now=now, seed=config.seed, chat_count=MANY_CHATS)
        self.many_world = work / "many-world.json"
        generate.write_world(self.many_world, many, now=now, file_bytes=1)
        self._env = dict(
            os.environ,
            TGF_BENCH_BOT_API=bot_api,
            TGF_BENCH_STDERR=str(work / "stderr.log"),
        )
        self._counter = 0

    def fresh_dir(self, kind: str) -> Path:
        self._counter += 1
        return make_private_dir(self.work / f"{kind}-{self._counter}")

    def env(self, world: Path, calls: Path | None = None) -> dict[str, str]:
        calls = calls or self.work / "calls.log"
        return self._env | {"TGF_BENCH_WORLD": str(world), "TGF_BENCH_CALLS": str(calls)}

    def refresh(self) -> None:
        """The index refuses to answer 15 minutes after its last access check."""
        generate.refresh_index(self.index, int(time.time()))

    def reader(self, *extra: str) -> list[str]:
        return [BIN, "serve", "--mode=indexed", f"--index={self.index}", *extra]

    def live(self, *extra: str) -> list[str]:
        return [*FAKE, "serve", "--mode=live", f"--profile={self.profile}", *extra]

    def sync(self, watch: int, downloads: Path, index: Path | None = None) -> list[str]:
        return [
            *FAKE,
            "sync",
            f"--profile={self.profile}",
            f"--index={index or self.index}",
            f"--watch={watch}",
            f"--downloads={downloads}",
            f"--transfer-socket={self.run_dir / 'files.sock'}",
            "--reserve-bytes=0",
        ]


# --- measurements ----------------------------------------------------------------------------


def reader_imports() -> dict[str, Any]:
    probe = command_output(sys.executable, "-c", IMPORT_PROBE).split()
    traced = subprocess.run(
        [sys.executable, "-X", "importtime", "-c", READER_IMPORTS],
        capture_output=True,
        text=True,
        check=True,
    )
    packages: Counter[str] = Counter()
    for line in traced.stderr.splitlines()[1:]:  # after the column header
        own, _, name = line.removeprefix("import time:").split("|")
        packages[name.strip().split(".")[0]] += int(own)
    return {
        "import_ms": round(float(probe[0]) * 1000, 1),
        "rss_before_mib": round(int(probe[1]) / MIB, 1),
        "rss_after_mib": round(int(probe[2]) / MIB, 1),
        "modules": int(probe[3]),
        "heaviest_self_ms": {name: round(us / 1000, 1) for name, us in packages.most_common(10)},
    }


async def cold_start(command: list[str], env: dict[str, str], count: int) -> dict[str, Any]:
    """From spawning the process to the tools/list answer."""
    taken = []
    for _ in range(count):
        started = time.perf_counter()
        async with mcp_server(command, env) as (session, _):
            await session.list_tools()
            taken.append(time.perf_counter() - started)
    return percentiles(taken)


async def protocol_bytes(command: list[str], env: dict[str, str], calls: Calls) -> dict[str, Any]:
    """Exact line lengths on stdout, which the SDK client does not expose."""
    process = await asyncio.create_subprocess_exec(
        *command,
        env=env,
        limit=MIB,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    )
    assert process.stdin and process.stdout

    def send(message: dict[str, Any]) -> None:
        process.stdin.write(json.dumps({"jsonrpc": "2.0"} | message).encode() + b"\n")

    async def rpc(number: int, method: str, params: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        send({"id": number, "method": method, "params": params})
        while line := await asyncio.wait_for(process.stdout.readline(), 60):
            reply = json.loads(line)
            if reply.get("id") == number:
                return len(line), reply["result"]
        raise RuntimeError("the server closed stdout")

    try:
        client = {"name": "bench", "version": "0"}
        await rpc(
            1,
            "initialize",
            {"protocolVersion": PROTOCOL_VERSION, "capabilities": {}, "clientInfo": client},
        )
        send({"method": "notifications/initialized"})
        size, listed = await rpc(2, "tools/list", {})
        report: dict[str, Any] = {"tools_list_bytes": size, "tools": len(listed["tools"])}
        report["calls"] = {}
        for number, (kind, (tool, arguments)) in enumerate(calls.items(), start=3):
            size, result = await rpc(number, "tools/call", {"name": tool, "arguments": arguments})
            text = sum(len(part["text"].encode()) for part in result["content"])
            report["calls"][kind] = {"protocol_bytes": size, "text_bytes": text}
        return report
    finally:
        process.stdin.close()
        await asyncio.wait_for(process.wait(), 30)


async def memory(
    command: list[str], env: dict[str, str], calls: Calls, count: int
) -> dict[str, float]:
    """RSS over `count` mixed calls in one server process."""
    cycle = list(calls.values())
    async with mcp_server(command, env) as (session, process):
        samples = [process.memory_info().rss]
        for n in range(count):
            await call(session, *cycle[n % len(cycle)])
            samples.append(process.memory_info().rss)
    early = samples[min(100, count // 10)]
    return {
        "calls": count,
        "start_rss_mib": round(samples[0] / MIB, 1),
        "early_rss_mib": round(early / MIB, 1),
        "end_rss_mib": round(samples[-1] / MIB, 1),
        "peak_rss_mib": round(max(samples) / MIB, 1),
        "drift_mib": round((samples[-1] - early) / MIB, 1),
    }


async def settled(log: Path, above: int) -> None:
    """Wait until more than `above` requests were logged and no new one arrived for a second."""
    async with asyncio.timeout(600):
        count, since = 0, time.monotonic()
        while count <= above or time.monotonic() - since < 1:
            await asyncio.sleep(0.05)
            if (current := logged(log).total()) != count:
                count, since = current, time.monotonic()


async def live_requests(bench: Bench) -> dict[str, Any]:
    log = bench.work / "calls-live.log"
    report: dict[str, Any] = {}
    calls = read_calls(bench.live_anchor)
    async with mcp_server(bench.live(), bench.env(bench.live_world, log)) as (session, _):
        await session.list_tools()
        report["before_first_read"] = logged(log).total()
        for kind in [*calls, "recent"]:
            before = logged(log)
            await call(session, *calls[kind])
            key = f"{kind} (again)" if kind in report else kind
            report[key] = dict(logged(log) - before)
    return report


async def sync_requests(bench: Bench, world: Path, index: Path) -> dict[str, Any]:
    """The first cycle of a new process and one steady-state cycle after it."""
    log = bench.fresh_dir("log") / "calls.log"
    env = bench.env(world, log)
    command = bench.sync(5, bench.fresh_dir("downloads"), index)
    async with daemon(command, env, bench.run_dir / "files.sock") as process:
        await settled(log, 0)
        first, startup = logged(log), cpu_seconds({"sync": process})["sync"]
        await settled(log, first.total())
        cycle_cpu = cpu_seconds({"sync": process})["sync"] - startup
        rss = process.memory_info().rss
    return {
        "rss_mib": round(rss / MIB, 1),
        "first_cycle": dict(first),
        "next_cycle": dict(logged(log) - first),
        "startup_and_first_cycle_cpu_s": round(startup, 2),
        "next_cycle_cpu_s": round(cycle_cpu, 3),
    }


async def download(session: ClientSession, document: int) -> None:
    arguments = {"chat": FIRST_CHAT, "message_id": str(document), "variant": "best"}
    job = json.loads(await call(session, "tg_download", arguments))["job_id"]
    async with asyncio.timeout(600):
        while True:
            state = json.loads(await call(session, "tg_transfer", {"job_id": job}))["state"]
            if state == "complete":
                return
            if state not in ("running", "paused"):
                raise RuntimeError(f"the synthetic download ended as {state}")
            await asyncio.sleep(0.05)


async def waiting_questions(
    sessions: list[ClientSession], bot: psutil.Process, questions: int, waits: int, window_s: int
) -> dict[str, Any]:
    """The bot process while `waits` calls of tg_wait are open on `questions` questions."""
    asked = []
    for n in range(questions):
        session = sessions[n % len(sessions)]
        reply = await call(session, "tg_ask", {"question": f"Synthetic question {n}?"})
        asked.append(json.loads(reply)["request_id"])
    before = cpu_seconds({"bot": bot})["bot"]
    async with PeakRss({"bot": bot}) as memory_use, asyncio.TaskGroup() as group:
        for n in range(waits):
            arguments = {"request_id": asked[n % questions], "wait_s": window_s}
            group.create_task(call(sessions[n % len(sessions)], "tg_wait", arguments))
    return {
        "questions": questions,
        "open_waits": waits,
        "window_s": window_s,
        "bot_cpu_s": round(cpu_seconds({"bot": bot})["bot"] - before, 3),
        "bot_peak_rss_mib": round(memory_use.peak["bot"] / MIB, 1),
    }


async def scenario(
    bench: Bench, mode: str, writer: bool, bot: bool, clients: int
) -> dict[str, Any]:
    config = bench.config
    progress(f"{mode}, writer={writer}, bot={bot}, clients={clients}")
    bench.refresh()
    report: dict[str, Any] = {"mode": mode, "writer": writer, "bot": bot, "clients": clients}
    live = mode == "live"
    world = bench.live_world if live else bench.sync_world
    env = bench.env(world)
    downloads = bench.fresh_dir("downloads")
    extra: list[str] = []
    processes: dict[str, psutil.Process] = {}
    sessions: list[ClientSession] = []
    async with contextlib.AsyncExitStack() as stack:
        if writer:
            log = bench.fresh_dir("log") / "calls.log"
            sync_env = bench.env(world, log)
            sync = daemon(
                bench.sync(config.watch, downloads), sync_env, bench.run_dir / "files.sock"
            )
            processes["sync"] = await stack.enter_async_context(sync)
            await settled(log, 0)
            extra.append(f"--transfer-socket={bench.run_dir / 'files.sock'}")
        if bot:
            state = bench.fresh_dir("bot")
            journal = bot_store.Store(state)
            journal.bind(1000, 2000, 2000, int(time.time()))
            journal.close()
            bot_store.save_token(state, "1000:" + "synthetic" * 4)
            socket = bench.run_dir / "bot.sock"
            command = [*FAKE, "bot", "run", f"--state={state}", f"--socket={socket}"]
            processes["bot"] = await stack.enter_async_context(daemon(command, env, socket))
            extra += [f"--bot-socket={socket}", "--bot-label=bench"]
        command = bench.live(f"--downloads={downloads}", *extra) if live else bench.reader(*extra)
        for n in range(clients):
            session, process = await stack.enter_async_context(mcp_server(command, env))
            sessions.append(session)
            processes[f"{'live' if live else 'reader'}-{n + 1}"] = process

        calls = list(read_calls(bench.live_anchor if live else bench.anchor).values())
        for session in sessions:
            for tool, arguments in calls:
                await call(session, tool, arguments)

        before = cpu_seconds(processes)
        await asyncio.sleep(config.idle_s)
        idle = cpu_seconds(processes)

        async def load(session: ClientSession, offset: int) -> None:
            for n in range(offset, config.requests, clients):
                await call(session, *calls[n % len(calls)])

        started = time.perf_counter()
        async with PeakRss(processes) as peak, asyncio.TaskGroup() as group:
            for n, session in enumerate(sessions):
                group.create_task(load(session, n))
        report["load_wall_s"] = round(time.perf_counter() - started, 2)
        loaded = cpu_seconds(processes)

        if writer or live:
            document = bench.live_document if live else bench.sync_document
            started = time.perf_counter()
            async with PeakRss(processes) as during_file:
                await download(sessions[0], document)
            wall = time.perf_counter() - started
            report["file"] = {
                "mib": config.file_mib,
                "wall_s": round(wall, 2),
                "mib_per_s": round(config.file_mib / wall, 1),
            }
            peak.peak = {k: max(v, during_file.peak[k]) for k, v in peak.peak.items()}
        transferred = cpu_seconds(processes)

        report["processes"] = {}
        for name, process in processes.items():
            info = memory_info(process)
            uss, pss = getattr(info, "uss", None), getattr(info, "pss", None)
            report["processes"][name] = {
                "idle_cpu_s": round(idle[name] - before[name], 3),
                "idle_core_share": round((idle[name] - before[name]) / max(config.idle_s, 1), 5),
                "load_cpu_s": round(loaded[name] - idle[name], 3),
                "file_cpu_s": round(transferred[name] - loaded[name], 3),
                "rss_mib": round(info.rss / MIB, 1),
                "peak_rss_mib": round(peak.peak[name] / MIB, 1),
                "uss_mib": None if uss is None else round(uss / MIB, 1),
                "pss_mib": None if pss is None else round(pss / MIB, 1),
            }
        report["sum_rss_mib"] = round(sum(p["rss_mib"] for p in report["processes"].values()), 1)
        report["reader_ip_sockets"] = sum(
            len(process.net_connections(kind="inet"))
            for name, process in processes.items()
            if name.startswith("reader")
        )
        if bot:
            report["waiting"] = await waiting_questions(
                sessions,
                processes["bot"],
                config.questions,
                config.waits,
                max(2, min(config.idle_s, 60)),
            )
    return report


SCENARIOS = [
    *(
        ("indexed", writer, bot, clients)
        for writer in (False, True)
        for bot in (False, True)
        for clients in (1, 4)
    ),
    # One process owns a live session, so there is no four-client live scenario.
    ("live", False, False, 1),
    ("live", False, True, 1),
]


def world_rss(world: Path) -> float:
    """What the synthetic Telegram itself adds to the RSS of a live or sync process."""
    code = (
        "import psutil, sys; sys.path.insert(0, sys.argv[1]); import fake_server;"
        "me = psutil.Process(); base = me.memory_info().rss;"
        "world = fake_server.load_fake_world(); print(me.memory_info().rss - base)"
    )
    done = subprocess.run(
        [sys.executable, "-c", code, str(ROOT / "bench")],
        env=dict(os.environ, TGF_BENCH_WORLD=str(world)),
        capture_output=True,
        text=True,
        check=True,
    )
    return round(int(done.stdout) / MIB, 1)


# --- sizes -----------------------------------------------------------------------------------


def tree_bytes(path: Path) -> int:
    return sum(p.lstat().st_size for p in path.rglob("*") if p.is_file() and not p.is_symlink())


def index_sizes(bench: Bench) -> dict[str, Any]:
    before = (bench.index / "index.sqlite").stat().st_size
    cleaned = bench.work / "index-cleaned"
    shutil.copytree(bench.index, cleaned)
    started = time.perf_counter()
    with generate.index_writer(cleaned, time.time, retention_days=1) as writer:
        generate.verify_access(writer, generate.chats(), int(time.time()))
        generate.erase(writer)
    return {
        "filled_bytes": before,
        "after_cleanup_to_1_day_bytes": (cleaned / "index.sqlite").stat().st_size,
        "write_s": bench.index_write_s,
        "cleanup_s": round(time.perf_counter() - started, 2),
    }


def install_sizes(work: Path) -> dict[str, Any]:
    if (uv := shutil.which("uv")) is None:
        return {"skipped": "uv is not installed"}
    try:
        command_output(uv, "build", "--wheel", "--out-dir", str(work / "dist"))
        constraints = work / "constraints.txt"
        command_output(
            uv,
            "export",
            "--locked",
            "--no-dev",
            "--all-extras",
            "--no-emit-project",
            "--no-hashes",
            "-o",
            str(constraints),
        )
        (wheel,) = (work / "dist").glob("*.whl")
        report: dict[str, Any] = {"wheel_bytes": wheel.stat().st_size, "venv": {}}
        for extra in ("", "telegram", "bot"):
            venv = work / f"venv-{extra or 'base'}"
            command_output(uv, "venv", "--python", sys.executable, str(venv))
            command_output(
                uv,
                "pip",
                "install",
                "--python",
                str(venv / "bin" / "python"),
                "--constraint",
                str(constraints),
                f"{wheel}[{extra}]" if extra else str(wheel),
            )
            (site,) = venv.glob("lib/python*/site-packages")
            packages = {p.name: tree_bytes(p) for p in site.iterdir() if p.is_dir()}
            heaviest = sorted(packages.items(), key=lambda item: -item[1])[:5]
            report["venv"][extra or "base"] = {
                "bytes": tree_bytes(venv),
                "heaviest": dict(heaviest),
            }
        return report
    except (RuntimeError, subprocess.TimeoutExpired) as exc:
        return {"skipped": str(exc)}


async def docker_report(bench: Bench) -> dict[str, Any]:
    """Image sizes, and the cold start of the reader container over a demo index."""
    docker = shutil.which("docker")
    if docker is None or subprocess.run([docker, "version"], capture_output=True).returncode:
        return {"skipped": "Docker is not available"}
    images = {target: f"{DOCKER_PREFIX}{target}" for target in IMAGE_TARGETS}
    volume = f"{DOCKER_PREFIX}index-{os.getpid()}"
    test_image = f"{DOCKER_PREFIX}test"
    try:
        sizes = {}
        for target, tag in images.items():
            progress(f"building image {target}")
            command_output(docker, "build", "-q", "--target", target, "-t", tag, ".")
            sizes[target] = int(
                command_output(docker, "image", "inspect", "--format={{.Size}}", tag)
            )
        command_output(
            docker,
            "run",
            "--rm",
            "--network=none",
            f"-v{volume}:/data/index",
            images["reader"],
            "demo",
            "--index=/data/index",
        )
        command = [
            docker,
            "run",
            "--rm",
            "-i",
            "--network=none",
            "--read-only",
            f"-v{volume}:/data/index:ro",
            images["reader"],
            "serve",
            "--mode=indexed",
            "--index=/data/index",
        ]
        # The docker CLI, not the server, is the child process here; only the time is meaningful.
        started = await cold_start(command, bench.env(bench.sync_world), bench.config.cold_starts)
        progress("sync in a container without a temp directory")
        command_output(docker, "build", "-q", "--target", "test", "-t", test_image, ".")
        return {
            "image_bytes": sizes,
            "reader_cold_start": started,
            "sync_without_temp_dir": index_scenarios.sync_without_temp_dir(docker, test_image),
        }
    except (RuntimeError, subprocess.TimeoutExpired) as exc:
        return {"skipped": str(exc)}
    finally:
        subprocess.run([docker, "volume", "rm", "-f", volume], capture_output=True)
        removed = [*images.values(), test_image]
        subprocess.run([docker, "image", "rm", "-f", *removed], capture_output=True)


async def index_report(bench: Bench, results: dict[str, Any]) -> None:
    config, work = bench.config, bench.work
    env = bench.env(bench.sync_world, work / "calls-index.log")
    timing = {"warmups": config.warmups, "requests": config.requests}
    progress("long texts")
    results["long_texts"] = await index_scenarios.long_texts(
        work, env, count=config.messages // 20, **timing
    )
    progress("chat removal, expiry and close")
    results["chat_removal"] = await index_scenarios.chat_removal(work, env, count=config.messages)
    progress("overdue rows")
    results["overdue_rows"] = await index_scenarios.overdue_rows(
        work, env, bench.index, keep=config.messages // 200, **timing
    )
    if config.quick:  # minutes each
        results["index_growth"] = results["recovery"] = {"skipped": "--quick"}
        return
    progress("index growth over 45 days")
    results["index_growth"] = index_scenarios.index_growth(work, count=config.messages)
    progress("recovery after 48 hours offline")
    index = work / "index-recovery"
    shutil.copytree(bench.index, index)
    one_cycle = [*FAKE, "sync", f"--profile={bench.profile}", f"--index={index}"]
    results["recovery"] = await index_scenarios.recovery(
        bench.env(bench.sync_world, work / "calls-recovery.log"), index, one_cycle
    )


# --- report ----------------------------------------------------------------------------------


def cpu_model() -> str:
    if sys.platform == "darwin":
        return command_output("sysctl", "-n", "machdep.cpu.brand_string")
    for line in Path("/proc/cpuinfo").read_text().splitlines():
        if line.startswith("model name"):
            return line.partition(":")[2].strip()
    return platform.machine()


def environment() -> dict[str, Any]:
    versions = {"python": platform.python_version(), "sqlite": sqlite3.sqlite_version}
    for package in ("tg-folder-mcp", "mcp", "pydantic", "telethon", "aiogram", "psutil"):
        try:
            versions[package] = version(package)
        except PackageNotFoundError:
            versions[package] = "not installed"
    try:
        commit = command_output("git", "describe", "--always", "--dirty")
    except RuntimeError, OSError:
        commit = "unknown"
    return {
        "command": shlex.join(sys.orig_argv),
        "commit": commit,
        "platform": platform.platform(),
        "machine": platform.machine(),
        "cpu": cpu_model(),
        "cpus": os.cpu_count(),
        "ram_gib": round(psutil.virtual_memory().total / 1024**3, 1),
        "versions": versions,
    }


def targets(results: dict[str, Any]) -> list[dict[str, Any]]:
    """The initial goals of requirements section 6."""
    rows = []

    def add(metric: str, limit: float, value: float, unit: str) -> None:
        status = "pass" if value <= limit else "FAIL"
        rows.append(
            {"metric": metric, "limit": limit, "value": value, "unit": unit, "status": status}
        )

    peaks = {"reader": [results["memory"]["peak_rss_mib"]], "live": []}
    for item in results["scenarios"]:
        for name, process in item["processes"].items():
            if (role := name.split("-")[0]) in peaks:
                peaks[role].append(process["peak_rss_mib"])
    add("cold start p95", 1500, results["cold_start"]["p95_ms"], "ms")
    add("reader peak RSS", 120, max(peaks["reader"]), "MiB")
    add("live peak RSS (with synthetic Telegram)", 160, max(peaks["live"]), "MiB")
    for name, calls in (
        ("indexed", results["latency_indexed"]),
        ("4 KB texts", results["long_texts"]["calls"]),
        ("overdue rows", results["overdue_rows"]["calls"]),
    ):
        for kind, taken in calls.items():
            limit = 200 if kind.startswith("search") else 100
            add(f"{name} {kind} p95", limit, taken["p95_ms"], "ms")
    if isolated := results["docker"].get("sync_without_temp_dir"):
        failed = sum(not step["ok"] for step in isolated["steps"].values())
        add("failed sync steps without a temp directory", 0, failed, "")
    for listed in results["protocol"].values():
        add(f"tools/list, {listed['tools']} tools", 12 * 1024, listed["tools_list_bytes"], "bytes")
    default = results["protocol"]["default"]["calls"]
    add("recent summary text", 8 * 1024, default["recent"]["text_bytes"], "bytes")
    add(
        "largest response",
        24 * 1024,
        max(item["protocol_bytes"] for item in default.values()),
        "bytes",
    )
    add(
        "source requests before the first live read",
        0,
        results["live_requests"]["before_first_read"],
        "",
    )
    add("reader IP sockets", 0, max(i["reader_ip_sockets"] for i in results["scenarios"]), "")
    return rows


PROCESS_COLUMNS = [
    "mode",
    "writer",
    "bot",
    "clients",
    "process",
    "idle-cpu",
    "load-cpu",
    "file-cpu",
    "rss",
    "peak",
    "pss",
]


def table(header: list[str], rows: list[list[Any]]) -> str:
    lines = [header, ["---"] * len(header), *rows]
    return "\n".join("| " + " | ".join(str(cell) for cell in line) + " |" for line in lines) + "\n"


def without_samples(value: Any) -> Any:
    """The raw timings stay in the JSON file only."""
    if isinstance(value, dict):
        return {k: without_samples(v) for k, v in value.items() if k != "samples_ms"}
    if isinstance(value, list):
        return [without_samples(item) for item in value]
    return value


def markdown(results: dict[str, Any]) -> str:
    env, params = results["environment"], results["parameters"]
    parts = [
        "# tg-folder benchmark\n",
        "Synthetic data only. Not verified against a live Telegram account.\n",
        f"Command: `{env['command']}` (commit {env['commit']})\n",
        f"{env['cpu']}, {env['cpus']} CPUs, {env['ram_gib']} GiB, {env['platform']}\n",
        "Versions: " + ", ".join(f"{k} {v}" for k, v in env["versions"].items()) + "\n",
        "Parameters: " + ", ".join(f"{k}={v}" for k, v in params.items()) + "\n",
        "## Targets\n",
        table(
            ["metric", "limit", "measured", "status"],
            [
                [r["metric"], f"{r['limit']} {r['unit']}", f"{r['value']} {r['unit']}", r["status"]]
                for r in results["targets"]
            ],
        ),
        "## Latency through MCP\n",
        table(
            ["mode", "call", "p50 ms", "p95 ms", "max ms"],
            [
                [mode, kind, t["p50_ms"], t["p95_ms"], t["max_ms"]]
                for mode in ("indexed", "live")
                for kind, t in results[f"latency_{mode}"].items()
            ],
        ),
        "## Bytes\n",
        table(
            ["call", "protocol bytes", "text bytes"],
            [
                [kind, item["protocol_bytes"], item["text_bytes"]]
                for kind, item in results["protocol"]["default"]["calls"].items()
            ],
        ),
        "## Processes\n",
        f"CPU is user+system seconds; the idle window is {params['idle_s']} s. "
        "Live and sync processes include the synthetic Telegram "
        f"({results['fake_world_rss_mib']['live']} and "
        f"{results['fake_world_rss_mib']['sync']} MiB)."
        "\n",
        table(
            PROCESS_COLUMNS,
            [
                [
                    item["mode"],
                    item["writer"],
                    item["bot"],
                    item["clients"],
                    name,
                    p["idle_cpu_s"],
                    p["load_cpu_s"],
                    p["file_cpu_s"],
                    p["rss_mib"],
                    p["peak_rss_mib"],
                    p["pss_mib"],
                ]
                for item in results["scenarios"]
                for name, p in item["processes"].items()
            ],
        ),
    ]
    for title, key in (
        ("Reader imports", "imports"),
        ("Memory over one process", "memory"),
        ("Source requests of live", "live_requests"),
        ("Source requests and CPU of sync", "sync_requests"),
        (f"Sync with {MANY_CHATS} quiet chats", "sync_many_chats"),
        ("Waiting questions", "waiting"),
        ("Texts near 4 KB", "long_texts"),
        ("Chat removal, expiry and close with a concurrent reader", "chat_removal"),
        ("Rows not re-verified for 25 hours", "overdue_rows"),
        ("Index growth at a constant message count", "index_growth"),
        ("Recovery after 48 hours offline", "recovery"),
        ("Index", "index"),
        ("Installation", "install"),
        ("Docker", "docker"),
    ):
        dumped = json.dumps(without_samples(results[key]), indent=2)
        parts += [f"## {title}\n", f"```json\n{dumped}\n```\n"]
    return "\n".join(parts)


async def measure(config: argparse.Namespace, work: Path) -> dict[str, Any]:
    stub = StubBotApi()
    async with stub as bot_api:
        bench = Bench(config, work, bot_api)
        results: dict[str, Any] = {
            "environment": environment(),
            "parameters": {k: v for k, v in vars(config).items() if k != "out"},
        }
        env = bench.env(bench.sync_world)
        calls = read_calls(bench.anchor)

        progress("imports and cold start")
        results["imports"] = reader_imports()
        bench.refresh()
        results["cold_start"] = await cold_start(bench.reader(), env, config.cold_starts)
        progress("latency")
        results["latency_indexed"] = await latency(
            bench.reader(), env, calls, config.warmups, config.requests
        )
        results["latency_live"] = await latency(
            bench.live(),
            bench.env(bench.live_world),
            read_calls(bench.live_anchor),
            config.warmups,
            config.requests,
        )
        progress("protocol bytes and memory")
        bench.refresh()
        every_tool = bench.reader(
            f"--transfer-socket={bench.run_dir / 'files.sock'}",
            f"--bot-socket={bench.run_dir / 'bot.sock'}",
        )
        results["protocol"] = {
            "default": await protocol_bytes(bench.reader(), env, calls),
            "all_tools": await protocol_bytes(every_tool, env, {}),
        }
        results["memory"] = await memory(bench.reader(), env, calls, config.memory_calls)
        progress("source requests")
        results["live_requests"] = await live_requests(bench)
        bench.refresh()
        results["sync_requests"] = await sync_requests(bench, bench.sync_world, bench.index)
        results["sync_many_chats"] = await sync_requests(
            bench, bench.many_world, bench.work / "many-index"
        )
        results["fake_world_rss_mib"] = {
            "live": world_rss(bench.live_world),
            "sync": world_rss(bench.sync_world),
        }
        results["scenarios"] = [await scenario(bench, *item) for item in SCENARIOS]
        results["waiting"] = [
            {k: item[k] for k in ("mode", "writer", "clients")} | item["waiting"]
            for item in results["scenarios"]
            if "waiting" in item
        ]
        await index_report(bench, results)
        progress("sizes")
        results["index"] = index_sizes(bench)
        results["install"] = install_sizes(work) if config.install else {"skipped": "--no-install"}
        results["docker"] = (
            await docker_report(bench) if config.docker else {"skipped": "--no-docker"}
        )
        results["targets"] = targets(results)
    return results


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.partition("\n")[0])
    parser.add_argument("--out", type=Path, default=ROOT / "bench" / "results", metavar="DIR")
    parser.add_argument("--quick", action="store_true", help="small data set, about a minute")
    parser.add_argument("--seed", type=int, default=generate.SEED)
    for name in PRESETS["full"]:
        flag = "--" + name.replace("_", "-")
        parser.add_argument(flag, type=int, help=f"default {PRESETS['full'][name]}")
    parser.add_argument("--no-install", dest="install", action="store_false")
    parser.add_argument("--no-docker", dest="docker", action="store_false")
    args = parser.parse_args()
    for name, value in PRESETS["quick" if args.quick else "full"].items():
        if getattr(args, name) is None:
            setattr(args, name, value)
    return args


def main() -> None:
    config = parse_args()
    # A short root keeps the Unix socket paths within the OS limit.
    work = Path(tempfile.mkdtemp(prefix="tgfb-", dir="/tmp")).resolve()
    started = time.monotonic()
    try:
        results = asyncio.run(measure(config, work))
    except BaseException:
        progress(f"failed; server logs are kept in {work / 'stderr.log'}")
        raise
    shutil.rmtree(work)
    config.out.mkdir(parents=True, exist_ok=True)
    name = f"{'quick' if config.quick else 'full'}-{sys.platform}-{platform.machine()}"
    reports = {
        "json": json.dumps(results, indent=2, default=str) + "\n",
        "md": markdown(results),
    }
    for suffix, text in reports.items():
        # Results are meant to be committed: no home directory in them.
        (config.out / f"{name}.{suffix}").write_text(text.replace(str(Path.home()), "~"))
    progress(f"done in {time.monotonic() - started:.0f} s: {config.out / name}.md")


if __name__ == "__main__":
    main()
