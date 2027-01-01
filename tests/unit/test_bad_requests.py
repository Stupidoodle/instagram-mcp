"""What can't be a request is refused before Instagram is asked, and says so."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest

from tests.support.instagram import THREAD

if TYPE_CHECKING:
    from tests.support.bridge_app import Bridge

IDS = {"thread_id": THREAD, "message_id": "1"}


@pytest.mark.parametrize(
    ("path", "body"),
    [
        ("/send", {"thread_id": "alex.m", "text": "hi"}),
        ("/send", {"thread_id": [THREAD], "text": "hi"}),
        ("/send", {"thread_id": THREAD, "text": "hi", "quoted_message_id": "last"}),
        ("/send_media", {"thread_id": "1/2", "path": "/p.jpg"}),
        ("/send_voice", {"thread_id": "-1", "path": "/v.m4a"}),
        ("/react", IDS | {"message_id": "x", "emoji": "🔥"}),
        ("/mark_read", IDS | {"message_id": "\u0661"}),
        ("/unsend", IDS | {"message_id": "1.5"}),
        ("/typing", {"thread_id": "x"}),
        ("/download", IDS | {"thread_id": "../1"}),
        ("/open_share", IDS | {"thread_id": "x"}),
        ("/hide", {"thread_id": "x"}),
        ("/mark_unread", {"thread_id": "x"}),
        ("/mute", {"thread_id": "x"}),
        ("/unmute", {"thread_id": "x"}),
        ("/share_media", {"thread_id": "x", "media_id": "1_2"}),
        ("/share_profile", {"thread_id": THREAD, "user_id": "alex.m"}),
        ("/send", ["not", "an", "object"]),
    ],
)
async def test_an_id_is_a_number(app: Bridge, path: str, body: Any) -> None:
    answer = await app.http.post(path, json=body)
    assert (answer.status_code, answer.json()["code"]) == (400, "bad_request")
    assert app.instagram.requests == []


@pytest.mark.parametrize(
    "url",
    [
        "/messages?thread_id=x",
        "/messages",
        "/thread?thread_id=x",
        f"/messages?thread_id={THREAD}&amount=all",
        f"/thread?thread_id={THREAD}&amount=-1",
        "/threads?amount=1.5",
    ],
)
async def test_so_is_what_a_read_asks_for(app: Bridge, url: str) -> None:
    answer = await app.http.get(url)
    assert (answer.status_code, answer.json()["code"]) == (400, "bad_request")
    assert app.instagram.requests == []


async def test_an_id_may_come_as_a_number_too(app: Bridge) -> None:
    assert (await app.send(thread_id=int(THREAD))).status_code == 200
