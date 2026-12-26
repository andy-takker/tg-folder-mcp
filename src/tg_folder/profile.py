"""A profile binds one account and one folder to a private directory.

config.json   profile_id, account_id, folder_id, excluded peers
secret.json   api_id, api_hash, session
owner.lock    held by the single process that uses the session
"""

import secrets
from dataclasses import dataclass, field
from pathlib import Path

from .errors import ToolError
from .fsutil import (
    OwnerLock,
    check_private_dir,
    read_private_json,
    write_private_json,
)
from .model import Peer

CONFIG = "config.json"
SECRET = "secret.json"  # noqa: S105 - a file name
LOCK = "owner.lock"
VERSION = 1


@dataclass(frozen=True, slots=True)
class Profile:
    path: Path
    profile_id: str
    account_id: int
    folder_id: int
    excluded: frozenset[Peer] = frozenset()

    def lock(self) -> OwnerLock:
        return OwnerLock(self.path / LOCK)


@dataclass(frozen=True, slots=True)
class Secret:
    api_id: int = field(repr=False)
    api_hash: str = field(repr=False)
    session: str = field(repr=False)


def new_profile_id() -> str:
    return secrets.token_hex(12)


def save_profile(profile: Profile, secret: Secret) -> None:
    """Write both files. The caller holds the lock and has checked the directory."""
    write_private_json(
        profile.path / SECRET,
        {
            "v": VERSION,
            "api_id": secret.api_id,
            "api_hash": secret.api_hash,
            "session": secret.session,
        },
    )
    write_private_json(
        profile.path / CONFIG,
        {
            "v": VERSION,
            "profile_id": profile.profile_id,
            "account_id": profile.account_id,
            "folder_id": profile.folder_id,
            "excluded": sorted(map(str, profile.excluded)),
        },
    )


def load_profile(directory: Path) -> Profile:
    path = check_private_dir(directory)
    try:
        data = read_private_json(path / CONFIG)
        if data["v"] != VERSION:
            raise ValueError
        return Profile(
            path,
            str(data["profile_id"]),
            int(data["account_id"]),
            int(data["folder_id"]),
            frozenset(Peer.parse(key) for key in data.get("excluded", [])),
        )
    except FileNotFoundError:
        raise ToolError("auth_required", "Run `tg-folder init` in a terminal first.") from None
    except KeyError, TypeError, ValueError:
        raise ToolError("auth_required", "The profile configuration is damaged.") from None


def load_secret(profile: Profile) -> Secret:
    try:
        data = read_private_json(profile.path / SECRET)
        return Secret(int(data["api_id"]), str(data["api_hash"]), str(data["session"]))
    except FileNotFoundError, KeyError, TypeError, ValueError:
        raise ToolError("auth_required") from None
