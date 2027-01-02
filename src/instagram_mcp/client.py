"""Instagram client wrapper with session management.

This module provides a wrapper around instagrapi's Client class with
session persistence and proper error handling for MCP server usage.
"""

import dataclasses
import json
import logging
import re
import sys
import tempfile
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

import httpx2
from instagrapi import config as ig_config
from instagrapi.exceptions import (
    AccountSuspended,
    BadPassword,
    ChallengeRequired,
    ClientNotFoundError,
    ClientUnauthorizedError,
    LoginRequired,
    TwoFactorRequired,
)

from instagram_mcp import history, inbox, instagrapi_patches, send_token
from instagram_mcp.links import unwrap_link
from instagram_mcp.models.schemas import (
    DirectMessage,
    DirectThread,
    HistoryPage,
    InboxPage,
    MediaType,
    MessageContent,
    Reaction,
    SeenPoint,
    ThreadUser,
)
from instagram_mcp.private_api import (
    NEEDS_OWNER,
    Client,
    SessionRefusedError,
)
from instagram_mcp.raven import ViewMode, send_disappearing
from instagram_mcp.shares import Share, share_from_message
from instagram_mcp.video import to_m4a

if TYPE_CHECKING:
    from collections.abc import Iterable

    from instagrapi.types import DirectMessage as IGDirectMessage
    from instagrapi.types import DirectThread as IGDirectThread
    from instagrapi.types import User as IGUser

logger = logging.getLogger("instagram_mcp")

# As words of their own: the long ids in an error's text can contain the same digits.
_RATE_LIMITED = re.compile(r"\b(467|429)\b")
MAX_DOWNLOAD_BYTES = 512 * 1024**2

instagrapi_patches.apply()


class InstagramClientError(Exception):
    """Base exception for Instagram client errors."""


class AuthenticationError(InstagramClientError):
    """Raised when authentication fails."""


class PasswordRefusedError(AuthenticationError):
    """Raised when the password was sent and nobody is logged in: trying again won't help."""


class SessionError(InstagramClientError):
    """Raised when session operations fail."""


class SessionOverError(SessionError):
    """Raised when the saved session is of no use any more: only a new login helps."""


class SessionChallengedError(SessionError):
    """Raised when Instagram wants the owner to confirm the saved session, or may want it."""


class MessageNotFoundError(InstagramClientError):
    """Raised when a message isn't where it was looked for."""


class NoMediaError(InstagramClientError):
    """Raised when a message has no photo, video or voice clip."""

    def __init__(self, message_id: str, item_type: str | None) -> None:
        super().__init__(f"message {message_id} ({item_type}) has no downloadable media")


class DownloadError(InstagramClientError):
    """Raised when Instagram's file server doesn't hand over a file."""


def _owner_message(answer: BaseException) -> str:
    """Wording for a session or login that waits on the account's owner."""
    if isinstance(answer, AccountSuspended):
        return (
            "Instagram suspended this account. Open the Instagram app to review the "
            "suspension, then run 'instagram-mcp-login' if it still doesn't work."
        )
    return (
        "Instagram wants the session confirmed. Resolve any 'Was this you?' "
        "prompts in the Instagram app, then run 'instagram-mcp-login' if it still "
        "doesn't work."
    )


def _convert_user(user: IGUser) -> ThreadUser:
    """Convert instagrapi User/UserShort to our ThreadUser model.

    Args:
        user: Instagrapi User or UserShort object.

    Returns:
        ThreadUser: Converted user model; a deleted account has no username any more.
    """
    return ThreadUser(
        user_id=str(user.pk),
        username=user.username or "",
        full_name=user.full_name or "",
        profile_pic_url=str(user.profile_pic_url) if user.profile_pic_url else None,
        is_verified=getattr(user, "is_verified", False) or False,
    )


def _determine_media_type(item: IGDirectMessage) -> MediaType:
    """Determine the media type of a direct message.

    Args:
        item: Instagrapi DirectMessage object.

    Returns:
        MediaType: The determined media type.
    """
    item_type = getattr(item, "item_type", "text")

    type_mapping = {
        "text": MediaType.TEXT,
        "media": MediaType.PHOTO,
        "video": MediaType.VIDEO,
        "voice_media": MediaType.VOICE,
        "link": MediaType.LINK,
        "media_share": MediaType.MEDIA_SHARE,
        "profile": MediaType.PROFILE,
        "clip": MediaType.REEL_SHARE,
        "reel_share": MediaType.REEL_SHARE,
        "story_share": MediaType.STORY_SHARE,
        "like": MediaType.LIKE,
        "action_log": MediaType.ACTION_LOG,
        "animated_media": MediaType.ANIMATED_MEDIA,
        "raven_media": MediaType.RAVEN_MEDIA,
        "placeholder": MediaType.PLACEHOLDER,
        "xma_share": MediaType.XMA,
        "xma_clip": MediaType.REEL_SHARE,
        "felix_share": MediaType.REEL_SHARE,
        "xma_media_share": MediaType.MEDIA_SHARE,
        "xma_story_share": MediaType.STORY_SHARE,
        "xma_profile": MediaType.PROFILE,
        "generic_xma": MediaType.XMA,
    }

    return type_mapping.get(item_type, MediaType.UNKNOWN)


def _message_content(msg: IGDirectMessage) -> MessageContent:
    """What a message says or shows: text, media, a link or a share."""
    media_url = None
    if hasattr(msg, "media") and msg.media and hasattr(msg.media, "thumbnail_url"):
        media_url = str(msg.media.thumbnail_url)

    text = msg.text if msg.text else None
    link_url, link_title = None, None
    link = getattr(msg, "link", None)
    if link is not None:
        # A link message keeps its text and preview under `link`.
        text = text or link.text or None
        context = link.link_context
        if context is not None and context.link_url:
            link_url = unwrap_link(str(context.link_url))
            link_title = context.link_title or None

    share = share_from_message(msg)
    return MessageContent(
        text=text,
        media_url=media_url or (share.preview_url if share else None),
        media_type=_determine_media_type(msg),
        link_url=link_url,
        link_title=link_title,
        share=share,
    )


def _quoted_message_id(msg: IGDirectMessage) -> str | None:
    """The message this one replies to."""
    quoted = getattr(getattr(msg, "reply", None), "id", None)
    return quoted if isinstance(quoted, str) and quoted else None


def _view_mode(msg: IGDirectMessage) -> str | None:
    """How a disappearing photo or video may be seen: once, replayable or permanent."""
    mode = getattr(getattr(msg, "visual_media", None), "view_mode", None)
    return mode if isinstance(mode, str) and mode else None


def _client_context(msg: IGDirectMessage) -> str | None:
    """The token a message was sent under, when it carries one (a link keeps its own)."""
    link = getattr(msg, "link", None)
    for token in (getattr(msg, "client_context", None), getattr(link, "client_context", None)):
        if isinstance(token, str) and token:
            return token
    return None


def _number(any_id: Any) -> int | None:
    """An id as the number it is (a newer message's is higher); None for anything else."""
    text = str(any_id)
    return int(text) if text.isdecimal() and len(text) <= 40 else None


def _convert_message(
    msg: IGDirectMessage,
    thread_id: str,
    users_by_id: dict[str, ThreadUser] | None = None,
    last_seen_at: dict[str, Any] | None = None,
    viewer_id: str | None = None,
) -> DirectMessage:
    """Convert instagrapi DirectMessage to our DirectMessage model.

    Args:
        msg: Instagrapi DirectMessage object.
        thread_id: ID of the thread this message belongs to.
        users_by_id: Optional dict mapping user IDs to ThreadUser objects.
        last_seen_at: Optional dict mapping user IDs to LastSeenInfo objects.
        viewer_id: ID of the authenticated user (to exclude from seen calculation).

    Returns:
        DirectMessage: Converted message model.
    """
    content = _message_content(msg)

    # Look up user from thread's users, fall back to message's user info
    user_id = str(msg.user_id) if msg.user_id else "0"
    handle = None
    if users_by_id and user_id in users_by_id:
        sender = users_by_id[user_id]
        handle = sender.username or None
        # Prefer full_name over username for display
        if sender.full_name:
            sender = ThreadUser(
                user_id=sender.user_id,
                username=sender.full_name,
                full_name=sender.full_name,
                profile_pic_url=sender.profile_pic_url,
                is_verified=sender.is_verified,
            )
    elif hasattr(msg, "user") and msg.user is not None:
        # Use user info from the message itself
        sender = _convert_user(msg.user)
    elif msg.is_sent_by_viewer:
        sender = ThreadUser(user_id=user_id, username="you")
    else:
        sender = ThreadUser(user_id=user_id, username="unknown")

    # Calculate seen_since for messages sent by viewer
    seen_since: int | None = None
    is_sent = msg.is_sent_by_viewer or False
    msg_id = _number(msg.id)
    if is_sent and last_seen_at and msg_id is not None:
        # Use local time since instagrapi timestamps are naive local time
        now = datetime.now()

        # Check if any other user has seen this message
        for uid, seen_info in last_seen_at.items():
            if viewer_id and str(uid) == str(viewer_id):
                continue  # Skip viewer's own seen info
            if hasattr(seen_info, "item_id") and seen_info.item_id:
                their_last_seen_id = _number(seen_info.item_id)
                if their_last_seen_id is not None and their_last_seen_id >= msg_id:
                    # They've seen this message
                    seen_time = seen_info.timestamp
                    if seen_time:
                        # Strip timezone if present to compare naive datetimes
                        if seen_time.tzinfo is not None:
                            seen_time = seen_time.replace(tzinfo=None)
                        delta = now - seen_time
                        seen_since = int(delta.total_seconds() / 60)
                    break

    return DirectMessage(
        message_id=str(msg.id),
        client_context=_client_context(msg),
        quoted_message_id=_quoted_message_id(msg),
        view_mode=_view_mode(msg),
        thread_id=thread_id,
        sender=sender,
        sender_handle=handle,
        content=content,
        timestamp=msg.timestamp,
        is_sent_by_viewer=is_sent,
        reactions=_convert_reactions(getattr(msg, "reactions", None)),
        seen_since=seen_since,
    )


def _started_by_me(thread: IGDirectThread, viewer_id: str | None) -> bool | None:
    """Whether the account itself is the thread's inviter; None when Instagram names nobody."""
    inviter = getattr(thread.inviter, "pk", None)
    if not viewer_id or _number(inviter) is None:
        return None
    return str(inviter) == viewer_id


def _seen_by_other(thread: IGDirectThread) -> SeenPoint | None:
    """How far the other side of a one-to-one thread has read, when Instagram says so."""
    if thread.is_group or len(thread.users or []) != 1:
        return None
    seen = (thread.last_seen_at or {}).get(str(thread.users[0].pk))
    if seen is None or _number(seen.item_id) is None:
        return None
    return SeenPoint(message_id=str(seen.item_id), at=seen.timestamp)


def _convert_thread(
    thread: IGDirectThread,
    include_messages: bool = False,
    viewer_id: str | None = None,
) -> DirectThread:
    """Convert instagrapi DirectThread to our DirectThread model.

    Args:
        thread: Instagrapi DirectThread object.
        include_messages: Whether to include messages in the conversion.
        viewer_id: ID of the authenticated user (for who started it, and who has seen what).

    Returns:
        DirectThread: Converted thread model.
    """
    users = [_convert_user(user) for user in thread.users] if thread.users else []

    # Build lookup dict for message sender resolution
    users_by_id = {u.user_id: u for u in users}

    # Get last_seen_at for seen status calculation
    last_seen_at = getattr(thread, "last_seen_at", None)

    messages: list[DirectMessage] = []
    if include_messages and thread.messages:
        messages = [
            _convert_message(msg, str(thread.id), users_by_id, last_seen_at, viewer_id)
            for msg in thread.messages
        ]

    return DirectThread(
        thread_id=str(thread.id),
        thread_title=thread.thread_title or "",
        users=users,
        last_activity_at=thread.last_activity_at,
        is_group=thread.is_group or False,
        is_muted=thread.muted or False,
        unread=bool(thread.read_state != 0) if hasattr(thread, "read_state") else False,
        started_by_me=_started_by_me(thread, viewer_id),
        seen=_seen_by_other(thread),
        message_count=len(thread.messages) if thread.messages else 0,
        messages=messages,
    )


# Instagram checks these together; only triples instagrapi knows are consistent.
APP_PROFILE_KEYS = ("app_version", "version_code", "bloks_versioning_id")


def resolve_app_version(pinned: str | None = None) -> str:
    """The app version to emulate: a pinned one, or instagrapi's newest known version.

    Args:
        pinned: A version to pin. Must be one instagrapi knows, since Instagram checks
            app_version, version_code and bloks_versioning_id together.

    Raises:
        ValueError: If the pinned version is unknown to instagrapi.
    """
    version = pinned or ig_config.DEFAULT_APP_VERSION
    if version not in ig_config.APP_SETTINGS:
        known = ", ".join(ig_config.APP_SETTINGS)
        msg = f"Unknown Instagram app version {version!r}; instagrapi knows: {known}"
        raise ValueError(msg)
    return version


def _version_tuple(version: str) -> tuple[int, ...]:
    try:
        return tuple(int(part) for part in version.split("."))
    except ValueError:
        return ()


class InstagramClient:
    """Wrapper around instagrapi Client with session management.

    This class provides a simplified interface to Instagram's Direct Message
    functionality with automatic session persistence.

    Attributes:
        client: The underlying instagrapi Client instance.
        session_file: Path to the session file for persistence.
    """

    def __init__(
        self,
        session_file: Path | None = None,
        app_version: str | None = None,
    ) -> None:
        """Initialize the Instagram client.

        Args:
            session_file: Path to store/load session data.
            app_version: Pin an app version instagrapi knows. Default: its newest.
                Fresh clients and loaded sessions both run it (see _apply_app_version).
        """
        self.client = Client()
        # Override default challenge_code_handler which calls input() —
        # that would corrupt JSON-RPC on the MCP server's stdio transport.
        self.client.challenge_code_handler = self._challenge_code_handler
        self.session_file = session_file or Path(".instagram_session")
        self._logged_in = False
        self._app_version = resolve_app_version(app_version)
        self._app_version_pinned = app_version is not None
        # Patch instagrapi's requests Session with a default 30s timeout.
        # Without this, HTTP calls can block forever if Instagram stalls
        # the connection (silent rate limit after rapid-fire calls).
        self._patch_request_timeout(30)
        send_token.install(self.client)
        self._apply_app_version()
        self.PERMANENT_MEDIA = True

    @staticmethod
    def _challenge_code_handler(username: str, choice: Any = None) -> str:
        """No-op challenge handler that prevents stdin reads.

        The default instagrapi handler calls input() which blocks and corrupts
        the MCP server's JSON-RPC stdio transport. This raises immediately.
        """
        raise ChallengeRequired(
            f"Challenge required for {username} (method: {choice}). "
            "Run 'instagram-mcp-login' to resolve interactively."
        )

    def _patch_request_timeout(self, timeout: int) -> None:
        """Patch the instagrapi HTTP session with a default socket timeout.

        instagrapi's ``private.post()``/``private.get()`` calls never pass a
        ``timeout`` to the underlying ``requests`` library, so they default to
        ``None`` (wait forever).  After rapid-fire calls Instagram may stall the
        TCP connection instead of returning 429, causing a permanent hang.

        This patches ``Session.request`` so every HTTP call has a ceiling.
        """
        session = self.client.private
        original_request = session.request

        def _request_with_timeout(*args: Any, **kwargs: Any) -> Any:
            kwargs.setdefault("timeout", timeout)
            return original_request(*args, **kwargs)

        session.request = _request_with_timeout

    def _apply_app_version(self) -> bool:
        """Run the target app version, the way the real app updates itself.

        Applies instagrapi's whole known profile (app_version, version_code,
        bloks_versioning_id) and rebuilds the User-Agent; the device identity stays.
        An unpinned client never downgrades a session that is already newer.

        Returns:
            bool: True if the version changed.
        """
        device = self.client.device_settings
        target = ig_config.APP_SETTINGS[self._app_version]
        if all(device.get(key) == target[key] for key in APP_PROFILE_KEYS):
            return False
        current = str(device.get("app_version", ""))
        if not self._app_version_pinned and _version_tuple(current) > _version_tuple(
            self._app_version
        ):
            return False
        self.client.set_app(self._app_version)
        self.client.set_user_agent()
        logger.info(
            "Instagram app version changed",
            extra={"from_version": current or "(none)", "to_version": self._app_version},
        )
        return True

    def _retry_on_rate_limit(self, operation: Any, *args: Any, **kwargs: Any) -> Any:
        """Execute operation with exponential backoff on rate limit errors.

        Retries up to 5 times with delay doubling each attempt, capped at 30s.
        Catches HTTP 467 (Instagram-specific), 429 (standard), and request
        timeouts (from the 30s socket ceiling).  After max retries, raises.
        """
        max_delay = 30.0
        max_retries = 5
        attempt = 0
        while True:
            try:
                return operation(*args, **kwargs)
            except Exception as e:
                error_str = str(e)
                is_rate_limit = _RATE_LIMITED.search(error_str) is not None
                is_timeout = "timeout" in error_str.lower() or "timed out" in error_str.lower()
                if not is_rate_limit and not is_timeout:
                    raise
                attempt += 1
                if attempt > max_retries:
                    logger.error(
                        "Instagram request failed after retries",
                        extra={"retries": max_retries, "error_type": type(e).__name__},
                    )
                    raise
                backoff = min(2 ** (attempt - 1), max_delay)
                logger.warning(
                    "Rate limited or timed out; retrying",
                    extra={
                        "backoff_s": backoff,
                        "attempt": attempt,
                        "retries": max_retries,
                        "error_type": type(e).__name__,
                    },
                )
                time.sleep(backoff)

    @property
    def is_logged_in(self) -> bool:
        """Check if the client is logged in.

        Returns:
            bool: True if logged in, False otherwise.
        """
        return self._logged_in

    def load_session(self) -> bool:
        """Load session from file if it exists.

        Returns:
            bool: True if session was loaded successfully.

        Raises:
            SessionOverError: If Instagram ended the session (its file is deleted), or the
                file is broken.
            SessionChallengedError: If Instagram asks the owner "was this you?", may do so
                behind a bare 404, or suspended the account. The session can go on after that.
            SessionError: If Instagram is limiting the account, or only the website refused
                the session, which says nothing about it.
        """
        if not self.session_file.exists():
            logger.debug("No session file found at %s", self.session_file)
            return False

        try:
            session_data = json.loads(self.session_file.read_text())
            self.client.set_settings(session_data)
            upgraded = self._apply_app_version()
            auth_data = session_data.get("authorization_data", {})
            session_id = auth_data.get("sessionid", "")
            self.client.login_by_sessionid(session_id)
            self._logged_in = True
            if upgraded:
                self.save_session()
            logger.info("Session loaded successfully")
            return True
        except (json.JSONDecodeError, KeyError) as e:
            raise SessionOverError(f"Invalid session file format: {e}") from e
        except (SessionRefusedError, ClientUnauthorizedError, AccountSuspended) as e:
            answer = e.__cause__ if isinstance(e, SessionRefusedError) else e
            if isinstance(answer, NEEDS_OWNER):
                raise SessionChallengedError(_owner_message(answer)) from answer
            # The website's 401 doesn't count: instagrapi asks it when the app's API makes no
            # sense, and it refuses good sessions too. Nor does a rate limit's.
            refused = isinstance(answer, LoginRequired) or (
                isinstance(answer, ClientUnauthorizedError)
                and answer.response is not None
                and answer.response is self.client.last_response
            )
            if not refused:
                raise SessionError("Instagram did not say whether the session is good") from answer
            logger.warning("Session ended by Instagram, deleting it")
            self.session_file.unlink(missing_ok=True)
            raise SessionOverError("Session expired") from answer

    def save_session(self) -> None:
        """Save current session to file.

        Raises:
            SessionError: If session cannot be saved.
        """
        try:
            settings = self.client.get_settings()
            self.session_file.write_text(json.dumps(settings, indent=2, default=str))
            self.session_file.chmod(0o600)  # Secure permissions
            logger.info("Session saved", extra={"session_file": str(self.session_file)})
        except (OSError, TypeError) as e:
            raise SessionError(f"Failed to save session: {e}") from e

    def login(
        self,
        username: str,
        password: str,
        verification_code_handler: Any | None = None,
        *,
        relogin: bool = False,
    ) -> None:
        """Login to Instagram with credentials.

        Args:
            username: Instagram username.
            password: Instagram password.
            verification_code_handler: Optional callback for 2FA code input.
            relogin: Drop the session the client holds; with one, no password is sent.

        Raises:
            AuthenticationError: If login fails.
        """
        try:
            self.client.login(username, password, relogin=relogin)
            self._logged_in = True
            self.save_session()
            logger.info("Login successful")
        except BadPassword as e:
            raise AuthenticationError("Invalid password") from e
        except TwoFactorRequired as e:
            if verification_code_handler:
                code = verification_code_handler()
                try:
                    self.client.login(username, password, verification_code=code)
                    self._logged_in = True
                    self.save_session()
                except NEEDS_OWNER as ce:
                    # Auth succeeded but login_flow() got challenged (e.g. get_reels_tray_feed).
                    # Try saving the session anyway; the auth token may still be valid.
                    try:
                        self.save_session()
                        logger.warning(
                            "Owner action needed during login_flow() after 2FA; session saved",
                            extra={"error_type": type(ce).__name__},
                        )
                    except SessionError:
                        pass
                    if isinstance(ce, AccountSuspended):
                        raise AuthenticationError(
                            "Login succeeded, but Instagram suspended this account. "
                            "Open the Instagram app to review the suspension, then try again. "
                            "Session was saved and may work once restored."
                        ) from ce
                    raise AuthenticationError(
                        "Login succeeded but Instagram challenged a post-login request. "
                        "Check your Instagram app for 'Was this you?' prompts, approve it, "
                        "then try again. Session was saved and may work on next startup."
                    ) from ce
            else:
                raise AuthenticationError(
                    "2FA required. Run 'instagram-mcp-login' to authenticate interactively."
                ) from e
        except NEEDS_OWNER as e:
            if isinstance(e, AccountSuspended):
                raise AuthenticationError(
                    f"Account suspended: {e}. Open the Instagram app to review the "
                    "suspension before trying again."
                ) from e
            raise AuthenticationError(
                f"Challenge required: {e}. Check your Instagram app for 'Was this you?' "
                "prompts, approve it, wait a minute, then try again."
            ) from e

    def login_or_load_session(self, username: str, password: str) -> None:
        """Load the saved session, or log in with the password when there is none to go on with.

        Args:
            username: Instagram username.
            password: Instagram password.

        Raises:
            SessionChallengedError: If the owner has to confirm the session or account first.
            SessionError: If nobody knows whether the session is good.
            PasswordRefusedError: If the login failed after the password was sent.
            AuthenticationError: If it failed before that.
        """
        over = False
        try:
            if self.load_session():
                return
        except SessionOverError:
            over = True

        try:
            self.login(username, password, relogin=over)
        except Exception as e:
            if self.client.password_sent:
                raise PasswordRefusedError("The login with the password failed") from e
            owner = e if isinstance(e, NEEDS_OWNER) else e.__cause__
            if isinstance(owner, NEEDS_OWNER):
                raise SessionChallengedError(_owner_message(owner)) from owner
            raise

    @property
    def _viewer_id(self) -> str | None:
        """The account's own id, once somebody is logged in."""
        return str(self.client.user_id) if self.client.user_id else None

    # Thread operations
    def get_threads(self, amount: int = 20) -> list[DirectThread]:
        """Get direct message threads from inbox.

        Args:
            amount: Maximum number of threads to fetch.

        Returns:
            list[DirectThread]: List of thread models.
        """
        threads = self.client.direct_threads(amount=amount)
        return [_convert_thread(t, viewer_id=self._viewer_id) for t in threads]

    def get_thread(self, thread_id: str, amount: int = 20) -> DirectThread:
        """Get a specific thread with messages.

        Args:
            thread_id: ID of the thread to fetch.
            amount: Maximum number of messages to fetch.

        Returns:
            DirectThread: Thread model with messages.
        """
        thread = self._retry_on_rate_limit(
            self.client.direct_thread, thread_id=int(thread_id), amount=amount
        )
        return _convert_thread(thread, include_messages=True, viewer_id=self._viewer_id)

    def get_pending_threads(self) -> list[DirectThread]:
        """Get pending message request threads.

        Returns:
            list[DirectThread]: List of pending thread models.
        """
        threads = self.client.direct_pending_inbox()
        return [_convert_thread(t, viewer_id=self._viewer_id) for t in threads]

    def search_threads(self, query: str) -> list[DirectThread]:
        """Search threads by username or title.

        Fetches all threads and filters locally by username/title match.

        Args:
            query: Search query string (case-insensitive).

        Returns:
            list[DirectThread]: List of matching thread models.
        """
        query_lower = query.lower()
        all_threads = self.client.direct_threads(amount=50)
        matching = []
        for t in all_threads:
            # Check thread title
            if t.thread_title and query_lower in t.thread_title.lower():
                matching.append(_convert_thread(t, viewer_id=self._viewer_id))
                continue
            # Check usernames
            for user in t.users or []:
                if query_lower in (user.username or "").lower():
                    matching.append(_convert_thread(t, viewer_id=self._viewer_id))
                    break
        return matching

    def hide_thread(self, thread_id: str) -> bool:
        """Hide/delete a thread.

        Args:
            thread_id: ID of the thread to hide.

        Returns:
            bool: True if successful.
        """
        return bool(self.client.direct_thread_hide(thread_id=int(thread_id)))

    def mark_thread_unread(self, thread_id: str) -> bool:
        """Mark a thread as unread.

        Args:
            thread_id: ID of the thread to mark.

        Returns:
            bool: True if successful.
        """
        return bool(self.client.direct_thread_mark_unread(thread_id=int(thread_id)))

    def mute_thread(self, thread_id: str) -> bool:
        """Mute notifications for a thread.

        Args:
            thread_id: ID of the thread to mute.

        Returns:
            bool: True if successful.
        """
        return bool(self.client.direct_thread_mute(thread_id=int(thread_id)))

    def unmute_thread(self, thread_id: str) -> bool:
        """Unmute notifications for a thread.

        Args:
            thread_id: ID of the thread to unmute.

        Returns:
            bool: True if successful.
        """
        return bool(self.client.direct_thread_unmute(thread_id=int(thread_id)))

    # Message operations
    def send_message(
        self,
        text: str,
        user_ids: list[str] | None = None,
        thread_ids: list[str] | None = None,
    ) -> DirectMessage | None:
        """Send a text message to users or threads.

        Args:
            text: Message text to send.
            user_ids: List of user IDs to send to (creates new threads).
            thread_ids: List of thread IDs to send to (existing threads).

        Returns:
            DirectMessage: The sent message, or None if failed.
        """
        user_ids_int = [int(uid) for uid in user_ids] if user_ids else None
        thread_ids_int = [int(tid) for tid in thread_ids] if thread_ids else None

        result = self.client.direct_send(
            text=text,
            user_ids=user_ids_int,
            thread_ids=thread_ids_int,
        )
        if result:
            tid = str(result.thread_id) if hasattr(result, "thread_id") else ""
            return _convert_message(result, tid)
        return None

    def account_of(self, username: str) -> ThreadUser:
        """The account behind one handle the caller was given.

        One request. instagrapi's user_id_from_username asks up to three more places when
        the first one fails, also when it fails because Instagram is limiting the account.

        Args:
            username: The handle, without an @.

        Returns:
            ThreadUser: The account.
        """
        return _convert_user(self.client.user_info_by_username_v1(username))

    def thread_with(self, user_id: str) -> str | None:
        """The existing one-to-one thread with somebody, if there is one.

        Args:
            user_id: ID of the other person.

        Returns:
            str: The thread's ID, or None.
        """
        try:
            result = self.client.direct_thread_by_participants([int(user_id)])
        except ClientNotFoundError:
            return None
        thread = result.get("thread") or result
        thread_id = thread.get("thread_id")
        return str(thread_id) if thread_id else None

    def write_to_user(self, user_id: str, text: str) -> DirectMessage | None:
        """Send a text to one person, in the thread they share or else in a new one.

        Args:
            user_id: ID of the person.
            text: Message text.

        Returns:
            DirectMessage: The sent message with its thread, or None if failed.
        """
        thread_id = self.thread_with(user_id)
        if thread_id is not None:
            return self.reply_to_thread(thread_id, text)
        result = self.client.direct_send(text, user_ids=[int(user_id)])
        return _convert_message(result, str(result.thread_id or "")) if result else None

    def find_sent_to_user(self, user_id: str, token: str) -> DirectMessage | None:
        """The message sent to somebody under a token, if it is in the thread with them.

        Args:
            user_id: ID of the person.
            token: The token (client_context) it was sent under.

        Returns:
            DirectMessage: The message, or None when it isn't there.
        """
        thread_id = self.thread_with(user_id)
        return self.find_sent(thread_id, token) if thread_id else None

    def approve_request(self, thread_id: str) -> bool:
        """Accept one message request, so its thread moves to the inbox.

        Args:
            thread_id: ID of the requested thread.

        Returns:
            bool: True if successful.
        """
        return bool(self.client.direct_pending_approve(int(thread_id)))

    def reply_to_thread(
        self, thread_id: str, text: str, quoted_message_id: str | None = None
    ) -> DirectMessage | None:
        """Write into an existing thread.

        Args:
            thread_id: ID of the thread to reply to.
            text: Message text.
            quoted_message_id: A message of that thread to answer, shown above the text.

        Returns:
            DirectMessage: The sent message, or None if failed.

        Raises:
            MessageNotFoundError: If the message to answer isn't found; nothing is sent.
        """
        if quoted_message_id is None:
            result = self.client.direct_answer(thread_id=int(thread_id), text=text)
        else:
            quoted = self._find_message(thread_id, quoted_message_id)
            quoted.client_context = _client_context(quoted)
            result = self.client.direct_send(
                text, thread_ids=[int(thread_id)], reply_to_message=quoted
            )
        if result:
            return _convert_message(result, thread_id)
        return None

    def get_messages(self, thread_id: str, amount: int = 20) -> list[DirectMessage]:
        """Get messages from a thread.

        Args:
            thread_id: ID of the thread.
            amount: Maximum number of messages to fetch.

        Returns:
            list[DirectMessage]: List of message models.
        """
        # Fetch thread to get user info for sender lookup and seen status
        thread = self._retry_on_rate_limit(
            self.client.direct_thread, thread_id=int(thread_id), amount=amount
        )
        users = [_convert_user(user) for user in thread.users] if thread.users else []
        users_by_id = {u.user_id: u for u in users}
        last_seen_at = getattr(thread, "last_seen_at", None)

        messages = thread.messages or []
        return [
            _convert_message(msg, thread_id, users_by_id, last_seen_at, self._viewer_id)
            for msg in messages
        ]

    def get_history(self, thread_id: str, cursor: str | None = None) -> HistoryPage:
        """One page of a thread's history, newest first.

        A rate limit is raised at once, not waited out: whoever reads a whole history has
        to slow down.

        Args:
            thread_id: ID of the thread.
            cursor: The next_cursor of the page before; None starts at the newest.

        Returns:
            HistoryPage: The thread with the page's messages, and where the next one starts.
        """
        page = history.page(self.client.private_request, thread_id, cursor)
        thread = _convert_thread(page.thread, include_messages=True, viewer_id=self._viewer_id)
        return HistoryPage(thread=thread, next_cursor=page.next_cursor)

    def get_inbox(self, cursor: str | None = None, *, pending: bool = False) -> InboxPage:
        """One page of the chats, newest first; a rate limit is raised at once.

        Args:
            cursor: The next_cursor of the page before; None starts at the newest.
            pending: The message requests in place of the inbox.

        Returns:
            InboxPage: The threads without messages, and where the next page starts.
        """
        page = inbox.page(self.client, cursor, pending=pending)
        threads = [_convert_thread(thread, viewer_id=self._viewer_id) for thread in page.threads]
        return InboxPage(threads=threads, next_cursor=page.next_cursor)

    def get_seq_id(self) -> int:
        """Get the Iris sequence ID for MQTT subscription.

        Returns:
            The current seq_id from Instagram's direct_v2/inbox/ endpoint.
        """
        result = self._retry_on_rate_limit(
            self.client.private_request, "direct_v2/inbox/", params={"limit": "1"}
        )
        return int(result.get("seq_id", 0))

    def get_iris_info(self) -> dict[str, Any]:
        """Get Iris subscription info from the inbox endpoint.

        Returns:
            Dict with 'seq_id', 'snapshot_at_ms', and 'app_version'.
        """
        result = self._retry_on_rate_limit(
            self.client.private_request, "direct_v2/inbox/", params={"limit": "1"}
        )
        return {
            "seq_id": int(result.get("seq_id", 0)),
            "snapshot_at_ms": int(result.get("snapshot_at_ms", 0)),
            "app_version": self.client.device_settings.get("app_version", self._app_version),
        }

    def new_send_token(self) -> str:
        """A token to send a message under, in the form instagrapi draws them."""
        return str(self.client.generate_mutation_token())

    def find_sent(self, thread_id: str, token: str) -> DirectMessage | None:
        """The message sent under a token, if it is among the newest of its thread.

        One request, and a rate limit is raised at once: a send is waiting for this.

        Args:
            thread_id: ID of the thread.
            token: The token (client_context) it was sent under.

        Returns:
            DirectMessage: The message, or None when it isn't there.
        """
        for message in history.page(self.client.private_request, thread_id).thread.messages:
            if _client_context(message) == token:
                return _convert_message(message, thread_id)
        return None

    def delete_message(self, thread_id: str, message_id: str) -> bool:
        """Delete a message from a thread.

        Args:
            thread_id: ID of the thread.
            message_id: ID of the message to delete.

        Returns:
            bool: True if successful.
        """
        return bool(
            self.client.direct_message_delete(thread_id=int(thread_id), message_id=int(message_id))
        )

    def react(self, thread_id: str, message_id: str, emoji: str, *, remove: bool = False) -> bool:
        """Add or remove the viewer's emoji reaction on a message.

        Args:
            thread_id: ID of the thread.
            message_id: ID of the message to react to.
            emoji: The emoji (for a removal: the one being removed).
            remove: Remove the reaction instead of adding it.

        Returns:
            bool: True if successful.
        """
        action = self.client.direct_delete_reaction if remove else self.client.direct_send_reaction
        return bool(self._retry_on_rate_limit(action, int(thread_id), int(message_id), emoji=emoji))

    def mark_seen(self, thread_id: str, message_id: str) -> bool:
        """Send a read receipt up to a message.

        Args:
            thread_id: ID of the thread.
            message_id: ID of the newest message being marked seen.

        Returns:
            bool: True if successful.
        """
        return bool(
            self._retry_on_rate_limit(
                self.client.direct_message_seen, int(thread_id), int(message_id)
            )
        )

    def share_details(self, share: Share) -> Share:
        """Fill in a share's caption and author from its media (one API call).

        Share cards come without the caption. Profiles and link cards have no media.

        Args:
            share: A share from a message.

        Returns:
            Share: The same share with caption and author filled in where known.
        """
        if not share.media_id or share.kind in {"profile", "card"}:
            return share
        media = self._retry_on_rate_limit(self.client.media_info_v1, share.media_id)
        return _with_media(share, media)

    def open_share(self, thread_id: str, message_id: str, folder: Path) -> tuple[Share, list[Path]]:
        """Download everything in a shared reel, post or story.

        Args:
            thread_id: ID of the thread.
            message_id: ID of the message with the share.
            folder: Where to save the files.

        Returns:
            The share with its caption, and the downloaded photos and videos in order.

        Raises:
            InstagramClientError: If the message isn't a share of a reel, post or story.
        """
        item = self._retry_on_rate_limit(self._find_message, thread_id, message_id)
        share = share_from_message(item)
        if share is None or not share.media_id:
            msg = f"message {message_id} ({item.item_type}) isn't a shared reel, post or story"
            raise InstagramClientError(msg)
        media = self._retry_on_rate_limit(self.client.media_info_v1, share.media_id)
        files = []
        for number, part in enumerate(media.resources or [media], start=1):
            url = part.video_url or part.thumbnail_url
            if url:
                files.append(save_url(str(url), folder, _share_stem(thread_id, message_id, number)))
        return _with_media(share, media), files

    def _find_message(
        self, thread_id: str, message_id: str, cursor: str | None = None
    ) -> IGDirectMessage:
        """A message among the latest 100 of its thread, or the 100 from a cursor on."""
        item = history.find(self.client.private_request, thread_id, message_id, cursor)
        if item is None:
            msg = f"message {message_id} not found in this thread"
            raise MessageNotFoundError(msg)
        return item

    def download_message_media(
        self,
        thread_id: str,
        message_id: str,
        folder: Path,
        ephemeral_folder: Path | None = None,
    ) -> Path:
        """Download the photo, video or voice clip of a message.

        Disappearing photos are saved like any photo while ``PERMANENT_MEDIA`` is on. With
        it off, only "keep in chat" ones are: view-once and replayable ones then go into
        ``ephemeral_folder`` (owner-only, swept by the caller) or are refused without one.

        Args:
            thread_id: ID of the thread.
            message_id: ID of the message with the media.
            folder: Where to save the file.
            ephemeral_folder: Where view-once/replayable media may go, temporarily.

        Returns:
            Path: The downloaded file.

        Raises:
            InstagramClientError: If the message isn't found, is view-once without an
                ephemeral folder, or has no media.
        """
        item = self._retry_on_rate_limit(self._find_message, thread_id, message_id)
        ephemeral = False
        if _disappears(item) and not self.PERMANENT_MEDIA:
            if ephemeral_folder is None:
                msg = "view-once media is only downloaded into a temporary folder"
                raise InstagramClientError(msg)
            folder, ephemeral = ephemeral_folder, True
        url = _media_url(item)
        if not url:
            raise NoMediaError(message_id, item.item_type)
        stem = media_stem(thread_id, message_id)
        return _save_privately(url, folder, stem) if ephemeral else save_url(url, folder, stem)

    def fetch_media(
        self,
        thread_id: str,
        message_id: str,
        folder: Path,
        temporary_folder: Path,
        cursor: str | None = None,
    ) -> Path:
        """Download what a message shows, for somebody who asks for it once.

        A rate limit is raised at once: that somebody is waiting for the answer.

        It goes into the temporary folder, which is owner-only and swept by the caller. Not
        so view-once and replayable media while ``PERMANENT_MEDIA`` is on: that is kept,
        since Instagram may not hand it out again.

        Args:
            thread_id: ID of the thread.
            message_id: ID of the message.
            folder: Where media is kept.
            temporary_folder: Where the rest goes.
            cursor: The history cursor of the page the message is on; None for a new one.

        Returns:
            Path: Its photo, video or voice clip, or else the cover of what it shares.

        Raises:
            MessageNotFoundError: If the message isn't found.
            NoMediaError: If it shows nothing, or Instagram doesn't give it any more.
            DownloadError: If the file could not be fetched.
        """
        item = self._find_message(thread_id, message_id, cursor)
        share = share_from_message(item)
        url = _media_url(item) or (share.preview_url if share else None)
        if not url:
            raise NoMediaError(message_id, item.item_type)
        stem = media_stem(thread_id, message_id)
        if _disappears(item) and self.PERMANENT_MEDIA:
            return save_url(url, folder, stem)
        return _save_privately(url, temporary_folder, stem)

    def send_voice(self, path: Path, thread_id: str) -> DirectMessage | None:
        """Send an audio file as a voice message.

        Instagram only accepts AAC in an MP4 container, so anything else is
        converted with ffmpeg first.

        Args:
            path: Path to the audio file.
            thread_id: ID of the thread.

        Returns:
            DirectMessage: The sent message, or None if failed.
        """
        with tempfile.TemporaryDirectory() as tmp:
            clip = path if path.suffix.lower() == ".m4a" else to_m4a(path, Path(tmp))
            result = self.client.direct_send_voice(path=clip, thread_ids=[int(thread_id)])
        if result:
            return _convert_message(result, thread_id)
        return None

    # Media operations
    def send_photo(
        self,
        path: Path,
        user_ids: list[str] | None = None,
        thread_ids: list[str] | None = None,
    ) -> DirectMessage | None:
        """Send a photo to users or threads.

        Args:
            path: Path to the photo file.
            user_ids: List of user IDs to send to.
            thread_ids: List of thread IDs to send to.

        Returns:
            DirectMessage: The sent message, or None if failed.
        """
        user_ids_int = [int(uid) for uid in user_ids] if user_ids else None
        thread_ids_int = [int(tid) for tid in thread_ids] if thread_ids else None

        result = self.client.direct_send_photo(
            path=path,
            user_ids=user_ids_int,
            thread_ids=thread_ids_int,
        )
        if result:
            tid = str(result.thread_id) if hasattr(result, "thread_id") else ""
            return _convert_message(result, tid)
        return None

    def send_video(
        self,
        path: Path,
        user_ids: list[str] | None = None,
        thread_ids: list[str] | None = None,
    ) -> DirectMessage | None:
        """Send a video to users or threads.

        Args:
            path: Path to the video file.
            user_ids: List of user IDs to send to.
            thread_ids: List of thread IDs to send to.

        Returns:
            DirectMessage: The sent message, or None if failed.
        """
        user_ids_int = [int(uid) for uid in user_ids] if user_ids else None
        thread_ids_int = [int(tid) for tid in thread_ids] if thread_ids else None

        result = self.client.direct_send_video(
            path=path,
            user_ids=user_ids_int,
            thread_ids=thread_ids_int,
        )
        if result:
            tid = str(result.thread_id) if hasattr(result, "thread_id") else ""
            return _convert_message(result, tid)
        return None

    def send_disappearing(self, path: Path, thread_id: str, view_mode: ViewMode) -> str | None:
        """Send a photo or video as view once or allow replay.

        Args:
            path: The photo or mp4 video.
            thread_id: The thread to send it to.
            view_mode: ``"once"`` or ``"replayable"``.

        Returns:
            The new message's id, when Instagram returns one.
        """
        result = send_disappearing(self.client, thread_id, path, view_mode)
        payload = result.get("payload")
        item_id = payload.get("item_id") if isinstance(payload, dict) else None
        return str(item_id) if item_id else None

    def share_media(
        self,
        media_id: str,
        user_ids: list[str] | None = None,
        thread_ids: list[str] | None = None,
    ) -> DirectMessage | None:
        """Share a media post to users or threads.

        Args:
            media_id: ID of the media to share.
            user_ids: List of user IDs to send to.
            thread_ids: List of thread IDs to send to.

        Returns:
            DirectMessage: The sent message, or None if failed.
        """
        user_ids_int = [int(uid) for uid in user_ids] if user_ids else []
        thread_ids_int = [int(tid) for tid in thread_ids] if thread_ids else None

        result = self.client.direct_media_share(
            media_id=media_id,
            user_ids=user_ids_int,
            thread_ids=thread_ids_int,
        )
        return _convert_message(result, str(result.thread_id or "")) if result else None

    def share_profile(
        self,
        user_id: str,
        target_user_ids: list[str] | None = None,
        thread_ids: list[str] | None = None,
    ) -> DirectMessage | None:
        """Share a user profile to users or threads.

        Args:
            user_id: ID of the user profile to share.
            target_user_ids: List of user IDs to send to.
            thread_ids: List of thread IDs to send to.

        Returns:
            DirectMessage: The sent message, or None if failed.
        """
        target_ids_int = [int(uid) for uid in target_user_ids] if target_user_ids else []
        thread_ids_int = [int(tid) for tid in thread_ids] if thread_ids else None

        result = self.client.direct_profile_share(
            user_id=int(user_id),
            user_ids=target_ids_int,
            thread_ids=thread_ids_int,
        )
        return _convert_message(result, str(result.thread_id or "")) if result else None


SUFFIXES = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
    "image/heic": ".heic",
    "video/mp4": ".mp4",
    "audio/mp4": ".m4a",
    "audio/mpeg": ".mp3",
    "audio/ogg": ".ogg",
}


def _with_media(share: Share, media: Any) -> Share:
    """A share with the caption and author its media reports, where it lacked them."""
    user = getattr(media, "user", None)
    return dataclasses.replace(
        share,
        caption=share.caption or media.caption_text or None,
        author=share.author or getattr(user, "username", None),
    )


def media_stem(thread_id: str, message_id: str) -> str:
    """The name, without its suffix, a message's media is saved under."""
    return f"{thread_id[-6:]}-{message_id}"


def _share_stem(thread_id: str, message_id: str, number: int | str) -> str:
    return f"{media_stem(thread_id, message_id)}-{number}"


def share_downloads(folder: Path, thread_id: str, message_id: str) -> list[Path]:
    """The photos and videos open_share already saved for a message, in order."""
    found = folder.glob(f"{_share_stem(thread_id, message_id, '*')}.*")
    parts = [p for p in found if p.stem.rpartition("-")[2].isdigit() and p.suffix != ".m4a"]
    return sorted(parts, key=lambda path: int(path.stem.rpartition("-")[2]))


def save_url(url: str, folder: Path, stem: str) -> Path:
    """Download a URL to ``folder/stem`` plus the suffix its content type implies.

    Raises:
        DownloadError: If it could not be fetched, or is larger than ``MAX_DOWNLOAD_BYTES``.
    """
    part = folder / f".{uuid.uuid4().hex}.part"  # so nobody ever reads half a file
    try:
        with httpx2.stream("GET", url, timeout=60, follow_redirects=True) as response:
            response.raise_for_status()
            folder.mkdir(parents=True, exist_ok=True)
            _write_capped(response.iter_bytes(), part)
            suffix = _suffix_for(response.headers.get("content-type", ""), url)
            return part.replace(folder / f"{stem}{suffix}")
    except httpx2.HTTPError as exc:  # its own words hold the link
        msg = f"the file could not be fetched: {type(exc).__name__}"
        raise DownloadError(msg) from exc
    finally:
        part.unlink(missing_ok=True)


def _write_capped(chunks: Iterable[bytes], path: Path) -> None:
    """Write a download piece by piece: a long video never sits in memory as a whole."""
    size = 0
    with path.open("wb") as file:
        for chunk in chunks:
            size += len(chunk)
            if size > MAX_DOWNLOAD_BYTES:
                msg = f"the file is larger than {MAX_DOWNLOAD_BYTES // 1024**2} MiB"
                raise DownloadError(msg)
            file.write(chunk)


def _save_privately(url: str, folder: Path, stem: str) -> Path:
    """Download a URL into a folder that is closed to others before the file is written."""
    folder.mkdir(parents=True, exist_ok=True)
    folder.chmod(0o700)
    path = save_url(url, folder, stem)
    path.chmod(0o600)
    return path


def _suffix_for(content_type: str, url: str) -> str:
    """File suffix from the response type, else from the URL path."""
    known = SUFFIXES.get(content_type.split(";", 1)[0].strip())
    if known:
        return known
    return Path(httpx2.URL(url).path).suffix or ".bin"


def _convert_reactions(reactions: Any) -> list[Reaction]:
    """Emoji reactions on a message; a plain double-tap like counts as ❤️."""
    if reactions is None:
        return []
    found = [Reaction(user_id=str(r.sender_id), emoji=r.emoji) for r in reactions.emojis or []]
    for like in reactions.likes or []:
        sender = like.get("sender_id") if isinstance(like, dict) else None
        if sender is not None:
            found.append(Reaction(user_id=str(sender), emoji="❤️"))
    return found


def _disappears(item: IGDirectMessage) -> bool:
    """Whether a message is a view-once or replayable photo or video."""
    return item.item_type == "raven_media" and _view_mode(item) != "permanent"


def _media_url(item: IGDirectMessage) -> str | None:
    """Where a message's photo, video or voice clip lies, if it has one."""
    if item.item_type == "raven_media":
        return _visual_media_url(item.visual_media)
    media = item.media
    url = media and (media.video_url or media.audio_url or media.thumbnail_url)
    return str(url) if url else None


def _visual_media_url(visual: Any) -> str | None:
    """Best URL of a disappearing photo or video: the first video version, else image."""
    content = getattr(visual, "media", None)
    if content is None:
        return None
    if content.video_versions:
        return str(content.video_versions[0].url)
    images = content.image_versions2
    if images and images.candidates:
        return str(images.candidates[0].url)
    return None


def interactive_login() -> None:
    """Interactive login command for initial authentication.

    This function handles 2FA and challenge codes interactively via
    stdin/stdout and saves the session for later use by the MCP server.
    """
    from instagram_mcp.config import get_settings, setup_logging

    settings = get_settings()
    setup_logging(settings.log_level)

    client = InstagramClient(
        session_file=settings.instagram_session_file,
        app_version=settings.instagram_app_version,
    )

    # Delete stale session to avoid ChallengeRequired from old session data
    if settings.instagram_session_file.exists():
        print(
            f"Removing old session file: {settings.instagram_session_file}",
            file=sys.stderr,
        )
        settings.instagram_session_file.unlink()

    print("Instagram MCP - Interactive Login", file=sys.stderr)
    print(f"App version: {client.client.device_settings['app_version']}", file=sys.stderr)
    print("=" * 40, file=sys.stderr)

    def get_2fa_code() -> str:
        """Prompt for 2FA code via stdin."""
        print("2FA code required. Enter code: ", end="", file=sys.stderr)
        sys.stderr.flush()
        return input().strip()

    def get_challenge_code(username: str, choice: Any = None) -> str:
        """Prompt for Instagram challenge code via stdin."""
        print(
            f"\nChallenge required for {username}!",
            file=sys.stderr,
        )
        print(
            f"Instagram sent a security code via {choice or 'email/SMS'}.",
            file=sys.stderr,
        )
        print("Enter challenge code: ", end="", file=sys.stderr)
        sys.stderr.flush()
        return input().strip()

    # Only here can somebody type the code Instagram sends
    client.client.with_challenge_flow = True
    client.client.challenge_code_handler = get_challenge_code

    try:
        client.login(
            username=settings.instagram_username,
            password=settings.instagram_password.get_secret_value(),
            verification_code_handler=get_2fa_code,
        )
        print(
            f"\nLogin successful! Session saved to {settings.instagram_session_file}",
            file=sys.stderr,
        )
    except AuthenticationError as e:
        print(f"\nLogin failed: {e}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    interactive_login()
