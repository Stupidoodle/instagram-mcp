"""Whose an event is, on the stream."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from instagram_mcp.mqtt.events import (
    Event,
    MessageEvent,
    ReactionEvent,
    SeenEvent,
    ThreadEvent,
    TypingEvent,
    UnsendEvent,
)
from tests.support.instagram import HER, ME

if TYPE_CHECKING:
    from tests.support.bridge_app import Bridge


@pytest.mark.parametrize(
    ("event", "is_from_me"),
    [
        (MessageEvent("1", "2", ME, "hi", "text", 3), True),
        (MessageEvent("1", "2", HER, "hi", "text", 3), False),
        (ReactionEvent("1", "2", ME, "likes", None, "added"), True),
        (ReactionEvent("1", "2", HER, "likes", None, "added"), False),
        (SeenEvent("1", ME, "2", 3), True),  # read on the phone
        (SeenEvent("1", HER, "2", 3), False),
        (TypingEvent("1", HER, 1, 12000), False),
        (UnsendEvent("1", "2", HER), False),
        (UnsendEvent("1", "2", 0), None),  # the raw event names nobody
    ],
)
async def test_whose_it_is(app: Bridge, event: Event, is_from_me: bool | None) -> None:
    app.gateway._deliver(event)
    (sent,) = await app.events()
    assert sent["is_from_me"] is is_from_me


async def test_a_change_of_the_chat_is_nobodys(app: Bridge) -> None:
    app.gateway._deliver(ThreadEvent("1", "replace", "/direct_v2/inbox/threads/1"))
    (sent,) = await app.events()
    assert "is_from_me" not in sent
