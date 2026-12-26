"""Processes, MCP clients and timing shared by the benchmark scenarios."""

import asyncio
import contextlib
import math
import subprocess
import sys
import time
from collections import Counter
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import psutil
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

ROOT = Path(__file__).resolve().parents[1]
BIN = str(Path(sys.executable).with_name("tg-folder"))
FAKE = [sys.executable, str(ROOT / "bench" / "fake_server.py")]
MIB = 1024 * 1024
DOCKER_PREFIX = "tgf-test-bench-"

type Calls = dict[str, tuple[str, dict[str, Any]]]


def progress(message: str) -> None:
    print(f"bench: {message}", file=sys.stderr, flush=True)


def command_output(*command: str) -> str:
    done = subprocess.run(command, capture_output=True, text=True, timeout=900, cwd=ROOT)
    if done.returncode:
        raise RuntimeError(f"{command[0]} {command[1]} failed: {done.stderr.strip()[-300:]}")
    return done.stdout.strip()


def percentiles(seconds: list[float]) -> dict[str, Any]:
    ordered = sorted(seconds)

    def at(share: float) -> float:
        return round(ordered[max(0, math.ceil(share * len(ordered)) - 1)] * 1000, 2)

    samples = [round(value * 1000, 3) for value in seconds]
    return {"p50_ms": at(0.5), "p95_ms": at(0.95), "max_ms": at(1.0), "samples_ms": samples}


def logged(path: Path) -> Counter[str]:
    """Requests the fake source has received, by method."""
    return Counter(path.read_text().split()) if path.exists() else Counter()


@contextlib.asynccontextmanager
async def mcp_server(
    command: list[str], env: dict[str, str]
) -> AsyncIterator[tuple[ClientSession, psutil.Process]]:
    """An initialized MCP client and the server process behind it."""
    before = {child.pid for child in psutil.Process().children()}
    params = StdioServerParameters(command=command[0], args=command[1:], env=env)
    with Path(env["TGF_BENCH_STDERR"]).open("a") as errlog:
        async with (
            stdio_client(params, errlog=errlog) as (reader, writer),
            ClientSession(reader, writer) as session,
        ):
            await session.initialize()
            (process,) = [c for c in psutil.Process().children() if c.pid not in before]
            yield session, process


@contextlib.asynccontextmanager
async def daemon(
    command: list[str], env: dict[str, str], socket: Path
) -> AsyncIterator[psutil.Process]:
    """A long-running role that is ready once its socket exists."""
    with Path(env["TGF_BENCH_STDERR"]).open("ab") as errlog:
        process = await asyncio.create_subprocess_exec(
            *command, env=env, stdin=subprocess.DEVNULL, stdout=errlog, stderr=errlog
        )
        try:
            async with asyncio.timeout(120):
                while not socket.exists():
                    if process.returncode is not None:
                        raise RuntimeError(f"{command[2]} exited; see {env['TGF_BENCH_STDERR']}")
                    await asyncio.sleep(0.05)
            yield psutil.Process(process.pid)
        finally:
            if process.returncode is None:
                process.terminate()
                await process.wait()


async def call(session: ClientSession, tool: str, arguments: dict[str, Any]) -> str:
    result = await session.call_tool(tool, arguments)
    text = result.content[0].text
    if result.is_error:
        raise RuntimeError(f"{tool} failed: {text}")
    return text


async def latency(
    command: list[str], env: dict[str, str], calls: Calls, warmups: int, requests: int
) -> dict[str, dict[str, Any]]:
    results = {}
    async with mcp_server(command, env) as (session, _):
        for kind, (tool, arguments) in calls.items():
            for _ in range(warmups):
                await call(session, tool, arguments)
            taken = []
            for _ in range(requests):
                started = time.perf_counter()
                await call(session, tool, arguments)
                taken.append(time.perf_counter() - started)
            results[kind] = percentiles(taken)
    return results


def cpu_seconds(processes: dict[str, psutil.Process]) -> dict[str, float]:
    used = {}
    for name, process in processes.items():
        times = process.cpu_times()
        used[name] = times.user + times.system
    return used


def memory_info(process: psutil.Process) -> Any:
    """With USS and PSS where the OS allows it; macOS refuses without extra privileges."""
    try:
        return process.memory_full_info()
    except psutil.AccessDenied:
        return process.memory_info()


class PeakRss:
    """Sample the RSS of several processes until the block ends."""

    def __init__(self, processes: dict[str, psutil.Process]) -> None:
        self.processes = processes
        self.peak = dict.fromkeys(processes, 0)

    def sample(self) -> None:
        for name, process in self.processes.items():
            self.peak[name] = max(self.peak[name], process.memory_info().rss)

    async def _run(self) -> None:
        while True:
            self.sample()
            await asyncio.sleep(0.02)

    async def __aenter__(self) -> PeakRss:
        self._task = asyncio.create_task(self._run())
        return self

    async def __aexit__(self, *_: object) -> None:
        self._task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await self._task
        self.sample()
