"""The Bot API as the broker sees it. Failures are raised as `ApiError`."""

from typing import Protocol

from tg_folder.domains.entities.bot import Update


class IBotApi(Protocol):
    async def get_me(self) -> int:
        """The numeric ID of the bot."""
        ...

    async def has_webhook(self) -> bool: ...

    async def get_updates(self, offset: int | None, *, wait_s: int) -> list[Update]: ...

    async def send_message(self, chat_id: int, text: str, *, force_reply: bool) -> int:
        """Send plain text once. Returns the message ID confirmed by Telegram."""
        ...
