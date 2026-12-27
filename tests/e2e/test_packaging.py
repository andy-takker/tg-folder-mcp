"""What leaves the machine in the wheel and the sdist, and how the installed wheel works."""

import contextlib
import getpass
import json
import os
import re
import shutil
import subprocess
import tarfile
import zipfile
from collections.abc import AsyncIterator, Iterator
from email.parser import BytesParser
from pathlib import Path, PurePosixPath

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from tests.support.stack import Client, Stack
from tests.support.world import recent_world

ROOT = Path(__file__).parents[2]

WHEEL_FILE = re.compile(
    r"tg_folder/(?:[a-z_]+/)*(?:[a-z_]+\.py|py\.typed)"
    r"|tg_folder_mcp-[^/]+\.dist-info/(?:METADATA|WHEEL|RECORD|entry_points\.txt|licenses/.+)"
)
SDIST_TOP = {
    ".gitignore",
    ".python-version",
    "LICENSE",
    "PKG-INFO",
    "README.md",
    "README.ru.md",
    "SECURITY.md",
    "examples",
    "fixtures",
    "pyproject.toml",
    "server.json",
    "tests",
    "tg_folder",
    "uv.lock",
}
SDIST_SUFFIXES = {".py", ".json", ".md", ".toml", ".lock", ".typed"}
SDIST_PLAIN_NAMES = {".gitignore", ".python-version", "LICENSE", "PKG-INFO"}
FORBIDDEN_NAME = re.compile(
    r"\.DS_Store|__pycache__|\.session|\.sqlite|\.db$|\.sock$|\.part$|(^|/)\.env|(^|/)secret\.json$"
)
HOME_PATH = re.compile(rb"/(?:Users|home)/[A-Za-z0-9_]")
# Account names of build machines and containers, which are ordinary words.
GENERIC_LOGINS = {"root", "user", "admin", "runner", "build", "test", "ubuntu", "nobody"}
FETCH_FAILED = re.compile(
    r"Failed to (?:fetch|download)|error sending request|dns error|network is unreachable"
    r"|not found in the cache|No solution found when resolving",
    re.IGNORECASE,
)


@pytest.fixture(scope="module")
def dist(tmp_path_factory: pytest.TempPathFactory) -> Path:
    uv = shutil.which("uv")
    if uv is None:
        pytest.skip("uv is not installed")
    out = tmp_path_factory.mktemp("dist")
    # The wheel is built from the sdist, so this also proves the sdist is complete.
    done = subprocess.run(
        [uv, "build", "--out-dir", str(out), str(ROOT)], capture_output=True, text=True, timeout=300
    )
    if done.returncode and FETCH_FAILED.search(done.stderr):
        pytest.skip("the build backend cannot be fetched")
    assert done.returncode == 0, done.stderr
    return out


@pytest.fixture(scope="module")
def wheel(dist: Path) -> dict[str, bytes]:
    (path,) = dist.glob("*.whl")
    with zipfile.ZipFile(path) as archive:
        return {info.filename: archive.read(info) for info in archive.infolist()}


@pytest.fixture(scope="module")
def sdist(dist: Path) -> dict[str, bytes]:
    """Regular files without the leading `name-version/` directory."""
    (path,) = dist.glob("*.tar.gz")
    files = {}
    with tarfile.open(path) as archive:
        for member in archive.getmembers():
            if member.isdir():
                continue
            assert member.isreg(), f"links and devices are not allowed: {member.name}"
            content = archive.extractfile(member)
            assert content is not None
            files[member.name.split("/", 1)[1]] = content.read()
    return files


@pytest.fixture(scope="module")
def installed(dist: Path, tmp_path_factory: pytest.TempPathFactory) -> Path:
    """`bin` of a clean environment with the wheel and no extras, at the locked versions."""
    uv = shutil.which("uv")
    assert uv is not None
    base = tmp_path_factory.mktemp("clean")
    (wheel_path,) = dist.glob("*.whl")
    export = [uv, "export", "--locked", "--no-dev", "--all-extras", "--no-emit-project"]
    install = [uv, "pip", "install", "-q", "--python", str(base / "venv/bin/python")]
    for command in (
        [*export, "--no-hashes", "-q", "-o", str(base / "constraints.txt")],
        [uv, "venv", "-q", "--python", "3.14", str(base / "venv")],
        [*install, "--constraint", str(base / "constraints.txt"), str(wheel_path)],
    ):
        done = subprocess.run(command, cwd=ROOT, capture_output=True, text=True, timeout=300)
        if done.returncode and FETCH_FAILED.search(done.stderr):
            pytest.skip("the dependencies cannot be fetched")
        assert done.returncode == 0, done.stderr
    return base / "venv/bin"


@pytest.fixture
def worktrees(tmp_path: Path) -> tuple[Path, Path]:
    """A throwaway repository checked out twice. The user's Git configuration is not read."""
    git = shutil.which("git")
    if git is None:
        pytest.skip("git is not installed")
    main, second = tmp_path / "main", tmp_path / "second"
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(tmp_path),
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
    }
    who = ("-c", "user.name=test", "-c", "user.email=test@example.invalid")
    for command in (
        ["init", "-q", str(main)],
        ["-C", str(main), *who, "commit", "-q", "--allow-empty", "-m", "start"],
        ["-C", str(main), "worktree", "add", "-q", "-b", "second", str(second)],
    ):
        subprocess.run([git, *command], env=env, check=True, capture_output=True, timeout=30)
    assert (main / ".git").is_dir() and (second / ".git").is_file()
    return main, second


@pytest.fixture
def profiles() -> Iterator[tuple[Stack, Stack]]:
    """Two synthetic profiles with the same chat and message IDs but different texts."""
    with contextlib.ExitStack() as cleanup:
        stacks = []
        for name in ("alpha", "beta"):
            stack = Stack(name)
            cleanup.callback(stack.close)
            stack.data = json.loads(recent_world())
            stack.message("channel:101", 11)["text"] = f"API-314 решение {name}"
            stack.write()
            assert stack.sync().returncode == 0
            stacks.append(stack)
        yield stacks[0], stacks[1]


@contextlib.asynccontextmanager
async def installed_reader(binary: Path, cwd: Path, index: Path) -> AsyncIterator[Client]:
    parameters = StdioServerParameters(
        command=str(binary),
        args=["serve", "--mode", "indexed", "--index", str(index)],
        env={"PATH": os.environ["PATH"]},
        cwd=cwd,
    )
    async with stdio_client(parameters) as streams, ClientSession(*streams) as session:
        await session.initialize()
        yield Client(session)


def personal_names() -> list[re.Pattern[bytes]]:
    """Names of whoever builds the package, taken from the machine and never written down."""
    names = set()
    if (login := getpass.getuser()).lower() not in GENERIC_LOGINS and len(login) >= 4:
        names.add(login)
    if git := shutil.which("git"):
        for command in (
            ["config", "user.name"],
            ["config", "user.email"],
            ["log", "-50", "--format=%an%n%ae"],
        ):
            done = subprocess.run(
                [git, "-C", str(ROOT), *command], capture_output=True, text=True, timeout=30
            )
            names.update(
                line.strip()
                for line in done.stdout.splitlines()
                if len(line.strip()) >= 4 and line.strip().lower() not in GENERIC_LOGINS
            )
    return [
        re.compile(rb"(?<![A-Za-z0-9])" + re.escape(name.encode()) + rb"(?![A-Za-z0-9])", re.I)
        for name in sorted(names)
    ]


async def test_installed_readers_in_two_worktrees_stay_apart(
    installed: Path, worktrees: tuple[Path, Path], profiles: tuple[Stack, Stack]
) -> None:
    """C08."""
    probe = (
        "import importlib.util as u, tg_folder;"
        "print(u.find_spec('telethon'), u.find_spec('cryptg'), tg_folder.__file__)"
    )
    shown = subprocess.run(
        [installed / "python", "-c", probe], cwd=worktrees[0], capture_output=True, text=True
    )
    telethon, cryptg, module = shown.stdout.split()
    assert telethon == cryptg == "None"
    assert Path(module).is_relative_to(installed.parent)

    binary = installed / "tg-folder"
    (main, second), (alpha, beta) = worktrees, profiles

    async def found(client: Client) -> set[str]:
        result = await client.call("tg_search", query="API-314")
        assert not result.get("synthetic")
        return {item["text"] for item in result["items"] if item["message_id"] == "11"}

    async with (
        installed_reader(binary, main, alpha.index) as first,
        installed_reader(binary, second, beta.index) as other,
        # The same project opened in the second worktree uses the same index.
        installed_reader(binary, second, alpha.index) as same,
    ):
        assert await found(first) == {"API-314 решение alpha"}
        assert await found(other) == {"API-314 решение beta"}
        assert await found(same) == {"API-314 решение alpha"}

        foreign = beta.run("sync", "--profile", beta.private, "--index", alpha.index)
        assert foreign.returncode != 0
        assert "belongs to another profile" in foreign.stderr
        assert await found(first) == await found(same) == {"API-314 решение alpha"}
        assert await found(other) == {"API-314 решение beta"}

    # Nothing was left in the project directories.
    assert [path.name for tree in worktrees for path in tree.iterdir()] == [".git", ".git"]


def test_wheel_contains_only_the_package(wheel: dict[str, bytes]) -> None:
    unexpected = [name for name in wheel if not WHEEL_FILE.fullmatch(name)]
    assert unexpected == []
    assert "tg_folder/__init__.py" in wheel


def test_sdist_contains_only_listed_sources(sdist: dict[str, bytes]) -> None:
    unexpected = []
    for name in sdist:
        path = PurePosixPath(name)
        allowed_kind = path.suffix in SDIST_SUFFIXES or path.name in SDIST_PLAIN_NAMES
        if path.parts[0] not in SDIST_TOP or not allowed_kind or FORBIDDEN_NAME.search(name):
            unexpected.append(name)
    assert unexpected == []


@pytest.mark.parametrize("archive", ["wheel", "sdist"])
def test_no_home_paths_or_personal_names(archive: str, request: pytest.FixtureRequest) -> None:
    files: dict[str, bytes] = request.getfixturevalue(archive)
    patterns = [HOME_PATH, *personal_names()]
    # Report file names only: the match itself is what must not be printed.
    leaking = [name for name, data in files.items() if any(p.search(data) for p in patterns)]
    assert leaking == []


def test_base_install_needs_neither_telethon_nor_httpx2(wheel: dict[str, bytes]) -> None:
    (metadata,) = [data for name, data in wheel.items() if name.endswith(".dist-info/METADATA")]
    requires = BytesParser().parsebytes(metadata).get_all("Requires-Dist", [])
    by_extra: dict[str, set[str]] = {}
    for line in requires:
        requirement, _, marker = line.partition(";")
        extra = re.search(r"extra == ['\"]([^'\"]+)['\"]", marker)
        name = re.match(r"[A-Za-z0-9._-]+", requirement.strip())
        assert name is not None
        by_extra.setdefault(extra[1] if extra else "", set()).add(name[0].lower())
    assert not by_extra[""] & {"telethon", "cryptg", "httpx2"}
    assert "telethon" in by_extra["telegram"]
    assert "httpx2" in by_extra["bot"]


def test_readme_works_outside_the_repository(wheel: dict[str, bytes]) -> None:
    (metadata,) = [data for name, data in wheel.items() if name.endswith(".dist-info/METADATA")]
    readme = BytesParser().parsebytes(metadata).get_payload()
    assert isinstance(readme, str)
    targets = re.findall(r"\]\(([^)]+)\)", readme)
    assert targets and all(target.startswith(("https://", "#")) for target in targets)
    assert "```mermaid" not in readme
    # The MCP Registry looks for the name of server.json in this text.
    server = json.loads((ROOT / "server.json").read_text())
    assert f"<!-- mcp-name: {server['name']} -->" in readme


def test_command_with_the_name_of_the_package(installed: Path) -> None:
    """`uvx tg-folder-mcp` and the entry of the MCP Registry need it."""
    done = subprocess.run([installed / "tg-folder-mcp", "--help"], capture_output=True, text=True)
    assert done.returncode == 0 and "serve" in done.stdout
