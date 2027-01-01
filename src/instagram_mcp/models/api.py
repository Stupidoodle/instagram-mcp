"""What the bridge's HTTP routes take and answer, as JSON."""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING, Annotated

from pydantic import BaseModel, Field, PlainSerializer

from instagram_mcp.models.schemas import Reaction

if TYPE_CHECKING:
    from instagram_mcp.models.schemas import DirectMessage
    from instagram_mcp.send_log import SendMark


def local_iso(moment: datetime) -> str:
    """Local time with its offset; instagrapi's naive times are already host-local."""
    return moment.astimezone().isoformat()


LocalTime = Annotated[datetime, PlainSerializer(local_iso, return_type=str)]


class SentAnswer(BaseModel):
    """A message that went out."""

    success: bool = True
    message_id: str | None = Field(..., description="The new message's id")
    timestamp: LocalTime | None = Field(default=None, description="When Instagram took it")


class PersonRow(BaseModel):
    """Somebody in a chat."""

    user_id: str
    username: str = Field(..., description="Their handle")
    full_name: str


class MessageRow(BaseModel):
    """A message as the history routes give it."""

    message_id: str
    user_id: str
    username: str = Field(..., description="The sender's full name, or the handle without one")
    text: str | None
    media_type: str
    media_url: str | None
    link_url: str | None
    link_title: str | None
    share: dict[str, str] | None
    timestamp: LocalTime
    is_from_me: bool
    seen_since: int | None = Field(..., description="Minutes since the other side saw it")
    reactions: list[Reaction]
    quoted_message_id: str | None = Field(..., description="The message it replies to")
    view_mode: str | None = Field(..., description="once, replayable or permanent")
    idempotency_key: str | None = Field(..., description="Of the bridge's own send, for a day")
    sent_by: str | None = Field(..., description="Who asked for that send, for a day")

    @classmethod
    def of(cls, message: DirectMessage, mark: SendMark) -> MessageRow:
        """A message, with the marks of the send it came from."""
        content = message.content
        return cls(
            message_id=message.message_id,
            user_id=message.sender.user_id,
            username=message.sender.username,
            text=content.text,
            media_type=content.media_type.value,
            media_url=content.media_url,
            link_url=content.link_url,
            link_title=content.link_title,
            share=content.share.to_dict() if content.share else None,
            timestamp=message.timestamp,
            is_from_me=message.is_sent_by_viewer,
            seen_since=message.seen_since,
            reactions=message.reactions,
            quoted_message_id=message.quoted_message_id,
            view_mode=message.view_mode,
            idempotency_key=mark.idempotency_key,
            sent_by=mark.sent_by,
        )


class HistoryAnswer(BaseModel):
    """One page of a chat, newest first."""

    thread_id: str
    is_group: bool
    users: list[PersonRow]
    messages: list[MessageRow]
    cursor: str | None = Field(..., description="Where this page started; null at the newest")
    next_cursor: str | None = Field(..., description="Where the older ones start; null at the end")
