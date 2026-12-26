"""Questions and notifications of the bot, and the ways a Bot API request can fail."""

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class Binding:
    bot_id: int
    user_id: int
    chat_id: int
    generation: int


@dataclass(frozen=True, slots=True)
class Update:
    """A text that a person typed in a private chat with the bot, or only the ID of the update."""

    update_id: int
    sender_id: int = 0  # also the ID of the chat
    text: str = ""
    date: int = 0  # when Telegram received it
    reply_to: int | None = None  # only a message of this bot


@dataclass(frozen=True, slots=True)
class Reply:
    """A message of the owner that answers one message of the bot."""

    message_id: int
    text: str
    date: int  # when Telegram received it


@dataclass(frozen=True, slots=True)
class Question:
    request_id: str
    status: str
    question: str | None
    options: list[str] | None
    expires_at: int
    answered_at: int | None
    answer_index: int | None
    answer: str | None
    delivered: bool


@dataclass(frozen=True, slots=True)
class Notification:
    id: str
    status: str


def cut(text: str, units: int) -> str:
    """Limit the length in UTF-16 units, which is how Telegram counts characters."""
    return text.encode("utf-16-le", "ignore")[: units * 2].decode("utf-16-le", "ignore")


POLL_LIMIT = 50


class ApiError(Exception):
    """Base for Bot API failures. The class name is the whole message."""


class NotSent(ApiError):
    """The connection was never established, so Telegram has not seen the request."""


class Uncertain(ApiError):
    """Telegram may or may not have processed the request."""


class Rejected(ApiError):
    """Telegram refused the request."""


class Unauthorized(ApiError):
    """The token is wrong or revoked."""


class Conflict(ApiError):
    """Another process polls the same bot, or a webhook is set."""


class RetryAfter(ApiError):
    def __init__(self, seconds: int) -> None:
        super().__init__(f"retry_after {seconds}")
        self.seconds = seconds


class WebhookSet(Exception):
    """Another service receives the updates of this bot."""


class WrongBot(Exception):
    """The token belongs to another bot than the binding."""
