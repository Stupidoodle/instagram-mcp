"""What the bridge's HTTP routes take and answer, as JSON."""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING, Annotated

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, PlainSerializer

from instagram_mcp.models.schemas import Reaction

if TYPE_CHECKING:
    from instagram_mcp.models.schemas import DirectMessage, DirectThread, SeenPoint, ThreadUser
    from instagram_mcp.send_log import SendMark


def local_iso(moment: datetime) -> str:
    """Local time with its offset; instagrapi's naive times are already host-local."""
    return moment.astimezone().isoformat()


LocalTime = Annotated[datetime, PlainSerializer(local_iso, return_type=str)]


Id = Annotated[str, Field(pattern=r"^[0-9]{1,40}$")]
# It goes into a path, so one of nothing but dots will not do.
Handle = Annotated[str, Field(pattern=r"^\.*[a-z0-9_][a-z0-9._]*$", max_length=30)]


def _bare_handle(value: object) -> object:
    return value.strip().removeprefix("@").lower() if isinstance(value, str) else value


class _Request(BaseModel):
    """A request body; unknown fields are refused, so a list of people never slips by."""

    model_config = ConfigDict(extra="forbid", coerce_numbers_to_str=True)


class ResolveRequest(_Request):
    """One handle to look up."""

    username: Annotated[Handle, BeforeValidator(_bare_handle)]


class ResolveAnswer(BaseModel):
    """The account behind a handle; nothing else of the profile."""

    success: bool = True
    user_id: str
    username: str


class FirstMessageRequest(_Request):
    """A text to one person there may be no chat with yet."""

    user_id: Id
    text: Annotated[str, Field(min_length=1)]


class ApproveRequest(_Request):
    """One message request to accept."""

    thread_id: Id


class DoneAnswer(BaseModel):
    """Something that worked and has nothing more to say."""

    success: bool = True


class SentAnswer(BaseModel):
    """A message that went out."""

    success: bool = True
    message_id: str | None = Field(..., description="The new message's id")
    timestamp: LocalTime | None = Field(default=None, description="When Instagram took it")


class FirstMessageAnswer(SentAnswer):
    """A message that went out, and the chat it is in."""

    thread_id: str | None


class PersonRow(BaseModel):
    """Somebody in a chat."""

    user_id: str
    username: str = Field(..., description="Their handle")
    full_name: str

    @classmethod
    def of(cls, user: ThreadUser) -> PersonRow:
        """Somebody in a chat."""
        return cls(user_id=user.user_id, username=user.username, full_name=user.full_name)


class SeenRow(BaseModel):
    """How far the other side has read a chat."""

    message_id: str = Field(..., description="The newest message they have seen")
    at: LocalTime

    @classmethod
    def of(cls, seen: SeenPoint) -> SeenRow:
        """How far the other side has read a chat."""
        return cls(message_id=seen.message_id, at=seen.at)


class ThreadRow(BaseModel):
    """A chat, without its messages."""

    thread_id: str
    thread_title: str
    users: list[PersonRow] = Field(..., description="Who is in it, without the account itself")
    is_group: bool
    is_muted: bool
    unread: bool
    last_activity_at: LocalTime | None
    started_by_me: bool | None = Field(..., description="Null when Instagram doesn't say")
    seen: SeenRow | None = Field(..., description="One-to-one chats only")

    @classmethod
    def of(cls, thread: DirectThread) -> ThreadRow:
        """A chat as the routes that list chats give it."""
        return cls(
            thread_id=thread.thread_id,
            thread_title=thread.thread_title,
            users=[PersonRow.of(user) for user in thread.users],
            is_group=thread.is_group,
            is_muted=thread.is_muted,
            unread=thread.unread,
            last_activity_at=thread.last_activity_at,
            started_by_me=thread.started_by_me,
            seen=SeenRow.of(thread.seen) if thread.seen else None,
        )


class InboxAnswer(BaseModel):
    """One page of the chats, newest first."""

    threads: list[ThreadRow]
    cursor: str | None = Field(..., description="Where this page started; null at the newest")
    next_cursor: str | None = Field(..., description="Where the older ones start; null at the end")


class MessageRow(BaseModel):
    """A message as the history routes give it."""

    message_id: str
    user_id: str
    username: str = Field(..., description="The sender's full name, or the handle without one")
    handle: str | None = Field(..., description="The sender's handle; null for the account's own")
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
            handle=message.sender_handle,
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
