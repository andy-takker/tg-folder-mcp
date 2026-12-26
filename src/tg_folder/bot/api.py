"""The four Bot API methods the broker needs.

The token is part of every URL. No exception, log record or repr of this module may carry it, so
errors are raised outside `except` blocks: a chained httpx2 exception would keep the request.
"""

import logging
from typing import Any

import httpx2

BASE_URL = "https://api.telegram.org"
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


def _silence_http_logs() -> None:
    for name in ("httpx2", "httpcore2"):
        logger = logging.getLogger(name)
        logger.setLevel(logging.CRITICAL + 1)
        logger.propagate = False


def _failure(status: int, body: Any) -> ApiError:
    match status:
        case 401 | 404:  # an unknown token has no methods, hence 404
            return Unauthorized()
        case 409:
            return Conflict()
        case 429:
            parameters = body.get("parameters") if isinstance(body, dict) else None
            seconds = parameters.get("retry_after") if isinstance(parameters, dict) else None
            return RetryAfter(seconds if isinstance(seconds, int) and seconds > 0 else 5)
        case _ if 400 <= status < 500:
            return Rejected()
        case _:
            return Uncertain()


class BotApi:
    def __init__(self, token: str, *, base_url: str = BASE_URL) -> None:
        _silence_http_logs()
        self._prefix = f"{base_url}/bot{token}/"
        self._http = httpx2.AsyncClient(
            trust_env=False, timeout=httpx2.Timeout(10, connect=5, pool=5)
        )

    async def __aenter__(self) -> BotApi:
        return self

    async def __aexit__(self, *_: object) -> None:
        await self._http.aclose()

    async def _call(
        self, method: str, params: dict[str, Any] | None = None, *, wait_s: int = 0
    ) -> Any:
        timeout = httpx2.Timeout(10 + wait_s, connect=5, pool=5)
        failure: ApiError
        try:
            response = await self._http.post(
                self._prefix + method, json=params or {}, timeout=timeout
            )
            try:
                body = response.json()
            except ValueError:
                body = None
        except httpx2.ConnectError, httpx2.ConnectTimeout, httpx2.PoolTimeout:
            failure = NotSent()
        except httpx2.HTTPError:
            failure = Uncertain()
        else:
            if response.status_code != 200:
                failure = _failure(response.status_code, body)
            elif isinstance(body, dict) and body.get("ok") is True and "result" in body:
                return body["result"]
            else:
                failure = Uncertain()
        raise failure

    async def get_me(self) -> int:
        """The numeric ID of the bot."""
        me = await self._call("getMe")
        if not isinstance(me, dict) or not isinstance(me.get("id"), int):
            raise Uncertain
        return int(me["id"])

    async def has_webhook(self) -> bool:
        info = await self._call("getWebhookInfo")
        if not isinstance(info, dict):
            raise Uncertain
        return bool(info.get("url"))

    async def get_updates(self, offset: int | None, *, wait_s: int) -> list[dict[str, Any]]:
        params: dict[str, Any] = {
            "timeout": wait_s,
            "limit": POLL_LIMIT,
            "allowed_updates": ["message"],
        }
        if offset is not None:
            params["offset"] = offset
        updates = await self._call("getUpdates", params, wait_s=wait_s)
        if not isinstance(updates, list):
            raise Uncertain
        return updates

    async def send_message(self, chat_id: int, text: str, *, force_reply: bool) -> int:
        """Send plain text once. Returns the message ID confirmed by Telegram."""
        params: dict[str, Any] = {
            "chat_id": chat_id,
            "text": text,
            "protect_content": True,
            "link_preview_options": {"is_disabled": True},
        }
        if force_reply:
            params["reply_markup"] = {"force_reply": True}
        sent = await self._call("sendMessage", params)
        message_id = sent.get("message_id") if isinstance(sent, dict) else None
        if not isinstance(message_id, int) or message_id <= 0:
            raise Uncertain
        return message_id
