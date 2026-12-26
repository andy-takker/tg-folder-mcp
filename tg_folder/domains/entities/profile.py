"""The account and the folder that one process may read, and the secret of its session."""

from dataclasses import dataclass, field
from pathlib import Path

from tg_folder.domains.entities.telegram import Peer


@dataclass(frozen=True, slots=True)
class Profile:
    path: Path
    profile_id: str
    account_id: int
    folder_id: int
    excluded: frozenset[Peer] = frozenset()


@dataclass(frozen=True, slots=True)
class Secret:
    api_id: int = field(repr=False)
    api_hash: str = field(repr=False)
    session: str = field(repr=False)
