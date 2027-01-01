"""Instagram's file server, as the client's downloads see it."""

from __future__ import annotations

from contextlib import nullcontext
from typing import Any
from unittest.mock import patch

import httpx2


def cdn(content: Any = b"jpeg", content_type: str = "image/jpeg", status: int = 200) -> Any:
    """Every download answers with this while the block lasts."""
    request = httpx2.Request("GET", "https://cdn.test/p.jpg?signature=1")
    headers = {"content-type": content_type} if content_type else {}
    answer = httpx2.Response(status, content=content, headers=headers, request=request)
    return patch("instagram_mcp.client.httpx2.stream", return_value=nullcontext(answer))
