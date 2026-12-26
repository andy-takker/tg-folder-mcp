"""The real `tg-folder bot ...` commands against a local Bot API stub. Tests only.

    env = {**os.environ, "TGF_FAKE_BOT_API": stub.url}
    argv = [sys.executable, "-m", "tests.support.fake_bot_main",
            "bot", "run", "--state", str(state), "--socket", str(sock)]
    process = subprocess.Popen(argv, env=env, cwd=repo_root, stderr=subprocess.PIPE)

`bot: ready` on stderr means that the socket accepts requests. SIGTERM ends the process with
code 0. Prepare `state` with `tests.support.bot_api.pair(state, stub)`; the directory of the socket
must exist with mode 0700 and the path must stay under about 100 bytes.

TGF_FAKE_BOT_CLOCK optionally names a file with seconds to add to the wall clock. It is read on
every access, so a test can expire questions and answers in a running process.
"""

import argparse
import os
import time
from pathlib import Path

from tg_folder.presentors.cli import bot as command


def _clock() -> float:
    shift = os.environ.get("TGF_FAKE_BOT_CLOCK")
    return time.time() + (float(Path(shift).read_text() or 0) if shift else 0)


def main() -> int:
    url = os.environ["TGF_FAKE_BOT_API"]
    if not url.startswith("http://127.0.0.1:"):
        raise SystemExit("the fake bot talks only to a local stub")
    parser = argparse.ArgumentParser(prog="tg-folder")
    command.add_parser(parser.add_subparsers(dest="command", required=True))
    return command.run(parser.parse_args(), command.Environment(base_url=url, clock=_clock))


if __name__ == "__main__":
    raise SystemExit(main())
