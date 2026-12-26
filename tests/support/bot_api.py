"""A local HTTP stub of the Bot API for tests, usable from sync and async code.

    with BotApiStub() as stub:
        pair(state_dir, stub)                      # a bound state without `bot init`
        ... start a broker against stub.url ...
        stub.wait_sent(1)                          # blocks; in async tests use asyncio.to_thread
        stub.reply(stub.sent[0]["message_id"], "2")

The broker runs in the test process (`BotApi(stub.token, base_url=stub.url)`) or as a separate
process through `tests/support/fake_bot_main.py`; see its docstring.

Behaviour copied from Telegram: updates stay queued until a request carries a higher offset, and a
new getUpdates ends an older one with 409.

Failures: `stub.fail("sendMessage", Failure(status=429, retry_after=7))` affects the next call of
that method; several failures are used in order. `Failure(lost=True)` performs the call and drops
the connection instead of answering. `Failure(delay=0.2)` answers late. `stub.stop()` refuses
connections, `stub.start()` accepts them again on the same port.
"""

import json
import secrets
import threading
import time
from collections import defaultdict, deque
from collections.abc import Callable
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl

from tg_folder.adapters import journal

OWNER = 5001
STRANGER = 6002
_REASONS = {
    400: "Bad Request: chat not found",
    401: "Unauthorized",
    403: "Forbidden: bot was blocked by the user",
    404: "Not Found",
    409: "Conflict: terminated by other getUpdates request",
    429: "Too Many Requests: retry later",
    500: "Internal Server Error",
}


def _refusal(status: int, **extra: Any) -> tuple[int, dict[str, Any]]:
    body = {"ok": False, "error_code": status, "description": _REASONS.get(status, "Error")}
    return status, body | extra


def _decode(body: str) -> dict[str, Any]:
    """aiogram sends a form; everything but plain strings is encoded as JSON."""
    fields = parse_qsl(body, keep_blank_values=True, strict_parsing=bool(body))
    plain = {"text", "parse_mode"}
    return {name: value if name in plain else json.loads(value) for name, value in fields}


@dataclass(frozen=True)
class Failure:
    status: int = 200
    retry_after: int | None = None
    lost: bool = False
    delay: float = 0
    body: str | None = None  # sent as it is instead of the usual JSON


class _HttpServer(ThreadingHTTPServer):
    daemon_threads = True
    block_on_close = False
    stub: BotApiStub

    def handle_error(self, request: Any, client_address: Any) -> None:
        pass  # a stopped broker leaves broken connections


class _Handler(BaseHTTPRequestHandler):
    server: _HttpServer

    def log_message(self, *_: Any) -> None:
        pass

    def do_POST(self) -> None:
        body = self.rfile.read(int(self.headers.get("Content-Length", 0))).decode()
        answer = self.server.stub._respond(self.path, _decode(body))
        if answer is None:
            self.close_connection = True
            return
        status, body = answer
        data = (body if isinstance(body, str) else json.dumps(body)).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


class BotApiStub:
    def __init__(self) -> None:
        self.bot_id = 7000001
        self.token = f"{self.bot_id}:{secrets.token_urlsafe(26)}"
        self.webhook = ""
        self.clock: Callable[[], float] = time.time  # dates of messages
        self.sent: list[dict[str, Any]] = []  # sendMessage parameters plus message_id
        self.calls: list[tuple[str, dict[str, Any]]] = []
        # Called after a message is recorded and before sendMessage returns.
        self.on_send: Callable[[dict[str, Any]], None] | None = None
        self._failures: dict[str, deque[Failure]] = defaultdict(deque)
        self._updates: list[dict[str, Any]] = []
        self._next_update = 100
        self._next_message = 10
        self._poll = 0
        self._changed = threading.Condition(threading.RLock())
        self._server: _HttpServer | None = None
        self._port = 0

    # Lifecycle

    def __enter__(self) -> BotApiStub:
        self.start()
        return self

    def __exit__(self, *_: object) -> None:
        self.stop()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self._port}"

    def start(self) -> None:
        self._server = _HttpServer(("127.0.0.1", self._port), _Handler)
        self._server.stub = self
        self._port = self._server.server_address[1]
        threading.Thread(target=self._server.serve_forever, args=(0.02,), daemon=True).start()

    def stop(self) -> None:
        """Refuse new connections and drop waiting polls."""
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
        with self._changed:
            self._poll += 1
            self._changed.notify_all()

    # Scenario

    def fail(self, method: str, *failures: Failure) -> None:
        with self._changed:
            self._failures[method].extend(failures)

    def push(self, update: dict[str, Any]) -> int:
        """Queue a raw update; `update_id` is added when missing."""
        with self._changed:
            update_id = update.get("update_id", self._next_update)
            self._next_update = max(self._next_update, update_id) + 1
            self._updates.append({**update, "update_id": update_id})
            self._changed.notify_all()
            return int(update_id)

    def message(self, text: str | None, *, user: int = OWNER, **extra: Any) -> dict[str, Any]:
        """A private message of a person to the bot. `extra` overrides or adds fields."""
        with self._changed:
            self._next_message += 1
            number = self._next_message
        message = {
            "message_id": number,
            "date": int(self.clock()),
            "from": {"id": user, "is_bot": False, "first_name": "Synthetic"},
            "chat": {"id": user, "type": "private", "first_name": "Synthetic"},
            "text": text,
            **extra,
        }
        return {key: value for key, value in message.items() if value is not None}

    def say(self, text: str, *, user: int = OWNER, **extra: Any) -> int:
        """Queue a message without a reply."""
        return self.push({"message": self.message(text, user=user, **extra)})

    def quoted(self, message_id: int, *, user: int = OWNER) -> dict[str, Any]:
        """`reply_to_message` pointing at a message of this bot."""
        return {
            "message_id": message_id,
            "date": int(self.clock()),
            "from": self._me(),
            "chat": {"id": user, "type": "private", "first_name": "Synthetic"},
            "text": "synthetic question",
        }

    def _me(self) -> dict[str, Any]:
        return {
            "id": self.bot_id,
            "is_bot": True,
            "first_name": "Synthetic bot",
            "username": "synthetic_bot",
        }

    def reply(self, message_id: int, text: str, *, user: int = OWNER, **extra: Any) -> int:
        """Queue a reply to a message of the bot. Returns the update ID."""
        fields = {"reply_to_message": self.quoted(message_id, user=user), **extra}
        return self.push({"message": self.message(text, user=user, **fields)})

    def requests(self, method: str) -> list[dict[str, Any]]:
        with self._changed:
            return [params for name, params in self.calls if name == method]

    def wait_for(self, condition: Callable[[], bool], timeout: float = 5) -> None:
        with self._changed:
            if not self._changed.wait_for(condition, timeout):
                raise TimeoutError("the Bot API stub did not see the expected calls")

    def wait_sent(self, count: int, timeout: float = 5) -> list[dict[str, Any]]:
        self.wait_for(lambda: len(self.sent) >= count, timeout)
        return self.sent

    def wait_confirmed(self, update_id: int, timeout: float = 5) -> None:
        """Wait until a getUpdates offset confirms the update, so it is fully processed."""
        self.wait_for(lambda: all(u["update_id"] > update_id for u in self._updates), timeout)

    # Protocol

    def _respond(
        self, path: str, params: dict[str, Any]
    ) -> tuple[int, dict[str, Any] | str] | None:
        prefix, _, method = path.rpartition("/")
        if prefix != f"/bot{self.token}":
            return _refusal(401)
        with self._changed:
            self.calls.append((method, params))
            self._changed.notify_all()
            queue = self._failures[method]
            failure = queue.popleft() if queue else Failure()
        time.sleep(failure.delay)
        if failure.body is not None:
            return failure.status, failure.body
        if failure.status != 200:
            if failure.retry_after is None:
                return _refusal(failure.status)
            return _refusal(failure.status, parameters={"retry_after": failure.retry_after})
        answer = self._perform(method, params)
        return None if failure.lost else answer

    def _perform(self, method: str, params: dict[str, Any]) -> tuple[int, dict[str, Any]] | None:
        result: Any
        match method:
            case "getMe":
                result = {
                    **self._me(),
                    "can_join_groups": False,
                    "can_read_all_group_messages": False,
                    "supports_guest_queries": False,
                    "supports_inline_queries": False,
                    "needs_inline_query_location": False,
                    "can_connect_to_business": False,
                    "has_main_web_app": False,
                    "has_topics_enabled": False,
                    "allows_users_to_create_topics": False,
                    "has_topic_sidebar": False,
                    "can_manage_bots": False,
                    "supports_join_request_queries": False,
                }
            case "getWebhookInfo":
                result = {
                    "url": self.webhook,
                    "has_custom_certificate": False,
                    "pending_update_count": 0,
                }
            case "getUpdates":
                if self.webhook:
                    return _refusal(409)
                return self._get_updates(params)
            case "sendMessage":
                with self._changed:
                    self._next_message += 1
                    result = {
                        **self.quoted(self._next_message, user=params["chat_id"]),
                        "text": params["text"],
                    }
                    message = {**params, "message_id": self._next_message}
                    self.sent.append(message)
                    self._changed.notify_all()
                if self.on_send is not None:
                    self.on_send(message)
            case _:
                return _refusal(404)
        return 200, {"ok": True, "result": result}

    def _get_updates(self, params: dict[str, Any]) -> tuple[int, dict[str, Any]] | None:
        with self._changed:
            self._poll += 1
            mine = self._poll
            if "offset" in params:
                self._updates = [u for u in self._updates if u["update_id"] >= params["offset"]]
            self._changed.notify_all()
            self._changed.wait_for(
                lambda: self._updates or self._poll != mine, params.get("timeout", 0)
            )
            if self._server is None:
                return None
            if self._poll != mine:
                return _refusal(409)
            return 200, {"ok": True, "result": self._updates[: params.get("limit", 100)]}


def pair(state: Path, stub: BotApiStub, *, user: int = OWNER) -> None:
    """Write the state that a successful `bot init` leaves behind."""
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    journal.save_token(state, stub.token)
    store = journal.Store(state)
    store.bind(stub.bot_id, user, user, int(time.time()))
    store.close()
