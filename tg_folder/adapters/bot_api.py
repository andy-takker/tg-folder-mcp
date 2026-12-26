"""The four Bot API methods the broker needs, on top of aiogram.

The token is part of every URL. No exception, log record or repr of this module may carry it, so
errors are raised outside `except` blocks: a chained aiogram exception would keep the request.
"""

import json
import logging
from collections.abc import Awaitable
from typing import Any

from aiogram import Bot
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.client.telegram import PRODUCTION, TelegramAPIServer
from aiogram.exceptions import (
    AiogramError,
    ClientDecodeError,
    TelegramConflictError,
    TelegramNetworkError,
    TelegramNotFound,
    TelegramRetryAfter,
    TelegramUnauthorizedError,
)
from aiogram.methods import GetUpdates, Response, TelegramMethod
from aiogram.types import ForceReply, LinkPreviewOptions, Message
from aiohttp import ClientConnectorError
from pydantic import ValidationError

from tg_folder.domains.entities import bot as api

REQUEST_S = 10
_INDIRECT = {"sender_chat", "via_bot", "edit_date", "is_automatic_forward"}


class _GetUpdates(GetUpdates):
    """Raw updates: with aiogram's own type one unknown message would hide the whole batch."""

    __returning__ = list[Any]


class _Session(AiohttpSession):
    def check_response(
        self, bot: Bot, method: TelegramMethod[Any], status_code: int, content: str
    ) -> Response[Any]:
        """Two answers that aiogram misreads when Telegram leaves out an optional field."""
        if status_code >= 500:
            raise api.Uncertain
        if status_code == 429 and '"retry_after"' not in content:
            raise api.RetryAfter(5)
        return super().check_response(bot, method, status_code, content)


def _failure(exc: Exception) -> api.ApiError:
    match exc:
        case TelegramNetworkError(original=ClientConnectorError()):
            return api.NotSent()
        case TelegramNetworkError() | ClientDecodeError():
            return api.Uncertain()
        case TelegramUnauthorizedError() | TelegramNotFound():  # an unknown token has no methods
            return api.Unauthorized()
        case TelegramConflictError():
            return api.Conflict()
        case TelegramRetryAfter():
            return api.RetryAfter(exc.retry_after)
        case _:
            return api.Rejected()


async def _call[T](request: Awaitable[T]) -> T:
    failure: api.ApiError = api.Uncertain()
    try:
        if (result := await request) is not None:
            return result
    except AiogramError as exc:
        failure = _failure(exc)
    except UnicodeDecodeError:
        pass
    raise failure


def _update(update_id: int, raw: Any, bot_id: int) -> api.Update:
    """Only a text that a person typed in a private chat with the bot has content."""
    try:
        message = Message.model_validate(raw)
    except ValidationError:
        return api.Update(update_id)
    sender, chat, target = message.from_user, message.chat, message.reply_to_message
    if sender is None or sender.is_bot or chat.type != "private" or chat.id != sender.id:
        return api.Update(update_id)
    if message.text is None or any(
        name in _INDIRECT or name.startswith("forward_") for name in message.model_fields_set
    ):
        return api.Update(update_id)
    reply_to = None
    if target and target.from_user and (target.from_user.id, target.chat.id) == (bot_id, chat.id):
        reply_to = target.message_id
    return api.Update(update_id, sender.id, message.text, int(message.date.timestamp()), reply_to)


class BotApi:
    def __init__(self, token: str, *, base_url: str | None = None) -> None:
        for name in ("aiogram", "aiohttp"):
            logging.getLogger(name).setLevel(logging.CRITICAL + 1)
        server = TelegramAPIServer.from_base(base_url) if base_url else PRODUCTION
        session = _Session(api=server, json_loads=json.loads, timeout=REQUEST_S)
        self._bot = Bot(token, session=session)

    async def __aenter__(self) -> BotApi:
        return self

    async def __aexit__(self, *_: object) -> None:
        await self._bot.session.close()

    async def get_me(self) -> int:
        return (await _call(self._bot.get_me())).id

    async def has_webhook(self) -> bool:
        return bool((await _call(self._bot.get_webhook_info())).url)

    async def get_updates(self, offset: int | None, *, wait_s: int) -> list[api.Update]:
        method = _GetUpdates(
            offset=offset, limit=api.POLL_LIMIT, timeout=wait_s, allowed_updates=["message"]
        )
        batch: list[Any] = await _call(self._bot(method, request_timeout=REQUEST_S + wait_s))
        return [_update(raw["update_id"], raw.get("message"), self._bot.id) for raw in batch]

    async def send_message(self, chat_id: int, text: str, *, force_reply: bool) -> int:
        request = self._bot.send_message(
            chat_id,
            text,
            protect_content=True,
            link_preview_options=LinkPreviewOptions(is_disabled=True),
            reply_markup=ForceReply(force_reply=True) if force_reply else None,
        )
        return (await _call(request)).message_id
