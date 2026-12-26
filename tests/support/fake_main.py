"""The real CLI with a synthetic Telegram source. Lives only in the test tree and test image.

TGF_FAKE_WORLD names a JSON file in the fixture format. It is re-read whenever it changes, so a
test can move the clock, go offline or edit the folder while the process runs.
"""

import json
import os
import sys
import time
from pathlib import Path

from tg_folder.domains.entities.profile import Profile
from tg_folder.domains.interfaces.source import ISource
from tg_folder.presentors.cli.app import main
from tg_folder.runtime import Runtime

from .world import FakeSource, World, load_world


class FileWorld:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.stamp = 0
        self.world = load_world(json.loads(path.read_text()))
        self.world.hook = lambda _name: self.refresh()
        self.refresh()

    def refresh(self) -> World:
        stamp = self.path.stat().st_mtime_ns
        if stamp != self.stamp:
            self.stamp = stamp
            data = json.loads(self.path.read_text())
            fresh = load_world(data)
            for name in [
                "now",
                "account",
                "folders",
                "chats",
                "messages",
                "offline",
                "auth_lost",
                "flood",
                "delay",
                "download_delay",
                "valid_ref",
            ]:
                setattr(self.world, name, getattr(fresh, name))
            if data.get("real_clock"):
                self.world.now = 0
        return self.world

    def clock(self) -> float:
        return self.refresh().now or time.time()


def run() -> int:
    fake = FileWorld(Path(os.environ["TGF_FAKE_WORLD"]))

    def open_source(profile: Profile) -> ISource:
        if not profile.profile_id.startswith("fake-"):
            raise SystemExit("the synthetic source refuses real profiles")
        return FakeSource(fake.world)

    if sys.argv[1:2] == ["bot"]:
        from .fake_bot_main import main as bot_main

        return bot_main()
    runtime = Runtime(
        open_source=open_source,
        clock=fake.clock,
        sync_interval=0.0,
        command=(sys.executable, "-m", "tests.support.fake_main"),
    )
    return main(sys.argv[1:], runtime)


if __name__ == "__main__":
    raise SystemExit(run())
