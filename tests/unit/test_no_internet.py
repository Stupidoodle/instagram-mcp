"""The guard in conftest.py stands between every unit test and the real Instagram."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from instagram_mcp.client import save_url
from instagram_mcp.private_api import Client

if TYPE_CHECKING:
    from pathlib import Path


def test_the_private_api() -> None:
    with pytest.raises(pytest.fail.Exception, match="wants to reach"):
        Client(request_timeout=0).private_request("users/1/info/")


def test_the_website() -> None:
    with pytest.raises(pytest.fail.Exception, match=r"www\.instagram\.com"):
        Client(request_timeout=0).public_request("https://www.instagram.com/")


def test_a_download(tmp_path: Path) -> None:
    with pytest.raises(pytest.fail.Exception, match=r"cdn\.test"):
        save_url("https://cdn.test/p.jpg", tmp_path, "p")
