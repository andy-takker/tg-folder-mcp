"""Plain records shared by both read modes."""

import re
from dataclasses import dataclass, field
from typing import Any, Literal

_PEER = re.compile(r"(user|chat|channel):([1-9][0-9]{0,18})")
MAX_ID = 2**63 - 1
GENERAL_TOPIC = 1


@dataclass(frozen=True, slots=True, order=True)
class Peer:
    kind: Literal["user", "chat", "channel"]
    id: int

    def __str__(self) -> str:
        return f"{self.kind}:{self.id}"

    @classmethod
    def parse(cls, value: str) -> Peer:
        match = _PEER.fullmatch(value)
        if not match or int(match[2]) > MAX_ID:
            raise ValueError("bad peer key")
        return cls(match[1], int(match[2]))  # type: ignore[arg-type]


@dataclass(frozen=True, slots=True)
class Folder:
    """A user-defined dialog filter as reported by Telegram."""

    id: int
    title: str
    pinned: tuple[Peer, ...] = ()
    include: tuple[Peer, ...] = ()
    exclude: tuple[Peer, ...] = ()
    # Names of dynamic rules, or ("format",) when the composition cannot be proven.
    unsupported: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class ChatInfo:
    peer: Peer
    title: str
    forum: bool = False
    noforwards: bool = False
    username: str | None = None


@dataclass(frozen=True, slots=True)
class ChatStatus:
    """What the operator sees about a chat, also when its messages are not read."""

    title: str | None = None
    problem: Literal["protected", "left", "closed", "incomplete", "no_access"] | None = None


@dataclass(frozen=True, slots=True)
class Variant:
    size: int
    mime: str | None
    locator: Any = field(repr=False, compare=False)  # adapter-private, never serialized


@dataclass(frozen=True, slots=True)
class RawMedia:
    kind: Literal["photo", "document"]
    fingerprint: str  # stable identity of the exact bytes; changes when the media is replaced
    variants: dict[str, Variant]  # "best" always present, "thumbnail" only when it exists
    name: str | None = None
    ephemeral: bool = False  # TTL or view-once


@dataclass(frozen=True, slots=True)
class RawMessage:
    """What a source returns, before any access policy is applied."""

    peer: Peer
    id: int
    date: int
    text: str = ""
    author: str | None = None
    edited_at: int | None = None
    # None outside forums. 0 in a forum means the topic could not be determined.
    topic_id: int | None = None
    reply_to: int | None = None
    reply_to_peer: Peer | None = None
    noforwards: bool = False
    ttl: bool = False
    forwarded: bool = False
    service: bool = False
    media: RawMedia | None = None


@dataclass(frozen=True, slots=True)
class Message:
    """A message that passed the access policy."""

    peer: Peer
    id: int
    date: int
    text: str
    author: str | None = None
    edited_at: int | None = None
    topic_id: int | None = None
    reply_to: int | None = None
    media: RawMedia | None = None


@dataclass(frozen=True, slots=True)
class Gap:
    peer: Peer
    reason: str
    # Data is confirmed only from this moment on; None when nothing is known.
    since: int | None = None


@dataclass(slots=True)
class PeerSlice:
    """Newest-first messages of one chat."""

    peer: Peer
    messages: list[Message]
    as_of: int | None
    gaps: list[Gap] = field(default_factory=list)
    info: ChatInfo | None = None
