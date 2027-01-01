"""A client that goes away, at whatever moment, leaves no subscriber behind."""

from __future__ import annotations

import asyncio
import contextlib
from typing import TYPE_CHECKING, Any

import pytest
from starlette.requests import ClientDisconnect, Request

from instagram_mcp import bridge

if TYPE_CHECKING:
    from tests.support.bridge_app import Bridge


async def _connect(app: Bridge, last_id: str, gone_after: int, spec: str) -> list[str]:
    """GET /events from a client that is gone after some messages; what it got."""
    gone = asyncio.Event()
    got: list[str] = []

    async def receive() -> dict[str, Any]:
        await gone.wait()
        return {"type": "http.disconnect"}

    async def send(message: dict[str, Any]) -> None:
        if len(got) == gone_after:
            gone.set()
            if spec == "2.4":  # the server says so; before, it only tells receive()
                raise OSError
            await asyncio.sleep(1)
        got.append(message.get("body", b"").decode())

    headers = [(b"last-event-id", last_id.encode())]
    scope = {
        "type": "http",
        "headers": headers,
        "query_string": b"",
        "asgi": {"spec_version": spec},
    }
    response = await bridge.sse_events(Request(scope))
    with contextlib.suppress(ClientDisconnect):
        await response(scope, receive, send)
    del response
    await asyncio.sleep(0.01)
    return got


@pytest.mark.parametrize("spec", ["2.3", "2.4"])
@pytest.mark.parametrize("gone_after", [0, 1, 2, 3, 4])
async def test_gone_at_any_moment(app: Bridge, gone_after: int, spec: str) -> None:
    g = app.gateway
    g.remove_subscriber(app.stream)
    for number in range(2):
        g.events.record(f'{{"n": {number}}}')
    got = await _connect(app, f"{g.events.boot}-0", gone_after, spec)
    assert len(got) == gone_after  # the headers, "connected", hello and two replayed events
    assert g.sse_clients() == 0


async def test_gone_before_it_started(app: Bridge) -> None:
    app.gateway.remove_subscriber(app.stream)
    scope = {"type": "http", "headers": [], "query_string": b""}
    response = await bridge.sse_events(Request(scope))
    del response  # the server never asked for the first byte
    await asyncio.sleep(0.01)
    assert app.gateway.sse_clients() == 0
