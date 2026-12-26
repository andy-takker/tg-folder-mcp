"""The client configurations of OMP, Claude Code and Codex."""

import json
import tomllib
from pathlib import Path
from typing import Any

import pytest

from tg_folder.domains.entities.arguments import WaitArgs
from tg_folder.presentors.mcp.server import BOT_TOOLS

EXAMPLES = Path(__file__).parents[2] / "examples"
LONGEST_CALL_S = 1800
# The shortest limit a supported client may put on a call by default. Codex documents 60 s for
# `tool_timeout_sec` although 0.180.0 was observed to allow 300 s, and OMP 19.8.14 moves a call to
# the background after 60 s.
SHORTEST_CLIENT_LIMIT_S = 60
# (file, per-server timeout key, units per second)
CONFIGS = [
    *((path, "timeout", 1000) for path in sorted((EXAMPLES / "omp").glob("*.json"))),
    (EXAMPLES / "claude-code" / "mcp.json", "timeout", 1000),
    (EXAMPLES / "codex" / "config.toml", "tool_timeout_sec", 1),
]
ALLOWED_KEYS = {"type", "command", "args", "cwd", "instructions", "timeout", "tool_timeout_sec"}


def servers(path: Path) -> dict[str, dict[str, Any]]:
    text = path.read_text()
    if path.suffix == ".toml":
        return tomllib.loads(text)["mcp_servers"]
    return json.loads(text)["mcpServers"]


def test_every_client_has_an_example() -> None:
    assert {path.parent.name for path, _, _ in CONFIGS} == {"omp", "claude-code", "codex"}


@pytest.mark.parametrize(
    ("path", "key", "per_second"), CONFIGS, ids=lambda value: getattr(value, "name", "")
)
def test_example_is_usable_and_holds_no_secrets(path: Path, key: str, per_second: int) -> None:
    (server,) = servers(path).values()
    # No `env` or header block that could invite a token into a project file.
    assert server.keys() <= ALLOWED_KEYS
    assert server[key] / per_second > LONGEST_CALL_S
    command = Path(server["command"])
    assert command.name == "tg-folder"
    paths = [server["command"], *(a for a in server["args"] if "/" in a)]
    assert all(p.startswith("/ABS/") for p in paths)


@pytest.mark.parametrize("path", [c[0] for c in CONFIGS], ids=lambda path: path.name)
def test_example_arguments_parse_with_the_real_cli(path: Path) -> None:
    cli = pytest.importorskip("tg_folder.presentors.cli.app")
    (server,) = servers(path).values()
    parser = cli.build_parser()
    parsed = parser.parse_args(server["args"])
    cli.check_args(parser, parsed)  # exits on a rejected flag combination
    assert parsed.name == "work" or parsed.mode == "live"


def test_default_wait_fits_the_shortest_client_limit() -> None:
    assert WaitArgs(request_id="0" * 32).wait_s < SHORTEST_CLIENT_LIMIT_S


def test_claude_settings_allow_every_bot_tool_of_the_example_server() -> None:
    (name,) = servers(EXAMPLES / "claude-code" / "mcp.json")
    settings = json.loads((EXAMPLES / "claude-code" / "settings.json").read_text())
    assert settings["enabledMcpjsonServers"] == [name]
    allowed = {f"mcp__{name}__{tool.name}" for tool in BOT_TOOLS}
    assert sorted(settings["permissions"]["allow"]) == sorted(allowed)


def test_codex_approvals_merge_and_cover_the_bot_tools_that_write() -> None:
    directory = EXAMPLES / "codex"
    merged = (directory / "config.toml").read_text() + (directory / "approvals.toml").read_text()
    ((_, server),) = tomllib.loads(merged)["mcp_servers"].items()
    writers = {tool.name for tool in BOT_TOOLS if not tool.annotations.read_only_hint}
    assert server["tools"] == {name: {"approval_mode": "approve"} for name in writers}
