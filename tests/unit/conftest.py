"""Fixtures of the unit tests."""

from __future__ import annotations

from typing import TYPE_CHECKING
from unittest.mock import patch

import httpx2
import pytest

from instagram_mcp import bridge
from tests.support.bridge_app import Bridge

if TYPE_CHECKING:
    from collections.abc import AsyncIterator
    from pathlib import Path


@pytest.fixture
async def app(tmp_path: Path) -> AsyncIterator[Bridge]:
    """The whole bridge on a fake Instagram, with an HTTP client."""
    transport = httpx2.ASGITransport(app=bridge.build_app(), raise_app_exceptions=False)
    async with httpx2.AsyncClient(transport=transport, base_url="http://bridge") as http:
        running = Bridge(tmp_path, http)
        with patch.object(bridge, "gw", lambda: running.gateway):
            yield running
        running.stop()
