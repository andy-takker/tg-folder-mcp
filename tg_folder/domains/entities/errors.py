"""Errors that may cross a process boundary. Messages never contain chat content or secrets."""

from typing import Any

HINTS = {
    "not_available": "The chat, message or job is not available in this profile.",
    "scope_changed": "The folder changed. Start again without a cursor.",
    "scope_unverified": "Folder access could not be verified. Try later.",
    "unsupported_folder": "Use a folder with explicitly added chats and no dynamic rules.",
    "auth_required": "The operator must sign in again: `tg-folder setup NAME --sign-in-again`.",
    "session_busy": "Another local process owns this Telegram session. Stop `tg-folder start`"
    " or run `tg-folder autostart off`.",
    "rate_limited": "Telegram asked to wait. Do not retry earlier.",
    "index_expired": "Folder access was not re-verified. The operator must run `tg-folder start`.",
    "index_unavailable": "The local index cannot be read. The operator should run doctor.",
    "timeout": "The time limit was reached. Narrow the request.",
    "invalid_argument": "An argument is invalid.",
    "transfer_unavailable": "The collector with file access is not running.",
    "transfer_busy": "Another download is active in this profile.",
    "variant_unavailable": "This attachment has no such variant.",
    "file_too_large": "The file exceeds the configured limit.",
    "quota_exceeded": "The download directory quota or the free space reserve is reached.",
    "media_changed": "The attachment changed. Request it again.",
    "integrity_failed": "The received data did not match the attachment.",
    "io_error": "A local file operation failed.",
    "network": "The network connection failed.",
    "bot_unavailable": "The bot process is not running.",
    "too_many_questions": "Too many questions are waiting for an answer in this profile.",
    "delivery_unknown": "It is unknown whether Telegram accepted the message. Do not repeat it.",
    "too_long": "Shorten the text.",
    "internal": "Internal error.",
}


class ToolError(Exception):
    """A stable code plus a safe hint; the only error shape shown to a client."""

    def __init__(
        self, code: str, hint: str | None = None, *, retry_after_s: int | None = None
    ) -> None:
        super().__init__(code)
        self.code = code
        self.hint = hint or HINTS[code]
        self.retry_after_s = retry_after_s

    def payload(self) -> dict[str, Any]:
        data: dict[str, Any] = {"code": self.code, "hint": self.hint}
        if self.retry_after_s is not None:
            data["retry_after_s"] = self.retry_after_s
        return data

    @classmethod
    def from_payload(cls, data: Any) -> ToolError:
        """Rebuild an error received over a local socket, dropping anything unexpected."""
        if not isinstance(data, dict) or data.get("code") not in HINTS:
            return cls("internal")
        retry = data.get("retry_after_s")
        hint = data.get("hint")
        return cls(
            data["code"],
            hint[:300] if isinstance(hint, str) else None,
            retry_after_s=retry if isinstance(retry, int) and retry >= 0 else None,
        )


class SourceError(Exception):
    """Base for failures of the Telegram side."""


class NetworkError(SourceError):
    """Temporary or unclassified failure. Never proves loss of access."""


class FloodWait(SourceError):
    def __init__(self, seconds: int) -> None:
        super().__init__(f"flood_wait {seconds}")
        self.seconds = seconds


class AuthLost(SourceError):
    """Confirmed: the session is no longer authorized or belongs to another account."""


class PeerGone(SourceError):
    """Confirmed: the account cannot read this chat."""


class FileReferenceExpired(SourceError):
    pass


class BudgetExceeded(SourceError):
    """The per-call request budget is spent."""


def tool_error(exc: SourceError) -> ToolError:
    match exc:
        case FloodWait():
            return ToolError("rate_limited", retry_after_s=exc.seconds)
        case AuthLost():
            return ToolError("auth_required")
        case PeerGone():
            return ToolError("not_available")
        case BudgetExceeded():
            return ToolError("timeout", "The request budget was spent. Narrow the request.")
        case _:
            return ToolError("network")
