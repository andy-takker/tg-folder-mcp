"""Attachments on request, handled next to the owner of the Telegram session.

One background download at a time. A job ends as `complete`, `failed` or `cancelled`; a `paused`
job keeps its verified prefix and continues only through another `download` request.
"""

import asyncio
import contextlib
import contextvars
import errno
import functools
import hashlib
import math
import time
from collections import deque
from collections.abc import Awaitable, Callable, Generator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from . import ipc
from .arguments import AttachmentsArgs, DownloadArgs, TransferArgs, parse
from .errors import (
    AuthLost,
    FileReferenceExpired,
    NetworkError,
    PeerGone,
    SourceError,
    ToolError,
    tool_error,
)
from .model import ChatInfo, Message, Peer, RawMedia, RawMessage
from .policy import admit, attachment_view, compute_scope, safe_mime
from .profile import Profile
from .source import BLOCK, AccessIndex, Source
from .transfer_files import Checkpoint, Downloads, Finished, Part, safe_extension

OPERATIONS = frozenset({"attachments", "download", "transfer"})
SCAN = 50
RECHECK_S = 60
AUTHORIZE_TIMEOUT_S = 15
STALL_S = 30.0
MAX_RECONNECTS = 3
MAX_REFRESHES = 5
MAX_CHECKS = 3
CHECKPOINT = 64 * BLOCK
RATE_LIMIT, RATE_WINDOW_S = 30, 60

# Attachment fingerprints by message ID. None: the message or its attachment is not available.
type Seen = dict[int, str | None]
type State = Literal["running", "paused", "complete", "failed", "cancelled"]


@dataclass(frozen=True, slots=True)
class Limits:
    max_file: int = 4 * 1024**3
    quota: int = 8 * 1024**3  # everything in the download directory, unfinished data included
    reserve: int = 512 * 1024**2


@dataclass(frozen=True, slots=True)
class Target:
    peer: Peer
    message_id: int
    variant: str
    fingerprint: str
    mime: str | None
    extension: str


@dataclass(slots=True, eq=False)
class Check:
    """A question to Telegram in progress. Its answer is void once something newer is known."""

    peer: Peer
    revision: int  # of the access index
    void: bool = False
    newer: Seen = field(default_factory=dict)


@dataclass(slots=True, eq=False)
class Job:
    key: str  # 32 hex digits for the message and variant, 32 for the exact content
    size: int
    state: State = "running"
    done: int = 0
    prefix: str = ""
    # Unknown for a job of an earlier process until `download` names the message again.
    target: Target | None = None
    error: ToolError | None = None
    retry_at: float = 0.0
    checked: float = 0.0
    # What a cancelled task turns into.
    halt: tuple[State, ToolError | None] = ("paused", None)
    result: Finished | None = None
    # Name and digest of a file finished earlier; its bytes are not checked yet.
    recorded: Finished | None = None
    part: Part | None = field(default=None, repr=False)
    task: asyncio.Task[None] | None = field(default=None, repr=False)

    @property
    def id(self) -> str:
        return self.key[32:48]

    @property
    def slot(self) -> str:
        return self.key[:32]


def _fingerprint(message: Message | None) -> str | None:
    return message.media.fingerprint if message and message.media else None


def _digest(*parts: object) -> str:
    return hashlib.sha256("|".join(map(str, parts)).encode()).hexdigest()[:32]


def _disk_error(exc: OSError) -> ToolError:
    full = exc.errno in (errno.ENOSPC, errno.EDQUOT)
    return ToolError("quota_exceeded" if full else "io_error")


async def _in_thread[**P, T](work: Callable[P, T], *args: P.args, **kwargs: P.kwargs) -> T:
    """Run file work to its end even when cancelled: no thread may outlive its job."""
    running = asyncio.ensure_future(asyncio.to_thread(work, *args, **kwargs))
    try:
        return await asyncio.shield(running)
    except asyncio.CancelledError:
        while not running.done():
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.wait({running})
        running.exception()  # mark as retrieved
        raise


class TransferManager:
    def __init__(
        self,
        source: Source,
        profile: Profile,
        downloads: Path,
        *,
        limits: Limits | None = None,
        retention_days: int | None = None,
        index: AccessIndex | None = None,
        clock: Callable[[], float] = time.time,
        monotonic: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        stall_s: float = STALL_S,
    ) -> None:
        self._source = source
        self._profile = profile
        self._limits = limits or Limits()
        self._retention_days = retention_days
        self._index = index
        self._checks: set[Check] = set()
        self._clock = clock
        self._monotonic = monotonic
        self._sleep = sleep
        self._stall_s = stall_s
        self._closed = False
        self._active: Job | None = None
        self._requests: deque[float] = deque()
        self._files = Downloads(downloads, quota=self._limits.quota, reserve=self._limits.reserve)
        self._jobs = {
            job_id: _restored(saved) for job_id, saved in self._files.load(clock()).items()
        }

    # Entry points

    async def handle(self, op: str, args: dict[str, Any]) -> dict[str, Any]:
        try:
            match op:
                case "attachments":
                    return await self._attachments(parse(AttachmentsArgs, args))
                case "download":
                    return await self._download(parse(DownloadArgs, args))
                case "transfer":
                    return await self._transfer(parse(TransferArgs, args))
        except SourceError as exc:
            raise tool_error(exc) from None
        except OSError as exc:
            raise _disk_error(exc) from None
        raise ToolError("invalid_argument")

    async def serve(self, socket: Path) -> ipc.Server:
        """Start the local socket. The caller closes the server before this manager."""

        async def answer(op: str, args: dict[str, Any], profile: str | None) -> ipc.Reply:
            if profile != self._profile.profile_id:
                raise ToolError("transfer_unavailable")
            return await self.handle(op, args)

        server = ipc.Server(socket, answer, OPERATIONS)
        await server.start()
        return server

    async def close(self) -> None:
        """Stop the transfer and keep its verified prefix for a later `download`."""
        if self._closed:
            return
        self._closed = True
        if self._active and self._active.task:
            self._active.task.cancel()
            await asyncio.wait({self._active.task})
        self._files.close()

    def _check_open(self) -> None:
        if self._closed:
            raise ToolError("transfer_unavailable")

    def _throttle(self) -> None:
        """Bound the operations that ask Telegram, whatever the number of clients."""
        now = self._monotonic()
        while self._requests and self._requests[0] <= now - RATE_WINDOW_S:
            self._requests.popleft()
        if len(self._requests) >= RATE_LIMIT:
            wait = math.ceil(self._requests[0] + RATE_WINDOW_S - now)
            raise ToolError("rate_limited", "Too many file requests.", retry_after_s=wait)
        self._requests.append(now)

    # Access

    @property
    def _revision(self) -> int:
        return self._index.revision if self._index else 0

    def _record(self, change: Callable[[AccessIndex], None]) -> None:
        """Pass our own finding to the index.

        `_lose` has already voided exactly the affected checks. For the others this change of the
        revision means nothing.
        """
        if self._index is None:
            return
        before = self._index.revision
        change(self._index)
        for check in self._checks:
            if check.revision == before:
                check.revision = self._index.revision

    def _fail(self, job: Job, error: ToolError) -> None:
        """End an unfinished job and remove its data."""
        if job.state == "running" and job.task and job.task is not asyncio.current_task():
            job.halt = ("failed", error)
            job.task.cancel()
        elif job.state == "paused":
            self._files.discard(job.id)
            job.state, job.error = "failed", error

    def _lose(self, error: ToolError, lost: Callable[[Peer], bool]) -> None:
        """Stop everything unfinished that depends on a confirmed loss, older checks included."""
        for check in self._checks:
            check.void = check.void or lost(check.peer)
        for job in self._jobs.values():
            if job.target and lost(job.target.peer):
                self._fail(job, error)

    def _observe(self, peer: Peer, seen: Seen) -> None:
        """The same for single messages that were deleted, protected or got another attachment."""
        for check in self._checks:
            if check.peer == peer:
                check.newer |= seen
        for job in self._jobs.values():
            target = job.target
            if target is None or target.peer != peer or target.message_id not in seen:
                continue
            found = seen[target.message_id]
            if found != target.fingerprint:
                self._fail(job, ToolError("media_changed" if found else "not_available"))

    def _lost_chat(self, peer: Peer) -> ToolError:
        error = ToolError("not_available")
        self._lose(error, lambda other: other == peer)
        self._record(lambda index: index.revoke(peer))
        return error

    def _lost_profile(self, error: ToolError) -> ToolError:
        self._lose(error, lambda _: True)
        self._record(lambda index: index.close_index(error.code))
        return error

    @contextlib.contextmanager
    def _confirming(self, peer: Peer) -> Generator[None]:
        """Confirmed loss of access becomes ToolError. SourceError then always means unknown."""
        try:
            yield
        except PeerGone:
            raise self._lost_chat(peer) from None
        except AuthLost as exc:
            raise self._lost_profile(tool_error(exc)) from None

    async def _ask[T](self, peer: Peer, question: Callable[[], Awaitable[tuple[T, Seen]]]) -> T:
        """An answer that nothing learned meanwhile contradicts. A void one is asked again."""
        try:
            async with asyncio.timeout(AUTHORIZE_TIMEOUT_S):
                for _ in range(MAX_CHECKS):
                    check = Check(peer, self._revision)
                    self._checks.add(check)
                    try:
                        with self._confirming(peer):
                            answer, seen = await question()
                    finally:
                        self._checks.discard(check)
                    outdated = any(seen.get(i, new) != new for i, new in check.newer.items())
                    if not (check.void or outdated or check.revision != self._revision):
                        self._observe(peer, seen)
                        return answer
        except TimeoutError:
            pass
        raise NetworkError

    async def _chat(self, peer: Peer) -> ChatInfo:
        """The chat, if it is in the folder and unprotected right now."""
        profile = self._profile
        if await self._source.account_id() != profile.account_id:
            raise AuthLost
        folder = await self._source.folder(profile.folder_id)
        try:
            scope = compute_scope(
                folder,
                folder_id=profile.folder_id,
                self_id=profile.account_id,
                profile_id=profile.profile_id,
                excluded=profile.excluded,
            )
        except ToolError as exc:
            raise self._lost_profile(exc) from None
        self._lose(ToolError("not_available"), lambda other: other not in scope)
        self._record(lambda index: index.restrict(scope.peers))
        if peer not in scope:
            raise ToolError("not_available")
        chat = (await self._source.chats([peer])).get(peer)
        if chat is None or chat.noforwards:
            raise self._lost_chat(peer)
        return chat

    def _edge(self) -> float:
        """The oldest admissible send time, rounded like the edge of the index."""
        if self._retention_days is None:
            return -math.inf
        return int(self._clock()) - self._retention_days * 86400

    def _admit(self, raw: RawMessage, chat: ChatInfo) -> Message | None:
        return admit(raw, chat, media=True) if raw.date >= self._edge() else None

    async def _message(self, peer: Peer, message_id: int) -> Message:
        async def question() -> tuple[Message | None, Seen]:
            chat = await self._chat(peer)
            found = await self._source.get(peer, [message_id])
            if message_id not in found:
                raise NetworkError
            raw = found[message_id]
            message = self._admit(raw, chat) if raw and raw.id == message_id else None
            return message, {message_id: _fingerprint(message)}

        message = await self._ask(peer, question)
        if message is None:
            raise ToolError("not_available")
        return message

    async def _media(self, peer: Peer, message_id: int) -> RawMedia:
        media = (await self._message(peer, message_id)).media
        if media is None:
            raise ToolError("not_available")
        return media

    async def _recheck(self, job: Job) -> RawMedia:
        """Prove again that this job may read exactly the same attachment."""
        target = job.target
        if target is None:
            raise ToolError("not_available")
        media = await self._media(target.peer, target.message_id)
        variant = media.variants.get(target.variant)
        if media.fingerprint != target.fingerprint or not variant or variant.size != job.size:
            raise ToolError("media_changed")
        job.checked = self._monotonic()
        return media

    # attachments

    async def _attachments(self, args: AttachmentsArgs) -> dict[str, Any]:
        self._check_open()
        self._throttle()
        if args.message_id is not None:
            message = await self._message(args.chat, args.message_id)
            ids, messages, complete = [message.id], [message], True
        else:
            ids, messages, complete = await self._scan(args.chat)
        items = [_describe(m, m.media) for m in messages if m.media]
        return {
            "items": items[: args.limit],
            "scanned": {
                "messages": len(ids),
                "newest_id": str(max(ids)) if ids else None,
                "oldest_id": str(min(ids)) if ids else None,
            },
            "partial": not complete or len(items) > args.limit,
        }

    async def _scan(self, peer: Peer) -> tuple[list[int], list[Message], bool]:
        """The newest messages, and whether it is proven that none lie below."""

        async def question() -> tuple[tuple[list[int], list[Message], bool], Seen]:
            seen: Seen = {}
            messages: list[Message] = []
            complete = await self._read_newest(peer, seen, messages)
            return (list(seen), messages, complete), seen

        return await self._ask(peer, question)

    async def _read_newest(self, peer: Peer, seen: Seen, messages: list[Message]) -> bool:
        chat = await self._chat(peer)
        while len(seen) < SCAN:
            page = await self._source.history(
                peer, limit=SCAN - len(seen), before_id=min(seen, default=0)
            )
            chat = page.chat or chat
            if chat.peer != peer:
                raise NetworkError
            if chat.noforwards:
                raise self._lost_chat(peer)
            edge, below = self._edge(), min(seen, default=math.inf)
            rows = [raw for raw in page.messages if raw.peer == peer and 0 < raw.id < below]
            for raw in rows:
                if raw.date < edge:
                    return True
                message = self._admit(raw, chat)
                seen[raw.id] = _fingerprint(message)
                if message:
                    messages.append(message)
            # A page with foreign rows proves nothing about this chat.
            if page.ended and len(rows) == len(page.messages):
                return True
            if not rows:
                break
        return False

    # download

    async def _download(self, args: DownloadArgs) -> dict[str, Any]:
        self._check_open()
        self._throttle()
        slot = _digest(self._profile.profile_id, args.chat, args.message_id, args.variant)
        if self._active and self._active.slot != slot:
            raise ToolError("transfer_busy")
        while True:
            try:
                media = await self._media(args.chat, args.message_id)
            except ToolError as exc:
                await self._drop(slot, exc)
                raise
            variant = media.variants.get(args.variant)
            size = variant.size if variant else 0
            key = slot + _digest(slot, media.fingerprint, size)
            active = self._active
            await self._drop(slot, ToolError("media_changed"), keep=key)
            if active is None or active.slot != slot or active.key == key:
                break
            # Stopping the outdated transfer took time: the answer above may be old now.
        if variant is None:
            raise ToolError("variant_unavailable")

        # No await below: the decision to start and the start itself are one step.
        self._check_open()
        job = self._jobs.get(key[32:48])
        if self._active:
            if self._active is job:
                return self._view(self._active)
            raise ToolError("transfer_busy")
        if job and job.result and self._files.intact(job.result):
            return self._view(job, reveal=True)
        if job is None or job.state != "paused":
            job = Job(key, size, recorded=(job.result or job.recorded) if job else None)
        if job.recorded is None:
            self._check_limits(job)
        name = media.name if args.variant == "best" else None
        job.target = Target(
            args.chat,
            args.message_id,
            args.variant,
            media.fingerprint,
            safe_mime(variant.mime),
            safe_extension(name, variant.mime),
        )
        job.checked = self._monotonic()
        self._start(job, media)
        return self._view(job)

    def _check_limits(self, job: Job) -> None:
        if job.size > self._limits.max_file:
            raise ToolError("file_too_large")
        self._files.check_room(job.id, job.size)

    def _start(self, job: Job, media: RawMedia) -> None:
        job.state, job.error, job.halt = "running", None, ("paused", None)
        self._jobs[job.id] = self._active = job
        # An empty context: the transfer must not spend the request budget of the tool call.
        job.task = asyncio.create_task(self._run(job, media), context=contextvars.Context())
        job.task.add_done_callback(functools.partial(self._settle, job))

    async def _abandon(self, job: Job, state: State, error: ToolError | None = None) -> None:
        """Stop an unfinished job and remove its data. A finished one stays as it is."""
        if job.state == "running" and job.task:
            job.halt = (state, error)
            job.task.cancel()
            await asyncio.wait({job.task})
        if job.state == "paused":
            self._files.discard(job.id)
            job.state, job.error = state, error

    async def _drop(self, slot: str, error: ToolError, *, keep: str = "") -> None:
        for job in list(self._jobs.values()):
            if job.slot == slot and job.key != keep:
                await self._abandon(job, "failed", error)

    # transfer

    async def _transfer(self, args: TransferArgs) -> dict[str, Any]:
        self._check_open()
        job = self._jobs.get(args.job_id)
        if job is None:
            raise ToolError("not_available")
        if args.action == "cancel":
            await self._abandon(job, "cancelled")
            return self._view(job)
        if job.state != "complete":
            return self._view(job)
        self._throttle()
        if job.result is None:  # finished by an earlier process, the message is unknown
            raise ToolError("not_available", "Request the attachment again.")
        await self._recheck(job)
        # After the last await, so that the path and the digest belong to the same file.
        if not self._files.intact(job.result):
            raise ToolError("not_available", "The file was moved or changed. Request it again.")
        return self._view(job, reveal=True)

    def _view(self, job: Job, *, reveal: bool = False) -> dict[str, Any]:
        """`reveal` needs an authorization made for this very answer."""
        view: dict[str, Any] = {
            "job_id": job.id,
            "state": job.state,
            "size": job.size,
            "bytes_done": job.done,
        }
        if job.state == "running":
            view["poll_after_s"] = min(30, 2 + (job.size - job.done) // (64 * 1024**2))
        if job.error:
            view |= {"error": job.error.code, "hint": job.error.hint}
            wait = math.ceil(job.retry_at - self._monotonic())
            if job.error.retry_after_s is not None and wait > 0:
                view["retry_after_s"] = wait
        if reveal and job.result and job.target:
            view |= {
                "chat": str(job.target.peer),
                "path": job.result.name,
                "sha256": job.result.sha256,
            }
            if job.target.mime:
                view["mime"] = job.target.mime
        return view

    # The background task

    async def _run(self, job: Job, media: RawMedia) -> None:
        if job.recorded:
            if await self._reuse(job, job.recorded):
                return
            job.recorded, job.done = None, 0
            self._check_limits(job)
        part = job.part = await self._open_part(job)
        job.done = part.done
        fresh: RawMedia | None = media
        reconnects = refreshes = 0
        while True:
            try:
                await self._stream(job, part, fresh or await self._recheck(job))
                verified = await self._read_back(job, part)
                await self._recheck(job)
                break
            except FileReferenceExpired:
                refreshes += 1
                if refreshes > MAX_REFRESHES:
                    raise
            except NetworkError:
                reconnects += 1
                if reconnects > MAX_RECONNECTS:
                    raise
                await self._sleep(2.0 ** (reconnects - 1))
            fresh = None
        # No await between the last check and the final name: a newer loss cannot slip in.
        date = datetime.fromtimestamp(self._clock(), UTC).strftime("%Y%m%d")
        extension = job.target.extension if job.target else ".bin"
        result = self._files.publish(part, verified, f"{date}-{job.id}", extension)
        job.result = result
        try:
            await _in_thread(self._files.sync_names)
        except OSError:
            job.result = None
            self._files.retract(result)
            raise

    async def _reuse(self, job: Job, recorded: Finished) -> bool:
        """Accept an earlier file only when its bytes still have the recorded digest."""
        part = self._files.open_finished(recorded.name, job.size)
        if part is None:
            return False
        try:
            stamp = part.stamp()
            await self._read_all(part, job.size)
            job.done = part.done
            if part.digest() != recorded.sha256 or part.stamp() != stamp:
                return False
            job.result = Finished(recorded.name, recorded.sha256, stamp)
            return True
        finally:
            part.close()

    async def _read_back(self, job: Job, part: Part) -> tuple[int, ...]:
        """Prove that the file holds the hashed bytes. Returns its state for `publish`."""
        await _in_thread(self._files.check_quota)
        await _in_thread(part.sync)
        stamp = part.stamp()
        copy = Part(part.fd, part.name)
        await self._read_all(copy, job.size)
        if copy.done != job.size or copy.digest() != part.digest():
            raise ToolError("integrity_failed")
        return stamp

    async def _open_part(self, job: Job) -> Part:
        """Continue after the verified prefix, or start over when it is damaged."""
        if job.done and (part := self._files.resume(job.id, job.done)):
            try:
                await self._read_all(part, job.done)
            except BaseException:
                part.close()
                raise
            if part.done == job.done and part.digest() == job.prefix:
                return part
            part.close()
        return self._files.create(job.id)

    async def _read_all(self, part: Part, end: int) -> None:
        while part.done < end and await _in_thread(part.read_on, end):
            pass

    async def _stream(self, job: Job, part: Part, media: RawMedia) -> None:
        if job.target is None or part.done == job.size:
            return
        blocks = self._source.download(media, job.target.variant, part.done)
        async with contextlib.aclosing(blocks):
            while part.done < job.size:
                if self._monotonic() - job.checked >= RECHECK_S:
                    await self._recheck(job)
                try:
                    async with asyncio.timeout(self._stall_s):
                        with self._confirming(job.target.peer):
                            block = await anext(blocks, b"")
                except TimeoutError:
                    raise NetworkError from None
                end = part.done + len(block)
                # Only the last block may be short; anything else would shift the offsets.
                if len(block) > BLOCK or end > job.size or (len(block) < BLOCK and end < job.size):
                    raise ToolError("integrity_failed")
                await _in_thread(self._append, job, part, block)
                job.done = part.done

    def _append(self, job: Job, part: Part, block: bytes) -> None:
        self._files.check_free(len(block))
        part.append(block)
        if part.done % CHECKPOINT == 0:
            self._files.check_quota()
            self._save(job, part)

    def _save(self, job: Job, part: Part) -> None:
        saved = Checkpoint(job.key, job.size, part.done, part.digest())
        self._files.save(job.id, saved, self._clock())

    def _settle(self, job: Job, task: asyncio.Task[None]) -> None:
        """The only place where a running job changes its state."""
        self._active = None
        if job.result:  # published, even if a cancellation arrived meanwhile
            job.state = "complete"
        elif task.cancelled():
            job.state, job.error = job.halt
        else:
            job.state, job.error = _failure(task.exception())
        if job.error and job.error.retry_after_s is not None:
            job.retry_at = self._monotonic() + job.error.retry_after_s
        part, job.part = job.part, None
        # A failure here leaves an older checkpoint or data that the next start removes.
        with contextlib.suppress(OSError):
            if part and job.state == "paused":
                job.done, job.prefix = part.done, part.digest()
                self._save(job, part)
            elif job.result:
                name, digest = job.result.name, job.result.sha256
                record = Checkpoint(job.key, job.size, job.size, digest, name)
                self._files.save(job.id, record, self._clock())
            elif job.state != "paused" and not job.recorded:
                self._files.discard(job.id)
        if part:
            part.close()


def _failure(exc: BaseException | None) -> tuple[State, ToolError]:
    match exc:
        case SourceError():
            return "paused", tool_error(exc)
        case ToolError():
            return "failed", exc
        case OSError():
            return "failed", _disk_error(exc)
        case _:
            return "failed", ToolError("internal")


def _restored(saved: Checkpoint) -> Job:
    if saved.name is None:
        return Job(saved.key, saved.size, "paused", saved.offset, saved.prefix)
    recorded = Finished(saved.name, saved.prefix, ())
    return Job(saved.key, saved.size, "complete", saved.offset, recorded=recorded)


def _describe(message: Message, media: RawMedia) -> dict[str, Any]:
    return {
        "chat": str(message.peer),
        "message_id": str(message.id),
        "date": datetime.fromtimestamp(message.date, UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        **attachment_view(media),
    }
