"""Logs of the long-running commands `start`, `sync` and `bot run`: one event per line on stderr.

Only codes, counts and intervals belong here. The standard `logging` is not connected on purpose:
libraries may log chat content or a token.
"""

import os
import sys
from typing import Any

import structlog

from tg_folder.domains.entities.errors import ToolError
from tg_folder.runtime import SUPERVISED

LOG_FORMAT = "TG_FOLDER_LOG"  # `start` passes its setting on; containers set it themselves
FORMATS = ("console", "json")


def configure(component: str, form: str | None = None, instance: str | None = None) -> None:
    form = form or os.environ.get(LOG_FORMAT) or FORMATS[0]
    if form not in FORMATS:
        raise ToolError("invalid_argument", f"{LOG_FORMAT} must be {' or '.join(FORMATS)}.")
    as_json = form == "json"
    renderer: Any = structlog.processors.JSONRenderer()
    if not as_json:
        renderer = structlog.dev.ConsoleRenderer(
            colors=sys.stderr.isatty(),
            pad_event_to=0,
            sort_keys=False,
            exception_formatter=structlog.dev.plain_traceback,
        )
    # Not a context variable: `fail` also runs after the event loop is gone.
    context = {"component": component}
    if name := instance or os.environ.get(SUPERVISED):
        context["instance"] = name
    structlog.configure(
        processors=[
            lambda _logger, _method, event: {**context, **event},
            structlog.processors.add_log_level,
            # A person reads local time, a log collector needs an unambiguous one.
            structlog.processors.TimeStamper(fmt="iso" if as_json else "%F %T", utc=as_json),
            renderer,
        ],
        logger_factory=structlog.PrintLoggerFactory(sys.stderr),
    )


def fail(code: str, hint: str) -> None:
    """The reason why a command ends: an event of a long-running one, else a plain line."""
    if structlog.is_configured():
        structlog.get_logger().error("failed", code=code, hint=hint)
    else:
        print(f"error: {code}: {hint}", file=sys.stderr)
