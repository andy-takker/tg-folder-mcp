"""An instance: one directory with everything that belongs to one selected Telegram folder.

settings.toml   what the operator may change
private/        the Telegram session
index/          the local text index
files/          downloaded attachments
bot/            the bot token and its journal, only after pairing
run/            sockets between the processes
logs/           the log of `autostart`
"""

import os
import re
import tomllib
from dataclasses import dataclass, field, fields
from pathlib import Path

from tg_folder.adapters.journal import TOKEN
from tg_folder.adapters.storage.private_files import (
    check_private_dir,
    check_private_file,
    make_private_dir,
    write_private,
)
from tg_folder.adapters.storage.profile import CONFIG
from tg_folder.domains.entities.download import Limits
from tg_folder.domains.entities.errors import ToolError
from tg_folder.domains.entities.index import MAX_HISTORY_DAYS

HOME = "TG_FOLDER_HOME"
SETTINGS = "settings.toml"
MIB = 1024**2
_NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}")

_TEMPLATE = """\
# Settings of this tg-folder instance. Restart `tg-folder start` and the MCP client after a change.
# To select another Telegram folder run: tg-folder folder {name}

[sync]
interval_s = 300      # pause between two updates of the index; at most 600
history_days = 14     # how much history is kept, 1 to 3650; more means a longer first load

[files]
enabled = true        # downloads on request of the agent
max_file_mb = 4096
quota_mb = 8192       # everything in the download directory
reserve_mb = 512      # disk space that stays free

[bot]
enabled = true        # used only after pairing
label = "{name}"      # shown in front of every question

[log]
format = "console"    # messages of `start`: "console" for people, "json" for log collectors
"""


@dataclass(frozen=True, slots=True, kw_only=True)
class SyncSettings:
    # The reader stops 900 seconds after the last check of access.
    interval_s: int = field(default=300, metadata={"range": (10, 600)})
    history_days: int = field(default=14, metadata={"range": (1, MAX_HISTORY_DAYS)})


@dataclass(frozen=True, slots=True, kw_only=True)
class FileSettings:
    enabled: bool = True
    max_file_mb: int = field(default=4096, metadata={"range": (1, 2**31)})
    quota_mb: int = field(default=8192, metadata={"range": (1, 2**31)})
    reserve_mb: int = field(default=512, metadata={"range": (0, 2**31)})

    @property
    def limits(self) -> Limits:
        return Limits(self.max_file_mb * MIB, self.quota_mb * MIB, self.reserve_mb * MIB)


@dataclass(frozen=True, slots=True, kw_only=True)
class BotSettings:
    enabled: bool = True
    label: str = ""


@dataclass(frozen=True, slots=True, kw_only=True)
class LogSettings:
    format: str = field(default="console", metadata={"choices": ("console", "json")})


@dataclass(frozen=True, slots=True, kw_only=True)
class Settings:
    sync: SyncSettings = field(default_factory=SyncSettings)
    files: FileSettings = field(default_factory=FileSettings)
    bot: BotSettings = field(default_factory=BotSettings)
    log: LogSettings = field(default_factory=LogSettings)


def _refused(where: str) -> ToolError:
    return ToolError("invalid_argument", f"Check {where} in {SETTINGS}.")


def _section[T: (SyncSettings, FileSettings, BotSettings, LogSettings)](
    kind: type[T], name: str, data: object
) -> T:
    if not isinstance(data, dict):
        raise _refused(f"[{name}]")
    known = {item.name: item for item in fields(kind)}
    for key, value in data.items():
        # The key is not repeated: a secret pasted by mistake must not reach a log.
        if key not in known:
            raise _refused(f"[{name}]: it has an unknown setting")
        if type(value) is not type(known[key].default):
            raise _refused(f"{name}.{key}")
        if bounds := known[key].metadata.get("range"):
            low, high = bounds
            if not low <= value <= high:
                raise _refused(f"{name}.{key}: allowed are {low} to {high}")
        choices = known[key].metadata.get("choices")
        if choices and value not in choices:
            raise _refused(f"{name}.{key}: allowed are {' and '.join(choices)}")
    return kind(**data)


def parse_settings(text: str) -> Settings:
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError:
        raise ToolError("invalid_argument", f"{SETTINGS} is not valid TOML.") from None
    if data.keys() - {"sync", "files", "bot", "log"}:
        raise _refused("the section names")
    return Settings(
        sync=_section(SyncSettings, "sync", data.get("sync", {})),
        files=_section(FileSettings, "files", data.get("files", {})),
        bot=_section(BotSettings, "bot", data.get("bot", {})),
        log=_section(LogSettings, "log", data.get("log", {})),
    )


@dataclass(frozen=True, slots=True)
class Instance:
    name: str
    path: Path

    @property
    def private(self) -> Path:
        return self.path / "private"

    @property
    def index(self) -> Path:
        return self.path / "index"

    @property
    def files(self) -> Path:
        return self.path / "files"

    @property
    def bot(self) -> Path:
        return self.path / "bot"

    @property
    def run(self) -> Path:
        return self.path / "run"

    @property
    def log_file(self) -> Path:
        """Written only by `autostart`; `start` in a terminal logs to the terminal."""
        return self.path / "logs" / "start.log"

    @property
    def files_socket(self) -> Path:
        return self.run / "files.sock"

    @property
    def bot_socket(self) -> Path:
        return self.run / "bot.sock"

    @property
    def settings_file(self) -> Path:
        return self.path / SETTINGS

    @property
    def signed_in(self) -> bool:
        return (self.private / CONFIG).exists()

    @property
    def paired(self) -> bool:
        return (self.bot / TOKEN).exists()

    def settings(self) -> Settings:
        """The defaults apply to everything the file does not name, and without a file."""
        try:
            check_private_file(self.settings_file)
            return parse_settings(self.settings_file.read_text("utf-8"))
        except FileNotFoundError:
            return Settings()
        except UnicodeDecodeError:
            raise ToolError("invalid_argument", f"{SETTINGS} is not valid TOML.") from None

    def create(self) -> None:
        """Make the directory and a settings file with comments. Existing ones stay."""
        make_private_dir(self.path)
        if not self.settings_file.exists():
            write_private(self.settings_file, _TEMPLATE.format(name=self.name).encode())


def home() -> Path:
    return Path(os.environ.get(HOME) or Path.home() / ".local/share/tg-folder")


def new_instance(name: str) -> Instance:
    if not _NAME.fullmatch(name):
        raise ToolError(
            "invalid_argument", "A name has up to 32 lowercase letters, digits, hyphens."
        )
    return Instance(name, home() / name)


def find_instance(name: str | None) -> Instance:
    """The named instance, or the only one when no name is given."""
    if name is not None:
        instance = new_instance(name)
        if not instance.path.is_dir():
            raise ToolError("invalid_argument", "Run `tg-folder setup NAME` first.")
    else:
        found = sorted(path.parent.name for path in home().glob("*/private") if path.is_dir())
        if not found:
            raise ToolError("invalid_argument", "Run `tg-folder setup NAME` first.")
        if len(found) > 1:
            raise ToolError("invalid_argument", f"Choose a name: {', '.join(found)}.")
        instance = new_instance(found[0])
    check_private_dir(instance.path)
    return instance
