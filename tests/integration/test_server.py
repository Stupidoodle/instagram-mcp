"""Integration tests for MCP server functionality."""

from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import MagicMock, patch

import pytest

from instagram_mcp.server import create_server

if TYPE_CHECKING:
    from collections.abc import Iterator

    from instagram_mcp.config import Settings


@pytest.fixture
def patched_server() -> Iterator[SimpleNamespace]:
    """Build create_server offline: no bridge HTTP, no SSE thread."""
    bridge = MagicMock()
    bridge.self_user_id.return_value = "42"
    bridge.thread.return_value = {"thread_title": "", "users": []}
    with (
        patch("instagram_mcp.server.setup_logging"),
        patch("instagram_mcp.server.BridgeClient", return_value=bridge),
        patch("instagram_mcp.server.stream_events"),
        patch("instagram_mcp.server.threading.Thread"),
    ):
        yield SimpleNamespace(bridge=bridge)


class TestServerIntegration:
    def test_server_registers_all_tools(
        self, patched_server: SimpleNamespace, mock_settings: Settings
    ) -> None:
        """Test that all tools are properly registered with the server."""
        mcp = create_server(mock_settings)

        tool_names = {tool.name for tool in mcp._tool_manager._tools.values()}

        assert tool_names == {
            # Reading
            "list_threads",
            "get_thread",
            "search_threads",
            "get_pending_threads",
            "get_messages",
            "get_chat_log",
            # Inbox
            "hide_thread",
            "mark_thread_unread",
            "mute_thread",
            "unmute_thread",
            # Sharing
            "share_media",
            "share_profile",
            # Channel (same names as the WhatsApp channel)
            "subscribe",
            "unsubscribe",
            "list_subscriptions",
            "set_idle",
            "reply",
            "send_file",
            "send_audio",
            "send_typing",
            "mark_read",
            "download_attachment",
            "open_share",
            "transcribe_share",
            "get_message_ids",
            "unsend",
            "react",
        }


class TestToolDocstrings:
    def test_all_tools_have_docstrings(
        self, patched_server: SimpleNamespace, mock_settings: Settings
    ) -> None:
        """Test that all tools have proper docstrings (used as MCP descriptions)."""
        mcp = create_server(mock_settings)

        for tool in mcp._tool_manager._tools.values():
            assert tool.description is not None, f"Tool {tool.name} has no description"
            assert len(tool.description) > 10, f"Tool {tool.name} has too short description"
