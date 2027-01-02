"""Fixtures of the unit tests."""

from __future__ import annotations

import socket
from typing import TYPE_CHECKING, Any
from unittest.mock import patch

import curl_cffi.requests
import httpx2
import pytest

from instagram_mcp import bridge
from tests.support.bridge_app import Bridge

if TYPE_CHECKING:
    from collections.abc import AsyncIterator
    from pathlib import Path


_HERE = {None, "localhost", "127.0.0.1", "::1"}


@pytest.fixture(autouse=True)
def no_internet(monkeypatch: pytest.MonkeyPatch) -> None:
    """A test that forgets to fake something fails; it never asks the real Instagram."""
    look_up = socket.getaddrinfo

    def look_up_here(host: Any, *args: Any, **kwargs: Any) -> Any:
        if host not in _HERE:
            pytest.fail(f"this test wants to reach {host}")
        return look_up(host, *args, **kwargs)

    def refuse(_session: Any, _method: str, url: str, **_kwargs: Any) -> None:
        pytest.fail(f"this test wants to reach {url}")

    monkeypatch.setattr(socket, "getaddrinfo", look_up_here)
    # instagrapi's private API goes through curl, which looks names up itself.
    monkeypatch.setattr(curl_cffi.requests.Session, "request", refuse)


@pytest.fixture
async def app(tmp_path: Path) -> AsyncIterator[Bridge]:
    """The whole bridge on a fake Instagram, with an HTTP client."""
    transport = httpx2.ASGITransport(app=bridge.build_app(), raise_app_exceptions=False)
    async with httpx2.AsyncClient(transport=transport, base_url="http://bridge") as http:
        running = Bridge(tmp_path, http)
        with patch.object(bridge, "running", lambda: running.gateway):
            yield running
        running.stop()
