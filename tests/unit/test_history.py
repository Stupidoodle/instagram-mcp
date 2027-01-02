"""History by cursor, and replies to a message, through the routes and real instagrapi."""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING, Any
from unittest.mock import patch

import pytest
from instagrapi.exceptions import (
    ClientNotFoundError,
    ClientThrottledError,
    PleaseWaitFewMinutes,
)

from tests.support.instagram import HER, ME, THREAD

if TYPE_CHECKING:
    from tests.support.bridge_app import Bridge


async def _page(app: Bridge, cursor: str | None = None) -> dict[str, Any]:
    params = {"thread_id": THREAD} | ({"cursor": cursor} if cursor else {})
    answer = await app.http.get("/history", params=params)
    assert answer.status_code == 200, answer.text
    page: dict[str, Any] = answer.json()
    return page


async def _whole_chat(app: Bridge) -> list[str | None]:
    """Every text, page by page, giving up after 9 pages."""
    page = await _page(app)
    texts = [m["text"] for m in page["messages"]]
    for _ in range(8):
        if page["next_cursor"] is None:
            break
        page = await _page(app, page["next_cursor"])
        texts += [m["text"] for m in page["messages"]]
    return texts


class TestPages:
    async def test_every_message_once_back_to_the_first(self, app: Bridge) -> None:
        for number in range(45):
            app.instagram.add(text=str(number))
        assert await _whole_chat(app) == [str(n) for n in reversed(range(45))]
        assert len(app.instagram.requests) == 3

    async def test_an_import_goes_on_from_a_cursor(self, app: Bridge) -> None:
        for number in range(30):
            app.instagram.add(text=str(number))
        cursor = (await _page(app))["next_cursor"]
        app.instagram.add(text="new since then")
        older = await _page(app, cursor)
        assert (older["cursor"], older["next_cursor"]) == (cursor, None)
        assert [m["text"] for m in older["messages"]] == [str(n) for n in reversed(range(10))]

    async def test_a_page_in_full(self, app: Bridge) -> None:
        first = app.instagram.add(text="dinner?")
        quoted = {"item_id": first["item_id"]}  # no sender, no time: instagrapi can't read it
        reply = app.instagram.add(sender=ME, text="yes", replied_to_message=quoted)
        page = await _page(app)
        newest = page["messages"][0]
        at = datetime.fromisoformat(newest.pop("timestamp"))
        assert at.timestamp() == reply["timestamp"] // 1_000_000
        assert newest == {
            "message_id": reply["item_id"],
            "user_id": str(ME),
            "username": "you",
            "handle": None,
            "text": "yes",
            "media_type": "text",
            "media_url": None,
            "link_url": None,
            "link_title": None,
            "share": None,
            "is_from_me": True,
            "seen_since": None,
            "reactions": [],
            "quoted_message_id": first["item_id"],
            "view_mode": None,
            "idempotency_key": None,
            "sent_by": None,
        }
        assert {k: v for k, v in page.items() if k != "messages"} == {
            "thread_id": THREAD,
            "is_group": False,
            "users": [{"user_id": str(HER), "username": "alex.m", "full_name": "Alex M"}],
            "cursor": None,
            "next_cursor": None,
        }

    async def test_the_same_page_for_ever_ends(self, app: Bridge) -> None:
        for number in range(25):
            app.instagram.add(text=str(number))

        def stuck(thread: dict[str, Any]) -> None:
            oldest = app.instagram.threads[THREAD][0]["item_id"]
            thread.update(oldest_cursor=oldest, prev_cursor="x", has_older=True)

        app.instagram.edit_page = stuck
        assert len(await _whole_chat(app)) == 20
        assert len(app.instagram.requests) == 2

    async def test_the_first_page_without_has_older(self, app: Bridge) -> None:
        app.instagram.add(text="only one")
        app.instagram.edit_page = lambda thread: thread.pop("has_older")
        assert (await _page(app))["next_cursor"] is None

    async def test_what_cannot_be_read_does_not_stop_the_page(self, app: Bridge) -> None:
        app.instagram.add(text="before")
        broken = app.instagram.add(item_type="brand_new", text=None, media={"image_versions2": {}})
        app.instagram.add(text="after")
        app.instagram.add(item_type="action_log", hide_in_thread=1)  # the app hides it too
        rows = (await _page(app))["messages"]
        assert [m["text"] for m in rows] == ["after", None, "before"]
        assert (rows[1]["message_id"], rows[1]["media_type"]) == (broken["item_id"], "unknown")

    @pytest.mark.parametrize(
        "broken",
        [{"text": ["new"]}, {"is_sent_by_viewer": "yes"}, {"item_type": {}}, {"reactions": 1}],
    )
    async def test_one_broken_field_costs_only_itself(
        self, app: Bridge, broken: dict[str, Any]
    ) -> None:
        app.instagram.add(text="before")
        item = app.instagram.add(text="here")
        item |= broken
        newest, before = (await _page(app))["messages"]
        assert before["text"] == "before"
        assert newest["message_id"] == item["item_id"]
        assert newest["text"] == (None if "text" in broken else "here")

    @pytest.mark.parametrize(
        "broken",
        [
            {"text": None, "link": {"text": ["x"], "client_context": {"a": 1}}},
            {"link": "https://x.test", "user_id": ["x"]},
            {"replied_to_message": {"item_id": "1", "user_id": ["x"], "timestamp": "soon"}},
            {"replied_to_message": {"item_id": ["1"]}},
            {"replied_to_message": "1"},
        ],
    )
    @pytest.mark.parametrize("readable", [True, False])
    async def test_a_broken_link_or_quote_costs_only_itself(
        self, app: Bridge, broken: dict[str, Any], readable: bool
    ) -> None:
        app.instagram.add(text="before")
        item = app.instagram.add(text="here")
        item |= broken | ({} if readable else {"reactions": 1})
        newest, before = (await _page(app))["messages"]
        assert before["text"] == "before"
        assert newest["message_id"] == item["item_id"]
        assert newest["text"] == (None if "text" in broken else "here")
        quoted = broken.get("replied_to_message")
        is_quote = isinstance(quoted, dict) and isinstance(quoted["item_id"], str)
        assert newest["quoted_message_id"] == ("1" if is_quote else None)

    @pytest.mark.parametrize(("seen", "own"), [("newest", None), (None, "newest")])
    async def test_an_odd_id_only_costs_the_read_time(
        self, app: Bridge, seen: str | None, own: str | None
    ) -> None:
        item = app.instagram.add(sender=ME, text="hi")
        at = {"timestamp": item["timestamp"], "created_at": item["timestamp"]}
        read = {str(HER): {"item_id": seen or item["item_id"], **at}}
        item["item_id"] = own or item["item_id"]
        app.instagram.edit_page = lambda thread: thread.update(last_seen_at=read)
        (message,) = (await _page(app))["messages"]
        assert (message["text"], message["seen_since"]) == ("hi", None)

    async def test_what_is_no_message_is_left_out(self, app: Bridge) -> None:
        app.instagram.add(text="hi")
        times = ["soon", "9" * 20, "9" * 30, "9" * 5000, None]  # no time, or off the calendar
        nonsense = [None, "x", *({"item_id": "1", "timestamp": at} for at in times)]
        app.instagram.edit_page = lambda thread: thread["items"].extend(nonsense)
        assert [m["text"] for m in (await _page(app))["messages"]] == ["hi"]

    async def test_a_chat_that_can_only_be_read_in_part(self, app: Bridge) -> None:
        app.instagram.add(text="hi")
        app.instagram.edit_page = lambda thread: thread.update(muted=None)
        page = await _page(app)
        assert [u["username"] for u in page["users"]] == ["alex.m"]
        assert [(m["text"], m["handle"]) for m in page["messages"]] == [("hi", "alex.m")]

    async def test_a_deleted_account_has_no_handle(self, app: Bridge) -> None:
        app.instagram.add(text="bye")
        app.instagram.users[0]["username"] = None
        (message,) = (await _page(app))["messages"]
        assert (message["username"], message["handle"]) == ("Alex M", None)

    async def test_a_notice_keeps_its_words(self, app: Bridge) -> None:
        notice = {"description": "Alex M named the group"}
        app.instagram.add(item_type="action_log", action_log=notice)
        (row,) = (await _page(app))["messages"]
        assert (row["media_type"], row["text"]) == ("action_log", "Alex M named the group")

    async def test_the_name_and_the_real_handle(self, app: Bridge) -> None:
        app.instagram.is_group = True
        app.instagram.add(text="hi")
        app.instagram.add(sender=3000, text="bye")  # has left the group since
        for path in ("/history", "/messages", "/thread"):
            answer = (await app.http.get(path, params={"thread_id": THREAD})).json()
            names = [(m["username"], m["handle"]) for m in answer["messages"]]
            assert names == [("unknown", None), ("Alex M", "alex.m")]
            if path != "/messages":
                assert answer["is_group"] is True
                assert answer["users"][0]["username"] == "alex.m"

    async def test_own_sends_carry_their_marks(self, app: Bridge) -> None:
        sent = (await app.send({"Idempotency-Key": "key-1", "X-Sent-By": "crm"})).json()
        app.instagram.add(text="ok")
        for path in ("/history", "/messages", "/thread"):
            answer = await app.http.get(path, params={"thread_id": THREAD})
            theirs, mine = answer.json()["messages"]
            assert mine["message_id"] == sent["message_id"]
            assert (mine["idempotency_key"], mine["sent_by"]) == ("key-1", "crm")
            assert (theirs["idempotency_key"], theirs["sent_by"]) == (None, None)


class TestRefusals:
    async def test_a_limit_is_passed_on_at_once(self, app: Bridge) -> None:
        app.instagram.answer_with = PleaseWaitFewMinutes("429 slow down")
        answer = await app.http.get("/history", params={"thread_id": THREAD})
        assert (answer.status_code, answer.json()["code"]) == (429, "limited")
        assert len(app.instagram.requests) == 1

    async def test_an_unknown_chat(self, app: Bridge) -> None:
        app.instagram.answer_with = ClientNotFoundError("no such thread")
        answer = await app.http.get("/history", params={"thread_id": "1"})
        assert (answer.status_code, answer.json()["code"]) == (404, "not_found")

    @pytest.mark.parametrize("thread_id", ["", "../../users/1", "1/items", "\u0661"])
    async def test_an_id_that_is_none(self, app: Bridge, thread_id: str) -> None:
        answer = await app.http.get("/history", params={"thread_id": thread_id})
        assert (answer.status_code, answer.json()["code"]) == (400, "bad_request")
        assert app.instagram.requests == []


class TestQuotes:
    async def test_a_reply_names_the_message_it_answers(self, app: Bridge) -> None:
        question = app.instagram.add(text="dinner?", client_context="771")
        answer = await app.send(quoted_message_id=question["item_id"])
        assert answer.status_code == 200
        path, body = app.instagram.requests[-1]
        assert path == "direct_v2/threads/broadcast/text/"
        assert body["replied_to_item_id"] == question["item_id"]
        assert body["replied_to_client_context"] == "771"
        app.push(app.instagram.threads[THREAD][-1])
        (event,) = await app.events()
        assert event["quoted_message_id"] == question["item_id"]
        assert (await _page(app))["messages"][0]["quoted_message_id"] == question["item_id"]

    async def test_an_older_one_is_found_too(self, app: Bridge) -> None:
        question = app.instagram.add(text="dinner?")
        for _ in range(70):
            app.instagram.add(text="...")
        assert (await app.send(quoted_message_id=question["item_id"])).status_code == 200

    async def test_one_that_is_gone_sends_nothing(self, app: Bridge) -> None:
        gone = app.instagram.add(text="dinner?")
        app.instagram.threads[THREAD].clear()
        for _ in range(70):
            app.instagram.add(text="...")
        app.instagram.threads[THREAD].insert(0, gone | {"item_id": "1"})
        answer = await app.send(quoted_message_id=gone["item_id"])
        assert (answer.status_code, answer.json()["code"]) == (404, "not_found")
        assert not any("/broadcast/" in path for path in app.instagram.paths())

    async def test_a_limit_is_passed_on_at_once(self, app: Bridge) -> None:
        question = app.instagram.add(text="dinner?")
        app.instagram.answer_with = ClientThrottledError("429 Too Many Requests")
        with patch("instagram_mcp.client.time.sleep") as wait:
            answer = await app.send(quoted_message_id=question["item_id"])
        wait.assert_not_called()
        assert answer.json()["code"] == "limited"
        assert len(app.instagram.requests) == 1

    async def test_the_search_stops_where_the_message_would_be(self, app: Bridge) -> None:
        for _ in range(70):
            app.instagram.add(text="...")
        newest = app.instagram.threads[THREAD].pop()
        await app.send(quoted_message_id=newest["item_id"])
        assert len(app.instagram.requests) == 1
