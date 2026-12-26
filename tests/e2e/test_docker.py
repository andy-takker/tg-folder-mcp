"""The images, run the way an operator runs them. Selected explicitly with `-m docker`.

Every image, container and volume created here is named `tgf-test-*` and removed afterwards.
"""

import asyncio
import contextlib
import hashlib
import json
import os
import secrets
import shutil
import subprocess
import time
from collections.abc import AsyncIterator, Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from tests.support.world import PHOTO_BEST, content, recent_world

pytestmark = pytest.mark.docker

ROOT = Path(__file__).parents[2]
RELEASE = ("reader", "telegram", "bot")
PREFIX = "tgf-test-"
HARDENED = (
    "--network=none",
    "--read-only",
    "--cap-drop=ALL",
    "--security-opt=no-new-privileges",
)
READ_TOOLS = {"tg_chats", "tg_recent", "tg_search", "tg_context"}
FILE_TOOLS = {"tg_attachments", "tg_download", "tg_transfer"}
WAIT_S = 30

# Runs as root inside an image and reports what it ships.
SCAN = """
import importlib.util, json, pathlib, re, shutil, sysconfig
package = pathlib.Path(importlib.util.find_spec("tg_folder").origin).parent
sources = list(package.rglob("*.py"))
state = re.compile(r"\\.session|\\.sqlite|\\.db$|\\.DS_Store|/\\.env|/secret\\.json$")
print(json.dumps({
    "modules": [n for n in ("telethon", "cryptg", "tests", "pytest")
                if importlib.util.find_spec(n)],
    "tools": [c for c in ("gcc", "cc", "g++", "make", "rustc", "cargo", "uv") if shutil.which(c)],
    "state_files": [str(p) for root in ("/opt", "/data", "/run", "/tmp", "/root", "/home")
                    for p in pathlib.Path(root).rglob("*") if state.search(str(p))],
    "data": sorted(str(p) for root in ("/data", "/run/tg-folder")
                   for p in pathlib.Path(root).rglob("*")),
    "uncompiled": [p.name for p in sources
                   if not pathlib.Path(importlib.util.cache_from_source(str(p))).exists()],
    "stdlib_compiled": any(pathlib.Path(sysconfig.get_path("stdlib")).rglob("json/__pycache__/*")),
    "host_paths": [p.name for p in sources if b"/Users/" in p.read_bytes()],
}))
"""

# Writes a synthetic profile and the fake world from stdin into the private volume.
SETUP = """
import sys
from pathlib import Path
from tg_folder.adapters.storage.private_files import write_private
from tg_folder.adapters.storage.profile import save_profile
from tg_folder.domains.entities.profile import Profile, Secret
private = Path("/data/private")
# The empty string is a valid Telethon session that was never signed in.
save_profile(Profile(private, sys.argv[1], 9001, 7), Secret(1, "synthetic", ""))
write_private(private / "world.json", sys.stdin.buffer.read())
"""

# Reports the finished downloads and the socket as the collector sees them.
INSPECT = """
import hashlib, json, os, pathlib, stat
def meta(p):
    info = os.lstat(p)
    return {"mode": stat.S_IMODE(info.st_mode), "uid": info.st_uid}
print(json.dumps({
    "socket": meta("/run/tg-folder/files.sock"),
    "run": meta("/run/tg-folder"),
    "files": [meta(p) | {"sha256": hashlib.sha256(p.read_bytes()).hexdigest()}
              for p in pathlib.Path("/data/downloads").rglob("*")
              if p.is_file() and p.stat().st_size == %d],
}))
"""


def docker(*args: str, stdin: str | None = None, check: bool = True) -> subprocess.CompletedProcess:
    done = subprocess.run(
        ["docker", *args], input=stdin, capture_output=True, text=True, timeout=600
    )
    if check:
        assert done.returncode == 0, f"docker {args[0]} failed:\n{done.stderr[-4000:]}"
    return done


def unique_name() -> str:
    return PREFIX + secrets.token_hex(6)


def mounts(volumes: list[str]) -> list[str]:
    return [part for volume in volumes for part in ("-v", volume)]


def run(
    image: str,
    *args: str,
    volumes: list[str] | None = None,
    options: tuple[str, ...] = (),
    stdin: str | None = None,
    check: bool = True,
) -> subprocess.CompletedProcess:
    interactive = () if stdin is None else ("-i",)
    return docker(
        "run",
        "--rm",
        f"--name={unique_name()}",
        *HARDENED,
        *interactive,
        *options,
        *mounts(volumes or []),
        image,
        *args,
        stdin=stdin,
        check=check,
    )


def interactive(
    name: str, image: str, *args: str, volumes: list[str], options: tuple[str, ...] = ()
) -> list[str]:
    """`docker run -i` without a TTY, the way an MCP client starts the server."""
    parts = [*HARDENED, *options, *mounts(volumes), image, *args]
    return ["run", "--rm", "-i", f"--name={name}", *parts]


@contextlib.asynccontextmanager
async def mcp_session(
    image: str, *args: str, volumes: list[str], options: tuple[str, ...] = ()
) -> AsyncIterator[ClientSession]:
    """A real MCP client talking to a container."""
    name = unique_name()
    command = interactive(name, image, *args, volumes=volumes, options=options)
    params = StdioServerParameters(command="docker", args=command, env=dict(os.environ))
    try:
        async with (
            asyncio.timeout(120),
            stdio_client(params) as (reader, writer),
            ClientSession(reader, writer) as session,
        ):
            await session.initialize()
            yield session
    finally:
        docker("rm", "-f", name, check=False)


async def tool_names(session: ClientSession) -> set[str]:
    return {tool.name for tool in (await session.list_tools()).tools}


async def call(session: ClientSession, tool: str, arguments: dict[str, Any]) -> str:
    result = await session.call_tool(tool, arguments)
    text = result.content[0].text
    assert not result.is_error, text
    return text


@pytest.fixture(scope="module", autouse=True)
def _selected(request: pytest.FixtureRequest) -> None:
    expression = request.config.getoption("markexpr")
    if "docker" not in expression or "not docker" in expression:
        pytest.skip("container tests run only with -m docker")
    if shutil.which("docker") is None or docker("version", check=False).returncode:
        pytest.skip("the Docker daemon is not available")


@pytest.fixture(scope="module")
def images(_selected: None) -> Iterator[dict[str, str]]:
    tag = secrets.token_hex(4)
    built: dict[str, str] = {}
    try:
        for target in (*RELEASE, "test"):
            built[target] = f"{PREFIX}{target}:{tag}"
            docker("build", "--target", target, "-t", built[target], str(ROOT))
        yield built
    finally:
        docker("image", "rm", "-f", *built.values(), check=False)


@pytest.fixture
def volume() -> Iterator[Callable[[], str]]:
    created: list[str] = []

    def create() -> str:
        created.append(unique_name())
        docker("volume", "create", created[-1])
        return created[-1]

    yield create
    docker("volume", "rm", "-f", *created, check=False)


def test_dockerfile_passes_the_build_checks() -> None:
    docker("build", "--check", str(ROOT))


@pytest.mark.parametrize("target", RELEASE)
def test_release_image_runs_the_cli_as_an_ordinary_user(
    images: dict[str, str], target: str
) -> None:
    config = json.loads(docker("image", "inspect", images[target]).stdout)[0]["Config"]
    assert config["User"].split(":")[0] not in ("", "0", "root")
    assert config["Entrypoint"] == ["tg-folder"]
    assert not config.get("ExposedPorts")
    assert "PYTHONDONTWRITEBYTECODE=1" in config["Env"]


@pytest.mark.parametrize("target", RELEASE)
def test_release_image_content(images: dict[str, str], target: str) -> None:
    done = docker(
        "run",
        "--rm",
        f"--name={unique_name()}",
        "--network=none",
        "--user=0",
        "--entrypoint=python",
        images[target],
        "-c",
        SCAN,
    )
    report = json.loads(done.stdout)
    assert report["modules"] == (["telethon", "cryptg"] if target == "telegram" else [])
    assert report["tools"] == []
    assert report["state_files"] == []
    assert report["data"] == [
        "/data/bot",
        "/data/downloads",
        "/data/index",
        "/data/private",
    ]
    assert report["uncompiled"] == []
    assert report["stdlib_compiled"]
    assert report["host_paths"] == []


@pytest.mark.parametrize("target", RELEASE)
def test_release_image_starts_the_cli(images: dict[str, str], target: str) -> None:
    assert "usage: tg-folder" in run(images[target], "--help").stdout


@pytest.mark.parametrize(
    ("target", "command", "expected"),
    [
        ("reader", ("doctor", "--index=/data/index"), "PROBLEM"),
        ("telegram", ("serve", "--mode=live", "--profile=/data/private"), "auth_required"),
        (
            "bot",
            ("bot", "run", "--state=/data/bot", "--socket=/run/tg-folder/bot.sock"),
            "bot init",
        ),
    ],
    ids=RELEASE,
)
def test_release_role_fails_cleanly_without_its_state(
    images: dict[str, str],
    volume: Callable[[], str],
    target: str,
    command: tuple[str, ...],
    expected: str,
) -> None:
    mounted = [f"{volume()}:/data/bot", f"{volume()}:/run/tg-folder"]
    done = run(images[target], *command, volumes=mounted, check=False)
    output = done.stdout + done.stderr
    assert done.returncode == 1, output
    assert expected in output
    assert "Traceback" not in output


@pytest.mark.parametrize("target", ["reader", "bot"])
def test_live_mode_needs_the_telegram_image(
    images: dict[str, str], volume: Callable[[], str], target: str
) -> None:
    private = volume()
    set_up_profile(images[target], private, "0123456789abcdef01234567")
    done = run(
        images[target],
        "serve",
        "--mode=live",
        "--profile=/data/private",
        volumes=[f"{private}:/data/private"],
        check=False,
    )
    assert done.returncode == 1, done.stderr
    assert "missing_extra" in done.stderr


async def test_telegram_image_serves_live_tools_without_connecting(
    images: dict[str, str], volume: Callable[[], str]
) -> None:
    private = volume()
    set_up_profile(images["telegram"], private, "0123456789abcdef01234567")
    serve = ("serve", "--mode=live", "--profile=/data/private")
    async with mcp_session(
        images["telegram"], *serve, volumes=[f"{private}:/data/private"]
    ) as session:
        assert await tool_names(session) == READ_TOOLS


def demo_index(image: str, index: str) -> list[str]:
    """Fill the volume with the demo index and return the reader's read-only mount."""
    run(image, "demo", "--index", "/data/index", volumes=[f"{index}:/data/index"])
    return [f"{index}:/data/index:ro"]


SERVE_INDEXED = ("serve", "--mode=indexed", "--index=/data/index")


async def test_reader_answers_from_a_read_only_index_without_network(
    images: dict[str, str], volume: Callable[[], str]
) -> None:
    read_only = demo_index(images["reader"], volume())
    run(images["reader"], "doctor", "--index", "/data/index", volumes=read_only)
    async with mcp_session(images["reader"], *SERVE_INDEXED, volumes=read_only) as session:
        assert await tool_names(session) == READ_TOOLS
        found = json.loads(await call(session, "tg_search", {"query": "API-314"}))
        assert found["synthetic"] is True
        assert "API-314" in found["items"][0]["text"]
        foreign = await session.call_tool("tg_context", {"chat": "chat:999999", "message_id": "1"})
        assert foreign.is_error
        assert "not_available" in foreign.content[0].text


async def test_reader_container_ends_when_its_input_closes(
    images: dict[str, str], volume: Callable[[], str]
) -> None:
    read_only = demo_index(images["reader"], volume())
    name = unique_name()
    initialize = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "eof", "version": "0"},
        },
    }
    process = await asyncio.create_subprocess_exec(
        "docker",
        *interactive(name, images["reader"], *SERVE_INDEXED, volumes=read_only),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
    )
    try:
        assert process.stdin and process.stdout
        process.stdin.write(json.dumps(initialize).encode() + b"\n")
        async with asyncio.timeout(60):
            assert json.loads(await process.stdout.readline())["id"] == 1
            process.stdin.close()
            assert await process.wait() == 0
    finally:
        docker("rm", "-f", name, check=False)


def test_an_arbitrary_uid_owns_its_volume(
    images: dict[str, str], volume: Callable[[], str]
) -> None:
    index = volume()
    # nocopy: keep Docker from resetting the owner of the still empty volume to the image's.
    mounted = [f"{index}:/data/index:nocopy"]
    docker(
        "run",
        "--rm",
        f"--name={unique_name()}",
        "--network=none",
        "--user=0",
        "--entrypoint=sh",
        *mounts(mounted),
        images["reader"],
        "-c",
        "chown 12345:12345 /data/index && chmod 0700 /data/index",
    )
    user = ("--user=12345:12345",)
    run(images["reader"], "demo", "--index", "/data/index", volumes=mounted, options=user)
    run(images["reader"], "doctor", "--index", "/data/index", volumes=mounted, options=user)


def set_up_profile(image: str, private: str, profile_id: str, world: str | None = None) -> None:
    run(
        image,
        "-c",
        SETUP,
        profile_id,
        volumes=[f"{private}:/data/private"],
        options=("--entrypoint=python",),
        stdin=world or recent_world(),
    )


FAKE_WORLD = "--env=TGF_FAKE_WORLD=/data/private/world.json"


async def test_live_mode_runs_in_a_container_with_the_synthetic_telegram(
    images: dict[str, str], volume: Callable[[], str]
) -> None:
    private = volume()
    set_up_profile(images["test"], private, "fake-docker")
    serve = ("serve", "--mode=live", "--profile=/data/private")
    mounted = [f"{private}:/data/private"]
    async with mcp_session(
        images["test"], *serve, volumes=mounted, options=(FAKE_WORLD,)
    ) as session:
        found = json.loads(await call(session, "tg_search", {"query": "API-314"}))
        assert "API-314" in found["items"][0]["text"]


def test_sync_needs_no_directory_for_temporary_files(
    images: dict[str, str], volume: Callable[[], str]
) -> None:
    """SQLite must not spill to /tmp: the root file system is read-only."""
    private, index = volume(), volume()
    world = json.loads(recent_world())
    [example] = [m for m in world["messages"] if m["message_id"] == "10"][:1]
    world["messages"] += [
        {"chat": "channel:102", "message_id": str(n), "date": example["date"], "text": f"n {n}"}
        for n in range(1000, 2000)
    ]
    set_up_profile(images["test"], private, "fake-docker", json.dumps(world))
    mounted = [f"{private}:/data/private", f"{index}:/data/index"]
    args = ("sync", "--profile=/data/private", "--index=/data/index")
    for _ in range(3):
        run(images["test"], *args, volumes=mounted, options=(FAKE_WORLD,))
    done = run(images["reader"], "doctor", "--index=/data/index", volumes=mounted[1:])
    [count] = [line for line in done.stdout.splitlines() if line.startswith("index.messages:")]
    assert int(count.split()[1]) > 1000


def test_test_image_refuses_a_profile_that_is_not_synthetic(
    images: dict[str, str], volume: Callable[[], str]
) -> None:
    private, index = volume(), volume()
    set_up_profile(images["test"], private, "0123456789abcdef01234567")
    done = run(
        images["test"],
        "sync",
        "--profile",
        "/data/private",
        "--index",
        "/data/index",
        volumes=[f"{private}:/data/private", f"{index}:/data/index"],
        options=(FAKE_WORLD,),
        check=False,
    )
    assert done.returncode != 0
    assert "refuses real profiles" in done.stderr


@pytest.fixture
def collector(images: dict[str, str], volume: Callable[[], str]) -> Iterator[dict[str, str]]:
    """`sync --watch` with the synthetic Telegram; yields its name and the shared volumes."""
    names = {key: volume() for key in ("private", "index", "downloads", "run")}
    set_up_profile(images["test"], names["private"], "fake-docker")
    name = unique_name()
    try:
        docker(
            "run",
            "-d",
            f"--name={name}",
            *HARDENED,
            FAKE_WORLD,
            *mounts(
                [
                    f"{names['private']}:/data/private",
                    f"{names['index']}:/data/index",
                    f"{names['downloads']}:/data/downloads",
                    f"{names['run']}:/run/tg-folder",
                ]
            ),
            images["test"],
            "sync",
            "--profile=/data/private",
            "--index=/data/index",
            "--watch=300",
            "--downloads=/data/downloads",
            "--transfer-socket=/run/tg-folder/files.sock",
        )
        yield names | {"container": name}
    finally:
        docker("rm", "-f", name, check=False)


async def test_reader_downloads_through_the_collector_socket(
    images: dict[str, str], collector: dict[str, str]
) -> None:
    container = collector["container"]
    exists = "import os, sys; sys.exit(not os.path.exists('/run/tg-folder/files.sock'))"
    deadline = time.monotonic() + WAIT_S
    while docker("exec", container, "python", "-c", exists, check=False).returncode:
        assert time.monotonic() < deadline, docker("logs", container).stderr[-4000:]
        await asyncio.sleep(0.2)

    expected = hashlib.sha256(content("channel:102/20:1:best", PHOTO_BEST)).hexdigest()
    volumes = [f"{collector['index']}:/data/index:ro", f"{collector['run']}:/run/tg-folder:ro"]
    serve = (
        "serve",
        "--mode=indexed",
        "--index=/data/index",
        "--transfer-socket=/run/tg-folder/files.sock",
    )
    async with mcp_session(images["reader"], *serve, volumes=volumes) as session:
        assert await tool_names(session) == READ_TOOLS | FILE_TOOLS

        deadline = time.monotonic() + WAIT_S
        while True:  # until the first sync cycle is visible
            found = await session.call_tool("tg_search", {"query": "API-314"})
            if not found.is_error and json.loads(found.content[0].text)["items"]:
                break
            assert time.monotonic() < deadline, found.content[0].text
            await asyncio.sleep(0.2)

        attachment = {"chat": "channel:102", "message_id": "20", "variant": "best"}
        job = json.loads(await call(session, "tg_download", attachment))["job_id"]
        deadline = time.monotonic() + WAIT_S
        while expected not in (status := await call(session, "tg_transfer", {"job_id": job})):
            assert time.monotonic() < deadline, status
            await asyncio.sleep(0.2)

    report = json.loads(docker("exec", container, "python", "-c", INSPECT % PHOTO_BEST).stdout)
    assert report["socket"] == {"mode": 0o600, "uid": 10001}
    assert report["run"] == {"mode": 0o700, "uid": 10001}
    assert report["files"] == [{"mode": 0o600, "uid": 10001, "sha256": expected}]

    # The CLI is PID 1: it has to handle SIGTERM itself instead of waiting to be killed.
    docker("stop", "--time=10", container)
    state = docker("inspect", "--format={{.State.ExitCode}}", container).stdout.strip()
    assert state != "137"
