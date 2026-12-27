import logging
import os
import re
import stat
import subprocess
import sys
import warnings
from pathlib import Path
from typing import Any

import pytest

from tests.support.world import FakeSource, load_world
from tg_folder.adapters.storage.profile import lock_profile, save_profile
from tg_folder.domains.entities.download import Limits
from tg_folder.domains.entities.errors import ToolError
from tg_folder.domains.entities.profile import Profile, Secret
from tg_folder.domains.use_cases import transfer_files as transfer
from tg_folder.presentors.cli import app as cli
from tg_folder.presentors.cli import doctor
from tg_folder.runtime import Runtime

ROOT = Path(__file__).parents[3]
API_HASH = "SECRET-api-hash"


@pytest.fixture(autouse=True)
def keep_umask() -> Any:
    before = os.umask(0o022)
    yield
    os.umask(before)


@pytest.fixture
def profile(tmp_path: Path) -> Profile:
    path = tmp_path / "private"
    path.mkdir(mode=0o700)
    made = Profile(path, "fake-profile-id", 9001, 7)
    save_profile(made, Secret(12345, API_HASH, "SECRET-session"))
    return made


def usage_error(argv: list[str], capsys: pytest.CaptureFixture[str]) -> str:
    with pytest.raises(SystemExit) as caught:
        cli.main(argv)
    assert caught.value.code == 2
    out, err = capsys.readouterr()
    assert out == ""
    return err


@pytest.mark.parametrize(
    ("line", "reason"),
    [
        ("serve --mode live", "needs --profile"),
        ("serve --mode indexed", "needs --index"),
        ("serve --mode live --profile p --index i", "--index does not work"),
        ("serve --mode live --profile p --transfer-socket s", "--transfer-socket does not work"),
        ("serve --mode indexed --index i --profile p", "--profile does not work"),
        ("serve --mode indexed --index i --downloads d", "--downloads does not work"),
        ("serve --mode indexed --index i --bot-label x", "--bot-label needs --bot-socket"),
        ("serve --mode live --profile p --downloads p/files", "separate directories"),
        ("serve --index i", "needs NAME or --mode"),
        ("serve work --index i", "NAME replaces"),
        ("doctor work --index i", "doctor needs either"),
        ("doctor", "doctor needs"),
        ("sync --profile p --index p", "separate directories"),
        ("sync --profile p --index i --downloads d --watch 5", "only together"),
        ("sync --profile p --index i --downloads d --transfer-socket s", "needs --watch"),
        ("sync --profile p --index i --quota-bytes 5", "need --downloads"),
        ("serve --mode live --profile p --max-file-bytes 5", "need --downloads"),
        ("serve --mode indexed --index i --reserve-bytes 5", "need --downloads"),
        ("sync --profile p --index i --retention-days 3651", "check --retention-days"),
        ("sync --profile p --index i --retention-days 0", "check --retention-days"),
        ("sync --profile p --index i --watch 0", "check --watch"),
        ("sync --prof p --index i", "required: --profile"),
    ],
)
def test_bad_combinations(line: str, reason: str, capsys: pytest.CaptureFixture[str]) -> None:
    assert reason in usage_error(line.split(), capsys)


@pytest.mark.parametrize(
    "line",
    [
        "init --profile p --api-hash SECRET",
        "init --profile p SECRET",
        "SECRET",
        "serve --mode SECRET",
        "sync --profile p --index i --watch SECRET",
        "serve --mode indexed --index i --token=SECRET",
        "bot run --token SECRET",
    ],
)
def test_rejected_values_are_not_echoed(line: str, capsys: pytest.CaptureFixture[str]) -> None:
    assert "SECRET" not in usage_error(line.split(), capsys)


def test_documented_commands_parse() -> None:
    parser = cli.build_parser()
    for line in [
        "init --profile p --force",
        "doctor --profile p --index i",
        "demo --index i",
        "serve --mode live --profile p --downloads d --bot-socket b --bot-label x",
        "serve --mode live --profile p --downloads d --max-file-bytes 1 --quota-bytes 2",
        "serve --mode indexed --index i --transfer-socket s --bot-socket b",
        "sync --profile p --index i",
        "sync --profile p --index i --watch 300 --downloads d --transfer-socket s"
        " --max-file-bytes 1 --quota-bytes 2 --reserve-bytes 0",
        "purge --index i --yes",
        "bot run --state s --socket b",
    ]:
        cli.check_args(parser, parser.parse_args(line.split()))
    args = parser.parse_args(["sync", "--profile", "p", "--index", "i"])
    assert (args.retention_days, args.watch) == (14, None)


@pytest.fixture
def quiet() -> Any:
    """`serve` silences logging and warnings for the rest of the process."""
    with warnings.catch_warnings():
        yield
    logging.disable(logging.NOTSET)


@pytest.mark.parametrize(
    "command", ["serve --mode live", "sync --index {0}/index --watch 60 --transfer-socket {0}/s"]
)
def test_limits_reach_the_file_manager(
    command: str, profile: Profile, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, quiet: None
) -> None:
    seen: list[Limits] = []

    def manager(*_: object, limits: Limits, **__: object) -> Any:
        seen.append(limits)
        raise ToolError("io_error")

    monkeypatch.setattr(transfer, "TransferManager", manager)
    paths = ["--profile", str(profile.path), "--downloads", str(tmp_path / "files")]
    flags = ["--max-file-bytes", "5", "--quota-bytes", "6", "--reserve-bytes", "0"]
    world = load_world()
    runtime = Runtime(open_source=lambda _: FakeSource(world), clock=world.clock)
    assert cli.main([*command.format(tmp_path).split(), *paths, *flags], runtime) == 1
    assert seen == [Limits(max_file=5, quota=6, reserve=0)]


def test_documented_file_limits() -> None:
    gib = 1024**3
    assert Limits() == Limits(4 * gib, 8 * gib, gib // 2)


def test_serve_silences_libraries(
    profile: Profile,
    quiet: None,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    def open_source(_: Profile) -> Any:
        logging.getLogger("telethon").critical("SECRET")
        warnings.warn("SECRET", stacklevel=1)
        raise ToolError("auth_required")

    argv = ["serve", "--mode", "live", "--profile", str(profile.path)]
    assert cli.main(argv, Runtime(open_source=open_source)) == 1
    out, err = capsys.readouterr()
    assert out == "" and "SECRET" not in err and err.count("\n") == 1
    assert caplog.records == []


def test_second_owner_of_a_session_is_refused(
    profile: Profile, capsys: pytest.CaptureFixture[str]
) -> None:
    def open_source(_: Profile) -> Any:
        raise AssertionError("the busy session must not be opened")

    argv = ["serve", "--mode", "live", "--profile", str(profile.path)]
    with lock_profile(profile.path):
        assert cli.main(argv, Runtime(open_source=open_source)) == 1
    out, err = capsys.readouterr()
    assert out == "" and err.startswith("error: session_busy: ") and err.count("\n") == 1


def serve_with(profile: Profile, problem: Exception) -> int:
    def open_source(_: Profile) -> Any:
        raise problem

    argv = ["serve", "--mode", "live", "--profile", str(profile.path)]
    return cli.main(argv, Runtime(open_source=open_source))


def test_missing_extra_is_one_line(profile: Profile, capsys: pytest.CaptureFixture[str]) -> None:
    missing = ModuleNotFoundError("No module named 'telethon'", name="telethon.sessions")
    assert serve_with(profile, missing) == 1
    out, err = capsys.readouterr()
    assert (
        out == "" and err == "error: missing_extra: Install the extra: uv sync --extra telegram\n"
    )


@pytest.mark.parametrize(
    "problem", [RuntimeError("SECRET"), OSError("SECRET"), OSError(13, "SECRET", "/x/SECRET")]
)
def test_unexpected_failures_hide_details(
    profile: Profile, problem: Exception, capsys: pytest.CaptureFixture[str]
) -> None:
    assert serve_with(profile, problem) == 1
    out, err = capsys.readouterr()
    assert out == "" and "SECRET" not in err and err.startswith("error: ")
    with lock_profile(profile.path):
        pass  # released on failure


def test_unsafe_profile_directory(profile: Profile, capsys: pytest.CaptureFixture[str]) -> None:
    profile.path.chmod(0o755)
    assert serve_with(profile, AssertionError()) == 1
    err = capsys.readouterr().err
    assert err == "error: unsafe_path: directory must have mode 0700\n"


def test_umask_is_restricted_before_any_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def command(*_: object) -> int:
        (tmp_path / "file").write_text("x")
        return 0

    monkeypatch.setitem(cli.COMMANDS, "doctor", command)
    assert cli.main(["doctor", "--index", "i"]) == 0
    assert stat.S_IMODE((tmp_path / "file").stat().st_mode) == 0o600


@pytest.mark.parametrize(
    ("typed", "flags", "deleted"),
    [("purge\n", [], True), ("y\n", [], False), ("", [], False), ("", ["--yes"], True)],
)
def test_purge_needs_a_typed_confirmation(
    typed: str,
    flags: list[str],
    deleted: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import io

    from tg_folder.adapters.index import maintenance as index

    purged: list[Path] = []
    monkeypatch.setattr(index, "purge", purged.append)
    monkeypatch.setattr(sys, "stdin", io.StringIO(typed))
    status = cli.main(["purge", "--index", str(tmp_path), *flags])
    assert (status == 0) is deleted and purged == ([tmp_path] if deleted else [])


def test_doctor_reports_without_private_values(
    profile: Profile, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    argv = ["doctor", "--profile", str(profile.path)]
    assert cli.main(argv) == 0
    with lock_profile(profile.path):
        assert cli.main(argv) == 0
    out = capsys.readouterr().out
    assert "in use by a running process" in out and out.endswith("result: ok\n")
    for private in ("SECRET", "9001", "12345", "fake-profile-id", str(tmp_path)):
        assert private not in out


def test_doctor_finds_profile_problems(
    profile: Profile, capsys: pytest.CaptureFixture[str]
) -> None:
    argv = ["doctor", "--profile", str(profile.path)]
    (profile.path / "secret.json").chmod(0o644)
    assert cli.main(argv) == 1
    assert "profile.secret.json: PROBLEM" in capsys.readouterr().out
    (profile.path / "secret.json").unlink()
    assert cli.main(argv) == 1
    assert "missing, run init" in capsys.readouterr().out
    profile.path.chmod(0o755)
    assert cli.main(argv) == 1


def test_doctor_reports_index_state(
    profile: Profile,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from tg_folder.adapters.index import maintenance as index

    path = tmp_path / "index"
    path.mkdir(mode=0o700)
    facts: dict[str, object] = {"writer_active": True, "data_age_s": 12, "problems": []}
    monkeypatch.setattr(index, "diagnose", lambda *_: dict(facts))
    monkeypatch.setattr(index, "read_profile_id", lambda *_: profile.profile_id)
    argv = ["doctor", "--index", str(path), "--profile", str(profile.path)]
    assert cli.main(argv) == 0
    out = capsys.readouterr().out
    assert "index.fts5: ok" in out and "index.data_age_s: 12" in out

    facts["problems"] = ["index_expired"]
    assert cli.main(argv) == 1
    assert "PROBLEM index_expired" in capsys.readouterr().out
    codes = "missing permissions format unreadable clock syncing scope_unverified auth_required"
    for code in codes.split():
        facts["problems"] = [code]
        assert cli.main(argv) == 1
        assert re.search(rf"PROBLEM {code}: \S+ .+", capsys.readouterr().out)

    facts["problems"] = []
    monkeypatch.setattr(index, "read_profile_id", lambda *_: "another")
    assert cli.main(argv) == 1
    out = capsys.readouterr().out
    assert "belongs to another profile" in out and "another\n" not in out

    monkeypatch.setattr(index, "read_profile_id", lambda *_: None)
    monkeypatch.setattr(doctor, "has_fts5", lambda: False)
    assert cli.main(argv) == 1


def test_errors_with_a_code_reach_stderr(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def command(*_: object) -> int:
        raise ToolError("index_unavailable")

    monkeypatch.setitem(cli.COMMANDS, "doctor", command)
    assert cli.main(["doctor", "--index", "i"]) == 1
    assert re.fullmatch(r"error: index_unavailable: .+\n", capsys.readouterr().err)


def test_reader_never_imports_telethon(tmp_path: Path) -> None:
    code = (
        "import sys, tg_folder.presentors.cli.app, tg_folder.presentors.mcp.app\n"
        "import tg_folder.adapters.index.maintenance, tg_folder.presentors.cli.doctor\n"
        "print(sorted({'telethon', 'cryptg', 'tg_folder.adapters.telegram.source',"
        " 'tg_folder.adapters.bot_api'}"
        " & sys.modules.keys()))"
    )
    done = subprocess.run(
        [sys.executable, "-c", code], cwd=tmp_path, capture_output=True, text=True, check=True
    )
    assert done.stdout == "[]\n"


def test_module_entry_point(tmp_path: Path) -> None:
    done = subprocess.run(
        [sys.executable, "-m", "tg_folder", "--help"], cwd=tmp_path, capture_output=True, text=True
    )
    assert done.returncode == 0 and "serve" in done.stdout and "bot" in done.stdout
