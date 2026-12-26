"""The single access rule. Every message goes through `admit` before storage or output."""

import hashlib
import re
import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from tg_folder.domains.entities.errors import ToolError
from tg_folder.domains.entities.telegram import (
    GENERAL_TOPIC,
    ChatInfo,
    Folder,
    Message,
    Peer,
    RawMedia,
    RawMessage,
)

# Dialogs that deliver Telegram login codes.
SERVICE_PEERS = frozenset({Peer("user", 777000), Peer("user", 489000)})
MAX_TITLE = 128
MAX_NAME = 120
_MIME = re.compile(r"[a-z0-9][a-z0-9.+-]{0,40}/[a-z0-9][a-z0-9.+-]{0,80}")

# Terminal control characters, bidirectional overrides and characters that a person cannot see but
# a model can read. Newline, tab and the joiner used by emoji are kept in texts.
_CONTROL = re.compile(
    "[\x00-\x08\x0b-\x1f\x7f-\x9f\xad\u061c\u180e\u200b\u200e\u200f\u2028-\u202e\u2060-\u206f"
    "\ufeff\ufff9-\ufffb\ud800-\udfff\U000e0000-\U000e007f]"
)


@dataclass(frozen=True, slots=True)
class Scope:
    folder_id: int
    peers: tuple[Peer, ...]  # sorted, unique
    digest: str

    def __contains__(self, peer: object) -> bool:
        return peer in self.peers


def scope_digest(profile_id: str, folder_id: int, peers: Iterable[Peer]) -> str:
    joined = "|".join([profile_id, str(folder_id), *map(str, sorted(peers))])
    return hashlib.sha256(joined.encode()).hexdigest()[:16]


def compute_scope(
    folder: Folder | None,
    *,
    folder_id: int,
    self_id: int,
    profile_id: str,
    excluded: frozenset[Peer] = frozenset(),
) -> Scope:
    """`(pinned | include) - exclude - system peers`. Anything unclear closes access."""
    if folder is None or folder.id != folder_id or folder_id < 2:
        raise ToolError("scope_unverified", "The configured folder no longer exists.")
    if folder.unsupported:
        raise ToolError("unsupported_folder")
    denied = {*folder.exclude, *SERVICE_PEERS, Peer("user", self_id), *excluded}
    peers = tuple(sorted({*folder.pinned, *folder.include} - denied))
    return Scope(folder_id, peers, scope_digest(profile_id, folder_id, peers))


def classify_topic(
    *,
    forum: bool,
    has_reply: bool,
    forum_topic: bool,
    top_id: int | None,
    reply_to_id: int | None,
) -> int | None:
    """Topic root of a message. None outside forums, 0 when a forum topic is ambiguous."""
    if not forum:
        return None
    if not has_reply:
        return GENERAL_TOPIC
    if forum_topic:
        return top_id or reply_to_id or 0
    # A plain reply in General has no thread root. A root without the flag proves nothing.
    return GENERAL_TOPIC if top_id is None else 0


def clean_text(value: str) -> str:
    return _CONTROL.sub("", unicodedata.normalize("NFC", value.replace("\r\n", "\n"))).strip()


def clean_label(value: str | None, limit: int = MAX_NAME) -> str | None:
    """Single-line display string for titles, authors and file names."""
    if not value:
        return None
    return " ".join(clean_text(value).split())[:limit] or None


def admit(raw: RawMessage, chat: ChatInfo, *, media: bool = False) -> Message | None:
    """Return the message in its public form, or None when it must not be stored or shown.

    `chat` is the authorized chat the request was made for. With `media=False` attachment data is
    dropped, so callers that store messages cannot leak it.
    """
    if raw.peer != chat.peer or raw.id <= 0:
        return None
    if chat.noforwards or raw.noforwards or raw.ttl or raw.forwarded or raw.service:
        return None
    if raw.media is not None and raw.media.ephemeral:
        return None
    text = clean_text(raw.text)
    kept_media = raw.media if media else None
    if not text and kept_media is None:
        return None
    same_chat_reply = raw.reply_to_peer is None or raw.reply_to_peer == raw.peer
    return Message(
        peer=raw.peer,
        id=raw.id,
        date=raw.date,
        text=text,
        author=clean_label(raw.author),
        edited_at=raw.edited_at,
        topic_id=raw.topic_id if chat.forum else None,
        reply_to=raw.reply_to if same_chat_reply else None,
        media=kept_media,
    )


def safe_mime(value: str | None) -> str | None:
    return value if value and _MIME.fullmatch(value) else None


def attachment_view(media: RawMedia) -> dict[str, Any]:
    """Public metadata. Name and MIME come from the sender: one is cleaned, the other validated."""
    best = media.variants["best"]
    view: dict[str, Any] = {
        "type": media.kind,
        "size": best.size,
        "variants": sorted(media.variants),
    }
    if name := clean_label(media.name):
        view["name"] = name
    if mime := safe_mime(best.mime):
        view["mime"] = mime
    return view
