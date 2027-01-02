"""Pydantic schemas for Instagram Direct Message data structures.

This module defines the data models used throughout the MCP server for
representing Instagram threads, messages, and users.
"""

from datetime import datetime
from enum import StrEnum

from pydantic import BaseModel, Field

from instagram_mcp.shares import Share


class MediaType(StrEnum):
    """Types of media that can be sent in direct messages."""

    TEXT = "text"
    PHOTO = "photo"
    VIDEO = "video"
    VOICE = "voice"
    LINK = "link"
    MEDIA_SHARE = "media_share"
    PROFILE = "profile"
    REEL_SHARE = "reel_share"
    STORY_SHARE = "story_share"
    LIKE = "like"  # Message reaction/like
    ACTION_LOG = "action_log"  # Thread activity (naming, adding users)
    ANIMATED_MEDIA = "animated_media"  # GIF/sticker
    RAVEN_MEDIA = "raven_media"  # Disappearing photo/video
    PLACEHOLDER = "placeholder"  # Deleted message
    XMA = "xma"  # Cross-media attachment (external links with previews)
    UNKNOWN = "unknown"


class ThreadUser(BaseModel):
    """Represents a user in a direct message thread.

    Attributes:
        user_id: Instagram user ID.
        username: Instagram username.
        full_name: User's display name.
        profile_pic_url: URL to user's profile picture.
        is_verified: Whether the user is verified.
    """

    user_id: str = Field(..., description="Instagram user ID")
    username: str = Field(..., description="Instagram username")
    full_name: str = Field(default="", description="User's display name")
    profile_pic_url: str | None = Field(default=None, description="URL to profile picture")
    is_verified: bool = Field(default=False, description="Whether user is verified")


class MessageContent(BaseModel):
    """Content of a direct message.

    Attributes:
        text: Text content of the message (if any).
        media_url: URL to media content (if any).
        media_type: Type of media content.
    """

    text: str | None = Field(default=None, description="Text content")
    media_url: str | None = Field(default=None, description="Media URL")
    media_type: MediaType = Field(default=MediaType.TEXT, description="Type of media")
    link_url: str | None = Field(default=None, description="Shared URL of a link message")
    link_title: str | None = Field(default=None, description="Preview title of the link")
    share: Share | None = Field(default=None, description="A shared reel, post, story or profile")


class Reaction(BaseModel):
    """An emoji reaction someone put on a message."""

    user_id: str = Field(..., description="Who reacted")
    emoji: str = Field(..., description="The emoji (a plain like is ❤️)")


class DirectMessage(BaseModel):
    """Represents a single direct message.

    Attributes:
        message_id: Unique message identifier.
        thread_id: ID of the thread this message belongs to.
        sender: User who sent the message; its username is the full name when there is one.
        sender_handle: The sender's real handle, when the thread names them.
        content: Message content.
        timestamp: When the message was sent.
        is_sent_by_viewer: Whether the authenticated user sent this message.
        client_context: The token its sender made up for it.
        quoted_message_id: The message this one replies to.
        view_mode: How a disappearing photo or video may be seen.
    """

    message_id: str = Field(..., description="Unique message ID")
    thread_id: str = Field(..., description="Thread ID")
    sender: ThreadUser = Field(..., description="Message sender")
    sender_handle: str | None = Field(
        default=None, description="The sender's handle, when the thread names them"
    )
    content: MessageContent = Field(..., description="Message content")
    timestamp: datetime = Field(..., description="Message timestamp")
    is_sent_by_viewer: bool = Field(default=False, description="Whether sent by authenticated user")
    seen_since: int | None = Field(
        default=None,
        description="Minutes since recipient saw this message (null if not seen yet)",
    )
    reactions: list[Reaction] = Field(default_factory=list, description="Reactions on it")
    client_context: str | None = Field(default=None, description="Token it was sent under")
    quoted_message_id: str | None = Field(default=None, description="The message it replies to")
    view_mode: str | None = Field(
        default=None, description="once, replayable or permanent, for a disappearing photo or video"
    )


class SeenPoint(BaseModel):
    """How far somebody has read a thread.

    Attributes:
        message_id: The newest message they have seen.
        at: When they saw it.
    """

    message_id: str = Field(..., description="The newest message they have seen")
    at: datetime = Field(..., description="When they saw it")


class DirectThread(BaseModel):
    """Represents a direct message thread (conversation).

    Attributes:
        thread_id: Unique thread identifier.
        thread_title: Thread title (usually other user's name).
        users: List of users in the thread.
        last_activity_at: When the thread was last active.
        is_group: Whether this is a group thread.
        is_muted: Whether notifications are muted.
        unread: Whether there are unread messages.
        started_by_me: Whether Instagram names the account itself as the inviter.
        seen: How far the other side of a one-to-one thread has read.
        message_count: Number of messages in thread.
        messages: List of messages (when fetched with messages).
    """

    thread_id: str = Field(..., description="Unique thread ID")
    thread_title: str = Field(default="", description="Thread title")
    users: list[ThreadUser] = Field(default_factory=list, description="Thread users")
    last_activity_at: datetime | None = Field(default=None, description="Last activity timestamp")
    is_group: bool = Field(default=False, description="Whether this is a group thread")
    is_muted: bool = Field(default=False, description="Whether thread is muted")
    unread: bool = Field(default=False, description="Whether there are unread messages")
    started_by_me: bool | None = Field(default=None, description="Whether the inviter is me")
    seen: SeenPoint | None = Field(default=None, description="How far the other side has read")
    message_count: int = Field(default=0, description="Number of messages")
    messages: list[DirectMessage] = Field(default_factory=list, description="Messages in thread")


class HistoryPage(BaseModel):
    """One page of a thread's history.

    Attributes:
        thread: The thread, with the page's messages, newest first.
        next_cursor: Where the older messages start; None at the thread's first message.
    """

    thread: DirectThread = Field(..., description="The thread with the page's messages")
    next_cursor: str | None = Field(default=None, description="Where the next page starts")


class InboxPage(BaseModel):
    """One page of the chats, newest first.

    Attributes:
        threads: The threads, without messages.
        next_cursor: Where the older ones start; None at the end.
    """

    threads: list[DirectThread] = Field(..., description="The threads of this page")
    next_cursor: str | None = Field(default=None, description="Where the next page starts")
