"""Runs installed MCP clients against `ModelStub` without the user's configuration or accounts.

Every client gets a temporary HOME, its own configuration variable, a fake key and an environment
built from nothing. Proxy variables send accidental outside traffic to the model stub, which refuses
it. On macOS `sandbox-exec` additionally denies the outside network and the real client directories.

Only native executables are used: a script named `claude` or `codex` may be a wrapper that selects
an account. TGF_CLIENT_OMP, TGF_CLIENT_CLAUDE and TGF_CLIENT_CODEX override the search.
"""

import asyncio
import json
import os
import re
import shutil
import signal
import sys
import tomllib
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import psutil

from .model_stub import MODEL, ModelStub
from .stack import REPO, Stack

FAKE_KEY = "sk-fake-key-of-the-client-test"
SERVER = "tg-work"
PROMPT = "Follow the script."
SYSTEM_PATH = "/usr/bin:/bin:/usr/sbin:/sbin"
_NATIVE = (b"\x7fELF", b"\xcf\xfa\xed\xfe", b"\xca\xfe\xba\xbe")
_PLACES = {
    "omp": [
        "~/Library/Application Support/Tern/omp/bin/omp",
        "~/.local/bin/omp",
        "/opt/homebrew/bin/omp",
        "/usr/local/bin/omp",
    ],
    "claude": ["~/.local/bin/claude", "/opt/homebrew/bin/claude", "/usr/local/bin/claude"],
    "codex": ["~/.local/bin/codex", "/opt/homebrew/bin/codex", "/usr/local/bin/codex"],
}
_PRIVATE = [
    ".omp",
    ".claude",
    ".claude.json",
    ".codex",
    ".config",
    "Library/Keychains",
]


def find_client(name: str) -> Path | None:
    override = os.environ.get(f"TGF_CLIENT_{name.upper()}")
    for place in [override] if override else _PLACES[name]:
        path = Path(place).expanduser()
        if path.is_file():
            with path.open("rb") as file:
                if file.read(4) in _NATIVE:
                    return path.resolve()
    return None


@dataclass
class Done:
    code: int
    stdout: str
    stderr: str


@dataclass(frozen=True)
class Setup:
    """How the client is configured beyond the shipped example."""

    approve: bool = True  # allow the used tools by name; for OMP also ask about everything else
    timeout: int | None = None  # Codex `tool_timeout_sec` instead of the one in the example
    shared: bool = True  # OMP `mcp.shared`
    commands: bool = True  # OMP `tools.commands`: MCP tools as commands of its bash tool
    columns: int = 768  # OMP `tools.outputMaxColumns`: bytes kept of one line of bash output


TOOLS = ["tg_search", "tg_ask", "tg_wait", "tg_notify"]


@dataclass
class Session:
    """Directories and launch data of one client session."""

    root: Path
    argv: list[str]
    env: dict[str, str]

    @property
    def project(self) -> Path:
        return self.root / "project"


def _example(path: str, stack: Stack) -> str:
    """A shipped example with only its paths and the instance name replaced."""
    text = (REPO / "examples" / path).read_text()
    program = Path(sys.executable).with_name("tg-folder")
    assert program.is_file()
    for old, new in [
        ("/ABS/bin/tg-folder", program),
        ('"/ABS/home"', f'"{REPO}"'),
        ('"work"', f'"{stack.root.name}"'),
    ]:
        text = text.replace(old, str(new))
    return text


def _omp(session: Session, stack: Stack, model: ModelStub, setup: Setup) -> None:
    agent = session.root / "agent"
    agent.mkdir()
    (session.project / ".omp").mkdir()
    (session.project / ".omp" / "mcp.json").write_text(_example("omp/indexed.json", stack))
    provider = {
        "baseUrl": model.url,
        "apiKey": FAKE_KEY,
        "auth": "apiKey",
        "api": "anthropic-messages",
        "models": [{"id": MODEL, "name": MODEL, "contextWindow": 200000, "maxTokens": 8000}],
    }
    # JSON is YAML.
    (agent / "models.yml").write_text(json.dumps({"providers": {"stub": provider}}))
    settings: dict[str, Any] = {
        "startup": {"checkUpdate": False, "setupWizard": False},
        "telemetry": {"otlpExportEnabled": False},
        "mcp": {"shared": setup.shared},
        "tools": {"commands": setup.commands, "outputMaxColumns": setup.columns},
    }
    if setup.approve:
        allow = {f"mcp__tg_work_{tool}": "allow" for tool in TOOLS}
        settings["tools"] |= {"approvalMode": "always-ask", "approval": allow}
    (agent / "config.yml").write_text(json.dumps(settings))
    session.env |= {
        "PI_CODING_AGENT_DIR": str(agent),
        "OMP_DAEMON_DIR": str(stack.root / "omp-daemon"),  # common to the sessions of one test
    }
    session.argv += ["-p", "--offline", "--no-title", "--no-lsp", "--model", f"stub/{MODEL}"]
    session.argv += [PROMPT]


def _claude(session: Session, stack: Stack, model: ModelStub, setup: Setup) -> None:
    config = session.root / "claude"
    config.mkdir()
    (session.project / ".mcp.json").write_text(_example("claude-code/mcp.json", stack))
    settings: dict[str, Any] = {"enabledMcpjsonServers": [SERVER]}
    if setup.approve:
        settings["permissions"] = {"allow": [f"mcp__{SERVER}__{tool}" for tool in TOOLS]}
    (config / "settings.json").write_text(json.dumps(settings))
    session.env |= {
        "CLAUDE_CONFIG_DIR": str(config),
        "ANTHROPIC_BASE_URL": model.url,
        "ANTHROPIC_API_KEY": FAKE_KEY,
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
        "DISABLE_AUTOUPDATER": "1",
        "DISABLE_TELEMETRY": "1",
        "DISABLE_ERROR_REPORTING": "1",
    }
    session.argv += ["-p", PROMPT, "--model", MODEL, "--no-session-persistence"]


def _codex(session: Session, stack: Stack, model: ModelStub, setup: Setup) -> None:
    home = session.root / "codex"
    home.mkdir()
    head = f"""\
model = "{MODEL}"
model_provider = "stub"
check_for_update_on_startup = false
web_search = "disabled"

[analytics]
enabled = false

[feedback]
enabled = false

[features]
apps = false
plugins = false

[model_providers.stub]
name = "stub"
base_url = "{model.url}/v1"
wire_api = "responses"
env_key = "STUB_KEY"
supports_websockets = false

"""
    text = head + _example("codex/config.toml", stack)
    if setup.timeout is not None:
        line = f"tool_timeout_sec = {setup.timeout}"
        text, count = re.subn(r"(?m)^tool_timeout_sec = .*$", line, text)
        assert count == 1
    if setup.approve:  # the read-only tools need no approval
        for tool in ("tg_ask", "tg_notify"):
            text += f'\n[mcp_servers.{SERVER}.tools.{tool}]\napproval_mode = "approve"\n'
    assert tomllib.loads(text)["mcp_servers"].keys() == {SERVER}
    (home / "config.toml").write_text(text)
    session.env |= {"CODEX_HOME": str(home), "STUB_KEY": FAKE_KEY}
    session.argv += ["exec", "--skip-git-repo-check", "--ephemeral", "--json", PROMPT]


_PREPARE: dict[str, Callable[[Session, Stack, ModelStub, Setup], None]] = {
    "omp": _omp,
    "claude": _claude,
    "codex": _codex,
}


def _sandbox() -> list[str]:
    if sys.platform != "darwin":
        return []
    home = Path.home()
    private = " ".join(f'(subpath "{home / name}")' for name in _PRIVATE)
    rules = [
        "(version 1)",
        "(allow default)",
        "(deny network-outbound (remote ip))",
        '(allow network-outbound (remote ip "localhost:*"))',
        f"(deny file-read* file-write* {private})",
    ]
    return ["/usr/bin/sandbox-exec", "-p", "".join(rules)]


@asynccontextmanager
async def client_session(
    name: str,
    binary: Path,
    stack: Stack,
    model: ModelStub,
    setup: Setup,
) -> AsyncIterator[asyncio.Task[Done]]:
    """Start the client; the task ends with its exit. All its processes are gone afterwards."""
    number = sum(1 for _ in stack.root.glob("client-*"))
    root = stack.root / f"client-{number}"
    home = root / "home"
    home.mkdir(parents=True)
    (root / "tmp").mkdir()
    # Clients pass HOME to their servers but drop unknown variables such as TG_FOLDER_HOME.
    (home / ".local/share").mkdir(parents=True)
    (home / ".local/share/tg-folder").symlink_to(stack.root.parent)
    env = {
        "HOME": str(home),
        "PATH": SYSTEM_PATH,
        "TMPDIR": str(root / "tmp"),
        "LANG": "en_US.UTF-8",
        "TERM": "dumb",
        "HTTPS_PROXY": model.url,
        "HTTP_PROXY": model.url,
        "NO_PROXY": "127.0.0.1,localhost",
    }
    session = Session(root, [*_sandbox(), str(binary)], env)
    session.project.mkdir()
    _PREPARE[name](session, stack, model, setup)
    process = await asyncio.create_subprocess_exec(
        *session.argv,
        env=session.env,
        cwd=session.project,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        start_new_session=True,
    )

    async def finish() -> Done:
        out, err = await process.communicate()
        assert process.returncode is not None
        return Done(process.returncode, out.decode(), err.decode())

    task = asyncio.create_task(finish())
    try:
        yield task
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await asyncio.to_thread(_stop, home)
        await process.wait()


def servers(stack: Stack) -> int:
    """How many MCP server processes serve this stack."""
    count = 0
    for process in psutil.process_iter():
        try:
            argv = process.cmdline()
        except psutil.Error, OSError:
            continue
        count += "serve" in argv and stack.root.name in argv
    return count


def client_processes(home: Path) -> list[psutil.Process]:
    """Processes with this temporary HOME: the client, its MCP servers and a detached daemon."""
    found = []
    for process in psutil.process_iter():
        try:
            if process.environ().get("HOME") == str(home):
                found.append(process)
        except psutil.Error, OSError:
            continue
    return found


def _stop(home: Path) -> None:
    for number in (signal.SIGTERM, signal.SIGKILL):
        processes = client_processes(home)
        for process in processes:
            try:
                process.send_signal(number)
            except psutil.NoSuchProcess:
                continue
        psutil.wait_procs(processes, timeout=5)
    left = client_processes(home)
    assert not left, f"still running: {left}"
    shutil.rmtree(home, ignore_errors=True)
