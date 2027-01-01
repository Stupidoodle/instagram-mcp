"""The chat list by cursor, through the route and real instagrapi."""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING, Any

import pytest
from instagrapi import Client
from instagrapi.exceptions import PleaseWaitFewMinutes

from instagram_mcp import inbox
from tests.support.instagram import START_US, THREAD

if TYPE_CHECKING:
    from tests.support.bridge_app import Bridge


async def _page(app: Bridge, **query: str) -> dict[str, Any]:
    answer = await app.http.get("/inbox", params=query)
    assert answer.status_code == 200, answer.text
    page: dict[str, Any] = answer.json()
    return page


async def test_every_chat_once_a_request_a_page(app: Bridge) -> None:
    app.instagram.threads = {str(number): [] for number in range(1, 46)}
    page = await _page(app)
    chats = [row["thread_id"] for row in page["threads"]]
    while page["next_cursor"] is not None:
        cursor = page["next_cursor"]
        page = await _page(app, cursor=cursor)
        assert page["cursor"] == cursor
        chats += [row["thread_id"] for row in page["threads"]]
    assert chats == [str(number) for number in range(1, 46)]
    assert app.instagram.paths() == ["direct_v2/inbox/"] * 3


async def test_a_page_in_full_whatever_its_messages_are(app: Bridge) -> None:
    app.instagram.is_group = True
    page = await _page(app)
    at = datetime.fromisoformat(page["threads"][0].pop("last_activity_at"))
    assert at.timestamp() == START_US // 1_000_000
    chat = {
        "thread_id": THREAD,
        "thread_title": "Alex M",
        "users": [{"user_id": "2000", "username": "alex.m", "full_name": "Alex M"}],
        "is_group": True,
        "is_muted": False,
        "unread": False,
    }
    assert page == {"threads": [chat], "cursor": None, "next_cursor": None}


async def test_message_requests_are_listed_apart(app: Bridge) -> None:
    app.instagram.requested = ["5"]
    requests = await _page(app, pending="true")
    assert [row["thread_id"] for row in requests["threads"]] == ["5"]
    assert [row["thread_id"] for row in (await _page(app))["threads"]] == [THREAD]
    answer = await app.http.get("/inbox", params={"pending": "1"})
    assert (answer.status_code, answer.json()["code"]) == (400, "bad_request")


async def test_a_rate_limit_is_passed_on_at_once(app: Bridge) -> None:
    app.instagram.answer_with = PleaseWaitFewMinutes("Please wait a few minutes")
    answer = await app.http.get("/inbox")
    assert (answer.status_code, answer.json()["code"]) == (429, "limited")
    assert len(app.instagram.requests) == 1


@pytest.mark.parametrize("cursor", [None, "c1"])
@pytest.mark.parametrize("pending", [False, True])
def test_it_asks_what_instagrapi_asks(cursor: str | None, pending: bool) -> None:
    """Fails when instagrapi changes its request, so this one can follow."""
    client = Client()
    client.authorization_data = {"ds_user_id": "1000"}
    client.generate_uuid = lambda *_args: "uuid"
    asked: list[tuple[str, dict[str, Any]]] = []

    def private_request(endpoint: str, params: dict[str, Any]) -> dict[str, Any]:
        asked.append((endpoint, params))
        return {"inbox": {}}

    client.private_request = private_request
    (client.direct_pending_chunk if pending else client.direct_threads_chunk)(cursor=cursor)
    assert inbox.page(client, cursor, pending=pending) == inbox.Page([], None)
    assert asked[0] == asked[1]
