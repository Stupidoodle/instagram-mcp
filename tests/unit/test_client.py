"""Unit tests for Instagram client wrapper."""

import json
from datetime import datetime
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from instagrapi import config as ig_config
from instagrapi.exceptions import (
    AccountSuspended,
    BadPassword,
    ChallengeRequired,
    ClientUnauthorizedError,
    TwoFactorRequired,
)

from instagram_mcp import history
from instagram_mcp.client import (
    AuthenticationError,
    DownloadError,
    InstagramClient,
    InstagramClientError,
    SessionChallengedError,
    SessionError,
    SessionOverError,
    _convert_message,
    _convert_thread,
    _convert_user,
    _determine_media_type,
    interactive_login,
    resolve_app_version,
    save_url,
    share_downloads,
)
from instagram_mcp.models.schemas import MediaType
from instagram_mcp.private_api import BareNotFoundError
from instagram_mcp.shares import Share
from instagram_mcp.video import FFmpegError
from tests.support.cdn import cdn


class TestConvertUser:
    def test_convert_user_basic(self, mock_ig_user: MagicMock) -> None:
        user = _convert_user(mock_ig_user)

        assert user.user_id == "123456"
        assert user.username == "test_user"
        assert user.full_name == "Test User"
        assert user.profile_pic_url == "https://example.com/pic.jpg"
        assert user.is_verified is False

    def test_convert_user_no_full_name(self, mock_ig_user: MagicMock) -> None:
        mock_ig_user.full_name = None

        user = _convert_user(mock_ig_user)

        assert user.full_name == ""

    def test_convert_user_no_profile_pic(self, mock_ig_user: MagicMock) -> None:
        mock_ig_user.profile_pic_url = None

        user = _convert_user(mock_ig_user)

        assert user.profile_pic_url is None

    def test_convert_user_verified(self, mock_ig_user: MagicMock) -> None:
        mock_ig_user.is_verified = True

        user = _convert_user(mock_ig_user)

        assert user.is_verified is True

    def test_convert_user_none_verified(self, mock_ig_user: MagicMock) -> None:
        mock_ig_user.is_verified = None

        user = _convert_user(mock_ig_user)

        assert user.is_verified is False


class TestDetermineMediaType:
    @pytest.mark.parametrize(
        ("item_type", "expected"),
        [
            ("text", MediaType.TEXT),
            ("media", MediaType.PHOTO),
            ("video", MediaType.VIDEO),
            ("voice_media", MediaType.VOICE),
            ("link", MediaType.LINK),
            ("media_share", MediaType.MEDIA_SHARE),
            ("profile", MediaType.PROFILE),
            ("clip", MediaType.REEL_SHARE),
            ("story_share", MediaType.STORY_SHARE),
            ("unknown_type", MediaType.UNKNOWN),
        ],
    )
    def test_determine_media_type(self, item_type: str, expected: MediaType) -> None:
        msg = MagicMock()
        msg.item_type = item_type

        result = _determine_media_type(msg)

        assert result == expected

    def test_determine_media_type_no_item_type(self) -> None:
        msg = MagicMock(spec=[])  # No item_type attribute

        result = _determine_media_type(msg)

        assert result == MediaType.TEXT


class TestConvertMessage:
    def test_convert_message_text(
        self, mock_ig_message: MagicMock, mock_ig_user: MagicMock
    ) -> None:
        msg = _convert_message(mock_ig_message, "123456789")

        assert msg.message_id == "111111111"
        assert msg.thread_id == "123456789"
        assert msg.sender.username == "test_user"
        assert msg.content.text == "Hello, this is a test message!"
        assert msg.content.media_type == MediaType.TEXT
        assert msg.is_sent_by_viewer is True

    def test_convert_message_reactions(self, mock_ig_message: MagicMock) -> None:
        mock_ig_message.reactions = MagicMock(
            emojis=[MagicMock(sender_id=42, emoji="🩷")],
            likes=[{"sender_id": 43, "timestamp": 1}, "unexpected"],
        )

        msg = _convert_message(mock_ig_message, "123456789")

        assert [(r.user_id, r.emoji) for r in msg.reactions] == [("42", "🩷"), ("43", "❤️")]

    def test_convert_message_shared_reel(self, mock_ig_message: MagicMock) -> None:
        card = {
            "header_title_text": "someone.cooks",
            "target_url": "https://www.instagram.com/reel/ABC/?id=1_2",
            "preview_url_info": {"url": "https://cdn.test/c.jpg"},
        }
        mock_ig_message.text = None
        mock_ig_message.item_type = "xma_clip"
        mock_ig_message.raw_xma = {"xma_clip": [card]}

        content = _convert_message(mock_ig_message, "123456789").content

        assert content.media_type == MediaType.REEL_SHARE
        assert content.media_url == "https://cdn.test/c.jpg"
        assert content.share is not None
        assert (content.share.kind, content.share.author) == ("reel", "someone.cooks")

    def test_convert_message_without_reactions(self, mock_ig_message: MagicMock) -> None:
        assert _convert_message(mock_ig_message, "123456789").reactions == []

    def test_convert_message_no_text(self, mock_ig_message: MagicMock) -> None:
        mock_ig_message.text = None
        mock_ig_message.item_type = "media"

        msg = _convert_message(mock_ig_message, "123456789")

        assert msg.content.text is None
        assert msg.content.media_type == MediaType.PHOTO

    def test_convert_message_with_link(self, mock_ig_message: MagicMock) -> None:
        mock_ig_message.text = None
        mock_ig_message.item_type = "link"
        mock_ig_message.link = MagicMock(text="survey: https://example.com/s")
        mock_ig_message.link.link_context.link_url = (
            "https://l.instagram.com/?u=https%3A%2F%2Fexample.com%2Fs&e=x"
        )
        mock_ig_message.link.link_context.link_title = "Survey"

        msg = _convert_message(mock_ig_message, "123456789")

        assert msg.content.text == "survey: https://example.com/s"
        assert msg.content.link_url == "https://example.com/s"
        assert msg.content.link_title == "Survey"

    def test_convert_message_with_media(self, mock_ig_message: MagicMock) -> None:
        mock_ig_message.media = MagicMock()
        mock_ig_message.media.thumbnail_url = "https://example.com/media.jpg"

        msg = _convert_message(mock_ig_message, "123456789")

        assert msg.content.media_url == "https://example.com/media.jpg"

    def test_convert_message_no_user(self, mock_ig_message: MagicMock) -> None:
        mock_ig_message.user = None
        mock_ig_message.user_id = None
        mock_ig_message.is_sent_by_viewer = False

        msg = _convert_message(mock_ig_message, "123456789")

        assert msg.sender.user_id == "0"
        assert msg.sender.username == "unknown"

    def test_convert_message_is_sent_by_viewer_none(self, mock_ig_message: MagicMock) -> None:
        mock_ig_message.is_sent_by_viewer = None

        msg = _convert_message(mock_ig_message, "123456789")

        assert msg.is_sent_by_viewer is False


class TestConvertThread:
    def test_convert_thread_basic(self, mock_ig_thread: MagicMock) -> None:
        thread = _convert_thread(mock_ig_thread)

        assert thread.thread_id == "123456789"
        assert thread.thread_title == "Test Conversation"
        assert len(thread.users) == 1
        assert thread.is_group is False
        assert thread.is_muted is False
        assert thread.unread is True
        assert len(thread.messages) == 0  # Not included by default

    def test_convert_thread_with_messages(self, mock_ig_thread: MagicMock) -> None:
        thread = _convert_thread(mock_ig_thread, include_messages=True)

        assert len(thread.messages) == 1
        assert thread.messages[0].message_id == "111111111"

    def test_convert_thread_no_users(self, mock_ig_thread: MagicMock) -> None:
        mock_ig_thread.users = None

        thread = _convert_thread(mock_ig_thread)

        assert thread.users == []

    def test_convert_thread_no_title(self, mock_ig_thread: MagicMock) -> None:
        mock_ig_thread.thread_title = None

        thread = _convert_thread(mock_ig_thread)

        assert thread.thread_title == ""

    def test_convert_thread_muted(self, mock_ig_thread: MagicMock) -> None:
        mock_ig_thread.muted = True

        thread = _convert_thread(mock_ig_thread)

        assert thread.is_muted is True

    def test_convert_thread_read(self, mock_ig_thread: MagicMock) -> None:
        mock_ig_thread.read_state = 0  # read_state == 0 means read (not unread)

        thread = _convert_thread(mock_ig_thread)

        assert thread.unread is False

    def test_convert_thread_no_messages(self, mock_ig_thread: MagicMock) -> None:
        mock_ig_thread.messages = None

        thread = _convert_thread(mock_ig_thread, include_messages=True)

        assert thread.messages == []
        assert thread.message_count == 0


class TestInstagramClient:
    def test_init(self, tmp_path: Path) -> None:
        with patch("instagram_mcp.client.Client"):
            client = InstagramClient(session_file=tmp_path / "session")

        assert client.session_file == tmp_path / "session"
        assert client.is_logged_in is False

    def test_init_default_session_file(self) -> None:
        with patch("instagram_mcp.client.Client"):
            client = InstagramClient()

        assert client.session_file == Path(".instagram_session")

    def test_is_logged_in(self, instagram_client: InstagramClient) -> None:
        assert instagram_client.is_logged_in is True

        instagram_client._logged_in = False
        assert instagram_client.is_logged_in is False

    def test_load_session_no_file(self, tmp_path: Path) -> None:
        with patch("instagram_mcp.client.Client"):
            client = InstagramClient(session_file=tmp_path / "nonexistent")

        result = client.load_session()

        assert result is False

    def test_load_session_success(self, tmp_path: Path, mock_instagrapi_client: MagicMock) -> None:
        session_file = tmp_path / "session"
        session_data = {"authorization_data": {"sessionid": "test_session"}}
        session_file.write_text(json.dumps(session_data))

        with patch("instagram_mcp.client.Client", return_value=mock_instagrapi_client):
            client = InstagramClient(session_file=session_file)
            result = client.load_session()

        assert result is True
        assert client.is_logged_in is True

    def test_load_session_invalid_json(self, tmp_path: Path) -> None:
        session_file = tmp_path / "session"
        session_file.write_text("not valid json")

        with patch("instagram_mcp.client.Client"):
            client = InstagramClient(session_file=session_file)

        with pytest.raises(SessionError, match="Invalid session file format"):
            client.load_session()

    def test_load_session_keeps_file_when_unauthorized_has_no_response(
        self, tmp_path: Path
    ) -> None:
        session_file = tmp_path / "session"
        session_file.write_text(json.dumps({"authorization_data": {"sessionid": "test_session"}}))
        client = InstagramClient(session_file=session_file)
        assert client.client.last_response is None

        with (
            patch.object(
                client.client, "login_by_sessionid", side_effect=ClientUnauthorizedError()
            ),
            pytest.raises(SessionError) as exc_info,
        ):
            client.load_session()

        assert not isinstance(exc_info.value, SessionOverError)
        assert session_file.exists()

    def test_load_session_suspended_uses_suspension_wording(self, tmp_path: Path) -> None:
        session_file = tmp_path / "session"
        session_file.write_text(json.dumps({"authorization_data": {"sessionid": "test_session"}}))
        client = InstagramClient(session_file=session_file)

        with (
            patch.object(client.client, "login_by_sessionid", side_effect=AccountSuspended()),
            pytest.raises(SessionChallengedError) as exc_info,
        ):
            client.load_session()

        message = str(exc_info.value)
        assert "suspended" in message.lower()
        assert "Was this you?" not in message
        assert session_file.exists()

    def test_save_session(self, tmp_path: Path, mock_instagrapi_client: MagicMock) -> None:
        session_file = tmp_path / "session"

        with patch("instagram_mcp.client.Client", return_value=mock_instagrapi_client):
            client = InstagramClient(session_file=session_file)
            client.save_session()

        assert session_file.exists()
        # Check file permissions are restrictive
        assert (session_file.stat().st_mode & 0o777) == 0o600

    def test_login_success(self, tmp_path: Path, mock_instagrapi_client: MagicMock) -> None:
        with patch("instagram_mcp.client.Client", return_value=mock_instagrapi_client):
            client = InstagramClient(session_file=tmp_path / "session")
            client.login("test_user", "test_pass")

        assert client.is_logged_in is True
        mock_instagrapi_client.login.assert_called_once_with(
            "test_user", "test_pass", relogin=False
        )

    def test_login_bad_password(self, tmp_path: Path, mock_instagrapi_client: MagicMock) -> None:
        mock_instagrapi_client.login.side_effect = BadPassword()

        with patch("instagram_mcp.client.Client", return_value=mock_instagrapi_client):
            client = InstagramClient(session_file=tmp_path / "session")

        with pytest.raises(AuthenticationError, match="Invalid password"):
            client.login("test_user", "wrong_pass")

    def test_login_2fa_required_no_handler(
        self, tmp_path: Path, mock_instagrapi_client: MagicMock
    ) -> None:
        mock_instagrapi_client.login.side_effect = TwoFactorRequired()

        with patch("instagram_mcp.client.Client", return_value=mock_instagrapi_client):
            client = InstagramClient(session_file=tmp_path / "session")

        with pytest.raises(AuthenticationError, match="2FA required"):
            client.login("test_user", "test_pass")

    def test_login_2fa_with_handler(
        self, tmp_path: Path, mock_instagrapi_client: MagicMock
    ) -> None:
        # First call raises TwoFactorRequired, second call with code succeeds
        mock_instagrapi_client.login.side_effect = [TwoFactorRequired(), True]

        with patch("instagram_mcp.client.Client", return_value=mock_instagrapi_client):
            client = InstagramClient(session_file=tmp_path / "session")
            handler = MagicMock(return_value="123456")
            client.login("test_user", "test_pass", verification_code_handler=handler)

        assert client.is_logged_in is True
        # Second login call should have verification_code
        assert mock_instagrapi_client.login.call_count == 2

    @pytest.mark.parametrize(
        "error",
        [ChallengeRequired(), AccountSuspended(), BareNotFoundError("404 Not Found")],
    )
    def test_login_2fa_keeps_the_session_when_the_feed_fails(
        self, tmp_path: Path, mock_instagrapi_client: MagicMock, error: Exception
    ) -> None:
        mock_instagrapi_client.login.side_effect = [TwoFactorRequired(), error]

        with patch("instagram_mcp.client.Client", return_value=mock_instagrapi_client):
            client = InstagramClient(session_file=tmp_path / "session")
        with pytest.raises(AuthenticationError, match="Session was saved"):
            client.login("test_user", "test_pass", verification_code_handler=lambda: "123456")

        assert (tmp_path / "session").exists()

    def test_login_challenge_required(
        self, tmp_path: Path, mock_instagrapi_client: MagicMock
    ) -> None:
        mock_instagrapi_client.login.side_effect = ChallengeRequired()

        with patch("instagram_mcp.client.Client", return_value=mock_instagrapi_client):
            client = InstagramClient(session_file=tmp_path / "session")

        with pytest.raises(AuthenticationError, match="Challenge required"):
            client.login("test_user", "test_pass")

    def test_login_account_suspended(
        self, tmp_path: Path, mock_instagrapi_client: MagicMock
    ) -> None:
        mock_instagrapi_client.login.side_effect = AccountSuspended("suspended")

        with patch("instagram_mcp.client.Client", return_value=mock_instagrapi_client):
            client = InstagramClient(session_file=tmp_path / "session")

        with pytest.raises(AuthenticationError, match="Account suspended"):
            client.login("test_user", "test_pass")

    def test_login_or_load_session_loads(
        self, tmp_path: Path, mock_instagrapi_client: MagicMock
    ) -> None:
        session_file = tmp_path / "session"
        session_data = {"authorization_data": {"sessionid": "test"}}
        session_file.write_text(json.dumps(session_data))

        with patch("instagram_mcp.client.Client", return_value=mock_instagrapi_client):
            client = InstagramClient(session_file=session_file)
            client.login_or_load_session("test_user", "test_pass")

        # Should not call login since session was loaded
        mock_instagrapi_client.login.assert_not_called()

    def test_login_or_load_session_falls_back(
        self, tmp_path: Path, mock_instagrapi_client: MagicMock
    ) -> None:
        with patch("instagram_mcp.client.Client", return_value=mock_instagrapi_client):
            client = InstagramClient(session_file=tmp_path / "nonexistent")
            client.login_or_load_session("test_user", "test_pass")

        mock_instagrapi_client.login.assert_called_once()


class TestAppVersion:
    """The emulated app follows instagrapi's newest known version, like a real app update."""

    NEWEST = ig_config.DEFAULT_APP_VERSION
    TRIPLE = ig_config.APP_SETTINGS[ig_config.DEFAULT_APP_VERSION]
    KEYS = ("app_version", "version_code", "bloks_versioning_id")

    def _saved_session(self, path: Path, **device: str) -> dict[str, Any]:
        settings = InstagramClient(session_file=path).client.get_settings()
        settings["device_settings"] |= device
        settings["user_agent"] = f"Instagram {device.get('app_version', '')} Android (...)"
        settings["authorization_data"] = {"sessionid": "x"}
        path.write_text(json.dumps(settings))
        return settings

    def _load(self, path: Path) -> InstagramClient:
        client = InstagramClient(session_file=path)
        with patch.object(client.client, "login_by_sessionid", return_value=True):
            assert client.load_session()
        return client

    def test_resolve_defaults_to_instagrapis_newest(self) -> None:
        assert resolve_app_version() == self.NEWEST

    def test_resolve_rejects_versions_instagrapi_does_not_know(self) -> None:
        with pytest.raises(ValueError, match="instagrapi knows"):
            resolve_app_version("415.0.0.36.76")

    def test_fresh_client_runs_the_full_newest_triple(self, tmp_path: Path) -> None:
        client = InstagramClient(session_file=tmp_path / "s.json")
        for key in self.KEYS:
            assert client.client.device_settings[key] == self.TRIPLE[key]
        assert self.NEWEST in client.client.user_agent

    def test_old_session_is_upgraded_on_load_and_saved(self, tmp_path: Path) -> None:
        session = tmp_path / "s.json"
        before = self._saved_session(session, app_version="415.0.0.36.76", version_code="1")
        client = self._load(session)
        for key in self.KEYS:
            assert client.client.device_settings[key] == self.TRIPLE[key]
        # Same device, only the app changed.
        assert client.client.get_settings()["uuids"] == before["uuids"]
        saved = json.loads(session.read_text())
        assert saved["device_settings"]["app_version"] == self.NEWEST
        assert self.NEWEST in saved["user_agent"]

    def test_newer_session_is_never_downgraded(self, tmp_path: Path) -> None:
        session = tmp_path / "s.json"
        self._saved_session(session, app_version="999.0.0.0.0", version_code="9")
        client = self._load(session)
        assert client.client.device_settings["app_version"] == "999.0.0.0.0"

    def test_a_pinned_known_version_is_applied(self, tmp_path: Path) -> None:
        older = next(v for v in ig_config.APP_SETTINGS if v != self.NEWEST)
        client = InstagramClient(session_file=tmp_path / "s.json", app_version=older)
        for key in self.KEYS:
            assert client.client.device_settings[key] == ig_config.APP_SETTINGS[older][key]


class TestInstagramClientThreadOperations:
    def test_get_threads(
        self, instagram_client: InstagramClient, mock_ig_thread: MagicMock
    ) -> None:
        instagram_client.client.direct_threads.return_value = [mock_ig_thread]

        threads = instagram_client.get_threads(amount=10)

        assert len(threads) == 1
        assert threads[0].thread_id == "123456789"
        instagram_client.client.direct_threads.assert_called_once_with(amount=10)

    def test_get_thread(self, instagram_client: InstagramClient, mock_ig_thread: MagicMock) -> None:
        instagram_client.client.direct_thread.return_value = mock_ig_thread

        thread = instagram_client.get_thread("123456789", amount=20)

        assert thread.thread_id == "123456789"
        assert len(thread.messages) == 1
        instagram_client.client.direct_thread.assert_called_once_with(
            thread_id=int("123456789"), amount=20
        )

    def test_get_pending_threads(
        self, instagram_client: InstagramClient, mock_ig_thread: MagicMock
    ) -> None:
        instagram_client.client.direct_pending_inbox.return_value = [mock_ig_thread]

        threads = instagram_client.get_pending_threads()

        assert len(threads) == 1
        instagram_client.client.direct_pending_inbox.assert_called_once()

    def test_search_threads(
        self, instagram_client: InstagramClient, mock_ig_thread: MagicMock
    ) -> None:
        # search_threads fetches all threads and filters locally by username/title
        instagram_client.client.direct_threads.return_value = [mock_ig_thread]

        threads = instagram_client.search_threads("test")

        assert len(threads) == 1
        instagram_client.client.direct_threads.assert_called_once_with(amount=50)

    def test_hide_thread(self, instagram_client: InstagramClient) -> None:
        instagram_client.client.direct_thread_hide.return_value = True

        result = instagram_client.hide_thread("123456789")

        assert result is True
        instagram_client.client.direct_thread_hide.assert_called_once_with(
            thread_id=int("123456789")
        )

    def test_mark_thread_unread(self, instagram_client: InstagramClient) -> None:
        instagram_client.client.direct_thread_mark_unread.return_value = True

        result = instagram_client.mark_thread_unread("123456789")

        assert result is True

    def test_mute_thread(self, instagram_client: InstagramClient) -> None:
        instagram_client.client.direct_thread_mute.return_value = True

        result = instagram_client.mute_thread("123456789")

        assert result is True

    def test_unmute_thread(self, instagram_client: InstagramClient) -> None:
        instagram_client.client.direct_thread_unmute.return_value = True

        result = instagram_client.unmute_thread("123456789")

        assert result is True


class TestInstagramClientMessageOperations:
    def test_send_message_to_users(
        self, instagram_client: InstagramClient, mock_ig_message: MagicMock
    ) -> None:
        mock_ig_message.thread_id = "123456789"
        instagram_client.client.direct_send.return_value = mock_ig_message

        result = instagram_client.send_message("Hello", user_ids=["123"])

        assert result is not None
        assert result.message_id == "111111111"
        instagram_client.client.direct_send.assert_called_once_with(
            text="Hello", user_ids=[123], thread_ids=None
        )

    def test_send_message_to_threads(
        self, instagram_client: InstagramClient, mock_ig_message: MagicMock
    ) -> None:
        mock_ig_message.thread_id = "123456789"
        instagram_client.client.direct_send.return_value = mock_ig_message

        result = instagram_client.send_message("Hello", thread_ids=["123456789"])

        assert result is not None
        instagram_client.client.direct_send.assert_called_once_with(
            text="Hello", user_ids=None, thread_ids=[int("123456789")]
        )

    def test_send_message_failure(self, instagram_client: InstagramClient) -> None:
        instagram_client.client.direct_send.return_value = None

        result = instagram_client.send_message("Hello", user_ids=["123"])

        assert result is None

    def test_reply_to_thread(
        self, instagram_client: InstagramClient, mock_ig_message: MagicMock
    ) -> None:
        instagram_client.client.direct_answer.return_value = mock_ig_message

        result = instagram_client.reply_to_thread("123456789", "Reply")

        assert result is not None
        instagram_client.client.direct_answer.assert_called_once_with(
            thread_id=int("123456789"), text="Reply"
        )

    def test_get_messages(
        self, instagram_client: InstagramClient, mock_ig_thread: MagicMock
    ) -> None:
        # get_messages fetches the thread first to get user info for sender lookup
        instagram_client.client.direct_thread.return_value = mock_ig_thread

        messages = instagram_client.get_messages("123456789", amount=20)

        assert len(messages) == 1
        instagram_client.client.direct_thread.assert_called_once_with(
            thread_id=int("123456789"), amount=20
        )

    def test_delete_message(self, instagram_client: InstagramClient) -> None:
        instagram_client.client.direct_message_delete.return_value = True

        result = instagram_client.delete_message("123456789", "111111111")

        assert result is True
        instagram_client.client.direct_message_delete.assert_called_once_with(
            thread_id=int("123456789"), message_id=int("111111111")
        )


class TestInstagramClientMediaOperations:
    def test_send_photo(
        self, instagram_client: InstagramClient, mock_ig_message: MagicMock, tmp_path: Path
    ) -> None:
        mock_ig_message.thread_id = "123456789"
        instagram_client.client.direct_send_photo.return_value = mock_ig_message
        photo_path = tmp_path / "photo.jpg"
        photo_path.touch()

        result = instagram_client.send_photo(photo_path, user_ids=["123"])

        assert result is not None
        instagram_client.client.direct_send_photo.assert_called_once()

    def test_send_video(
        self, instagram_client: InstagramClient, mock_ig_message: MagicMock, tmp_path: Path
    ) -> None:
        mock_ig_message.thread_id = "123456789"
        instagram_client.client.direct_send_video.return_value = mock_ig_message
        video_path = tmp_path / "video.mp4"
        video_path.touch()

        result = instagram_client.send_video(video_path, user_ids=["123"])

        assert result is not None
        instagram_client.client.direct_send_video.assert_called_once()

    def test_share_media(
        self, instagram_client: InstagramClient, mock_ig_message: MagicMock
    ) -> None:
        instagram_client.client.direct_media_share.return_value = mock_ig_message

        result = instagram_client.share_media("333333333", user_ids=["123"])

        assert result is not None
        instagram_client.client.direct_media_share.assert_called_once()

    def test_share_profile(
        self, instagram_client: InstagramClient, mock_ig_message: MagicMock
    ) -> None:
        instagram_client.client.direct_profile_share.return_value = mock_ig_message

        result = instagram_client.share_profile("444444444", target_user_ids=["123"])

        assert result is not None
        instagram_client.client.direct_profile_share.assert_called_once()


class TestInteractiveLogin:
    def test_interactive_login_success(self, mock_settings: MagicMock) -> None:
        with (
            patch("instagram_mcp.config.get_settings", return_value=mock_settings),
            patch("instagram_mcp.config.setup_logging"),
            patch("instagram_mcp.client.InstagramClient") as mock_client_class,
        ):
            mock_client = MagicMock()
            mock_client_class.return_value = mock_client

            interactive_login()

            mock_client.login.assert_called_once()
            assert mock_client.client.with_challenge_flow is True

    def test_interactive_login_failure(self, mock_settings: MagicMock) -> None:
        with (
            patch("instagram_mcp.config.get_settings", return_value=mock_settings),
            patch("instagram_mcp.config.setup_logging"),
            patch("instagram_mcp.client.InstagramClient") as mock_client_class,
            pytest.raises(SystemExit) as exc_info,
        ):
            mock_client = MagicMock()
            mock_client.login.side_effect = AuthenticationError("Failed")
            mock_client_class.return_value = mock_client

            interactive_login()

        assert exc_info.value.code == 1


class TestRetryOnRateLimit:
    """Tests for _retry_on_rate_limit exponential backoff."""

    def test_retries_on_467_then_succeeds(self, instagram_client: InstagramClient) -> None:
        """Test that 467 errors trigger retry and eventual success."""
        mock_thread = MagicMock()
        mock_thread.users = []
        mock_thread.messages = []
        mock_thread.last_seen_at = None

        instagram_client.client.direct_thread.side_effect = [
            Exception("467 Client Error: - for url: https://..."),
            Exception("467 Client Error: - for url: https://..."),
            mock_thread,
        ]

        with patch("instagram_mcp.client.time.sleep") as mock_sleep:
            messages = instagram_client.get_messages("123456789", amount=5)

        assert messages == []
        assert instagram_client.client.direct_thread.call_count == 3
        # Backoff: 1s, 2s
        assert mock_sleep.call_count == 2
        mock_sleep.assert_any_call(1)
        mock_sleep.assert_any_call(2)

    def test_backoff_caps_at_30_seconds(self, instagram_client: InstagramClient) -> None:
        """Test that backoff delay caps at 30s and retries cap at 5."""
        mock_thread = MagicMock()
        mock_thread.users = []
        mock_thread.messages = []
        mock_thread.last_seen_at = None

        # 4 failures then success (within max_retries=5)
        instagram_client.client.direct_thread.side_effect = [
            *[Exception("467 Client Error") for _ in range(4)],
            mock_thread,
        ]

        with patch("instagram_mcp.client.time.sleep") as mock_sleep:
            instagram_client.get_messages("123456789", amount=5)

        assert mock_sleep.call_count == 4
        delays = [call.args[0] for call in mock_sleep.call_args_list]
        assert delays == [1, 2, 4, 8]

    def test_max_retries_exceeded_raises(self, instagram_client: InstagramClient) -> None:
        """Test that after 5 retries the error is raised, not retried forever."""
        instagram_client.client.direct_thread.side_effect = [
            Exception("467 Client Error") for _ in range(10)
        ]

        with (
            patch("instagram_mcp.client.time.sleep"),
            pytest.raises(Exception, match="467 Client Error"),
        ):
            instagram_client.get_messages("123456789", amount=5)

        # 1 initial + 5 retries = 6 total calls
        assert instagram_client.client.direct_thread.call_count == 6

    def test_timeout_errors_are_retried(self, instagram_client: InstagramClient) -> None:
        """Test that request timeouts are retried like rate limits."""
        mock_thread = MagicMock()
        mock_thread.users = []
        mock_thread.messages = []
        mock_thread.last_seen_at = None

        instagram_client.client.direct_thread.side_effect = [
            Exception("Read timed out"),
            mock_thread,
        ]

        with patch("instagram_mcp.client.time.sleep"):
            messages = instagram_client.get_messages("123456789", amount=5)

        assert messages == []
        assert instagram_client.client.direct_thread.call_count == 2

    def test_non_rate_limit_errors_raise_immediately(
        self, instagram_client: InstagramClient
    ) -> None:
        """Test that non-467/429/timeout errors are not retried."""
        instagram_client.client.direct_thread.side_effect = Exception("Connection refused")

        with pytest.raises(Exception, match="Connection refused"):
            instagram_client.get_messages("123456789", amount=5)

        assert instagram_client.client.direct_thread.call_count == 1

    def test_an_id_with_these_digits_is_no_rate_limit(
        self, instagram_client: InstagramClient
    ) -> None:
        error = Exception("404 Client Error for url: https://x/threads/34028236684294670")
        instagram_client.client.direct_thread.side_effect = error
        with pytest.raises(Exception, match="404"):
            instagram_client.get_messages("123456789")
        assert instagram_client.client.direct_thread.call_count == 1

    def test_retries_on_429(self, instagram_client: InstagramClient) -> None:
        """Test that HTTP 429 also triggers retry."""
        mock_thread = MagicMock()
        mock_thread.users = []
        mock_thread.messages = []
        mock_thread.last_seen_at = None

        instagram_client.client.direct_thread.side_effect = [
            Exception("429 Too Many Requests"),
            mock_thread,
        ]

        with patch("instagram_mcp.client.time.sleep"):
            messages = instagram_client.get_messages("123456789", amount=5)

        assert messages == []
        assert instagram_client.client.direct_thread.call_count == 2


def _ig_message(mid: str, item_type: str, **media: str | None) -> MagicMock:
    item = MagicMock(id=mid, item_type=item_type)
    item.media = (
        MagicMock(**{"video_url": None, "audio_url": None, "thumbnail_url": None} | media)
        if media
        else None
    )
    return item


def _raven(mid: str, view_mode: str, url: str = "https://cdn/r/pic.jpg") -> MagicMock:
    item = MagicMock(id=mid, item_type="raven_media", media=None)
    item.visual_media.view_mode = view_mode
    item.visual_media.media.video_versions = None
    item.visual_media.media.image_versions2.candidates = [MagicMock(url=url)]
    return item


class TestChannelClientMethods:
    @pytest.fixture(autouse=True)
    def _chat(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The messages a thread holds, for what looks one up."""
        self.chat: list[MagicMock] = []

        def find(
            _request: Any, _thread_id: str, message_id: str, _cursor: str | None
        ) -> MagicMock | None:
            return next((m for m in self.chat if m.id == message_id), None)

        monkeypatch.setattr(history, "find", find)

    def test_react_and_remove(self, instagram_client: InstagramClient) -> None:
        ig = instagram_client.client
        ig.direct_send_reaction.return_value = True
        ig.direct_delete_reaction.return_value = True
        assert instagram_client.react("111", "222", "🔥") is True
        ig.direct_send_reaction.assert_called_once_with(111, 222, emoji="🔥")
        assert instagram_client.react("111", "222", "🔥", remove=True) is True
        ig.direct_delete_reaction.assert_called_once_with(111, 222, emoji="🔥")

    def test_mark_seen(self, instagram_client: InstagramClient) -> None:
        instagram_client.client.direct_message_seen.return_value = True
        assert instagram_client.mark_seen("111", "222") is True
        instagram_client.client.direct_message_seen.assert_called_once_with(111, 222)

    def test_share_details_fill_the_caption(self, instagram_client: InstagramClient) -> None:
        media = MagicMock(caption_text="so good", user=MagicMock(username="poster"))
        instagram_client.client.media_info_v1.return_value = media
        reel = Share(kind="reel", media_id="111")
        assert instagram_client.share_details(reel) == Share(
            kind="reel", media_id="111", caption="so good", author="poster"
        )
        instagram_client.client.media_info_v1.assert_called_once_with("111")

    def test_share_details_skip_what_has_no_media(self, instagram_client: InstagramClient) -> None:
        for share in (Share(kind="reel"), Share(kind="profile", media_id="1")):
            assert instagram_client.share_details(share) is share
        instagram_client.client.media_info_v1.assert_not_called()

    def test_open_share_downloads_every_part(
        self, instagram_client: InstagramClient, tmp_path: Path
    ) -> None:
        card = {"header_title_text": "poster", "target_url": "https://www.instagram.com/p/A/"}
        item = MagicMock(id="9", item_type="xma_media_share", raw_xma={"xma_media_share": [card]})
        item.raw_xma["xma_media_share"][0]["serialized_content_ref"] = (
            '{"fetch_params": {"media_igid": "111"}}'
        )
        self.chat.append(item)
        media = MagicMock(
            caption_text="two pics",
            user=MagicMock(username="poster"),
            resources=[
                MagicMock(video_url=None, thumbnail_url="https://cdn/1.jpg"),
                MagicMock(video_url="https://cdn/2.mp4", thumbnail_url="https://cdn/2.jpg"),
            ],
        )
        instagram_client.client.media_info_v1.return_value = media
        with patch("instagram_mcp.client.save_url", side_effect=lambda _url, f, s: f / s) as save:
            share, files = instagram_client.open_share("123456789", "9", tmp_path)
        assert [c.args[0] for c in save.call_args_list] == [
            "https://cdn/1.jpg",
            "https://cdn/2.mp4",
        ]
        assert files == [tmp_path / "456789-9-1", tmp_path / "456789-9-2"]
        assert (share.kind, share.caption, share.media_id) == ("post", "two pics", "111")

    def test_share_downloads_finds_the_parts_in_order(self, tmp_path: Path) -> None:
        for name in ("456789-9-10.mp4", "456789-9-2.jpg", "456789-9-2-frames.jpg"):
            (tmp_path / name).touch()
        for name in ("456789-9-10.m4a", "456789-9-cover.jpg", "456789-8-1.mp4"):
            (tmp_path / name).touch()
        found = share_downloads(tmp_path, "123456789", "9")
        assert [p.name for p in found] == ["456789-9-2.jpg", "456789-9-10.mp4"]

    def test_open_share_refuses_other_messages(
        self, instagram_client: InstagramClient, tmp_path: Path
    ) -> None:
        item = MagicMock(id="9", item_type="text", raw_xma=None)
        self.chat.append(item)
        with pytest.raises(InstagramClientError, match="isn't a shared reel"):
            instagram_client.open_share("1", "9", tmp_path)

    def test_save_url(self, tmp_path: Path) -> None:
        with cdn():
            path = save_url("https://cdn/c", tmp_path / "new", "cover")
        assert path == tmp_path / "new" / "cover.jpg"
        assert path.read_bytes() == b"jpeg"

    @pytest.mark.parametrize(
        ("answer", "error"),
        [
            (cdn(iter([b"x" * 6, b"x" * 6])), "larger than"),
            (cdn(status=403), "could not be fetched: HTTPStatusError$"),  # and not its link
        ],
    )
    def test_save_url_leaves_nothing_behind(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, answer: Any, error: str
    ) -> None:
        monkeypatch.setattr("instagram_mcp.client.MAX_DOWNLOAD_BYTES", 10)
        with answer, pytest.raises(DownloadError, match=error):
            save_url("https://cdn/c", tmp_path, "cover")
        assert list(tmp_path.iterdir()) == []

    def test_download_message_media(
        self, instagram_client: InstagramClient, tmp_path: Path
    ) -> None:
        photo = _ig_message("9", "media", thumbnail_url="https://cdn/x/photo.jpg")
        self.chat.append(photo)
        with cdn() as get:
            path = instagram_client.download_message_media("123456789", "9", tmp_path / "media")
        get.assert_called_once_with(
            "GET", "https://cdn/x/photo.jpg", timeout=60, follow_redirects=True
        )
        assert path == tmp_path / "media" / "456789-9.jpg"
        assert path.read_bytes() == b"jpeg"

    def test_keep_in_chat_downloads_like_a_photo(
        self, instagram_client: InstagramClient, tmp_path: Path
    ) -> None:
        self.chat.append(_raven("9", "permanent"))
        with cdn() as get:
            path = instagram_client.download_message_media("123456789", "9", tmp_path / "media")
        get.assert_called_once_with(
            "GET", "https://cdn/r/pic.jpg", timeout=60, follow_redirects=True
        )
        assert path == tmp_path / "media" / "456789-9.jpg"

    def test_view_once_goes_to_the_ephemeral_folder_owner_only(
        self, instagram_client: InstagramClient, tmp_path: Path
    ) -> None:
        instagram_client.PERMANENT_MEDIA = False
        self.chat.append(_raven("9", "once"))
        with cdn():
            path = instagram_client.download_message_media(
                "123456789", "9", tmp_path / "media", ephemeral_folder=tmp_path / "eph"
            )
        assert path.parent == tmp_path / "eph"
        assert path.stat().st_mode & 0o777 == 0o600
        assert not (tmp_path / "media").exists()

    def test_download_prefers_video_and_url_suffix(
        self, instagram_client: InstagramClient, tmp_path: Path
    ) -> None:
        item = _ig_message(
            "9", "video", video_url="https://cdn/v/clip.mp4?x=1", thumbnail_url="https://t"
        )
        self.chat.append(item)
        with cdn(b"mp4", content_type=""):
            path = instagram_client.download_message_media("1", "9", tmp_path)
        assert path.suffix == ".mp4"

    @pytest.mark.parametrize(
        ("messages", "error"),
        [
            ([], "not found in this thread"),
            ([_ig_message("9", "raven_media", thumbnail_url="https://t")], "view-once"),
            ([_ig_message("9", "text")], "no downloadable media"),
        ],
    )
    def test_download_refusals(
        self,
        instagram_client: InstagramClient,
        tmp_path: Path,
        messages: list[MagicMock],
        error: str,
    ) -> None:
        instagram_client.PERMANENT_MEDIA = False
        self.chat.extend(messages)
        with pytest.raises(InstagramClientError, match=error):
            instagram_client.download_message_media("1", "9", tmp_path)

    def test_send_voice_m4a_as_is(self, instagram_client: InstagramClient, tmp_path: Path) -> None:
        clip = tmp_path / "v.m4a"
        clip.write_bytes(b"aac")
        sent = MagicMock(
            id="5",
            user_id="1",
            text=None,
            item_type="voice_media",
            is_sent_by_viewer=True,
            link=None,
        )
        sent.user = None
        sent.media = None
        sent.timestamp = datetime(2026, 9, 27)
        instagram_client.client.direct_send_voice.return_value = sent
        message = instagram_client.send_voice(clip, "111")
        instagram_client.client.direct_send_voice.assert_called_once_with(
            path=clip, thread_ids=[111]
        )
        assert message is not None
        assert message.message_id == "5"

    def test_send_voice_converts_with_ffmpeg(
        self, instagram_client: InstagramClient, tmp_path: Path
    ) -> None:
        clip = tmp_path / "v.ogg"
        clip.write_bytes(b"opus")
        instagram_client.client.direct_send_voice.return_value = None
        with (
            patch("instagram_mcp.video.shutil.which", return_value="/usr/bin/ffmpeg"),
            patch("instagram_mcp.video.subprocess.run") as run,
        ):
            assert instagram_client.send_voice(clip, "111") is None
        argv = run.call_args.args[0]
        assert argv[:2] == ["/usr/bin/ffmpeg", "-y"]
        assert argv[-1].endswith("v.m4a")
        sent_path = instagram_client.client.direct_send_voice.call_args.kwargs["path"]
        assert sent_path.suffix == ".m4a"

    def test_send_voice_needs_ffmpeg(
        self, instagram_client: InstagramClient, tmp_path: Path
    ) -> None:
        with (
            patch("instagram_mcp.video.shutil.which", return_value=None),
            pytest.raises(FFmpegError, match="ffmpeg is not installed"),
        ):
            instagram_client.send_voice(tmp_path / "v.wav", "111")
