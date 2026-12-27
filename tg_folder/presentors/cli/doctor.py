"""Local diagnostics. Prints codes, numbers and states; never names, texts, IDs or secrets."""

import contextlib
import importlib.util
import sqlite3
from pathlib import Path
from typing import TYPE_CHECKING

from tg_folder.adapters.storage.private_files import (
    UnsafePath,
    check_private_dir,
    check_private_file,
)
from tg_folder.adapters.storage.profile import (
    CONFIG,
    LOCK,
    SECRET,
    load_profile,
    load_secret,
    lock_profile,
)
from tg_folder.domains.entities.errors import HINTS, ToolError
from tg_folder.domains.entities.profile import Profile

if TYPE_CHECKING:
    from tg_folder.adapters.index.last_cycle import LastCycle

_INDEX_HINTS = {
    "missing": "There is no index in this directory. Run sync, or demo for synthetic data.",
    "permissions": "The directory must have mode 0700, its files mode 0600, all owned by you.",
    "format": "Not an index of this version. Run purge, or choose another directory, then sync.",
    "unreadable": "The file is damaged or busy. Run sync; if that fails, run purge, then sync.",
    "clock": "The index was checked in the future. Correct the system clock, then run sync.",
    "suspended": "A loss of access could not be saved, so reading is closed. Run sync.",
    "syncing": "Some chats were never loaded. Run sync again and let it finish.",
}


class _Report:
    def __init__(self) -> None:
        self.failed = False

    def line(self, name: str, value: object) -> None:
        print(f"{name}: {value}")

    def problem(self, name: str, value: str) -> None:
        self.failed = True
        self.line(name, f"PROBLEM {value}")


def has_fts5() -> bool:
    try:
        with contextlib.closing(sqlite3.connect(":memory:")) as probe:
            probe.execute("CREATE VIRTUAL TABLE probe USING fts5(text)")
    except sqlite3.Error:
        return False
    return True


def _directory(report: _Report, name: str, path: Path) -> bool:
    try:
        check_private_dir(path)
    except UnsafePath as exc:
        report.problem(f"{name}.directory", str(exc).split(":")[0])
        return False
    report.line(f"{name}.directory", "ok")
    return True


def _check_profile(report: _Report, path: Path) -> Profile | None:
    if not _directory(report, "profile", path):
        return None
    for name in (CONFIG, SECRET):
        try:
            check_private_file(path / name)
            report.line(f"profile.{name}", "ok")
        except FileNotFoundError:
            report.problem(f"profile.{name}", "missing, run init in a terminal")
        except UnsafePath:
            report.problem(f"profile.{name}", "must be a regular file with mode 0600")
    if report.failed:
        return None
    try:
        profile = load_profile(path)
        load_secret(profile)
    except ToolError as exc:
        report.problem("profile.config", f"{exc.code}: {exc.hint}")
        return None
    report.line("profile.config", "ok")
    report.line("profile.session", _session_state(profile))
    if importlib.util.find_spec("telethon") is None:
        report.problem("profile.telethon", "missing, install the extra: telegram")
    else:
        report.line("profile.telethon", "ok")
    return profile


def _session_state(profile: Profile) -> str:
    if not (profile.path / LOCK).exists():
        return "free"
    try:
        with lock_profile(profile.path):
            return "free"
    except ToolError:
        return "in use by a running process"


def _check_index(report: _Report, path: Path, now: float, profile: Profile | None) -> None:
    from tg_folder.adapters.index.last_cycle import load_last_cycle
    from tg_folder.adapters.index.maintenance import diagnose, read_profile_id

    if has_fts5():
        report.line("index.fts5", "ok")
    else:
        report.problem("index.fts5", "this Python has SQLite without FTS5")
    if not _directory(report, "index", path):
        return
    facts = diagnose(path, now)
    problems = facts.pop("problems", [])
    for name, value in facts.items():
        report.line(f"index.{name}", value)
    if isinstance(problems, list):
        for code in problems:
            report.problem("index", f"{code}: {_INDEX_HINTS.get(code) or HINTS[code]}")
    if profile and read_profile_id(path) not in (None, profile.profile_id):
        report.problem("index.profile", "belongs to another profile")
    if cycle := load_last_cycle(path):
        _show_cycle(report, cycle, int(now))


def _show_cycle(report: _Report, cycle: LastCycle, now: int) -> None:
    if cycle.code is None:
        report.line("sync.last_result", "ok")
    else:
        report.problem("sync.last_result", f"{cycle.code}: {HINTS[cycle.code]}")
    report.line("sync.finished_ago_s", max(0, now - cycle.finished_at))
    report.line("sync.failures_in_a_row", cycle.failures)
    report.line("sync.last_ok_ago_s", "never" if cycle.ok_at is None else max(0, now - cycle.ok_at))
    report.line("sync.flood_wait_s", cycle.flood_wait_s)


def run_doctor(profile_dir: Path | None, index_dir: Path | None, now: float) -> int:
    report = _Report()
    profile = _check_profile(report, profile_dir) if profile_dir else None
    if index_dir:
        _check_index(report, index_dir, now, profile)
    report.line("result", "problems found" if report.failed else "ok")
    return int(report.failed)
