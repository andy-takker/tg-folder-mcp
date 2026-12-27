"""The outcome of the last cycle, which `doctor` shows."""

from pathlib import Path

import pytest

from tg_folder.adapters.index.last_cycle import LAST_CYCLE, load_last_cycle, save_last_cycle
from tg_folder.presentors.cli.app import main


def test_failures_are_counted_until_a_success(tmp_path: Path) -> None:
    tmp_path.chmod(0o700)
    assert load_last_cycle(tmp_path) is None
    for now, code in ((100, None), (200, "network"), (300, "rate_limited")):
        save_last_cycle(tmp_path, now, code, 25)
    cycle = load_last_cycle(tmp_path)
    assert cycle is not None and cycle.code == "rate_limited"
    assert (cycle.failures, cycle.ok_at, cycle.finished_at) == (2, 100, 300)
    save_last_cycle(tmp_path, 400, None, 0)
    cycle = load_last_cycle(tmp_path)
    assert cycle is not None and (cycle.code, cycle.failures, cycle.ok_at) == (None, 0, 400)


WHOLE = b'{"finished_at": 1, "code": %s, "failures": 1, "ok_at": %s, "flood_wait_s": 0}'


@pytest.mark.parametrize(
    "data",
    [
        b"",
        b"[]",
        b"{}",
        b"\xff",
        b'{"finished_at": 1}',
        WHOLE % (b"[]", b"1"),
        WHOLE % (b"null", b'""'),
        WHOLE % (b'"unknown"', b"1"),
    ],
)
def test_a_damaged_file_only_loses_the_report(tmp_path: Path, data: bytes) -> None:
    tmp_path.chmod(0o700)
    save_last_cycle(tmp_path, 100, None, 0)
    (tmp_path / LAST_CYCLE).write_bytes(data)
    assert load_last_cycle(tmp_path) is None
    save_last_cycle(tmp_path, 200, "network", 0)
    assert load_last_cycle(tmp_path) is not None


def test_doctor_shows_it_and_purge_removes_it(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    index = tmp_path / "index"
    assert main(["demo", "--index", str(index)]) == 0
    save_last_cycle(index, 100, None, 25)
    main(["doctor", "--index", str(index)])
    out = capsys.readouterr().out
    assert "sync.last_result: ok" in out and "sync.flood_wait_s: 25" in out
    save_last_cycle(index, 200, "network", 0)
    assert main(["doctor", "--index", str(index)]) == 1
    out = capsys.readouterr().out
    assert "sync.last_result: PROBLEM network" in out and "sync.failures_in_a_row: 1" in out
    assert main(["purge", "--index", str(index), "--yes"]) == 0
    assert not index.exists()
