"""Marked sends through the whole bridge: route, real instagrapi, realtime event, stream."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any
from unittest.mock import patch

import pytest
from instagrapi.exceptions import (
    ClientConnectionError,
    ClientThrottledError,
    PleaseWaitFewMinutes,
)

from tests.support.bridge_app import TEXT
from tests.support.instagram import HER, ME, THREAD

if TYPE_CHECKING:
    from tests.support.bridge_app import Bridge

MARKS = {"Idempotency-Key": "key-1", "X-Sent-By": "crm"}


def _marks(event: dict[str, Any]) -> tuple[str | None, str | None]:
    return event["idempotency_key"], event["sent_by"]


class TestTheEventOfASend:
    async def test_it_arrives_before_the_answer(self, app: Bridge) -> None:
        early: list[dict[str, Any]] = []

        def push_and_wait(item: dict[str, Any]) -> None:  # on the worker thread of the send
            app.push(item)
            early.extend(asyncio.run_coroutine_threadsafe(app.events(), loop).result(2))

        loop = asyncio.get_running_loop()
        app.instagram.before_answer = push_and_wait
        answer = (await app.send(MARKS)).json()
        (event,) = early  # delivered, with its marks, while the send was still running
        assert _marks(event) == ("key-1", "crm")
        assert event["item_id"] == answer["message_id"]

    async def test_it_arrives_after_the_answer(self, app: Bridge) -> None:
        answer = (await app.send(MARKS)).json()
        app.push(app.instagram.threads[THREAD][-1])
        (event,) = await app.events()
        assert _marks(event) == ("key-1", "crm")
        assert event["item_id"] == answer["message_id"]

    @pytest.mark.parametrize("first", [True, False], ids=["before", "after"])
    async def test_without_its_token_the_message_id_tells(self, app: Bridge, first: bool) -> None:
        def push(item: dict[str, Any]) -> None:
            app.push(item | {"client_context": None})

        if first:
            app.instagram.before_answer = push
        answer = (await app.send(MARKS)).json()
        if not first:
            push(app.instagram.threads[THREAD][-1])
        (event,) = await app.events()
        assert (event["item_id"], *_marks(event)) == (answer["message_id"], "key-1", "crm")

    @pytest.mark.parametrize(
        ("route", "what"),
        [("/share_media", {"media_id": "1_2"}), ("/share_profile", {"user_id": str(HER)})],
    )
    async def test_a_share(self, app: Bridge, route: str, what: dict[str, str]) -> None:
        body = {"thread_id": THREAD} | what
        answer = await app.http.post(route, json=body, headers={"X-Sent-By": "crm"})
        assert answer.json() == {"success": True}
        app.push(app.instagram.threads[THREAD][-1])
        (event,) = await app.events()
        assert _marks(event) == (None, "crm")

    async def test_a_link_keeps_its_token_inside_the_link(self, app: Bridge) -> None:
        answer = (await app.send({"X-Sent-By": "crm"}, text="https://example.com")).json()
        item = dict(app.instagram.threads[THREAD][-1])
        link = {"text": "https://example.com", "client_context": item.pop("client_context")}
        app.push(item | {"item_type": "link", "link": link})
        (event,) = await app.events()
        assert (event["item_id"], *_marks(event)) == (answer["message_id"], None, "crm")

    async def test_what_has_no_marks(self, app: Bridge) -> None:
        await app.send()  # a client of today
        app.push(app.instagram.threads[THREAD][-1])
        app.push(app.instagram.add(sender=ME, text="from the phone", client_context="77"))
        app.push(app.instagram.add(sender=HER, text="hi", client_context="78"))
        assert [_marks(e) for e in await app.events()] == [(None, None)] * 3

    async def test_a_phone_message_without_a_token_waits_only_briefly(self, app: Bridge) -> None:
        app.gateway.sends._hold = 0.01
        app.gateway.sends._running[asyncio.get_running_loop().create_future()] = THREAD
        app.push(app.instagram.add(sender=ME, text="from the phone"))
        (event,) = await asyncio.wait_for(app.events(), 1)
        assert _marks(event) == (None, None)

    async def test_an_edit_is_not_marked(self, app: Bridge) -> None:
        await app.send(MARKS)
        app.push(app.instagram.threads[THREAD][-1], op="replace")
        (event,) = await app.events()
        assert event["edited"] and _marks(event) == (None, None)

    async def test_a_broken_log_never_loses_the_event(self, app: Bridge) -> None:
        app.gateway.sends.close()
        app.push(app.instagram.add(sender=ME, text="from the phone"))
        assert len(await app.events()) == 1


class TestIdempotencyKey:
    async def test_a_retry_gets_the_same_answer(self, app: Bridge) -> None:
        first = await app.send(MARKS)
        again = await app.send(MARKS, text="something else")
        assert (again.status_code, again.json()) == (200, first.json())
        assert len(app.instagram.threads[THREAD]) == 1

    async def test_it_survives_a_restart(self, app: Bridge) -> None:
        first = await app.send(MARKS)
        app.stop()
        app.start()
        assert (await app.send(MARKS)).json() == first.json()
        assert len(app.instagram.threads[THREAD]) == 1

    async def test_the_text_is_never_stored(self, app: Bridge) -> None:
        await app.send(MARKS)
        app.gateway.sends.close()
        stored = (app.folder / "bridge.db").read_bytes()
        assert b"key-1" in stored
        assert TEXT["text"].encode() not in stored

    async def test_a_retry_waits_for_the_running_send(self, app: Bridge) -> None:
        first, second = await asyncio.gather(app.send(MARKS), app.send(MARKS))
        assert first.json() == second.json()
        assert len(app.instagram.threads[THREAD]) == 1
        assert app.gateway.sends._locks == {}

    async def test_an_answer_that_got_lost_is_found_in_the_chat(self, app: Bridge) -> None:
        app.instagram.answer_with = ClientConnectionError("gone")
        lost = await app.send(MARKS)
        assert (lost.status_code, lost.json()["code"]) == (500, "no_answer")
        app.instagram.answer_with = None
        found = (await app.send(MARKS)).json()
        (item,) = app.instagram.threads[THREAD]  # not sent a second time
        assert found["message_id"] == item["item_id"]

    @pytest.mark.parametrize("kind", ["text", "link"])
    async def test_it_is_found_even_when_nothing_else_can_be_read(
        self, app: Bridge, kind: str
    ) -> None:
        app.instagram.answer_with = ClientConnectionError("gone")
        await app.send(MARKS)
        app.instagram.answer_with = None
        item = app.instagram.threads[THREAD][0]
        if kind == "link":  # its token is inside the link, and the link has no preview
            link = {"text": "https://example.com", "client_context": item.pop("client_context")}
            item |= {"item_type": "link", "link": link}
        app.instagram.add(item_type="xma_clip", xma_clip=["new to everybody"])
        app.instagram.add(media={"id": None})
        assert (await app.send(MARKS)).json()["message_id"] == item["item_id"]
        assert len(app.instagram.threads[THREAD]) == 3

    async def test_a_limit_while_looking_is_passed_on_at_once(self, app: Bridge) -> None:
        app.instagram.answer_with = ClientConnectionError("gone")
        await app.send(MARKS)
        app.instagram.requests.clear()
        app.instagram.answer_with = ClientThrottledError("429 Too Many Requests")
        with patch("instagram_mcp.client.time.sleep") as wait:
            answer = await app.send(MARKS)
        wait.assert_not_called()
        assert answer.json()["code"] == "limited"
        assert app.instagram.paths() == [f"direct_v2/threads/{THREAD}/"]  # nothing was sent

    async def test_one_that_never_went_out_is_sent_under_the_same_token(self, app: Bridge) -> None:
        app.instagram.answer_with = PleaseWaitFewMinutes("slow down")
        refused = await app.send(MARKS)
        assert refused.json()["code"] == "limited"
        app.instagram.answer_with = None
        app.instagram.threads[THREAD].clear()
        assert (await app.send(MARKS)).status_code == 200
        sends = [body for path, body in app.instagram.requests if "/broadcast/" in path]
        assert len({body["client_context"] for body in sends}) == 1

    async def test_the_event_confirms_a_send_whose_answer_got_lost(self, app: Bridge) -> None:
        loop = asyncio.get_running_loop()

        def push_and_wait(item: dict[str, Any]) -> None:
            app.push(item)
            asyncio.run_coroutine_threadsafe(app.events(), loop).result(2)

        app.instagram.before_answer = push_and_wait
        app.instagram.answer_with = ClientConnectionError("gone")
        answer = await app.send(MARKS)
        assert answer.status_code == 200
        assert answer.json()["message_id"] == app.instagram.threads[THREAD][0]["item_id"]

    @pytest.mark.parametrize(
        "headers",
        [{"Idempotency-Key": "k" * 256}, {"X-Sent-By": "c" * 41}, {"X-Sent-By": "caf\u00e9"}],
    )
    async def test_bad_headers_send_nothing(self, app: Bridge, headers: dict[str, str]) -> None:
        encoded = {name: value.encode("latin-1") for name, value in headers.items()}
        answer = await app.http.post("/send", json=TEXT, headers=encoded)
        assert (answer.status_code, answer.json()["code"]) == (400, "bad_request")
        assert app.instagram.requests == []
