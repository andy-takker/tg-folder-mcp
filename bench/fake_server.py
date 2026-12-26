"""The real CLI for the benchmark, with synthetic Telegram and a local Bot API stub.

Environment: TGF_BENCH_WORLD (fixture-format JSON), TGF_BENCH_CALLS (one line is appended for
every request to the fake source), TGF_BENCH_BOT_API (base URL of the stub, `bot` only).
"""

import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parents[1]))


def load_fake_world():
    from tests.support.world import load_world

    return load_world(json.loads(Path(os.environ["TGF_BENCH_WORLD"]).read_bytes()))


def run(argv: list[str]) -> int:
    if argv[0] == "bot":
        from tg_folder.presentors.cli import bot as command
        from tg_folder.presentors.cli.app import build_parser

        environment = command.Environment(base_url=os.environ["TGF_BENCH_BOT_API"])
        return command.run(build_parser().parse_args(argv), environment)

    from tg_folder.presentors.cli.app import main
    from tg_folder.runtime import Runtime

    def open_source(profile):
        from tests.support.world import FakeSource

        if not profile.profile_id.startswith("fake-"):
            raise SystemExit("the synthetic source refuses real profiles")
        world = load_fake_world()
        calls = Path(os.environ["TGF_BENCH_CALLS"]).open("a", buffering=1)  # noqa: SIM115

        def record(name: str) -> None:
            calls.write(name + "\n")

        world.hook = record
        return FakeSource(world)

    # Requests are counted and timed without the pause that `sync` makes between them.
    return main(argv, Runtime(open_source=open_source, sync_interval=0.0))


if __name__ == "__main__":
    raise SystemExit(run(sys.argv[1:]))
