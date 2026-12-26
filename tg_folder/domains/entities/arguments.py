"""Validated tool arguments. The same models guard the MCP boundary and the file socket."""

import re
from datetime import datetime
from typing import Annotated, Any, Literal

from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    ValidationError,
)

from tg_folder.domains.entities.errors import ToolError
from tg_folder.domains.entities.telegram import MAX_ID, Peer

_RFC3339 = re.compile(
    r"(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(\.\d{1,9})?(Z|[+-]\d{2}:\d{2})",
    re.ASCII | re.IGNORECASE,
)


def _peer(value: Any) -> Peer:
    if isinstance(value, Peer):
        return value
    if not isinstance(value, str):
        raise ValueError("expected a chat key")
    return Peer.parse(value)


def _message_id(value: Any) -> int:
    if not isinstance(value, str) or not re.fullmatch(r"[1-9][0-9]{0,18}", value, re.ASCII):
        raise ValueError("expected a decimal string")
    if int(value) > MAX_ID:
        raise ValueError("out of range")
    return int(value)


def _moment(value: Any) -> int:
    """RFC 3339 with an offset. Fractions round up so that `[since, until)` never widens."""
    match = _RFC3339.fullmatch(value) if isinstance(value, str) else None
    if match is None:
        raise ValueError("expected RFC 3339 time with an offset")
    seconds, fraction, offset = match.groups()
    whole = int(datetime.fromisoformat((seconds + offset).upper()).timestamp())
    return whole + bool(fraction and fraction.strip(".0"))


def _unique(value: list[Peer]) -> list[Peer]:
    if len(set(value)) != len(value):
        raise ValueError("duplicate chat")
    return value


type ChatKey = Annotated[Peer, BeforeValidator(_peer)]
type MessageId = Annotated[int, BeforeValidator(_message_id)]
type Moment = Annotated[int, BeforeValidator(_moment)]
type ChatList = Annotated[list[ChatKey], Field(min_length=1, max_length=8), AfterValidator(_unique)]
type Cursor = Annotated[str, Field(min_length=1, max_length=512)]


class Args(BaseModel):
    model_config = ConfigDict(
        extra="forbid", strict=True, hide_input_in_errors=True, arbitrary_types_allowed=True
    )


class ChatsArgs(Args):
    limit: int = Field(25, ge=1, le=50)
    cursor: Cursor | None = None


class RecentArgs(Args):
    since: Moment | None = None
    until: Moment | None = None
    chats: ChatList | None = None
    limit: int = Field(12, ge=1, le=20)
    cursor: Cursor | None = None


class SearchArgs(Args):
    query: str = Field(max_length=1000)
    since: Moment | None = None
    until: Moment | None = None
    chats: ChatList | None = None
    limit: int = Field(8, ge=1, le=20)
    cursor: Cursor | None = None


class ContextArgs(Args):
    chat: ChatKey
    message_id: MessageId
    before: int = Field(3, ge=0, le=5)
    after: int = Field(3, ge=0, le=5)


class AttachmentsArgs(Args):
    chat: ChatKey
    message_id: MessageId | None = None
    limit: int = Field(5, ge=1, le=10)


class DownloadArgs(Args):
    chat: ChatKey
    message_id: MessageId
    variant: Literal["best", "thumbnail"] = "best"


class TransferArgs(Args):
    job_id: str = Field(pattern=r"^[0-9a-f]{16}$")
    action: Literal["status", "cancel"] = "status"


class NotifyArgs(Args):
    text: str = Field(min_length=1, max_length=20000)


class AskArgs(Args):
    question: str = Field(min_length=1, max_length=20000)
    options: (
        Annotated[
            list[Annotated[str, Field(min_length=1, max_length=200)]],
            Field(min_length=2, max_length=5),
        ]
        | None
    ) = None


class WaitArgs(Args):
    request_id: str = Field(pattern=r"^[0-9a-f]{32}$")
    wait_s: int = Field(40, ge=0, le=1800)


def parse[A: Args](model: type[A], data: Any) -> A:
    """Validate without ever echoing the received value."""
    try:
        return model.model_validate(data)
    except ValidationError as exc:
        names = sorted(
            {
                str(e["loc"][0])
                for e in exc.errors()
                if e["loc"] and e["loc"][0] in model.model_fields
            }
        )
        where = f"Check: {', '.join(names)}." if names else "Unknown or missing argument."
        raise ToolError("invalid_argument", where) from None
