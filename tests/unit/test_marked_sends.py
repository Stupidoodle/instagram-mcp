"""Marked sends through the whole bridge: route, real instagrapi, realtime event, stream."""

from __future__ import annotations

import asyncio
import json
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock, patch

import httpx2
import pytest
from instagrapi.exceptions import ClientConnectionError, PleaseWaitFewMinutes

from instagram_mcp import bridge
from instagram_mcp.bridge import Gateway
from instagram_mcp.event_log import EventLog
from instagram_mcp.marked_sends import MarkedSends
from instagram_mcp.media import InboundMedia
from instagram_mcp.send_log import SendLog
from tests.support.instagram import HER, ME, THREAD, FakeInstagram, realtime

if TYPE_CHECKING:
    from collections.abc import AsyncIterator
    from pathlib import Path

MARKS = {"Idempotency-Key": "key-1", "X-Sent-By": "crm"}
TEXT = {"thread_id": THREAD, "text": "see you at nine"}


class Bridge:
    """A running bridge on a fake Instagram, with one client on its event stream."""

    def __init__(self, folder: Path, http: httpx2.AsyncClient) -> None:
        self.http = http
        self.folder = folder
        self.instagram = FakeInstagram()
        self.start()

    def start(self) -> None:
        """(Re)start the gateway; the state file stays."""
        g = self.gateway = Gateway.__new__(Gateway)  # no login, no MQTT
        g.settings = MagicMock(instagram_media_dir=self.folder)
        g.client = self.instagram.client(self.folder)
        g.self_user_id, g.mqtt, g.seen_log = str(ME), None, None
        g.events, g._subscribers, g._loop = EventLog(10), set(), asyncio.get_running_loop()
        log = SendLog(self.folder / "bridge.db")
        g.sends = MarkedSends(log, g.client.new_send_token, hold=0.5)
        g._media = InboundMedia(
            self_user_id=str(ME),
            download=g._download_media,
            transcribe=g._transcribe,
            describe_share=g._describe_share,
            deliver=g._deliver,
            mark_own=g.sends.mark_event,
        )
        self.stream = g.add_subscriber()

    def push(self, item: dict[str, Any], **kwargs: Any) -> None:
        """A message arrives over MQTT (callable from any thread, like the reader's)."""
        self.gateway._on_event(realtime(item, **kwargs))

    async def events(self) -> list[dict[str, Any]]:
        """What went out on the stream so far."""
        await asyncio.sleep(0.01)
        assert self.gateway._media is not None
        await self.gateway._media.drain()
        frames = [self.stream.get_nowait() for _ in range(self.stream.qsize())]
        return [json.loads(str(f).split("data: ", 1)[1]) for f in frames]

    async def send(self, headers: dict[str, str] | None = None, **body: Any) -> httpx2.Response:
        """POST /send."""
        return await self.http.post("/send", json=TEXT | body, headers=headers or {})


@pytest.fixture
async def app(tmp_path: Path) -> AsyncIterator[Bridge]:
    with patch.object(bridge, "gateway", None):
        transport = httpx2.ASGITransport(app=bridge.build_app(), raise_app_exceptions=False)
        async with httpx2.AsyncClient(transport=transport, base_url="http://bridge") as http:
            running = Bridge(tmp_path, http)
            with patch.object(bridge, "gw", lambda: running.gateway):
                yield running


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
        app.gateway.sends.close()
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

    async def test_another_sends_answer_confirms_nothing(self, app: Bridge) -> None:
        other = (await app.send({"Idempotency-Key": "key-0"})).json()
        item = app.instagram.threads[THREAD][0]
        real = app.instagram.private_request

        def mixed_up(endpoint: str, **kwargs: Any) -> dict[str, Any]:
            real(endpoint, **kwargs)
            return {"payload": {k: item[k] for k in ("item_id", "client_context", "timestamp")}}

        app.gateway.client.client.private_request = mixed_up
        answer = await app.send(MARKS)
        assert (answer.status_code, answer.json()["code"]) == (502, "no_answer")
        app.gateway.client.client.private_request = real
        assert (await app.send(MARKS)).json()["message_id"] not in (None, other["message_id"])

    @pytest.mark.parametrize(
        "headers",
        [{"Idempotency-Key": "k" * 256}, {"X-Sent-By": "c" * 41}, {"X-Sent-By": "caf\u00e9"}],
    )
    async def test_bad_headers_send_nothing(self, app: Bridge, headers: dict[str, str]) -> None:
        encoded = {name: value.encode("latin-1") for name, value in headers.items()}
        answer = await app.http.post("/send", json=TEXT, headers=encoded)
        assert (answer.status_code, answer.json()["code"]) == (400, "bad_request")
        assert app.instagram.requests == []
