"""The four read tools. Semantics are identical for `live` and `indexed`."""

import base64
import hashlib
import json
import math
import re
from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from tg_folder.domains.entities.arguments import ChatsArgs, ContextArgs, RecentArgs, SearchArgs
from tg_folder.domains.entities.errors import ToolError
from tg_folder.domains.entities.index import MAX_HISTORY_DAYS
from tg_folder.domains.entities.telegram import (
    GENERAL_TOPIC,
    ChatInfo,
    Gap,
    Message,
    Peer,
    PeerSlice,
)
from tg_folder.domains.interfaces.backend import IBackend, IView
from tg_folder.domains.services.policy import MAX_TITLE, Scope, attachment_view, clean_label
from tg_folder.domains.services.text_query import Query, excerpt

GROUP = 8
DAY = 86_400
MAX_WINDOW = MAX_HISTORY_DAYS * DAY
RECENT_WINDOW = DAY
SEARCH_WINDOW = 14 * DAY
MAX_TIME = 253_402_300_799  # 9999-12-31, the last moment RFC 3339 can express
EXCERPT = 240
CONTEXT_TEXT = 1200
MAX_RESULT = 24 * 1024
ENVELOPE = 512  # everything in the serialized CallToolResult except the text itself

_USERNAME = re.compile(r"[A-Za-z][A-Za-z0-9_]{3,31}", re.ASCII)
_HEX16 = re.compile(r"[0-9a-f]{16}", re.ASCII)

type Fetch = Callable[[IView, tuple[Peer, ...], int, int, int], Awaitable[list[PeerSlice]]]
type Rank = Callable[[list[PeerSlice]], list[Message]]


def rfc3339(value: int) -> str:
    return datetime.fromtimestamp(value, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


# Every value starts a new line, because clients such as OMP cut long lines of a tool result.
_LINES = json.JSONEncoder(ensure_ascii=False, separators=(",\n", ":"))
_COMPACT = json.JSONEncoder(ensure_ascii=False, separators=(",", ":"))


def dump(value: Any) -> str:
    """The JSON text of a tool result."""
    return _LINES.encode(value)


def fits(text: str) -> bool:
    """The text is escaped once more inside CallToolResult."""
    return len(_COMPACT.encode(text).encode()) + ENVELOPE <= MAX_RESULT


def _fit(build: Callable[[int], dict[str, Any]], count: int) -> str:
    """Serialize the longest prefix of `count` prioritized entries that fits the budget."""
    best = dump(build(count))
    if fits(best):
        return best
    best, low, high = dump(build(0)), 0, count
    while high - low > 1:
        middle = (low + high) // 2
        text = dump(build(middle))
        if fits(text):
            best, low = text, middle
        else:
            high = middle
    return best


def _fingerprint(*parts: object) -> str:
    return hashlib.sha256(_COMPACT.encode(parts).encode()).hexdigest()[:16]


@dataclass(frozen=True, slots=True)
class _Cursor:
    """A position only. Rights, scope and window are verified again on every call."""

    position: int
    since: int
    until: int
    request: str
    scope: str

    def encode(self) -> str:
        fields = [1, self.position, self.since, self.until, self.request, self.scope]
        return base64.urlsafe_b64encode(_COMPACT.encode(fields).encode()).rstrip(b"=").decode()

    @classmethod
    def decode(cls, value: str, request: str) -> _Cursor:
        try:
            raw = base64.b64decode(value + "=" * (-len(value) % 4), altchars=b"-_", validate=True)
            version, position, since, until, given, scope = json.loads(raw)
            if (
                version != 1
                or any(type(number) is not int for number in (version, position, since, until))
                or not _HEX16.fullmatch(scope)
            ):
                raise ValueError
            cursor = cls(position, since, until, given, scope)
            # Only the exact form produced by `encode` is accepted.
            if cursor.encode() != value:
                raise ValueError
        except ValueError, TypeError, RecursionError:
            raise ToolError("invalid_argument", "Check: cursor.") from None
        if given != request:
            raise ToolError(
                "invalid_argument", "Repeat the arguments of the first call together with cursor."
            )
        return cursor

    def start(self, scope: Scope, total: int, step: int) -> int:
        if self.scope != scope.digest:
            raise ToolError("scope_changed")
        if not 0 < self.position < total or self.position % step:
            raise ToolError("invalid_argument", "Check: cursor.")
        return self.position


def _check_window(since: int, until: int) -> None:
    if not 0 <= since < until <= MAX_TIME:
        raise ToolError("invalid_argument", "since must be earlier than until.")
    if until - since > MAX_WINDOW:
        raise ToolError("invalid_argument", f"The window is limited to {MAX_HISTORY_DAYS} days.")


def _is_clipped(since: int, until: int, lower: int) -> bool:
    """Whether the backend holds noticeably less than the window asks for.

    The retention boundary moves on while a client follows cursors with a fixed window, so a
    difference that is small both in seconds and relative to the window is not reported.
    """
    return lower >= until or lower - since > min(300, (until - since) // 1000)


def _oldest(slices: Iterable[PeerSlice]) -> int | None:
    """The oldest load time, or None when some chat that was read has none."""
    times = [part.as_of for part in slices if _was_read(part)]
    known = [time for time in times if time is not None]
    return min(known) if known and len(known) == len(times) else None


def _was_read(part: PeerSlice) -> bool:
    """An unread chat has neither. No time: never loaded. No info: an empty answer."""
    return part.as_of is not None or part.info is not None


def _newest_first(message: Message) -> tuple[int, Peer, int]:
    return -message.date, message.peer, -message.id


def _rank_recent(slices: list[PeerSlice]) -> list[Message]:
    """The newest message of every active chat, then everything else."""
    heads, rest = [], []
    for part in slices:
        ordered = sorted(part.messages, key=_newest_first)
        heads += ordered[:1]
        rest += ordered[1:]
    return sorted(heads, key=_newest_first) + sorted(rest, key=_newest_first)


def _title(peer: Peer, info: ChatInfo | None) -> str:
    return (clean_label(info.title, MAX_TITLE) if info else None) or str(peer)


def _link(message: Message, info: ChatInfo | None) -> str | None:
    if message.peer.kind != "channel":
        return None
    name = info.username if info else None
    base = name if name and _USERNAME.fullmatch(name) else f"c/{message.peer.id}"
    topic = message.topic_id
    thread = f"{topic}/" if topic and topic != GENERAL_TOPIC else ""
    return f"https://t.me/{base}/{thread}{message.id}"


def _item(
    message: Message, info: ChatInfo | None, limit: int, query: Query | None = None
) -> dict[str, Any]:
    text, truncated = excerpt(message.text, limit, query.find(message.text) if query else None)
    item: dict[str, Any] = {
        "chat": str(message.peer),
        "message_id": str(message.id),
        "date": rfc3339(message.date),
        "text": text,
        "truncated": truncated,
    }
    if message.author:
        item["author"] = message.author
    if message.edited_at is not None:
        item["edited_at"] = rfc3339(message.edited_at)
    # 0 marks a forum message whose topic could not be determined.
    if message.topic_id:
        item["topic_id"] = str(message.topic_id)
    if message.reply_to:
        item["reply_to"] = str(message.reply_to)
    if link := _link(message, info):
        item["link"] = link
    if message.media is not None:
        item["attachment"] = attachment_view(message.media)
    return item


def _gaps(gaps: Iterable[Gap]) -> list[dict[str, str]]:
    return [
        {"chat": str(gap.peer), "reason": gap.reason}
        | ({"since": rfc3339(gap.since)} if gap.since is not None else {})
        for gap in gaps
    ]


def _merge_hidden(gaps: list[Gap], hidden: list[Message], until: int) -> list[Gap]:
    """One `limit` gap per chat. With `until` set to its `since` nothing hidden is lost.

    `since` is left out when that would repeat the same window: one second holds too many messages.
    """
    since = {gap.peer: gap.since for gap in gaps if gap.reason == "limit"}
    for message in hidden:
        since[message.peer] = max(since.get(message.peer) or 0, message.date + 1)
    others = [gap for gap in gaps if gap.reason != "limit"]
    limits = [
        Gap(peer, "limit", moment if moment is not None and moment < until else None)
        for peer, moment in since.items()
    ]
    return sorted(others + limits, key=lambda gap: gap.peer)


class ReadTools:
    """Every method returns the JSON text of a successful result, already within the budget."""

    def __init__(self, backend: IBackend, clock: Callable[[], float]) -> None:
        self._backend = backend
        self._clock = clock

    async def chats(self, args: ChatsArgs) -> str:
        request = _fingerprint("chats")
        cursor = _Cursor.decode(args.cursor, request) if args.cursor else None
        async with self._backend.view() as view:
            scope = view.scope
            total = len(scope.peers)
            start = cursor.start(scope, total, 1) if cursor else 0
            page = scope.peers[start : start + args.limit]
            infos = await view.titles(page) if page else {}
            state = await self._stored_state(view, page)
            await self._confirm(view, scope)

            def build(size: int) -> dict[str, Any]:
                seen, end = page[:size], start + size
                gaps = []
                for peer in seen:
                    known = [gap for gap in state[peer].gaps if gap.reason != "limit"]
                    if peer not in infos and not known:
                        known = [Gap(peer, "chat_unavailable")]
                    gaps += known
                reasons = [gap.reason for gap in gaps]
                if size < len(page):
                    reasons.append("budget")
                following = None
                if end < total:
                    reasons.append("more_chats")
                    following = _Cursor(end, 0, 0, request, scope.digest).encode()
                items = [
                    {"chat": str(peer), "title": _title(peer, infos[peer])}
                    for peer in seen
                    if peer in infos
                ]
                return {
                    **self._head(view, _oldest(state[p] for p in seen), reasons, following),
                    "coverage": {
                        "chats_scanned": len(items),
                        "chats_available": total,
                        "gaps": _gaps(gaps),
                    },
                    "items": items,
                }

            return _fit(build, len(page))

    async def _stored_state(self, view: IView, peers: tuple[Peer, ...]) -> dict[Peer, PeerSlice]:
        """Load time and gaps of each chat, without its messages.

        Only a backend with its own store knows them; asking Telegram would cost a request per
        chat, and there the titles are as fresh as the folder check.
        """
        if view.history_start is None or not peers:
            return {peer: PeerSlice(peer, [], view.checked_at) for peer in peers}
        slices = await view.recent(peers, view.history_start, self._now(view), 1)
        return {part.peer: part for part in slices}

    async def recent(self, args: RecentArgs) -> str:
        async def fetch(
            view: IView, peers: tuple[Peer, ...], since: int, until: int, limit: int
        ) -> list[PeerSlice]:
            return await view.recent(peers, since, until, limit)

        return await self._group(args, RECENT_WINDOW, None, fetch, _rank_recent)

    async def search(self, args: SearchArgs) -> str:
        query = Query.parse(args.query)
        if args.until is not None:
            # Only a pure date order lets a client walk back by moving `until`.
            query = query.by_date()

        async def fetch(
            view: IView, peers: tuple[Peer, ...], since: int, until: int, limit: int
        ) -> list[PeerSlice]:
            return await view.search(peers, query, since, until, limit)

        def rank(slices: list[PeerSlice]) -> list[Message]:
            found = [message for part in slices for message in part.messages]
            return sorted(found, key=lambda m: (not query.exact(m.text), _newest_first(m)))

        return await self._group(args, SEARCH_WINDOW, query, fetch, rank)

    async def context(self, args: ContextArgs) -> str:
        async with self._backend.view() as view:
            scope = view.scope
            if args.chat not in scope:
                raise ToolError("not_available")
            found = await view.context(args.chat, args.message_id, args.before, args.after)
            await self._confirm(view, scope)
            # The anchor first, then neighbours from the nearest to the farthest.
            neighbours = [
                *enumerate(found.newer[: args.after]),
                *enumerate(found.older[: args.before]),
            ]
            neighbours.sort(key=lambda pair: pair[0])
            ranked = [found.anchor, *(message for _, message in neighbours)]
            items = {message.id: _item(message, found.info, CONTEXT_TEXT) for message in ranked}

            def build(size: int) -> dict[str, Any]:
                reasons = [gap.reason for gap in found.gaps]
                if size < len(ranked):
                    reasons.append("budget")
                kept = sorted(ranked[:size], key=lambda message: (message.date, message.id))
                return {
                    **self._head(view, found.as_of, reasons, None),
                    "chats": {str(args.chat): _title(args.chat, found.info)},
                    "items": [items[message.id] for message in kept],
                }

            return _fit(build, len(ranked))

    async def _group(
        self,
        args: RecentArgs | SearchArgs,
        default_window: int,
        query: Query | None,
        fetch: Fetch,
        rank: Rank,
    ) -> str:
        chosen = sorted(args.chats) if args.chats else None
        request = _fingerprint(
            "search" if query else "recent",
            query.text if query else None,
            [str(peer) for peer in chosen] if chosen else None,
            args.since,
            args.until,
        )
        cursor = _Cursor.decode(args.cursor, request) if args.cursor else None
        async with self._backend.view() as view:
            if cursor:
                since, until = cursor.since, cursor.until
            else:
                until = self._now(view) if args.until is None else args.until
                since = until - default_window if args.since is None else args.since
            _check_window(since, until)
            scope = view.scope
            if chosen and any(peer not in scope for peer in chosen):
                raise ToolError("not_available")
            peers = tuple(chosen) if chosen else scope.peers
            start = cursor.start(scope, len(peers), GROUP) if cursor else 0
            group = peers[start : start + GROUP]

            history = view.history_start
            lower = since if history is None else min(max(since, history), until)
            slices: list[PeerSlice] = []
            if group and lower < until:
                slices = await fetch(view, group, lower, until, args.limit)
            ranked = rank(slices)
            shown = ranked[: args.limit]
            infos = await self._infos(view, slices, shown)
            await self._confirm(view, scope)

            items = [_item(message, infos.get(message.peer), EXCERPT, query) for message in shown]
            gaps = [gap for part in slices for gap in part.gaps]
            following = None
            if start + GROUP < len(peers):
                following = _Cursor(start + GROUP, since, until, request, scope.digest).encode()

            def build(size: int) -> dict[str, Any]:
                all_gaps = _merge_hidden(gaps, ranked[size:], until)
                reasons = [gap.reason for gap in all_gaps]
                if _is_clipped(since, until, lower):
                    reasons.append("history_gap")
                if size < len(shown):
                    reasons.append("budget")
                if following:
                    reasons.append("more_chats")
                return {
                    **self._head(view, _oldest(slices), reasons, following),
                    **({"engine": self._backend.engine} if query else {}),
                    "coverage": {
                        "chats_scanned": sum(part.as_of is not None for part in slices),
                        "chats_available": len(scope.peers),
                        "since": rfc3339(lower),
                        "until": rfc3339(until),
                        "gaps": _gaps(all_gaps),
                    },
                    "chats": {
                        str(peer): _title(peer, infos.get(peer))
                        for peer in sorted({message.peer for message in shown[:size]})
                    },
                    "items": items[:size],
                }

            return _fit(build, len(shown))

    def _now(self, view: IView) -> int:
        # Synthetic data does not age: its clock stopped when it was created.
        return view.checked_at if self._backend.synthetic else math.ceil(self._clock())

    @staticmethod
    async def _infos(
        view: IView, slices: list[PeerSlice], shown: Sequence[Message]
    ) -> dict[Peer, ChatInfo]:
        infos = {part.peer: part.info for part in slices if part.info is not None}
        missing = tuple(sorted({message.peer for message in shown} - infos.keys()))
        return infos | (await view.titles(missing)) if missing else infos

    @staticmethod
    async def _confirm(view: IView, scope: Scope) -> None:
        await view.confirm()
        if view.scope.digest != scope.digest:
            raise ToolError("scope_changed")

    def _head(
        self, view: IView, as_of: int | None, reasons: list[str], cursor: str | None
    ) -> dict[str, Any]:
        return {
            "mode": self._backend.mode,
            **({"synthetic": True} if self._backend.synthetic else {}),
            "checked_at": rfc3339(view.checked_at),
            "data_as_of": None if as_of is None else rfc3339(as_of),
            "partial": bool(reasons),
            "reasons": list(dict.fromkeys(reasons)),
            "next_cursor": cursor,
        }
