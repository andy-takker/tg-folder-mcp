"""The single process that talks to the bot: sends questions, receives replies, wakes waiters.

An answer finds its question only through the message it replies to. The request ID, known only to
the agent that asked, finds the answer. Nothing is ever guessed from order, time or connection.
"""

import asyncio
import contextlib
import sqlite3
import time
from collections import Counter, deque
from collections.abc import Awaitable, Callable, Coroutine, Iterable
from typing import Annotated, Any

from pydantic import Field

from tg_folder.domains.entities import bot as api
from tg_folder.domains.entities.arguments import AskArgs, NotifyArgs, WaitArgs, parse
from tg_folder.domains.entities.bot import Binding, Question, Reply, WebhookSet, WrongBot, cut
from tg_folder.domains.entities.errors import ToolError
from tg_folder.domains.interfaces.bot_api import IBotApi
from tg_folder.domains.interfaces.journal import IJournal
from tg_folder.domains.services.policy import clean_label, clean_text

OPERATIONS = frozenset({"notify", "ask", "wait"})
MAX_TEXT = 3500
MAX_ANSWER = 4096
MAX_LABEL = 64
MAX_OPEN = 20
# Each wait holds one of the 128 connections of the socket; questions need some of them too.
MAX_WAITS = 96
MAX_PROFILE_WAITS = 32  # above the 20 questions that one profile may keep open
WAITS_RETRY_S = 10
POLL_S = 30
SEND_INTERVAL_S = 1.0
SWEEP_S = 30
MAX_BACKOFF_S = 60
STOP_GRACE_S = 3
JOURNAL_RETRIES_S = (0.1, 0.2, 0.5, 1, 2)
_HINT = "Use Reply on this message to answer"

type OperationId = Annotated[str, Field(pattern=r"^[0-9a-f]{32}$")]
type Label = Annotated[str, Field(max_length=200)]


class _Notify(NotifyArgs):
    op_id: OperationId
    label: Label


class _Ask(AskArgs):
    op_id: OperationId
    label: Label


def private_text(message: Any) -> tuple[int, str] | None:
    """Sender and text of a message a person typed in a private chat with the bot."""
    if not isinstance(message, dict):
        return None
    sender, chat, text = message.get("from"), message.get("chat"), message.get("text")
    if not isinstance(sender, dict) or not isinstance(chat, dict) or not isinstance(text, str):
        return None
    if sender.get("is_bot") is not False or chat.get("type") != "private":
        return None
    if not isinstance(sender.get("id"), int) or chat.get("id") != sender["id"]:
        return None
    if message.keys() & {"sender_chat", "via_bot", "edit_date", "is_automatic_forward"}:
        return None
    if any(key.startswith("forward_") for key in message):
        return None
    return sender["id"], text


def owner_reply(message: Any, binding: Binding) -> Reply | None:
    """The message as a reply of the bound owner to this bot, or None."""
    typed = private_text(message)
    if typed is None or typed[0] != binding.user_id or message["chat"]["id"] != binding.chat_id:
        return None
    target = message.get("reply_to_message")
    if not isinstance(target, dict):
        return None
    author, chat, message_id = target.get("from"), target.get("chat"), target.get("message_id")
    if not isinstance(author, dict) or author.get("id") != binding.bot_id:
        return None
    if not isinstance(chat, dict) or chat.get("id") != binding.chat_id:
        return None
    text, date = cut(clean_text(typed[1]), MAX_ANSWER), message.get("date")
    if not isinstance(message_id, int) or not isinstance(date, int) or not text:
        return None
    return Reply(message_id, text, date)


def digest(
    updates: Iterable[dict[str, Any]], bot_id: int, binding: Binding | None
) -> list[tuple[int, Reply | None]]:
    """Reduce updates to what may be stored. Everything else loses its text here."""
    mine = binding if binding is not None and binding.bot_id == bot_id else None
    return [
        (update["update_id"], owner_reply(update.get("message"), mine) if mine else None)
        for update in updates
    ]


def _compose(label: str, text: str, options: list[str] | None = None) -> str:
    project = clean_label(label.rstrip("/").rsplit("/", 1)[-1], MAX_LABEL)
    body = f"{project} · {text}" if project else text
    if options:
        body += "\n\n" + "\n".join(f"{n}. {option}" for n, option in enumerate(options, 1))
    if len(body.encode("utf-16-le")) // 2 > MAX_TEXT:
        raise ToolError("too_long", f"Shorten the text to {MAX_TEXT} characters with options.")
    return body


def _cleaned(value: str, field: str) -> str:
    text = clean_text(value)
    if not text:
        raise ToolError("invalid_argument", f"Check: {field}.")
    return text


def _receipt(question: Question) -> dict[str, Any]:
    return {
        "status": question.status,
        "request_id": question.request_id,
        "expires_at": question.expires_at,
    }


class Broker:
    def __init__(
        self,
        client: IBotApi,
        store: IJournal,
        binding: Binding,
        *,
        report: Callable[..., None],  # a code and safe fields
        clock: Callable[[], float] = time.time,
        monotonic: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        poll_s: int = POLL_S,
    ) -> None:
        self._api = client
        self._store = store
        self._binding = binding
        self._report = report
        self._clock = clock
        self._monotonic = monotonic
        self._sleep = sleep
        self._poll_s = poll_s
        self._checked = False
        self._waiters: dict[str, set[asyncio.Event]] = {}
        self._waits: Counter[str] = Counter()  # sleeping calls per profile
        # Results of sending that the journal has not accepted yet. They go first: neither a
        # request nor an update may see a question whose message is not accounted for.
        self._unsaved: deque[Callable[[], None]] = deque()
        self._read_until = 0  # every update Telegram received before this moment is processed
        self._outgoing = asyncio.Lock()  # one sender at a time, first come first served
        # Held from recording a question until its message ID is known. Updates wait for it,
        # because the owner may answer before sendMessage returns.
        self._window = asyncio.Lock()
        self._delivery: asyncio.Task[dict[str, Any]] | None = None
        self._next_send = 0.0
        self._flood_until = 0.0
        store.recover(self._now())

    def _now(self) -> int:
        return int(self._clock())

    # Requests from MCP processes

    async def handle(self, op: str, args: dict[str, Any], profile: str | None) -> dict[str, Any]:
        if not profile or len(profile) > 64:
            raise ToolError("invalid_argument", "Check: profile.")
        try:
            match op:
                case "notify":
                    return await self.notify(profile, parse(_Notify, args))
                case "ask":
                    return await self.ask(profile, parse(_Ask, args))
                case _:
                    wait = parse(WaitArgs, args)
                    return await self.wait(profile, wait.request_id, wait.wait_s)
        except sqlite3.Error:
            raise ToolError("io_error") from None

    async def ask(self, profile: str, args: _Ask) -> dict[str, Any]:
        question = _cleaned(args.question, "question")
        options = None
        if args.options is not None:
            options = [_cleaned(" ".join(option.split()), "options") for option in args.options]
        text = _compose(args.label, question, options)
        hint = f"{_HINT}: a number or your own text." if options else f"{_HINT}."

        async def deliver() -> dict[str, Any]:
            async with self._window:
                request_id, expires_at = self._store.add_question(
                    profile, args.op_id, question, options, self._binding.generation, self._now()
                )
                status = "pending"
                try:
                    message_id = await self._send(f"{text}\n\n{hint}", force_reply=True)
                    saved = await self._save(
                        lambda: self._store.confirm_question(request_id, message_id)
                    )
                except api.Uncertain:
                    saved = False
                except ToolError:
                    self._settle_with(lambda: self._store.drop_question(request_id))
                    raise
                if not saved:
                    now = self._now()
                    self._settle_with(lambda: self._store.doubt_question(request_id, now))
                    status = "delivery_unknown"
            return {"status": status, "request_id": request_id, "expires_at": expires_at}

        async with self._outgoing:
            self._purge()
            if known := self._store.question_by_operation(profile, args.op_id):
                return _receipt(known)
            if self._store.open_questions(profile) >= MAX_OPEN:
                raise ToolError("too_many_questions")
            await self._turn()
            return await self._complete(deliver())

    async def notify(self, profile: str, args: _Notify) -> dict[str, Any]:
        text = _compose(args.label, _cleaned(args.text, "text"))

        async def deliver() -> dict[str, Any]:
            identifier = self._store.add_notification(profile, args.op_id, self._now())
            status = "sent"
            try:
                await self._send(text, force_reply=False)
                saved = await self._save(
                    lambda: self._store.finish_notification(identifier, "sent")
                )
            except api.Uncertain:
                saved = False
            except ToolError:
                self._settle_with(lambda: self._store.drop_notification(identifier))
                raise
            if not saved:
                status = "delivery_unknown"
                self._settle_with(
                    lambda: self._store.finish_notification(identifier, "delivery_unknown")
                )
            return {"status": status, "id": identifier}

        async with self._outgoing:
            self._purge()
            if known := self._store.notification_by_operation(profile, args.op_id):
                return {"status": known.status, "id": known.id}
            await self._turn()
            return await self._complete(deliver())

    async def wait(self, profile: str, request_id: str, wait_s: float) -> dict[str, Any]:
        """Sleep until the question is final. Holds no state that a cancellation could lose."""
        reply = self._state(profile, request_id)
        if reply["status"] != "pending" or wait_s <= 0:
            return reply
        if self._waits[profile] >= MAX_PROFILE_WAITS or self._waits.total() >= MAX_WAITS:
            raise ToolError(
                "rate_limited", "Too many calls are waiting.", retry_after_s=WAITS_RETRY_S
            )
        event = asyncio.Event()
        group = self._waiters.setdefault(request_id, set())
        group.add(event)
        self._waits[profile] += 1
        try:
            with contextlib.suppress(TimeoutError):
                async with asyncio.timeout(wait_s):
                    await event.wait()
        finally:
            self._waits[profile] -= 1
            if not self._waits[profile]:
                del self._waits[profile]
            group.discard(event)
            if not group:
                self._waiters.pop(request_id, None)
        return self._state(profile, request_id)

    def _state(self, profile: str, request_id: str) -> dict[str, Any]:
        blocked: sqlite3.Error | None = None
        try:
            self._purge()
        except sqlite3.Error as exc:
            blocked = exc
        question = self._store.question(profile, request_id, self._now())
        # A stored answer is final; any other state may be out of date without the purge.
        if blocked is not None and (question is None or question.status != "answered"):
            raise blocked
        if question is None:
            raise ToolError("not_available")
        if question.status == "pending":
            return _receipt(question)
        reply: dict[str, Any] = {"status": question.status, "request_id": request_id}
        if question.status == "answered":
            answer: dict[str, Any] = {"kind": "text", "text": question.answer}
            if question.answer_index is not None:
                answer = {"kind": "option", "index": question.answer_index, "text": question.answer}
            reply |= {
                "question": question.question,
                "options": question.options,
                "answer": answer,
                "answered_at": question.answered_at,
                "repeated": question.delivered,
            }
            if not question.delivered:
                with contextlib.suppress(sqlite3.Error):  # the answer matters more than the mark
                    self._store.mark_delivered(request_id)
        return reply

    # Journal

    async def _save(self, write: Callable[[], None]) -> bool:
        """Record a confirmed message, retrying while another process blocks the journal."""
        for pause in (*JOURNAL_RETRIES_S, None):
            try:
                write()
                return True
            except sqlite3.Error:
                self._report("journal_failed")
                if pause is not None:
                    await self._sleep(pause)
        return False

    def _settle_with(self, write: Callable[[], None]) -> None:
        """Write now, or before anything else uses the journal."""
        self._unsaved.append(write)
        with contextlib.suppress(sqlite3.Error):
            self._settle()

    def _settle(self) -> None:
        while self._unsaved:
            self._unsaved[0]()
            self._unsaved.popleft()

    # Sending

    async def _turn(self) -> None:
        """Wait for the right to send one message. Nothing is recorded or sent before that."""
        if not self._checked:
            raise ToolError(
                "bot_unavailable", "The bot has no connection to Telegram. Stored answers work."
            )
        flood = self._flood_until - self._monotonic()
        if flood > 0:
            raise ToolError("rate_limited", retry_after_s=int(flood) + 1)
        pause = self._next_send - self._monotonic()
        if pause > 0:
            await self._sleep(pause)

    async def _complete(self, delivery: Coroutine[Any, Any, dict[str, Any]]) -> dict[str, Any]:
        """Run a started delivery to its end even when the caller disconnects."""
        task = self._delivery = asyncio.create_task(delivery)
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            await asyncio.wait({task})
            if not task.cancelled():
                task.exception()  # nobody is left to receive it
            raise

    async def _send(self, text: str, *, force_reply: bool) -> int:
        """Send once. `Uncertain` passes through, a definite failure becomes a ToolError."""
        try:
            return await self._api.send_message(
                self._binding.chat_id, text, force_reply=force_reply
            )
        except api.Uncertain:
            self._report("send_uncertain")
            raise
        except api.RetryAfter as exc:
            self._flood_until = self._monotonic() + exc.seconds
            self._report("send_rate_limited", retry_after_s=exc.seconds)
            raise ToolError("rate_limited", retry_after_s=exc.seconds) from None
        except api.NotSent:
            raise ToolError("network") from None
        except api.ApiError as exc:
            self._report("send_refused", reason=type(exc).__name__)
            raise ToolError(
                "bot_unavailable", "Telegram refused the message. The operator must check the bot."
            ) from None
        finally:
            self._next_send = self._monotonic() + SEND_INTERVAL_S

    # Receiving

    async def check(self) -> None:
        """Verify the bot and that nobody else receives its updates. Changes nothing there."""
        if await self._api.get_me() != self._binding.bot_id:
            self._checked = False
            raise WrongBot
        if await self._api.has_webhook():
            self._checked = False
            raise WebhookSet
        self._checked = True

    async def run(self) -> None:
        """Poll and expire until cancelled. Failures of the Bot API only slow polling down."""
        async with asyncio.TaskGroup() as group:
            group.create_task(self._poll())
            group.create_task(self._sweep())

    async def _poll(self) -> None:
        failures = 0
        verify = not self._checked
        while True:
            try:
                if verify:
                    await self.check()
                    verify = False
                started = self._now()
                deadline = self._store.next_deadline()
                patience = self._poll_s
                if deadline is not None:
                    patience = max(0, min(patience, deadline - started))
                updates = await self._api.get_updates(
                    self._store.next_offset(self._binding.bot_id, started), wait_s=patience
                )
                async with self._window:
                    self._settle()
                    answered = self._store.apply(
                        self._binding.bot_id,
                        digest(updates, self._binding.bot_id, self._binding),
                        self._now(),
                    )
                if len(updates) < api.POLL_LIMIT:  # a full page may leave more behind
                    self._read_until = started
                self._wake(answered)
                self._purge()
            except (api.ApiError, WebhookSet, WrongBot, sqlite3.Error) as exc:
                failures += 1
                delay = min(MAX_BACKOFF_S, 2 ** min(failures, 6))
                if isinstance(exc, api.RetryAfter):
                    delay = exc.seconds
                # A conflict may also mean that somebody has set a webhook.
                verify = verify or isinstance(exc, api.Conflict | api.Unauthorized)
                self._report("poll_failed", reason=type(exc).__name__, retry_in_s=delay)
                await self._sleep(delay)
                continue
            if failures:
                self._report("poll_restored")
                failures = 0

    async def _sweep(self) -> None:
        while True:
            await self._sleep(SWEEP_S)
            with contextlib.suppress(sqlite3.Error):  # repeated on the next access
                self._purge()

    def _purge(self) -> None:
        self._settle()
        self._wake(self._store.purge(self._now(), self._read_until))

    def _wake(self, request_ids: Iterable[str]) -> None:
        for request_id in request_ids:
            for event in self._waiters.get(request_id, ()):
                event.set()

    async def close(self) -> None:
        """Stop sending, but give a message on its way a moment to be confirmed."""
        self._checked = False
        if self._delivery is not None and not self._delivery.done():
            await asyncio.wait({self._delivery}, timeout=STOP_GRACE_S)
            self._delivery.cancel()
            await asyncio.wait({self._delivery})
