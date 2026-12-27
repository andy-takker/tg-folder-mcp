"""The outcome of the last cycle of `sync`, for `doctor`. Codes and numbers only.

A file of its own: a new column would change the schema, and every index would load again.
"""

from dataclasses import asdict, dataclass
from pathlib import Path

from tg_folder.adapters.storage.private_files import (
    UnsafePath,
    read_private_json,
    write_private_json,
)
from tg_folder.domains.entities.errors import HINTS

LAST_CYCLE = "last_cycle.json"


@dataclass(frozen=True, slots=True)
class LastCycle:
    finished_at: int
    code: str | None  # None after a success
    failures: int  # in a row, up to this cycle
    ok_at: int | None
    flood_wait_s: int


def save_last_cycle(directory: Path, now: int, code: str | None, flood_wait_s: int) -> None:
    previous = load_last_cycle(directory)
    failures = 0 if code is None else 1 + (previous.failures if previous else 0)
    ok_at = now if code is None else (previous.ok_at if previous else None)
    cycle = LastCycle(now, code, failures, ok_at, flood_wait_s)
    write_private_json(directory / LAST_CYCLE, asdict(cycle))


def load_last_cycle(directory: Path) -> LastCycle | None:
    """None when no cycle has finished yet or the file is damaged: it only informs."""
    try:
        cycle = LastCycle(**read_private_json(directory / LAST_CYCLE))
    except OSError, UnsafePath, ValueError, TypeError:
        return None
    numbers = [cycle.finished_at, cycle.failures, cycle.flood_wait_s]
    if cycle.ok_at is not None:
        numbers.append(cycle.ok_at)
    known = cycle.code is None or (isinstance(cycle.code, str) and cycle.code in HINTS)
    return cycle if known and all(isinstance(number, int) for number in numbers) else None
