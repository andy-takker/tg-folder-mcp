"""What the collector and the index tell each other."""

from dataclasses import dataclass

MAX_HISTORY_DAYS = 3650  # only a sanity bound: the depth is a setting of each instance
BATCH = 100


@dataclass(frozen=True, slots=True)
class HistoryGap:
    lo_id: int
    hi_id: int


@dataclass(slots=True)
class Applied:
    """What one page or one exact answer changed."""

    stored: int = 0
    fresh: int = 0  # received messages that were not known before; they spend the cycle budget
    # Known messages missing from the returned range. They need an exact check, not a deletion.
    suspects: tuple[int, ...] = ()
    # The page proved something about the range, so asking for the next one makes sense.
    progressed: bool = False
