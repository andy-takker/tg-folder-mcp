"""Runs the real CLI in separate processes against the synthetic Telegram."""

import asyncio
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from tg_folder.adapters.storage.private_files import make_private_dir
from tg_folder.adapters.storage.profile import save_profile
from tg_folder.domains.entities.profile import Profile, Secret

from .world import FIXTURE

REPO = Path(__file__).parents[2]
SECRETS = ("FAKE-API-HASH-SECRET", "FAKE-SESSION-SECRET", "7654321")


class CallFailed(Exception):
    def __init__(self, error: dict[str, Any]) -> None:
        super().__init__(error["code"])
        self.code: str = error["code"]
        self.error = error


class Client:
    def __init__(self, session: ClientSession) -> None:
        self.session = session
        self.raw: list[str] = []

    async def tools(self) -> list[str]:
        return [tool.name for tool in (await self.session.list_tools()).tools]

    async def call(self, name: str, **arguments: Any) -> dict[str, Any]:
        result = await self.session.call_tool(name, arguments)
        assert result.structured_content is None
        [block] = result.content
        self.raw.append(block.text)
        assert len(result.model_dump_json(by_alias=True).encode()) <= 24 * 1024
        data = json.loads(block.text)
        if result.is_error:
            raise CallFailed(data["error"])
        return data


class Stack:
    """One profile with its directories. Paths are short because of the socket path limit."""

    def __init__(self, name: str = "work") -> None:
        self.root = Path(tempfile.mkdtemp(prefix="tgf-", dir="/tmp")).resolve()
        self.private = make_private_dir(self.root / "private")
        self.index = self.root / "index"
        self.downloads = make_private_dir(self.root / "downloads")
        self.run_dir = make_private_dir(self.root / "run")
        self.files_socket = self.run_dir / "files.sock"
        self.world_path = self.root / "world.json"
        self.stderr = self.root / "stderr.log"
        self.data: dict[str, Any] = json.loads(FIXTURE.read_text())
        self.write()
        save_profile(
            Profile(self.private, f"fake-{name}", 9001, 7),
            Secret(int(SECRETS[2]), SECRETS[0], SECRETS[1]),
        )

    def close(self) -> None:
        shutil.rmtree(self.root)

    # --- the synthetic world -----------------------------------------------------------------
    def write(self) -> None:
        temp = self.world_path.with_suffix(".tmp")
        temp.write_text(json.dumps(self.data))
        temp.replace(self.world_path)

    def set(self, **values: Any) -> None:
        self.data.update(values)
        self.write()

    def at(self, clock: str) -> None:
        self.set(clock=f"2026-01-15T{clock}:00Z")

    def include(self, chat: str) -> None:
        self.data["folder"]["include_peers"].append(chat)
        self.write()

    def remove(self, chat: str) -> None:
        for name in ("pinned_peers", "include_peers"):
            self.data["folder"][name] = [p for p in self.data["folder"][name] if p != chat]
        self.write()

    def message(self, chat: str, message_id: int) -> dict[str, Any]:
        [found] = [
            m
            for m in self.data["messages"]
            if m["chat"] == chat and m["message_id"] == str(message_id)
        ]
        return found

    # --- processes ---------------------------------------------------------------------------
    @property
    def env(self) -> dict[str, str]:
        return {
            "PATH": os.environ["PATH"],
            "PYTHONPATH": str(REPO),
            "TGF_FAKE_WORLD": str(self.world_path),
        }

    def argv(self, *args: object) -> list[str]:
        return [sys.executable, "-m", "tests.support.fake_main", *map(str, args)]

    def run(self, *args: object) -> subprocess.CompletedProcess[str]:
        done = subprocess.run(
            self.argv(*args),
            env=self.env,
            cwd=self.root,
            capture_output=True,
            text=True,
            timeout=60,
        )
        with self.stderr.open("a") as log:
            log.write(done.stdout + done.stderr)
        return done

    def sync(self) -> subprocess.CompletedProcess[str]:
        return self.run("sync", "--profile", self.private, "--index", self.index)

    @asynccontextmanager
    async def collector(self, *extra: object) -> AsyncIterator[asyncio.subprocess.Process]:
        """`sync --watch` with file access, ready to serve."""
        args = ("sync", "--profile", self.private, "--index", self.index, "--watch", 300)
        files = ("--downloads", self.downloads, "--transfer-socket", self.files_socket)
        with self.stderr.open("a") as log:
            process = await asyncio.create_subprocess_exec(
                *self.argv(*args, *files, *extra), env=self.env, cwd=self.root, stderr=log
            )
        try:
            await until(lambda: self.files_socket.exists() and self.synced(), process)
            yield process
        finally:
            if process.returncode is None:
                process.send_signal(signal.SIGTERM)
            assert await asyncio.wait_for(process.wait(), 10) == 0

    def synced(self) -> bool:
        done = self.run("doctor", "--index", self.index)
        return done.returncode == 0

    def serve_args(self, mode: str, *extra: object) -> tuple[object, ...]:
        where = ("--profile", self.private) if mode == "live" else ("--index", self.index)
        return ("serve", "--mode", mode, *where, *extra)

    @asynccontextmanager
    async def client(self, mode: str, *extra: object) -> AsyncIterator[Client]:
        argv = self.argv(*self.serve_args(mode, *extra))
        parameters = StdioServerParameters(
            command=argv[0], args=argv[1:], env=self.env, cwd=self.root
        )
        with self.stderr.open("a") as log:
            async with (
                stdio_client(parameters, errlog=log) as (reader, writer),
                ClientSession(reader, writer) as session,
            ):
                await session.initialize()
                yield Client(session)


async def until(
    condition: Any, process: asyncio.subprocess.Process | None = None, seconds: float = 20
) -> None:
    async with asyncio.timeout(seconds):
        while not condition():
            if process is not None and process.returncode is not None:
                raise AssertionError(f"process exited with {process.returncode}")
            await asyncio.sleep(0.05)


def stack_fixture() -> Iterator[Stack]:
    stack = Stack()
    try:
        yield stack
    finally:
        stack.close()
