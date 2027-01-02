"""One handle to an id, a first message and a message request: one person per call."""

from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from typing import TYPE_CHECKING, Any

import pytest
from instagrapi.exceptions import (
    ClientConnectionError,
    ClientNotFoundError,
    DirectMessageRequestsDisabled,
    PleaseWaitFewMinutes,
)

from instagram_mcp.errors import ApiError
from instagram_mcp.hourly_limits import PER_HOUR, HourlyLimits
from tests.support.instagram import HER, NEW_THREAD, THREAD

if TYPE_CHECKING:
    from pathlib import Path

    import httpx2

    from tests.support.bridge_app import Bridge

HELLO = {"user_id": str(HER), "text": "hey, nice to meet you"}
BY_PARTICIPANTS = "direct_v2/threads/get_by_participants/"
SEND_TEXT = "direct_v2/threads/broadcast/text/"


async def _post(
    app: Bridge, path: str, body: dict[str, Any], headers: dict[str, str] | None = None
) -> httpx2.Response:
    return await app.http.post(path, json=body, headers=headers or {})


class TestResolve:
    async def test_a_handle_to_its_id_and_nothing_else(self, app: Bridge) -> None:
        answer = await _post(app, "/resolve", {"username": " @Alex.M "})
        assert answer.json() == {"success": True, "user_id": str(HER), "username": "alex.m"}
        assert app.instagram.paths() == ["users/alex.m/usernameinfo/"]

    async def test_nobody_has_it(self, app: Bridge) -> None:
        answer = await _post(app, "/resolve", {"username": "nobody"})
        assert (answer.status_code, answer.json()["code"]) == (404, "not_found")
        assert "nobody" not in answer.text

    async def test_a_limit_asks_nowhere_else(self, app: Bridge) -> None:
        app.instagram.answer_with = PleaseWaitFewMinutes("slow down")
        answer = await _post(app, "/resolve", {"username": "alex.m"})
        assert (answer.status_code, answer.json()["code"]) == (429, "limited")
        assert len(app.instagram.requests) == 1


class TestFirstMessage:
    async def test_it_opens_a_chat(self, app: Bridge) -> None:
        headers = {"Idempotency-Key": "key-1", "X-Sent-By": "crm"}
        answer = (await _post(app, "/first_message", HELLO, headers)).json()
        (item,) = app.instagram.threads[NEW_THREAD]
        assert set(answer) == {"success", "message_id", "thread_id", "timestamp"}
        assert (answer["message_id"], answer["thread_id"]) == (item["item_id"], NEW_THREAD)
        assert app.instagram.paths() == [BY_PARTICIPANTS, SEND_TEXT]
        app.push(item, thread_id=NEW_THREAD)
        (event,) = await app.events()
        assert (event["idempotency_key"], event["sent_by"]) == ("key-1", "crm")

    async def test_an_existing_chat_is_used(self, app: Bridge) -> None:
        app.instagram.shared_thread = THREAD
        answer = (await _post(app, "/first_message", HELLO)).json()
        assert answer["thread_id"] == THREAD
        assert json.loads(app.instagram.requests[-1][1]["thread_ids"]) == [int(THREAD)]

    async def test_no_chat_may_also_be_a_404(self, app: Bridge) -> None:
        def missing(_user_ids: list[int]) -> dict[str, Any]:
            raise ClientNotFoundError("no thread")

        app.gateway.client.client.direct_thread_by_participants = missing
        assert (await _post(app, "/first_message", HELLO)).json()["thread_id"] == NEW_THREAD

    async def test_a_retry_neither_sends_nor_counts(self, app: Bridge) -> None:
        headers = {"Idempotency-Key": "key-1"}
        first = await _post(app, "/first_message", HELLO, headers)
        for _ in range(PER_HOUR["first_message"] + 1):
            again = await _post(app, "/first_message", HELLO, headers)
            assert (again.status_code, again.json()) == (200, first.json())
        assert len(app.instagram.threads[NEW_THREAD]) == 1

    async def test_an_answer_that_got_lost_is_found(self, app: Bridge) -> None:
        headers = {"Idempotency-Key": "key-1"}

        def lose_it(_item: dict[str, Any]) -> None:
            raise ClientConnectionError("gone")

        app.instagram.before_answer = lose_it
        lost = await _post(app, "/first_message", HELLO, headers)
        assert (lost.status_code, lost.json()["code"]) == (502, "no_answer")
        for _ in range(PER_HOUR["first_message"]):  # which doesn't count: nothing is sent
            app.gateway.sends._log._write("UPDATE sends SET message_id = NULL")
            found = await _post(app, "/first_message", HELLO, headers)
            (item,) = app.instagram.threads[NEW_THREAD]
            assert found.json()["message_id"] == item["item_id"]

    async def test_one_that_never_went_out_is_sent(self, app: Bridge) -> None:
        headers = {"Idempotency-Key": "key-1"}
        app.gateway.client.client.direct_send = lambda *_a, **_k: None
        nothing = await _post(app, "/first_message", HELLO, headers)
        assert (nothing.status_code, nothing.json()["code"]) == (502, "no_answer")
        del app.gateway.client.client.direct_send
        assert (await _post(app, "/first_message", HELLO, headers)).status_code == 200

    async def test_a_retry_that_sends_counts(self, app: Bridge) -> None:
        headers = {"Idempotency-Key": "key-1"}
        app.gateway.client.client.direct_send = lambda *_a, **_k: None
        for _ in range(PER_HOUR["first_message"]):
            nothing = await _post(app, "/first_message", HELLO, headers)
            assert nothing.json()["code"] == "no_answer"
        refused = await _post(app, "/first_message", HELLO, headers)
        assert (refused.status_code, refused.json()["code"]) == (429, "hourly_limit")

    async def test_a_refused_attempt_leaves_nothing_to_look_for(self, app: Bridge) -> None:
        for _ in range(PER_HOUR["first_message"]):
            app.gateway.limits.take("first_message")
        for _ in range(4):  # the attempt and three retries
            refused = await _post(app, "/first_message", HELLO, {"Idempotency-Key": "key-1"})
            assert (refused.status_code, refused.json()["code"]) == (429, "hourly_limit")
            assert int(refused.headers["Retry-After"]) > 0
        assert app.instagram.requests == []

    @pytest.mark.parametrize("headers", [{}, {"X-Sent-By": "crm"}])
    async def test_a_message_without_a_key_counts_too(
        self, app: Bridge, headers: dict[str, str]
    ) -> None:
        for _ in range(PER_HOUR["first_message"]):
            assert (await _post(app, "/first_message", HELLO, headers)).status_code == 200
        refused = await _post(app, "/first_message", HELLO, headers)
        assert (refused.status_code, refused.json()["code"]) == (429, "hourly_limit")

    async def test_somebody_who_takes_no_requests(self, app: Bridge) -> None:
        def refuse(_item: dict[str, Any]) -> None:
            raise DirectMessageRequestsDisabled("no requests")

        app.instagram.before_answer = refuse
        answer = await _post(app, "/first_message", HELLO)
        assert (answer.status_code, answer.json()["code"]) == (403, "not_allowed")


class TestApprove:
    async def test_one_request(self, app: Bridge) -> None:
        answer = await _post(app, "/approve", {"thread_id": THREAD})
        assert answer.json() == {"success": True}
        assert app.instagram.paths() == [f"direct_v2/threads/{THREAD}/approve/"]

    async def test_instagram_says_no(self, app: Bridge) -> None:
        app.gateway.client.client.direct_pending_approve = lambda _thread_id: False
        answer = await _post(app, "/approve", {"thread_id": THREAD})
        assert (answer.status_code, answer.json()["code"]) == (502, "refused")


@pytest.mark.parametrize(
    ("path", "body"),
    [
        ("/resolve", {}),
        ("/resolve", {"username": ["alex.m", "sam"]}),
        ("/resolve", {"username": "alex.m", "usernames": ["sam"]}),
        ("/resolve", {"username": "../accounts"}),
        ("/resolve", {"username": "."}),
        ("/resolve", {"username": "@.."}),
        ("/resolve", {"username": "a" * 31}),
        ("/first_message", {"user_id": [str(HER), "3000"], "text": "hi"}),
        ("/first_message", {"user_id": f"{HER},3000", "text": "hi"}),
        ("/first_message", {"user_id": str(HER), "text": ""}),
        ("/approve", {"thread_id": "1/../2"}),
    ],
)
async def test_one_person_per_call(app: Bridge, path: str, body: dict[str, Any]) -> None:
    answer = await _post(app, path, body)
    assert (answer.status_code, answer.json()["code"]) == (400, "bad_request")
    assert app.instagram.requests == []


@pytest.mark.parametrize(
    ("path", "body", "action"),
    [
        ("/resolve", {"username": "alex.m"}, "resolve"),
        ("/first_message", HELLO, "first_message"),
        ("/approve", {"thread_id": THREAD}, "approve"),
    ],
)
async def test_a_few_an_hour_also_across_a_restart(
    app: Bridge, path: str, body: dict[str, Any], action: Any
) -> None:
    for _ in range(PER_HOUR[action]):
        assert (await _post(app, path, body)).status_code == 200
    asked = len(app.instagram.requests)
    app.stop()
    app.start()
    answer = await _post(app, path, body)
    assert (answer.status_code, answer.json()["code"]) == (429, "hourly_limit")
    assert 3500 < int(answer.headers["retry-after"]) <= 3600
    assert len(app.instagram.requests) == asked


def test_the_hour_rolls(tmp_path: Path, request: pytest.FixtureRequest) -> None:
    limits = HourlyLimits(tmp_path / "bridge.db")
    request.addfinalizer(limits.close)
    for minute in range(PER_HOUR["first_message"]):
        limits.take("first_message", now=minute * 60.0)
    with pytest.raises(ApiError) as refusal:
        limits.take("first_message", now=600.0)
    assert refusal.value.headers == {"Retry-After": "3000"}
    limits.take("resolve", now=600.0)  # counted on its own
    limits.take("first_message", now=3600.0)


def test_two_programs_on_one_file_share_the_hour(
    tmp_path: Path, request: pytest.FixtureRequest
) -> None:
    stores = [HourlyLimits(tmp_path / "bridge.db") for _ in range(4)]
    for store in stores:
        request.addfinalizer(store.close)

    def take(number: int) -> bool:
        try:
            stores[number % len(stores)].take("approve")
        except ApiError:
            return False
        return True

    with ThreadPoolExecutor(8) as threads:
        assert sum(threads.map(take, range(60))) == PER_HOUR["approve"]
